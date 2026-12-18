"""
LLD v1.3 Items 47, 48 & 49: Valkey/ARQ-Compatible Background Job Queue & Privacy Deletion.
- Never enqueues live audio, interim transcripts, or answer deltas.
- Enforces idempotency_key deduplication, bounded retries, dead-lettering, and replay.
- Isolates queue workload from live session keys.
"""
import asyncio
import hashlib
import json
import logging
import uuid
import time
from typing import Dict, Any, Callable, Awaitable, Optional, List
from dataclasses import dataclass, field

logger = logging.getLogger("roundmate.job_queue")

FORBIDDEN_LIVE_JOB_TYPES = {"live_audio", "interim_transcript", "answer_delta", "audio_frame"}


DLQ_KEY = "rm:arq:dlq"
JOBS_KEY = "rm:arq:jobs"
PROCESSING_KEY = "rm:arq:processing"
LEASE_KEY = "rm:arq:lease"            # hash job_id -> lease start (epoch s) for jobs in PROCESSING_KEY
IDEMPOTENCY_PREFIX = "rm:arq:idem:"   # rm:arq:idem:{key} -> job_id, SET NX (LLD #48)
IDEMPOTENCY_TTL_S = 7 * 24 * 3600
DLQ_MAX_AGE_S = 30 * 24 * 3600
LEASE_TIMEOUT_S = 15 * 60             # a job in processing longer than this is presumed orphaned (LLD #47)
MAINTENANCE_INTERVAL_S = 5 * 60
_LOCAL_IDEMPOTENCY_MAX = 10_000



def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _request_trace_id() -> Optional[str]:
    """Trace id of the request enqueuing a job, so the job's span joins that trace (LLD #57)."""
    try:
        from app.core.telemetry import span_tracer
        from app.core.context import get_trace_id
        return span_tracer.current_trace_id() or get_trace_id() or None
    except Exception:
        return None


