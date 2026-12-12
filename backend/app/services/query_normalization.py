"""Retrieval query normalization: what is searched, and what the evidence cache is keyed on.

- normalize_query: NFKC, spoken fillers removed ("um", "uh", "you know", a leading "so"/"okay so"),
  whitespace collapsed. The question's meaning and word order are kept.
- cache_key_text: normalize_query, lowercased, punctuation dropped. "What is Kafka?" and "what is kafka"
  share an evidence-cache entry; different questions never do (word order is kept).
- expand_abbreviations: appends the long form of known interview abbreviations (k8s, LB, SDE, CI/CD...),
  so keyword search and embeddings match documents that spell them out. The original words stay.
"""
import re
import unicodedata
from typing import Dict, List

_FILLER_RE = re.compile(r"\b(?:um+|uh+|erm+|hmm+|you know|i mean)\b[,.]?\s*", re.IGNORECASE)
_LEADING_RE = re.compile(r"^\s*(?:(?:okay|ok|alright|all right|so|well|right)[,.]?\s+)+", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^\w\s/+#.-]|(?<!\w)[.-]|[.-](?!\w)")

# Unambiguous in interviews. Keys are lowercase; a key matches as a whole word.
ABBREVIATIONS: Dict[str, str] = {
    "k8s": "kubernetes",
    "lb": "load balancer",
    "db": "database",
    "dbs": "databases",
    "sde": "software development engineer",
    "swe": "software engineer",
    "sre": "site reliability engineering",
    "oop": "object oriented programming",
    "dsa": "data structures and algorithms",
    "ci/cd": "continuous integration continuous delivery",
    "cicd": "continuous integration continuous delivery",
    "ml": "machine learning",
    "dl": "deep learning",
    "nlp": "natural language processing",
    "llm": "large language model",
    "llms": "large language models",
    "rag": "retrieval augmented generation",
    "js": "javascript",
    "ts": "typescript",
    "tdd": "test driven development",
    "ddd": "domain driven design",
    "iac": "infrastructure as code",
    "rbac": "role based access control",
    "sso": "single sign on",
    "cdn": "content delivery network",
    "rps": "requests per second",
    "qps": "queries per second",
    "sla": "service level agreement",
    "slo": "service level objective",
    "etl": "extract transform load",
    "aws": "amazon web services",
    "gcp": "google cloud platform",
    "ec2": "elastic compute cloud",
    "s3": "simple storage service",
    "mq": "message queue",
    "pr": "pull request",
    "prs": "pull requests",
    "ui": "user interface",
    "ux": "user experience",
}
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9/+#]*", re.IGNORECASE)


def normalize_query(query: str) -> str:
    q = unicodedata.normalize("NFKC", query or "")
    q = _LEADING_RE.sub("", q)
    q = _FILLER_RE.sub("", q)
    return " ".join(q.split()).strip()


def cache_key_text(query: str) -> str:
    q = _PUNCT_RE.sub(" ", normalize_query(query).lower())
    return " ".join(q.split())


def expand_abbreviations(query: str) -> str:
    seen: List[str] = []
    lower = (query or "").lower()
    for w in _WORD_RE.findall(lower):
        long_form = ABBREVIATIONS.get(w.lower())
        if long_form and long_form not in lower and long_form not in seen:
            seen.append(long_form)
    return f"{query} {' '.join(seen)}" if seen else query
