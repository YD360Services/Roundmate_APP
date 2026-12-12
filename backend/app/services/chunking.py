"""Ingestion text processing (R3): normalisation, noise removal, structure-aware token chunking, parents, dedupe.

Pipeline, all pure Python and deterministic (no model calls, safe to run in the ingestion job):

1. normalize_text: Unicode NFKC (also unfolds ligatures such as "ﬁ"), control characters removed, words hyphenated
   across a line break re-joined, bullet glyphs turned into "- ", spaces collapsed, blank-line runs capped at one.
2. remove_noise: drops page-number lines ("Page 2 of 3", "- 4 -", "7") and header/footer lines that repeat on
   three or more pages (digits ignored, so "Resume - page 1" and "Resume - page 2" count as the same line).
3. split_sections: finds headings (Markdown "#", known resume/JD section names, short ALL-CAPS lines, short lines
   ending in ":") and keeps the heading path ("Experience > Northwind Payments").
4. chunk_document: recursive split of each section to a token budget, by paragraph, then line, then sentence, then
   words, with a sentence-aligned token overlap between neighbouring chunks of the same section. Each chunk's text
   starts with its heading path, which helps both keyword and vector search ("[Experience > Northwind] ...").
   Each section (bounded in size) is also a parent: small chunks are searched, the parent can be put in context.
5. Content hash per chunk (normalised body), so exact duplicates are skipped within an owner's corpus.

Token counts use app.core.tokens (calibrated estimator; no tiktoken, see R1).
"""
import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.core.tokens import count_tokens

CHUNKER_VERSION = "structured-v1"
CHILD_MAX_TOKENS = 160          # small enough to be specific, big enough to hold a whole thought
CHILD_OVERLAP_TOKENS = 30       # carried over at sentence boundaries, inside a section only
PARENT_MAX_TOKENS = 700         # a section larger than this becomes several parents
MIN_CHUNK_TOKENS = 25           # a smaller paragraph or piece is merged into its neighbour

_BULLETS = "•●○◦▪▫■□‣⁃∙·➢➤►▶✓✔✗*"
_BULLET_RE = re.compile(r"^\s*[" + re.escape(_BULLETS) + r"]\s*")
_DASH_BULLET_RE = re.compile(r"^\s*[–—]\s+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‍﻿]")
_HYPHEN_BREAK_RE = re.compile(r"([a-z])-\n([a-z])")
_SPACES_RE = re.compile(r"[ \t ]+")
_PAGE_LINE_RE = re.compile(r"^\s*(?:page\s*)?[-–—]?\s*\d{1,4}\s*(?:(?:of|/)\s*\d{1,4})?\s*[-–—]?\s*$", re.I)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")

# Section names common in resumes, job descriptions and notes (matched case-insensitively, whole line).
_KNOWN_SECTIONS = {
    "summary", "profile", "professional summary", "about", "about me", "objective", "experience",
    "work experience", "professional experience", "employment", "employment history", "projects",
    "selected projects", "key projects", "skills", "technical skills", "core skills", "education",
    "certifications", "certificates", "awards", "achievements", "publications", "languages", "interests",
    "volunteering", "responsibilities", "requirements", "qualifications", "nice to have", "benefits",
    "about the role", "about the team", "what you will do", "what you'll do", "who you are", "interview process",
}


@dataclass
class Section:
    path: List[str]
    text: str


@dataclass
class Chunk:
    text: str                    # what is stored and searched: "[heading path] body"
    body: str                    # the body alone (dedupe hash, overlap)
    section_path: str
    parent_index: int            # index into ChunkedDocument.parents
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.content_hash:
            self.content_hash = content_hash(self.body)


@dataclass
class ChunkedDocument:
    chunks: List[Chunk] = field(default_factory=list)
    parents: List[Tuple[str, str]] = field(default_factory=list)    # (section_path, text)


def content_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.lower().split()).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 1-2. normalisation and noise

