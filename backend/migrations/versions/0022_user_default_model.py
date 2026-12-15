"""Default model on the account, so web Settings and the desktop app start sessions with the same model.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-16
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _user_columns() -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}


def upgrade() -> None:
    # A database built by create_all (or the startup column check) already has it.
    if "default_model" not in _user_columns():
        op.add_column("users", sa.Column("default_model", sa.String(length=100), nullable=True))


def downgrade() -> None:
    if "default_model" in _user_columns():
        op.drop_column("users", "default_model")
