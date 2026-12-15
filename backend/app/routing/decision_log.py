"""Buffered writer for route_decisions. The answer path only appends to a bounded in-memory buffer;
a background loop (started in the app lifespan) writes batches, so a slow or down Postgres never adds
latency to an answer. If the buffer is full the oldest rows are dropped (it's analytics, not billing)."""
import asyncio
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List

logger = logging.getLogger(__name__)

MAX_BUFFER = 2000
BATCH = 200

_ALLOWED = {"trace_id", "task", "routing_mode", "policy_version", "requested_model", "chain", "reasons",
            "model_used", "provider", "failovers", "first_token_ms", "status", "question_type", "hedged"}
_LIMITS = {"trace_id": 64, "task": 30, "routing_mode": 10, "policy_version": 60, "requested_model": 120,
           "chain": 500, "reasons": 500, "model_used": 120, "provider": 30, "status": 20, "question_type": 20}

_buffer: Deque[Dict[str, Any]] = deque(maxlen=MAX_BUFFER)


def record(**fields: Any) -> None:
    """Queue one decision. Unknown keys are dropped, so content can't be logged by accident."""
    row: Dict[str, Any] = {}
    for k, v in fields.items():
        if k not in _ALLOWED:
            continue
        if isinstance(v, str) and k in _LIMITS:
            v = v[: _LIMITS[k]]
        row[k] = v
    row["created_at"] = datetime.now(timezone.utc)
    _buffer.append(row)


def pending() -> List[Dict[str, Any]]:
    return list(_buffer)


def clear() -> None:
    _buffer.clear()


async def flush() -> int:
    """Write up to BATCH buffered rows. Returns how many were written; on failure they go back in the buffer."""
    from app.db import database
    if not _buffer or database.SessionLocal is None:
        return 0
    from app.db.models import RouteDecision
    rows = [_buffer.popleft() for _ in range(min(BATCH, len(_buffer)))]
    try:
        async with database.SessionLocal() as db:
            db.add_all([RouteDecision(**r) for r in rows])
            await db.commit()
        return len(rows)
    except Exception as exc:
        for r in reversed(rows):
            if len(_buffer) < MAX_BUFFER:
                _buffer.appendleft(r)
        logger.warning("[Routing] decision log flush failed (%s)", type(exc).__name__)
        return 0


async def flush_loop(interval_s: float = 5.0) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            while await flush() == BATCH:
                pass
        except Exception as exc:   # never let the loop die
            logger.warning("[Routing] decision log loop error (%s)", type(exc).__name__)
