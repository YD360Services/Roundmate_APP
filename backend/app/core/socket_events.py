"""Validation of text messages a client sends over a live socket (security checklist 29).

One parser for every socket loop, so a malformed or forged message is dropped before any handler sees it:
it must be a JSON object, name a known event, refer to this socket's own session, and carry only
text of a sensible length in the fields the handlers read.
"""
import json
import logging
from typing import Any, Dict, Optional, Tuple

from app.core.alerts import security_event

logger = logging.getLogger("roundmate.socket_events")

ANSWER_EVENTS = frozenset({"answer.request", "request_answer"})
CANCEL_EVENTS = frozenset({"generation.cancel", "prediction.cancel", "answer.cancel", "cancel", "abort", "cancel_stream"})
HEARTBEAT_EVENTS = frozenset({"heartbeat.ping", "heartbeat", "ping"})
START_EVENTS = frozenset({"session.start", "init"})
LIFECYCLE_EVENT_NAMES = frozenset({"session.pause", "session.resume", "session.end"})
KNOWN_EVENTS = (ANSWER_EVENTS | CANCEL_EVENTS | HEARTBEAT_EVENTS | START_EVENTS | LIFECYCLE_EVENT_NAMES
                | {"KeepAlive", "stop"})

MAX_QUESTION_CHARS = 20_000
_TEXT_FIELDS = {"question": MAX_QUESTION_CHARS, "model": 200, "question_id": 200, "prediction_id": 200,
                "answer_id": 200, "generation_id": 200, "session_id": 200, "source_type": 100, "reason": 500}


def parse_client_event(raw: Any, session_id: Optional[str] = None) -> Tuple[Optional[str], Dict[str, Any]]:
    """(event name, message) for a valid message, or (None, {}) when it must be ignored."""
    name, data, problem = _check(raw, session_id)
    if problem:
        # The reason only: never the message, which can hold interview text.
        logger.info("[SocketEvents] dropped a client message (%s)", problem)
        security_event("socket_rejected")
        return None, {}
    return name, data


def _check(raw: Any, session_id: Optional[str]) -> Tuple[Optional[str], Dict[str, Any], str]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None, {}, "not_json"
    if not isinstance(data, dict):
        return None, {}, "not_an_object"
    name = data.get("event") or data.get("type") or data.get("action")
    if not isinstance(name, str) or name not in KNOWN_EVENTS:
        return None, {}, "unknown_event"
    for field, limit in _TEXT_FIELDS.items():
        value = data.get(field)
        if value is None:
            continue
        if isinstance(value, int) and not isinstance(value, bool) and field != "question":
            value = data[field] = str(value)      # numeric ids are fine
        if not isinstance(value, str):
            return None, {}, f"{field}_not_text"
        if len(value) > limit:
            return None, {}, f"{field}_too_long"
    claimed = data.get("session_id")
    if session_id and claimed and claimed.lower() != str(session_id).lower():
        return None, {}, "other_session"
    return name, data, ""
