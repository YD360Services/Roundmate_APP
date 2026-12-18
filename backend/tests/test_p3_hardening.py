"""Third hardening pass (security checklist 21, 29, 30, 32, 42, 56, 63): body and socket ceilings, account
deletion reaching cached copies, and no model output in the logs."""
import asyncio
import pathlib
import re
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

APP = pathlib.Path(__file__).resolve().parents[1] / "app"


def _limited_app():
    from app.core.traffic_limits import BodyLimitMiddleware
    app = FastAPI()
    app.add_middleware(BodyLimitMiddleware)

    @app.post("/api/v1/echo")
    @app.post("/api/v1/resumes/upload")
    async def echo(request: Request):
        return {"n": len(await request.body())}
    return app


def _post(app, path, content, headers=None):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post(path, content=content, headers=headers)
    return asyncio.run(run())


async def _chunks(total, size=512 * 1024):
    while total > 0:
        yield b"x" * min(size, total)
        total -= size


def test_body_limit_declared_and_chunked():
    from app.core.traffic_limits import MAX_JSON_BODY
    app = _limited_app()
    assert _post(app, "/api/v1/echo", b"x" * MAX_JSON_BODY).json() == {"n": MAX_JSON_BODY}
    assert _post(app, "/api/v1/echo", b"x" * (MAX_JSON_BODY + 1)).status_code == 413
    # No Content-Length: the size is only known while reading.
    assert _post(app, "/api/v1/echo", _chunks(MAX_JSON_BODY + 1)).status_code == 413


def test_uploads_keep_their_larger_limit():
    from app.core.traffic_limits import MAX_FILE_BODY, MAX_JSON_BODY, body_limit_for
    assert _post(_limited_app(), "/api/v1/resumes/upload", b"x" * (MAX_JSON_BODY * 2)).status_code == 200
    assert body_limit_for("/api/v1/answers/screenshot") == MAX_FILE_BODY


def test_support_screenshots_still_fit():
    """The web app allows a 5 MB image on a ticket, which is ~6.7 MB as base64 inside the JSON body."""
    from app.api.tickets import MAX_ATTACHMENT_CHARS
    from app.core.traffic_limits import body_limit_for
    for path in ("/api/v1/tickets", "/api/v1/tickets/t-1/reply", "/api/tickets"):
        assert body_limit_for(path) > MAX_ATTACHMENT_CHARS * 2, path
    assert body_limit_for("/api/v1/answers") < MAX_ATTACHMENT_CHARS


def test_every_file_endpoint_gets_the_file_limit():
    """A new upload route must not silently fall under the small limit."""
    from app.core.traffic_limits import MAX_FILE_BODY, body_limit_for
    from app.main import app
    checked = 0
    for path, ops in app.openapi()["paths"].items():
        for op in ops.values():
            if isinstance(op, dict) and "multipart/form-data" in str((op.get("requestBody") or {}).get("content", {}).keys()):
                checked += 1
                assert body_limit_for(path) == MAX_FILE_BODY, path
    assert checked


def test_real_app_refuses_an_oversized_body_before_auth():
    from app.core.traffic_limits import MAX_JSON_BODY
    from app.main import app
    res = _post(app, "/api/v1/answers/transcript", b"x" * (MAX_JSON_BODY + 1))
    assert res.status_code == 413
    res = _post(app, "/api/v1/answers/transcript", _chunks(MAX_JSON_BODY + 1), {"Idempotency-Key": "k", "Authorization": "Bearer x"})
    assert res.status_code == 413


class _FakeSocket:
    def __init__(self, message):
        self.message, self.closed = message, None

    async def receive(self):
        return self.message

    async def close(self, code=1000, reason=""):
        self.closed = code


def _drain(message, count, clock=lambda: 0.0):
    from app.core.traffic_limits import SocketGuard
    ws = _FakeSocket(message)
    guard = SocketGuard(ws, clock=clock)

    async def run():
        for _ in range(count):
            await guard.receive()
    return ws, run


