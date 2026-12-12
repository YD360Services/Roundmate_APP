"""route_decisions: one row per streamed generation, for model routing (IDs, models, timings only).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-11
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "route_decisions" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "route_decisions",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.Column("task", sa.String(30), nullable=False),
        sa.Column("routing_mode", sa.String(10), nullable=False),
        sa.Column("policy_version", sa.String(40), nullable=True),
        sa.Column("requested_model", sa.String(120), nullable=True),
        sa.Column("chain", sa.String(500), nullable=True),
        sa.Column("reasons", sa.String(500), nullable=True),
        sa.Column("model_used", sa.String(120), nullable=True),
        sa.Column("provider", sa.String(30), nullable=True),
        sa.Column("failovers", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_token_ms", sa.Float(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
    )
    op.create_index("ix_route_decisions_created_at", "route_decisions", ["created_at"])
    op.create_index("ix_route_decisions_model_used", "route_decisions", ["model_used"])


def downgrade() -> None:
    op.drop_index("ix_route_decisions_model_used", table_name="route_decisions")
    op.drop_index("ix_route_decisions_created_at", table_name="route_decisions")
    op.drop_table("route_decisions")
