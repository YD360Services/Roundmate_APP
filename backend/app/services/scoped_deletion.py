"""
Scoped, cascading deletes (LLD #49).

Deleting one object removes that object and everything derived from it, and nothing else:

- a resume          -> its RAG chunks/embeddings (incl. the pgvector column, same row) and its cached text.
                       Resume-sourced candidate facts are rebuilt by the profile-refresh job the endpoint
                       enqueues, which drops them when no active resume is left.
- a knowledge doc   -> its RAG chunks/embeddings and its cached copy.
- a session         -> transcript blocks and Q/A (ORM cascade), the live-path rows keyed by the
                       session id string (segments, turns, question events/predictions, answer
                       generations), the session's Valkey keys; token-usage rows are kept for cost
                       accounting but unlinked from the session.

Account deletion (everything for a user) stays in the privacy_deletion job. Callers own the
transaction: these helpers flush, the request's get_db commits.
"""
import logging
import uuid
from typing import Dict, List

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("roundmate.scoped_deletion")


def session_cache_keys(session_id: str) -> List[str]:
    """Every nameable Valkey/cache key that holds per-session state."""
    from app.cache.keys import session_keys
    return session_keys(session_id)


async def drop_session_caches(session_ids: List[str]) -> None:
    """Remove all cached state of these sessions: the named keys, then anything else under their prefix."""
    from app.cache.redis import redis_cache
    await _drop_cache([key for sid in session_ids for key in session_cache_keys(sid)])
    await redis_cache.purge_sessions(list(session_ids))


async def drop_user_caches(user_id: str, resume_ids: List[str], document_ids: List[str], jd_ids: List[str]) -> None:
    """Remove cached copies of a user's documents and the per-account pointers and login entries."""
    from app.cache.keys import K
    await _drop_cache([
        *[K.resume_text(r) for r in resume_ids], *[f"resume:{r}" for r in resume_ids],
        *[f"knowledge:{d}" for d in document_ids], *[f"jd:{j}" for j in jd_ids],
        f"ctx:active_resume:{user_id}", f"jd:active:{user_id}",
        K.active_login(user_id), K.active_device(user_id), K.ws_count(user_id), *K.legacy_user_keys(user_id),
    ])


async def _delete_embeddings(db: AsyncSession, source_types: List[str], source_id: str) -> int:
    from app.db.models import SemanticEmbedding
    res = await db.execute(
        delete(SemanticEmbedding).where(
            SemanticEmbedding.source_type.in_(source_types), SemanticEmbedding.source_id == str(source_id)
        )
    )
    deleted = int(getattr(res, "rowcount", 0) or 0)
    if deleted:
        # LLD #38: the owner isn't known here, so bump the global epoch; no cached evidence survives.
        from app.services.rag_service import _bump_corpus
        await _bump_corpus(None)
    return deleted


async def _drop_cache(keys: List[str]) -> None:
    from app.cache.redis import redis_cache
    for key in keys:
        try:
            await redis_cache.delete_cached_item(key)
        except Exception as e:  # a cache miss/outage must not undo the durable delete
            logger.warning(f"[ScopedDelete] cache key cleanup failed ({type(e).__name__})")


async def delete_resume_cascade(db: AsyncSession, resume_id: uuid.UUID) -> Dict[str, int]:
    from app.db.models import Resume
    resume = await db.get(Resume, resume_id)
    if resume is None:
        return {}
    counts = {"embeddings": await _delete_embeddings(db, ["resume"], str(resume_id))}
    from app.services.object_storage import delete_document_objects
    counts["objects"] = await delete_document_objects(db, resume_id)
    await db.delete(resume)
    await db.flush()
    from app.cache.keys import K
    await _drop_cache([K.resume_text(resume_id), f"resume:{resume_id}"])
    counts["resumes"] = 1
    return counts


async def delete_knowledge_cascade(db: AsyncSession, document_id: uuid.UUID) -> Dict[str, int]:
    from app.db.models import KnowledgeDocument
    doc = await db.get(KnowledgeDocument, document_id)
    if doc is None:
        return {}
    counts = {"embeddings": await _delete_embeddings(db, ["knowledge", "knowledge_document"], str(document_id))}
    from app.services.object_storage import delete_document_objects
    counts["objects"] = await delete_document_objects(db, document_id)
    await db.delete(doc)
    await db.flush()
    await _drop_cache([f"knowledge:{document_id}"])
    counts["documents"] = 1
    return counts


async def delete_session_cascade(db: AsyncSession, session_id: uuid.UUID) -> Dict[str, int]:
    from app.db.models import (
        AITokenUsage, AnswerGeneration, ConversationTurn, QuestionEvent, QuestionPrediction,
        Session as SessionModel, TranscriptSegment,
    )
    sess = await db.get(SessionModel, session_id)
    if sess is None:
        return {}
    sid = str(session_id)
    counts: Dict[str, int] = {}
    for name, model in (
        ("transcript_segments", TranscriptSegment), ("conversation_turns", ConversationTurn),
        ("answer_generations", AnswerGeneration), ("question_events", QuestionEvent),
        ("question_predictions", QuestionPrediction),
    ):
        res = await db.execute(delete(model).where(model.session_id == sid))
        counts[name] = int(getattr(res, "rowcount", 0) or 0)
    counts["embeddings"] = await _delete_embeddings(db, ["session_qa"], sid)
    await db.execute(update(AITokenUsage).where(AITokenUsage.session_id == sid).values(session_id=None))
    await db.delete(sess)  # ORM cascade: transcript_blocks, question_answers
    await db.flush()
    await drop_session_caches([sid])
    counts["sessions"] = 1
    return counts
