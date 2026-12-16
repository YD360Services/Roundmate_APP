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


def test_0024_merges_company_spellings_and_rebuilds_patterns(db_path, monkeypatch):
    import uuid as _uuid
    cfg = _alembic(db_path, monkeypatch)
    command.upgrade(cfg, "0023")
    eng = sa.create_engine(f"sqlite:///{db_path}")
    with eng.begin() as c:
        for i, company in enumerate(("infosys limited", "infosys ltd.", "infosys")):
            c.execute(sa.text(
                "INSERT INTO interview_experiences (id, user_id, source_type, company, role, stage, question_text, "
                "topic, status) VALUES (:id, :u, 'user_contributed', :c, 'developer', 'all', 'Q text here', "
                "'system_design', 'processed')"), {"id": str(_uuid.uuid4()), "u": f"user{i}", "c": company})
        c.execute(sa.text(
            "INSERT INTO interview_question_patterns (id, segment_key, company, role, stage, topic, source_count) "
            "VALUES (:id, 'old', 'infosys limited', 'developer', 'all', 'system_design', 1)"), {"id": str(_uuid.uuid4())})
    command.upgrade(cfg, "head")
    with eng.begin() as c:
        companies = {r[0] for r in c.execute(sa.text("SELECT DISTINCT company FROM interview_experiences"))}
        assert companies == {"infosys"}
        rows = c.execute(sa.text("SELECT company, role, source_count FROM interview_question_patterns "
                                 "WHERE company = 'infosys' AND role = 'developer'")).fetchall()
        assert rows == [("infosys", "developer", 3)]
        assert not c.execute(sa.text("SELECT 1 FROM interview_question_patterns WHERE segment_key = 'old'")).fetchall()
    from app.services.interview_intelligence import segment_key
    with eng.begin() as c:
        key = c.execute(sa.text("SELECT segment_key FROM interview_question_patterns WHERE company='infosys' "
                                "AND role='developer' AND stage='all'")).scalar()
        assert key == segment_key("infosys", "developer", "all")
