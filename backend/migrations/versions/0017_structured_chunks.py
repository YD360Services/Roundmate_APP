"""Structured chunking (R3): parent-child chunks, section path, content hash, better indexes.

- chunk_level ("child" | "parent"; NULL = row from before this, treated as a searchable chunk), parent_id (the
  parent row of a child), section_path (heading path, e.g. "Experience > Northwind Payments") and content_hash
  (sha256 of the normalised chunk body, for dedupe within one owner's corpus).
- Index (user_id, source_type, embedding_model): every retrieval filters on these three.
- Index (user_id, content_hash): the dedupe lookup at ingestion.
- Drops the B-tree on tsv_content: nothing filters on it (keyword search uses `tsv`, migration 0016), and a B-tree on
  long text only costs writes and space.

Additive and nullable, so existing rows keep working; they get the new fields when their document is next indexed
(the ingestion job re-indexes when the chunker version changes).

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-11
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "semantic_embeddings"
NEW_COLUMNS = (
    ("chunk_level", lambda: sa.String(16)),
    ("parent_id", lambda: sa.UUID()),
    ("section_path", lambda: sa.Text()),
    ("content_hash", lambda: sa.String(64)),
)
NEW_INDEXES = (
    ("ix_semantic_embeddings_parent_id", ["parent_id"]),
    ("ix_semantic_embeddings_owner_source_model", ["user_id", "source_type", "embedding_model"]),
    ("ix_semantic_embeddings_owner_hash", ["user_id", "content_hash"]),
)


def _indexes(insp) -> set:
    return {i["name"] for i in insp.get_indexes(TABLE)}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns(TABLE)}
    for name, type_ in NEW_COLUMNS:
        if name not in cols:
            op.add_column(TABLE, sa.Column(name, type_(), nullable=True))
    existing = _indexes(sa.inspect(op.get_bind()))
    for name, columns in NEW_INDEXES:
        if name not in existing:
            op.create_index(name, TABLE, columns)
    if "ix_semantic_embeddings_tsv_content" in existing:
        op.drop_index("ix_semantic_embeddings_tsv_content", table_name=TABLE)


def downgrade() -> None:
    existing = _indexes(sa.inspect(op.get_bind()))
    if "ix_semantic_embeddings_tsv_content" not in existing:
        op.create_index("ix_semantic_embeddings_tsv_content", TABLE, ["tsv_content"])
    for name, _ in NEW_INDEXES:
        if name in existing:
            op.drop_index(name, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        for name, _ in reversed(NEW_COLUMNS):
            batch.drop_column(name)
