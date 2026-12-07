"""Phase 5: live-path question events and answer_generations lifecycle are durable and idempotent."""
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.websockets as ws_mod
import app.db.database as db_mod
from app.db.database import Base
from app.db.models import AnswerGeneration, QuestionEvent
from app.services.response_validator import AnswerProvenanceService


def test_question_versions_and_generation_lifecycle_persist(monkeypatch):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db_mod, "SessionLocal", Session)

        await ws_mod._record_question_event("00000000-0000-4000-8000-000000000011", "q1", 1, "What is Redis?", "finalized")
        await ws_mod._record_question_event("00000000-0000-4000-8000-000000000011", "q1", 2, "What is Redis Cluster?", "finalized")

        async with Session() as db:
            for status, text in (("started", None), ("completed", "Redis is an in-memory store.")):
                await AnswerProvenanceService.persist_generation(
                    db, generation_id="g1", session_id="00000000-0000-4000-8000-000000000011", question_id="q1", question_version=2,
                    generation_version=1, is_provisional=False, status=status, provider="openai",
                    model_id="gpt-4o-mini", context_fingerprint="f" * 64, answer_text=text)
            events = (await db.execute(select(QuestionEvent).order_by(QuestionEvent.question_version))).scalars().all()
            gens = (await db.execute(select(AnswerGeneration))).scalars().all()
        assert [e.question_version for e in events] == [1, 2]
        assert len(gens) == 1 and gens[0].status == "completed" and gens[0].completed_at is not None
        assert gens[0].context_fingerprint == "f" * 64
        await engine.dispose()
    asyncio.run(run())
