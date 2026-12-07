"""LLD #38: retrieval evidence is cached per tenant under a corpus version, so a cached result is
reused only while that tenant's (and the shared) chunks are unchanged."""
import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.database as db_mod
from app.cache.keys import K
from app.cache.redis import redis_cache
from app.core.telemetry import metrics_registry
from app.db.database import Base
from app.services import embedding_service as es
from app.services import rag_service as rs
from app.services.rag_service import RAGService


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(create())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


def _count_uncached(monkeypatch):
    calls = []
    original = RAGService._retrieve_hybrid_uncached

    async def spy(self, *a, **kw):
        calls.append(1)
        return await original(self, *a, **kw)
    monkeypatch.setattr(RAGService, "_retrieve_hybrid_uncached", spy)
    return calls


def test_repeat_question_is_served_from_the_tenant_cache(db, monkeypatch):
    calls = _count_uncached(monkeypatch)
    alice = str(uuid.uuid4())

    async def run():
        rag = RAGService()
        async with db() as s:
            await rag.index_document(s, alice, "knowledge_document", "a1", "Kafka partition rebalancing notes")
            first = await rag.retrieve_hybrid(s, "kafka partition", user_id=alice)
            hits_before = metrics_registry.counters.get("cache.evidence_hit", 0)
            second = await rag.retrieve_hybrid(s, "  Kafka   PARTITION ", user_id=alice)
            return first, second, hits_before
    first, second, hits_before = asyncio.run(run())
    assert first and first == second
    assert len(calls) == 1
    assert metrics_registry.counters["cache.evidence_hit"] == hits_before + 1


def test_cache_is_per_tenant_and_keys_hold_no_query_text(db, monkeypatch):
    calls = _count_uncached(monkeypatch)
    alice, bob = str(uuid.uuid4()), str(uuid.uuid4())

    async def run():
        rag = RAGService()
        async with db() as s:
            await rag.index_document(s, alice, "knowledge_document", "a1", "Alice kafka partition notes")
            await rag.index_document(s, bob, "knowledge_document", "b1", "Bob kafka partition notes")
            a = await rag.retrieve_hybrid(s, "kafka partition", user_id=alice)
            b = await rag.retrieve_hybrid(s, "kafka partition", user_id=bob)
            return a, b
    a, b = asyncio.run(run())
    assert {h["source_id"] for h in a} == {"a1"} and {h["source_id"] for h in b} == {"b1"}
    assert len(calls) == 2  # bob never got alice's cached evidence
    fp = rs._evidence_fingerprint("kafka partition", 3, False, None)
    assert K.evidence(alice, fp).startswith(f"rm:cache:{alice}:evidence:") and "kafka" not in K.evidence(alice, fp)


def test_new_document_makes_cached_evidence_stale(db, monkeypatch):
    calls = _count_uncached(monkeypatch)
    alice = str(uuid.uuid4())

    async def run():
        rag = RAGService()
        async with db() as s:
            await rag.index_document(s, alice, "knowledge_document", "a1", "Kafka partition notes")
            before = await rag.retrieve_hybrid(s, "kafka partition", user_id=alice)
            await rag.index_document(s, alice, "knowledge_document", "a2", "More kafka partition detail")
            after = await rag.retrieve_hybrid(s, "kafka partition", user_id=alice)
            return before, after
    before, after = asyncio.run(run())
    assert len(calls) == 2
    assert {h["source_id"] for h in after} == {"a1", "a2"} and "a2" not in {h["source_id"] for h in before}


def test_shared_chunk_changes_invalidate_tenants_that_search_shared_chunks(db, monkeypatch):
    calls = _count_uncached(monkeypatch)
    alice = str(uuid.uuid4())

    async def run():
        rag = RAGService()
        async with db() as s:
            await rag.index_document(s, alice, "knowledge_document", "a1", "Kafka partition notes")
            await rag.retrieve_hybrid(s, "kafka partition", user_id=alice, include_public=True)
            await rag.index_document(s, None, "interview_bank", "pub", "Shared kafka partition question")
            return await rag.retrieve_hybrid(s, "kafka partition", user_id=alice, include_public=True)
    after = asyncio.run(run())
    assert len(calls) == 2 and "pub" in {h["source_id"] for h in after}


def test_deletion_without_a_known_owner_bumps_the_global_epoch():
    async def run():
        before = await redis_cache.corpus_version("t-x")
        await rs._bump_corpus(None)
        return before, await redis_cache.corpus_version("t-x")
    before, after = asyncio.run(run())
    assert before != after and before.split(":")[1] == after.split(":")[1]