def normalize_text(text: str) -> str:
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    t = _CTRL_RE.sub("", t)
    t = _HYPHEN_BREAK_RE.sub(r"\1\2", t)
    lines = []
    for line in t.split("\n"):
        line = _BULLET_RE.sub("- ", line)
        line = _DASH_BULLET_RE.sub("- ", line)
        lines.append(_SPACES_RE.sub(" ", line).strip())
    t = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def remove_noise(text: str) -> str:
    lines = text.split("\n")
    shape = [re.sub(r"\d+", "#", ln.lower()) for ln in lines]
    counts: dict = {}
    for s, ln in zip(shape, lines):
        if 4 <= len(ln) <= 100:
            counts[s] = counts.get(s, 0) + 1
    keep = []
    for s, ln in zip(shape, lines):
        if ln and _PAGE_LINE_RE.match(ln):
            continue
        # Repeated running header/footer. Bullets and headings can repeat legitimately, so they are kept.
        if counts.get(s, 0) >= 3 and not ln.startswith("- ") and not _is_heading(ln)[0]:
            continue
        keep.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()


# ---------------------------------------------------------------- 3. structure

def _is_heading(line: str) -> Tuple[bool, int, str]:
    """(is heading, level, title). Level 1 = top section; Markdown depth gives deeper levels."""
    s = line.strip()
    if not s or len(s) > 80:
        return False, 0, ""
    m = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", s)
    if m:
        return True, len(m.group(1)), m.group(2).strip()
    bare = s.rstrip(":").strip()
    if bare.lower() in _KNOWN_SECTIONS:
        return True, 1, bare.title() if bare.isupper() else bare
    words = bare.split()
    if s.startswith("- ") or not words or len(words) > 6:
        return False, 0, ""
    letters = [c for c in bare if c.isalpha()]
    if len(letters) >= 3 and all(c.isupper() for c in letters) and not s.endswith("."):
        return True, 1, bare.title() if len(bare) > 3 else bare
    if s.endswith(":") and len(words) <= 5 and words[0][:1].isupper():
        return True, 2, bare
    return False, 0, ""


def split_sections(text: str) -> List[Section]:
    sections: List[Section] = []
    stack: List[Tuple[int, str]] = []
    buf: List[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append(Section([t for _, t in stack], body))
        buf.clear()

    for line in text.split("\n"):
        is_h, level, title = _is_heading(line)
        if is_h:
            flush()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
        else:
            buf.append(line)
    flush()
    return sections


# ---------------------------------------------------------------- 4. chunking

def _sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]


def _split_to_budget(text: str, budget: int) -> List[str]:
    """Recursive: paragraphs, then lines, then sentences, then words. Pieces are packed up to the budget."""
    if count_tokens(text) <= budget:
        return [text]
    for sep, parts in (("\n\n", text.split("\n\n")), ("\n", text.split("\n")), (" ", _sentences(text))):
        parts = [p.strip() for p in parts if p.strip()]
        if len(parts) > 1:
            out: List[str] = []
            cur = ""
            for p in parts:
                for piece in _split_to_budget(p, budget):
                    cand = f"{cur}{sep}{piece}" if cur else piece
                    if cur and count_tokens(cand) > budget:
                        out.append(cur)
                        cur = piece
                    else:
                        cur = cand
            if cur:
                out.append(cur)
            return out
    words = text.split()
    out, cur_words = [], []
    for w in words:
        cur_words.append(w)
        if count_tokens(" ".join(cur_words)) >= budget:
            out.append(" ".join(cur_words))
            cur_words = []
    if cur_words:
        out.append(" ".join(cur_words))
    return out


def _tail_overlap(text: str, max_tokens: int) -> str:
    """The last whole sentences of a chunk that fit in max_tokens (nothing if even one sentence is too long)."""
    tail: List[str] = []
    for s in reversed(_sentences(text)):
        if count_tokens(" ".join([s] + tail)) > max_tokens:
            break
        tail.insert(0, s)
    return " ".join(tail)


