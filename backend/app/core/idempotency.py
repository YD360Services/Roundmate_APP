"""
HTTP contract middleware (LLD #8).

1. `Idempotency-Key` on authenticated writes (POST/PUT/PATCH/DELETE under /api): the first request
   with a key runs and its response (status, content type, body) is kept for 24 h; a retry with the
   same key and the same body gets that response again (`Idempotent-Replayed: true`) without running
   the handler twice. The same key with a different body is refused (422); a retry while the first
   one is still running is refused (409). 5xx responses are not kept, so they can be retried.
   Keys are scoped to the caller's credential, so two users can never see each other's responses.
2. Legacy `/api/...` paths (the same routers as `/api/v1/...`) answer with `Deprecation: true` and a
   `Link` to the `/api/v1` successor, so clients can move over before the alias is removed.

Pure ASGI (not BaseHTTPMiddleware) so streaming responses pass through untouched.
"""
import base64
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from app.cache.redis import redis_cache

logger = logging.getLogger("roundmate.idempotency")

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
MAX_REQUEST_BYTES = 1_000_000      # larger bodies (uploads) are not deduplicated
MAX_STORED_BYTES = 256_000         # larger responses are not kept for replay
PENDING_TTL_S = 120
RESULT_TTL_S = 86400
SKIP_SUFFIXES = ("/stream",)       # streamed answers are never replayed


def _header(scope: Dict[str, Any], name: bytes) -> Optional[str]:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return None


async def _send_json(send, status: int, detail: str) -> None:
    body = json.dumps({"type": "about:blank", "title": "Idempotency conflict", "status": status, "detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/problem+json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class ApiContractMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path: str = scope.get("path") or ""
        send = self._with_deprecation(path, send)

        key = (_header(scope, b"idempotency-key") or "").strip()
        auth = _header(scope, b"authorization") or ""
        if (
            not key or scope.get("method") not in WRITE_METHODS or not path.startswith("/api/")
            or not auth or path.endswith(SKIP_SUFFIXES)
        ):
            return await self.app(scope, receive, send)
        if not KEY_RE.match(key):
            return await _send_json(send, 400, "Idempotency-Key must be 1-128 characters of A-Z a-z 0-9 _ . : -")

        length = _header(scope, b"content-length")
        if length and length.isdigit() and int(length) > MAX_REQUEST_BYTES:
            return await self.app(scope, receive, send)

        # Buffer the body so it can be hashed and then handed to the app unchanged.
        chunks: List[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if not message.get("more_body"):
                break
        body = b"".join(chunks)

        route = path[len("/api/v1"):] if path.startswith("/api/v1/") else path[len("/api"):]
        principal = hashlib.sha256(auth.encode()).hexdigest()[:24]
        fingerprint = hashlib.sha256(scope["method"].encode() + b" " + route.encode() + b"\n" + body).hexdigest()
        cache_key = f"rm:idem:http:{principal}:{key}"

        claimed = await redis_cache._set_nx(cache_key, json.dumps({"state": "pending", "fp": fingerprint}), ttl=PENDING_TTL_S)
        if not claimed:
            raw = await redis_cache._get(cache_key)
            try:
                prior = json.loads(raw) if raw else None
            except ValueError:
                prior = None
            if not prior:
                return await _send_json(send, 409, "A request with this Idempotency-Key is still being processed.")
            if prior.get("fp") != fingerprint:
                return await _send_json(send, 422, "This Idempotency-Key was already used for a different request.")
            if prior.get("state") != "done":
                return await _send_json(send, 409, "A request with this Idempotency-Key is still being processed.")
            stored = base64.b64decode(prior.get("body") or "")
            headers = [(b"content-type", (prior.get("ct") or "application/json").encode()),
                       (b"content-length", str(len(stored)).encode()),
                       (b"idempotent-replayed", b"true")]
            await send({"type": "http.response.start", "status": int(prior.get("status") or 200), "headers": headers})
            await send({"type": "http.response.body", "body": stored})
            return

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        status_holder: Dict[str, Any] = {}
        out: List[bytes] = []
        out_size = 0
        too_big = False

        async def capture_send(message):
            nonlocal out_size, too_big
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["ct"] = next((v.decode("latin-1") for k, v in message.get("headers", []) if k.lower() == b"content-type"), "")
            elif message["type"] == "http.response.body":
                part = message.get("body", b"")
                out_size += len(part)
                if out_size <= MAX_STORED_BYTES:
                    out.append(part)
                else:
                    too_big = True
            await send(message)

        try:
            await self.app(scope, replay_receive, capture_send)
        except Exception:
            await redis_cache._del(cache_key)
            raise
        status = int(status_holder.get("status") or 500)
        ct = str(status_holder.get("ct") or "")
        if status >= 500 or too_big or ct.startswith("text/event-stream"):
            await redis_cache._del(cache_key)   # let the client retry with the same key
            return
        record = {"state": "done", "fp": fingerprint, "status": status, "ct": ct,
                  "body": base64.b64encode(b"".join(out)).decode()}
        await redis_cache._set(cache_key, json.dumps(record), ttl=RESULT_TTL_S)

    @staticmethod
    def _with_deprecation(path: str, send):
        if not path.startswith("/api/") or path.startswith("/api/v1/"):
            return send
        successor = ("/api/v1" + path[len("/api"):]).encode()

        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers: List[Tuple[bytes, bytes]] = list(message.get("headers", []))
                headers.append((b"deprecation", b"true"))
                headers.append((b"link", b"<" + successor + b'>; rel="successor-version"'))
                message = {**message, "headers": headers}
            await send(message)
        return wrapped
