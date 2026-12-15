"""Server-side inactivity limit on the per-login session token (SESSION_IDLE_TIMEOUT_MINUTES)."""
import asyncio
import uuid
from datetime import datetime, timedelta

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.websockets as ws_mod
from app.api.auth import router as auth_router
from app.core.config import settings
from app.core import session_tokens as st
from app.db.database import Base, get_db
from app.db.models import User

UID = uuid.uuid4()
TOKEN = "cccccccc-3333-4bbb-8ccc-000000000003"


async def _setup(last_seen):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        u = User(id=UID, email="idle@example.com", password_hash="x")
        st.assign_session_token(u, TOKEN)
        u.active_session_last_seen_at = last_seen
        s.add(u)
        await s.commit()
    return engine, Session


def _run(fn, last_seen):
    async def wrapper():
        engine, Session = await _setup(last_seen)

        async def override_db():
            async with Session() as s:
                yield s

        app = FastAPI()
        app.include_router(auth_router, prefix="/api")
        app.dependency_overrides[get_db] = override_db
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        try:
            await fn(client, Session)
        finally:
            await client.aclose()
            await engine.dispose()
    asyncio.run(wrapper())


def _auth():
    return {"Authorization": f"Bearer {TOKEN}"}


def _ago(minutes):
    return datetime.utcnow() - timedelta(minutes=minutes)


# ── pure helpers ────────────────────────────────────────────────────────────────────────────────

def test_idle_expiry_respects_limit_grace_and_legacy_null(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MINUTES", 30)
    monkeypatch.setattr(settings, "SESSION_IDLE_GRACE_SECONDS", 120)
    u = User(email="x@example.com", password_hash="x")
    st.assign_session_token(u, TOKEN)
    assert not st.session_expired(u)
    u.active_session_last_seen_at = _ago(31)  # inside the 2-minute grace
    assert not st.session_idle_expired(u)
    u.active_session_last_seen_at = _ago(33)
    assert st.session_idle_expired(u) and st.session_expired(u)
    assert st.expiry_reason(u) == "idle_timeout"
    u.active_session_last_seen_at = None  # rows from before migration 0015: not tracked, not expired
    assert not st.session_expired(u)


def test_idle_enforcement_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MINUTES", 0)
    u = User(email="x@example.com", password_hash="x")
    st.assign_session_token(u, TOKEN)
    u.active_session_last_seen_at = _ago(24 * 60)
    assert st.idle_timeout() is None and not st.session_expired(u)


def test_activity_writes_are_throttled():
    u = User(email="x@example.com", password_hash="x")
    now = datetime.utcnow()
    u.active_session_last_seen_at = now - timedelta(seconds=10)
    assert st.mark_session_activity(u, now) is False
    u.active_session_last_seen_at = now - timedelta(seconds=90)
    assert st.mark_session_activity(u, now) is True and u.active_session_last_seen_at == now


# ── endpoints ───────────────────────────────────────────────────────────────────────────────────

def test_authenticated_request_slides_the_idle_window():
    async def t(c, Session):
        r = await c.post("/api/auth/activity", headers=_auth())
        assert r.status_code == 200, r.text
        assert r.json()["idle_timeout_seconds"] == settings.SESSION_IDLE_TIMEOUT_MINUTES * 60
        async with Session() as s:
            seen = (await s.get(User, UID)).active_session_last_seen_at
        assert seen is not None and datetime.utcnow() - seen < timedelta(minutes=1)
    _run(t, _ago(20))


def test_idle_token_is_rejected_and_not_revived():
    async def t(c, Session):
        r = await c.post("/api/auth/activity", headers=_auth())
        assert r.status_code == 401
        async with Session() as s:
            seen = (await s.get(User, UID)).active_session_last_seen_at
        assert datetime.utcnow() - seen > timedelta(minutes=40)  # a rejected call is not activity
    _run(t, _ago(45))


def test_check_session_reports_idle_timeout_only_to_token_holder_and_is_not_activity():
    async def t(c, Session):
        r = await c.post("/api/auth/check-session", json={"user_id": str(UID), "login_token": TOKEN})
        body = r.json()
        assert body["valid"] is False and body["reason"] == "idle_timeout"
        # someone who only knows the user id learns nothing: without a token the endpoint doesn't look the user up
        r = await c.post("/api/auth/check-session", json={"user_id": str(UID)})
        assert r.json() == {"valid": True, "has_session": False}
    _run(t, _ago(45))

    async def t2(c, Session):
        r = await c.post("/api/auth/check-session", json={"user_id": str(UID), "login_token": TOKEN})
        assert r.json()["valid"] is True
        async with Session() as s:
            seen = (await s.get(User, UID)).active_session_last_seen_at
        assert datetime.utcnow() - seen > timedelta(minutes=19)  # passive poll does not slide the window
    _run(t2, _ago(20))


def test_logout_after_idle_still_clears_the_session():
    async def t(c, Session):
        r = await c.post("/api/auth/logout", json={"user_id": str(UID), "login_token": TOKEN})
        assert r.status_code == 200, r.text
        async with Session() as s:
            assert (await s.get(User, UID)).active_session_token is None
        r = await c.post("/api/auth/logout", json={"user_id": str(UID), "login_token": "wrong-token-value"})
        assert r.status_code == 401
    _run(t, _ago(45))


def test_legacy_row_without_last_seen_keeps_working_and_starts_tracking():
    async def t(c, Session):
        r = await c.post("/api/auth/activity", headers=_auth())
        assert r.status_code == 200
        async with Session() as s:
            assert (await s.get(User, UID)).active_session_last_seen_at is not None
    _run(t, None)


# ── live session keeps the token alive ────────────────────────────────────────────────────────

def test_open_live_session_marks_activity(monkeypatch):
    async def t(_c, Session):
        import app.db.database as dbm
        monkeypatch.setattr(dbm, "SessionLocal", Session)
        await ws_mod.mark_live_session_activity(str(UID))
        async with Session() as s:
            seen = (await s.get(User, UID)).active_session_last_seen_at
        assert datetime.utcnow() - seen < timedelta(minutes=1)
        # junk ids are ignored, never raise
        await ws_mod.mark_live_session_activity("not-a-uuid")
        await ws_mod.mark_live_session_activity(None)
    _run(t, _ago(25))
