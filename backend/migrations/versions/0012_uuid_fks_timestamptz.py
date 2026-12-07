"""Typed IDs, foreign keys and timestamptz (LLD #2 / #12).

PostgreSQL only; on SQLite (local dev, tests) this is a no-op because SQLite has neither type.

1. Every `timestamp without time zone` column becomes `timestamptz`. Existing values are UTC (the app
   writes `datetime.utcnow()` and the database TimeZone is UTC), so they convert with `AT TIME ZONE 'UTC'`.
2. User/session/tenant ID columns of the LLD tables change from varchar(255) to `uuid`, and the user and
   session columns get foreign keys, so deleting a user or a session also removes (or, for usage and
   billing rows, detaches) the rows that belong to it.
   Opaque IDs the app generates (generation_id, question_id, prediction_id, request_id, ...) stay text:
   some are not UUIDs (for example `asr:<uuid>` generation IDs), and nothing references them by type.
   notifications and support_tickets keep text IDs: their IDs are not UUIDs (prod check 2026-12-07).
   token_ledger.user_id stays text with no foreign key: on account deletion its rows are kept for
   accounting under an anonymised `deleted:<hash>` owner, which is neither a UUID nor a real user.

Checked against prod on 2026-12-07 (LLD_2_12_prod_data_check.out): no value in the converted columns is
a non-UUID, and none points to a missing user or session. The upgrade still checks again and stops with
a clear error instead of losing data.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-08
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID_RE = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

# (table, column, referenced table or None, ON DELETE)
UUID_COLUMNS = [
    ("token_ledger", "session_id", "sessions", "SET NULL"),
    ("ai_token_usage", "user_id", "users", "SET NULL"),
    ("ai_token_usage", "session_id", "sessions", "SET NULL"),
    ("semantic_embeddings", "user_id", "users", "CASCADE"),
    ("transcript_segments", "session_id", "sessions", "CASCADE"),
    ("transcript_segments", "tenant_id", None, None),
    ("conversation_turns", "session_id", "sessions", "CASCADE"),
    ("conversation_turns", "tenant_id", None, None),
    ("question_events", "session_id", "sessions", "CASCADE"),
    ("question_predictions", "session_id", "sessions", "CASCADE"),
    ("answer_generations", "session_id", "sessions", "CASCADE"),
    ("candidate_profiles", "user_id", "users", "CASCADE"),
    ("candidate_profiles", "tenant_id", None, None),
    ("candidate_projects", "user_id", "users", "CASCADE"),
    ("source_provenance", "tenant_id", None, None),
    ("source_provenance", "user_id", "users", "CASCADE"),
]


def _fk_name(table: str, column: str) -> str:
    return f"fk_{table}_{column}"


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _scalar(sql: str) -> int:
    return int(op.get_bind().execute(sa.text(sql)).scalar() or 0)


def _check_data() -> None:
    problems = []
    for table, col, ref, on_delete in UUID_COLUMNS:
        bad = _scalar(f"SELECT count(*) FROM {table} WHERE {col} IS NOT NULL AND {col} !~ '{UUID_RE}'")
        if bad:
            problems.append(f"{table}.{col}: {bad} value(s) are not UUIDs")
            continue
        if ref:
            orphans = _scalar(
                f"SELECT count(*) FROM {table} t WHERE t.{col} IS NOT NULL "
                f"AND NOT EXISTS (SELECT 1 FROM {ref} r WHERE r.id::text = lower(t.{col}))"
            )
            if orphans and on_delete == "SET NULL":
                # Usage/billing rows whose user or session is already gone: detach them, as the FK would have.
                op.execute(sa.text(
                    f"UPDATE {table} t SET {col} = NULL WHERE t.{col} IS NOT NULL "
                    f"AND NOT EXISTS (SELECT 1 FROM {ref} r WHERE r.id::text = lower(t.{col}))"
                ))
            elif orphans:
                problems.append(f"{table}.{col}: {orphans} row(s) point to a missing {ref} row")
    if problems:
        raise RuntimeError("0012 stopped, nothing changed. Fix these rows first: " + "; ".join(problems))


def _timestamp_columns(with_tz: bool):
    data_type = "timestamp with time zone" if with_tz else "timestamp without time zone"
    rows = op.get_bind().execute(sa.text(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND data_type = :t ORDER BY table_name, column_name"
    ), {"t": data_type})
    return [(r[0], r[1]) for r in rows]


def upgrade() -> None:
    if not _is_postgres():
        return
    _check_data()

    for table, col, ref, on_delete in UUID_COLUMNS:
        op.execute(sa.text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE uuid USING {col}::uuid"))
        if ref:
            op.create_foreign_key(_fk_name(table, col), table, ref, [col], ["id"], ondelete=on_delete)

    for table, col in _timestamp_columns(with_tz=False):
        op.execute(sa.text(
            f'ALTER TABLE "{table}" ALTER COLUMN "{col}" TYPE timestamptz USING "{col}" AT TIME ZONE \'UTC\''
        ))


def downgrade() -> None:
    if not _is_postgres():
        return
    for table, col in _timestamp_columns(with_tz=True):
        op.execute(sa.text(
            f'ALTER TABLE "{table}" ALTER COLUMN "{col}" TYPE timestamp USING "{col}" AT TIME ZONE \'UTC\''
        ))
    for table, col, ref, _ in reversed(UUID_COLUMNS):
        if ref:
            op.drop_constraint(_fk_name(table, col), table, type_="foreignkey")
        op.execute(sa.text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE varchar(255) USING {col}::text"))
