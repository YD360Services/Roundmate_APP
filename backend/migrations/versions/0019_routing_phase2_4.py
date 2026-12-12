"""R7 routing phases 2-4: mock_interview_state (state machine) and model_quality (eval scores for the router).

Both tables are new, so upgrade is additive and downgrade drops them.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-12
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "model_quality" not in tables:
        op.create_table(
            "model_quality",
            sa.Column("id", sa.UUID(), primary_key=True),
            sa.Column("task", sa.String(30), nullable=False),
            sa.Column("model_id", sa.String(120), nullable=False),
            sa.Column("score", sa.Float(), nullable=False),
            sa.Column("samples", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ttft_p50_ms", sa.Float(), nullable=True),
            sa.Column("eval_set", sa.String(120), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("task", "model_id", name="uq_model_quality_task_model"),
        )
    if "mock_interview_state" not in tables:
        op.create_table(
            "mock_interview_state",
            sa.Column("interview_id", sa.UUID(), primary_key=True),
            sa.Column("user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("state", sa.String(20), nullable=False),
            sa.Column("company", sa.String(255), nullable=False, server_default=""),
            sa.Column("role", sa.String(255), nullable=False, server_default=""),
            sa.Column("interview_type", sa.String(100), nullable=False, server_default="Mixed"),
            sa.Column("jd", sa.Text(), nullable=True),
            sa.Column("model", sa.String(120), nullable=True),
            sa.Column("plan_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("round", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("probes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_question", sa.Text(), nullable=True),
            sa.Column("history_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("summary_json", sa.Text(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_mock_interview_state_user_id", "mock_interview_state", ["user_id"])
        op.create_index("ix_mock_interview_state_updated_at", "mock_interview_state", ["updated_at"])


def downgrade() -> None:
    op.drop_table("mock_interview_state")
    op.drop_table("model_quality")
