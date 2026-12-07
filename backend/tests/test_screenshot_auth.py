"""POST /api/screenshot needs a logged-in user, and a session id must belong to that user.
The vision call is faked: no provider is ever called."""
import asyncio
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.models  # noqa: F401
from app.api import screenshots
from app.core.deps import get_current_user_optional
from app.db.database import Base, get_db
from app.db.models import QuestionAnswer, Session as SessionModel, User

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "shot.db").replace("\\", "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    owner, other = User(email="owner@example.test", password_hash="x"), User(email="other@example.test", password_hash="x")
    sess = SessionModel(session_name="s", company_name="c", role_name="r")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as s:
            s.add_all([owner, other])
            await s.flush()
            sess.user_id = owner.id
            s.add(sess)
            await s.commit()
    asyncio.run(init())

    calls = []

    async def fake_vision(image_bytes, system_prompt, model=None):
        calls.append(len(image_bytes))
        return '{"question": "Reverse a linked list", "answer": "Walk the list and flip each pointer."}'
    monkeypatch.setattr(screenshots, "analyze_screenshot", fake_vision)

    who = {"user": None}

    async def override_db():
        async with Session() as s:
            yield s
            await s.commit()

    async def override_user():
        return who["user"]

    app = FastAPI()
    app.include_router(screenshots.router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_optional] = override_user
    yield TestClient(app), who, owner, other, sess, calls, Session
    asyncio.run(engine.dispose())


def _post(client, session_id=None, body=PNG):
    data = {"session_id": session_id} if session_id else {}
    return client.post("/api/screenshot", files={"file": ("s.png", body, "image/png")}, data=data)


def _qas(Session):
    async def go():
        async with Session() as s:
            return (await s.execute(select(QuestionAnswer))).scalars().all()
    return asyncio.run(go())


def test_anonymous_upload_is_refused_before_any_vision_call(env):
    client, who, owner, other, sess, calls, Session = env
    assert _post(client).status_code == 401
    assert _post(client, str(sess.id)).status_code == 401
    assert calls == [] and _qas(Session) == []


def test_owner_gets_an_answer_saved_to_their_session(env):
    client, who, owner, other, sess, calls, Session = env
    who["user"] = owner
    r = _post(client, str(sess.id))
    assert r.status_code == 200 and r.json()["question"] == "Reverse a linked list"
    rows = _qas(Session)
    assert len(rows) == 1 and rows[0].session_id == sess.id


def test_someone_elses_session_is_refused_and_nothing_is_written(env):
    client, who, owner, other, sess, calls, Session = env
    who["user"] = other
    assert _post(client, str(sess.id)).status_code == 403
    assert _post(client, str(uuid.uuid4())).status_code == 404
    assert calls == [] and _qas(Session) == []


def test_logged_in_without_a_session_answers_without_saving(env):
    client, who, owner, other, sess, calls, Session = env
    who["user"] = other
    r = _post(client)
    assert r.status_code == 200 and r.json()["session_id"] is None
    assert _qas(Session) == []


def test_empty_and_oversized_uploads_are_rejected(env, monkeypatch):
    client, who, owner, other, sess, calls, Session = env
    who["user"] = owner
    assert _post(client, body=b"").status_code == 400
    monkeypatch.setattr(screenshots, "MAX_SCREENSHOT_BYTES", 10)
    assert _post(client).status_code == 413
    assert calls == []
