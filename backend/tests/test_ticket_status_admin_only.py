"""Ticket status and priority belong to the support team: a user's own requests can't set them."""
import asyncio
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.models  # noqa: F401
from app.api import tickets
from app.core.deps import get_current_user
from app.db.database import Base, get_db
from app.db.models import User


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{str(tmp_path / 't.db').replace(chr(92), '/')}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async def db():
        async with Session() as s:
            yield s
    user = User(id=uuid.uuid4(), email="u@example.test", password_hash="x")

    async def not_admin(*_a, **_k):
        return False
    monkeypatch.setattr(tickets, "user_is_admin", not_admin)
    api = FastAPI()
    api.include_router(tickets.router)
    api.dependency_overrides[get_db] = db
    api.dependency_overrides[get_current_user] = lambda: user
    yield TestClient(api)
    asyncio.run(engine.dispose())


def _ticket(**extra):
    body = {"id": "T1", "userEmail": "u@example.test", "subject": "s",
            "messages": [{"id": "m1", "sender": "user", "text": "hi", "time": "now"}]}
    body.update(extra)
    return body


def test_a_user_cannot_set_status_or_priority(client):
    assert client.post("/tickets", json=_ticket(status="Resolved", priority="Urgent")).status_code == 200
    t = client.get("/tickets").json()[0]
    assert (t["status"], t["priority"]) == ("Open", "Medium")
    client.post("/tickets", json=_ticket(status="Closed", priority="Low"))          # an edit keeps them too
    t = client.get("/tickets").json()[0]
    assert (t["status"], t["priority"]) == ("Open", "Medium")
    reply = {"message": {"id": "m2", "sender": "user", "text": "more", "time": "now"}, "status": "Resolved"}
    client.post("/tickets/T1/reply", json=reply)
    assert client.get("/tickets").json()[0]["status"] == "Open"
    assert client.patch("/tickets/T1/status", json={"status": "Resolved"}).status_code == 403
