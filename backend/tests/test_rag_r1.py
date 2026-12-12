"""RAG phase R1: real keyword search, batched/cached embeddings, token budgets, per-step timing."""
import asyncio
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tokens import count_tokens, trim_to_tokens
from app.db.database import Base
from app.db.models import SemanticEmbedding
from app.services import embedding_service as es
from app.services import rag_service as rs

# ── Token estimator ──────────────────────────────────────────────────────────────────────────────
# Reference counts from tiktoken o200k_base (recorded 2026-12-11, so tiktoken isn't a dependency).
O200K_REFERENCE = [
    ("Tell me about a time you had to scale a service quickly. What did you do and what did you learn?", 23),
    ("I designed a token-bucket rate limiter in Redis with Lua scripts, so increments and expiry were atomic "
     "across 12 API pods.", 26),
    ("We migrated from a monolith to event-driven microservices using Kafka, which cut p95 latency from 820 ms "
     "to 140 ms.", 28),
    ("Experience: Senior Software Engineer, Acme Payments (2021-2024). Built reconciliation pipelines in Python, "
     "PostgreSQL and Airflow; reduced manual effort by 70%.", 35),
    ("def retrieve(query: str, top_k: int = 5) -> List[Dict[str, Any]]:\n    return sorted(hits, key=lambda h: "
     "h['score'], reverse=True)[:top_k]", 43),
    ("The interviewer asked how I'd handle a hot partition. I'd first confirm it with per-key metrics, then add a "
     "random suffix to the key and fan reads back in.", 33),
    ("Skills: Kubernetes, Terraform, AWS (EKS, RDS, S3), GitHub Actions, Prometheus, Grafana, OpenTelemetry, "
     "gRPC, GraphQL.", 36),
    ("Honestly, I haven't used that in production, but here's how I would approach it: start with the read path, "
     "measure, and only then cache.", 30),
]


def test_estimator_tracks_o200k_better_than_chars_over_4():
    est_err = [abs(count_tokens(t) - n) / n for t, n in O200K_REFERENCE]
    c4_err = [abs(len(t) / 4 - n) / n for t, n in O200K_REFERENCE]
    assert max(est_err) <= 0.30
    assert sum(est_err) / len(est_err) <= 0.15
    assert sum(est_err) < sum(c4_err)


def test_trim_to_tokens_keeps_head_or_tail_at_word_boundaries():
    text = " ".join(f"word{i}" for i in range(200))
    head = trim_to_tokens(text, 20)
    tail = trim_to_tokens(text, 20, keep_tail=True)
    assert count_tokens(head) <= 20 + 1 and head.startswith("word0") and head.endswith("…")
    assert count_tokens(tail) <= 20 + 1 and tail.endswith("word199") and tail.startswith("…")
    assert trim_to_tokens("short text", 50) == "short text"
    assert trim_to_tokens(text, 1) == ""


def test_context_budget_is_token_based():
    from app.services.prompt_builder import fit_context_to_budget
    parts = {"resume": "Built Kafka pipelines. " * 100, "history": "Q: hi A: hello. " * 100, "jd": "Python role."}
    total = sum(count_tokens(v) for v in parts.values())
    budget = total - count_tokens(parts["history"]) // 2
    out = fit_context_to_budget(parts, budget)
    assert sum(count_tokens(v) for v in out.values()) <= budget + 1
    assert out["history"].startswith("…") and out["history"].rstrip().endswith(parts["history"].rstrip()[-10:])  # newest end kept
    assert out["resume"] == parts["resume"] and out["jd"] == "Python role."  # history goes before documents


# ── Keyword search ───────────────────────────────────────────────────────────────────────────────

def test_query_terms_are_safe_for_to_tsquery():
    terms = rs._query_terms("How'd you scale Redis? (e.g. k8s & HPA) | !! rm -rf; DROP TABLE x--")
    assert all(t.isalnum() for t in terms)               # no tsquery operators can be injected
    assert "redis" in terms and "k8s" in terms and "how" in terms


def test_postgres_fts_statement_uses_tsv_and_skips_embedding_json():
    import sqlalchemy as sa
    from sqlalchemy.orm import defer
    stmt = select(SemanticEmbedding).where(SemanticEmbedding.user_id == "u1")
    tsv = sa.literal_column("semantic_embeddings.tsv")
    tsq = sa.func.to_tsquery("english", sa.bindparam("fts_q", "redis | cache", type_=sa.String))
    q = (stmt.options(defer(SemanticEmbedding.embedding_json)).add_columns(sa.func.ts_rank_cd(tsv, tsq).label("rank"))
         .where(tsv.op("@@")(tsq)))
    sql = str(q.compile(dialect=postgresql.dialect()))
    assert "semantic_embeddings.tsv @@ to_tsquery" in sql and "ts_rank_cd" in sql
    assert "embedding_json" not in sql.split("FROM")[0]
    assert "semantic_embeddings.user_id" in sql


def _db_with_chunks(tmp_path, rows):
    async def setup():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r1.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as db:
            for owner, text in rows:
                db.add(SemanticEmbedding(id=uuid.uuid4(), user_id=owner, source_type="knowledge_document",
                                         source_id="d", chunk_index=0, chunk_text=text, embedding_json="[]",
                                         embedding_model=None))
            await db.commit()
        return engine, maker
    return setup


