"""Add transcript timing/request_id metadata and pgvector extension

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03 15:52:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if bind.dialect.name == 'postgresql':
        op.execute(sa.text('CREATE EXTENSION IF NOT EXISTS vector'))

    if inspector.has_table('transcript_segments'):
        cols = {c['name'] for c in inspector.get_columns('transcript_segments')}
        with op.batch_alter_table('transcript_segments') as batch_op:
            if 'request_id' not in cols:
                batch_op.add_column(sa.Column('request_id', sa.String(length=255), nullable=True))
            if 'start_seconds' not in cols:
                batch_op.add_column(sa.Column('start_seconds', sa.Float(), nullable=True))
            if 'duration_seconds' not in cols:
                batch_op.add_column(sa.Column('duration_seconds', sa.Float(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table('transcript_segments'):
        cols = {c['name'] for c in inspector.get_columns('transcript_segments')}
        with op.batch_alter_table('transcript_segments') as batch_op:
            for col in ('duration_seconds', 'start_seconds', 'request_id'):
                if col in cols:
                    batch_op.drop_column(col)