def _pieces(parent_text: str, max_tokens: int) -> List[Tuple[str, int]]:
    """Paragraphs are boundaries: each stays whole if it fits, a long one is split by lines, then sentences, then
    words. Only small paragraphs (a heading-less one-liner, a short bullet list) are merged with a neighbour.
    Returns (piece, paragraph index); pieces of the same paragraph share the index."""
    out: List[Tuple[str, int]] = []
    split: set = set()
    for pi, para in enumerate(p.strip() for p in parent_text.split("\n\n")):
        if not para:
            continue
        subs = [para] if count_tokens(para) <= max_tokens else _split_to_budget(para, max_tokens)
        if len(subs) > 1:
            split.add(pi)
        out.extend((sub, pi) for sub in subs)
    merged: List[Tuple[str, int]] = []
    for text, pi in out:
        if merged:
            prev, prev_pi = merged[-1]
            small, prev_small = count_tokens(text) < MIN_CHUNK_TOKENS, count_tokens(prev) < MIN_CHUNK_TOKENS
            joined = count_tokens(prev + "\n" + text)
            # A small tail of a split paragraph goes back into its own paragraph (up to 25% over budget).
            if pi == prev_pi and small and joined <= max_tokens * 1.25:
                merged[-1] = (prev + " " + text, pi)
                continue
            # Small whole paragraphs (one-liners, short lists) group with a neighbouring whole paragraph.
            if pi != prev_pi and (small or prev_small) and pi not in split and prev_pi not in split \
                    and joined <= max_tokens:
                merged[-1] = (prev + "\n" + text, pi)
                continue
        merged.append((text, pi))
    return merged


def chunk_document(text: str, max_tokens: int = CHILD_MAX_TOKENS, overlap_tokens: int = CHILD_OVERLAP_TOKENS,
                   parent_max_tokens: int = PARENT_MAX_TOKENS) -> ChunkedDocument:
    doc = ChunkedDocument()
    clean = remove_noise(normalize_text(text))
    if not clean:
        return doc
    seen: set = set()
    for sec in split_sections(clean):
        path = " > ".join(sec.path)
        prefix = f"[{path}] " if path else ""
        for parent_text in _split_to_budget(sec.text, parent_max_tokens):
            doc.parents.append((path, parent_text))
            p_idx = len(doc.parents) - 1
            prev, prev_pi = "", -1
            for piece, pi in _pieces(parent_text, max_tokens):
                body = piece
                # Overlap only where one paragraph was cut in two, so a thought that spans the cut is in both
                # chunks. Across paragraphs it would only mix topics.
                if pi == prev_pi and overlap_tokens > 0:
                    carry = _tail_overlap(prev, overlap_tokens)
                    if carry and not piece.startswith(carry):
                        body = carry + " " + piece
                prev, prev_pi = piece, pi
                ch = Chunk(text=prefix + body, body=body, section_path=path, parent_index=p_idx)
                if ch.content_hash in seen:            # exact duplicate inside this document
                    continue
                seen.add(ch.content_hash)
                doc.chunks.append(ch)
    return doc


_LOC_WORD_RE = re.compile(r"[a-z0-9]+")
_LOC_WINDOW = 6


def _loc_words(text: str) -> List[str]:
    return _LOC_WORD_RE.findall(normalize_text(text).lower())


class PageLocator:
    """Finds which PDF page(s) a chunk came from, by matching its first and last words against each page's
    normalised text. Pages are 1-based. Returns None when the words can't be found (OCR, heavy reflow)."""

    def __init__(self, pages: List[str]):
        self._pages = [" " + " ".join(_loc_words(p)) + " " for p in pages]

    def _find(self, windows: List[List[str]]) -> Optional[int]:
        for w in windows:
            needle = " " + " ".join(w) + " "
            for i, page in enumerate(self._pages):
                if needle in page:
                    return i + 1
        return None

    def locate(self, body: str) -> Optional[Tuple[int, int]]:
        words = _loc_words(body)
        if len(words) < 3 or not self._pages:
            return None
        n = min(_LOC_WINDOW, len(words))
        heads = [words[k:k + n] for k in range(0, max(1, min(len(words) - n + 1, 4)))]
        tails = [words[len(words) - n - k:len(words) - k] for k in range(0, max(1, min(len(words) - n + 1, 4)))]
        found = [p for p in (self._find(heads), self._find(tails)) if p is not None]
        if not found:
            return None
        return (min(found), max(found))


def legacy_chunks(text: str) -> List[str]:
    """The previous chunker (paragraph packing to 600 characters), kept for RAG_CHUNKER=legacy and comparison."""
    from app.services.rag_service import RAGService
    return RAGService.chunk_text(text)


def chunker_version(name: Optional[str]) -> str:
    return CHUNKER_VERSION if (name or "structured") == "structured" else "legacy-600c"
