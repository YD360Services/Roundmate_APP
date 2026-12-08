"""LLD #9/#50: migrations run at startup in production (no paid Pre-Deploy Command), one process at a time,
and a failed migration stops startup instead of serving new code on the old schema."""
import asyncio

import pytest

from app.db import auto_migrate as am


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setattr(am.settings, "ENVIRONMENT", "production", raising=False)
    monkeypatch.setattr(am.settings, "DATABASE_URL", "postgresql://u:p@h/db", raising=False)
    monkeypatch.setattr(am.settings, "MIGRATE_ON_STARTUP", True, raising=False)


def test_should_migrate_only_in_prod_on_postgres(prod, monkeypatch):
    assert am.should_migrate()
    monkeypatch.setattr(am.settings, "MIGRATE_ON_STARTUP", False, raising=False)
    assert not am.should_migrate()
    monkeypatch.setattr(am.settings, "MIGRATE_ON_STARTUP", True, raising=False)
    monkeypatch.setattr(am.settings, "ENVIRONMENT", "local", raising=False)
    assert not am.should_migrate()
    monkeypatch.setattr(am.settings, "ENVIRONMENT", "production", raising=False)
    monkeypatch.setattr(am.settings, "DATABASE_URL", "sqlite+aiosqlite:///x.db", raising=False)
    assert not am.should_migrate()


class _Res:
    def __init__(self, v):
        self.v = v

    def scalar(self):
        return self.v


class _Conn:
    def __init__(self, log, lock_free_after=0):
        self.log, self.tries = log, lock_free_after

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        if "pg_try_advisory_lock" in sql:
            self.log.append("try")
            if self.tries > 0:
                self.tries -= 1
                return _Res(False)
            return _Res(True)
        if "pg_advisory_unlock" in sql:
            self.log.append("unlock")
        return _Res(None)

    async def commit(self):
        pass


class _Engine:
    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return self.conn


def test_upgrade_runs_under_the_lock_and_unlocks(prod, monkeypatch):
    log = []

    async def fake_upgrade(timeout_s=0):
        log.append("upgrade")
        return "INFO  [alembic.runtime.migration] Running upgrade 0012 -> 0013, x\n"

    monkeypatch.setattr(am, "run_alembic_upgrade", fake_upgrade)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(am.asyncio, "sleep", lambda s: real_sleep(0))
    out = asyncio.run(am.migrate_on_startup(_Engine(_Conn(log, lock_free_after=2))))
    assert "0013" in out
    assert log == ["try", "try", "try", "upgrade", "unlock"]


def test_failed_upgrade_stops_startup_and_still_unlocks(prod, monkeypatch):
    log = []

    async def failing(timeout_s=0):
        log.append("upgrade")
        raise am.MigrationError("alembic upgrade head exited 1")

    monkeypatch.setattr(am, "run_alembic_upgrade", failing)
    with pytest.raises(am.MigrationError):
        asyncio.run(am.migrate_on_startup(_Engine(_Conn(log))))
    assert log == ["try", "upgrade", "unlock"]


def test_skipped_outside_production(monkeypatch):
    monkeypatch.setattr(am.settings, "ENVIRONMENT", "local", raising=False)
    assert asyncio.run(am.migrate_on_startup(_Engine(_Conn([])))) is None


def test_real_alembic_subprocess_reports_failure(monkeypatch, tmp_path):
    """The subprocess path itself: a bad database URL makes alembic exit non-zero -> MigrationError."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    with pytest.raises(am.MigrationError):
        asyncio.run(am.run_alembic_upgrade(timeout_s=60))
