"""
Tests for /api/platform-reports. Isolated in-memory SQLite via a dependency override, plain
asyncio (no pytest-asyncio), same pattern as test_platform_health.py.
"""
import asyncio
import base64
import uuid
from datetime import datetime, timedelta

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.platform_reports import router
from app.core.config import settings
from app.db.database import Base, get_db
from app.db.models import AdminEmail, User

ADMIN_TOKEN = "11111111-aaaa-4bbb-8ccc-000000000001"
USER_TOKEN = "22222222-aaaa-4bbb-8ccc-000000000002"
AUTOMATION_KEY = "k" * 40

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
AUTO = {"X-Automation-Key": AUTOMATION_KEY}


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat() + "Z"


def _report(status="failed", **over):
    now = datetime.utcnow()
    body = {
        "status": status,
        "startedAt": _iso(now - timedelta(minutes=2)),
        "finishedAt": _iso(now - timedelta(minutes=1)),
        "durationMs": 60000,
        "summary": "4/5 checks passed",
        "error": "Zoom share failed to start",
        "steps": [
            {"section": "1. Launch", "name": "Zoom launched", "expected": "open", "actual": "open", "status": "PASS"},
            {"section": "1. Launch", "name": "Share started", "expected": "sharing", "actual": "error", "status": "FAIL"},
        ],
        "screenshots": [
            {"name": "1-zoom-running.png", "caption": "Zoom running", "data": _b64(PNG)},
            {"name": "2-overlay.jpg", "data": _b64(JPEG)},
        ],
    }
    body.update(over)
    return body


async def _make_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        s.add(User(id=uuid.uuid4(), email="boss@example.com", password_hash="x", active_session_token=ADMIN_TOKEN))
        s.add(User(id=uuid.uuid4(), email="user@example.com", password_hash="x", active_session_token=USER_TOKEN))
        s.add(AdminEmail(email="boss@example.com"))
        await s.commit()

    async def override_db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), engine


def _run(coro_fn, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(settings, "PLATFORM_HEALTH_AUTOMATION_KEY", AUTOMATION_KEY, raising=False)

    async def wrapper():
        client, engine = await _make_client()
        try:
            await coro_fn(client)
        finally:
            await client.aclose()
            await engine.dispose()
    asyncio.run(wrapper())


def test_reads_are_admin_only():
    async def t(c):
        assert (await c.get("/api/platform-reports")).status_code == 401
        assert (await c.get("/api/platform-reports", headers={"Authorization": f"Bearer {USER_TOKEN}"})).status_code == 403
        r = await c.get("/api/platform-reports", headers=ADMIN)
        assert r.status_code == 200 and r.json() == []
    _run(t)


def test_automation_uploads_report_and_admin_reads_screenshots(monkeypatch):
    async def t(c):
        r = await c.put("/api/platform-reports/zoom", headers=AUTO, json=_report())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "failed" and body["passed"] == 1 and body["total"] == 2
        assert body["error"] == "Zoom share failed to start"
        assert body["source"] == "automated"
        assert [s["contentType"] for s in body["screenshots"]] == ["image/png", "image/jpeg"]

        listed = (await c.get("/api/platform-reports", headers=ADMIN)).json()
        assert len(listed) == 1 and listed[0]["steps"][1]["status"] == "FAIL"
        shot_id = listed[0]["screenshots"][0]["id"]

        img = await c.get(f"/api/platform-reports/zoom/screenshots/{shot_id}", headers=ADMIN)
        assert img.status_code == 200 and img.content == PNG
        assert img.headers["content-type"] == "image/png"
        assert (await c.get(f"/api/platform-reports/zoom/screenshots/{shot_id}")).status_code == 401
        # A screenshot id is only served under its own platform.
        assert (await c.get(f"/api/platform-reports/webex/screenshots/{shot_id}", headers=ADMIN)).status_code == 404
    _run(t, monkeypatch)


def test_second_run_replaces_first_and_its_screenshots(monkeypatch):
    async def t(c):
        first = (await c.put("/api/platform-reports/zoom", headers=AUTO, json=_report())).json()
        old_id = first["screenshots"][0]["id"]
        second = _report(status="operational", error=None, summary="5/5 passed",
                         screenshots=[{"name": "only.png", "data": _b64(PNG)}],
                         steps=[{"name": "All good", "status": "PASS"}])
        r = await c.put("/api/platform-reports/zoom", headers=AUTO, json=second)
        assert r.status_code == 200, r.text

        listed = (await c.get("/api/platform-reports", headers=ADMIN)).json()
        assert len(listed) == 1
        rep = listed[0]
        assert rep["status"] == "operational" and rep["error"] is None and rep["summary"] == "5/5 passed"
        assert [s["name"] for s in rep["screenshots"]] == ["only.png"]
        assert (await c.get(f"/api/platform-reports/zoom/screenshots/{old_id}", headers=ADMIN)).status_code == 404
    _run(t, monkeypatch)


def test_rejects_non_images_bad_base64_and_unknown_platforms(monkeypatch):
    async def t(c):
        bad = _report(screenshots=[{"name": "x.png", "data": _b64(b"<html>not an image</html>")}])
        assert (await c.put("/api/platform-reports/zoom", headers=AUTO, json=bad)).status_code == 422
        bad = _report(screenshots=[{"name": "x.png", "data": "!!!not base64!!!"}])
        assert (await c.put("/api/platform-reports/zoom", headers=AUTO, json=bad)).status_code == 422
        assert (await c.put("/api/platform-reports/myspace", headers=AUTO, json=_report())).status_code == 404
        assert (await c.put("/api/platform-reports/zoom", headers={"X-Automation-Key": "wrong" * 10}, json=_report())).status_code == 401
        future = _report(finishedAt=_iso(datetime.utcnow() + timedelta(days=1)))
        assert (await c.put("/api/platform-reports/zoom", headers=AUTO, json=future)).status_code == 422
        # Nothing was stored by any rejected request.
        assert (await c.get("/api/platform-reports", headers=ADMIN)).json() == []
    _run(t, monkeypatch)


def test_admin_can_clear_report(monkeypatch):
    async def t(c):
        await c.put("/api/platform-reports/webex", headers=AUTO, json=_report())
        assert (await c.delete("/api/platform-reports/webex", headers=AUTO)).status_code == 401
        assert (await c.delete("/api/platform-reports/webex", headers=ADMIN)).status_code == 204
        assert (await c.get("/api/platform-reports", headers=ADMIN)).json() == []
    _run(t, monkeypatch)
