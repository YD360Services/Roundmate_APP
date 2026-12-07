"""LLD #61: dependency failures are reported (not silent), failed writes are buffered and bounded,
and health endpoints never echo raw error text."""
import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app.core import reliability
from app.core.reliability import RetryBuffer, dependencies


@pytest.fixture(autouse=True)
def _clean_state():
    dependencies.reset()
    reliability.segment_buffer.clear()
    yield
    dependencies.reset()
    reliability.segment_buffer.clear()


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_failure_is_logged_once_per_outage_and_recovery_is_reported():
    # Attach directly: the app's logging setup may turn off propagation to the root logger.
    log = logging.getLogger("roundmate.reliability")
    cap = _Capture()
    log.addHandler(cap)
    old_level, old_disabled = log.level, log.disabled
    log.setLevel(logging.INFO)
    log.disabled = False  # alembic's fileConfig (migration tests) disables existing loggers
    try:
        _check_logging(cap)
    finally:
        log.removeHandler(cap)
        log.setLevel(old_level)
        log.disabled = old_disabled


def _check_logging(caplog):
    for _ in range(5):
        dependencies.mark_failure("valkey", ConnectionError("redis://user:secret@host:6379 refused"), op="_get")
    assert dependencies.is_degraded("valkey")
    snap = dependencies.snapshot()["valkey"]
    assert snap["failures"] == 5 and snap["last_error"] == "ConnectionError"
    warnings = [r for r in caplog.records if "degraded" in r.getMessage()]
    assert len(warnings) == 1
    assert all("secret" not in r.getMessage() for r in caplog.records)  # only the exception type is logged

    dependencies.mark_ok("valkey")
    assert not dependencies.is_degraded("valkey")
    assert any("recovered" in r.getMessage() for r in caplog.records)
    assert dependencies.degraded() == []


def test_retry_buffer_is_bounded_and_drops_oldest_first():
    buf = RetryBuffer("t", maxlen=3)
    for i in range(5):
        buf.add(i)
    assert len(buf) == 3 and buf.dropped == 2

    written = []

    async def writer(item):
        written.append(item)

    assert asyncio.run(buf.flush(writer)) == 3
    assert written == [2, 3, 4] and len(buf) == 0


def test_flush_stops_while_the_database_is_still_down_and_keeps_order():
    buf = RetryBuffer("t", maxlen=10)
    for i in range(3):
        buf.add(i)
    calls = []

    async def failing(item):
        calls.append(item)
        raise OSError("connection refused")

    assert asyncio.run(buf.flush(failing)) == 0
    assert calls == [0] and len(buf) == 3          # one attempt per pass, nothing lost
    assert dependencies.is_degraded("postgres")

    async def ok(item):
        calls.append(item)

    assert asyncio.run(buf.flush(ok)) == 3
    assert not dependencies.is_degraded("postgres")


def test_rows_that_can_never_be_written_are_discarded_not_retried_forever():
    from sqlalchemy.exc import IntegrityError
    buf = RetryBuffer("t", maxlen=10)
    buf.add("dup")
    buf.add("good")
    seen = []

    async def writer(item):
        if item == "dup":
            raise IntegrityError("insert", {}, Exception("unique"))
        seen.append(item)

    assert asyncio.run(buf.flush(writer)) == 1
    assert seen == ["good"] and len(buf) == 0


def test_valkey_errors_fall_back_and_mark_the_cache_degraded():
    from app.cache.redis import redis_cache

    class Broken:
        async def get(self, key):
            raise ConnectionError("down")

    saved = (redis_cache._client, redis_cache._redis_available)
    try:
        redis_cache._local_cache.set("rm:test:k", "local", 60)
        redis_cache._client, redis_cache._redis_available = Broken(), True
        assert asyncio.run(redis_cache._get("rm:test:k")) == "local"
        assert dependencies.is_degraded("valkey")
    finally:
        redis_cache._client, redis_cache._redis_available = saved
        redis_cache._local_cache.delete("rm:test:k")


def test_ready_reports_the_error_type_only(monkeypatch):
    from app.main import app
    from app.db import database as db_module

    class Boom:
        async def __aenter__(self):
            raise RuntimeError("password authentication failed for user roundmate at db.internal")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(db_module, "SessionLocal", lambda: Boom())
    res = TestClient(app).get("/ready")
    assert res.status_code == 503
    body = res.json()
    assert body["reason"] == "database_unavailable" and body["error_type"] == "RuntimeError"
    assert "password" not in res.text and "db.internal" not in res.text
    assert dependencies.is_degraded("postgres")


def test_health_lists_dependency_states_and_pending_writes():
    from app.main import app
    reliability.segment_buffer.add({"session_id": "s"})
    body = TestClient(app).get("/health").json()
    assert set(body["checks"]["dependencies"]) >= {"postgres", "valkey", "asr", "llm"}
    assert body["checks"]["pending_writes"]["transcript_segments"] == 1


def test_ready_fails_only_on_fatal_config_not_on_warnings(monkeypatch):
    """Prod had /ready = 503 because INITIAL_ADMIN_EMAILS was empty (a warning startup ignores)."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "JWT_SECRET", "x" * 48)
    monkeypatch.setattr(settings, "DATABASE_URL", settings.DATABASE_URL or "sqlite+aiosqlite:///./ci-test.db")
    monkeypatch.setattr(settings, "INITIAL_ADMIN_EMAILS", "")
    res = TestClient(app).get("/ready")
    assert res.status_code == 200, res.text
    assert any("INITIAL_ADMIN_EMAILS" in w for w in res.json()["config_warnings"])

    monkeypatch.setattr(settings, "JWT_SECRET", "")  # fatal
    res = TestClient(app).get("/ready")
    assert res.status_code == 503 and res.json()["reason"] == "invalid_config"
    assert not any("INITIAL_ADMIN_EMAILS" in e for e in res.json()["errors"])
