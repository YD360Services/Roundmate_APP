"""Interview Intelligence (LLD #32/#33).

- intelligence_consents: durable opt-in / withdrawal record (consent used to live only in the cache and
  in candidate_profiles.verification_status, which the profile refresh overwrites). Existing decisions
  stored there are copied over.
- interview_experiences: contributed questions, anonymized, linked to the contributor for deletion.
- interview_question_patterns: aggregated topic counts per company/role/stage segment.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "intelligence_consents" not in tables:
        op.create_table(
            "intelligence_consents",
            sa.Column("user_id", sa.String(255), primary_key=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="declined"),
            sa.Column("basis", sa.String(50), nullable=False, server_default="explicit_opt_in"),
            sa.Column("policy_version", sa.String(20), nullable=False, server_default="2026-12"),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("withdrawn_at", sa.DateTime(), nullable=True),
        )
        if "candidate_profiles" in tables:
            # Carry over decisions recorded the old way (only the three consent values, latest row per user).
            op.execute(
                "INSERT INTO intelligence_consents (user_id, status, basis, policy_version, updated_at) "
                "SELECT user_id, MAX(verification_status), 'explicit_opt_in', '2026-12', MAX(updated_at) "
                "FROM candidate_profiles "
                "WHERE verification_status IN ('consented', 'declined', 'withdrawn') "
                "GROUP BY user_id"
            )
    if "interview_experiences" not in tables:
        op.create_table(
            "interview_experiences",
            sa.Column("id", sa.UUID(), primary_key=True),
            sa.Column("user_id", sa.String(255), nullable=True),
            sa.Column("session_id", sa.String(255), nullable=True),
            sa.Column("source_type", sa.String(30), nullable=False),
            sa.Column("company", sa.String(120), nullable=True),
            sa.Column("role", sa.String(120), nullable=True),
            sa.Column("stage", sa.String(60), nullable=True),
            sa.Column("question_text", sa.Text(), nullable=False),
            sa.Column("topic", sa.String(120), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("skip_reason", sa.String(60), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("processed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_interview_experiences_user_id", "interview_experiences", ["user_id"])
        op.create_index("ix_interview_experiences_company", "interview_experiences", ["company"])
        op.create_index("ix_interview_experiences_role", "interview_experiences", ["role"])
        op.create_index("ix_interview_experiences_created_at", "interview_experiences", ["created_at"])
    if "interview_question_patterns" not in tables:
        op.create_table(
            "interview_question_patterns",
            sa.Column("id", sa.UUID(), primary_key=True),
            sa.Column("segment_key", sa.String(64), nullable=False),
            sa.Column("company", sa.String(120), nullable=False, server_default="all"),
            sa.Column("role", sa.String(120), nullable=False, server_default="all"),
            sa.Column("stage", sa.String(60), nullable=False, server_default="all"),
            sa.Column("topic", sa.String(120), nullable=False),
            sa.Column("source_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("example_question", sa.Text(), nullable=True),
            sa.Column("freshness_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("segment_key", "topic", name="uq_interview_pattern_segment_topic"),
        )
        op.create_index("ix_interview_question_patterns_segment_key", "interview_question_patterns", ["segment_key"])


def downgrade() -> None:
    tables = _tables()
    if "interview_question_patterns" in tables:
        op.drop_index("ix_interview_question_patterns_segment_key", table_name="interview_question_patterns")
        op.drop_table("interview_question_patterns")
    if "interview_experiences" in tables:
        for ix in ("created_at", "role", "company", "user_id"):
            op.drop_index(f"ix_interview_experiences_{ix}", table_name="interview_experiences")
        op.drop_table("interview_experiences")
    if "intelligence_consents" in tables:
        op.drop_table("intelligence_consents")
