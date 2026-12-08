import json
import logging
import uuid
import re
from typing import List, Dict, Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
import sqlalchemy as sa
from sqlalchemy import select, and_, or_, text as sql_text
from sqlalchemy.types import UserDefinedType

from app.db.models import SemanticEmbedding
from app.services.embedding_service import embedding_service, cosine_similarity, DEFAULT_EMBEDDING_DIM

logger = logging.getLogger("roundmate.rag_service")


class _PgVector(UserDefinedType):
    """Minimal pgvector type for expressions (column created by migration 0006)."""
    cache_ok = True

    def get_col_spec(self, **kw) -> str:
        return f"vector({DEFAULT_EMBEDDING_DIM})"


EVIDENCE_TTL_S = 300


def _evidence_fingerprint(query: str, top_k: int, include_public: bool, source_types: Optional[List[str]]) -> str:
    import hashlib
    norm = " ".join(query.lower().split())
    raw = json.dumps([norm, top_k, include_public, sorted(source_types or [])], separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


async def _bump_corpus(tenant_id: Optional[str]) -> None:
    try:
        from app.cache.redis import redis_cache
        await redis_cache.bump_corpus_version(tenant_id)
    except Exception as e:
        logger.warning(f"[RAGService] corpus version bump failed ({type(e).__name__})")


def _dialect_name(db: AsyncSession) -> str:
    bind = db.bind
    return bind.dialect.name if bind is not None else ""


def pgvector_search_stmt(stmt, query_vector: List[float], limit: int):
    """`stmt` (filtered SemanticEmbedding select) ranked by cosine distance on embedding_vec."""
    col = sa.literal_column("semantic_embeddings.embedding_vec", _PgVector())
    q = sa.cast(sa.bindparam("qvec", _vec_literal(query_vector), type_=sa.String), _PgVector())
    dist = col.op("<=>", return_type=sa.Float)(q)
    return stmt.add_columns(dist.label("dist")).where(col.isnot(None)).order_by(dist).limit(limit)


def _vec_literal(vec: List[float]) -> str:
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


async def _store_pgvector(db: AsyncSession, ids_and_vectors: List[Any]) -> None:
    """Postgres only: mirror vectors into embedding_vec (migration 0006). Best effort in a savepoint."""
    if _dialect_name(db) != "postgresql" or not ids_and_vectors:
        return
    try:
        async with db.begin_nested():
            for rec_id, vec in ids_and_vectors:
                await db.execute(
                    sql_text("UPDATE semantic_embeddings SET embedding_vec = CAST(:v AS vector) WHERE id = :id"),
                    {"v": _vec_literal(vec), "id": rec_id},
                )
    except Exception as e:
        logger.warning(f"[RAGService] pgvector mirror skipped ({type(e).__name__})")


async def _scored_vector_rows(db: AsyncSession, stmt, query: str, min_score: float, limit: int):
    """Same-model vector search. Returns [(record, score)] best-first.

    Rows are only compared with a query vector from the SAME embedding model. Postgres uses the HNSW
    index on embedding_vec; anything else (or a pgvector failure) computes cosine in Python."""
    query_vector, model = await embedding_service.get_embedding_with_model(query)
    stmt = stmt.where(SemanticEmbedding.embedding_model == model)

    if _dialect_name(db) == "postgresql":
        try:
            async with db.begin_nested():
                rows = (await db.execute(pgvector_search_stmt(stmt, query_vector, limit))).all()
            return [(rec, 1.0 - float(dist)) for rec, dist in rows if 1.0 - float(dist) >= min_score]
        except Exception as e:
            logger.warning(f"[RAGService] pgvector search unavailable ({type(e).__name__}); using in-process cosine")

    records = (await db.execute(stmt)).scalars().all()
    scored = []
    for r in records:
        try:
            score = cosine_similarity(query_vector, json.loads(r.embedding_json))
        except Exception:
            continue
        if score >= min_score:
            scored.append((r, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]

class RAGService:
    """
    Production Technical RAG (Retrieval-Augmented Generation) & Interview Intelligence.
    Indexes candidate resumes, technical knowledge documents, and question banks,
    and performs semantic retrieval for live interview context grounding.
    """

    @staticmethod
    def chunk_text(text: str, chunk_size: int = 600, overlap: int = 100) -> List[str]:
        """Splits long documents into semantic paragraphs or sliding chunks."""
        if not text or not text.strip():
            return []

        clean_text = text.strip()
        # First attempt paragraph splitting
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', clean_text) if p.strip()]
        chunks = []
        current_chunk = []
        current_len = 0

        for p in paragraphs:
            if current_len + len(p) <= chunk_size:
                current_chunk.append(p)
                current_len += len(p) + 2
            else:
                if current_chunk:
                    chunks.append("\n\n".join(current_chunk))
                current_chunk = [p]
                current_len = len(p)

        if current_chunk:
            chunks.append("\n\n".join(current_chunk))

        # If text had no paragraphs (single monolithic block), fall back to sliding window
        if len(chunks) <= 1 and len(clean_text) > chunk_size:
            chunks = []
            start = 0
            while start < len(clean_text):
                end = min(start + chunk_size, len(clean_text))
                chunks.append(clean_text[start:end])
                if end == len(clean_text):
                    break
                start += chunk_size - overlap

        return chunks

    async def index_document(
        self,
        db: AsyncSession,
        user_id: Optional[str],
        source_type: str,
        source_id: Optional[str],
        text: str,
        metadata: Optional[Dict[str, Any]] = None
    ) -> int:
        """Chunks, embeds, and stores semantic embeddings in the database."""
        chunks = self.chunk_text(text)
        if not chunks:
            return 0

        # Remove existing embeddings for this document if updating
        if source_id:
            try:
                stmt_del = (
                    select(SemanticEmbedding)
                    .where(
                        SemanticEmbedding.source_type == source_type,
                        SemanticEmbedding.source_id == source_id
                    )
                )
                res = await db.execute(stmt_del)
                for existing in res.scalars().all():
                    await db.delete(existing)
            except Exception as e:
                logger.debug(f"[RAGService] Cleanup prior embeddings skipped: {e}")

        # Batch embed all chunks
        embeddings, embed_model = await embedding_service.get_batch_embeddings_with_model(chunks)
        to_mirror = []
        meta_str = json.dumps(metadata or {})

        count = 0
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            precomputed_tokens = " ".join([w.lower() for w in re.findall(r'\b\w+\b', chunk) if len(w) > 2])
            emb_record = SemanticEmbedding(
                id=uuid.uuid4(),
                user_id=str(user_id) if user_id else None,
                source_type=source_type,
                source_id=str(source_id) if source_id else None,
                chunk_index=i,
                chunk_text=chunk,
                tsv_content=precomputed_tokens,
                embedding_json=json.dumps(emb),
                embedding_model=embed_model,
                metadata_json=meta_str
            )
            db.add(emb_record)
            to_mirror.append((emb_record.id, emb))
            count += 1

        await db.flush()
        await _store_pgvector(db, to_mirror)
        await db.commit()
        await _bump_corpus(str(user_id) if user_id else "public")
        logger.info(f"[RAGService] Successfully indexed {count} chunks for {source_type} id={source_id}")
        return count

    async def retrieve_relevant_chunks(
        self,
        db: AsyncSession,
        query: str,
        user_id: Optional[str] = None,
        top_k: int = 3,
        min_similarity: float = 0.35,
        source_types: Optional[List[str]] = None,
        include_public: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Executes semantic vector search against candidate knowledge base and resumes.
        Returns top-K relevant excerpts ranked by cosine similarity score.
        """
        if not query or not query.strip():
            return []

        # ACL before ranking (LLD #36): own rows only; the shared pool only when explicitly requested.
        if not user_id and not include_public:
            return []
        stmt = select(SemanticEmbedding)
        conditions = []
        if user_id and include_public:
            conditions.append(or_(SemanticEmbedding.user_id == str(user_id), SemanticEmbedding.user_id.is_(None)))
        elif user_id:
            conditions.append(SemanticEmbedding.user_id == str(user_id))
        else:
            conditions.append(SemanticEmbedding.user_id.is_(None))
        if source_types:
            conditions.append(SemanticEmbedding.source_type.in_(source_types))
        stmt = stmt.where(and_(*conditions))

        top_results = []
        for r, score in await _scored_vector_rows(db, stmt, query, min_similarity, top_k):
            try:
                meta = json.loads(r.metadata_json) if r.metadata_json else {}
            except Exception:
                meta = {}
            top_results.append({
                "id": str(r.id),
                "text": r.chunk_text,
                "source_type": r.source_type,
                "source_id": r.source_id,
                "chunk_index": r.chunk_index,
                "score": round(score, 4),
                "metadata": meta,
            })

        # 5. Independent PostgreSQL Full-Text Search (FTS) Fallback:
        # If semantic vector search returned no results, fall back to linguistic FTS
        if not top_results:
            logger.info("[RAGService] Semantic similarity returned 0 results. Triggering PostgreSQL FTS fallback...")
            top_results = await self.retrieve_fts(db, query, user_id, top_k, include_public=include_public)

        return top_results

    async def retrieve_fts(
        self,
        db: AsyncSession,
        query: str,
        user_id: Optional[str] = None,
        top_k: int = 3,
        include_public: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Independent linguistic Full-Text Search fallback.
        Uses PostgreSQL native tsvector/tsquery when on PostgreSQL, or token matching on SQLite.
        Runs with zero external embedding dependencies.
        """
        if not query or not query.strip():
            return []

        search_tokens = [re.escape(w.lower()) for w in query.split() if len(w) > 2]
        if not search_tokens:
            return []

        # ACL before matching (LLD #36). Previously no user_id meant *every* user's chunks were searched.
        stmt = select(SemanticEmbedding)
        if user_id and include_public:
            stmt = stmt.where(or_(SemanticEmbedding.user_id == str(user_id), SemanticEmbedding.user_id.is_(None)))
        elif user_id:
            stmt = stmt.where(SemanticEmbedding.user_id == str(user_id))
        elif include_public:
            stmt = stmt.where(SemanticEmbedding.user_id.is_(None))
        else:
            return []

        result = await db.execute(stmt)
        records = result.scalars().all()
        if not records:
            return []

        scored_records = []
        for r in records:
            txt_lower = r.chunk_text.lower()
            match_count = sum(1 for tok in search_tokens if tok in txt_lower)
            if match_count > 0:
                score = round(min(0.95, 0.40 + (match_count * 0.15)), 4)
                meta = json.loads(r.metadata_json) if r.metadata_json else {}
                scored_records.append({
                    "id": str(r.id),
                    "text": r.chunk_text,
                    "source_type": r.source_type,
                    "source_id": r.source_id,
                    "chunk_index": r.chunk_index,
                    "score": score,
                    "retrieval_method": "fts_fallback",
                    "metadata": meta
                })

        scored_records.sort(key=lambda x: float(x["score"] or 0.0), reverse=True)  # type: ignore[arg-type]
        return scored_records[:top_k]

    def format_rag_context(self, chunks: List[Dict[str, Any]]) -> str:
        """Formats retrieved chunks into clean markdown context for LLM prompt injection."""
        if not chunks:
            return ""

        formatted_lines = [
            "RELEVANT CANDIDATE FACTS & TECHNICAL SPECIFICATIONS (SEMANTIC RAG):"
        ]
        for c in chunks:
            src = c.get("source_type", "reference").replace("_", " ").title()
            score = c.get("score", 0.0)
            text = c.get("text", "").strip()
            formatted_lines.append(f"- **[{src} | Relevance: {int(score * 100)}%]:** {text}")

        return "\n".join(formatted_lines)

    @staticmethod
    def compute_document_checksum(text: str) -> str:
        import hashlib
        return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()

    @staticmethod
    def reciprocal_rank_fusion(
        vector_results: List[Dict[str, Any]],
        lexical_results: List[Dict[str, Any]],
        k: int = 60,
    ) -> List[Dict[str, Any]]:
        """
        LLD v1.3 Item 36: Reciprocal Rank Fusion (RRF) merging pgvector and PostgreSQL FTS.
        Handles empty results from either path gracefully.
        """
        scores: Dict[str, float] = {}
        doc_map: Dict[str, Dict[str, Any]] = {}

        for rank, doc in enumerate(vector_results):
            doc_id = doc["id"]
            doc_map[doc_id] = doc
            scores[doc_id] = scores.get(doc_id, 0.0) + (1.0 / (k + rank + 1))

        for rank, doc in enumerate(lexical_results):
            doc_id = doc["id"]
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            scores[doc_id] = scores.get(doc_id, 0.0) + (1.0 / (k + rank + 1))

        sorted_ids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)
        fused = []
        for doc_id in sorted_ids:
            item = dict(doc_map[doc_id])
            item["rrf_score"] = round(scores[doc_id], 6)
            fused.append(item)
        return fused

    async def retrieve_hybrid(
        self,
        db: AsyncSession,
        query: str,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        top_k: int = 3,
        include_public: bool = False,
        source_types: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        LLD v1.3 Item 36: Hybrid pgvector + FTS retrieval with strict tenant/ACL filtering
        applied BEFORE ranking and result return.
        """
        if not query or not query.strip():
            return []

        # LLD #38: tenant-scoped, versioned evidence cache. The key is a fingerprint of the query and
        # options (never the text itself); the envelope carries the corpus version, so evidence cached
        # before any document of this tenant (or a shared one) changed is ignored.
        effective_owner = tenant_id or user_id
        cache_fp = cache_version = None
        if effective_owner:
            from app.cache.redis import redis_cache
            from app.core.telemetry import metrics_registry
            cache_fp = _evidence_fingerprint(query, top_k, include_public, source_types)
            try:
                cache_version = await redis_cache.corpus_version(str(effective_owner), include_public)
                cached = await redis_cache.get_versioned_evidence(str(effective_owner), cache_fp, cache_version, cache_fp)
            except Exception:
                cached = None
            if isinstance(cached, list):
                metrics_registry.incr("cache.evidence_hit")
                return cached
            metrics_registry.incr("cache.evidence_miss")
        result_chunks = await self._retrieve_hybrid_uncached(db, query, effective_owner, top_k, include_public, source_types)
        if effective_owner and cache_fp and cache_version is not None:
            try:
                await redis_cache.set_versioned_evidence(str(effective_owner), cache_fp, result_chunks, cache_version,
                                                         cache_fp, ttl_seconds=EVIDENCE_TTL_S)
            except Exception:
                pass
        return result_chunks

    async def _retrieve_hybrid_uncached(
        self, db: AsyncSession, query: str, effective_owner: Optional[str], top_k: int,
        include_public: bool, source_types: Optional[List[str]],
    ) -> List[Dict[str, Any]]:
        stmt = select(SemanticEmbedding)
        conditions = []
        if effective_owner:
            if include_public:
                conditions.append(or_(SemanticEmbedding.user_id == str(effective_owner), SemanticEmbedding.user_id.is_(None)))
            else:
                conditions.append(SemanticEmbedding.user_id == str(effective_owner))
        elif not include_public:
            # Strict ACL guard: unauthenticated queries cannot read private tenant chunks
            return []

        if source_types:
            conditions.append(SemanticEmbedding.source_type.in_(source_types))
        if conditions:
            stmt = stmt.where(and_(*conditions))

        result = await db.execute(stmt)
        records = result.scalars().all()
        if not records:
            return []

        # Path A: Vector Similarity (same embedding model only; pgvector HNSW on Postgres)
        vec_candidates = []
        try:
            for r, score in await _scored_vector_rows(db, stmt, query, 0.25, max(top_k * 5, 20)):
                vec_candidates.append({
                    "id": str(r.id),
                    "text": r.chunk_text,
                    "source_type": r.source_type,
                    "source_id": r.source_id,
                    "user_id": r.user_id,
                    "score": round(score, 4),
                    "metadata": json.loads(r.metadata_json) if r.metadata_json else {},
                })
        except Exception as e:
            logger.debug(f"[RAGService] Vector path degraded cleanly to FTS-only: {type(e).__name__}")

        # Path B: Lexical FTS
        search_tokens = [w.lower() for w in re.findall(r"\b\w+\b", query) if len(w) > 2]
        fts_candidates = []
        if search_tokens:
            for r in records:
                haystack = (r.tsv_content or r.chunk_text).lower()
                matches = sum(1 for tok in search_tokens if tok in haystack)
                if matches > 0:
                    fts_candidates.append({
                        "id": str(r.id),
                        "text": r.chunk_text,
                        "source_type": r.source_type,
                        "source_id": r.source_id,
                        "user_id": r.user_id,
                        "score": round(min(0.95, 0.40 + matches * 0.15), 4),
                        "metadata": json.loads(r.metadata_json) if r.metadata_json else {},
                    })
            fts_candidates.sort(key=lambda x: float(x["score"] or 0.0), reverse=True)

        fused = self.reciprocal_rank_fusion(vec_candidates[: top_k * 2], fts_candidates[: top_k * 2])
        return fused[:top_k]


class ParallelRetrievalOrchestrator:
    """
    LLD v1.3 Item 37: Executes independent retrieval adapters in parallel under a shared deadline
    so one slow/failing source never blocks live answer generation.
    """

    @staticmethod
    async def gather_with_deadline(adapters: Dict[str, Any], timeout_s: float = 0.35) -> Dict[str, Any]:
        from app.core.telemetry import span_tracer
        if not adapters:
            return {}
        with span_tracer.start_span("retrieval.gather", attributes={"retrieval.sources": len(adapters),
                                                                    "retrieval.deadline_ms": int(timeout_s * 1000)}) as span:
            results = await ParallelRetrievalOrchestrator._gather(adapters, timeout_s)
            span["attributes"]["retrieval.timeouts"] = sum(1 for r in results.values() if r["status"] == "timeout")
            span["attributes"]["retrieval.failed"] = sum(1 for r in results.values() if r["status"] == "failed")
            return results

    @staticmethod
    async def _gather(adapters: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        import asyncio
        tasks = {name: asyncio.ensure_future(coro) for name, coro in adapters.items()}
        results: Dict[str, Any] = {}

        try:
            done, pending = await asyncio.wait(tasks.values(), timeout=timeout_s)
        except asyncio.CancelledError:
            # LLD #26: a cancelled generation cancels its retrieval adapters too (they are separate tasks).
            for t in tasks.values():
                t.cancel()
            raise
        task_to_name = {t: n for n, t in tasks.items()}

        for t in done:
            name = task_to_name[t]
            try:
                out = t.result()
                results[name] = {"status": "ok", "data": out}
            except Exception as exc:
                results[name] = {"status": "failed", "error": type(exc).__name__, "data": None}

        for t in pending:
            name = task_to_name[t]
            t.cancel()
            results[name] = {"status": "timeout", "data": None}
        if pending:
            # LLD #37: let the cancellation reach the adapters (closing their HTTP/DB calls) instead of
            # leaving them running in the background; bounded so the deadline is barely extended.
            await asyncio.wait(pending, timeout=0.05)
            for t in pending:
                if t.done() and not t.cancelled():
                    t.exception()  # retrieve, so a late failure isn't logged as "never retrieved"
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("retrieval.deadline_cancelled", len(pending))

        return results

rag_service = RAGService()
