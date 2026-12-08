"""Predictive Question Engine (LLD #24).

While the interviewer is still speaking, guess the question from interim ASR text so the client can show a preview
and (when PROVISIONAL_ANSWERS_ENABLED) a provisional answer can start early.

Design rules (rules only, no LLM call, microseconds per interim):
- The predicted question is the interviewer's own words from where the question starts (filler and small talk
  before it are dropped). It is never replaced by a canned template: a provisional answer is promoted only when
  the final question matches exactly, so a template would never be used and would mislead the preview.
- A question must *start* like one (a question opener at the start of a sentence, or a "?"). A trigger word in
  the middle of a sentence ("I can see your screen") is not a question.
- Confidence measures how complete the question looks: a question opener, enough content words, no dangling
  last word ("...difference between"), a "?", technologies, and the text staying the same while the speaker
  pauses. Incomplete questions stay below the preview threshold.
- PreviewGate (one per socket) decides when a prediction is worth sending, so a stream of interims produces a
  few previews per question instead of one every interim (each preview costs a DB write and may restart a
  provisional LLM call).
"""
import hashlib
import logging
import re
import time
from typing import Any, Dict, List, Optional

from app.services.transcript_intelligence import PATTERN_REGISTRY, transcript_engine

logger = logging.getLogger("roundmate.predictive_engine")

# Lead-in the interviewer says before the question; dropped from the predicted question.
_FILLERS = (
    "okay", "ok", "so", "um+", "uh+", "hmm+", "alright", "all right", "right", "well", "great", "cool", "good",
    "nice", "perfect", "and", "now", "next", "thanks", "thank you", "got it", "i see", "sure", "yeah", "yes",
    "let'?s see", "let me ask(?: you)?", "moving on", "my next question is", "the next question is",
    "next question(?: is)?", "that'?s (?:great|good|fine|helpful|interesting)", "that makes sense",
)
# Longest alternatives first, so "next question" is not cut at "next".
_FILLER_RE = re.compile(
    r"^(?:(?:" + "|".join(sorted(_FILLERS, key=len, reverse=True)) + r")(?![a-z0-9'])[\s,.:;!-]*)+"
)

# A question starts with one of these (at the start of a sentence, after filler).
_OPENERS = (
    "can you", "could you", "would you", "will you", "can we", "could we", "do you", "did you", "have you",
    "are you", "were you", "is there", "is it", "are there", "what", "what's", "whats", "why", "how", "when",
    "where", "which", "who", "explain", "describe", "tell me", "tell us", "walk me through", "walk us through",
    "talk me through", "talk about", "give me", "give us", "share", "write", "implement", "design", "compare",
    "define", "suppose", "imagine", "say you", "let's say", "if you", "in your experience", "difference between",
)
_OPENER_RE = re.compile(r"^(?:" + "|".join(re.escape(o) for o in sorted(_OPENERS, key=len, reverse=True)) + r")\b")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.?!])\s+")

# A question ending on one of these is still being spoken.
_DANGLING = {
    "a", "an", "the", "of", "to", "in", "on", "at", "for", "with", "about", "from", "by", "into", "between",
    "and", "or", "but", "versus", "vs", "than", "as", "is", "are", "was", "were", "be", "your", "you", "my",
    "our", "their", "this", "that", "these", "those", "how", "what", "why", "when", "which", "who", "if",
    "would", "could", "can", "do", "does", "did", "have", "has", "some", "any", "like", "using", "use",
    "explain", "describe", "me", "us", "through", "um", "uh", "so", "then", "it's", "its",
}
_STOP = _DANGLING | {
    "i", "we", "it", "they", "he", "she", "there", "here", "just", "also", "really", "very", "please", "kind",
    "sort", "tell", "give", "walk", "talk", "share", "know", "think", "want", "let", "let's", "what's", "whats",
    "will", "should", "may", "might", "not", "no", "yes", "okay", "ok", "difference", "between",
}
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#.'_-]*")


def _words(text: str) -> List[str]:
    return [w.strip(".'-") for w in _WORD_RE.findall((text or "").lower())]


def normalize_question(text: Optional[str]) -> str:
    """Comparison form of a question: the question part only, lowercase words, no punctuation. Used for
    preview de-duplication and for the exact-match promotion check, so a final question with a lead-in
    ("Okay, so what is Kafka?") matches the predicted "What is Kafka?"."""
    core = question_core(text or "") or (text or "")
    return " ".join(re.findall(r"[a-z0-9]+", core.lower()))


