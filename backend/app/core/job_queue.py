"""
LLD v1.3 Items 47, 48 & 49: Valkey/ARQ-Compatible Background Job Queue & Privacy Deletion.
- Never enqueues live audio, interim transcripts, or answer deltas.
- Enforces idempotency_key deduplication, bounded retries, dead-lettering, and replay.
- Isolates queue workload from live session keys.
"""
import asyncio
import json
import logging
import uuid
import time
from typing import Dict, Any, Callable, Awaitable, Optional, List
from dataclasses import dataclass, field

logger = logging.getLogger("roundmate.job_queue")

FORBIDDEN_LIVE_JOB_TYPES = {"live_audio", "interim_transcript", "answer_delta", "audio_frame"}


@dataclass
class Job:
    id: str
    job_type: str
    payload: Dict[str, Any]
    idempotency_key: Optional[str] = None
    correlation_id: Optional[str] = None
    tenant_id: Optional[str] = None
    status: str = "PENDING"  # PENDING, PROCESSING, COMPLETED, FAILED, DEAD_LETTER
    retry_count: int = 0
    max_retries: int = 3
    created_at: float = field(default_factory=time.time)
    error: Optional[str] = None


class JobQueueManager:
    """
    Render Background Worker & ARQ-compatible job manager backed by Valkey or in-memory pool.
    """
    def __init__(self, num_workers: int = 2):
        self._queue: asyncio.Queue = asyncio.Queue()
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Awaitable[Any]]] = {}
        self._workers: List[asyncio.Task] = []
        self._num_workers = num_workers
        self._is_running = False
        self._failed_jobs: Dict[str, Job] = {}
        self._seen_idempotency: Dict[str, str] = {}

    def register_handler(self, job_type: str, handler: Callable[[Dict[str, Any]], Awaitable[Any]]):
        self._handlers[job_type] = handler
        logger.debug(f"[JobQueue] Registered handler for job_type: '{job_type}'")

    async def enqueue(
        self,
        job_type: str,
        payload: Dict[str, Any],
        max_retries: int = 3,
        idempotency_key: Optional[str] = None,
        correlation_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> str:
        if job_type in FORBIDDEN_LIVE_JOB_TYPES:
            raise ValueError(f"Forbidden live-path job type '{job_type}' cannot be enqueued to background workers.")

        if idempotency_key and idempotency_key in self._seen_idempotency:
            return self._seen_idempotency[idempotency_key]

        job_id = str(uuid.uuid4())
        if idempotency_key:
            self._seen_idempotency[idempotency_key] = job_id

        job = Job(
            id=job_id,
            job_type=job_type,
            payload=payload,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id or str(uuid.uuid4()),
            tenant_id=tenant_id,
            max_retries=max_retries,
        )

        # Persist to Valkey broker list if Redis/Valkey is active
        from app.cache.redis import redis_cache
        pushed_to_redis = False
        if redis_cache._redis_available and redis_cache._client:
            try:
                await redis_cache._client.rpush("rm:arq:jobs", json.dumps({
                    "id": job.id,
                    "job_type": job.job_type,
                    "payload": job.payload,
                    "idempotency_key": job.idempotency_key,
                    "correlation_id": job.correlation_id,
                    "tenant_id": job.tenant_id,
                    "max_retries": job.max_retries,
                }))
                pushed_to_redis = True
            except Exception as e:
                logger.debug(f"[JobQueue] Valkey push fallback to local queue: {e}")

        if not pushed_to_redis:
            await self._queue.put(job)
        return job_id

    async def process_single_job(self, job: Job) -> bool:
        handler = self._handlers.get(job.job_type)
        if not handler:
            job.status = "DEAD_LETTER"
            job.error = f"No handler registered for '{job.job_type}'"
            self._failed_jobs[job.id] = job
            return False

        job.status = "PROCESSING"
        try:
            await handler(job.payload)
            job.status = "COMPLETED"
            return True
        except Exception as exc:
            job.retry_count += 1
            job.error = str(exc)
            if job.retry_count <= job.max_retries:
                job.status = "PENDING"
                await self._queue.put(job)
            else:
                job.status = "DEAD_LETTER"
                self._failed_jobs[job.id] = job
            return False

    async def replay_failed_job(self, job_id: str) -> bool:
        job = self._failed_jobs.pop(job_id, None)
        if not job:
            return False
        job.retry_count = 0
        job.status = "PENDING"
        job.error = None
        await self._queue.put(job)
        return True

    async def start_workers(self):
        if self._is_running:
            return
        self._is_running = True
        for i in range(self._num_workers):
            self._workers.append(asyncio.create_task(self._worker_loop(f"worker-{i+1}")))

    async def stop_workers(self):
        self._is_running = False
        for task in self._workers:
            task.cancel()
        self._workers.clear()

    async def _worker_loop(self, worker_name: str):
        from app.cache.redis import redis_cache
        while self._is_running:
            try:
                # 1. Drain Redis/Valkey list atomically via processing lease when connected
                if redis_cache._redis_available and redis_cache._client:
                    try:
                        raw = await redis_cache._client.lmove("rm:arq:jobs", "rm:arq:processing", "LEFT", "RIGHT")
                    except Exception:
                        raw = await redis_cache._client.lpop("rm:arq:jobs")
                    if raw:
                        data = json.loads(raw)
                        job = Job(
                            id=data["id"],
                            job_type=data["job_type"],
                            payload=data.get("payload", {}),
                            idempotency_key=data.get("idempotency_key"),
                            correlation_id=data.get("correlation_id"),
                            tenant_id=data.get("tenant_id"),
                            max_retries=data.get("max_retries", 3),
                        )
                        try:
                            await self.process_single_job(job)
                        finally:
                            try:
                                await redis_cache._client.lrem("rm:arq:processing", 1, raw)
                            except Exception:
                                pass
                        continue

                # 2. Drain in-memory queue (with short timeout so Redis is polled)
                try:
                    local_job: Job = await asyncio.wait_for(self._queue.get(), timeout=0.5)
                    await self.process_single_job(local_job)
                    self._queue.task_done()
                except asyncio.TimeoutError:
                    continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"[JobQueue:{worker_name}] Loop error: {exc}")


