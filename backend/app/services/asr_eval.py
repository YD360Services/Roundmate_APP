"""
LLD v1.3 Item 23: word error rate (WER) for the golden transcript corpus.

WER = (substitutions + deletions + insertions) / words in the reference, from a word-level edit
distance after the same normalization on both sides. Used by scripts/eval_asr.py (real recordings
through Deepgram) and by golden_corpus_wer() (the text-only correction corpus).

Normalization (so formatting differences are not counted as recognition errors):
- lowercase; curly quotes -> straight
- "/" and "-" split words ("CI/CD" -> "ci cd", "real-time" -> "real time")
- other punctuation removed, except inside a word: "node.js", "c++", "c#", "don't" stay one word
- filler words (um, uh, erm, hmm, ...) removed on both sides, unless keep_fillers=True
Numbers are not normalized ("three" and "3" count as different words).
"""
import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, Iterable, List, Optional

from app.services.transcript_vocab import correct_transcript_with_confidence

FILLERS = frozenset({"um", "umm", "uh", "uhh", "uhm", "erm", "er", "hmm", "hm", "mm", "mhm", "ah"})

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
_SPLITTERS = re.compile(r"[/\-–—]")
# A word: letters/digits with inner . ' and trailing + or # (c++, c#, node.js, don't).
_WORD = re.compile(r"[a-z0-9]+(?:[.'][a-z0-9]+)*[+#]*")


def normalize_words(text: str, keep_fillers: bool = False) -> List[str]:
    t = (text or "").translate(_QUOTES).lower()
    t = _SPLITTERS.sub(" ", t)
    words = _WORD.findall(t)
    if not keep_fillers:
        words = [w for w in words if w not in FILLERS]
    return words


@dataclass
class WerResult:
    ref_words: int
    hyp_words: int
    substitutions: int
    deletions: int
    insertions: int

    @property
    def errors(self) -> int:
        return self.substitutions + self.deletions + self.insertions

    @property
    def wer(self) -> float:
        if self.ref_words == 0:
            return 0.0 if self.hyp_words == 0 else 1.0
        return self.errors / self.ref_words

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["errors"] = self.errors
        d["wer"] = round(self.wer, 4)
        return d


def align(ref: List[str], hyp: List[str]) -> WerResult:
    """Minimum edit distance between word lists, split into substitutions / deletions / insertions."""
    n, m = len(ref), len(hyp)
    # Each cell = (total, subs, dels, ins) for ref[:i] vs hyp[:j], keeping the fewest total edits.
    # Splits with the same total give the same WER; on a tie min() prefers fewer substitutions.
    prev = [(j, 0, 0, j) for j in range(m + 1)]
    for i in range(1, n + 1):
        cur = [(i, 0, i, 0)] + [(0, 0, 0, 0)] * m
        for j in range(1, m + 1):
            if ref[i - 1] == hyp[j - 1]:
                cur[j] = prev[j - 1]
                continue
            s = prev[j - 1]
            d = prev[j]
            add = cur[j - 1]
            cur[j] = min(
                (s[0] + 1, s[1] + 1, s[2], s[3]),
                (d[0] + 1, d[1], d[2] + 1, d[3]),
                (add[0] + 1, add[1], add[2], add[3] + 1),
            )
        prev = cur
    total, subs, dels, ins = prev[m]
    return WerResult(ref_words=n, hyp_words=m, substitutions=subs, deletions=dels, insertions=ins)


def word_error_rate(reference: str, hypothesis: str, keep_fillers: bool = False) -> WerResult:
    return align(normalize_words(reference, keep_fillers), normalize_words(hypothesis, keep_fillers))


def corpus_wer(results: Iterable[WerResult]) -> Dict[str, Any]:
    """Corpus-level WER: total errors / total reference words (not the mean of per-file WERs)."""
    rs = list(results)
    ref = sum(r.ref_words for r in rs)
    errs = sum(r.errors for r in rs)
    return {
        "files": len(rs),
        "ref_words": ref,
        "errors": errs,
        "substitutions": sum(r.substitutions for r in rs),
        "deletions": sum(r.deletions for r in rs),
        "insertions": sum(r.insertions for r in rs),
        "wer": round(errs / ref, 4) if ref else 0.0,
    }


def term_recall(reference: str, hypothesis: str, terms: Iterable[str]) -> Optional[Dict[str, Any]]:
    """How many technical terms said in the reference also appear in the hypothesis (by count).
    None when the reference contains none of the terms."""
    ref_text = " " + " ".join(normalize_words(reference, keep_fillers=True)) + " "
    hyp_text = " " + " ".join(normalize_words(hypothesis, keep_fillers=True)) + " "
    expected = found = 0
    missed: List[str] = []
    seen = set()
    for term in terms:
        key = " ".join(normalize_words(term, keep_fillers=True))
        if not key or key in seen:
            continue
        seen.add(key)
        n_ref = ref_text.count(f" {key} ")
        if not n_ref:
            continue
        n_hyp = min(n_ref, hyp_text.count(f" {key} "))
        expected += n_ref
        found += n_hyp
        if n_hyp < n_ref:
            missed.append(term)
    if not expected:
        return None
    return {"expected": expected, "found": found, "recall": round(found / expected, 4), "missed": missed}


def correct_utterances(utterances: List[Dict[str, Any]], software: bool) -> str:
    """Apply the live path's correction to each ASR utterance (text + confidence), as websockets.py
    does per final segment, and join the results."""
    out = []
    for u in utterances:
        text = (u.get("transcript") or "").strip()
        if not text:
            continue
        res = correct_transcript_with_confidence(text, software, asr_confidence=float(u.get("confidence", 1.0)))
        out.append(res["corrected_text"])
    return " ".join(out)


def golden_corpus_wer() -> Dict[str, Any]:
    """WER of the text-only golden corpus (transcript_corpus.GOLDEN_CORPUS): raw ASR text vs expected,
    and corrected text vs expected. Shows whether correction lowers or raises WER on known cases."""
    from app.services.transcript_corpus import GOLDEN_CORPUS

    raw_results, corrected_results, cases = [], [], []
    for case in GOLDEN_CORPUS:
        corrected = correct_transcript_with_confidence(
            case["raw"], software=case["software"], asr_confidence=case["confidence"]
        )["corrected_text"]
        r = word_error_rate(case["expected"], case["raw"])
        c = word_error_rate(case["expected"], corrected)
        raw_results.append(r)
        corrected_results.append(c)
        cases.append({"id": case["id"], "raw_wer": round(r.wer, 4), "corrected_wer": round(c.wer, 4)})
    return {"raw": corpus_wer(raw_results), "corrected": corpus_wer(corrected_results), "cases": cases}
