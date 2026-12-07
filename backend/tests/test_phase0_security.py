"""
Phase 0 security regressions (LLD gap audit 2026-12-04, kept outside the repo in ../audits/ §0, S1-S10).

Each test pins a hole that existed before: unauthenticated token relay by email, logout of any
user by email, shared fixed WebSocket session ids, fail-open WS handshake, Deepgram URL parameter
injection, canned/spliced LLM answers, spoofable X-Forwarded-For rate-limit keys.

Isolated in-memory SQLite via a dependency override (and SessionLocal patch for the WS handshake).
"""
import asyncio
import uuid
import urllib.parse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.api.websockets as ws_mod
from app.api.auth import router as auth_router
from app.cache.redis import ValkeySessionCoordinator
from app.core.config import settings
from app.core.security import create_access_token
from app.db.database import Base, get_db
from app.db.models import Session as SessionModel, User
from app.services import ai_service
from app.services.deepgram_service import DeepgramService

ALICE_ID, BOB_ID = uuid.uuid4(), uuid.uuid4()
ALICE_TOKEN = "aaaaaaaa-1111-4bbb-8ccc-000000000001"
BOB_TOKEN = "bbbbbbbb-2222-4bbb-8ccc-000000000002"
ALICE_SESSION, BOB_SESSION, ENDED_SESSION = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


async def _setup():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        s.add(User(id=ALICE_ID, email="alice@example.com", password_hash="x", active_session_token=ALICE_TOKEN))
        s.add(User(id=BOB_ID, email="bob@example.com", password_hash="x", active_session_token=BOB_TOKEN))
        for sid, uid, st in ((ALICE_SESSION, ALICE_ID, "active"), (BOB_SESSION, BOB_ID, "active"), (ENDED_SESSION, ALICE_ID, "ended")):
            s.add(SessionModel(id=sid, user_id=uid, session_name="s", company_name="c", role_name="r", status=st))
        await s.commit()
    return engine, Session


def _run(fn):
    async def wrapper():
        engine, Session = await _setup()

        async def override_db():
            async with Session() as s:
                yield s

        app = FastAPI()
        app.include_router(auth_router, prefix="/api")
        app.include_router(ws_mod.router)
        app.dependency_overrides[get_db] = override_db
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        try:
            await fn(client, Session)
        finally:
            await client.aclose()
            await engine.dispose()
    asyncio.run(wrapper())


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# ── S1: desktop sync relay ────────────────────────────────────────────────────

def test_sync_relay_requires_auth_and_is_single_use_by_code_only():
    code = "sync_1733300000000_abc123"

    async def t(c, _S):
        # unauthenticated POST is rejected
        r = await c.post("/api/auth/sync-session", json={"code": code, "email": "alice@example.com", "token": "planted"})
        assert r.status_code == 401
        # authenticated caller can't relay a token that isn't their own credential
        r = await c.post("/api/auth/sync-session", headers=_auth(BOB_TOKEN),
                         json={"code": code, "email": "alice@example.com", "token": ALICE_TOKEN})
        assert r.status_code == 403
        # own token: stored under the code, identity taken from the verified user (not the body)
        r = await c.post("/api/auth/sync-session", headers=_auth(ALICE_TOKEN),
                         json={"code": code, "email": "someone-else@example.com", "token": ALICE_TOKEN})
        assert r.status_code == 200, r.text
        # lookup by email no longer exists
        r = await c.get("/api/auth/sync-session", params={"email": "alice@example.com"})
        assert r.json().get("token") is None
        # by code: once, then gone
        r = await c.get("/api/auth/sync-session", params={"code": code})
        body = r.json()
        assert body["success"] is True and body["token"] == ALICE_TOKEN and body["email"] == "alice@example.com"
        r = await c.get("/api/auth/sync-session", params={"code": code})
        assert r.json().get("token") is None
    _run(t)


def test_sync_relay_rejects_short_guessable_codes():
    async def t(c, _S):
        r = await c.post("/api/auth/sync-session", headers=_auth(ALICE_TOKEN),
                         json={"code": "abc", "email": "a@example.com", "token": ALICE_TOKEN})
        assert r.status_code == 400
    _run(t)


# ── S2: logout / force-logout / check-session ────────────────────────────────