async def execute_privacy_deletion(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    LLD v1.3 Item 49: Idempotent cascading privacy deletion across derived stores
    (object storage, vector chunks, caches, and DB records).
    """
    from app.services.object_storage import object_storage
    from app.cache.redis import redis_cache

    tenant_id = payload.get("tenant_id")
    user_id = payload.get("user_id")
    storage_key = payload.get("storage_key")
    session_id = payload.get("session_id")

    deleted_stores = []
    if storage_key:
        await object_storage.delete_object(storage_key)
        deleted_stores.append("object_storage")

    if session_id:
        await redis_cache.delete_cached_item(f"session:{session_id}")
        await redis_cache.delete_cached_item(f"transcript:{session_id}")
        await redis_cache.delete_cached_item(f"rm:session:{session_id}:conv_state")
        deleted_stores.append("valkey_session_cache")

    if user_id or tenant_id:
        try:
            from app.db import database
            from app.db.models import (
                SemanticEmbedding,
                SourceProvenance,
                Session as SessionModel,
                TranscriptBlock,
                TranscriptSegment,
                QuestionAnswer,
                ConversationTurn,
                AnswerGeneration,
                Resume,
                KnowledgeDocument,
                JobDescription,
                MockInterview,
                CandidateProfile,
                CandidateProject,
            )
            from sqlalchemy import delete, select
            import uuid as _uuid

            if database.SessionLocal is not None:
                async with database.SessionLocal() as db:
                    if user_id:
                        await db.execute(delete(SemanticEmbedding).where(SemanticEmbedding.user_id == str(user_id)))
                        await db.execute(delete(CandidateProject).where(CandidateProject.user_id == str(user_id)))
                        await db.execute(delete(CandidateProfile).where(CandidateProfile.user_id == str(user_id)))
                        try:
                            uid_uuid = _uuid.UUID(str(user_id))
                            await db.execute(delete(Resume).where(Resume.user_id == uid_uuid))
                            await db.execute(delete(KnowledgeDocument).where(KnowledgeDocument.user_id == uid_uuid))
                            await db.execute(delete(JobDescription).where(JobDescription.user_id == uid_uuid))
                            await db.execute(delete(MockInterview).where(MockInterview.user_id == uid_uuid))
                            sess_rows = await db.execute(select(SessionModel.id).where(SessionModel.user_id == uid_uuid))
                            sess_ids = [r[0] for r in sess_rows.all()]
                            if sess_ids:
                                sid_strs = [str(s) for s in sess_ids]
                                await db.execute(delete(TranscriptBlock).where(TranscriptBlock.session_id.in_(sess_ids)))
                                await db.execute(delete(QuestionAnswer).where(QuestionAnswer.session_id.in_(sess_ids)))
                                await db.execute(delete(TranscriptSegment).where(TranscriptSegment.session_id.in_(sid_strs)))
                                await db.execute(delete(ConversationTurn).where(ConversationTurn.session_id.in_(sid_strs)))
                                await db.execute(delete(AnswerGeneration).where(AnswerGeneration.session_id.in_(sid_strs)))
                                await db.execute(delete(SessionModel).where(SessionModel.id.in_(sess_ids)))
                        except ValueError:
                            pass
                    if tenant_id:
                        await db.execute(delete(SourceProvenance).where(SourceProvenance.tenant_id == str(tenant_id)))
                    await db.commit()
                    deleted_stores.append("postgres_all_user_data")
        except Exception as e:
            logger.error(f"[PrivacyDeletion] DB cleanup failed: {e}")
            return {"status": "partial_error", "stores": deleted_stores, "error": str(e)}

    return {"status": "deleted", "stores": deleted_stores}


async def execute_document_ingestion(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Indexes uploaded knowledge/resume documents into semantic RAG chunks."""
    from app.db import database
    from app.services.rag_service import rag_service
    if database.SessionLocal is None:
        return {"status": "skipped", "reason": "no_db"}
    async with database.SessionLocal() as db:
        count = await rag_service.index_document(
            db=db,
            user_id=payload.get("user_id"),
            source_type=payload.get("source_type", "knowledge"),
            source_id=payload.get("source_id", str(uuid.uuid4())),
            text=payload.get("content", ""),
        )
        await db.commit()
    return {"status": "indexed", "chunks": count}


async def execute_session_summary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Generates and persists an end-of-session interview summary."""
    from app.db import database
    from app.db.repositories import SessionRepository
    from app.api.sessions import generate_session_summary_if_needed
    sid = payload.get("session_id")
    if not sid or database.SessionLocal is None:
        return {"status": "skipped"}
    async with database.SessionLocal() as db:
        repo = SessionRepository(db)
        summary = await generate_session_summary_if_needed(uuid.UUID(str(sid)), db, repo)
    return {"status": "completed", "has_summary": bool(summary)}


async def execute_candidate_profile_refresh(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Refreshes candidate profile/memories in PostgreSQL when consent is granted."""
    user_id = payload.get("user_id")
    if not user_id:
        return {"status": "skipped"}
    from app.cache.redis import redis_cache
    raw_consent = await redis_cache.get_cached_item(f"rm:privacy:consent:{user_id}")
    if not raw_consent or not json.loads(raw_consent).get("opt_in_consent", False):
        return {"status": "skipped", "reason": "no_consent"}
    from app.db import database
    from app.db.models import CandidateProfile
    from sqlalchemy import select
    from datetime import datetime
    if database.SessionLocal is not None:
        async with database.SessionLocal() as db:
            prof = (await db.execute(select(CandidateProfile).where(CandidateProfile.user_id == str(user_id)))).scalar_one_or_none()
            if prof:
                prof.profile_version = (prof.profile_version or 1) + 1
                prof.updated_at = datetime.utcnow()
            else:
                db.add(CandidateProfile(user_id=str(user_id), verification_status="consented", updated_at=datetime.utcnow()))
            await db.commit()
    return {"status": "refreshed", "user_id": str(user_id)}


async def execute_usage_reconciliation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Computes aggregated token usage & enforces 90-day retention on ended sessions."""
    from app.db import database
    from app.db.models import AITokenUsage, Session as SessionModel
    from sqlalchemy import delete, func, select
    from datetime import datetime, timedelta
    if database.SessionLocal is None:
        return {"status": "skipped"}
    purged = 0
    async with database.SessionLocal() as db:
        stmt = select(func.count(AITokenUsage.id), func.coalesce(func.sum(AITokenUsage.total_tokens), 0))
        if payload.get("user_id"):
            stmt = stmt.where(AITokenUsage.user_id == str(payload["user_id"]))
        row = (await db.execute(stmt)).first()
        retention_days = int(payload.get("retention_days", 90))
        if retention_days > 0:
            cutoff = datetime.utcnow() - timedelta(days=retention_days)
            del_res = await db.execute(
                delete(SessionModel).where(SessionModel.ended_at.isnot(None), SessionModel.ended_at < cutoff)
            )
            purged = int(getattr(del_res, "rowcount", 0) or 0)
            await db.commit()
    records, total_tokens = (int(row[0] or 0), int(row[1] or 0)) if row is not None else (0, 0)
    return {"status": "reconciled", "records": records, "total_tokens": total_tokens, "purged_sessions": purged}


job_queue = JobQueueManager()
job_queue.register_handler("privacy_deletion", execute_privacy_deletion)
job_queue.register_handler("document_ingestion", execute_document_ingestion)
job_queue.register_handler("session_summary", execute_session_summary)
job_queue.register_handler("candidate_profile_refresh", execute_candidate_profile_refresh)
job_queue.register_handler("usage_reconciliation", execute_usage_reconciliation)
