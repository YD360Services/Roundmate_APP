"""LLD #52: uploads keep their original in S3-compatible storage (signed requests, tenant-scoped keys),
deletes remove it, and production never pretends memory is durable."""
import asyncio
import datetime as dt
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.database as db_mod
from app.db.database import Base
from app.db.models import SourceProvenance, User
from app.services import object_storage as osm
from app.services.object_storage import object_storage, sigv4_headers

FAKE_ID = "AKIDEXAMPLE"
FAKE_SECRET = "test-only-not-a-real-secret"


def test_sigv4_matches_the_documented_s3_example_shape():
    # Deterministic signature for fixed inputs; the header layout is what S3/R2 expect.
    when = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
    h1 = sigv4_headers("PUT", "https://acc.r2.example.com/bucket/tenants/u1/resume/r1/original", b"abc",
                       "auto", FAKE_ID, FAKE_SECRET, {"content-type": "application/pdf"}, now=when)
    h2 = sigv4_headers("PUT", "https://acc.r2.example.com/bucket/tenants/u1/resume/r1/original", b"abc",
                       "auto", FAKE_ID, FAKE_SECRET, {"content-type": "application/pdf"}, now=when)
    assert h1 == h2
    auth = h1["authorization"]
    assert auth.startswith(f"AWS4-HMAC-SHA256 Credential={FAKE_ID}/20260102/auto/s3/aws4_request, ")
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date" in auth
    assert h1["x-amz-date"] == "20260102T030405Z"
    assert FAKE_SECRET not in str(h1)
    other = sigv4_headers("PUT", "https://acc.r2.example.com/bucket/k", b"abd", "auto", FAKE_ID, FAKE_SECRET, now=when)
    assert other["authorization"] != auth


@pytest.fixture
def s3(monkeypatch):
    """A fake S3 endpoint behind httpx.MockTransport."""
    store, seen = {}, []

    def handler(request: httpx.Request):
        seen.append(request)
        key = request.url.path
        if request.method == "PUT":
            store[key] = request.content
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(200, content=store[key]) if key in store else httpx.Response(404)
        if request.method == "DELETE":
            store.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(405)

    monkeypatch.setattr(osm.settings, "S3_BUCKET", "rm-test")
    monkeypatch.setattr(osm.settings, "S3_ENDPOINT_URL", "https://acc.r2.example.com")
    monkeypatch.setattr(osm.settings, "S3_ACCESS_KEY_ID", FAKE_ID)
    monkeypatch.setattr(osm.settings, "S3_SECRET_ACCESS_KEY", FAKE_SECRET)
    monkeypatch.setattr(object_storage, "_transport", httpx.MockTransport(handler))
    return store, seen


def test_put_get_delete_go_to_the_bucket_with_signed_requests(s3):
    store, seen = s3

    async def run():
        res = await object_storage.upload_bytes("tenants/u1/resume/r1/original", b"%PDF-1", "application/pdf")
        got = await object_storage.download_bytes("tenants/u1/resume/r1/original")
        await object_storage.delete_object("tenants/u1/resume/r1/original")
        gone = await object_storage.download_bytes("tenants/u1/resume/r1/original")
        return res, got, gone
    res, got, gone = asyncio.run(run())
    assert res["backend"] == "s3" and got == b"%PDF-1" and gone is None
    assert seen[0].url.path == "/rm-test/tenants/u1/resume/r1/original"
    assert all(r.headers["authorization"].startswith("AWS4-HMAC-SHA256 ") for r in seen)


def test_production_without_a_bucket_keeps_nothing_in_memory(monkeypatch):
    monkeypatch.setattr(osm.settings, "S3_BUCKET", "")
    monkeypatch.setattr(osm.settings, "ENVIRONMENT", "production")
    res = asyncio.run(object_storage.upload_bytes("tenants/u/k/d/original", b"x"))
    assert res["backend"] == "none" and res["storage_key"] == ""
    assert "tenants/u/k/d/original" not in object_storage._memory_store


@pytest.fixture
def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(create())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


def test_resume_upload_stores_original_and_delete_removes_it(s3, db, monkeypatch):
    store, _ = s3
    from app.services import ai_service

    async def no_summaries(_text):
        return {}
    monkeypatch.setattr(ai_service, "generate_resume_summaries", no_summaries)  # no provider calls
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.deps import get_current_user
    from app.db.database import get_db

    uid = uuid.uuid4()

    async def seed():
        async with db() as s:
            s.add(User(id=uid, email=f"{uid}@example.com", password_hash="x"))
            await s.commit()
    asyncio.run(seed())

    async def _db():
        async with db() as s:
            yield s
            await s.commit()

    async def _user():
        async with db() as s:
            return await s.get(User, uid)

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    try:
        client = TestClient(app)
        up = client.post("/api/v1/resumes/upload", files={"file": ("cv.txt", b"Python engineer, 5 years", "text/plain")})
        assert up.status_code == 200, up.text
        rid = up.json()["id"]
        key = f"/rm-test/tenants/{uid}/resume/{rid}/original"
        assert store.get(key) == b"Python engineer, 5 years"

        async def prov():
            async with db() as s:
                return (await s.execute(select(SourceProvenance).where(SourceProvenance.document_id == rid))).scalars().all()
        rows = asyncio.run(prov())
        assert len(rows) == 1 and rows[0].tenant_id == str(uid) and rows[0].checksum

        assert client.delete(f"/api/v1/resumes/{rid}").status_code in (200, 204)
        assert key not in store and asyncio.run(prov()) == []
    finally:
        app.dependency_overrides.clear()


def test_account_data_deletion_removes_every_stored_original(s3, db):
    store, _ = s3
    from app.core.job_queue import execute_privacy_deletion
    uid = str(uuid.uuid4())

    async def run():
        async with db() as s:
            for i in range(2):
                await osm.store_original_upload(s, uid, "knowledge", f"d{i}", b"doc", "text/plain")
        assert len(store) == 2
        res = await execute_privacy_deletion({"scope": "data", "user_id": uid, "tenant_id": uid})
        async with db() as s:
            left = (await s.execute(select(SourceProvenance))).scalars().all()
        return res, left
    res, left = asyncio.run(run())
    assert store == {} and left == [] and "object_storage" in res["stores"]
