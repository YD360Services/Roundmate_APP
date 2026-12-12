"""R4: reranking of hybrid candidates (fusion and cross-encoder), threshold, fallback and cache key."""
import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.database import Base
from app.services import rag_service as rs
from app.services import reranking as rr


def _c(i, text, vec=None, path=None):
    return {"id": str(i), "text": (f"[{path}] " if path else "") + text, "section_path": path, "vector_score": vec}


def test_content_terms_drop_stopwords_and_stem():
    assert rr.content_terms("How do you handle the queues when consumers are slower?") == \
        ["handl", "queu", "consumer", "slower"]
    assert rr.content_terms("queue caching retries") == rr.content_terms("queues cache retry")
    assert rr.content_terms("") == []


def test_fusion_prefers_similarity_keywords_and_headings():
    q = "What is a dead letter queue?"
    cands = [
        _c(1, "Bound the buffer and shed load.", vec=0.80, path="Handbook > Backpressure"),
        _c(2, "Messages that keep failing are parked here.", vec=0.79, path="Handbook > Dead letter queues"),
        _c(3, "Letters arrived late.", vec=None),                    # keyword-only: gets the vector floor
    ]
    scores = rr.fusion_scores(q, cands)
    assert scores[1] > scores[0]                                     # heading match beats a 0.01 cosine lead
    assert scores[2] < scores[1]
    out = asyncio.run(rr.rerank(q, cands, top_k=2, method="fusion"))
    assert [o["id"] for o in out][0] == "2" and len(out) == 2
    assert all(o["reranker"] == "fusion" and "rerank_score" in o for o in out)


def test_relative_threshold_trims_but_never_empties():
    cands = [_c(1, "rate limit token bucket redis", vec=0.9), _c(2, "unrelated words here", vec=0.1)]
    out = asyncio.run(rr.rerank("token bucket rate limit", cands, top_k=5, method="fusion", min_relative=0.6))
    assert [o["id"] for o in out] == ["1"]
    one = asyncio.run(rr.rerank("zzz", [_c(1, "nothing", vec=None)], top_k=5, method="fusion", min_relative=0.9))
    assert len(one) == 1
    assert asyncio.run(rr.rerank("q", [], top_k=5, method="fusion")) == []


def test_cross_encoder_missing_falls_back_to_fusion(tmp_path):
    from app.core.telemetry import metrics_registry
    before = metrics_registry.snapshot().get("counters", {}).get("rag.rerank_fallback", 0)
    out = asyncio.run(rr.rerank("q", [_c(1, "a", vec=0.5)], 3, "cross-encoder", model_dir=str(tmp_path)))
    assert out[0]["reranker"] == "fusion"
    assert metrics_registry.snapshot().get("counters", {}).get("rag.rerank_fallback", 0) == before + 1


def test_cross_encoder_scores_are_used_when_available(monkeypatch):
    class Fake:
        def score(self, query, passages):
            return [0.1 if "first" in p else 0.9 for p in passages]
    monkeypatch.setattr(rr, "_cross_encoder", lambda d: Fake())
    cands = [_c(1, "first chunk", vec=0.99, path="A"), _c(2, "second chunk", vec=0.1)]
    out = asyncio.run(rr.rerank("q", cands, 2, "cross-encoder", model_dir="x"))
    assert [o["id"] for o in out] == ["2", "1"] and out[0]["reranker"] == "cross-encoder"


def test_rrf_keeps_vector_and_keyword_fields():
    fused = rs.RAGService.reciprocal_rank_fusion(
        [{"id": "a", "vector_score": 0.8, "score": 0.8}], [{"id": "a", "keyword_score": 0.5, "score": 0.5},
                                                           {"id": "b", "keyword_score": 0.4, "score": 0.4}])
    assert fused[0]["id"] == "a" and fused[0]["vector_score"] == 0.8 and fused[0]["keyword_score"] == 0.5
    assert fused[0]["score"] == 0.8 and fused[1]["id"] == "b"


def test_evidence_cache_key_changes_with_ranking_settings(monkeypatch):
    monkeypatch.setattr(settings, "RAG_RERANKER", "none")
    a = rs._evidence_fingerprint("q", 5, False, None)
    monkeypatch.setattr(settings, "RAG_RERANKER", "fusion")
    b = rs._evidence_fingerprint("q", 5, False, None)
    monkeypatch.setattr(settings, "RAG_RERANK_MIN_RELATIVE", 0.6)
    assert len({a, b, rs._evidence_fingerprint("q", 5, False, None)}) == 3


@pytest.mark.parametrize("method", ["none", "fusion"])
def test_hybrid_retrieval_with_and_without_reranker(tmp_path, monkeypatch, method):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "RAG_RERANKER", method)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r4.db'}")
    user = str(uuid.uuid4())

    async def run():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            rag = rs.RAGService()
            text = ("## Queues\nDead letter queues park messages that keep failing so the stream keeps moving.\n\n"
                    "## Caching\nCache-aside fills the cache on a miss and write-through updates both together.")
            await rag.index_document(db, user, "knowledge", "d1", text)
            return await rag._retrieve_hybrid_uncached(db, "What is a dead letter queue?", user, 2, False, None)
    hits = asyncio.run(run())
    assert hits and "Dead letter" in hits[0]["text"]
    assert ("rerank_score" in hits[0]) == (method == "fusion")


MODEL_DIR = __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.dirname(
    __import__("os").path.abspath(__file__))), ".models", "minilm-l6-int8")


@pytest.mark.skipif(not rr._CrossEncoder(MODEL_DIR).available(), reason="cross-encoder model not downloaded")
def test_real_cross_encoder_ranks_the_answer_first():
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    cands = [_c(1, "Pick a target such as 99.9 percent of requests succeeding.", vec=0.9,
                path="Handbook > SLOs and error budgets"),
             _c(2, "Messages that keep failing are moved here so they stop blocking the stream.", vec=0.5,
                path="Handbook > Queues > Dead letter queues")]
    out = asyncio.run(rr.rerank("What is a dead letter queue used for?", cands, 2, "cross-encoder",
                                model_dir=MODEL_DIR))
    assert out[0]["id"] == "2" and out[0]["reranker"] == "cross-encoder" and out[0]["rerank_score"] > 0.5
