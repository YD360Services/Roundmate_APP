"""
Server-side entitlements and live-session metering (LLD #7/#15, option A).

The server is the source of truth for what a user may use:

- **Unlimited**: admins, and users whose subscription (weekly/monthly/yearly) has not expired, or
  who hold a lifetime pass.
- **Token users**: `users.tokens_balance`. A live session costs `LIVE_TOKEN_BLOCK_COST` (0.5) per
  `LIVE_TOKEN_BLOCK_MINUTES` (30) of session time (start to end, mic or not); block 0 when it starts.

Every balance change is a row in `token_ledger` (append-only). Charges are unique per
(session_id, block_index), so a reconnect or a second worker can never charge the same half hour
twice; purchases are unique per external reference (PayU txnid), so a purchase is credited once.

`ENTITLEMENT_MODE` controls enforcement: "off" (nothing), "shadow" (meter and log, never block),
"enforce" (refuse/close when out of tokens; the default). An unrecognised value falls back to "shadow".
"""
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings

logger = logging.getLogger("roundmate.entitlements")

# Server-side catalogue. MUST match Sutra-AI-Frontend/src/config/pricing.ts and api/_payu.js.
# kind: "tokens" grants tokens; "subscription" grants unlimited live time for `days` (None = lifetime).
PLAN_CATALOG: Dict[str, Dict[str, Any]] = {
    "token_1": {"title": "1 Session Token", "base_inr": 299, "kind": "tokens", "tokens": 1},
    "token_2": {"title": "2 Tokens Pack", "base_inr": 549, "kind": "tokens", "tokens": 2},
    "token_3": {"title": "3 Tokens Pack", "base_inr": 749, "kind": "tokens", "tokens": 3},
    "weekly": {"title": "Weekly Pass", "base_inr": 1099, "kind": "subscription", "days": 7},
    "monthly": {"title": "Monthly Subscription", "base_inr": 2699, "kind": "subscription", "days": 30},
    "yearly": {"title": "Yearly Subscription", "base_inr": 9999, "kind": "subscription", "days": 365},
    "lifetime": {"title": "Lifetime Pass", "base_inr": 24999, "kind": "subscription", "days": None},
    # Retired, still resolvable for orders placed before retirement.
    "ai_time_starter": {"title": "AI Time - 3 Tokens", "base_inr": 1199, "kind": "tokens", "tokens": 3},
    "ai_time_pro": {"title": "AI Time - 7 Tokens", "base_inr": 1999, "kind": "tokens", "tokens": 7},
    "ai_time_max": {"title": "AI Time - 12 Tokens", "base_inr": 2999, "kind": "tokens", "tokens": 12},
}
GST_RATE = 0.18


def plan_total_inr(plan_id: str) -> Optional[float]:
    plan = PLAN_CATALOG.get(plan_id)
    if plan is None:
        return None
    base = int(plan["base_inr"])
    return float(base + round(base * GST_RATE))


def plan_id_for_productinfo(productinfo: str) -> Optional[str]:
    """PayU productinfo is the plan title with non-alphanumerics removed (api/_payu.js planTotal)."""
    clean = "".join(ch for ch in (productinfo or "") if ch.isalnum())[:30]
    for pid, plan in PLAN_CATALOG.items():
        if "".join(ch for ch in plan["title"] if ch.isalnum())[:30] == clean:
            return pid
    return None


def mode() -> str:
    m = (settings.ENTITLEMENT_MODE or "shadow").strip().lower()
    return m if m in ("off", "shadow", "enforce") else "shadow"


def block_seconds() -> int:
    return max(60, int(settings.LIVE_TOKEN_BLOCK_MINUTES) * 60)


def block_cost() -> float:
    return float(settings.LIVE_TOKEN_BLOCK_COST)


def block_due_at(block_index: int) -> int:
    """Metered seconds at which block `block_index` is charged. Block 0 is due at connect; every later
    block gets LIVE_TOKEN_GRACE_SECONDS past its half-hour mark (0-30:59 = 0.5, 31-60:59 = 1.0, ...)."""
    if block_index <= 0:
        return 0
    return block_index * block_seconds() + max(0, int(settings.LIVE_TOKEN_GRACE_SECONDS))


def tokens_for_duration(seconds: float) -> float:
    """Tokens a session of this length costs (same rule as the meter)."""
    blocks = 1
    while seconds >= block_due_at(blocks):
        blocks += 1
    return blocks * block_cost()


