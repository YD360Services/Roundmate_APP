"""Embedding provenance + pgvector column.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-04

- semantic_embeddings.embedding_model: which model produced each vector. Rows from different
  models are no longer compared (old rows are NULL -> FTS only until re-indexed).
- Postgres with the `vector` extension: embedding_vec vector(768) + HNSW cosine index, so
  similarity search runs in the database instead of loading every row into Python.
  Backfilled from embedding_json only for rows that will be re-embedded; legacy rows stay NULL.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DIM = 768


def _has_vector_extension(bind) -> bool:
    if bind.dialect.name != "postgresql":
        return False
    return bind.execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("semantic_embeddings")}
    if "embedding_model" not in cols:
        op.add_column("semantic_embeddings", sa.Column("embedding_model", sa.String(100), nullable=True))
    if "ix_semantic_embeddings_embedding_model" not in {i["name"] for i in insp.get_indexes("semantic_embeddings")}:
        op.create_index("ix_semantic_embeddings_embedding_model", "semantic_embeddings", ["embedding_model"])

    if _has_vector_extension(bind):
        op.execute(sa.text(f"ALTER TABLE semantic_embeddings ADD COLUMN IF NOT EXISTS embedding_vec vector({DIM})"))
        op.execute(sa.text(
            "CREATE INDEX IF NOT EXISTS ix_semantic_embeddings_embedding_vec_hnsw "
            "ON semantic_embeddings USING hnsw (embedding_vec vector_cosine_ops)"
        ))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("DROP INDEX IF EXISTS ix_semantic_embeddings_embedding_vec_hnsw"))
        op.execute(sa.text("ALTER TABLE semantic_embeddings DROP COLUMN IF EXISTS embedding_vec"))
    op.drop_index("ix_semantic_embeddings_embedding_model", table_name="semantic_embeddings")
    with op.batch_alter_table("semantic_embeddings") as batch:
        batch.drop_column("embedding_model")
