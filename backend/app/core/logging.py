"""
LLD v1.3 Item 59: Structured Logging with Automated Secret & PII Redaction.
Never logs raw audio, full transcripts, prompts, API keys, or bearer tokens.
"""
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict


_LOG_PII_KINDS = {"CARD", "AADHAAR", "SSN", "PAN", "IBAN"}


class RedactingLogFilter(logging.Filter):
    _PATTERNS = [
        (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
        (re.compile(r"(access_token=|token=|ticket=|api_key=)[^&\s]+", re.IGNORECASE), r"\1[REDACTED]"),
        (re.compile(r"\b(sk-[A-Za-z0-9]{10,}|AIza[A-Za-z0-9\-_]{10,}|gsk_[A-Za-z0-9]{10,})\b"), "[REDACTED_API_KEY]"),
        (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    ]

    @classmethod
    def redact_text(cls, text: str) -> str:
        out = text
        for pat, repl in cls._PATTERNS:
            out = pat.sub(repl, out)
        # R6: checksum-gated identifiers only. Phones and plain digit runs are left alone here, because logs are
        # full of ids, epoch timestamps and byte counts that would look like them.
        from app.core.pii import redact
        out, _ = redact(out, kinds=_LOG_PII_KINDS)
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact_text(record.msg)
        if record.args:
            record.args = tuple(
                self.redact_text(a) if isinstance(a, str) else a
                for a in record.args
            )
        return True


class JsonLogFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, trace_id, user_id (no content fields)."""

    def format(self, record: logging.LogRecord) -> str:
        from app.core.context import current_trace_id, current_user_id
        payload: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": RedactingLogFilter.redact_text(record.getMessage()),
        }
        trace_id = current_trace_id.get()
        if trace_id:
            payload["trace_id"] = trace_id
        user_id = current_user_id.get()
        if user_id:
            payload["user_id"] = str(user_id)
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            payload["exc"] = RedactingLogFilter.redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class RedactingTextFormatter(logging.Formatter):
    def formatException(self, ei) -> str:
        return RedactingLogFilter.redact_text(super().formatException(ei))


def _use_json() -> bool:
    from app.core.config import settings
    fmt = (settings.LOG_FORMAT or "").lower()
    if fmt:
        return fmt == "json"
    return (settings.ENVIRONMENT or "local").lower() in ("production", "staging")


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RedactingLogFilter())
    handler.setFormatter(
        JsonLogFormatter() if _use_json() else RedactingTextFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )

    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


logger = logging.getLogger("roundmate")