async def is_admin(db: AsyncSession, email: Optional[str]) -> bool:
    """Same rule as deps.require_admin_user: admin_emails table, then INITIAL_ADMIN_EMAILS."""
    clean = (email or "").strip().lower()
    if not clean:
        return False
    from app.db.models import AdminEmail
    if (await db.execute(select(AdminEmail.id).where(func.lower(AdminEmail.email) == clean))).first():
        return True
    return clean in {e.strip().lower() for e in (settings.INITIAL_ADMIN_EMAILS or "").split(",") if e.strip()}


def subscription_active(user: Any, now: Optional[datetime] = None) -> bool:
    now = now or datetime.utcnow()
    kind = (getattr(user, "subscription_plan", None) or "").lower()
    if kind == "lifetime":
        return True
    exp = getattr(user, "subscription_expires_at", None)
    return bool(kind) and exp is not None and exp > now


async def is_unlimited(db: AsyncSession, user: Any) -> bool:
    return subscription_active(user) or await is_admin(db, getattr(user, "email", None))


async def summary(db: AsyncSession, user: Any) -> Dict[str, Any]:
    unlimited = await is_unlimited(db, user)
    return {
        "mode": mode(),
        "unlimited": unlimited,
        "tokens_balance": round(float(user.tokens_balance or 0), 2),
        "tokens_used": round(float(user.tokens_used or 0), 2),
        "subscription_plan": user.subscription_plan,
        "subscription_expires_at": user.subscription_expires_at.isoformat() + "Z" if user.subscription_expires_at else None,
        "block_minutes": int(settings.LIVE_TOKEN_BLOCK_MINUTES),
        "block_cost": block_cost(),
        "can_start_live_session": unlimited or float(user.tokens_balance or 0) >= block_cost(),
    }


@dataclass
class ChargeResult:
    ok: bool
    reason: str            # "unlimited" | "charged" | "already_paid" | "insufficient_tokens" | "no_user"
    balance: float = 0.0


async def charge_live_block(db: AsyncSession, user_id: str, session_id: str, block_index: int) -> ChargeResult:
    """Charge one live-time block for a session, exactly once. Commits on success."""
    from app.db.models import TokenLedger, User
    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return ChargeResult(False, "no_user")
    user = await db.get(User, uid)
    if user is None:
        return ChargeResult(False, "no_user")
    if await is_unlimited(db, user):
        return ChargeResult(True, "unlimited", float(user.tokens_balance or 0))
    paid = (await db.execute(select(TokenLedger.id).where(
        TokenLedger.session_id == str(session_id), TokenLedger.block_index == int(block_index),
        TokenLedger.kind == "charge",
    ))).first()
    if paid:
        return ChargeResult(True, "already_paid", float(user.tokens_balance or 0))
    cost = block_cost()
    # Atomic conditional debit: never goes negative, safe across workers.
    res = await db.execute(
        update(User)
        .where(User.id == uid, User.tokens_balance >= cost)
        .values(tokens_balance=User.tokens_balance - cost, tokens_used=User.tokens_used + cost)
        .execution_options(synchronize_session=False)
    )
    if not getattr(res, "rowcount", 0):
        await db.rollback()
        await db.refresh(user)
        return ChargeResult(False, "insufficient_tokens", float(user.tokens_balance or 0))
    balance = float((await db.execute(select(User.tokens_balance).where(User.id == uid))).scalar() or 0)
    db.add(TokenLedger(
        user_id=str(uid), kind="charge", amount=-cost, balance_after=balance,
        session_id=str(session_id), block_index=int(block_index), reason="live_session",
    ))
    try:
        await db.commit()
    except IntegrityError:
        # Another worker charged this block first; our debit rolls back with the transaction.
        await db.rollback()
        return ChargeResult(True, "already_paid", balance + cost)
    return ChargeResult(True, "charged", balance)



# --- Session time --------------------------------------------------------------------------------
# A live session is charged by its own clock, not by whether audio is flowing: block 0 when it starts, block k
# once it has run block_due_at(k) seconds (30:59 -> 1.0, 60:59 -> 1.5, ...). It runs from started_at to
# ended_at (still open: now). Sessions left open end on their own after SESSION_INACTIVE_END_MINUTES with
# ended_at at their last activity (services/session_cleanup.py), so a forgotten tab does not keep charging.
# Paused time counts: pauses are not timed separately.

def session_elapsed_seconds(session: Any, now: Optional[datetime] = None) -> float:
    start = getattr(session, "started_at", None) or getattr(session, "created_at", None)
    if start is None:
        return 0.0
    end = getattr(session, "ended_at", None) or now or datetime.utcnow()
    return max(0.0, (end - start).total_seconds())


