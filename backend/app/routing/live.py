"""Live-answer glue for the routing target (B.4, B.5, B.9): built by the answer paths (WebSocket and REST), async,
and never on the router's own hot path.

- route_context(): question type and complexity (a follow-up takes the previous question's), the session as the
  canary bucket, and the model that answered this question's provisional answer (sticky, B.9).
- remember(): after an answer, which model gave it, so the final answer can reuse it and a quick re-ask can be
  counted against it.
- answer_finished(): the online quality signal (B.5): kept, or failed validation.

One Valkey key per (session, normalized question): rm:session:{id}:route:{sha}, holding model id, question type,
whether it was a final answer and when. A hash of the question, never its text.
"""
import hashlib
import json
import logging
import time
from typing import Any, Dict, Optional

from app.core.config import settings
from app.routing.features import RouteContext

logger = logging.getLogger(__name__)

REGENERATE_WINDOW_S = 30.0   # the same question answered again this soon = the user regenerated (B.5)
MIN_WORDS = 2


def _key(session_id: Optional[str], question: Optional[str]) -> Optional[str]:
    if not session_id or not question:
        return None
    from app.services.predictive_engine import normalize_question
    norm = normalize_question(question)
    if len(norm.split()) < MIN_WORDS:
        return None
    return f"rm:session:{session_id}:route:{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:32]}"


async def _get(key: Optional[str]) -> Optional[Dict[str, Any]]:
    if key is None:
        return None
    try:
        from app.cache.redis import redis_cache
        raw = await redis_cache.get_cached_item(key)
        data = json.loads(raw) if raw else None
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug("[Routing] route record lookup skipped (%s)", type(exc).__name__)
        return None


async def route_context(session_id: Optional[str], question: Optional[str], is_provisional: bool = False,
                        previous_question: Optional[str] = None) -> RouteContext:
    """Never raises; with no session or cache it still classifies the question."""
    if previous_question is None and session_id:
        try:
            from app.services.context_orchestrator import context_orchestrator
            asked = await context_orchestrator.get_questions(session_id)
            previous_question = asked[-1] if asked else None
        except Exception:
            previous_question = None
    ctx = RouteContext.for_question(question or "", previous_question, session_id)
    record = await _get(_key(session_id, question))
    if record:
        model = str(record.get("model") or "")
        # Sticky only after a provisional answer (B.9: so it can be promoted). After a final answer the same question
        # again means the user wanted a different answer, so it must not be pinned to the model that gave it.
        if (not is_provisional and not record.get("final")
                and bool(getattr(settings, "ROUTING_STICKY_PER_QUESTION", True))):
            ctx.sticky_model = model
        if (not is_provisional and record.get("final") and model
                and time.time() - float(record.get("ts") or 0) < REGENERATE_WINDOW_S):
            # Asked for again straight after a final answer: that answer didn't satisfy (B.5).
            _signal(model, str(record.get("qtype") or ctx.question_type), bad=True)
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("routing.regenerated")
    return ctx


async def remember(session_id: Optional[str], question: Optional[str], ctx: Optional[RouteContext],
                   final: bool) -> None:
    """After an answer: which model gave it (for B.9 and the B.5 regenerate check)."""
    key = _key(session_id, question)
    if key is None or ctx is None or not ctx.model_used:
        return
    try:
        from app.cache.redis import redis_cache
        await redis_cache.set_cached_item(
            key, json.dumps({"model": ctx.model_used, "qtype": ctx.question_type, "final": bool(final),
                             "ts": round(time.time(), 1), "policy": ctx.policy_version}, separators=(",", ":")),
            expire_seconds=int(getattr(settings, "ROUTING_STICKY_TTL_S", 600) or 600))
    except Exception as exc:
        logger.debug("[Routing] route record store skipped (%s)", type(exc).__name__)


def answer_finished(ctx: Optional[RouteContext], valid: bool) -> None:
    """B.5 signal for a completed live answer: kept (valid) or failed validation."""
    if ctx is None or not ctx.model_used or ctx.interrupted:
        return
    _signal(ctx.model_used, ctx.question_type, bad=not valid)


def _signal(model: str, question_type: str, bad: bool) -> None:
    from app.routing import route_stats
    from app.routing.stats import SIGNAL_BAD, SIGNAL_KEPT
    route_stats.record_signal(model, question_type or "any", SIGNAL_BAD if bad else SIGNAL_KEPT)
