"""Inactive live sessions are ended after 10 minutes (services/session_cleanup.py), even with a socket still open;
used and paused ones are left alone, and the open sockets of an ended session are closed with 4404."""
import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import QuestionAnswer, Session, TranscriptBlock
from app.services.session_cleanup import end_inactive_sessions

NOW = datetime(2026, 12, 12, 12, 0, 0)


def _session(name, status, last_change_min):
    t = NOW - timedelta(minutes=last_change_min)
    return Session(session_name=name, company_name="Test Co", role_name="Java Developer", status=status,
                   started_at=t, created_at=t, updated_at=t)


def _epoch(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).replace(tzinfo=timezone.utc).timestamp()


async def _db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def test_ends_sessions_idle_for_ten_minutes_with_ended_at_at_last_activity():
    async def run():
        engine, Session_ = await _db()
        async with Session_() as db:
            old = _session("old, transcript 11 min ago", "active", 50)
            created = _session("never started", "created", 12)
            recent_answer = _session("answer 9 min ago", "active", 30)
            fresh = _session("started 9 min ago", "active", 9)
            paused = _session("paused", "paused", 50)
            done = _session("done", "ended", 50)
            db.add_all([old, created, recent_answer, fresh, paused, done])
            await db.flush()
            db.add(TranscriptBlock(session_id=old.id, speaker="interviewer", content="x",
                                   created_at=NOW - timedelta(minutes=11)))
            db.add(QuestionAnswer(session_id=recent_answer.id, question="q", answer="a", source_type="transcript",
                                  created_at=NOW - timedelta(minutes=9)))
            await db.commit()

            ended = await end_inactive_sessions(db, now=NOW, after_minutes=10)
            assert sorted(ended) == sorted([str(old.id), str(created.id)])
            for s in (old, created, recent_answer, fresh, paused, done):
                await db.refresh(s)
            assert (old.status, created.status) == ("ended", "ended")
            # ended at its last activity (the transcript 11 min ago), not at cleanup time
            assert old.ended_at == NOW - timedelta(minutes=11)
            assert created.ended_at == NOW - timedelta(minutes=12)
            # pausing is a choice: a paused session is never ended by the cleanup
            assert [s.status for s in (recent_answer, fresh, paused)] == ["active", "active", "paused"]

            assert await end_inactive_sessions(db, now=NOW, after_minutes=10) == []
        await engine.dispose()
    asyncio.run(run())


def test_open_socket_alone_does_not_keep_a_session_alive():
    """A stuck client holding its socket open with nothing happening is still ended; live transcript keeps it."""
    async def run():
        engine, Session_ = await _db()
        async with Session_() as db:
            stuck = _session("socket open, silent 11 min", "active", 40)
            talking = _session("socket open, transcript 2 min ago", "active", 40)
            db.add_all([stuck, talking])
            await db.commit()
            live = {str(stuck.id): _epoch(11), str(talking.id): _epoch(2)}

            ended = await end_inactive_sessions(db, live_activity=live.get, now=NOW, after_minutes=10)
            assert ended == [str(stuck.id)]
            await db.refresh(stuck)
            await db.refresh(talking)
            assert (stuck.status, talking.status) == ("ended", "active")
            assert stuck.ended_at == NOW - timedelta(minutes=11)
        await engine.dispose()
    asyncio.run(run())


def test_default_limit_is_ten_minutes():
    from app.core.config import settings
    assert settings.SESSION_INACTIVE_END_MINUTES == 10


def test_ended_session_sockets_are_told_and_closed_with_4404():
    from app.api import websockets as ws_mod

    class FakeWS:
        def __init__(self):
            self.sent, self.closed = [], None

        async def send_text(self, text):
            self.sent.append(text)

        async def close(self, code=1000, reason=""):
            self.closed = code

    async def run():
        a, b = FakeWS(), FakeWS()
        ws_mod._session_sockets["sid-1"] = {a, b}
        try:
            await ws_mod.close_ended_session_sockets("sid-1")
            await ws_mod.close_ended_session_sockets("no-such-session")   # nothing open: no error
        finally:
            ws_mod._session_sockets.pop("sid-1", None)
        for w in (a, b):
            assert w.closed == 4404
            assert '"close_code": 4404' in w.sent[0] and "WS_REJECTED" in w.sent[0]
    asyncio.run(run())