def blocks_due(elapsed_seconds: float) -> int:
    """Blocks a session of this length must have paid (block 0 is due at once)."""
    blocks = 1
    while elapsed_seconds >= block_due_at(blocks):
        blocks += 1
    return blocks


async def settle_session(db: AsyncSession, user_id: str, session_id: str,
                         now: Optional[datetime] = None) -> ChargeResult:
    """Charge every block this session's time has made due and is not paid yet. Commits each charge.
    ok=False ("insufficient_tokens") stops at the first block the balance cannot cover."""
    from app.db.models import Session
    try:
        sid = uuid.UUID(str(session_id))
    except (ValueError, TypeError):
        return ChargeResult(False, "no_session")
    session = await db.get(Session, sid)
    if session is None:
        return ChargeResult(False, "no_session")
    due = blocks_due(session_elapsed_seconds(session, now))
    paid = await paid_blocks(db, str(sid))
    result = ChargeResult(True, "already_paid")
    while paid < due:
        result = await charge_live_block(db, user_id, str(sid), paid)
        if not result.ok or result.reason == "unlimited":
            return result
        paid += 1
    return result


async def paid_blocks(db: AsyncSession, session_id: str) -> int:
    from app.db.models import TokenLedger
    return int((await db.execute(select(func.count(TokenLedger.id)).where(
        TokenLedger.session_id == str(session_id), TokenLedger.kind == "charge",
    ))).scalar() or 0)


