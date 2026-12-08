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
from typing import Dict

logger = logging.getLogger("roundmate.alerts")

MIN_INTERVAL_S = 300.0  # at most one alert per key every 5 minutes
_last_sent: Dict[str, float] = {}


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
