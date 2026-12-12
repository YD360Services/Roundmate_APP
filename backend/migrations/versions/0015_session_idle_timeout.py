"""users.active_session_last_seen_at: last authenticated activity on the per-login session token.

The server signs a session token out after SESSION_IDLE_TIMEOUT_MINUTES with no activity
(app/core/session_tokens.py). The column is nullable and NULL means "not tracked yet": rows that exist
before this migration are not timed out until their next request, so nobody is logged out by the deploy.

Guarded (skips if the column already exists) and reversible.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-11
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0015"
down_revision: Union[str, None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COL = "active_session_last_seen_at"


def _cols() -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}


def upgrade() -> None:
    if _COL not in _cols():
        op.add_column("users", sa.Column(_COL, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    if _COL in _cols():
        with op.batch_alter_table("users") as batch:
            batch.drop_column(_COL)
