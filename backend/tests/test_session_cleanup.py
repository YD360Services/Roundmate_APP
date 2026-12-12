"""Abandoned live sessions are ended (services/session_cleanup.py); used, live or paused ones are left alone."""
import asyncio
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import QuestionAnswer, Session, TranscriptBlock
from app.services.session_cleanup import end_abandoned_sessions

NOW = datetime(2026, 12, 12, 12, 0, 0)


def _session(name, status, last_change_h):
    t = NOW - timedelta(hours=last_change_h)
    return Session(session_name=name, company_name="Test Co", role_name="Java Developer", status=status,
                   started_at=t, created_at=t, updated_at=t)


def test_ends_only_abandoned_sessions_with_ended_at_at_last_activity():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session_ = async_sessionmaker(engine, expire_on_commit=False)
        async with Session_() as db:
            abandoned = _session("abandoned", "active", 50)          # like the Dec 10 card
            created = _session("never started", "created", 5)
            recent_answer = _session("answer 1 h ago", "active", 6)
            live = _session("socket open", "active", 6)
            paused = _session("paused", "paused", 50)
            fresh = _session("fresh", "active", 1)
            done = _session("done", "ended", 50)
            db.add_all([abandoned, created, recent_answer, live, paused, fresh, done])
            await db.flush()
            db.add(TranscriptBlock(session_id=abandoned.id, speaker="interviewer", content="x",
                                   created_at=NOW - timedelta(hours=49)))
            db.add(QuestionAnswer(session_id=recent_answer.id, question="q", answer="a", source_type="transcript",
                                  created_at=NOW - timedelta(hours=1)))
            await db.commit()

            n = await end_abandoned_sessions(db, is_live=lambda sid: sid == str(live.id), now=NOW, after_hours=2)
            assert n == 2
            for s in (abandoned, created, recent_answer, live, paused, fresh, done):
                await db.refresh(s)
            assert (abandoned.status, created.status) == ("ended", "ended")
            # ended at its last activity (the transcript 49 h ago), not at cleanup time
            assert abandoned.ended_at == NOW - timedelta(hours=49)
            assert created.ended_at == NOW - timedelta(hours=5)
            assert [s.status for s in (recent_answer, live, paused, fresh)] == ["active", "active", "paused", "active"]

            assert await end_abandoned_sessions(db, now=NOW, after_hours=2, is_live=lambda sid: sid == str(live.id)) == 0
        await engine.dispose()
    asyncio.run(run())
