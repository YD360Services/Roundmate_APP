"""Admin two-step login (core/two_step.py): off by default, and when on an admin sign-in alone opens nothing."""
import asyncio
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.admins import router as admins_router
from app.api.knowledge import router as knowledge_router
from app.api.platform_reports import router as reports_router
from app.api.two_step import router as two_step_router
from app.core import two_step
from app.core.config import Settings, settings
from app.core.rate_limiter import rate_limiter
from app.core.session_tokens import hash_session_token
from app.db.database import Base, get_db
from app.db.models import AdminEmail, AdminTwoStep, KnowledgeDocument, User

ADMIN, SECOND, USER = (uuid.uuid4() for _ in range(3))
TOK = {ADMIN: "a" * 36, SECOND: "b" * 36, USER: "c" * 36}
DOC = uuid.uuid4()


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "INITIAL_ADMIN_EMAILS", "boss@example.com")
    monkeypatch.setattr(settings, "ADMIN_TWO_STEP_KEY", "k" * 40)
    monkeypatch.setattr(settings, "ADMIN_TWO_STEP_REQUIRED", True)
    monkeypatch.setattr(rate_limiter, "check", lambda *a, **k: (True, 1, 1))   # limits have their own tests


class Api:
    def __init__(self, client, Session):
        self.client, self.Session = client, Session

    async def call(self, method, path, who=ADMIN, token=None, **kw):
        return await self.client.request(method, "/api/v1" + path,
                                         headers={"Authorization": f"Bearer {token or TOK[who]}"}, **kw)

    async def enroll(self, who=ADMIN):
        secret = (await self.call("POST", "/admins/two-step/setup", who)).json()["secret"]
        res = await self.call("POST", "/admins/two-step/confirm", who, json={"code": code(secret)})
        assert res.status_code == 200, res.text
        return secret, res.json()["recovery_codes"]


