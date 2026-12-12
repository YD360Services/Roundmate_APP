import json
import logging
import time
import uuid
import re
from contextlib import contextmanager
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
import sqlalchemy as sa
from sqlalchemy import select, and_, or_, text as sql_text
from sqlalchemy.orm import defer
from sqlalchemy.types import UserDefinedType

from app.db.models import SemanticEmbedding
from app.services.embedding_service import embedding_service, cosine_similarity, DEFAULT_EMBEDDING_DIM

logger = logging.getLogger("roundmate.rag_service")


@contextmanager
def _timed(name: str, **attrs: Any):
    """One span + one `<name>_ms` histogram per retrieval step. Attributes are counts and flags, never text."""
    from app.core.telemetry import metrics_registry, span_tracer
    t0 = time.perf_counter()
    with span_tracer.start_span(name, attributes=attrs) as span:
        try:
            yield span
        finally:
            metrics_registry.observe(f"{name}_ms", (time.perf_counter() - t0) * 1000.0)


class _PgVector(UserDefinedType):
    """Minimal pgvector type for expressions (column created by migration 0006)."""
    cache_ok = True

    def get_col_spec(self, **kw) -> str:
        return f"vector({DEFAULT_EMBEDDING_DIM})"


EVIDENCE_TTL_S = 300


def _evidence_fingerprint(query: str, top_k: int, include_public: bool, source_types: Optional[List[str]]) -> str:
    import hashlib
    from app.core.config import settings
    from app.services.query_normalization import cache_key_text
    norm = cache_key_text(query)
    # The ranking settings are part of the key: changing the reranker must not serve evidence ranked the old way.
    ranking = [getattr(settings, "RAG_RERANKER", "none"), getattr(settings, "RAG_RERANK_MIN_RELATIVE", 0.0)]
    raw = json.dumps([norm, top_k, include_public, sorted(source_types or []), ranking], separators=(",", ":"))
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
    with _timed("rag.embed_query") as span:
        query_vector, model = await embedding_service.get_embedding_with_model(query)
        span["attributes"]["rag.embedding_model"] = model
    stmt = stmt.where(SemanticEmbedding.embedding_model == model)

    with _timed("rag.vector_search") as span:
        if _dialect_name(db) == "postgresql":
            try:
                async with db.begin_nested():
                    rows = (await db.execute(pgvector_search_stmt(
                        stmt.options(defer(SemanticEmbedding.embedding_json)), query_vector, limit))).all()
                hits = [(rec, 1.0 - float(dist)) for rec, dist in rows if 1.0 - float(dist) >= min_score]
                span["attributes"].update({"rag.method": "pgvector", "rag.hits": len(hits)})
                return hits
            except Exception as e:
                logger.warning(f"[RAGService] pgvector search unavailable ({type(e).__name__}); using in-process cosine")
        span["attributes"]["rag.method"] = "python_cosine"
        return _python_cosine(await _all_records(db, stmt), query_vector, min_score, limit)


async def _all_records(db: AsyncSession, stmt):
    return (await db.execute(stmt)).scalars().all()


def _python_cosine(records, query_vector: List[float], min_score: float, limit: int):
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



_FTS_CONFIG = "english"
_TERM_RE = re.compile(r"[a-z0-9]+")


def _query_terms(query: str) -> List[str]:
    """Distinct lowercase words of 3+ characters (the same rule the Python matcher always used)."""
    seen: List[str] = []
    for w in _TERM_RE.findall((query or "").lower()):
        if len(w) > 2 and w not in seen:
            seen.append(w)
    return seen[:32]


def _python_match_score(text: str, terms: List[str]) -> float:
    haystack = (text or "").lower()
    matches = sum(1 for t in terms if t in haystack)
    return round(min(0.95, 0.40 + matches * 0.15), 4) if matches else 0.0


async def _lexical_rows(db: AsyncSession, stmt, query: str, limit: int):
    """Keyword search, best-first: [(record, score)].

    Postgres: the generated `tsv` column (migration 0016) with its GIN index. Words are OR-ed, so a long spoken
    question still matches chunks that share only some of its terms, and ts_rank_cd ranks by how many terms
    appear and how close together. Embedding JSON is never loaded.
    Elsewhere (SQLite tests, or Postgres before 0016): the old Python substring matcher."""
    terms = _query_terms(query)
    if not terms:
        return []
    with _timed("rag.fts_search", **{"rag.terms": len(terms)}) as span:
        rows = await _lexical_rows_inner(db, stmt, terms, limit)
        span["attributes"]["rag.hits"] = len(rows)
        return rows


