"""Size and rate ceilings on what a client can send (security checklist 21, 29, 30, 32, 66).

- BodyLimitMiddleware: refuses an HTTP body over the limit (413) before it is buffered or parsed, whether the
  size is declared in Content-Length or only discovered while reading (chunked requests).
- SocketGuard: wraps a live socket's receive(). A client that floods it (text or audio far beyond what a real
  microphone produces) is closed with 4413 instead of running up CPU and speech-to-text cost.

The numbers are several times what the web and desktop clients send, including a burst after a reconnect.
"""
import json
import logging
import time
from typing import Any, Callable, Dict

from fastapi import WebSocketDisconnect

from app.core.alerts import security_event

logger = logging.getLogger("roundmate.limits")

MAX_JSON_BODY = 4 * 1024 * 1024            # long transcripts and pasted documents fit comfortably
MAX_FILE_BODY = 32 * 1024 * 1024           # 20 MB of screenshots is ~27 MB as base64
FILE_PATHS = ("/upload", "/screenshot")    # path endings; each endpoint also has its own tighter cap
IMAGE_JSON_PATHS = ("/platform-reports/", "/tickets/")   # these carry screenshots as base64 inside JSON


def body_limit_for(path: str) -> int:
    path = path.rstrip("/")
    if path.endswith(FILE_PATHS) or any(part in path + "/" for part in IMAGE_JSON_PATHS):
        return MAX_FILE_BODY
    return MAX_JSON_BODY


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = body_limit_for(scope.get("path") or "")
        declared = next((v for k, v in scope.get("headers") or [] if k.lower() == b"content-length"), b"")
        if declared.isdigit() and int(declared) > limit:
            return await self._refuse(send, limit)

        received = 0
        too_large = responded = False

        async def limited_receive():
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    too_large = True
                    raise _BodyTooLarge()
            return message

        async def limited_send(message):
            nonlocal responded
            # The framework turns the exception above into its own 400; send the real reason instead.
            if too_large and not responded:
                responded = True
                return await self._refuse(send, limit)
            if too_large and received > limit and message["type"].startswith("http.response"):
                return
            if message["type"] == "http.response.start":
                responded = True
            await send(message)

        try:
            await self.app(scope, limited_receive, limited_send)
        except _BodyTooLarge:
            if not responded:
                await self._refuse(send, limit)

    @staticmethod
    async def _refuse(send, limit: int) -> None:
        body = json.dumps({"type": "about:blank", "title": "Payload Too Large", "status": 413,
                           "detail": f"The request is too large. The limit is {limit // (1024 * 1024)} MB."}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [
            (b"content-type", b"application/problem+json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


WS_WINDOW_S = 60.0
WS_MAX_TEXT_CHARS = 256_000
WS_MAX_TEXT_PER_WINDOW = 600               # clients send a heartbeat and a few requests a minute
WS_MAX_FRAMES_PER_WINDOW = 30_000          # the smallest browser audio frame (8 ms) is 7,500 a minute
WS_MAX_BYTES_PER_WINDOW = 30 * 1024 * 1024  # 16 kHz 16-bit speech is about 2 MB a minute
WS_CLOSE_FLOOD = 4413


class SocketGuard:
    """Per-connection budget. `receive()` is a drop-in for `websocket.receive()`."""

    def __init__(self, ws: Any, clock: Callable[[], float] = time.monotonic):
        self._ws = ws
        self._clock = clock
        self._start = clock()
        self._used: Dict[str, int] = {"text": 0, "frames": 0, "bytes": 0}

    def _over_budget(self, message: Dict[str, Any]) -> bool:
        now = self._clock()
        if now - self._start >= WS_WINDOW_S:
            self._start = now
            self._used = {"text": 0, "frames": 0, "bytes": 0}
        text, data = message.get("text"), message.get("bytes")
        if text:
            self._used["text"] += 1
            return len(text) > WS_MAX_TEXT_CHARS or self._used["text"] > WS_MAX_TEXT_PER_WINDOW
        if data:
            self._used["frames"] += 1
            self._used["bytes"] += len(data)
            return self._used["frames"] > WS_MAX_FRAMES_PER_WINDOW or self._used["bytes"] > WS_MAX_BYTES_PER_WINDOW
        return False

    async def receive(self) -> Dict[str, Any]:
        message = await self._ws.receive()
        if self._over_budget(message):
            logger.warning("[SocketGuard] closing a live socket that exceeded its message budget")
            security_event("rate_limited")
            try:
                await self._ws.close(code=WS_CLOSE_FLOOD, reason="Too much data on this connection")
            except Exception:
                pass
            raise WebSocketDisconnect(code=WS_CLOSE_FLOOD)
        return message
