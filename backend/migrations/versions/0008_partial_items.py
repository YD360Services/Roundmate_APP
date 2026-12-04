"""Schema for the partial-item fixes (2026-12-04).

- users.active_session_expires_at: sliding expiry for the per-login session token, which is now
  stored as a SHA-256 hash (LLD #6). Existing plaintext tokens keep working and are hashed on first use.
- answer_generations.validation_status: result of the deterministic first-person-claim check (LLD #15).
- transcript_segments.correction_reason / correction_json: correction provenance (LLD #22).
- conversation_turns.resolution_json: pronoun/follow-up resolution confidence and evidence (LLD #29).
- plan_limits: per-plan usage limits as data (LLD #60), seeded with all-NULL rows for the known
  plans and "*" (default), so nothing changes until an admin sets values.
- ai_token_usage.generation_id becomes unique (LLD #14) so a retried write cannot double-bill. Skipped,
  with the plain index kept, if duplicate rows already exist; dedupe them and re-run to enforce it.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _cols(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> dict:
    return {i["name"]: i for i in sa.inspect(op.get_bind()).get_indexes(table)}


_USAGE_UQ = "uq_ai_token_usage_generation_id"
_SEED_PLANS = (
    "*", "Free", "Free Plan", "Pro Plan", "2 Tokens Pack", "3 Tokens Pack", "Weekly Plan",
    "Yearly Plan", "Lifetime Plan", "Unlimited Plan", "Support Tier", "Admin Tier (Lifetime)",
)


def upgrade() -> None:
    if "active_session_expires_at" not in _cols("users"):
        op.add_column("users", sa.Column("active_session_expires_at", sa.DateTime(), nullable=True))
    if "validation_status" not in _cols("answer_generations"):
        op.add_column("answer_generations", sa.Column("validation_status", sa.String(20), nullable=True))
    seg_cols = _cols("transcript_segments")
    if "correction_reason" not in seg_cols:
        op.add_column("transcript_segments", sa.Column("correction_reason", sa.String(120), nullable=True))
    if "correction_json" not in seg_cols:
        op.add_column("transcript_segments", sa.Column("correction_json", sa.Text(), nullable=True))
    if "resolution_json" not in _cols("conversation_turns"):
        op.add_column("conversation_turns", sa.Column("resolution_json", sa.Text(), nullable=True))
    if "plan_limits" not in sa.inspect(op.get_bind()).get_table_names():
        plan_limits = op.create_table(
            "plan_limits",
            sa.Column("plan_name", sa.String(100), primary_key=True),
            sa.Column("daily_audio_minutes", sa.Integer(), nullable=True),
            sa.Column("daily_answers", sa.Integer(), nullable=True),
            sa.Column("max_concurrent_sockets", sa.Integer(), nullable=True),
            sa.Column("max_session_minutes", sa.Integer(), nullable=True),
            sa.Column("updated_by", sa.String(255), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.bulk_insert(plan_limits, [{"plan_name": p} for p in _SEED_PLANS])
    if _USAGE_UQ not in _indexes("ai_token_usage"):
        dupes = op.get_bind().execute(sa.text(
            "SELECT 1 FROM ai_token_usage WHERE generation_id IS NOT NULL "
            "GROUP BY generation_id HAVING COUNT(*) > 1 LIMIT 1"
        )).first()
        if dupes is None:
            op.create_index(_USAGE_UQ, "ai_token_usage", ["generation_id"], unique=True)


def downgrade() -> None:
    if "plan_limits" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("plan_limits")
    if _USAGE_UQ in _indexes("ai_token_usage"):
        op.drop_index(_USAGE_UQ, table_name="ai_token_usage")
    with op.batch_alter_table("conversation_turns") as batch:
        batch.drop_column("resolution_json")
    with op.batch_alter_table("transcript_segments") as batch:
        batch.drop_column("correction_json")
        batch.drop_column("correction_reason")
    with op.batch_alter_table("answer_generations") as batch:
        batch.drop_column("validation_status")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("active_session_expires_at")
