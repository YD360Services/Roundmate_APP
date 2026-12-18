"""Fourth hardening pass (security checklist 25, 29, 60, 64, 66): live message validation, jobs during a cache
outage, security and spend alerts, the migration role, and pinned CI actions."""
import asyncio
import json
import pathlib
import re
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SID = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(autouse=True)
def _fresh_counters():
    from app.core import alerts
    alerts._security_events.clear()
    alerts._last_sent.clear()
    yield
    alerts._security_events.clear()
    alerts._last_sent.clear()


def _parse(message, sid=SID):
    from app.core.socket_events import parse_client_event
    return parse_client_event(message if isinstance(message, str) else json.dumps(message), sid)


@pytest.mark.parametrize("message", [
    {"protocol_version": 1, "event": "session.start", "session_id": SID},
    {"protocol_version": 1, "event": "heartbeat.ping", "session_id": SID.upper()},
    {"event": "generation.cancel", "session_id": SID, "generation_id": None, "reason": "user_cancelled"},
    {"event": "answer.request", "promote_only": True, "question": "Why?", "prediction_id": "p", "answer_id": "a",
     "model": None, "source_type": "transcript"},
    {"type": "KeepAlive"}, {"action": "stop"}, {"event": "session.pause"},
])
def test_messages_the_real_clients_send_are_accepted(message):
    name, data = _parse(message)
    assert name == (message.get("event") or message.get("type") or message.get("action"))
    assert data == message


@pytest.mark.parametrize("message", [
    "not json", "[]", '"text"', "null", "[" * 100_000, {}, {"event": ["answer.request"]}, {"event": {"a": 1}},
    {"event": "admin.grant"},
    {"event": "answer.request", "question": {"$gt": ""}},
    {"event": "answer.request", "question": "x" * 20_001},
    {"event": "answer.request", "question": "ok", "question_id": "x" * 201},
    {"event": "generation.cancel", "generation_id": ["a"]},
    {"event": "session.end", "session_id": "99999999-2222-4333-8444-555555555555"},
])
def test_malformed_and_forged_messages_are_dropped(message):
    assert _parse(message) == (None, {})


def test_every_socket_loop_parses_through_the_validator():
    for name in ("websockets.py", "mock_transcription.py"):
        src = (ROOT / "backend/app/api" / name).read_text(encoding="utf8")
        assert 'json.loads(msg["text"])' not in src
        assert 'parse_client_event(msg["text"]' in src


class _DownClient:
    """A cache server that refuses every command."""
    def __getattr__(self, name):
        async def fail(*a, **k):
            raise ConnectionError("down")
        return fail


def test_background_jobs_still_run_while_the_cache_is_down(monkeypatch):
    from app.cache.redis import redis_cache
    from app.core.job_queue import JobQueueManager
    monkeypatch.setattr(redis_cache, "_client", _DownClient())
    monkeypatch.setattr(redis_cache, "_redis_available", True)

    async def run():
        q, done = JobQueueManager(num_workers=1), asyncio.Event()

        async def handler(payload):
            done.set()
        q.register_handler("privacy_deletion", handler)
        await q.enqueue("privacy_deletion", {})
        await q.start_workers()
        try:
            await asyncio.wait_for(done.wait(), timeout=5)
        finally:
            await q.stop_workers()
    asyncio.run(run())


def test_rate_limit_counter_still_counts_while_the_cache_is_down(monkeypatch):
    from app.cache.redis import redis_cache
    monkeypatch.setattr(redis_cache, "_client", _DownClient())
    monkeypatch.setattr(redis_cache, "_redis_available", True)
    key = f"rl-outage-{time.time()}"

    async def run():
        return [await redis_cache.incr_window(key, 60) for _ in range(3)]
    assert asyncio.run(run()) == [1, 2, 3]


def test_failed_jobs_and_socket_abuse_raise_one_alert_per_burst(monkeypatch):
    from app.core import alerts
    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda key, text: sent.append(key) or True)
    for kind in ("jobs_failed", "socket_flood", "socket_rejected", "accounts_deleted"):
        for _ in range(alerts.SECURITY_THRESHOLDS[kind][0]):
            alerts.security_event(kind)
    assert sent == ["security.jobs_failed", "security.socket_flood", "security.socket_rejected", "security.accounts_deleted"]


def test_usage_rows_drive_the_spend_alert_once(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core import alerts
    from app.core.config import settings
    from app.db.database import Base
    from app.db.models import AITokenUsage
    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda key, text: sent.append(key) or True)
    monkeypatch.setattr(settings, "AI_SPEND_ALERT_USD_PER_HOUR", 1.0)
    monkeypatch.setitem(alerts._spend, "usd", 0.0)
    monkeypatch.setitem(alerts._spend, "since", time.monotonic())

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as db:
            for _ in range(5):
                db.add(AITokenUsage(provider="openai", model="m", estimated_cost_usd=0.4))
                await db.commit()
        await engine.dispose()
    asyncio.run(run())
    assert sent == ["security.ai_spend"]


def test_migrations_can_use_their_own_database_role():
    src = (ROOT / "backend/migrations/env.py").read_text(encoding="utf8")
    assert "settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL" in src


def test_ci_actions_are_pinned_and_workflows_limit_their_token():
    files = list((ROOT / ".github/workflows").glob("*.yml"))
    assert files
    for f in files:
        src = f.read_text(encoding="utf8")
        unpinned = [u for u in re.findall(r"uses:\s*(\S+)", src) if not re.search(r"@[0-9a-f]{40}$", u)]
        assert unpinned == [], f.name
        assert re.search(r"^permissions:", src, re.M), f.name
