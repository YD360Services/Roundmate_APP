"""Phase 6: retrieval ACL before ranking, owner-required ingestion, complete privacy deletion."""
import asyncio
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.database as db_mod
from app.core.job_queue import execute_document_ingestion, execute_privacy_deletion
from app.db.database import Base
from app.db.models import AITokenUsage, QuestionEvent, SemanticEmbedding, Session as SessionModel, SupportTicket, User
from app.services import embedding_service as es
from app.services.rag_service import RAGService


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    asyncio.run(_create(engine))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


async def _create(engine):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def test_users_never_see_each_others_chunks_or_unowned_rows(db):
    async def run():
        rag = RAGService()
        alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
        async with db() as s:
            await rag.index_document(s, alice, "knowledge_document", "a1", "Alice private kafka partition notes")
            await rag.index_document(s, bob, "knowledge_document", "b1", "Bob private kafka partition notes")
            await rag.index_document(s, None, "interview_bank", "pub", "Shared kafka partition interview question")
            vec_hits = await rag.retrieve_relevant_chunks(s, "kafka partition notes", user_id=alice, min_similarity=0.05)
            fts_anon = await rag.retrieve_fts(s, "kafka partition", user_id=None)
            fts_alice = await rag.retrieve_fts(s, "kafka partition", user_id=alice)
            with_public = await rag.retrieve_relevant_chunks(s, "kafka partition", user_id=alice, min_similarity=0.05, include_public=True)
        assert vec_hits and {h["source_id"] for h in vec_hits} == {"a1"}
        assert fts_anon == []
        assert {h["source_id"] for h in fts_alice} <= {"a1"}
        assert {h["source_id"] for h in with_public} <= {"a1", "pub"} and "b1" not in {h["source_id"] for h in with_public}
    asyncio.run(run())


def test_ingestion_without_owner_is_rejected_for_private_types(db):
    res = asyncio.run(execute_document_ingestion({"source_type": "knowledge", "content": "x y z"}))
    assert res == {"status": "rejected", "reason": "owner_required"}


def test_privacy_deletion_covers_question_events_and_deidentifies_usage(db):
    async def run():
        uid = uuid.uuid4()
        sid = uuid.uuid4()
        async with db() as s:
            s.add(User(id=uid, email="del@example.com", password_hash="x"))
            s.add(SessionModel(id=sid, user_id=uid, session_name="s", company_name="c", role_name="r", status="ended"))
            s.add(QuestionEvent(session_id=str(sid), question_id="q", question_version=1, status="finalized", question_text="t"))
            s.add(AITokenUsage(user_id=str(uid), session_id=str(sid), provider="openai", model="m"))
            s.add(SemanticEmbedding(id=uuid.uuid4(), user_id=str(uid), source_type="resume", chunk_text="c", embedding_json="[]"))
            s.add(SupportTicket(id="t-del", user_email="del@example.com", subject="help"))
            s.add(SupportTicket(id="t-keep", user_email="other@example.com", subject="help"))
            await s.commit()
        res = await execute_privacy_deletion({"user_id": str(uid)})
        assert res["status"] == "deleted"
        async with db() as s:
            assert (await s.execute(select(QuestionEvent))).scalars().all() == []
            assert (await s.execute(select(SemanticEmbedding))).scalars().all() == []
            assert [t.id for t in (await s.execute(select(SupportTicket))).scalars().all()] == ["t-keep"]
            usage = (await s.execute(select(AITokenUsage))).scalars().all()
            assert usage and all(u.user_id is None and u.session_id is None for u in usage)
    asyncio.run(run())