def test_socket_guard_allows_real_traffic():
    # One minute of the smallest browser frames, then a minute of heartbeats.
    for message, n in (({"bytes": b"\0" * 256}, 7500), ({"text": '{"event":"heartbeat.ping"}'}, 60)):
        ws, run = _drain(message, n)
        asyncio.run(run())
        assert ws.closed is None


@pytest.mark.parametrize("message,count", [
    ({"text": "x" * 300_000}, 1), ({"text": "{}"}, 601), ({"bytes": b"\0" * 65536}, 500), ({"bytes": b"\0"}, 30_001)])
def test_socket_guard_closes_a_flood(message, count):
    ws, run = _drain(message, count)
    with pytest.raises(WebSocketDisconnect):
        asyncio.run(run())
    assert ws.closed == 4413


def test_socket_guard_budget_resets_each_window():
    t = {"now": 0.0}

    def clock():
        t["now"] += 0.2      # 300 messages a minute, for much longer than one window
        return t["now"]
    ws, run = _drain({"text": "{}"}, 2000, clock)
    asyncio.run(run())
    assert ws.closed is None


def test_every_live_socket_loop_uses_the_guard():
    for name in ("websockets.py", "mock_transcription.py"):
        src = (APP / "api" / name).read_text(encoding="utf8")
        assert "await guarded.receive()" in src
        assert not re.search(r"await (client_)?ws\.receive\(\)", src)


def test_model_output_and_provider_bodies_are_not_logged():
    bad = re.compile(r"logger\.\w+\(.*\{(raw_response|full_response|raw_resp|\w+\.text)\b")
    hits = [f"{p.name}:{i}" for p in APP.rglob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf8").splitlines(), 1) if bad.search(line)]
    assert hits == []


def test_account_deletion_clears_cached_copies_and_consent(monkeypatch):
    from app.cache.redis import redis_cache
    from app.core.job_queue import execute_privacy_deletion
    from app.db import database
    from app.db.database import Base
    from app.db.models import IntelligenceConsent, JobDescription, KnowledgeDocument, Resume, Session as S, User

    uid, other = uuid.uuid4(), uuid.uuid4()
    sid, rid, did, jid, keep_sid, keep_rid = (uuid.uuid4() for _ in range(6))
    gone = [f"rm:session:{sid}:repeat:abc", f"rm:session:{sid}:questions", f"rm:manifest:{sid}", f"resume:{rid}",
            f"rm:resume:{rid}:text", f"knowledge:{did}", f"jd:{jid}", f"jd:active:{uid}", f"ctx:active_resume:{uid}",
            f"rm:privacy:consent:{uid}"]
    kept = [f"rm:session:{keep_sid}:questions", f"rm:resume:{keep_rid}:text"]

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "SessionLocal", Session)
        async with Session() as db:
            for u, mail in ((uid, "gone@example.com"), (other, "kept@example.com")):
                db.add(User(id=u, email=mail, password_hash="x"))
                db.add(IntelligenceConsent(user_id=str(u)))
            db.add(S(id=sid, user_id=uid, session_name="s", company_name="c", role_name="r"))
            db.add(Resume(id=rid, user_id=uid, file_name="r.pdf", parsed_content="PRIVATE"))
            db.add(KnowledgeDocument(id=did, user_id=uid, document_name="d", document_type="document", content="PRIVATE"))
            db.add(JobDescription(id=jid, user_id=uid, company_name="c", role_name="r", description="PRIVATE"))
            await db.commit()
        for k in gone + kept:
            await redis_cache.set_cached_item(k, "PRIVATE")
        await execute_privacy_deletion({"user_id": str(uid), "scope": "account"})
        async with Session() as db:
            assert [c.user_id for c in (await db.execute(select(IntelligenceConsent))).scalars()] == [str(other)]
        assert [k for k in gone if await redis_cache.get_cached_item(k)] == []
        assert [k for k in kept if not await redis_cache.get_cached_item(k)] == []
        await engine.dispose()
    asyncio.run(run())
