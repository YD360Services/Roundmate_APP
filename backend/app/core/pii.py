"""PII recognizers and redaction: regex plus checksums (R6), and person names via Presidio + spaCy (R9).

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


# ── R9: person names via Presidio + spaCy en_core_web_sm ─────────────────────────────────────────────────────
# Loaded lazily, and meant to run in the CPU child process (app.services.cpu_pool), which exits when idle, so
# spaCy's memory is never held by the web process. Only for text entering the shared pool, never live.

NAME_SCORE_MIN = 0.6
NER_MAX_CHARS = 200_000
# Words spaCy's small model often tags as PERSON in tech text. A span made only of these is not a name.
_NOT_NAMES = frozenset("""
kafka redis spark flask django jenkins ansible terraform kubernetes docker hadoop cassandra elasticsearch kibana
grafana prometheus airflow celery pandas numpy dask ray rust swift julia ruby scala perl dart node react angular
vue svelte nest spring hibernate maven gradle postgres postgresql mongo mongodb neo4j snowflake databricks tableau
looker jira confluence figma heroku vercel render netlify linux ubuntu debian alexa siri cortana gemini claude llama
mistral copilot kotlin java python golang typescript javascript graphql grpc nginx apache tomcat jest pytest selenium
cypress playwright webpack vite babel git github gitlab bitbucket slack zoom leetcode hackerrank sql mysql sqlite
oracle azure aws gcp lambda kinesis dynamo dynamodb bigquery redshift looker sagemaker pytorch tensorflow keras
flink beam storm kafka-streams pulsar rabbitmq zookeeper consul vault istio envoy helm argo load balancer gateway
proxy cache queue broker router scheduler worker cluster shard replica leader follower master primary secondary
""".split())

_ANALYZER: object = None



def _analyzer():
    """Presidio AnalyzerEngine on en_core_web_sm. None when presidio/spaCy or the model isn't installed."""
    global _ANALYZER
    if _ANALYZER is None:
        try:
            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            nlp = NlpEngineProvider(nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
            }).create_engine()
            _ANALYZER = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"])
        except Exception:
            _ANALYZER = False
    return _ANALYZER or None


def _is_name(span: str) -> bool:
    words = [w for w in re.split(r"[\s.'-]+", span) if w]
    if not words or any(ch.isdigit() for ch in span):
        return False
    if span.isupper() and len(span) <= 6:          # acronyms (AWS, SQL, NLP)
        return False
    return not all(w.lower() in _NOT_NAMES for w in words)


def find_names(text: str, keep: Optional[List[str]] = None) -> List[Tuple[int, int]]:
    """(start, end) of person names. Empty when the NER model is unavailable. `keep`: names that are known not
    to be people (the experience's company, companies found in the document); a span inside one is kept."""
    engine = _analyzer()
    if engine is None or not text:
        return []
    sample = text[:NER_MAX_CHARS]
    results = engine.analyze(text=sample, language="en", entities=["PERSON"],  # type: ignore[attr-defined]
                             score_threshold=NAME_SCORE_MIN)
    kept = {k.lower() for k in (keep or []) if k}
    lower_words = set(re.findall(r"\b[a-z][a-z'-]+\b", sample))   # words written in lowercase somewhere

    def plausible(span: str) -> bool:
        if not _is_name(span) or any(span.lower() in k for k in kept):
            return False
        # A one-word "name" that the text also uses in lowercase is an ordinary word ("Rate limiting" / "rate").
        return not (" " not in span.strip() and span.lower() in lower_words)
    spans = sorted({(r.start, r.end) for r in results if plausible(sample[r.start:r.end])})
    merged: List[Tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
        else:
            merged.append((s, e))
    return merged


def redact_with_names(text: str, digit_runs: bool = False,
                      keep: Optional[List[str]] = None) -> Tuple[str, Dict[str, int]]:
    """Checksum recognizers (redact) and then person names. Top-level so the CPU child process can run it.
    counts["NER_UNAVAILABLE"] = 1 when names could not be checked (package or model missing)."""
    clean, counts = redact(text, digit_runs=digit_runs)
    if _analyzer() is None:
        counts["NER_UNAVAILABLE"] = 1
        return clean, counts
    out, last = [], 0
    for s, e in find_names(clean, keep):
        out.append(clean[last:s])
        out.append("[REDACTED_PERSON]")
        counts["PERSON"] = counts.get("PERSON", 0) + 1
        last = e
    out.append(clean[last:])
    return "".join(out), counts
