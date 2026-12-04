"""Baseline reconcile: bring Alembic head in line with the ORM.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04

Before this revision, 6 tables and 9 columns existed only because app startup ran
``Base.metadata.create_all`` + ad-hoc ALTERs (LLD gap audit 2026-12-04, kept outside the repo in ../audits/ §1).
Production databases created that way already have them, so every step is guarded:
it is a no-op where the object exists and creates it where it doesn't (fresh DBs, CI).

Deliberately NOT here: primary-key / FK type conversions (VARCHAR(36) -> uuid) and
timestamptz. Those need a prod schema snapshot and a tested downgrade (Phase 1, step 3).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Columns added outside Alembic by the old startup ALTERs.
_COLUMNS = [
    ("users", sa.Column("active_session_token", sa.String(255), nullable=True)),
    ("users", sa.Column("active_device_type", sa.String(100), nullable=True)),
    ("users", sa.Column("last_active_at", sa.DateTime(), nullable=True)),
    ("sessions", sa.Column("summary", sa.Text(), nullable=True)),
    ("resumes", sa.Column("introduction", sa.Text(), nullable=True)),
    ("resumes", sa.Column("professional_summary", sa.Text(), nullable=True)),
    ("resumes", sa.Column("career_journey", sa.Text(), nullable=True)),
    ("resumes", sa.Column("strengths", sa.Text(), nullable=True)),
    ("resumes", sa.Column("project_summary", sa.Text(), nullable=True)),
]

_NEW_TABLES = ["admin_emails", "notifications", "platform_health_checks", "semantic_embeddings", "support_tickets", "mock_interviews"]


def _create_index_if_missing(inspector, name: str, table: str, cols, unique: bool = False) -> None:
    existing = {ix["name"] for ix in inspector.get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, cols, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    for table, column in _COLUMNS:
        if inspector.has_table(table):
            existing = {c["name"] for c in inspector.get_columns(table)}
            if column.name not in existing:
                op.add_column(table, column)

    if not inspector.has_table("admin_emails"):
        op.create_table(
            "admin_emails",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("email", sa.String(255), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(sa.inspect(bind), "ix_admin_emails_email", "admin_emails", ["email"], unique=True)

    if not inspector.has_table("notifications"):
        op.create_table(
            "notifications",
            sa.Column("id", sa.String(255), nullable=False),
            sa.Column("user_id", sa.String(255), nullable=True),
            sa.Column("user_email", sa.String(255), nullable=True),
            sa.Column("type", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("read", sa.Boolean(), nullable=False),
            sa.Column("duration", sa.Integer(), nullable=False),
            sa.Column("target_screen", sa.String(100), nullable=True),
            sa.Column("target_tab", sa.String(100), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    insp = sa.inspect(bind)
    _create_index_if_missing(insp, "ix_notifications_user_email", "notifications", ["user_email"])
    _create_index_if_missing(insp, "ix_notifications_user_id", "notifications", ["user_id"])

    if not inspector.has_table("platform_health_checks"):
        op.create_table(
            "platform_health_checks",
            sa.Column("platform_id", sa.String(50), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("checked_at", sa.DateTime(), nullable=True),
            sa.Column("result", sa.Text(), nullable=True),
            sa.Column("latency_ms", sa.Integer(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("troubleshooting", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(255), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("platform_id"),
        )

    if not inspector.has_table("semantic_embeddings"):
        op.create_table(
            "semantic_embeddings",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.String(255), nullable=True),
            sa.Column("source_type", sa.String(100), nullable=False),
            sa.Column("source_id", sa.String(255), nullable=True),
            sa.Column("chunk_index", sa.Integer(), nullable=False),
            sa.Column("chunk_text", sa.Text(), nullable=False),
            sa.Column("tsv_content", sa.Text(), nullable=True),
            sa.Column("embedding_json", sa.Text(), nullable=False),
            sa.Column("metadata_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    insp = sa.inspect(bind)
    for col in ("created_at", "source_id", "source_type", "tsv_content", "user_id"):
        _create_index_if_missing(insp, f"ix_semantic_embeddings_{col}", "semantic_embeddings", [col])

    if not inspector.has_table("support_tickets"):
        op.create_table(
            "support_tickets",
            sa.Column("id", sa.String(255), nullable=False),
            sa.Column("user_email", sa.String(255), nullable=False),
            sa.Column("user_name", sa.String(255), nullable=False),
            sa.Column("user_photo", sa.Text(), nullable=True),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("category", sa.String(100), nullable=False),
            sa.Column("status", sa.String(50), nullable=False),
            sa.Column("priority", sa.String(50), nullable=False),
            sa.Column("created_time", sa.String(100), nullable=False),
            sa.Column("messages_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(sa.inspect(bind), "ix_support_tickets_user_email", "support_tickets", ["user_email"])

    if not inspector.has_table("mock_interviews"):
        op.create_table(
            "mock_interviews",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.UUID(), nullable=True),
            sa.Column("company", sa.String(255), nullable=False),
            sa.Column("role", sa.String(255), nullable=False),
            sa.Column("interview_type", sa.String(100), nullable=False),
            sa.Column("jd", sa.Text(), nullable=True),
            sa.Column("duration", sa.String(100), nullable=False),
            sa.Column("history_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )


def downgrade() -> None:
    # Only safe to reverse on a DB that this revision created objects in. On prod DBs where these
    # pre-existed via create_all, downgrading would drop live data, so it is refused there.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        raise RuntimeError(
            "0005 downgrade would drop tables/columns that may hold production data "
            "(they pre-date this revision). Restore from backup instead."
        )
    inspector = sa.inspect(bind)
    for table in reversed(_NEW_TABLES):
        if inspector.has_table(table):
            op.drop_table(table)
    for table, column in reversed(_COLUMNS):
        if inspector.has_table(table) and column.name in {c["name"] for c in inspector.get_columns(table)}:
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
