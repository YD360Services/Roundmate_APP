"""
Migration ownership (LLD #2, #9): Alembic head must create every table and column the ORM uses,
and 0005 must be safe to re-run over a DB that create_all already built (the prod situation).

Column *types* are not compared: GUID/UUID vs VARCHAR(36) conversion is the separate,
prod-snapshot-gated Phase 1 step (LLD gap audit 2026-12-04, kept outside the repo in ../audits/ §1).
"""
import os

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.core.config import settings
from app.db.database import Base
import app.db.models  # noqa: F401  (register all tables)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _alembic(db_path: str, monkeypatch) -> Config:
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = Config(os.path.join(BACKEND_DIR, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "migrations"))
    return cfg


def _missing(db_path: str):
    insp = sa.inspect(sa.create_engine(f"sqlite:///{db_path}"))
    tables = set(insp.get_table_names())
    missing = []
    for name, table in Base.metadata.tables.items():
        if name not in tables:
            missing.append(name)
            continue
        cols = {c["name"] for c in insp.get_columns(name)}
        missing += [f"{name}.{c.name}" for c in table.columns if c.name not in cols]
    return missing


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "mig.db").replace("\\", "/")


def test_alembic_head_matches_orm_tables_and_columns(db_path, monkeypatch):
    command.upgrade(_alembic(db_path, monkeypatch), "head")
    assert _missing(db_path) == []


def test_upgrade_downgrade_round_trip(db_path, monkeypatch):
    cfg = _alembic(db_path, monkeypatch)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0004")
    assert "mock_interviews" not in sa.inspect(sa.create_engine(f"sqlite:///{db_path}")).get_table_names()
    command.upgrade(cfg, "head")
    assert _missing(db_path) == []


def test_0005_is_noop_over_create_all_database(db_path, monkeypatch):
    """Prod DBs were built by create_all and stamped at 0004; 0005 must not fail on existing objects."""
    cfg = _alembic(db_path, monkeypatch)
    Base.metadata.create_all(sa.create_engine(f"sqlite:///{db_path}"))
    command.stamp(cfg, "0004")
    command.upgrade(cfg, "head")
    assert _missing(db_path) == []