def question_core(text: str) -> str:
    """The question part of an utterance: from the start of the last sentence that opens like a question
    (filler removed) to the end. Falls back to the last sentence containing "?". Empty if neither."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return ""
    sentences = _SENTENCE_SPLIT_RE.split(clean)
    for i in range(len(sentences) - 1, -1, -1):
        s = sentences[i].strip()
        low = s.lower()
        stripped = _FILLER_RE.sub("", low)
        if stripped and _OPENER_RE.match(stripped):
            offset = len(low) - len(stripped)
            return " ".join([s[offset:]] + [x.strip() for x in sentences[i + 1:]]).strip()
    for i in range(len(sentences) - 1, -1, -1):
        if "?" in sentences[i]:
            s = sentences[i].strip()
            low = s.lower()
            offset = len(low) - len(_FILLER_RE.sub("", low))
            return " ".join([s[offset:]] + [x.strip() for x in sentences[i + 1:]]).strip()
    return ""


def _topic_hint(norm: str, tech: List[str], kws: List[str]) -> Optional[str]:
    tl = {t.lower() for t in tech}
    kl = {k.lower() for k in kws}
    words = set(_words(norm))
    for keys, hint in PATTERN_REGISTRY["predictions"].items():
        if all(k in tl or k in kl or k in words for k in keys):
            return hint
    return None


class PredictiveQuestionEngine:
    """Stateless predictor. Per-socket state (stability, rate limit, de-duplication) lives in PreviewGate."""

    MIN_WORDS = 3

    def predict_from_interim(self, interim_text: str, recent_technologies: Optional[List[str]] = None,
                             stable: bool = False) -> Dict[str, Any]:
        """Predicted question + confidence for interim text. `stable` = the same text was seen on the previous
        interim too (the speaker paused), which makes a complete-looking question more likely complete."""
        if not interim_text:
            return {"predicted": False, "question": "", "confidence": 0.0}
        core = question_core(interim_text)
        if not core:
            return {"predicted": False, "question": "", "confidence": 0.0, "reason": "no_question_start"}
        words = _words(core)
        if len(words) < self.MIN_WORDS:
            return {"predicted": False, "question": "", "confidence": 0.0, "reason": "too_short"}

        norm = transcript_engine.normalize(core)
        tech = transcript_engine.detect_technologies(norm)
        for t in recent_technologies or []:
            if t not in tech:
                tech.append(t)
        kws = transcript_engine.extract_keywords(norm)
        content = [w for w in words if w not in _STOP and not _OPENER_RE.fullmatch(w)]
        ends_q = core.rstrip().endswith("?")
        dangling = words[-1] in _DANGLING and not ends_q

        conf = 0.45
        if len(content) >= 2:
            conf += 0.15
        if len(content) >= 4:
            conf += 0.05
        if tech or kws:
            conf += 0.10
        if ends_q:
            conf += 0.25
        elif stable and len(content) >= 2:
            conf += 0.15
        else:
            conf = min(conf, 0.70)  # still being spoken: preview it, but don't start a provisional answer yet
        if dangling or not content:
            conf = min(conf, 0.40)
        conf = round(min(conf, 0.95), 2)

        question = core[0].upper() + core[1:]
        if not question.rstrip().endswith(("?", ".", "!")):
            question = question.rstrip(" ,;:-") + "?"
        return {
            "predicted": True,
            "question": question,
            "confidence": conf,
            "complete": bool(ends_q or (stable and not dangling and len(content) >= 2)),
            "detected_technologies": tech,
            "detected_keywords": kws,
            "intent": transcript_engine.detect_intent(norm),
            "category": transcript_engine.detect_category(norm),
            "topic_hint": _topic_hint(norm, tech, kws),
            "interim_length": len(words),
        }

    def compute_fingerprint(self, question: str, context: Optional[str] = None, policy_version: int = 1) -> str:
        """SHA256 input fingerprint for the promotion gate (LLD #27): provisional and final must match exactly."""
        raw = f"{normalize_question(question)}|{(context or '').strip()}|{policy_version}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def can_promote_provisional(self, provisional_fingerprint: str, final_question: str,
                                final_context: Optional[str] = None, policy_version: int = 1) -> bool:
        return provisional_fingerprint == self.compute_fingerprint(final_question, final_context, policy_version)


class PreviewGate:
    """Per-socket decision of when a prediction becomes a `question.preview` (LLD #24).

    Sends when the question is new, or when it got more confident, at most once per `min_interval_s`, except
    that crossing into "complete" (provisional territory) is sent at once. Identical interims (Deepgram repeats
    them while the speaker pauses) cost one string compare. Call reset() at the end of each utterance."""

    def __init__(self, min_interval_s: float = 0.6, min_confidence: float = 0.5,
                 engine: Optional[PredictiveQuestionEngine] = None):
        self.min_interval_s = min_interval_s
        self.min_confidence = min_confidence
        self.engine = engine or predictive_engine
        self.reset()
        self.sent = 0
        self.suppressed = 0

    def reset(self) -> None:
        self._last_text = ""
        self._stable = False
        self._last_q = ""
        self._last_conf = 0.0
        self._last_ts = float("-inf")

    def consider(self, text: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Prediction to send for this interim, or None."""
        now = time.monotonic() if now is None else now
        key = " ".join(_words(text))
        if key == self._last_text:
            if self._stable:
                self.suppressed += 1
                return None  # third+ identical interim: nothing can change
            self._stable = True
        else:
            self._last_text = key
            self._stable = False
        if len(key.split()) < PredictiveQuestionEngine.MIN_WORDS:
            return None
        pred = self.engine.predict_from_interim(text, stable=self._stable)
        conf = float(pred.get("confidence") or 0.0)
        if not pred.get("predicted") or conf < self.min_confidence:
            return None
        qn = normalize_question(pred["question"])
        if qn == self._last_q and conf <= self._last_conf:
            self.suppressed += 1
            return None
        crossed_complete = conf >= 0.75 > self._last_conf
        if now - self._last_ts < self.min_interval_s and not crossed_complete:
            self.suppressed += 1
            return None
        self._last_q, self._last_conf, self._last_ts = qn, conf, now
        self.sent += 1
        return pred


predictive_engine = PredictiveQuestionEngine()
