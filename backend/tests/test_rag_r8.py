"""R8: context-window check, generation metric, query normalization, active resume/JD cache, page numbers,
near-duplicate collapse, re-embed job, LLM profile fallback."""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.models import Base, Resume, SemanticEmbedding, User


@pytest.fixture
def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r8.db'}")

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(setup())
    return async_sessionmaker(engine, expire_on_commit=False)


def _offline(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "RAG_CHUNKER", "structured")


# ---- context window
def test_models_too_small_for_the_prompt_are_skipped(monkeypatch):
    from app.core.model_registry import ModelMetadata, model_registry
    from app.services import ai_service

    small = ModelMetadata(id="tiny", provider="openai", real_api_model="tiny", display_name="t", context_window=3000)
    monkeypatch.setattr(model_registry, "get_model", lambda m: small if m == "tiny" else None)
    prompt = "word " * 2000                                     # ~2000 tokens + 2048 reserve > 3000
    assert ai_service._filter_by_context(["tiny", "big"], prompt, "") == ["big"]
    assert ai_service._filter_by_context(["tiny"], "short", "") == ["tiny"]

    async def run():
        return [c async for c in ai_service.stream_llm_with_failover(prompt, "", chain=["tiny"])]
    with pytest.raises(ai_service.LLMUnavailableError):
        asyncio.run(run())


def test_generation_time_is_recorded(monkeypatch):
    from app.core.telemetry import metrics_registry
    from app.services import ai_service

    async def fake_first(prompt, system_prompt, candidate, response_json):
        async def rest():
            yield " world"
        return rest(), "hello", 5.0
    monkeypatch.setattr(ai_service, "_first_token", fake_first)
    seen = []
    monkeypatch.setattr(metrics_registry, "observe", lambda name, v: seen.append(name))

    async def run():
        return [c async for c in ai_service.stream_llm_with_failover("q", "", chain=["m1"])]
    assert asyncio.run(run()) == ["hello", " world"]
    assert "llm.first_token_ms" in seen and "llm.generation_ms" in seen


# ---- query normalization
def test_query_normalization_and_cache_key():
    from app.services.query_normalization import cache_key_text, expand_abbreviations, normalize_query
    from app.services.rag_service import _evidence_fingerprint

    assert normalize_query("Okay so, um, how would you scale it?") == "how would you scale it?"
    assert cache_key_text("What is Kafka?") == cache_key_text("um, what is   kafka")
    assert cache_key_text("why A over B") != cache_key_text("why B over A")
    assert _evidence_fingerprint("What is Kafka?", 3, False, None) == _evidence_fingerprint("so, what is kafka", 3, False, None)
    assert expand_abbreviations("How do you run K8s behind an LB?").endswith("kubernetes load balancer")
    assert expand_abbreviations("Explain Kubernetes and k8s") == "Explain Kubernetes and k8s"   # already spelled out
    assert expand_abbreviations("Tell me about yourself") == "Tell me about yourself"


# ---- active resume / JD cache
def test_jd_cache_is_invalidated_on_change():
    from app.cache.redis import redis_cache
    from app.services.context_orchestrator import invalidate_user_context

    uid = uuid.uuid4()
    jd_id = uuid.uuid4()

    async def run():
        await redis_cache.set_cached_item(f"jd:active:{uid}", "old JD")
        await redis_cache.set_cached_item(f"jd:{jd_id}", "old text")
        await invalidate_user_context(uid, jd_id)
        return await redis_cache.get_cached_item(f"jd:active:{uid}"), await redis_cache.get_cached_item(f"jd:{jd_id}")
    assert asyncio.run(run()) == (None, None)


def test_prepare_context_never_loads_another_users_resume_by_id(db):
    from app.services.context_orchestrator import context_orchestrator

    a, b = uuid.uuid4(), uuid.uuid4()

    async def run():
        async with db() as s:
            s.add_all([User(id=a, email="a@example.com", password_hash="x"),
                       User(id=b, email="b@example.com", password_hash="x")])
            other = Resume(id=uuid.uuid4(), user_id=b, file_name="b.pdf", parsed_content="SECRET-B Staff engineer at Initech")
            mine = Resume(id=uuid.uuid4(), user_id=a, file_name="a.pdf", parsed_content="Alice built payment ledgers")
            s.add_all([other, mine])
            await s.commit()
            ctx = await context_orchestrator.prepare_context(
                session_id=None, user_id=a, db=s, keywords=["ledger"], technologies=[], resume_content=str(other.id))
            again = await context_orchestrator.prepare_context(
                session_id=None, user_id=a, db=s, keywords=["ledger"], technologies=[])
            return ctx, again
    ctx, again = asyncio.run(run())
    assert "SECRET-B" not in json.dumps(ctx) and "Alice" in ctx["resume_context"]
    assert "Alice" in again["resume_context"]                   # second call served from the cached pointer


