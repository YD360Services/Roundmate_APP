"""
Embedding provenance (LLD #35, audit Phase 1 step 4).

Before: vectors from OpenAI, Gemini and a hash fallback were stored side by side and compared
with each other, and the hash fallback used Python's per-process salted hash(), so vectors were
not reproducible across web workers. Now every row records its model and only same-model rows
are compared; Postgres ranks with pgvector (embedding_vec, HNSW) instead of loading all rows.
"""
import asyncio
import json
import subprocess
import sys
import uuid

from sqlalchemy.dialects import postgresql
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import SemanticEmbedding
from app.services import embedding_service as es
from app.services.rag_service import RAGService, pgvector_search_stmt


def _no_providers(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")


def test_local_hash_vector_is_identical_across_processes():
    code = "from app.services.embedding_service import _deterministic_hash_vector as f; print(sum(i*v for i,v in enumerate(f('redis cache eviction policy'))))"
    outs = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() for _ in range(2)}
    assert len(outs) == 1


def test_only_same_model_rows_are_compared(monkeypatch):
    _no_providers(monkeypatch)

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        rag = RAGService()
        user = str(uuid.uuid4())
        async with Session() as db:
            await rag.index_document(db, user, "knowledge_document", "doc-1", "Redis cache eviction uses LRU and LFU policies.")
            # A legacy / other-model row with the *same* vector values must still be ignored.
            vec, _ = await es.EmbeddingService.get_embedding_with_model("Redis cache eviction uses LRU and LFU policies.")
            db.add(SemanticEmbedding(id=uuid.uuid4(), user_id=user, source_type="knowledge_document", source_id="legacy",
                                     chunk_index=0, chunk_text="legacy row", embedding_json=json.dumps(vec), embedding_model=None))
            await db.commit()

            stored = (await db.execute(select(SemanticEmbedding).where(SemanticEmbedding.source_id == "doc-1"))).scalars().all()
            assert stored and all(r.embedding_model == es.LOCAL_HASH_MODEL for r in stored)

            hits = await rag.retrieve_relevant_chunks(db, "redis cache eviction", user_id=user, min_similarity=0.1)
            assert hits and all(h["source_id"] == "doc-1" for h in hits)
        await engine.dispose()

    asyncio.run(run())


def test_document_chunks_share_one_model_even_if_provider_fails_midway(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "test-not-real")
    calls = {"n": 0}

    async def flaky(cls, texts, model):
        calls["n"] += 1
        if model == es.OPENAI_EMBED_MODEL and calls["n"] > 1:
            raise RuntimeError("provider died")
        return [[0.1] * es.DEFAULT_EMBEDDING_DIM for _ in texts]

    monkeypatch.setattr(es, "EMBED_BATCH_SIZE", 1)            # first batch succeeds, the rest fail
    monkeypatch.setattr(es.EmbeddingService, "embed_many_with_model", classmethod(flaky))
    from app.core.model_registry import ModelRegistry
    monkeypatch.setattr(ModelRegistry, "compute_retry_delay_with_jitter", staticmethod(lambda attempt, *a, **k: 0.0))
    vectors, model = asyncio.run(es.EmbeddingService.get_batch_embeddings_with_model(["a b c", "d e f", "g h i"]))
    assert model == es.LOCAL_HASH_MODEL and len(vectors) == 3


def test_pgvector_statement_renders_cosine_order_with_acl_filters():
    stmt = select(SemanticEmbedding).where(SemanticEmbedding.user_id == "u1", SemanticEmbedding.embedding_model == "m")
    sql = str(pgvector_search_stmt(stmt, [0.0] * es.DEFAULT_EMBEDDING_DIM, 5).compile(dialect=postgresql.dialect()))
    assert "embedding_vec <=> CAST(%(qvec)s::VARCHAR AS vector(768))" in sql
    assert "embedding_vec IS NOT NULL" in sql
    assert "semantic_embeddings.user_id = %(user_id_1)s" in sql and "embedding_model" in sql
    assert "ORDER BY semantic_embeddings.embedding_vec <=>" in sql and "LIMIT" in sql
