"""
Interview session state machine (LLD #10). One place decides which status changes are allowed, for
the REST endpoints and the live WebSocket alike.

    created ──► active ◄──► paused
       │           │           │
       └───────────┴───────────┴──► ended   (terminal)

"completed" is an older name for "ended": it is accepted on input and treated as the same terminal
state, so existing rows and clients keep working. A repeated request for the current state is a no-op.
"""
from datetime import datetime
from typing import Any, Dict, Optional, Set

STATES = ("created", "active", "paused", "ended")
TERMINAL = {"ended", "completed"}
TRANSITIONS: Dict[str, Set[str]] = {
    "created": {"active", "paused", "ended"},
    "active": {"paused", "ended"},
    "paused": {"active", "ended"},
    "ended": set(),
}


class InvalidTransition(ValueError):
    def __init__(self, current: str, target: str):
        super().__init__(f"Cannot transition session from '{current}' to '{target}'.")
        self.current, self.target = current, target


def normalize(state: Optional[str]) -> str:
    s = (state or "active").strip().lower()
    return "ended" if s == "completed" else s


def is_terminal(state: Optional[str]) -> bool:
    return normalize(state) == "ended"


def can_transition(current: Optional[str], target: Optional[str]) -> bool:
    cur, tgt = normalize(current), normalize(target)
    if tgt not in STATES:
        return False
    return cur == tgt or tgt in TRANSITIONS.get(cur, set())


async def transition(db, session: Any, target: str, *, tenant_id: Optional[str] = None) -> bool:
    """Move `session` (an ORM Session row) to `target` and commit. Returns True if it changed.
    Raises InvalidTransition for a move the state machine forbids. Ending a session stamps ended_at
    and queues the summary and usage-reconciliation jobs (idempotent per session)."""
    cur, tgt = normalize(session.status), normalize(target)
    if cur == tgt:
        return False
    if not can_transition(cur, tgt):
        raise InvalidTransition(cur, tgt)
    session.status = tgt
    if tgt == "ended" and not session.ended_at:
        session.ended_at = datetime.utcnow()
    await db.commit()
    if tgt == "ended":
        try:
            from app.core.job_queue import job_queue
            sid = str(session.id)
            await job_queue.enqueue("session_summary", {"session_id": sid},
                                    idempotency_key=f"summary:{sid}", tenant_id=tenant_id)
            if session.user_id:
                await job_queue.enqueue("usage_reconciliation", {"user_id": str(session.user_id)},
                                        idempotency_key=f"reconcile:{sid}", tenant_id=tenant_id)
        except Exception:
            pass
        await _settle_tokens(session)
    return True


async def _settle_tokens(session) -> None:
    """Ending a session charges any block its time made due since the last charge (up to ended_at).
    Never raises: billing must not stop a session from ending."""
    if not session.user_id:
        return
    try:
        from app.db import database
        from app.services import entitlements as ent
        if ent.mode() == "off":
            return
        async with database.SessionLocal() as db:
            await ent.settle_session(db, str(session.user_id), str(session.id))
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"[Entitlement] settle on end failed ({type(e).__name__})")