def _job_metric(name: str) -> None:
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr(name)
    except Exception:
        pass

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
        self._maintenance_task: Optional[asyncio.Task] = None
        self._last_retention_day: Optional[str] = None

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

        job_id = str(uuid.uuid4())
        if idempotency_key:
            existing = await self._claim_idempotency_key(idempotency_key, job_id)
            if existing is not None:
                return existing

        job = Job(
            id=job_id,
            job_type=job_type,
            payload=payload,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id or _request_trace_id() or str(uuid.uuid4()),
            tenant_id=tenant_id,
            max_retries=max_retries,
        )

        # Persist to Valkey broker list if Redis/Valkey is active
        from app.cache.redis import redis_cache
        pushed_to_redis = False
        if redis_cache._redis_available and redis_cache._client:
            try:
                await redis_cache._client.rpush(JOBS_KEY, json.dumps({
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

    async def _claim_idempotency_key(self, key: str, job_id: str) -> Optional[str]:
        """LLD #48: durable dedup. Valkey SET NX shares the key across workers and restarts; the
        in-process map is only the fallback when Valkey is down. Returns the earlier job id, or None
        if this call claimed the key."""
        from app.cache.redis import redis_cache
        if redis_cache._redis_available and redis_cache._client:
            try:
                rkey = IDEMPOTENCY_PREFIX + key
                if await redis_cache._client.set(rkey, job_id, ex=IDEMPOTENCY_TTL_S, nx=True):
                    return None
                prior = await redis_cache._client.get(rkey)
                return str(prior) if prior else job_id
            except Exception as e:
                logger.debug(f"[JobQueue] durable idempotency unavailable ({type(e).__name__}); using local map")
        if key in self._seen_idempotency:
            return self._seen_idempotency[key]
        if len(self._seen_idempotency) >= _LOCAL_IDEMPOTENCY_MAX:
            self._seen_idempotency.pop(next(iter(self._seen_idempotency)))
        self._seen_idempotency[key] = job_id
        return None

    async def reap_stale_processing(self, now: Optional[float] = None) -> int:
        """LLD #47: return jobs orphaned in rm:arq:processing (worker died mid-job) to the queue.
        Handlers are idempotent, so running one twice is safe. Returns the number requeued."""
        from app.cache.redis import redis_cache
        client = redis_cache._client if redis_cache._redis_available else None
        if client is None:
            return 0
        now = now if now is not None else time.time()
        requeued = 0
        try:
            for raw in await client.lrange(PROCESSING_KEY, 0, -1):
                try:
                    job_id = json.loads(raw).get("id")
                except Exception:
                    job_id = None
                if not job_id:
                    await client.lrem(PROCESSING_KEY, 1, raw)
                    continue
                started = await client.hget(LEASE_KEY, job_id)
                if started is None:
                    await client.hset(LEASE_KEY, job_id, str(now))  # first sighting (pre-lease entry)
                    continue
                if now - float(started) < LEASE_TIMEOUT_S:
                    continue
                if await client.lrem(PROCESSING_KEY, 1, raw):
                    await client.rpush(JOBS_KEY, raw)
                    requeued += 1
                await client.hdel(LEASE_KEY, job_id)
        except Exception as e:
            logger.warning(f"[JobQueue] reaper pass failed ({type(e).__name__})")
        if requeued:
            logger.warning(f"[JobQueue] reaper requeued {requeued} orphaned job(s)")
        return requeued

    async def run_maintenance_once(self, now: Optional[float] = None) -> None:
        """Reap orphaned jobs, and enqueue the daily transcript retention purge (LLD #21) once per day."""
        await self.reap_stale_processing(now)
        await self.prune_dead_letters(now)
        day = time.strftime("%Y-%m-%d", time.gmtime(now if now is not None else time.time()))
        if self._last_retention_day != day:
            await self.enqueue("transcript_retention", {}, idempotency_key=f"retention:{day}")
            self._last_retention_day = day

    async def prune_dead_letters(self, now: Optional[float] = None) -> int:
        """Failed jobs are kept for replay, but not forever: a payload can name a user. Drops entries older than
        DLQ_MAX_AGE_S. A failed deletion request is never dropped, because somebody is still owed that deletion."""
        from app.cache.redis import redis_cache
        client = redis_cache._client if redis_cache._redis_available else None
        if client is None:
            return 0
        cutoff = (now if now is not None else time.time()) - DLQ_MAX_AGE_S
        old = []
        try:
            async for job_id, raw in client.hscan_iter(DLQ_KEY):
                try:
                    entry = json.loads(raw)
                    if entry.get("job_type") != "privacy_deletion" and float(entry.get("dead_at") or 0) < cutoff:
                        old.append(job_id)
                except (ValueError, TypeError, AttributeError):
                    old.append(job_id)   # unreadable: it could never be replayed
            if old:
                await client.hdel(DLQ_KEY, *old)
        except Exception as e:
            logger.warning(f"[JobQueue] dead-letter cleanup failed ({type(e).__name__})")
            return 0
        return len(old)

    async def _maintenance_loop(self) -> None:
        await asyncio.sleep(60)  # let startup finish first
        while self._is_running:
            try:
                await self.run_maintenance_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[JobQueue] maintenance failed ({type(e).__name__})")
            await asyncio.sleep(MAINTENANCE_INTERVAL_S)

    async def process_single_job(self, job: Job) -> bool:
        handler = self._handlers.get(job.job_type)
        if not handler:
            job.status = "DEAD_LETTER"
            job.error = f"No handler registered for '{job.job_type}'"
            await self._dead_letter(job)
            return False

        job.status = "PROCESSING"
        from app.core.telemetry import span_tracer
        try:
            # LLD #57: one span per attempt, in the trace of the request that enqueued it (payload never recorded).
            with span_tracer.start_span(f"job.{job.job_type}", trace_id=job.correlation_id or f"job-{job.id}",
                                        kind=5, attributes={"job.type": job.job_type,
                                                            "job.attempt": job.retry_count + 1}):
                await handler(job.payload)
            job.status = "COMPLETED"
            _job_metric("jobs.completed")
            return True
        except Exception as exc:
            job.retry_count += 1
            job.error = type(exc).__name__  # no payload/content in the stored error
            if job.retry_count <= job.max_retries:
                job.status = "PENDING"
                _job_metric("jobs.retried")
                await self._queue.put(job)
            else:
                job.status = "DEAD_LETTER"
                await self._dead_letter(job)
            return False

    async def _dead_letter(self, job: Job) -> None:
        """Keep the job for replay: in memory, and durably in Valkey (rm:arq:dlq) so a deploy doesn't lose it."""
        _job_metric("jobs.dead_lettered")
        from app.core.alerts import security_event
        security_event("jobs_failed")
        self._failed_jobs[job.id] = job
        from app.cache.redis import redis_cache
        if redis_cache._redis_available and redis_cache._client:
            try:
                await redis_cache._client.hset(DLQ_KEY, job.id, json.dumps({
                    "id": job.id, "job_type": job.job_type, "payload": job.payload,
                    "idempotency_key": job.idempotency_key, "tenant_id": job.tenant_id,
                    "error": job.error, "retry_count": job.retry_count, "dead_at": time.time(),
                }))
            except Exception as e:
                logger.warning(f"[JobQueue] durable DLQ write failed ({type(e).__name__})")

    async def replay_failed_job(self, job_id: str) -> bool:
        from app.cache.redis import redis_cache
        job = self._failed_jobs.pop(job_id, None)
        if not job and redis_cache._redis_available and redis_cache._client:
            raw = await redis_cache._client.hget(DLQ_KEY, job_id)
            if raw:
                d = json.loads(raw)
                job = Job(id=d["id"], job_type=d["job_type"], payload=d["payload"],
                          idempotency_key=d.get("idempotency_key"), tenant_id=d.get("tenant_id"))
        if not job:
            return False
        if redis_cache._redis_available and redis_cache._client:
            try:
                await redis_cache._client.hdel(DLQ_KEY, job_id)
            except Exception:
                pass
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
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())

    async def stop_workers(self):
        self._is_running = False
        for task in self._workers:
            task.cancel()
        self._workers.clear()
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            self._maintenance_task = None

    async def _worker_loop(self, worker_name: str):
        from app.cache.redis import redis_cache
        while self._is_running:
            try:
                # 1. Drain Redis/Valkey list atomically via processing lease when connected
                if redis_cache._redis_available and redis_cache._client:
                    try:
                        raw = await redis_cache._client.lmove(JOBS_KEY, PROCESSING_KEY, "LEFT", "RIGHT")
                    except Exception:
                        try:
                            raw = await redis_cache._client.lpop(JOBS_KEY)
                        except Exception as e:
                            # Valkey is down: enqueue() is using the in-memory queue, so keep draining that one.
                            logger.debug(f"[JobQueue:{worker_name}] Valkey unavailable ({type(e).__name__})")
                            raw = None
                    if raw:
                        data = json.loads(raw)
                        try:
                            await redis_cache._client.hset(LEASE_KEY, data["id"], str(time.time()))
                        except Exception:
                            pass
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
                                await redis_cache._client.lrem(PROCESSING_KEY, 1, raw)
                                await redis_cache._client.hdel(LEASE_KEY, data["id"])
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
    # Scope (LLD #49): "session" = that session only; "data" = all interview data, account kept;
    # "account" = data + the users row. Jobs queued before scopes existed carried a session_id with the
    # user_id, and must not wipe the whole account for a one-session request.
    scope = payload.get("scope") or ("session" if session_id else "data")
    request_id = payload.get("deletion_request_id")

    if scope == "session":
        result = await _delete_one_owned_session(user_id, session_id)
        await _finish_deletion_request(request_id, "completed", result.get("stores", []))
        return result

    deleted_stores = []
    if storage_key:
        await object_storage.delete_object(storage_key)
        deleted_stores.append("object_storage")

    if session_id:
        from app.cache.keys import session_keys
        for _k in session_keys(session_id):
            await redis_cache.delete_cached_item(_k)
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
                QuestionEvent,
                QuestionPrediction,
                Notification,
                AITokenUsage,
                SupportTicket,
                User,
            )
            from sqlalchemy import delete, func, select, update
            import uuid as _uuid

            purge_session_ids: list = []
            owned_ids: Dict[str, List[str]] = {"resumes": [], "documents": [], "jds": []}
            if database.SessionLocal is not None:
                async with database.SessionLocal() as db:
                    if user_id:
                        await db.execute(delete(SemanticEmbedding).where(SemanticEmbedding.user_id == str(user_id)))
                        from app.services.rag_service import _bump_corpus
                        await _bump_corpus(str(user_id))
                        from app.db.models import MockInterviewState
                        try:
                            await db.execute(delete(MockInterviewState).where(
                                MockInterviewState.user_id == _uuid.UUID(str(user_id))))
                        except ValueError:
                            pass   # not a UUID: no mock-interview rows can belong to it
                        from app.services.practice_memory import invalidate_practice_answers
                        await invalidate_practice_answers(user_id)   # cached Dual-Loop practice answers
                        await db.execute(delete(CandidateProject).where(CandidateProject.user_id == str(user_id)))
                        await db.execute(delete(CandidateProfile).where(CandidateProfile.user_id == str(user_id)))
                        await db.execute(delete(Notification).where(Notification.user_id == str(user_id)))
                        # Usage rows are kept for cost accounting but de-identified (no user/session link).
                        await db.execute(update(AITokenUsage).where(AITokenUsage.user_id == str(user_id)).values(user_id=None, session_id=None))
                        try:
                            uid_uuid = _uuid.UUID(str(user_id))
                            # Email-keyed records: resolve the address from the account row so the
                            # email itself never travels in the job payload.
                            email = (await db.execute(select(User.email).where(User.id == uid_uuid))).scalar_one_or_none()
                            if email:
                                await db.execute(delete(SupportTicket).where(func.lower(SupportTicket.user_email) == email.strip().lower()))
                                await db.execute(delete(Notification).where(func.lower(Notification.user_email) == email.strip().lower()))
                            # Their cached copies are keyed by document id, so note the ids before the rows go.
                            for _name, _model in (("resumes", Resume), ("documents", KnowledgeDocument), ("jds", JobDescription)):
                                _rows = await db.execute(select(_model.id).where(_model.user_id == uid_uuid))
                                owned_ids[_name] = [str(r[0]) for r in _rows.all()]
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
                                await db.execute(delete(QuestionEvent).where(QuestionEvent.session_id.in_(sid_strs)))
                                await db.execute(delete(QuestionPrediction).where(QuestionPrediction.session_id.in_(sid_strs)))
                                await db.execute(update(AITokenUsage).where(AITokenUsage.session_id.in_(sid_strs)).values(user_id=None, session_id=None))
                                purge_session_ids.extend(sid_strs)
                                await db.execute(delete(SessionModel).where(SessionModel.id.in_(sess_ids)))
                        except ValueError:
                            pass
                    # LLD #33: contributed interview questions go too, and the patterns they fed are rebuilt.
                    if user_id:
                        from app.services.interview_intelligence import purge_user
                        if await purge_user(db, str(user_id)):
                            deleted_stores.append("interview_intelligence")
                    # LLD #52: stored originals go with the data (provenance rows name them).
                    from app.services.object_storage import delete_tenant_objects
                    # tenant_id/user_id columns are uuid (migration 0012): a non-UUID owner can't match any row.
                    for _owner in {str(o) for o in (tenant_id, user_id) if o and _is_uuid(o)}:
                        if await delete_tenant_objects(db, _owner):
                            deleted_stores.append("object_storage")
                        await db.execute(delete(SourceProvenance).where(SourceProvenance.tenant_id == _owner))
                    if scope == "account" and user_id:
                        from app.db.models import IntelligenceConsent, TokenLedger
                        await db.execute(delete(IntelligenceConsent).where(IntelligenceConsent.user_id == str(user_id)))
                        import hashlib as _hashlib
                        # Ledger rows stay for accounting, de-identified (no user link, no session link).
                        anon = "deleted:" + _hashlib.sha256(str(user_id).encode()).hexdigest()[:32]
                        await db.execute(update(TokenLedger).where(TokenLedger.user_id == str(user_id))
                                         .values(user_id=anon, session_id=None, created_by=None))
                        try:
                            await db.execute(delete(User).where(User.id == _uuid.UUID(str(user_id))))
                            deleted_stores.append("account")
                        except ValueError:
                            pass
                    await db.commit()
                    deleted_stores.append("postgres_all_user_data")
            # Ephemeral state for every deleted session (cache loss must not leave personal data behind).
            from app.services.scoped_deletion import drop_session_caches, drop_user_caches
            await drop_session_caches(purge_session_ids)
            if purge_session_ids:
                deleted_stores.append("valkey_user_sessions")
            if user_id:
                await drop_user_caches(str(user_id), owned_ids["resumes"], owned_ids["documents"], owned_ids["jds"])
                if scope == "account":
                    await redis_cache.delete_cached_item(f"rm:privacy:consent:{user_id}")
                deleted_stores.append("valkey_user_documents")
        except Exception as e:
            # Raise so the queue retries (handlers are idempotent; LLD #48). Never report success on a partial delete.
            logger.error(f"[PrivacyDeletion] cleanup failed ({type(e).__name__}); will retry")
            await _finish_deletion_request(request_id, "failed", deleted_stores, error=type(e).__name__)
            raise

    await _finish_deletion_request(request_id, "completed", deleted_stores)
    return {"status": "deleted", "stores": deleted_stores}


async def _delete_one_owned_session(user_id: Optional[str], session_id: Optional[str]) -> Dict[str, Any]:
    """Delete one session (and only it) if it belongs to user_id."""
    import uuid as _uuid
    from app.db import database
    from app.db.models import Session as SessionModel
    from app.services.scoped_deletion import delete_session_cascade
    try:
        sid = _uuid.UUID(str(session_id))
    except (ValueError, TypeError):
        return {"status": "skipped", "stores": []}
    async with database.SessionLocal() as db:
        sess = await db.get(SessionModel, sid)
        if sess is None or (user_id and str(sess.user_id) != str(user_id)):
            return {"status": "skipped", "stores": []}
        counts = await delete_session_cascade(db, sid)
        await db.commit()
    return {"status": "deleted", "stores": sorted(counts)}


async def _finish_deletion_request(request_id: Optional[str], status: str, stores: List[str],
                                   error: Optional[str] = None) -> None:
    """Mark the durable deletion record (LLD #49). Never raises."""
    if not request_id:
        return
    try:
        import json as _json
        import uuid as _uuid
        from datetime import datetime as _dt
        from app.db import database
        from app.db.models import DeletionRequest
        async with database.SessionLocal() as db:
            row = await db.get(DeletionRequest, _uuid.UUID(str(request_id)))
            if row is None or row.status == "completed":
                return
            row.status = status
            row.stores = _json.dumps(sorted(set(stores)))
            row.error = (error or None) and str(error)[:100]
            if status == "completed":
                row.completed_at = _dt.utcnow()
            await db.commit()
    except Exception as e:
        logger.warning(f"[PrivacyDeletion] could not update deletion record ({type(e).__name__})")


# Only these source types may be stored without an owner (curated, non-personal shared corpora).
PUBLIC_SOURCE_TYPES = {"interview_bank", "public_web"}


def content_checksum(text: str) -> str:
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def ingestion_payload(user_id: Any, source_type: str, source_id: Any, content: str) -> Dict[str, Any]:
    """LLD #34: the job carries ids and a checksum, never the document text. The worker reads the
    current content from Postgres, so the queue holds no private content and a stale job cannot
    index an old version."""
    return {"user_id": str(user_id) if user_id else None, "source_type": source_type,
            "source_id": str(source_id), "checksum": content_checksum(content)}


async def _load_source_text(db, source_type: str, source_id: str, user_id: Optional[str]) -> Optional[str]:
    """Current text of an owned resume/knowledge document, or None if it no longer exists."""
    from app.db.models import KnowledgeDocument, Resume
    model = {"resume": Resume, "knowledge": KnowledgeDocument}.get(source_type)
    if model is None:
        return None
    try:
        sid = uuid.UUID(str(source_id))
    except (ValueError, TypeError):
        return None
    row = await db.get(model, sid)
    if row is None or str(row.user_id) != str(user_id):
        return None
    return row.parsed_content if source_type == "resume" else row.content


async def execute_document_ingestion(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Indexes uploaded knowledge/resume documents into semantic RAG chunks (idempotent by checksum)."""
    from sqlalchemy import select
    from app.db import database
    from app.db.models import SemanticEmbedding
    from app.services.rag_service import rag_service
    from pydantic import ValidationError
    from app.schemas.ingestion import DocumentIngestionJob
    if database.SessionLocal is None:
        return {"status": "skipped", "reason": "no_db"}
    try:
        job = DocumentIngestionJob.model_validate(payload)
    except ValidationError:
        # Malformed payload: retrying can't fix it, so reject (no retry, no content in the error).
        return {"status": "rejected", "reason": "invalid_payload"}
    problem = job.owner_problem()
    if problem:
        # A missing owner would create a NULL-owner (shared) chunk visible to every user (LLD #36).
        return {"status": "rejected", "reason": problem}
    source_type = job.source_type
    source_id = str(job.source_id or uuid.uuid4())
    async with database.SessionLocal() as db:
        text = await _load_source_text(db, source_type, source_id, payload.get("user_id"))
        if text is None:
            if source_type in ("resume", "knowledge"):
                # Deleted (or not owned) before the job ran: nothing to index. Not an error, so no retry.
                return {"status": "skipped", "reason": "source_missing"}
            text = payload.get("content", "")  # public seed sources (interview_bank) still pass text
        text_source = "db"
        pages: List[str] = []
        if source_type in ("resume", "knowledge"):
            # LLD #34: the stored original is the source of truth. Re-extract from it when it exists and
            # passes its checksum; otherwise (no S3, missing, unreadable, empty) keep the Postgres text.
            from app.services.document_text import extract_pages_from_bytes
            from app.services.object_storage import load_original
            original = await load_original(db, source_id, payload.get("user_id"))
            if original:
                from app.services.cpu_pool import run_cpu_bound
                extracted, extracted_pages = await run_cpu_bound(extract_pages_from_bytes, original)
                if extracted.strip():
                    text, text_source, pages = extracted, "original", extracted_pages
        _job_metric(f"jobs.ingest_from_{text_source}")
        checksum = content_checksum(text)
        prior = (await db.execute(
            select(SemanticEmbedding.metadata_json).where(
                SemanticEmbedding.source_type == source_type, SemanticEmbedding.source_id == source_id,
            ).limit(1)
        )).scalar()
        from app.core.config import settings as _settings
        from app.services.chunking import chunker_version
        chunker = chunker_version(getattr(_settings, "RAG_CHUNKER", "structured"))
        prior_meta = json.loads(prior or "{}") if prior else {}
        # Same text and same chunker: nothing to do. A chunker change re-indexes the same text (R3).
        if prior and prior_meta.get("checksum") == checksum and prior_meta.get("chunker", "legacy-600c") == chunker:
            return {"status": "unchanged", "checksum": checksum}
        # R6: type, language, companies, roles, skills per document (rules only, CPU-light).
        from app.services.document_profile import profile as _profile
        doc_prof = _profile(text)
        if getattr(_settings, "DOC_PROFILE_LLM_FALLBACK", False):
            from app.services.document_profile import refine_with_llm
            doc_prof = await refine_with_llm(text, doc_prof)
        doc_profile = doc_prof.as_metadata()
        count = await rag_service.index_document(
            db=db,
            user_id=payload.get("user_id"),
            source_type=source_type,
            source_id=source_id,
            text=text,
            metadata={"checksum": checksum, "text_source": text_source, "chunker": chunker, "profile": doc_profile},
            pages=pages,
        )
        await db.commit()
    return {"status": "indexed", "chunks": count, "checksum": checksum, "text_source": text_source}


async def execute_session_summary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Generates and persists an end-of-session interview summary."""
    from app.db import database
    from app.db.repositories import SessionRepository
    from app.services.session_summary import generate_session_summary_if_needed
    sid = payload.get("session_id")
    if not sid or database.SessionLocal is None:
        return {"status": "skipped"}
    async with database.SessionLocal() as db:
        repo = SessionRepository(db)
        summary = await generate_session_summary_if_needed(uuid.UUID(str(sid)), db, repo)
    return {"status": "completed", "has_summary": bool(summary)}


async def execute_candidate_profile_refresh(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuilds resume-sourced candidate facts (with provenance) from the user's active resume.

    These facts stay private to the user and are only used for their own answers, so no
    shared-intelligence opt-in is needed (that consent governs Interview Intelligence sharing)."""
    user_id = payload.get("user_id")
    if not user_id:
        return {"status": "skipped"}
    from app.db import database
    from app.services.candidate_facts import refresh_profile_from_active_resume
    if database.SessionLocal is None:
        return {"status": "skipped", "reason": "no_db"}
    async with database.SessionLocal() as db:
        return await refresh_profile_from_active_resume(db, str(user_id))


async def execute_usage_reconciliation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Computes aggregated token usage. (Session/transcript retention moved to transcript_retention.)"""
    from app.db import database
    from app.db.models import AITokenUsage
    from sqlalchemy import func, select
    if database.SessionLocal is None:
        return {"status": "skipped"}
    purged = 0
    async with database.SessionLocal() as db:
        stmt = select(func.count(AITokenUsage.id), func.coalesce(func.sum(AITokenUsage.total_tokens), 0))
        if payload.get("user_id"):
            stmt = stmt.where(AITokenUsage.user_id == str(payload["user_id"]))
        row = (await db.execute(stmt)).first()
    records, total_tokens = (int(row[0] or 0), int(row[1] or 0)) if row is not None else (0, 0)
    return {"status": "reconciled", "records": records, "total_tokens": total_tokens, "purged_sessions": purged}


async def execute_transcript_retention(payload: Dict[str, Any]) -> Dict[str, Any]:
    """LLD #21 retention: delete transcript data older than TRANSCRIPT_RETENTION_DAYS (default 90).

    Removes ended sessions (their transcript blocks and Q/A cascade) and the string-keyed live-path
    rows (transcript segments, turns, question events/predictions, answer generations) by age.
    Idempotent: re-running deletes nothing new. Account rows, resumes and knowledge are not touched.
    """
    from app.core.config import settings
    from app.db import database
    from app.db.models import (
        AnswerGeneration, ConversationTurn, QuestionEvent, QuestionPrediction,
        Session as SessionModel, TranscriptSegment,
    )
    from sqlalchemy import delete
    from datetime import datetime, timedelta
    days = int(payload.get("retention_days") or settings.TRANSCRIPT_RETENTION_DAYS or 0)
    if database.SessionLocal is None or days <= 0:
        return {"status": "skipped"}
    cutoff = datetime.utcnow() - timedelta(days=days)
    counts: Dict[str, int] = {}
    async with database.SessionLocal() as db:
        for name, stmt in (
            ("sessions", delete(SessionModel).where(SessionModel.ended_at.isnot(None), SessionModel.ended_at < cutoff)),
            ("transcript_segments", delete(TranscriptSegment).where(TranscriptSegment.created_at < cutoff)),
            ("conversation_turns", delete(ConversationTurn).where(ConversationTurn.created_at < cutoff)),
            ("question_events", delete(QuestionEvent).where(QuestionEvent.created_at < cutoff)),
            ("question_predictions", delete(QuestionPrediction).where(QuestionPrediction.created_at < cutoff)),
            ("answer_generations", delete(AnswerGeneration).where(AnswerGeneration.created_at < cutoff)),
        ):
            res = await db.execute(stmt)
            counts[name] = int(getattr(res, "rowcount", 0) or 0)
        await db.commit()
    logger.info(f"[Retention] purged rows older than {days}d: {counts}")
    return {"status": "purged", "retention_days": days, "deleted": counts}


job_queue = JobQueueManager()
job_queue.register_handler("privacy_deletion", execute_privacy_deletion)
job_queue.register_handler("document_ingestion", execute_document_ingestion)
job_queue.register_handler("session_summary", execute_session_summary)
job_queue.register_handler("candidate_profile_refresh", execute_candidate_profile_refresh)
job_queue.register_handler("usage_reconciliation", execute_usage_reconciliation)
job_queue.register_handler("transcript_retention", execute_transcript_retention)


PUBLIC_TENANT = "00000000-0000-0000-0000-000000000000"


def public_source_id(url: str) -> str:
    """Stable id for a public page: re-fetching the same URL replaces its chunks instead of adding copies."""
    return "web-" + hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:40]


async def execute_public_source_fetch(payload: Dict[str, Any]) -> Dict[str, Any]:
    """R6: fetch one allowlisted public page, clean it, redact PII, profile it and index it into the shared pool
    (user_id NULL, source_type public_web). Refusals (not allowlisted, robots, login wall, ...) are final: no retry."""
    from pydantic import ValidationError
    from app.db import database
    from app.db.models import SourceProvenance
    from app.schemas.ingestion import PublicSourceFetchJob
    from app.services import public_fetcher
    from app.services.document_profile import profile as _profile
    from app.services.shared_redaction import redact_shared
    from app.services.rag_service import rag_service
    from app.core.config import settings as _settings
    from app.services.chunking import chunker_version
    try:
        job = PublicSourceFetchJob.model_validate(payload)
    except ValidationError:
        return {"status": "rejected", "reason": "invalid_payload"}
    try:
        page = await public_fetcher.fetch(job.url)
    except public_fetcher.FetchRefused as refused:
        _job_metric("jobs.public_fetch_refused")
        return {"status": "refused", "reason": refused.reason}
    text, pii_counts = await redact_shared(page.text, keep=_profile(page.text).companies)
    if pii_counts.pop("NER_UNAVAILABLE", None):
        _job_metric("jobs.pii_names_unchecked")
    doc_profile = _profile(text)
    from app.core.config import settings as _cfg
    if getattr(_cfg, "DOC_PROFILE_LLM_FALLBACK", False):
        from app.services.document_profile import refine_with_llm
        doc_profile = await refine_with_llm(text, doc_profile)
    doc_profile.pii_redacted = pii_counts
    if doc_profile.language not in ("en", "und"):
        # Prompts and evals are English-only today; index other languages once they are supported.
        return {"status": "skipped", "reason": "language", "language": doc_profile.language}
    checksum = content_checksum(text)
    source_id = public_source_id(page.final_url)
    if database.SessionLocal is None:
        return {"status": "skipped", "reason": "no_db"}
    async with database.SessionLocal() as db:
        count = await rag_service.index_document(
            db=db, user_id=None, source_type="public_web", source_id=source_id,
            text=(f"# {page.title}\n\n" if page.title else "") + text,
            metadata={"checksum": checksum, "url": page.final_url, "title": page.title,
                      "fetched_at": page.fetched_at.isoformat(), "label": job.label,
                      "chunker": chunker_version(getattr(_settings, "RAG_CHUNKER", "structured")),
                      "profile": doc_profile.as_metadata()},
        )
        from sqlalchemy import delete as _delete
        await db.execute(_delete(SourceProvenance).where(SourceProvenance.document_id == source_id,
                                                         SourceProvenance.access_scope == "public"))
        db.add(SourceProvenance(tenant_id=PUBLIC_TENANT, user_id=None, document_id=source_id, access_scope="public",
                                checksum=checksum, storage_key=None))
        await db.commit()
    _job_metric("jobs.public_fetch_indexed")
    return {"status": "indexed", "chunks": count, "source_id": source_id, "pii_redacted": pii_counts,
            "doc_type": doc_profile.doc_type}


job_queue.register_handler("public_source_fetch", execute_public_source_fetch)


REEMBED_BATCH_ROWS = 256


async def execute_embedding_reembed(payload: Dict[str, Any]) -> Dict[str, Any]:
    """R8: re-embed chunks stored under an older embedding model with the current primary model, one batch of
    rows per run (queues itself until none are left). Search only compares vectors from the same model, so
    without this, documents embedded before a model change stop matching queries. Idempotent: it only picks
    rows whose model differs from the target. A provider failure raises, so the job retries with backoff."""
    from sqlalchemy import and_, or_, select
    from app.core.telemetry import metrics_registry
    from app.db import database
    from app.db.models import SemanticEmbedding
    from app.services.embedding_service import EMBED_BATCH_SIZE, LOCAL_HASH_MODEL, EmbeddingService
    from app.services.rag_service import _bump_corpus, _store_pgvector

    target = EmbeddingService.primary_model()
    if target == LOCAL_HASH_MODEL:
        return {"status": "skipped", "reason": "no_embedding_provider"}
    limit = max(1, min(int(payload.get("batch_rows") or REEMBED_BATCH_ROWS), 2000))
    stale = and_(
        SemanticEmbedding.embedding_model.isnot(None),
        SemanticEmbedding.embedding_model != target,
        or_(SemanticEmbedding.chunk_level.is_(None), SemanticEmbedding.chunk_level != "parent"),
    )
    async with database.SessionLocal() as db:
        rows = (await db.execute(select(SemanticEmbedding).where(stale).limit(limit))).scalars().all()
        if not rows:
            return {"status": "done", "model": target, "reembedded": 0}
        owners = set()
        mirror = []
        for k in range(0, len(rows), EMBED_BATCH_SIZE):
            batch = rows[k:k + EMBED_BATCH_SIZE]
            vectors = await EmbeddingService.embed_many_with_model([r.chunk_text for r in batch], target)
            for r, vec in zip(batch, vectors):
                r.embedding_json = json.dumps(vec)
                r.embedding_model = target
                mirror.append((r.id, vec))
                owners.add(r.user_id)
        await db.flush()
        await _store_pgvector(db, mirror)
        await db.commit()
        more = (await db.execute(select(SemanticEmbedding.id).where(stale).limit(1))).first() is not None
    for owner in owners:   # cached evidence ranked with the old vectors is stale now
        await _bump_corpus(owner)
    metrics_registry.incr("jobs.reembedded_chunks", len(rows))
    if more:
        await job_queue.enqueue("embedding_reembed", {"batch_rows": limit},
                                idempotency_key=f"reembed:{target}:{uuid.uuid4().hex[:8]}")
    return {"status": "partial" if more else "done", "model": target, "reembedded": len(rows)}


job_queue.register_handler("embedding_reembed", execute_embedding_reembed)


async def execute_interview_experience_process(payload: Dict[str, Any]) -> Dict[str, Any]:
    """LLD #33 interview.experience.process: consent re-checked, then patterns rebuilt."""
    from app.services.interview_intelligence import process_experience
    return await process_experience(str(payload.get("experience_id") or ""))


job_queue.register_handler("interview_experience_process", execute_interview_experience_process)


async def execute_model_quality_eval(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Routing B.3: run the golden set against each model and write model_quality (admin-started only)."""
    from app.routing.evals import run_job
    return await run_job(payload)


job_queue.register_handler("model_quality_eval", execute_model_quality_eval)
