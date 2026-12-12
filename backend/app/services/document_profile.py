"""Rules-first document profiling (R6): type, language, companies, roles, skills, years. No LLM call, no model file.

Runs in the ingestion job, so it never touches the live answer path. The result is stored in each chunk's metadata
(`profile`), which context assembly uses to boost chunks about the session's company or role (R5).

Language detection is a stopword and script count, not fastText: fastText's small model is a 1 MB download, and
for now we only need to tell English from everything else. "und" means not sure.
"""
import re
from collections import Counter
from typing import Dict, List, Tuple, cast

from app.schemas.ingestion import DocType, DocumentProfile

_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

# Signals per type: (pattern, weight). Patterns are matched case-insensitively against the whole document.
_TYPE_SIGNALS: Dict[str, List[Tuple[str, float]]] = {
    "resume": [
        (r"^\s*(work |professional )?experience\s*:?\s*$", 2.0), (r"^\s*education\s*:?\s*$", 2.0),
        (r"^\s*(technical )?skills\s*:?\s*$", 1.5), (r"^\s*(summary|profile|objective)\s*:?\s*$", 1.0),
        (r"\b(b\.?tech|b\.?e\.|m\.?tech|b\.?sc|m\.?sc|bachelor|master)'?s?\b", 1.0), (r"\bcgpa|\bgpa\b", 1.0),
        (r"\b(19|20)\d\d\s*[-–]\s*((19|20)\d\d|present|current)\b", 1.5), (r"\blinkedin\.com/in/", 1.0),
    ],
    "job_description": [
        (r"\bresponsibilities\b", 1.5), (r"\b(requirements|qualifications)\b", 1.5),
        (r"\bwhat you('|’)ll do\b", 2.0), (r"\bwe are looking for\b", 2.0), (r"\byou will\b", 1.0),
        (r"\b(nice to have|preferred qualifications|must have)\b", 1.5), (r"\bequal opportunity\b", 1.5),
        (r"\babout the role\b", 2.0), (r"\b\d\+?\s*years of experience\b", 1.0),
    ],
    "question_bank": [
        (r"^\s*(q\d*[:.)]|question\s*\d*[:.)])", 2.0), (r"\?\s*$", 0.3), (r"^\s*(a\d*[:.)]|answer\s*[:.)])", 1.5),
        (r"\b(practice|mock) (questions?|answers?)\b", 1.5), (r"prepared answer:", 2.0),
    ],
    "interview_experience": [
        (r"\b(first|second|third|final|technical|hr|onsite|phone) (round|screen)\b", 2.0),
        (r"\binterviewer (asked|wanted)\b", 2.0), (r"\bi was asked\b", 2.0), (r"\b(got|received) (an )?offer\b", 1.5),
        (r"\binterview (process|experience)\b", 1.5), (r"\brejected\b", 0.5),
    ],
    "technical_doc": [
        (r"```", 1.5), (r"\b(api|endpoint|function|class|module|schema|latency|throughput)\b", 0.3),
        (r"\b(def|return|import|const|async|await)\b", 0.5), (r"^\s*#{1,3} ", 0.5),
        (r"\b(o\(n( log n)?\)|time complexity|space complexity)\b", 1.0),
    ],
}
_COMPILED = {t: [(re.compile(p, re.IGNORECASE | re.MULTILINE), w) for p, w in sigs] for t, sigs in _TYPE_SIGNALS.items()}

_STOPWORDS = {
    "en": "the and of to in is that for it with as on was are be this by you at have from or an not but we they".split(),
    "es": "el la de que y en los se del las por un para con una su al lo como más pero sus le ya o este".split(),
    "fr": "le la les de des et en un une du est que qui dans pour pas sur au par plus ne se ce avec il".split(),
    "de": "der die und in den von zu das mit sich des auf für ist im dem nicht ein eine als auch es an".split(),
    "pt": "o a de que e do da em um para com não uma os no se na por mais as dos como mas foi ao".split(),
    "nl": "de het een en van in is dat op te zijn met voor niet aan er om ook als bij maar door".split(),
    "it": "il di che e la per un in non una sono mi si ma lo ha le con ti questo della del".split(),
}
_STOP_SETS = {k: set(v) for k, v in _STOPWORDS.items()}
_SCRIPTS = [("hi", 0x0900, 0x097F), ("ta", 0x0B80, 0x0BFF), ("te", 0x0C00, 0x0C7F), ("kn", 0x0C80, 0x0CFF),
            ("ml", 0x0D00, 0x0D7F), ("bn", 0x0980, 0x09FF), ("ar", 0x0600, 0x06FF), ("ru", 0x0400, 0x04FF),
            ("zh", 0x4E00, 0x9FFF), ("ja", 0x3040, 0x30FF), ("ko", 0xAC00, 0xD7AF)]