# ---- page numbers
def test_page_locator_and_chunk_metadata(db, monkeypatch):
    _offline(monkeypatch)
    from app.services.chunking import PageLocator
    from app.services.rag_service import RAGService

    pages = ["Queues\nA dead letter queue holds messages that failed every retry so they can be inspected later.",
             "Caching\nRedis keeps hot keys in memory with a TTL so repeated reads stay fast under heavy load."]
    loc = PageLocator(pages)
    assert loc.locate("Redis keeps hot keys in memory with a TTL") == (2, 2)
    assert loc.locate("nothing like this anywhere at all") is None

    async def run():
        async with db() as s:
            await RAGService().index_document(s, str(uuid.uuid4()), "knowledge", "doc", "\n\n".join(pages), pages=pages)
            rows = (await s.execute(select(SemanticEmbedding).where(SemanticEmbedding.chunk_level == "child"))).scalars().all()
            return [json.loads(r.metadata_json) for r in rows]
    metas = asyncio.run(run())
    assert metas and all(m.get("page_start") in (1, 2) for m in metas)


# ---- near duplicates
def test_near_duplicates_collapse_keeps_the_better_ranked_copy():
    from app.services.near_duplicates import collapse

    base = "Idempotency keys make retries safe by storing the first result and returning it for any repeat request"
    hits = [{"id": "1", "text": "[notes-a] " + base},
            {"id": "2", "text": "[notes-b copy] " + base + "."},
            {"id": "3", "text": "Circuit breakers stop calls to a failing dependency until it recovers"}]
    assert [h["id"] for h in collapse(hits)] == ["1", "3"]


# ---- re-embed job
def test_reembed_job_moves_old_rows_to_the_current_model(db, monkeypatch):
    from app.core import job_queue as jq
    from app.db import database
    from app.services.embedding_service import EmbeddingService

    monkeypatch.setattr(database, "SessionLocal", db)
    monkeypatch.setattr(EmbeddingService, "primary_model", classmethod(lambda cls: "test:new@768"))

    async def fake_embed(cls, texts, model):
        return [[1.0] + [0.0] * 767 for _ in texts]
    monkeypatch.setattr(EmbeddingService, "embed_many_with_model", classmethod(fake_embed))
    queued = []

    async def fake_enqueue(*a, **k):
        queued.append(a)
    monkeypatch.setattr(jq.job_queue, "enqueue", fake_enqueue)

    OWNER = str(uuid.uuid4())

    async def run():
        async with db() as s:
            for i in range(3):
                s.add(SemanticEmbedding(id=uuid.uuid4(), user_id=OWNER, source_type="knowledge", source_id="d",
                                        chunk_index=i, chunk_text=f"chunk {i}", embedding_json="[]",
                                        embedding_model="gemini:text-embedding-004@768", chunk_level="child"))
            s.add(SemanticEmbedding(id=uuid.uuid4(), user_id=OWNER, source_type="knowledge", source_id="d",
                                    chunk_index=-1, chunk_text="parent", embedding_json="[]", embedding_model=None,
                                    chunk_level="parent"))
            await s.commit()
        first = await jq.execute_embedding_reembed({"batch_rows": 2})
        second = await jq.execute_embedding_reembed({"batch_rows": 2})
        third = await jq.execute_embedding_reembed({})
        async with db() as s:
            models = (await s.execute(select(SemanticEmbedding.embedding_model))).scalars().all()
        return first, second, third, models
    first, second, third, models = asyncio.run(run())
    assert first["status"] == "partial" and first["reembedded"] == 2 and len(queued) == 1
    assert second == {"status": "done", "model": "test:new@768", "reembedded": 1}
    assert third["reembedded"] == 0
    assert sorted(m or "" for m in models) == ["", "test:new@768", "test:new@768", "test:new@768"]


# ---- LLM profile fallback
def test_llm_profile_fallback_only_keeps_names_in_the_text(monkeypatch):
    from app.services import ai_service
    from app.services.document_profile import profile, refine_with_llm

    text = "Some thoughts after my onsite loop at Contoso for the platform engineer role. Mostly Go and gRPC."
    prof = profile(text)
    assert prof.doc_type_confidence < 0.6

    async def fake_llm(prompt, system_prompt, **kw):
        return json.dumps({"doc_type": "interview_experience", "companies": ["Contoso", "Globex"],
                           "roles": ["Platform Engineer"], "skills": ["Go", "Rust"]})
    monkeypatch.setattr(ai_service, "call_llm", fake_llm)
    out = asyncio.run(refine_with_llm(text, prof))
    assert out.doc_type == "interview_experience" and out.profiler == "rules-v1+llm-v1"
    assert "Contoso" in out.companies and "Globex" not in out.companies    # invented names are dropped
    assert "Rust" not in out.skills

    async def broken(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(ai_service, "call_llm", broken)
    assert asyncio.run(refine_with_llm(text, prof)) == prof
