"""Data export (the privacy policy's portability right) and the storage/cache/database hardening of 2026-12-18."""
import asyncio
import json
import socket
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.privacy import router as privacy_router
from app.core.config import is_public_host, settings
from app.db import database, models as m
from app.db.database import Base, get_db
from app.services import data_export

ALICE, BOB = uuid.uuid4(), uuid.uuid4()
ALICE_TOKEN = "aaaaaaaa-1111-4111-8111-0000000000e1"


def _rows(uid, who, email):
    sid = uuid.uuid4()
    jd, prof = uuid.uuid4(), uuid.uuid4()
    return [
        m.User(id=uid, email=email, name=who, password_hash=f"SECRET-HASH-{who}",
               active_session_token=ALICE_TOKEN if who == "alice" else "other-token-other-token"),
        m.Resume(user_id=uid, file_name=f"{who}.pdf", parsed_content=f"{who} resume é"),
        m.KnowledgeDocument(user_id=uid, document_name="notes", content=f"{who} notes"),
        m.JobDescription(id=jd, user_id=uid, company_name="Acme", role_name="Dev", description=f"{who} jd"),
        m.MockInterview(user_id=uid, company="Acme", role="Dev", interview_type="Mixed", duration="10m",
                        history_json=json.dumps([{"q": f"{who} mock"}])),
        m.MockInterviewState(user_id=uid, state="ASKING", current_question=f"{who} mock q"),
        m.CandidateProfile(id=prof, user_id=str(uid), skills_json='["python"]'),
        m.CandidateProject(profile_id=prof, user_id=str(uid), project_name=f"{who} project", ownership_role="lead",
                           summary="s"),
        m.InterviewExperience(user_id=str(uid), source_type="consented_session", question_text=f"{who} contributed"),
        m.IntelligenceConsent(user_id=str(uid), status="consented"),
        m.TokenLedger(user_id=str(uid), kind="grant", amount=1, created_by="STAFF-ID"),
        m.AITokenUsage(user_id=str(uid), session_id=str(sid), model="x", provider="y"),
        m.Notification(id=f"n1-{who}", user_id=str(uid), title=f"{who} by id"),
        m.Notification(id=f"n2-{who}", user_email=email.upper(), title=f"{who} by email"),
        m.SupportTicket(id=f"t-{who}", user_email=email, subject=f"{who} ticket", messages_json='[{"text":"hi"}]'),
        m.Session(id=sid, user_id=uid, session_name=f"{who} session", company_name="Acme", role_name="Dev"),
        m.TranscriptBlock(session_id=sid, speaker="you", content=f"{who} block"),
        m.TranscriptSegment(session_id=str(sid), raw_text=f"{who} segment"),
        m.QuestionAnswer(session_id=sid, question=f"{who} q", answer="a", source_type="manual"),
        m.ConversationTurn(session_id=str(sid), question_id="q", final_question=f"{who} turn"),
        m.AnswerGeneration(generation_id=f"g-{who}", session_id=str(sid), question_id="q", answer_text=f"{who} gen"),
        m.QuestionEvent(session_id=str(sid), question_id="q", question_text=f"{who} event"),
        m.QuestionPrediction(prediction_id="p", session_id=str(sid), question_id="q",
                             predicted_question=f"{who} prediction"),
    ]


def _run(coro_fn, monkeypatch):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "SessionLocal", Session)
        async with Session() as s:
            for uid, who in ((ALICE, "alice"), (BOB, "bob")):
                for row in _rows(uid, who, f"{who}@example.com"):
                    s.add(row)
                    await s.flush()
            await s.commit()

        async def override_db():
            async with Session() as s:
                yield s
        app = FastAPI()
        app.include_router(privacy_router, prefix="/api/v1")
        app.dependency_overrides[get_db] = override_db
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await coro_fn(client)
        await engine.dispose()
    asyncio.run(main())


