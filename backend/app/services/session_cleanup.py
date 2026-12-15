"""End live sessions that have had no activity for SESSION_INACTIVE_END_MINUTES (default 10).

A session only ends when the client says so (End session / `session.end`), so without this one left open (tab
closed, laptop asleep, sign-out, crash, or a client stuck with its socket still open) stays "In Progress" forever.
A session counts as inactive when it is `created` or `active` and, for SESSION_INACTIVE_END_MINUTES:
- the session row hasn't changed,
- no transcript or answer was saved for it, and
- no transcript arrived on a live socket of it in this process.

An open socket alone does not keep a session alive: a stuck client can hold its connection with nothing happening.
The session goes through the normal state machine to `ended` (so the summary and usage jobs run), with `ended_at`
set to its last activity, not to the time of the cleanup; the caller then closes its open sockets.
Paused sessions are left alone: pausing is a choice.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, List, Optional

from sqlalchemy import func, select

logger = logging.getLogger(__name__)

BATCH = 100
INTERVAL_S = 60

# Unix time of the last transcript a live socket of the session received in this process, or None.
LiveActivity = Callable[[str], Optional[float]]


def _naive_utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


async def end_inactive_sessions(db, live_activity: LiveActivity = lambda _sid: None,
                                now: Optional[datetime] = None, after_minutes: Optional[float] = None) -> List[str]:
    """End up to BATCH inactive sessions. Returns the ids of the sessions it ended."""
    from app.core.config import settings
    from app.db.models import QuestionAnswer, Session, TranscriptBlock
    from app.services.session_lifecycle import InvalidTransition, transition

    minutes = float(after_minutes if after_minutes is not None
                    else getattr(settings, "SESSION_INACTIVE_END_MINUTES", 10))
    cutoff = (now or datetime.utcnow()) - timedelta(minutes=minutes)

    last_transcript = (select(func.max(TranscriptBlock.created_at))
                       .where(TranscriptBlock.session_id == Session.id).scalar_subquery())
    last_answer = (select(func.max(QuestionAnswer.created_at))
                   .where(QuestionAnswer.session_id == Session.id).scalar_subquery())
    changed = func.coalesce(Session.updated_at, Session.started_at)
    rows = (await db.execute(
        select(Session, last_transcript, last_answer)
        .where(Session.status.in_(("created", "active")))
        .where(changed < cutoff)
        .order_by(changed.asc())
        .limit(BATCH)
    )).all()

    ended: List[str] = []
    for session, transcript_at, answer_at in rows:
        sid = str(session.id)
        live_ts = live_activity(sid)
        # All naive UTC (UTCDateTime); strip any zone a driver might still attach, so max() can compare them.
        times = [t.replace(tzinfo=None) for t in (session.started_at, session.updated_at, transcript_at, answer_at)
                 if t is not None]
        if live_ts:
            times.append(_naive_utc(live_ts))
        if not times:
            continue
        last = max(times)
        if last >= cutoff:
            continue
        session.ended_at = last
        try:
            if await transition(db, session, "ended"):
                ended.append(sid)
        except InvalidTransition:
            await db.rollback()
    return ended


async def cleanup_loop(live_activity: LiveActivity,
                       on_ended: Optional[Callable[[str], Awaitable[None]]] = None,
                       interval_s: float = INTERVAL_S, initial_delay_s: float = 60.0) -> None:
    await asyncio.sleep(initial_delay_s)        # let startup migrations finish first
    while True:
        try:
            from app.db import database
            if database.SessionLocal is not None:
                async with database.SessionLocal() as db:
                    ended = await end_inactive_sessions(db, live_activity)
                if ended:
                    from app.core.telemetry import metrics_registry
                    metrics_registry.incr("sessions.auto_ended", len(ended))
                    logger.info("[Sessions] ended %d inactive session(s)", len(ended))
                    if on_ended is not None:
                        for sid in ended:
                            try:
                                await on_ended(sid)
                            except Exception as exc:
                                logger.warning("[Sessions] closing sockets of an ended session failed (%s)",
                                               type(exc).__name__)
        except Exception as exc:   # never let the loop die
            logger.warning("[Sessions] inactive-session cleanup failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval_s)
