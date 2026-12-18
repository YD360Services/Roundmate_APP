"""POST /auth/firebase: sign-in with a Firebase ID token (Google, GitHub, Microsoft, email + password).

Tokens are signed with a throwaway RSA key and google-auth's certificate fetch is pointed at its self-signed
certificate, so the real google-auth verification runs. DB is in-memory SQLite."""
import asyncio
import datetime as dt
import json
import time
import uuid

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.auth as auth_mod
import app.api.firebase_auth as fb
from app.core.config import settings
from app.core.session_tokens import hash_session_token
from app.db.database import Base, get_db
from app.db.models import User

PROJECT = "roundmate-test"
KID = "test-kid"
_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "securetoken")])
_cert = (x509.CertificateBuilder().subject_name(_name).issuer_name(_name).public_key(_key.public_key())
         .serial_number(1).not_valid_before(dt.datetime(2020, 1, 1)).not_valid_after(dt.datetime(2040, 1, 1))
         .sign(_key, hashes.SHA256()))
_CERTS = json.dumps({KID: _cert.public_bytes(serialization.Encoding.PEM).decode()}).encode()


class _FakeCertResponse:
    status = 200
    headers: dict = {}
    data = _CERTS


def _fake_request(url, method="GET", body=None, headers=None, timeout=None, **kw):
    assert "securetoken" in url
    return _FakeCertResponse()


def token(email="person@example.com", verified=True, sub="fb-uid-1", project=PROJECT, iss=None, name="Pat Person",
          provider="github.com", exp_in=3600):
    now = int(time.time())
    claims = {"iss": iss or f"https://securetoken.google.com/{project}", "aud": project, "sub": sub,
              "iat": now, "exp": now + exp_in, "auth_time": now, "email": email, "email_verified": verified,
              "name": name, "firebase": {"sign_in_provider": provider}}
    return jwt.encode(claims, _key, algorithm="RS256", headers={"kid": KID})


_ip = [0]


async def _setup(monkeypatch, existing_email=None):
    monkeypatch.setattr(settings, "FIREBASE_PROJECT_ID", PROJECT)
    monkeypatch.setattr(fb, "_http_request", _fake_request)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    if existing_email:
        async with Session() as s:
            s.add(User(id=uuid.uuid4(), email=existing_email, password_hash="firebase_authenticated", name="Old Name"))
            await s.commit()

    async def override_db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(auth_mod.router, prefix="/api")
    app.include_router(fb.router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    _ip[0] += 1
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(f"10.8.0.{_ip[0]}", 1)),
                               base_url="http://test")
    return client, Session, engine


async def _users(Session):
    async with Session() as s:
        return (await s.execute(select(User))).scalars().all()


def test_new_user_signed_in_with_single_use_handoff(monkeypatch):
    async def go():
        c, Session, engine = await _setup(monkeypatch)
        async with c:
            r = await c.post("/api/auth/firebase", json={"id_token": token(email="Pat@Example.com")})
            assert r.status_code == 200, r.text
            handoff = r.json()["handoff_token"]
            p = (await c.get("/api/auth/google/verify-token", params={"token": handoff})).json()
            assert p["email"] == "pat@example.com" and p["name"] == "Pat Person"
            assert (await c.get("/api/auth/google/verify-token", params={"token": handoff})).status_code == 401
        [u] = await _users(Session)
        assert str(u.id) == p["id"] == str(uuid.uuid5(uuid.NAMESPACE_DNS, "firebase:fb-uid-1"))
        assert u.active_session_token == hash_session_token(p["loginToken"])
        await engine.dispose()
    asyncio.run(go())


def test_every_method_for_one_email_is_one_account(monkeypatch):
    """Existing users (e.g. from the old Google flow) keep their account and data whichever method they use."""
    async def go():
        c, Session, engine = await _setup(monkeypatch, existing_email="person@example.com")
        [old] = await _users(Session)
        async with c:
            ids = set()
            for sub, provider in (("g-1", "google.com"), ("gh-2", "github.com"), ("pw-3", "password")):
                r = await c.post("/api/auth/firebase", json={"id_token": token(sub=sub, provider=provider)})
                assert r.status_code == 200, r.text
                ids.add((await c.get("/api/auth/google/verify-token", params={"token": r.json()["handoff_token"]})).json()["id"])
        assert ids == {str(old.id)} and len(await _users(Session)) == 1
        assert (await _users(Session))[0].name == "Old Name"
        await engine.dispose()
    asyncio.run(go())


def test_unconfirmed_email_never_signs_in(monkeypatch):
    async def go():
        c, Session, engine = await _setup(monkeypatch, existing_email="person@example.com")
        async with c:
            r = await c.post("/api/auth/firebase", json={"id_token": token(verified=False)})
        assert r.status_code == 403 and "Confirm your email" in r.json()["detail"]
        assert (await _users(Session))[0].active_session_token is None
        await engine.dispose()
    asyncio.run(go())


@pytest.mark.parametrize("bad", [
    lambda: token(project="someone-else"),
    lambda: token(iss="https://securetoken.google.com/someone-else"),
    lambda: token(exp_in=-3600),
    lambda: token()[:-4] + "abcd",
    lambda: "not-a-token",
    lambda: "x" * 9000,
])
def test_invalid_tokens_are_refused(monkeypatch, bad):
    async def go():
        c, Session, engine = await _setup(monkeypatch)
        async with c:
            r = await c.post("/api/auth/firebase", json={"id_token": bad()})
        assert r.status_code == 401, r.text
        assert await _users(Session) == []
        await engine.dispose()
    asyncio.run(go())


def test_no_token_email_or_name_in_logs(monkeypatch, caplog):
    import logging

    async def go():
        c, Session, engine = await _setup(monkeypatch)
        async with c:
            await c.post("/api/auth/firebase", json={"id_token": token()})
            await c.post("/api/auth/firebase", json={"id_token": token(project="other")})
        await engine.dispose()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(go())
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("roundmate")).lower()
    assert "[firebaseauth] signed in" in text and "provider=github.com" in text
    for secret in ("person@example.com", "pat person", "eyj"):
        assert secret not in text, secret
