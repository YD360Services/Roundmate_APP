"""LLD #2 / #12: timestamptz + uuid column types, and migration 0012 agrees with the ORM."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from app.db.database import Base
from app.db.types import UTCDateTime, UUIDStr
import app.db.models  # noqa: F401

PG, SQLITE = postgresql.dialect(), sqlite.dialect()
MIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "migrations", "versions", "0012_uuid_fks_timestamptz.py")


def _migration():
    spec = importlib.util.spec_from_file_location("m0012", MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_utc_datetime_writes_utc_and_reads_naive_utc():
    t = UTCDateTime()
    naive = datetime(2026, 12, 8, 10, 0, 0)
    assert t.process_bind_param(naive, PG) == naive.replace(tzinfo=timezone.utc)
    ist = datetime(2026, 12, 8, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert t.process_bind_param(ist, PG) == naive.replace(tzinfo=timezone.utc)
    assert t.process_bind_param(ist, SQLITE) == naive  # SQLite stores naive UTC
    assert t.process_result_value(naive.replace(tzinfo=timezone.utc), PG) == naive
    assert t.process_result_value(naive, SQLITE) == naive
    assert t.process_bind_param(None, PG) is None


def test_uuid_str_normalizes_and_rejects_non_uuids():
    t = UUIDStr()
    u = "4F789372-1F1E-49BB-8DB1-8559D5815F7D"
    assert t.process_bind_param(u, PG) == u.lower()
    assert t.process_result_value(u.lower(), PG) == u.lower()
    assert t.process_bind_param(None, PG) is None
    for bad in ("None", "live_sess_123", "asr:abc", ""):
        with pytest.raises(ValueError):
            t.process_bind_param(bad, PG)


def test_no_naive_datetime_columns_left_in_orm():
    from sqlalchemy import DateTime
    naive = [f"{t.name}.{c.name}" for t in Base.metadata.tables.values() for c in t.columns
             if isinstance(c.type, DateTime) and not isinstance(c.type, UTCDateTime)]
    assert naive == []


def test_migration_0012_matches_orm_types_and_foreign_keys():
    mig = _migration()
    tables = Base.metadata.tables
    for table, col, ref, on_delete in mig.UUID_COLUMNS:
        column = tables[table].c[col]
        assert isinstance(column.type, UUIDStr), f"{table}.{col}"
        fks = list(column.foreign_keys)
        if ref:
            assert len(fks) == 1 and fks[0].column.table.name == ref, f"{table}.{col}"
            assert (fks[0].ondelete or "").upper() == on_delete, f"{table}.{col}"
        else:
            assert fks == [], f"{table}.{col}"
    # And the other way round: every UUIDStr column in the ORM is converted by 0012.
    orm_uuid = {(t.name, c.name) for t in tables.values() for c in t.columns if isinstance(c.type, UUIDStr)}
    assert orm_uuid == {(t, c) for t, c, _, _ in mig.UUID_COLUMNS}


def test_ids_that_are_not_uuids_stay_text():
    tables = Base.metadata.tables
    for table, col in (("notifications", "id"), ("notifications", "user_id"), ("support_tickets", "id"), ("token_ledger", "user_id"),
                       ("ai_token_usage", "generation_id"), ("answer_generations", "generation_id")):
        assert not isinstance(tables[table].c[col].type, UUIDStr), f"{table}.{col}"