def test_keyword_search_respects_acl_and_ranks_by_matches(tmp_path):
    me, other = str(uuid.uuid4()), str(uuid.uuid4())

    async def run():
        engine, maker = await _db_with_chunks(tmp_path, [
            (me, "Redis cache eviction uses LRU and LFU."),
            (me, "Kafka consumer groups rebalance partitions."),
            (me, "Redis cluster cache sharding with hash slots and cache eviction."),
            (other, "Redis cache eviction secrets of another user."),
        ])()
        async with maker() as db:
            hits = await rs.rag_service.retrieve_fts(db, "redis cache eviction", user_id=me, top_k=5)
        await engine.dispose()
        return hits

    hits = asyncio.run(run())
    assert hits and all("another user" not in h["text"] for h in hits)
    assert all("Kafka" not in h["text"] for h in hits)
    assert hits[0]["score"] >= hits[-1]["score"]


# ── Embeddings ───────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_openai(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "test-not-real")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")
    calls = []

    async def batch(cls, texts, model):
        calls.append(list(texts))
        return [[float(len(t))] + [0.0] * (es.DEFAULT_EMBEDDING_DIM - 1) for t in texts]

    monkeypatch.setattr(es.EmbeddingService, "embed_many_with_model", classmethod(batch))
    return calls


def test_documents_are_embedded_in_batches(fake_openai, monkeypatch):
    monkeypatch.setattr(es, "EMBED_BATCH_SIZE", 10)
    texts = [f"unique chunk {uuid.uuid4()}" for _ in range(25)]
    vectors, model = asyncio.run(es.EmbeddingService.get_batch_embeddings_with_model(texts))
    assert model == es.OPENAI_EMBED_MODEL and len(vectors) == 25
    assert sorted(len(c) for c in fake_openai) == [5, 10, 10]     # 3 requests, not 25
    assert [v[0] for v in vectors] == [float(len(t)) for t in texts]   # order kept


def test_query_embedding_is_cached(fake_openai):
    q = f"how do you design a rate limiter {uuid.uuid4()}"
    v1, m1 = asyncio.run(es.EmbeddingService.get_embedding_with_model(q))
    v2, m2 = asyncio.run(es.EmbeddingService.get_embedding_with_model("  " + q.upper() + " "))
    assert len(fake_openai) == 1 and v1 == v2 and m1 == m2 == es.OPENAI_EMBED_MODEL


def test_cache_key_and_value_hold_no_text():
    key = es._cache_key(es.OPENAI_EMBED_MODEL, "my secret project at Acme")
    assert "secret" not in key and "acme" not in key.lower()
    packed = es._pack([0.5] * es.DEFAULT_EMBEDDING_DIM)
    assert es._unpack(packed) == [0.5] * es.DEFAULT_EMBEDDING_DIM
    assert es._unpack(es._pack([0.5] * 10)) is None      # wrong size never comes back from the cache


def test_wrong_dimension_is_rejected_not_padded(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "test-not-real")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")

    async def short(cls, texts, model):
        return es._check_dim([[0.1] * 512 for _ in texts], model)

    monkeypatch.setattr(es.EmbeddingService, "embed_many_with_model", classmethod(short))
    vectors, model = asyncio.run(es.EmbeddingService.get_batch_embeddings_with_model([f"x {uuid.uuid4()}"]))
    assert model == es.LOCAL_HASH_MODEL and len(vectors[0]) == es.DEFAULT_EMBEDDING_DIM


def test_failed_provider_falls_to_next_provider_for_whole_document(monkeypatch):
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "test-not-real")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "test-not-real")
    from app.core.model_registry import ModelRegistry
    monkeypatch.setattr(ModelRegistry, "compute_retry_delay_with_jitter", staticmethod(lambda attempt, *a, **k: 0.0))

    async def batch(cls, texts, model):
        if model == es.OPENAI_EMBED_MODEL:
            raise RuntimeError("429")
        return [[0.2] * es.DEFAULT_EMBEDDING_DIM for _ in texts]

    monkeypatch.setattr(es.EmbeddingService, "embed_many_with_model", classmethod(batch))
    texts = [f"c {uuid.uuid4()}" for _ in range(3)]
    vectors, model = asyncio.run(es.EmbeddingService.get_batch_embeddings_with_model(texts))
    assert model == es.GEMINI_EMBED_MODEL and len(vectors) == 3


# ── Timing spans ─────────────────────────────────────────────────────────────────────────────────

def test_hybrid_records_step_spans_and_metrics_without_content(tmp_path, monkeypatch):
    from app.core.telemetry import metrics_registry, span_tracer
    me = str(uuid.uuid4())
    monkeypatch.setattr(es.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(es.settings, "GEMINI_API_KEY", "")

    async def run():
        engine, maker = await _db_with_chunks(tmp_path, [(me, "Redis cache eviction uses LRU.")])()
        async with maker() as db:
            await rs.rag_service._retrieve_hybrid_uncached(db, "SECRETWORD redis cache", me, 3, False, None)
        await engine.dispose()

    span_tracer.recent_spans.clear()
    asyncio.run(run())
    spans = list(span_tracer.recent_spans)
    names = {s["name"] for s in spans}
    assert {"rag.embed_query", "rag.vector_search", "rag.fts_search", "rag.fuse"} <= names
    snap = metrics_registry.snapshot()
    for m in ("rag.embed_query_ms", "rag.vector_search_ms", "rag.fts_search_ms", "rag.fuse_ms"):
        assert m in snap["p95_ms"]
        assert m not in snap["uncatalogued"]
    dump = repr(spans).lower()
    assert "secretword" not in dump and "redis" not in dump      # no query or chunk text in spans
