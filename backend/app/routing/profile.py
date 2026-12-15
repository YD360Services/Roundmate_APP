"""Question profile for routing (target B.4): which kind of question this is and how hard, by rules only.

Built on transcript_intelligence.classify_multi_label_question (no LLM call). Its labels are folded into four
routing types, few enough that the golden set can measure each one:

    coding      coding, debugging
    design      design, exploratory
    behavioral  behavioral, experience_based, hr, opinion_based
    conceptual  conceptual, comparison, technical, clarification (and anything else)

A follow-up ("how do you use it?") takes the type of the question it follows, so it is routed like that one.
Returns labels only; the question text is never stored or logged here.
"""
from typing import Optional, Tuple

ANY = "any"
TYPES = ("coding", "design", "behavioral", "conceptual")
NORMAL, HIGH = "normal", "high"

_FOLD = {
    "coding": "coding", "debugging": "coding",
    "design": "design", "exploratory": "design",
    "behavioral": "behavioral", "experience_based": "behavioral", "hr": "behavioral", "opinion_based": "behavioral",
}
_LONG_QUESTION_WORDS = 25


def _classify(question: str) -> Tuple[str, str, bool]:
    """(routing type, difficulty, is a follow-up by its own wording)."""
    from app.services.transcript_intelligence import transcript_engine as te
    result = te.classify_multi_label_question(question)
    labels = [lbl["label"] for lbl in result.get("labels", [])]
    # Most confident phrase-matched type; "technical" (a technology was named) only when nothing else matched.
    primary = next((lbl for lbl in labels if lbl not in ("follow_up", "technical")), "technical")
    norm = te.normalize(question)
    difficulty = te.estimate_difficulty(result.get("technologies") or [], te.detect_intent(norm),
                                        te.extract_keywords(norm))
    return _FOLD.get(primary, "conceptual"), difficulty, result.get("primary_label") == "follow_up"


def question_profile(question: str, previous_question: Optional[str] = None) -> Tuple[str, str]:
    """(question_type, complexity) for the router. Never raises: unknown input gives ("any", "normal")."""
    q = (question or "").strip()
    if not q:
        return ANY, NORMAL
    try:
        qtype, difficulty, followup = _classify(q)
        if previous_question and previous_question.strip() and previous_question.strip() != q:
            from app.services.context_orchestrator import context_orchestrator
            if followup or context_orchestrator.is_followup(q):
                qtype, prev_difficulty, _ = _classify(previous_question)
                if prev_difficulty == "Hard":
                    difficulty = "Hard"
        complexity = HIGH if (difficulty == "Hard" or qtype == "design"
                              or len(q.split()) >= _LONG_QUESTION_WORDS) else NORMAL
        return qtype, complexity
    except Exception:
        return ANY, NORMAL
