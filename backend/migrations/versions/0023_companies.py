"""Company directory: the target-company suggestions the web and desktop apps show, served from our own DB
(the third-party Clearbit autocomplete the apps used is retired and returned at most five noisy results).

companies: one row per company (source + source id, name, domain, logo, popularity).
company_search_keys: normalized prefixes per company; the key index uses varchar_pattern_ops on Postgres so
`key LIKE 'q%'` is an index range scan. Rows are loaded by scripts/import_companies.py, not by this migration.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-16
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023"
down_revision: Union[str, None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "companies" not in tables:
        op.create_table(
            "companies",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("source", sa.String(20), nullable=False),
            sa.Column("source_id", sa.String(64), nullable=False),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("domain", sa.String(255), nullable=True),
            sa.Column("logo_url", sa.String(500), nullable=True),
            sa.Column("popularity", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("source", "source_id", name="uq_companies_source_id"),
        )
    if "company_search_keys" not in tables:
        op.create_table(
            "company_search_keys",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("key", sa.String(200), nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
        )
        op.create_index("ix_company_search_keys_company_id", "company_search_keys", ["company_id"])
        op.create_index("ix_company_search_keys_key", "company_search_keys", ["key"],
                        postgresql_ops={"key": "varchar_pattern_ops"})


def downgrade() -> None:
    tables = _tables()
    if "company_search_keys" in tables:
        op.drop_table("company_search_keys")
    if "companies" in tables:
        op.drop_table("companies")
