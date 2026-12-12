"""Source manifest per answer generation (R5).

answer_generations.source_manifest: JSON with the retrieved sources that went into the prompt (chunk ids, source
types, heading paths, priority scores, token counts, whether a parent section was swapped in) and how many chunks
were dropped as duplicates or over budget. Ids and numbers only, never chunk text. Used to evaluate answers
against what the model was actually given, and to explain an answer later.

Additive and nullable.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-12
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("answer_generations")}
    if "source_manifest" not in cols:
        op.add_column("answer_generations", sa.Column("source_manifest", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("answer_generations") as batch:
        batch.drop_column("source_manifest")
