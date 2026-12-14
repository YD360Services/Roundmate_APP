"""The session summary goes through the router (task "summary"): next model on failure, outcomes recorded."""
import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import QuestionAnswer, Session
from app.db.repositories import SessionRepository
from app.services import ai_service
from app.services.session_summary import generate_session_summary_if_needed


def _run(monkeypatch, fail_models):
    chain_calls, tried, outcomes = [], [], []

    def fake_chain(requested, system_prompt="", task=None):
        chain_calls.append((requested, task))
        return ["model-a", "model-b"]

    async def fake_call_llm(prompt, system_prompt, model=None, throw_on_error=False, temperature=0.3, **_):
        tried.append((model, throw_on_error))
        if model in fail_models:
            raise RuntimeError("provider down")
        return f"summary by {model}"

    monkeypatch.setattr(ai_service, "failover_model_chain", fake_chain)
    monkeypatch.setattr(ai_service, "call_llm", fake_call_llm)
    monkeypatch.setattr(ai_service, "record_model_outcome", lambda m, ok, exc=None: outcomes.append((m, ok)))

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            s = Session(session_name="s", company_name="Test Co", role_name="Java Developer", status="ended")
            db.add(s)
            await db.flush()
            db.add(QuestionAnswer(session_id=s.id, question="q", answer="a", source_type="transcript"))
            await db.commit()
            repo = SessionRepository(db)
            result = await generate_session_summary_if_needed(s.id, db, repo)
            stored = (await repo.get_by_id(s.id)).summary
        await engine.dispose()
        return result, stored

    result, stored = asyncio.run(run())
    return result, stored, chain_calls, tried, outcomes


def test_summary_uses_router_and_fails_over(monkeypatch):
    result, stored, chain_calls, tried, outcomes = _run(monkeypatch, {"model-a"})
    assert chain_calls == [(None, "summary")]
    assert tried == [("model-a", True), ("model-b", True)]
    assert outcomes == [("model-a", False), ("model-b", True)]
    assert result == stored == "summary by model-b"


def test_no_summary_when_every_model_fails(monkeypatch):
    result, stored, _, tried, outcomes = _run(monkeypatch, {"model-a", "model-b"})
    assert [m for m, _ in tried] == ["model-a", "model-b"]
    assert outcomes == [("model-a", False), ("model-b", False)]
    assert result is None and not stored
