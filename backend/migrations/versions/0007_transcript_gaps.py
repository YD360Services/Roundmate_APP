"""ASR gap records on transcript_segments (LLD #20).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("transcript_segments")}
    if "is_gap" not in cols:
        op.add_column("transcript_segments", sa.Column("is_gap", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "gap_reason" not in cols:
        op.add_column("transcript_segments", sa.Column("gap_reason", sa.String(120), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("transcript_segments") as batch:
        batch.drop_column("gap_reason")
        batch.drop_column("is_gap")
