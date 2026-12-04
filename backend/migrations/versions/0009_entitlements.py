"""Server-side entitlements (option A, LLD #7/#15).

- users.tokens_balance / tokens_used / subscription_plan / subscription_expires_at: the server is
  now the source of truth for what a user may use. Existing users start at 0 tokens and no
  subscription, which is why ENTITLEMENT_MODE defaults to "shadow" (meter, never block) until
  balances are migrated onto the server.
- token_ledger: append-only record of purchases, grants, adjustments and live-session charges.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_USER_COLS = (
    ("tokens_balance", lambda: sa.Column("tokens_balance", sa.Float(), nullable=False, server_default="0")),
    ("tokens_used", lambda: sa.Column("tokens_used", sa.Float(), nullable=False, server_default="0")),
    ("subscription_plan", lambda: sa.Column("subscription_plan", sa.String(20), nullable=True)),
    ("subscription_expires_at", lambda: sa.Column("subscription_expires_at", sa.DateTime(), nullable=True)),
)


def _insp():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    existing = {c["name"] for c in _insp().get_columns("users")}
    for name, make in _USER_COLS:
        if name not in existing:
            op.add_column("users", make())
    if "token_ledger" not in _insp().get_table_names():
        op.create_table(
            "token_ledger",
            sa.Column("id", sa.UUID(), primary_key=True),  # GUID: uuid on Postgres (as in 0005)
            sa.Column("user_id", sa.String(255), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("amount", sa.Float(), nullable=False, server_default="0"),
            sa.Column("balance_after", sa.Float(), nullable=False, server_default="0"),
            sa.Column("session_id", sa.String(255), nullable=True),
            sa.Column("block_index", sa.Integer(), nullable=True),
            sa.Column("external_ref", sa.String(120), nullable=True),
            sa.Column("plan_id", sa.String(50), nullable=True),
            sa.Column("reason", sa.String(200), nullable=True),
            sa.Column("created_by", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("session_id", "block_index", name="uq_token_ledger_session_block"),
            sa.UniqueConstraint("external_ref", name="uq_token_ledger_external_ref"),
        )
        op.create_index("ix_token_ledger_user_id", "token_ledger", ["user_id"])
        op.create_index("ix_token_ledger_session_id", "token_ledger", ["session_id"])
        op.create_index("ix_token_ledger_created_at", "token_ledger", ["created_at"])


def downgrade() -> None:
    if "token_ledger" in _insp().get_table_names():
        op.drop_table("token_ledger")
    with op.batch_alter_table("users") as batch:
        for name, _ in reversed(_USER_COLS):
            batch.drop_column(name)