def test_force_logout_and_logout_cannot_target_other_users():
    async def t(c, Session):
        r = await c.post("/api/auth/force-logout", json={"email": "bob@example.com"})
        assert r.status_code == 401
        r = await c.post("/api/auth/logout", json={"email": "bob@example.com"})
        assert r.status_code == 401
        r = await c.post("/api/auth/logout", json={"email": "bob@example.com", "login_token": "wrong"})
        assert r.status_code == 401
        async with Session() as s:
            assert (await s.get(User, BOB_ID)).active_session_token == BOB_TOKEN
        # the owner (proving the session token) can log out
        r = await c.post("/api/auth/logout", json={"email": "bob@example.com", "login_token": BOB_TOKEN})
        assert r.status_code == 200
        async with Session() as s:
            assert (await s.get(User, BOB_ID)).active_session_token is None
        # authenticated force-logout acts only on the caller, ignoring body identifiers
        r = await c.post("/api/auth/force-logout", headers=_auth(ALICE_TOKEN), json={"email": "nobody@example.com"})
        assert r.status_code == 200
        async with Session() as s:
            assert (await s.get(User, ALICE_ID)).active_session_token is None
    _run(t)


def test_check_session_has_no_hardcoded_admin_bypass():
    async def t(c, _S):
        r = await c.post("/api/auth/check-session", json={"email": "admin@roundmate.ai"})
        assert r.json().get("has_session") is False
    _run(t)


def test_check_existing_session_does_not_look_up_by_email():
    async def t(c, _S):
        r = await c.post("/api/auth/check-existing-session",
                         json={"firebase_uid": "not-alice", "email": "alice@example.com"})
        body = r.json()
        assert body["has_conflict"] is False and "email" not in body
    _run(t)


# ── S3/S4: WebSocket ticket + handshake ──────────────────────────────────────

def test_ws_ticket_requires_uuid_existing_owned_live_session():
    async def t(c, _S):
        for sid in ("legacy-session-id", "default_session"):
            r = await c.post("/api/v1/ws/ticket", params={"session_id": sid}, headers=_auth(ALICE_TOKEN))
            assert r.status_code == 400, sid
        r = await c.post("/api/v1/ws/ticket", params={"session_id": str(uuid.uuid4())}, headers=_auth(ALICE_TOKEN))
        assert r.status_code == 404
        r = await c.post("/api/v1/ws/ticket", params={"session_id": str(BOB_SESSION)}, headers=_auth(ALICE_TOKEN))
        assert r.status_code == 403
        r = await c.post("/api/v1/ws/ticket", params={"session_id": str(ENDED_SESSION)}, headers=_auth(ALICE_TOKEN))
        assert r.status_code == 409
        r = await c.post("/api/v1/ws/ticket", params={"session_id": str(ALICE_SESSION)}, headers=_auth(ALICE_TOKEN))
        assert r.status_code == 200 and r.json()["ticket"]
    _run(t)


class _FakeWS:
    def __init__(self, query=None, headers=None):
        self.query_params = query or {}
        self.headers = headers or {}


def _handshake_cases(monkeypatch, env):
    monkeypatch.setattr(settings, "ENVIRONMENT", env)

    async def t(_c, Session):
        monkeypatch.setattr(ws_mod.db_module, "SessionLocal", Session)
        alice_jwt = create_access_token(ALICE_ID)
        hs = ws_mod.validate_ws_handshake
        results = {
            "non_uuid": await hs(_FakeWS(headers={"authorization": f"Bearer {alice_jwt}"}), "legacy-session-id"),
            "unknown": await hs(_FakeWS(headers={"authorization": f"Bearer {alice_jwt}"}), str(uuid.uuid4())),
            "not_owner": await hs(_FakeWS(headers={"authorization": f"Bearer {alice_jwt}"}), str(BOB_SESSION)),
            "ended": await hs(_FakeWS(headers={"authorization": f"Bearer {alice_jwt}"}), str(ENDED_SESSION)),
            "owner": await hs(_FakeWS(headers={"authorization": f"Bearer {alice_jwt}"}), str(ALICE_SESSION)),
            "anonymous": await hs(_FakeWS(), str(ALICE_SESSION)),
        }
        ticket = await ValkeySessionCoordinator.issue_ws_ticket(str(ALICE_SESSION), str(ALICE_ID))
        results["ticket"] = await hs(_FakeWS(query={"ticket": ticket}), str(ALICE_SESSION))
        results["ticket_replay"] = await hs(_FakeWS(query={"ticket": ticket}), str(ALICE_SESSION))
        bob_ticket = await ValkeySessionCoordinator.issue_ws_ticket(str(BOB_SESSION), str(ALICE_ID))
        results["ticket_not_owner"] = await hs(_FakeWS(query={"ticket": bob_ticket}), str(BOB_SESSION))
        return results

    out = {}

    async def capture(c, S):
        out.update(await t(c, S))
    _run(capture)
    return out


