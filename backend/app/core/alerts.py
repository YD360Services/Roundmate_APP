"""Operational alerts to a chat webhook (LLD #58).

When ALERT_WEBHOOK_URL is set (a Slack or Discord incoming webhook, or anything that accepts a JSON POST),
dependency state changes are posted there: Postgres / Valkey / ASR / LLM going degraded, and recovering.
Messages carry only the dependency name, the exception type and the duration: never content, ids or PII.
Fire-and-forget and rate-limited per key, so a flapping dependency can't flood the channel or slow a request.
The webhook URL is a secret: it is never logged.
"""
import asyncio
import logging
import time
from collections import deque
from typing import Deque, Dict, Tuple

logger = logging.getLogger("roundmate.alerts")

MIN_INTERVAL_S = 300.0  # at most one alert per key every 5 minutes
_last_sent: Dict[str, float] = {}


# Security events: one is normal (an expired token, a busy user), a burst is not. When `count` happen within
# `window_s` in this process, one alert goes out (then at most one per MIN_INTERVAL_S). No ids, IPs or emails.
SECURITY_THRESHOLDS: Dict[str, Tuple[int, float, str]] = {
    "auth_denied": (200, 300.0, "requests refused with 401/403: possible credential guessing or probing"),
    "rate_limited": (100, 300.0, "requests over their rate limit: possible flooding or cost abuse"),
    "oauth_rejected": (10, 300.0, "Google sign-ins rejected: possible forged sign-in links"),
    "socket_flood": (5, 300.0, "live connections closed for sending too much: possible flooding"),
    "socket_rejected": (50, 300.0, "malformed or forged live messages dropped: possible probing"),
    "jobs_failed": (5, 600.0, "background jobs gave up after all retries: deletions or uploads may be stuck"),
    "accounts_deleted": (20, 600.0, "account or data deletions requested: unusual volume"),
}
_security_events: Dict[str, Deque[float]] = {}


def security_event(kind: str) -> bool:
    """Count one security event; True when it crossed its threshold (logged, and alerted if a webhook is set)."""
    count, window_s, meaning = SECURITY_THRESHOLDS[kind]
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr(f"security.{kind}")
    except Exception:
        pass
    now = time.monotonic()
    events = _security_events.setdefault(kind, deque(maxlen=count))
    events.append(now)
    if len(events) < count or now - events[0] > window_s:
        return False
    events.clear()
    logger.warning("[Security] %d+ %s within %d min", count, meaning, int(window_s // 60))
    send_alert(f"security.{kind}", f"SECURITY: {count}+ {meaning} (within {int(window_s // 60)} min)")
    return True


_spend = {"since": 0.0, "usd": 0.0}


def record_ai_cost(usd: float) -> bool:
    """Add one answer's estimated cost; alert when an hour's total passes AI_SPEND_ALERT_USD_PER_HOUR (0 = off).
    Counted per server process, so with two workers the alert can come at up to twice the amount."""
    from app.core.config import settings
    limit = float(settings.AI_SPEND_ALERT_USD_PER_HOUR or 0)
    now = time.monotonic()
    if now - _spend["since"] >= 3600.0:
        _spend.update(since=now, usd=0.0)
    before = _spend["usd"]
    _spend["usd"] = before + max(0.0, float(usd or 0.0))
    if limit <= 0 or not before < limit <= _spend["usd"]:
        return False
    logger.warning("[Security] estimated AI spend passed $%.2f within an hour", limit)
    send_alert("security.ai_spend", f"COST: estimated AI spend passed ${limit:.2f} within an hour")
    return True


def _webhook_url() -> str:
    try:
        from app.core.config import settings
        return (getattr(settings, "ALERT_WEBHOOK_URL", "") or "").strip()
    except Exception:
        return ""


async def _post(url: str, text: str) -> None:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=5.0) as client:
            # `text` for Slack, `content` for Discord; other receivers ignore the one they don't use.
            res = await client.post(url, json={"text": text, "content": text})
        if res.status_code >= 400:
            logger.warning("[Alerts] webhook returned HTTP %s", res.status_code)
    except Exception as exc:
        logger.warning("[Alerts] webhook post failed (%s)", type(exc).__name__)


def send_alert(key: str, text: str) -> bool:
    """Queue an alert; returns False when alerts are off, rate-limited, or there is no running event loop."""
    url = _webhook_url()
    if not url:
        return False
    now = time.monotonic()
    if now - _last_sent.get(key, -MIN_INTERVAL_S) < MIN_INTERVAL_S:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _last_sent[key] = now
    try:
        from app.core.config import settings
        env = getattr(settings, "ENVIRONMENT", "") or "unknown"
    except Exception:
        env = "unknown"
    loop.create_task(_post(url, f"[RoundMate {env}] {text}"))
    return True
