"""End live sessions that were left open (tab closed, laptop asleep, sign-out, crash) and are no longer used.

A session only ends when the client says so (End session / `session.end`), so without this an abandoned one
stays "In Progress" forever. A session counts as abandoned when it is `created` or `active` and, for
SESSION_ABANDON_AFTER_HOURS:
- the session row hasn't changed,
- no transcript or answer was saved for it, and
- no live socket for it is open in this process.

It then goes through the normal state machine to `ended` (so the summary and usage jobs run), with `ended_at`
set to its last activity, not to the time of the cleanup. Paused sessions are left alone: pausing is a choice.
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import func, select

logger = logging.getLogger(__name__)

BATCH = 100
INTERVAL_S = 15 * 60


async def end_abandoned_sessions(db, is_live: Callable[[str], bool] = lambda _sid: False,
                                 now: Optional[datetime] = None, after_hours: Optional[float] = None) -> int:
    """End up to BATCH abandoned sessions. Returns how many were ended."""
    from app.core.config import settings
    from app.db.models import QuestionAnswer, Session, TranscriptBlock
    from app.services.session_lifecycle import InvalidTransition, transition

    hours = float(after_hours if after_hours is not None else getattr(settings, "SESSION_ABANDON_AFTER_HOURS", 2))
    cutoff = (now or datetime.utcnow()) - timedelta(hours=hours)

    last_transcript = (select(func.max(TranscriptBlock.created_at))
                       .where(TranscriptBlock.session_id == Session.id).scalar_subquery())
    last_answer = (select(func.max(QuestionAnswer.created_at))
                   .where(QuestionAnswer.session_id == Session.id).scalar_subquery())
    rows = (await db.execute(
        select(Session, last_transcript, last_answer)
        .where(Session.status.in_(("created", "active")))
        .where(func.coalesce(Session.updated_at, Session.started_at) < cutoff)
        .limit(BATCH)
    )).all()

    ended = 0
    for session, transcript_at, answer_at in rows:
        # All naive UTC (UTCDateTime); strip any zone a driver might still attach, so max() can compare them.
        times = [t.replace(tzinfo=None) for t in (session.started_at, session.updated_at, transcript_at, answer_at)
                 if t is not None]
        if not times:
            continue
        last = max(times)
        if last >= cutoff or is_live(str(session.id)):
            continue
        session.ended_at = last
        try:
            if await transition(db, session, "ended"):
                ended += 1
        except InvalidTransition:
            await db.rollback()
    return ended


async def cleanup_loop(is_live: Callable[[str], bool], interval_s: float = INTERVAL_S,
                       initial_delay_s: float = 60.0) -> None:
    await asyncio.sleep(initial_delay_s)        # let startup migrations finish first
    while True:
        try:
            from app.db import database
            if database.SessionLocal is not None:
                async with database.SessionLocal() as db:
                    n = await end_abandoned_sessions(db, is_live)
                if n:
                    from app.core.telemetry import metrics_registry
                    metrics_registry.incr("sessions.auto_ended", n)
                    logger.info("[Sessions] ended %d abandoned session(s)", n)
        except Exception as exc:   # never let the loop die
            logger.warning("[Sessions] abandoned-session cleanup failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval_s)
