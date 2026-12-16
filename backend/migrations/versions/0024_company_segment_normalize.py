"""Interview Intelligence: one company segment for every spelling of a company.

Contributed experiences were grouped by the lowercased company text, so patterns reported under "Infosys Limited"
were not found for "Infosys". The app now normalizes company segments (accents and punctuation removed, trailing
legal-form words dropped: app.services.interview_intelligence.normalize_company_segment). This migration rewrites
the stored experience companies the same way and rebuilds every pattern from the processed experiences, exactly
as rebuild_segment does (contributor counts, so k-anonymity is unchanged).

Downgrade leaves the data normalized: the original spellings are not kept, and the old code still reads the
normalized values correctly (they are valid lowercased segments).

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-16
"""
import hashlib
import re
import unicodedata
import uuid
from datetime import datetime
from typing import Dict, Sequence, Set, Tuple, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024"
down_revision: Union[str, None] = "0023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copy of the normalization at this revision (migrations must not depend on later app code).
_LEGAL_SUFFIXES = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "corp", "corporation", "co", "company",
    "gmbh", "ag", "sa", "nv", "bv", "pvt", "private", "pte", "srl", "spa", "kk", "oy", "ab", "as", "sas", "sarl",
}
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def _company_segment(value):
    t = unicodedata.normalize("NFKD", value or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    words = [w for w in (_NON_ALNUM.sub("", w) for w in t.split()) if w]
    words = [w for i, w in enumerate(words) if not (w == "and" and 0 < i < len(words) - 1)]
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)[:120].strip() or "all"


def _segment_key(company: str, role: str, stage: str) -> str:
    return hashlib.sha256(f"{company}|{role}|{stage}".encode("utf-8")).hexdigest()[:64]


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "interview_experiences" not in tables or "interview_question_patterns" not in tables:
        return
    exp = sa.table("interview_experiences", sa.column("id"), sa.column("user_id"), sa.column("company"),
                   sa.column("role"), sa.column("stage"), sa.column("topic"), sa.column("question_text"),
                   sa.column("status"))

    # 1. Stored experience companies -> normalized segment.
    for (old,) in bind.execute(sa.select(exp.c.company).distinct()).fetchall():
        if old is None:
            continue
        new = _company_segment(old)
        if new != old:
            bind.execute(sa.update(exp).where(exp.c.company == old).values(company=new))

    # 2. Rebuild every pattern from the processed experiences (same rules as rebuild_segment).
    rows = bind.execute(sa.select(exp.c.id, exp.c.user_id, exp.c.company, exp.c.role, exp.c.stage, exp.c.topic,
                                  exp.c.question_text).where(exp.c.status == "processed")).fetchall()
    agg: Dict[Tuple[str, str, str, str], Dict] = {}
    for r in rows:
        c, ro, st = r.company or "all", r.role or "all", r.stage or "all"
        topic = r.topic or "general"
        for seg in {(c, ro, st), (c, "all", "all"), ("all", ro, "all"), ("all", "all", "all")}:
            a = agg.setdefault(seg + (topic,), {"contributors": set(), "example": r.question_text})
            contributors: Set[str] = a["contributors"]
            contributors.add(r.user_id or f"public:{r.id}")

    bind.execute(sa.text("DELETE FROM interview_question_patterns"))
    if not agg:
        return
    postgres = bind.dialect.name == "postgresql"
    pat = sa.table("interview_question_patterns", sa.column("id", sa.UUID() if postgres else sa.String()),
                   sa.column("segment_key"), sa.column("company"), sa.column("role"), sa.column("stage"),
                   sa.column("topic"), sa.column("source_count"), sa.column("example_question"),
                   sa.column("freshness_at"))
    now = datetime.utcnow()
    op.bulk_insert(pat, [
        {"id": uuid.uuid4() if postgres else str(uuid.uuid4()), "segment_key": _segment_key(c, ro, st),
         "company": c, "role": ro, "stage": st, "topic": topic, "source_count": len(a["contributors"]),
         "example_question": a["example"], "freshness_at": now}
        for (c, ro, st, topic), a in agg.items()
    ])


def downgrade() -> None:
    # Data-only migration; nothing to undo structurally (see the docstring).
    pass
