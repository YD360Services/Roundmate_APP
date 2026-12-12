"""Near-duplicate detection for retrieved chunks (R8).

Retrieval-time, not index-time: the same notes uploaded twice stay stored once per document, so deleting one
copy never removes the other's content. When both copies are retrieved, only the better-ranked one is kept.

Similarity is the Jaccard overlap of word 3-shingles, computed exactly on the candidate pool (at most a few
dozen chunks, about 0.1 ms each pair). Text is compared without its "[heading path]" prefix, so the same
paragraph under two different file names still counts as a duplicate.
"""
import re
from typing import Any, Dict, FrozenSet, List

NEAR_DUP_THRESHOLD = 0.8
_WORD_RE = re.compile(r"[a-z0-9]+")
_PATH_RE = re.compile(r"^\[[^\]\n]*\]\s*")


def shingles(text: str, k: int = 3) -> FrozenSet[str]:
    words = _WORD_RE.findall(_PATH_RE.sub("", text or "").lower())
    if len(words) < k:
        return frozenset([" ".join(words)]) if words else frozenset()
    return frozenset(" ".join(words[i:i + k]) for i in range(len(words) - k + 1))


def jaccard(a: FrozenSet[str], b: FrozenSet[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def collapse(hits: List[Dict[str, Any]], threshold: float = NEAR_DUP_THRESHOLD,
             field: str = "text") -> List[Dict[str, Any]]:
    """Keep hits in order, dropping any whose text is a near-duplicate of a hit already kept."""
    kept: List[Dict[str, Any]] = []
    kept_sh: List[FrozenSet[str]] = []
    for h in hits:
        sh = shingles(str(h.get(field) or ""))
        if any(jaccard(sh, other) >= threshold for other in kept_sh):
            continue
        kept.append(h)
        kept_sh.append(sh)
    return kept
