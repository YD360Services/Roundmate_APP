"""Token counting for context budgets, without loading a tokenizer.

tiktoken's vocabularies cost 56 MB (cl100k_base) to 91 MB (o200k_base) of RAM per process, download on first
use, and only match OpenAI models anyway (Gemini, Claude and Groq models tokenize differently). This
estimator splits text the way BPE tokenizers roughly do: a short word is one token, a long word is one token
per 8 letters, digit runs are one token per 3 digits, punctuation runs one per 3 characters.
Calibrated against o200k_base on this repo's docs, code and golden answers (2026-12-11): mean error 4.7%,
worst 17%, versus 10.8% / 32% for characters / 4. tests/test_tokens.py keeps it within those bounds.
"""
import math
import re
from typing import List, Tuple

_PIECE = re.compile(r"[A-Za-z]+|\d+|[^\sA-Za-z\d]+")
_WORD_LETTERS = 8
_DIGITS = 3
_PUNCT = 3


def _piece_tokens(p: str) -> int:
    c = p[0]
    if c.isascii() and c.isalpha():
        return 1 if len(p) <= _WORD_LETTERS else math.ceil(len(p) / _WORD_LETTERS)
    if c.isdigit():
        return math.ceil(len(p) / _DIGITS)
    # Punctuation, and non-Latin scripts (which tokenize at roughly one token per 1-2 characters).
    if c.isascii():
        return math.ceil(len(p) / _PUNCT)
    return math.ceil(len(p) / 1.5)


def count_tokens(text: str) -> int:
    if not text:
        return 0
    return sum(_piece_tokens(m.group(0)) for m in _PIECE.finditer(text))


def _boundaries(text: str) -> List[Tuple[int, int]]:
    """(end offset, tokens so far) after each piece."""
    out, n = [], 0
    for m in _PIECE.finditer(text):
        n += _piece_tokens(m.group(0))
        out.append((m.end(), n))
    return out


def trim_to_tokens(text: str, max_tokens: int, keep_tail: bool = False, marker: str = "…") -> str:
    """Cut `text` at a word boundary so it fits `max_tokens` (the marker counts as one token).
    keep_tail=True keeps the end (conversation history); otherwise the beginning (documents)."""
    if count_tokens(text) <= max_tokens:
        return text
    if max_tokens <= 1:
        return ""
    budget = max_tokens - 1
    if not keep_tail:
        cut = 0
        for end, n in _boundaries(text):
            if n > budget:
                break
            cut = end
        return text[:cut].rstrip() + marker
    total = count_tokens(text)
    start = len(text)
    for end, n in _boundaries(text):
        if total - n <= budget:
            start = end
            break
    return marker + text[start:].lstrip()
