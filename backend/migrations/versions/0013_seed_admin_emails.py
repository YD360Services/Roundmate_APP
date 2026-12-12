"""Seed the existing admins into admin_emails.

These are the admins the web app already lists as its fallback (DEFAULT_ADMIN_EMAILS in
Sutra-AI-Frontend/src/config/api.ts). INITIAL_ADMIN_EMAILS is empty in prod, so until now only rows added by
hand in the Admin Console made someone an admin on the server.

Data only, no schema change. Idempotent: an email already in the table (any letter case) is left alone.
Downgrade removes only the rows this migration added, so admins added later in the Admin Console stay.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-10
"""
import uuid
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ADMIN_EMAILS = (
    "admin@roundmate.ai",
    "kirankumar82054@gmail.com",
    "omkarvenkat09@gmail.com",
    "y.bhanuchandar360@gmail.com",
    "omkarshendre999@gmail.com",
)

# Marks the rows this migration inserted, so downgrade never deletes an admin that existed before it.
_SEED_NAMESPACE = uuid.UUID("6c0f3d2e-0013-4a6e-9a51-5eed0ad31a11")


def _seed_id(email: str) -> uuid.UUID:
    return uuid.uuid5(_SEED_NAMESPACE, email)


_admin_emails = sa.table(
    "admin_emails",
    sa.column("id", sa.Uuid()),
    sa.column("email", sa.String(255)),
    sa.column("created_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    bind = op.get_bind()
    existing = {
        (row[0] or "").strip().lower()
        for row in bind.execute(sa.text("SELECT email FROM admin_emails"))
    }
    now = datetime.now(timezone.utc)
    rows = [
        {"id": _seed_id(email), "email": email, "created_at": now}
        for email in ADMIN_EMAILS
        if email not in existing
    ]
    if rows:
        op.bulk_insert(_admin_emails, rows)


def downgrade() -> None:
    bind = op.get_bind()
    for email in ADMIN_EMAILS:
        bind.execute(
            sa.delete(_admin_emails).where(
                _admin_emails.c.id == _seed_id(email), _admin_emails.c.email == email
            )
        )
