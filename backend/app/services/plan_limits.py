"""
Per-plan usage limits (LLD #60), stored as data in the `plan_limits` table, not in code.

Each row is keyed by the plan name exactly as stored on `users.plan` (matched case-insensitively);
the row named "*" applies to any plan without its own row. A NULL column means "no plan-specific
limit": concurrency and session length then fall back to the global settings
(WS_MAX_CONNECTIONS_PER_USER, WS_MAX_SESSION_SECONDS) and the daily counters are unlimited.
Migration 0008 seeds the known plans with all-NULL rows, so behaviour is unchanged until an admin
sets values (PUT /api/admin/plan-limits/{plan_name}).

Daily counters live in Valkey, keyed by user and UTC day, and are shared across workers.
"""
import logging
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from app.core.config import settings

logger = logging.getLogger("roundmate.plan_limits")

DEFAULT_PLAN_KEY = "*"
_CACHE_TTL_S = 60.0
_cache: Dict[str, Tuple[float, "PlanLimits"]] = {}


@dataclass(frozen=True)
class PlanLimits:
    plan_name: str
    daily_audio_minutes: Optional[int] = None
    daily_answers: Optional[int] = None
    max_concurrent_sockets: Optional[int] = None
    max_session_minutes: Optional[int] = None

    @property
    def concurrent_sockets(self) -> int:
        return int(self.max_concurrent_sockets or settings.WS_MAX_CONNECTIONS_PER_USER)

    @property
    def session_seconds(self) -> int:
        if self.max_session_minutes:
            return int(self.max_session_minutes) * 60
        return int(settings.WS_MAX_SESSION_SECONDS)


def clear_cache() -> None:
    _cache.clear()


async def get_plan_limits(db, plan: Optional[str]) -> PlanLimits:
    """Limits for a plan name (cached for a minute). Never raises: on any error, global defaults."""
    key = (plan or "").strip().lower()
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_S:
        return hit[1]
    limits = PlanLimits(plan_name=plan or DEFAULT_PLAN_KEY)
    try:
        from sqlalchemy import func, select
        from app.db.models import PlanLimit
        rows = (await db.execute(
            select(PlanLimit).where(func.lower(PlanLimit.plan_name).in_([key, DEFAULT_PLAN_KEY]))
        )).scalars().all()
        row = next((r for r in rows if r.plan_name.lower() == key), None) or next(
            (r for r in rows if r.plan_name == DEFAULT_PLAN_KEY), None)
        if row is not None:
            limits = PlanLimits(
                plan_name=row.plan_name,
                daily_audio_minutes=row.daily_audio_minutes,
                daily_answers=row.daily_answers,
                max_concurrent_sockets=row.max_concurrent_sockets,
                max_session_minutes=row.max_session_minutes,
            )
    except Exception as e:
        logger.warning(f"[PlanLimits] lookup failed ({type(e).__name__}); using global defaults")
    _cache[key] = (time.monotonic(), limits)
    return limits


async def limits_for_user(user_id: Optional[str]) -> PlanLimits:
    """Look up the user's plan and its limits in a short-lived DB session."""
    if not user_id:
        return PlanLimits(plan_name=DEFAULT_PLAN_KEY)
    try:
        import uuid
        from app.db import database
        from app.db.models import User
        if database.SessionLocal is None:
            return PlanLimits(plan_name=DEFAULT_PLAN_KEY)
        async with database.SessionLocal() as db:
            user = await db.get(User, uuid.UUID(str(user_id)))
            return await get_plan_limits(db, getattr(user, "plan", None))
    except Exception as e:
        logger.debug(f"[PlanLimits] user plan lookup failed ({type(e).__name__})")
        return PlanLimits(plan_name=DEFAULT_PLAN_KEY)


def _day() -> str:
    return time.strftime("%Y%m%d", time.gmtime())


def _answers_key(user_id: str) -> str:
    return f"rm:user:{user_id}:answers:{_day()}"


def _audio_key(user_id: str) -> str:
    return f"rm:user:{user_id}:audio_s:{_day()}"


async def consume_answer(user_id: Optional[str], limits: PlanLimits) -> bool:
    """Count one answer for today. False (and nothing counted) if the plan's daily cap is reached."""
    if not user_id or not limits.daily_answers:
        return True
    from app.cache.redis import redis_cache
    used = await redis_cache._incr(_answers_key(str(user_id)), ttl=2 * 86400)
    if used > int(limits.daily_answers):
        await redis_cache._incr_by(_answers_key(str(user_id)), -1, ttl=2 * 86400)
        return False
    return True


async def audio_seconds_used(user_id: Optional[str]) -> int:
    """Seconds of live audio already used today (no plan needed, so it can be read alongside the plan)."""
    if not user_id:
        return 0
    from app.cache.redis import redis_cache
    return int(await redis_cache._get(_audio_key(str(user_id))) or 0)


def audio_seconds_left(limits: PlanLimits, used: int) -> Optional[int]:
    """Seconds of live audio left today, or None when the plan has no daily audio cap."""
    if not limits.daily_audio_minutes:
        return None
    return max(0, int(limits.daily_audio_minutes) * 60 - used)


async def audio_seconds_remaining(user_id: Optional[str], limits: PlanLimits) -> Optional[int]:
    """Seconds of live audio left today, or None when the plan has no daily audio cap."""
    if not user_id or not limits.daily_audio_minutes:
        return None
    return audio_seconds_left(limits, await audio_seconds_used(user_id))


async def record_audio_seconds(user_id: Optional[str], seconds: float) -> None:
    if not user_id or seconds <= 0:
        return
    from app.cache.redis import redis_cache
    await redis_cache._incr_by(_audio_key(str(user_id)), int(round(seconds)), ttl=2 * 86400)