async def _lexical_rows_inner(db: AsyncSession, stmt, terms: List[str], limit: int):
    if _dialect_name(db) == "postgresql":
        try:
            tsv: Any = sa.literal_column("semantic_embeddings.tsv")
            tsq = sa.func.to_tsquery(_FTS_CONFIG, sa.bindparam("fts_q", " | ".join(terms), type_=sa.String))
            rank = sa.func.ts_rank_cd(tsv, tsq)
            pg_stmt = (stmt.options(defer(SemanticEmbedding.embedding_json))
                       .add_columns(rank.label("rank"))
                       .where(tsv.op("@@")(tsq))
                       .order_by(rank.desc())
                       .limit(limit))
            async with db.begin_nested():
                rows = (await db.execute(pg_stmt)).all()
            # ts_rank_cd is unbounded; map it to 0..1 for display. Fusion only uses the order.
            return [(rec, round(float(r) / (1.0 + float(r)), 4)) for rec, r in rows]
        except Exception as e:
            logger.warning(f"[RAGService] Postgres FTS unavailable ({type(e).__name__}); using the Python matcher")
    records = (await db.execute(stmt)).scalars().all()
    scored = [(r, _python_match_score(r.tsv_content or r.chunk_text, terms)) for r in records]
    scored = [x for x in scored if x[1] > 0]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]


