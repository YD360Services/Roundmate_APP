"""Remaining partial items (2026-12-05).

- answer_generations.superseded_by_id -> answer_generations.generation_id (FK, ON DELETE SET NULL,
  LLD #12). Dangling values are cleared first so the constraint can be created.
- deletion_requests: durable deletion-completion record, no personal data (LLD #49).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FK_NAME = "fk_answer_generations_superseded_by"


def _insp():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    op.execute(
        "UPDATE answer_generations SET superseded_by_id = NULL "
        "WHERE superseded_by_id IS NOT NULL "
        "AND superseded_by_id NOT IN (SELECT generation_id FROM answer_generations)"
    )
    fks = {fk.get("name") for fk in _insp().get_foreign_keys("answer_generations")}
    if FK_NAME not in fks:
        with op.batch_alter_table("answer_generations") as batch:
            batch.create_foreign_key(FK_NAME, "answer_generations", ["superseded_by_id"], ["generation_id"], ondelete="SET NULL")

    if "deletion_requests" not in _insp().get_table_names():
        op.create_table(
            "deletion_requests",
            sa.Column("id", sa.UUID(), primary_key=True),
            sa.Column("subject_hash", sa.String(64), nullable=False),
            sa.Column("scope", sa.String(20), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="scheduled"),
            sa.Column("job_id", sa.String(64), nullable=True),
            sa.Column("stores", sa.Text(), nullable=True),
            sa.Column("error", sa.String(100), nullable=True),
            sa.Column("requested_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_deletion_requests_subject_hash", "deletion_requests", ["subject_hash"])


def downgrade() -> None:
    if "deletion_requests" in _insp().get_table_names():
        op.drop_table("deletion_requests")
    fks = {fk.get("name") for fk in _insp().get_foreign_keys("answer_generations")}
    if FK_NAME in fks:
        with op.batch_alter_table("answer_generations") as batch:
            batch.drop_constraint(FK_NAME, type_="foreignkey")
