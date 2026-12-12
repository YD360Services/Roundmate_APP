"""PII recognizers and redaction (R6), regex plus checksums. No NER model: Presidio needs spaCy (~500 MB).

Used before text enters the shared pool (public pages, shared Interview Intelligence) and anywhere text could reach
logs. It is NOT applied to a candidate's own resume or notes in their private RAG: answers need those details.

Checksums keep false positives down: a 16-digit order id is not a card unless it passes Luhn, and a 12-digit number
is not an Aadhaar unless it passes Verhoeff.
"""
import re
from typing import Callable, Dict, List, Optional, Tuple

# Order matters: more specific kinds first, so a card number is not first eaten as a phone number.
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL = re.compile(r"\bhttps?://[^\s<>\"']+|\bwww\.[^\s<>\"']+", re.IGNORECASE)
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_AADHAAR = re.compile(r"\b[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}\b")
_SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_PAN = re.compile(r"\b[A-Z]{3}[PCHFATBLJG][A-Z]\d{4}[A-Z]\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
_IPV4 = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
_PHONE = re.compile(r"(?<![\w+])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?)?\d{2,5}(?:[ .-]?\d{2,5}){1,3}(?![\w-])")
_STREET = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|"
    r"Way|Place|Pl|Nagar|Marg)\b\.?")
_DIGIT_RUN = re.compile(r"\b\d{6,}\b")


def luhn_ok(digits: str) -> bool:
    d = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(d) <= 19:
        return False
    total = 0
    for i, n in enumerate(reversed(d)):
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


_VD = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
       [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
       [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
       [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_VP = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
       [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
       [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def verhoeff_ok(digits: str) -> bool:
    d = [int(c) for c in digits if c.isdigit()]
    if len(d) != 12:
        return False
    c = 0
    for i, n in enumerate(reversed(d)):
        c = _VD[c][_VP[i % 8][n]]
    return c == 0


def _iban_ok(s: str) -> bool:
    s = s.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    num = "".join(str(int(ch, 36)) for ch in moved)
    return int(num) % 97 == 1


def _phone_ok(s: str) -> bool:
    digits = "".join(ch for ch in s if ch.isdigit())
    if not 10 <= len(digits) <= 15:
        return False
    if s.startswith("+") or s.startswith("(") or any(ch in s for ch in " .-"):
        return True
    # A bare digit run is a phone only if it looks like a 10-digit mobile/landline, not an epoch or an id.
    return len(digits) == 10 and digits[0] in "23456789"


Recognizer = Tuple[str, "re.Pattern[str]", Optional[Callable[[str], bool]]]
RECOGNIZERS: List[Recognizer] = [
    ("EMAIL", _EMAIL, None),
    ("URL", _URL, None),
    ("IBAN", _IBAN, _iban_ok),
    ("CARD", _CARD, luhn_ok),
    ("AADHAAR", _AADHAAR, verhoeff_ok),
    ("SSN", _SSN, None),
    ("PAN", _PAN, None),
    ("IP", _IPV4, None),
    ("ADDRESS", _STREET, None),
    ("PHONE", _PHONE, _phone_ok),
]


def find_pii(text: str, kinds: Optional[set] = None) -> List[Tuple[str, int, int]]:
    """(kind, start, end) spans, non-overlapping, earlier recognizers win."""
    spans: List[Tuple[str, int, int]] = []
    taken: List[Tuple[int, int]] = []
    for kind, pattern, check in RECOGNIZERS:
        if kinds is not None and kind not in kinds:
            continue
        for m in pattern.finditer(text or ""):
            s, e = m.start(), m.end()
            if any(s < te and e > ts for ts, te in taken):
                continue
            if check is not None and not check(m.group(0)):
                continue
            spans.append((kind, s, e))
            taken.append((s, e))
    spans.sort(key=lambda x: x[1])
    return spans


def redact(text: str, kinds: Optional[set] = None, digit_runs: bool = False) -> Tuple[str, Dict[str, int]]:
    """Replace each PII span with [REDACTED_<KIND>]. `digit_runs` also masks any remaining run of 6+ digits
    (the old shared-Intelligence behaviour, stricter than checksums). Returns the text and counts per kind."""
    counts: Dict[str, int] = {}
    out, last = [], 0
    for kind, s, e in find_pii(text or "", kinds):
        out.append(text[last:s])
        out.append(f"[REDACTED_{kind}]")
        counts[kind] = counts.get(kind, 0) + 1
        last = e
    out.append((text or "")[last:])
    clean = "".join(out)
    if digit_runs:
        clean, n = _DIGIT_RUN.subn("[REDACTED_NUMBER]", clean)
        if n:
            counts["NUMBER"] = counts.get("NUMBER", 0) + n
    return clean, counts