_ROLE = re.compile(
    r"\b((?:senior|sr\.?|junior|jr\.?|staff|principal|lead|associate)?\s*"
    r"(?:software|backend|back-end|frontend|front-end|full[- ]?stack|data|ml|machine learning|devops|site reliability|"
    r"platform|cloud|mobile|android|ios|qa|test|security|product|program|engineering)\s+"
    r"(?:engineer|developer|scientist|analyst|manager|architect|intern|sde)(?:\s+(?:i{1,3}|iv|\d))?|sde\s*-?\s*(?:i{1,3}|\d)|"
    r"(?:product|program|engineering|project) manager)\b", re.IGNORECASE)
_COMPANY_CTX = re.compile(
    r"\b(?:at|@|joined|join|for|interview(?:ed|ing)? (?:at|with)|company:)[ \t]+"
    r"([A-Z][A-Za-z0-9&\-]*(?:[ \t]+[A-Z][A-Za-z0-9&\-]*){0,2})")
_COMPANY_STOP = {"The", "This", "That", "We", "Our", "My", "I", "A", "An", "Present", "Current", "Google Docs", "Monday",
                 "Tuesday", "Wednesday", "Thursday", "Friday", "January", "February", "March", "April", "May", "June",
                 "July", "August", "September", "October", "November", "December", "Scale", "Least", "Most", "Work",
                 "Home", "Least One", "Times", "Speed"}
_YEAR = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")
_SKILLS = [
    "python", "java", "javascript", "typescript", "go", "golang", "rust", "c++", "c#", "kotlin", "swift", "ruby",
    "php", "scala", "sql", "postgresql", "postgres", "mysql", "mongodb", "redis", "kafka", "rabbitmq", "elasticsearch",
    "docker", "kubernetes", "terraform", "aws", "gcp", "azure", "react", "angular", "vue", "node.js", "django",
    "fastapi", "flask", "spring", "graphql", "grpc", "rest", "microservices", "spark", "airflow", "pandas", "pytorch",
    "tensorflow", "linux", "git", "ci/cd", "system design", "distributed systems", "machine learning", "llm", "rag",
]
_SKILL_SET = set(_SKILLS)
_SKILL_RES = [(s, re.compile(r"(?<![\w+#])" + re.escape(s) + r"(?![\w+#])", re.IGNORECASE)) for s in _SKILLS]


def classify(text: str) -> Tuple[str, float]:
    sample = (text or "")[:20000]
    scores = {t: sum(w * min(len(p.findall(sample)), 5) for p, w in sigs) for t, sigs in _COMPILED.items()}
    best, top = max(scores.items(), key=lambda kv: kv[1])
    total = sum(scores.values())
    if top < 2.0:
        return "notes", 0.5            # no type has enough signal; "notes" is the safe default
    return best, round(top / total, 2)


def detect_language(text: str) -> Tuple[str, float]:
    sample = (text or "")[:5000]
    letters = [ch for ch in sample if ch.isalpha()]
    if len(letters) < 20:
        return "und", 0.0
    for code, lo, hi in _SCRIPTS:
        n = sum(1 for ch in letters if lo <= ord(ch) <= hi)
        if n / len(letters) > 0.3:
            return code, round(min(1.0, n / len(letters) + 0.2), 2)
    words = [w.lower() for w in _WORD.findall(sample)]
    if len(words) < 8:
        return "und", 0.0
    hits = {code: sum(1 for w in words if w in stops) for code, stops in _STOP_SETS.items()}
    best, n = max(hits.items(), key=lambda kv: kv[1])
    second = sorted(hits.values())[-2]
    if n < 3 or n < 1.5 * max(second, 1):
        return "und", 0.0
    return best, round(min(1.0, n / max(len(words) * 0.25, 1)), 2)


def _companies(text: str) -> List[str]:
    found: Counter = Counter()
    for m in _COMPANY_CTX.finditer(text[:20000]):
        name = m.group(1).strip(" .-")
        if name in _COMPANY_STOP or len(name) < 2 or name.isupper() and len(name) > 6 or \
                name.lower() in _SKILL_SET or _ROLE.fullmatch(name) or name.upper() in ("SDE", "SWE", "SDET"):
            continue
        found[name] += 1
    return [n for n, _ in found.most_common(10)]


def _roles(text: str) -> List[str]:
    found: Counter = Counter()
    for m in _ROLE.finditer(text[:20000]):
        found[" ".join(m.group(1).split()).title()] += 1
    return [r for r, _ in found.most_common(10)]


def profile(text: str) -> DocumentProfile:
    doc_type, conf = classify(text)
    lang, lconf = detect_language(text)
    sample = (text or "")[:20000]
    skills = [s for s, rx in _SKILL_RES if rx.search(sample)][:40]
    years = sorted({int(y) for y in _YEAR.findall(sample)})[:20]
    return DocumentProfile(doc_type=cast(DocType, doc_type), doc_type_confidence=conf, language=lang, language_confidence=lconf,
                           companies=_companies(sample), roles=_roles(sample), skills=skills, years=years)
