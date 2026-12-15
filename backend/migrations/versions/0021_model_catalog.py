"""Model catalog: admin-managed models the apps offer (Auto / Manual picker).

One row per model name the apps send (alias): provider, the provider's own model id, display name, caption, whether
Auto may route to it, and whether it is shown. Seeded with the seven models the apps offer today, with the same
name -> model mappings the backend already uses, so nothing changes until an admin edits the catalog.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-15
"""
import uuid
from datetime import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SEED = [
    # alias, provider, real model id, display name, caption
    ("gemini-4-carbon", "google", "gemini-3.8-flash", "Gemini 4 Carbon",
     "Zero-budget thinking, ultra-low latency live interview answers"),
    ("gpt-6.3-astra", "openai", "gpt-6.1-terra", "GPT 6.3 Astra", "Deep reasoning, complex architecture & coding"),
    ("gemini-3.8-flash", "google", "gemini-3.5-flash-lite", "Gemini 3.8 Flash", "Ultra-lightweight, rapid token delivery"),
    ("claude-fable-5.2", "anthropic", "claude-sonnet-5-5", "Claude Fable 5.2",
     "High-accuracy technical explanations and behavioral STAR responses"),
    ("gpt-6.2-sol", "openai", "gpt-6-luna", "GPT-6.2 Sol", "Fast, balanced conversational responses"),
    ("claude-opus-5-5", "anthropic", "claude-haiku-5-5", "Claude Opus 5.5", "Lightweight Anthropic fallback model"),
    ("openai/gpt-oss-20b", "groq", "openai/gpt-oss-120b", "GPT OSS 20B",
     "Hardware-accelerated LPU fallback (sub-200ms TTFT)"),
]


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "model_catalog" in set(insp.get_table_names()):
        return
    table = op.create_table(
        "model_catalog",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("alias", sa.String(100), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("real_model_id", sa.String(100), nullable=False),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("caption", sa.String(200), nullable=False, server_default=""),
        sa.Column("in_auto", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("alias", name="uq_model_catalog_alias"),
    )
    now = datetime.utcnow()
    postgres = op.get_bind().dialect.name == "postgresql"
    if not postgres:
        # SQLite (local/tests): the app's GUID type stores the dashed text form, so seed that form too
        # (sa.UUID would write 32 bare hex digits, which lookups by id then miss).
        table = sa.table("model_catalog", *[sa.column(c.name, sa.String() if c.name == "id" else c.type)
                                            for c in table.columns])
    op.bulk_insert(table, [
        {"id": uuid.uuid4() if postgres else str(uuid.uuid4()), "alias": a, "provider": p, "real_model_id": r, "display_name": d, "caption": c,
         "in_auto": True, "is_active": True, "sort_order": i + 1, "created_at": now, "updated_at": now}
        for i, (a, p, r, d, c) in enumerate(SEED)
    ])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "model_catalog" in set(insp.get_table_names()):
        op.drop_table("model_catalog")