def _collapse_near_dups(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The same passage stored under two documents (re-uploads) is returned once, the better-ranked copy."""
    from app.core.telemetry import metrics_registry
    from app.services.near_duplicates import collapse
    kept = collapse(hits)
    if len(kept) < len(hits):
        metrics_registry.incr("rag.near_duplicate_dropped", len(hits) - len(kept))
    return kept


def _searchable():
    """Parent rows (whole sections kept for context) are never search results. NULL = row from before R3."""
    return or_(SemanticEmbedding.chunk_level.is_(None), SemanticEmbedding.chunk_level != "parent")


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
        metadata: Optional[Dict[str, Any]] = None,
        pages: Optional[List[str]] = None,
    ) -> int:
        """Chunks, embeds, and stores semantic embeddings in the database.
        `pages` (PDF text per page) adds page_start/page_end to each chunk's metadata for citations."""
        from app.core.config import settings
        from app.services import chunking

        chunker = getattr(settings, "RAG_CHUNKER", "structured") or "structured"
        pieces: List[Tuple[str, Optional[str], Optional[int], str]]
        parents: List[Tuple[str, str]]
        if chunker == "structured":
            doc = chunking.chunk_document(text)
            pieces = [(c.text, c.section_path, c.parent_index, c.content_hash) for c in doc.chunks]
            parents = doc.parents
        else:
            pieces = [(c, None, None, chunking.content_hash(c)) for c in self.chunk_text(text)]
            parents = []
        if not pieces:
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
                await db.flush()
            except Exception as e:
                logger.debug(f"[RAGService] Cleanup prior embeddings skipped: {e}")

        # Dedupe within this document only. Copies in the owner's OTHER documents are kept: each document owns
        # its chunks, so deleting one copy never removes the other's content (R8). Retrieval returns one copy
        # of near-identical chunks (_collapse_near_dups).
        seen_hashes: set = set()
        unique = []
        for pc in pieces:
            if pc[3] in seen_hashes:
                continue
            seen_hashes.add(pc[3])
            unique.append(pc)
        skipped = len(pieces) - len(unique)
        pieces = unique

        # Parent rows: one per section piece that has more than one child. They hold context, not vectors.
        meta = dict(metadata or {})
        meta["chunker"] = chunking.chunker_version(chunker)
        meta_str = json.dumps(meta)
        uid = str(user_id) if user_id else None
        sid = str(source_id) if source_id else None
        child_count: Dict[int, int] = {}
        for *_, p_idx, _h in pieces:
            if p_idx is not None:
                child_count[p_idx] = child_count.get(p_idx, 0) + 1
        parent_ids: Dict[int, uuid.UUID] = {}
        for p_idx, n in child_count.items():
            if n < 2:
                continue
            p_path, ptext = parents[p_idx]
            parent_ids[p_idx] = uuid.uuid4()
            db.add(SemanticEmbedding(
                id=parent_ids[p_idx], user_id=uid, source_type=source_type, source_id=sid, chunk_index=-1 - p_idx,
                chunk_text=ptext, tsv_content=None, embedding_json="[]", embedding_model=None, metadata_json=meta_str,
                chunk_level="parent", section_path=p_path or None, content_hash=chunking.content_hash(ptext),
            ))

        locator = chunking.PageLocator(pages) if pages else None

        def _chunk_meta(chunk_text: str) -> str:
            if locator is None:
                return meta_str
            span = locator.locate(re.sub(r"^\[[^\]\n]*\]\s*", "", chunk_text))   # body only, not the heading path
            if span is None:
                return meta_str
            return json.dumps({**meta, "page_start": span[0], "page_end": span[1]})

        # Batch embed all chunks
        embeddings, embed_model = await embedding_service.get_batch_embeddings_with_model([pc[0] for pc in pieces])
        to_mirror = []

        count = 0
        for i, ((chunk, path, p_idx, h), emb) in enumerate(zip(pieces, embeddings)):
            precomputed_tokens = " ".join([w.lower() for w in re.findall(r'\b\w+\b', chunk) if len(w) > 2])
            emb_record = SemanticEmbedding(
                id=uuid.uuid4(),
                user_id=uid,
                source_type=source_type,
                source_id=sid,
                chunk_index=i,
                chunk_text=chunk,
                tsv_content=precomputed_tokens,
                embedding_json=json.dumps(emb),
                embedding_model=embed_model,
                metadata_json=_chunk_meta(chunk),
                chunk_level="child" if chunker == "structured" else None,
                parent_id=parent_ids.get(p_idx) if p_idx is not None else None,
                section_path=path or None,
                content_hash=h,
            )
            db.add(emb_record)
            to_mirror.append((emb_record.id, emb))
            count += 1
        if skipped:
            logger.info(f"[RAGService] {source_type} id={source_id}: skipped {skipped} duplicate chunks")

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
        conditions.append(_searchable())
        stmt = stmt.where(and_(*conditions))

        top_results = []
        # Twice as many as needed, so near-copies (re-uploads) can be collapsed and still fill top_k.
        for r, score in await _scored_vector_rows(db, stmt, query, min_similarity, top_k * 2):
            try:
                meta = json.loads(r.metadata_json) if r.metadata_json else {}
            except Exception:
                meta = {}
            top_results.append({
                "id": str(r.id),
                "text": r.chunk_text,
                "source_type": r.source_type,
                "source_id": r.source_id,
                "section_path": r.section_path,
                "parent_id": str(r.parent_id) if r.parent_id else None,
                "chunk_index": r.chunk_index,
                "score": round(score, 4),
                "metadata": meta,
            })

        # 5. Independent PostgreSQL Full-Text Search (FTS) Fallback:
        # If semantic vector search returned no results, fall back to linguistic FTS
        if not top_results:
            logger.info("[RAGService] Semantic similarity returned 0 results. Triggering PostgreSQL FTS fallback...")
            top_results = await self.retrieve_fts(db, query, user_id, top_k, include_public=include_public)

        return _collapse_near_dups(top_results)[:top_k]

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
        stmt = stmt.where(_searchable())

        scored_records = []
        for r, score in await _lexical_rows(db, stmt, query, top_k * 2):
            scored_records.append({
                "id": str(r.id),
                "text": r.chunk_text,
                "source_type": r.source_type,
                "source_id": r.source_id,
                "section_path": r.section_path,
                "parent_id": str(r.parent_id) if r.parent_id else None,
                "chunk_index": r.chunk_index,
                "score": score,
                "retrieval_method": "fts_fallback",
                "metadata": json.loads(r.metadata_json) if r.metadata_json else {},
            })
        return _collapse_near_dups(scored_records)[:top_k]

    async def fetch_parents(self, db: AsyncSession, hits: List[Dict[str, Any]],
                            user_id: Optional[str] = None, include_public: bool = False) -> Dict[str, str]:
        """parent_id -> whole-section text for the given hits (small-to-big context). Same ACL as retrieval."""
        ids = []
        for h in hits:
            try:
                if h.get("parent_id"):
                    ids.append(uuid.UUID(str(h["parent_id"])))
            except ValueError:
                continue
        if not ids or (not user_id and not include_public):
            return {}
        if user_id and include_public:
            owner = or_(SemanticEmbedding.user_id == str(user_id), SemanticEmbedding.user_id.is_(None))
        elif user_id:
            owner = SemanticEmbedding.user_id == str(user_id)
        else:
            owner = SemanticEmbedding.user_id.is_(None)
        rows = (await db.execute(
            select(SemanticEmbedding.id, SemanticEmbedding.chunk_text)
            .where(SemanticEmbedding.id.in_(set(ids)), SemanticEmbedding.chunk_level == "parent", owner)
        )).all()
        return {str(i): t for i, t in rows}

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
            else:
                doc_map[doc_id] = {**doc, **doc_map[doc_id]}   # keep the vector fields, add the keyword ones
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
        from app.services.query_normalization import expand_abbreviations, normalize_query
        query = normalize_query(query)
        if not query:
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
        result_chunks = await self._retrieve_hybrid_uncached(db, expand_abbreviations(query), effective_owner, top_k,
                                                             include_public, source_types)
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
        conditions.append(_searchable())
        stmt = stmt.where(and_(*conditions))

        # Path A: Vector Similarity (same embedding model only; pgvector HNSW on Postgres)
        vec_candidates = []
        try:
            for r, score in await _scored_vector_rows(db, stmt, query, 0.25, max(top_k * 5, 20)):
                vec_candidates.append({
                    "id": str(r.id),
                    "text": r.chunk_text,
                    "source_type": r.source_type,
                    "source_id": r.source_id,
                    "section_path": r.section_path,
                    "parent_id": str(r.parent_id) if r.parent_id else None,
                    "user_id": r.user_id,
                    "score": round(score, 4),
                    "vector_score": round(score, 4),
                    "metadata": json.loads(r.metadata_json) if r.metadata_json else {},
                })
        except Exception as e:
            logger.debug(f"[RAGService] Vector path degraded cleanly to FTS-only: {type(e).__name__}")

        # Path B: keyword search (Postgres FTS with GIN index; Python matcher on SQLite)
        fts_candidates = []
        try:
            for r, score in await _lexical_rows(db, stmt, query, max(top_k * 5, 20)):
                fts_candidates.append({
                    "id": str(r.id),
                    "text": r.chunk_text,
                    "source_type": r.source_type,
                    "source_id": r.source_id,
                    "section_path": r.section_path,
                    "parent_id": str(r.parent_id) if r.parent_id else None,
                    "user_id": r.user_id,
                    "score": score,
                    "keyword_score": score,
                    "metadata": json.loads(r.metadata_json) if r.metadata_json else {},
                })
        except Exception as e:
            logger.debug(f"[RAGService] Keyword path skipped ({type(e).__name__})")

        from app.core.config import settings
        method = (getattr(settings, "RAG_RERANKER", "none") or "none").lower()
        if method in ("fusion", "cross-encoder"):
            n = max(top_k, int(getattr(settings, "RAG_RERANK_CANDIDATES", 20) or 20))
            with _timed("rag.fuse", **{"rag.vector_hits": len(vec_candidates), "rag.fts_hits": len(fts_candidates)}):
                pool = _collapse_near_dups(self.reciprocal_rank_fusion(vec_candidates[:n], fts_candidates[:n])[:n])
            from app.services.reranking import rerank
            with _timed("rag.rerank", **{"rag.reranker": method, "rag.candidates": len(pool)}):
                return await rerank(query, pool, top_k, method,
                                    float(getattr(settings, "RAG_RERANK_MIN_RELATIVE", 0.0) or 0.0),
                                    getattr(settings, "RAG_RERANK_MODEL_DIR", "") or "")

        with _timed("rag.fuse", **{"rag.vector_hits": len(vec_candidates), "rag.fts_hits": len(fts_candidates)}):
            fused = _collapse_near_dups(self.reciprocal_rank_fusion(vec_candidates[: top_k * 2],
                                                                    fts_candidates[: top_k * 2]))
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