async def credit(
    db: AsyncSession, user: Any, *, kind: str, tokens: float = 0.0, subscription_plan: Optional[str] = None,
    subscription_days: Optional[int] = None, external_ref: Optional[str] = None, plan_id: Optional[str] = None,
    reason: str = "", created_by: Optional[str] = None,
) -> bool:
    """Add tokens and/or extend a subscription, recorded in the ledger. Idempotent on external_ref.
    Returns False if this external_ref was already credited. Commits."""
    from app.db.models import TokenLedger
    if external_ref and (await db.execute(select(TokenLedger.id).where(TokenLedger.external_ref == external_ref))).first():
        return False
    if tokens:
        before = float(user.tokens_balance or 0)
        user.tokens_balance = max(0.0, before + float(tokens))
        tokens = float(user.tokens_balance) - before   # ledger records what actually changed
    if subscription_plan:
        if subscription_plan == "lifetime":
            user.subscription_plan, user.subscription_expires_at = "lifetime", None
        else:
            now = datetime.utcnow()
            start = user.subscription_expires_at if subscription_active(user, now) and user.subscription_expires_at else now
            user.subscription_plan = subscription_plan
            user.subscription_expires_at = start + timedelta(days=int(subscription_days or 0))
    db.add(TokenLedger(
        user_id=str(user.id), kind=kind, amount=float(tokens), balance_after=float(user.tokens_balance or 0),
        external_ref=external_ref, plan_id=plan_id, reason=reason[:200], created_by=created_by,
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return False
    return True


async def credit_plan_purchase(db: AsyncSession, user: Any, plan_id: str, external_ref: str) -> bool:
    plan = PLAN_CATALOG[plan_id]
    if plan["kind"] == "tokens":
        return await credit(db, user, kind="purchase", tokens=float(plan["tokens"]), external_ref=external_ref,
                            plan_id=plan_id, reason=plan["title"])
    sub_plan = "lifetime" if plan["days"] is None else plan_id
    return await credit(db, user, kind="purchase", subscription_plan=sub_plan, subscription_days=plan["days"],
                        external_ref=external_ref, plan_id=plan_id, reason=plan["title"])


# --- Answers outside the live WebSocket -------------------------------------------------------------
# /answer, /answer/stream and /screenshot call the AI directly, so they need the same rule as the live
# meter, or a user with 0 tokens gets unlimited answers by calling them without the WebSocket.
#
# - With a session (the caller has already checked it is theirs): the session must be paid for up to
#   its running time (settle_session). Charges are unique per session+block, so the WebSocket meter and
#   the answers settle the same blocks without charging twice.
# - Without a session (resume analysis, end-of-session summary): FREE_SESSIONLESS_ANSWERS_PER_DAY.

@dataclass
class AnswerGate:
    ok: bool
    reason: str   # "off" | "check_failed" | "unlimited" | "session_paid" | "free_allowance" | "insufficient_tokens" | "daily_free_used"


def _free_answers_key(user_id: str) -> str:
    return f"rm:user:{user_id}:free_answers:{datetime.utcnow().strftime('%Y%m%d')}"


async def _session_paid(db: AsyncSession, user_id: str, session_id: str) -> bool:
    return (await settle_session(db, user_id, session_id)).ok


async def check_answer(user: Any, session_id: Optional[str]) -> AnswerGate:
    """May this user get an AI answer now? Shadow mode logs a refusal but allows it. Like the live meter,
    a billing failure lets the answer through (loudly) rather than taking answers down."""
    m = mode()
    if m == "off" or user is None:
        return AnswerGate(True, "off")
    try:
        gate = await _answer_gate(user, session_id)
    except Exception as e:
        logger.error(f"[Entitlement] answer check failed ({type(e).__name__}); allowing answer")
        return AnswerGate(True, "check_failed")
    if not gate.ok:
        logger.info(f"[Entitlement] {m}: answer refused reason={gate.reason} user_id={user.id}")
        if m == "shadow":
            return AnswerGate(True, gate.reason)
    return gate


async def _answer_gate(user: Any, session_id: Optional[str]) -> AnswerGate:
    from app.db import database
    async with database.SessionLocal() as db:
        if await is_unlimited(db, user):
            return AnswerGate(True, "unlimited")
        if session_id:
            gate = (AnswerGate(True, "session_paid") if await _session_paid(db, str(user.id), str(session_id))
                    else AnswerGate(False, "insufficient_tokens"))
        else:
            from app.cache.redis import redis_cache
            key = _free_answers_key(str(user.id))
            used = await redis_cache._incr(key, ttl=2 * 86400)
            allowance = max(0, int(settings.FREE_SESSIONLESS_ANSWERS_PER_DAY))
            if used <= allowance:
                gate = AnswerGate(True, "free_allowance")
            else:
                await redis_cache._incr_by(key, -1, ttl=2 * 86400)
                gate = AnswerGate(False, "daily_free_used")
    return gate


ANSWER_REFUSED_MESSAGES = {
    "insufficient_tokens": "Not enough session tokens. Top up to keep getting answers in this session.",
    "daily_free_used": "You've used today's free AI answers. Top up or upgrade to continue.",
}


# --- Free daily mock interview --------------------------------------------------------------------
# Users who are not unlimited get FREE_MOCK_INTERVIEWS_PER_DAY mock interviews per UTC day. Counted on the
# server from today's interviews that got a question (a start whose first question failed does not count),
# plus starts through the older per-request endpoint, which keeps no interview row.

def _legacy_mock_key(user_id: str) -> str:
    return f"rm:user:{user_id}:legacy_mocks:{datetime.utcnow().strftime('%Y%m%d')}"


async def mock_interviews_today(db: AsyncSession, user_id: Any) -> int:
    from sqlalchemy import or_
    from app.cache.redis import redis_cache
    from app.db.models import MockInterviewState
    day_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = int((await db.execute(select(func.count(MockInterviewState.interview_id)).where(
        MockInterviewState.user_id == uuid.UUID(str(user_id)),
        MockInterviewState.created_at >= day_start,
        or_(MockInterviewState.current_question.is_not(None), MockInterviewState.history_json != "[]"),
    ))).scalar() or 0)
    return rows + int(await redis_cache._get(_legacy_mock_key(str(user_id))) or 0)


async def check_mock_start(db: AsyncSession, user: Any, *, legacy: bool = False) -> AnswerGate:
    """May this user start a mock interview now? `legacy` counts the start (the older endpoint has no row)."""
    m = mode()
    if m == "off" or user is None:
        return AnswerGate(True, "off")
    try:
        if await is_unlimited(db, user):
            return AnswerGate(True, "unlimited")
        allowed = await mock_interviews_today(db, user.id) < max(0, int(settings.FREE_MOCK_INTERVIEWS_PER_DAY))
    except Exception as e:
        logger.error(f"[Entitlement] mock check failed ({type(e).__name__}); allowing start")
        return AnswerGate(True, "check_failed")
    if allowed:
        if legacy:
            from app.cache.redis import redis_cache
            await redis_cache._incr(_legacy_mock_key(str(user.id)), ttl=2 * 86400)
        return AnswerGate(True, "free_allowance")
    logger.info(f"[Entitlement] {m}: mock interview refused user_id={user.id}")
    return AnswerGate(m == "shadow", "daily_free_mock_used")


MOCK_REFUSED_MESSAGE = "You've used today's free mock interview. It resets tomorrow, or upgrade for unlimited practice."