def code(secret, offset=0):
    return two_step.totp(secret, int(time.time()) // 30 + offset)


def run(fn):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as s:
            for uid, email in ((ADMIN, "boss@example.com"), (SECOND, "second@example.com"), (USER, "u@example.com")):
                s.add(User(id=uid, email=email, password_hash="x", active_session_token=hash_session_token(TOK[uid])))
            await s.flush()
            s.add_all([AdminEmail(email="boss@example.com"), AdminEmail(email="second@example.com"),
                       KnowledgeDocument(id=DOC, user_id=USER, document_name="n", content="private")])
            await s.commit()

        async def override_db():
            async with Session() as s:
                yield s
                await s.commit()
        app = FastAPI()
        for r in (two_step_router, admins_router, knowledge_router, reports_router):
            app.include_router(r, prefix="/api/v1")
        app.dependency_overrides[get_db] = override_db
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await fn(Api(client, Session))
        await engine.dispose()
    asyncio.run(main())


def test_it_is_off_unless_switched_on():
    assert Settings.model_fields["ADMIN_TWO_STEP_REQUIRED"].default is False


def test_off_changes_nothing(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TWO_STEP_REQUIRED", False)
    monkeypatch.setattr(settings, "ADMIN_TWO_STEP_KEY", "")

    async def check(api):
        assert (await api.call("GET", "/admins")).status_code == 200
        assert (await api.call("GET", "/admins/two-step")).json() == {
            "required": False, "enrolled": False, "verified": True, "available": False}
        assert (await api.call("POST", "/admins/two-step/setup")).status_code == 503
    run(check)


def test_rfc_6238_codes():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # the RFC's test key; its 8-digit codes end in these digits
    for at, want in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert two_step.totp(secret, at // 30) == want


def test_an_admin_sign_in_alone_opens_nothing():
    async def check(api):
        for method, path in (("GET", "/admins"), ("GET", "/users"), ("POST", "/admins"), ("GET", "/platform-reports"),
                             ("DELETE", "/admins/second@example.com"), ("DELETE", "/admins/two-step/second@example.com"),
                             ("DELETE", f"/knowledge/{DOC}")):
            res = await api.call(method, path, json={"email": "x@example.com"} if method == "POST" else None)
            assert res.status_code == 403, (method, path, res.status_code)
        await api.enroll()
        assert (await api.call("GET", "/admins")).status_code == 200
        assert (await api.call("DELETE", f"/knowledge/{DOC}")).status_code == 200
        assert (await api.call("GET", "/admins", SECOND)).status_code == 403
    run(check)


def test_a_new_sign_in_must_pass_the_step_again():
    async def check(api):
        secret, _ = await api.enroll()
        async with api.Session() as s:
            (await s.get(User, ADMIN)).active_session_token = hash_session_token("d" * 36)
            await s.commit()
        assert (await api.call("GET", "/admins", token="d" * 36)).status_code == 403
        assert (await api.call("POST", "/admins/two-step/verify", token="d" * 36,
                               json={"code": code(secret, 1)})).status_code == 204
        assert (await api.call("GET", "/admins", token="d" * 36)).status_code == 200
    run(check)


def test_the_pass_runs_out():
    async def check(api):
        await api.enroll()
        async with api.Session() as s:
            row = await s.get(AdminTwoStep, ADMIN)
            row.verified_until = row.verified_until.replace(year=2020)
            await s.commit()
        assert (await api.call("GET", "/admins")).status_code == 403
    run(check)


def test_a_code_and_a_recovery_code_work_once():
    async def check(api):
        secret, recovery = await api.enroll()
        assert len(recovery) == 8
        for first in (code(secret, 1), recovery[0].lower()):
            assert (await api.call("POST", "/admins/two-step/verify", json={"code": first})).status_code == 204
            assert (await api.call("POST", "/admins/two-step/verify", json={"code": first})).status_code == 400
        async with api.Session() as s:
            row = await s.get(AdminTwoStep, ADMIN)
            assert secret not in row.secret_encrypted and recovery[1] not in row.recovery_json
    run(check)


def test_wrong_codes_lock_the_step():
    async def check(api):
        secret, recovery = await api.enroll()
        for _ in range(two_step.MAX_FAILURES):
            assert (await api.call("POST", "/admins/two-step/verify", json={"code": "ZZZZZZ"})).status_code == 400
        for good in (code(secret, 1), recovery[0]):
            assert (await api.call("POST", "/admins/two-step/verify", json={"code": good})).status_code == 400
    run(check)


def test_setup_cannot_be_redone_and_only_another_admin_can_reset():
    async def check(api):
        await api.enroll()
        await api.enroll(SECOND)
        assert (await api.call("POST", "/admins/two-step/setup")).status_code == 409
        assert (await api.call("DELETE", "/admins/two-step/boss@example.com")).status_code == 400
        assert (await api.call("DELETE", "/admins/two-step/BOSS@example.com", SECOND)).status_code == 204
        assert (await api.call("GET", "/admins")).status_code == 403
        assert (await api.call("GET", "/admins/two-step")).json()["enrolled"] is False
    run(check)


def test_ordinary_users_cannot_use_any_of_it():
    async def check(api):
        for method, path in (("GET", ""), ("POST", "/setup"), ("POST", "/confirm"), ("POST", "/verify")):
            res = await api.call(method, "/admins/two-step" + path, USER,
                                 json={"code": "123456"} if method == "POST" else None)
            assert res.status_code == 403
    run(check)


def test_no_admin_check_skips_the_second_step():
    """_is_admin_email says who someone is, not what they may do. Only these files may call it."""
    import pathlib
    root = pathlib.Path(two_step.__file__).resolve().parents[1]
    users = {p.relative_to(root).as_posix() for p in root.rglob("*.py") if "_is_admin_email" in p.read_text("utf-8")}
    assert users == {"core/deps.py", "api/auth.py"}   # auth.py: only whether a sign-in is still valid
    identity = {p.relative_to(root).as_posix() for p in root.rglob("*.py")
                if "require_admin_identity" in p.read_text("utf-8") or "is_admin_identity" in p.read_text("utf-8")}
    assert identity == {"core/deps.py", "api/two_step.py"}
