"""
Loader for the user-facing product guide (backend/app/content/product_guide.md).

That markdown file is the single source of truth for product help: the Support AI
system prompt is built from it, and GET /api/v1/support/guide serves it to the web app.
"""

import re
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel

GUIDE_PATH = Path(__file__).resolve().parent.parent / "content" / "product_guide.md"

_KEYWORDS_RE = re.compile(r"^\s*<!--\s*keywords:\s*(.*?)\s*-->\s*$", re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


class GuideSection(BaseModel):
    id: str
    title: str
    keywords: list[str]
    body: str


class ProductGuide(BaseModel):
    title: str
    sections: list[GuideSection]


def _slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def parse_guide(markdown: str) -> ProductGuide:
    """Split the guide into its H1 title and '## ' sections (preamble comments are dropped)."""
    title = "RoundMate AI"
    sections: list[GuideSection] = []
    current_title: str | None = None
    keywords: list[str] = []
    body_lines: list[str] = []

    def flush() -> None:
        if current_title is None:
            return
        body = _COMMENT_RE.sub("", "\n".join(body_lines)).strip()
        sections.append(
            GuideSection(id=_slugify(current_title), title=current_title, keywords=keywords, body=body)
        )

    for line in markdown.splitlines():
        if line.startswith("# ") and current_title is None and not sections:
            title = line[2:].strip()
        elif line.startswith("## "):
            flush()
            current_title = line[3:].strip()
            keywords = []
            body_lines = []
        elif current_title is not None:
            kw = _KEYWORDS_RE.match(line)
            if kw and not body_lines:
                keywords = [k.strip().lower() for k in kw.group(1).split(",") if k.strip()]
            else:
                body_lines.append(line)
    flush()
    return ProductGuide(title=title, sections=sections)


@lru_cache(maxsize=1)
def load_product_guide() -> ProductGuide:
    return parse_guide(GUIDE_PATH.read_text(encoding="utf-8"))


def render_guide_for_prompt(guide: ProductGuide) -> str:
    """Plain markdown for the LLM: title + numbered sections, no keyword/comment metadata."""
    parts = [f"# {guide.title}"]
    for i, section in enumerate(guide.sections, start=1):
        parts.append(f"## {i}. {section.title}\n{section.body}")
    return "\n\n".join(parts)