def test_ws_handshake_fails_closed_in_production(monkeypatch):
    r = _handshake_cases(monkeypatch, "production")
    for case in ("non_uuid", "unknown", "not_owner", "ended", "anonymous", "ticket_replay", "ticket_not_owner"):
        assert r[case] is None, case
    assert r["owner"]["user_id"] == str(ALICE_ID)
    assert r["ticket"]["user_id"] == str(ALICE_ID)


def test_ws_handshake_rejects_unknown_sessions_even_in_local_dev(monkeypatch):
    r = _handshake_cases(monkeypatch, "local")
    assert r["non_uuid"] is None and r["unknown"] is None and r["not_owner"] is None
    assert r["anonymous"] is not None  # local dev convenience, existing session only


def test_legacy_fixed_id_ws_routes_refuse_connections():
    app = FastAPI()
    app.include_router(ws_mod.router)
    with TestClient(app) as client:
        for path in ("/ws/deepgram", "/ws/transcribe"):
            with pytest.raises(Exception):
                with client.websocket_connect(path) as ws:
                    assert ws.receive_json()["close_code"] == 4404  # refusal notice, then the close
                    ws.receive_json()


# ── S5: Deepgram URL injection ───────────────────────────────────────────────

def test_language_param_cannot_inject_deepgram_params():
    url = DeepgramService.get_websocket_url("en&callback=https://evil.example/x")
    params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert "callback" not in params
    assert params["language"] == ["en"]
    assert urllib.parse.parse_qs(urllib.parse.urlparse(DeepgramService.get_websocket_url("hi-IN")).query)["language"] == ["hi"]


# ── S7/S8: no canned answers, no mid-stream provider splicing ────────────────

class _Delta:
    def __init__(self, text):
        self.choices = [type("C", (), {"delta": type("D", (), {"content": text})()})()]


class _FailingStream:
    def __aiter__(self):
        self._n = 0
        return self

    async def __anext__(self):
        self._n += 1
        if self._n == 1:
            return _Delta("first-token")
        raise RuntimeError("provider dropped mid-stream")


def _fake_client(stream_factory):
    class _Completions:
        async def create(self, **kw):
            return stream_factory()
    return type("Client", (), {"chat": type("Chat", (), {"completions": _Completions()})()})()


class _GoodStream:
    def __init__(self):
        self._sent = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._sent:
            raise StopAsyncIteration
        self._sent = True
        return _Delta("SPLICED-FROM-OTHER-MODEL")


def test_stream_never_splices_a_second_model_after_visible_output(monkeypatch):
    monkeypatch.setattr(ai_service, "get_groq_client", lambda: _fake_client(_FailingStream))
    monkeypatch.setattr(ai_service, "get_openai_client", lambda: _fake_client(_GoodStream))

    async def collect():
        got = []
        with pytest.raises(ai_service.LLMStreamInterruptedError):
            async for chunk in ai_service.stream_llm("q", "sys", model="openai/gpt-oss-120b"):
                got.append(chunk)
        return got
    assert asyncio.run(collect()) == ["first-token"]


def test_stream_with_no_provider_raises_instead_of_canned_text(monkeypatch):
    for getter in ("get_groq_client", "get_openai_client", "get_gemini_client", "get_anthropic_client", "get_xai_client"):
        monkeypatch.setattr(ai_service, getter, lambda: None)

    async def collect():
        out = []
        async for chunk in ai_service.stream_llm("Explain Redis", "sys", model="gpt-4o-mini"):
            out.append(chunk)
        return out
    with pytest.raises(ai_service.LLMUnavailableError):
        asyncio.run(collect())


# ── S9: rate-limit client IP ─────────────────────────────────────────────────

def _req(xff):
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [(b"x-forwarded-for", xff.encode())],
                    "client": ("10.0.0.1", 1234), "query_string": b""})


def test_rate_limit_ip_ignores_client_supplied_forwarded_entries(monkeypatch):
    from app.core.rate_limiter import client_ip_for_limits
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    # client forged "1.1.1.1"; Render's edge appended the real address last
    assert client_ip_for_limits(_req("1.1.1.1, 203.0.113.7")) == "203.0.113.7"
    assert client_ip_for_limits(_req("9.9.9.9, 8.8.8.8, 203.0.113.7")) == "203.0.113.7"
