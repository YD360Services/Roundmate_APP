"""Round 3 hardening: browser-bound Google sign-in, verified emails only, and security alerts."""
import asyncio
import json
import urllib.parse

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.auth as auth_mod
from app.core import alerts
from app.db.database import Base, get_db

_RealClient = httpx.AsyncClient


class _FakeGoogle:
    verified = True
    exchanges = 0

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kw):
        type(self).exchanges += 1
        return httpx.Response(200, json={"access_token": "ya29.fake"})

    async def get(self, url, **kw):
        return httpx.Response(200, json={"sub": "1047840", "email": "victim@example.com", "name": "V",
                                         "email_verified": type(self).verified})


@pytest.fixture
def google(monkeypatch):
    _FakeGoogle.verified, _FakeGoogle.exchanges = True, 0
    monkeypatch.setattr(auth_mod, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(auth_mod, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(auth_mod.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(auth_mod.settings, "JWT_SECRET", "unit-test-signing-value")
    monkeypatch.setattr(httpx, "AsyncClient", _FakeGoogle)
    return _FakeGoogle


async def _flow(callback_in_same_browser=True, state=None):
    """Start a sign-in, then call back like Google does. Returns (login response, callback response)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async def override_db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(auth_mod.router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    browser = _RealClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")
    other = _RealClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")
    async with browser, other:
        login = await browser.get("/api/auth/google/login", params={"redirect_after": "/sync?code=abc"})
        sent = urllib.parse.parse_qs(urllib.parse.urlparse(login.headers["location"]).query)["state"][0]
        client = browser if callback_in_same_browser else other
        back = await client.get("/api/auth/google/callback",
                                params={"code": "abc", "state": sent if state is None else state})
    await engine.dispose()
    return login, back


def test_normal_sign_in_works_and_cookie_is_locked_down(google):
    login, back = asyncio.run(_flow())
    cookie = login.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert "roundmate_auth_token=" in back.headers["location"] and "/sync?code=abc" in back.headers["location"]


def test_callback_link_opened_in_another_browser_is_refused(google):
    """Login CSRF: an attacker's own callback link must not sign a victim's browser in to the attacker's account."""
    _, back = asyncio.run(_flow(callback_in_same_browser=False))
    assert "auth_error=login_expired" in back.headers["location"]
    assert "auth_token" not in back.headers["location"] and google.exchanges == 0


@pytest.mark.parametrize("state", ["/", "%7B%7D", json.dumps({"path": "/", "nonce": "x" * 32}),
                                   json.dumps({"path": "/", "nonce": ["a"]})])
def test_forged_or_missing_state_is_refused(google, state):
    _, back = asyncio.run(_flow(state=state))
    assert "auth_error=login_expired" in back.headers["location"] and google.exchanges == 0


def test_unverified_google_email_cannot_sign_in(google):
    google.verified = False
    _, back = asyncio.run(_flow())
    assert "auth_error=email_not_verified" in back.headers["location"]
    assert "auth_token" not in back.headers["location"]


def test_security_alert_fires_once_per_burst_not_per_event(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda key, text: sent.append((key, text)))
    monkeypatch.setitem(alerts.SECURITY_THRESHOLDS, "auth_denied", (5, 300.0, "refused"))
    alerts._security_events.clear()
    assert [alerts.security_event("auth_denied") for _ in range(4)] == [False] * 4 and not sent
    assert alerts.security_event("auth_denied") is True
    assert [k for k, _ in sent] == ["security.auth_denied"]


def test_slow_trickle_does_not_alert(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(alerts.time, "monotonic", lambda: clock[0])
    monkeypatch.setitem(alerts.SECURITY_THRESHOLDS, "auth_denied", (5, 300.0, "refused"))
    alerts._security_events.clear()
    for _ in range(50):
        clock[0] += 100
        assert alerts.security_event("auth_denied") is False


def test_refused_requests_are_counted(monkeypatch):
    from fastapi import HTTPException
    from app.core import middleware
    seen = []
    monkeypatch.setattr(middleware, "security_event", seen.append)
    app = FastAPI()
    app.add_middleware(middleware.EnterpriseGatewayMiddleware)

    @app.get("/denied")
    async def denied():
        raise HTTPException(401)

    @app.get("/ok")
    async def ok():
        return {}

    async def go():
        async with _RealClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            await c.get("/ok")
            await c.get("/denied")
    asyncio.run(go())
    assert seen == ["auth_denied"]