def test_export_has_every_store_and_only_your_own(monkeypatch):
    monkeypatch.setattr(data_export, "_ID_BATCH", 1)

    async def check(client):
        assert (await client.get("/api/v1/privacy/export")).status_code == 401
        res = await client.get("/api/v1/privacy/export", headers={"Authorization": f"Bearer {ALICE_TOKEN}"})
        assert res.status_code == 200
        assert "no-store" in res.headers["cache-control"] and "attachment" in res.headers["content-disposition"]
        data = res.json()
        assert data["complete"] is True and data["account"]["email"] == "alice@example.com"
        for model in (*data_export.BY_USER, *data_export.BY_SESSION, *data_export.BY_EMAIL, m.Session):
            assert data[model.__tablename__], model.__tablename__
        assert len(data["notifications"]) == 2
        assert data["resumes"][0]["parsed_content"] == "alice resume é"
        assert data["mock_interviews"][0]["history_json"] == [{"q": "alice mock"}]
        assert "bob" not in res.text.lower()
        for secret in ("SECRET-HASH", ALICE_TOKEN, "STAFF-ID", "password", "session_token"):
            assert secret not in res.text
    _run(check, monkeypatch)


def test_every_table_with_user_data_is_exported_or_explained():
    covered = {x.__tablename__ for x in (*data_export.BY_USER, *data_export.BY_SESSION, *data_export.BY_EMAIL,
                                         m.Session)}
    for mapper in Base.registry.mappers:
        table = mapper.local_table
        if {"user_id", "session_id", "user_email"} & set(table.columns.keys()):
            assert table.name in covered | set(data_export.NOT_EXPORTED), \
                f"{table.name} links to a user: add it to services/data_export.py"


def test_a_failed_export_is_an_error_not_a_short_file(monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("db gone")

    async def check(client):
        monkeypatch.setattr(data_export, "_write_rows", broken)
        with pytest.raises(RuntimeError):
            await client.get("/api/v1/privacy/export", headers={"Authorization": f"Bearer {ALICE_TOKEN}"})
    _run(check, monkeypatch)


# ---- cache, storage, database ----

def test_a_cache_that_stops_answering_fails_fast(monkeypatch):
    """The socket accepts connections and never replies, as a hung server does."""
    from app.cache import redis as cache_module
    monkeypatch.setattr(cache_module, "CONNECT_TIMEOUT_S", 0.3)
    monkeypatch.setattr(cache_module, "COMMAND_TIMEOUT_S", 0.3)
    with socket.create_server(("127.0.0.1", 0)) as srv:
        monkeypatch.setattr(settings, "REDIS_URL", f"redis://127.0.0.1:{srv.getsockname()[1]}/0")
        cache = cache_module.RedisCache()
        started = time.monotonic()
        asyncio.run(asyncio.wait_for(cache.connect(), 10))
        assert time.monotonic() - started < 5
        assert cache._redis_available is False


def test_old_failed_jobs_are_dropped_but_owed_deletions_are_kept(monkeypatch):
    from app.cache.redis import redis_cache
    from app.core.job_queue import DLQ_MAX_AGE_S, job_queue
    now = 10_000_000.0
    old = now - DLQ_MAX_AGE_S - 1
    store = {
        "old": json.dumps({"job_type": "session_summary", "dead_at": old}),
        "new": json.dumps({"job_type": "session_summary", "dead_at": now - 5}),
        "owed": json.dumps({"job_type": "privacy_deletion", "dead_at": old}),
        "junk": "{not json",
    }

    class Client:
        async def hscan_iter(self, _key):
            for item in list(store.items()):
                yield item

        async def hdel(self, _key, *ids):
            for i in ids:
                store.pop(i)
    monkeypatch.setattr(redis_cache, "_client", Client())
    monkeypatch.setattr(redis_cache, "_redis_available", True)
    assert asyncio.run(job_queue.prune_dead_letters(now)) == 2
    assert set(store) == {"new", "owed"}


@pytest.mark.parametrize("env,endpoint,ok", [
    ("production", "http://storage.example.com", False), ("production", "https://storage.example.com", True),
    ("production", "", True), ("local", "http://localhost:9000", True),
])
def test_uploads_never_go_to_an_unencrypted_endpoint_in_production(env, endpoint, ok, monkeypatch):
    from app.services.object_storage import object_storage
    for k, v in {"ENVIRONMENT": env, "S3_ENDPOINT_URL": endpoint, "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "k",
                 "S3_SECRET_ACCESS_KEY": "s"}.items():
        monkeypatch.setattr(settings, k, v)
    assert object_storage.enabled is ok


@pytest.mark.parametrize("url,public", [
    ("postgresql://u:p@dpg-abc123-a/db", False), ("postgresql://u:p@dpg-abc.oregon-postgres.render.com/db", True),
    ("postgresql://u:p@10.0.0.5/db", False), ("redis://localhost:6379", False), ("", False),
])
def test_a_database_across_the_internet_must_be_encrypted(url, public, monkeypatch):
    assert is_public_host(url) is public
    if not url.startswith("postgresql"):
        return
    seen = {}
    monkeypatch.setattr(database, "create_async_engine", lambda _u, **kw: seen.update(kw) or object())
    monkeypatch.setattr(database, "async_sessionmaker", lambda **_k: None)
    monkeypatch.setattr(database, "engine", None)
    monkeypatch.setattr(database, "SessionLocal", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    database.setup_database_session(url)
    assert (seen["connect_args"].get("ssl") == "require") is public
    assert seen["connect_args"]["server_settings"]["idle_in_transaction_session_timeout"] == "600000"


def test_export_filters_are_valid_for_postgres():
    """SQLite accepts a text id for a uuid column; the Postgres driver does not. Run its own bind conversion."""
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import asyncpg
    cases = [(x, x.user_id) for x in data_export.BY_USER] + [(x, x.session_id) for x in data_export.BY_SESSION]
    for model, column in cases:
        where = column.in_(data_export.ids_for(column, [ALICE]))
        compiled = select(model.__table__.primary_key.columns.values()[0]).where(where).compile(
            dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
        for name, value in compiled.params.items():
            convert = compiled._bind_processors.get(name)
            assert str(convert(value) if convert else value) == str(ALICE), model.__tablename__


def test_a_hung_cache_is_paused_after_one_wait_and_used_again_when_it_answers(monkeypatch):
    """One request makes many cache calls. When the cache hangs, only the first may wait."""
    from app.cache import redis as cache_module
    monkeypatch.setattr(cache_module, "COMMAND_TIMEOUT_S", 0.3)
    monkeypatch.setattr(cache_module, "RECOVERY_CHECK_S", 0.05)

    async def main():
        hung = asyncio.Event()

        async def serve(reader, writer):
            try:
                while True:
                    count = int((await reader.readuntil(b"\r\n"))[1:])
                    args = []
                    for _ in range(count):
                        size = int((await reader.readuntil(b"\r\n"))[1:])
                        args.append((await reader.readexactly(size + 2))[:-2])
                    while hung.is_set():
                        await asyncio.sleep(0.02)
                    writer.write({b"PING": b"+PONG\r\n", b"GET": b"$4\r\nreal\r\n"}.get(args[0], b"+OK\r\n"))
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                writer.close()
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(settings, "REDIS_URL", f"redis://127.0.0.1:{port}/0?protocol=2")
        cache = cache_module.RedisCache()
        await cache.connect()
        assert await cache.get("k") == "real"

        hung.set()
        started = time.monotonic()
        for _ in range(20):
            assert await cache.get("k") is None
        assert time.monotonic() - started < 1.5     # 20 waits would be 6 seconds
        assert cache._redis_available is False

        hung.clear()
        for _ in range(100):
            if cache._redis_available:
                break
            await asyncio.sleep(0.05)
        assert await cache.get("k") == "real"
        await cache.disconnect()
        server.close()
    asyncio.run(asyncio.wait_for(main(), 20))


def test_a_database_problem_is_not_a_sign_out(monkeypatch):
    """The apps sign the user out on 401, so "could not check" must be a 503."""
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from sqlalchemy.exc import OperationalError
    from app.core import deps

    class BrokenDb:
        async def execute(self, *_a, **_k):
            raise OperationalError("select", {}, Exception("locked"))
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="x" * 36)
    with pytest.raises(HTTPException) as err:
        asyncio.run(deps.get_current_user_optional(creds, None, BrokenDb()))
    assert err.value.status_code == 503 and err.value.headers["Retry-After"]
