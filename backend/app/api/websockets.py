from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from typing import Optional, Dict, Any, List, Tuple
import asyncio
import json
import websockets
import logging
import uuid
import time

from app.core.config import settings
from app.services.deepgram_service import DeepgramService, ASRReconnectManager, normalize_speechmatics_event, parse_raw_audio_format
from app.services.audio_validator import AudioFrameValidator
from app.services.transcript_vocab import correct_transcript, correct_transcript_with_confidence, is_software_role, keyterms
from app.cache.redis import redis_cache, ValkeySessionCoordinator
from app.services.transcript_intelligence import transcript_engine
from app.services.context_orchestrator import context_orchestrator
from app.services.prompt_builder import prompt_builder
from app.db import database as db_module
from app.db.database import get_db

router = APIRouter()
logger = logging.getLogger("roundmate.websockets")

# Dictionary to hold the task reference per session to allow cancellation of obsolete tasks
_active_analysis_tasks: dict = {}
_active_generation_tasks: dict = {}
_generation_versions: dict = {}
_outbound_queues: dict = {}  # session_id -> asyncio.Queue for single-writer serialization
_session_sequences: dict = {} # session_id -> int for strictly increasing packet sequence
_last_run_time: dict = {}
# Per-session last transcript timestamp for pause duration detection
_last_transcript_time: dict = {}

def _get_next_seq(session_id: str) -> int:
    current = _session_sequences.get(session_id, 0) + 1
    _session_sequences[session_id] = current
    return current

COALESCE_EVENTS = {
    "transcript.interim",
    "transcript.partial",
    "predictive_preview",
    "question.preview",
    "pipeline_update",
    "answer.provisional.delta",
}

class PriorityOutboundQueue:
    """
    Bounded Single-Writer Outbound Queue with Priority Coalescing (LLD v1.3).
    - Coalesces/drops replaceable interim events when queue depth exceeds 75%.
    - Strictly preserves answer chunks, completion, cancellation, and control events.
    """
    def __init__(self, maxsize: int = 150):
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._maxsize = maxsize
        self.dropped_interim_count = 0

    @property
    def qsize(self) -> int:
        return self._queue.qsize()

    async def enqueue(self, payload: dict) -> bool:
        evt_name = payload.get("event") or payload.get("type") or ""
        # Coalesce replaceable interim events under backpressure (>= 75% capacity)
        if evt_name in COALESCE_EVENTS and self._queue.qsize() >= int(self._maxsize * 0.75):
            self.dropped_interim_count += 1
            return False

        if evt_name in COALESCE_EVENTS:
            try:
                self._queue.put_nowait(payload)
                return True
            except asyncio.QueueFull:
                self.dropped_interim_count += 1
                return False

        # Critical events: preserve strictly (wait up to 2s for slow-client drain)
        try:
            await asyncio.wait_for(self._queue.put(payload), timeout=2.0)
            return True
        except asyncio.TimeoutError:
            logger.error(f"[WS:Backpressure] Critical frame timeout for {payload.get('session_id')}: {evt_name}")
            return False

    async def get(self):
        return await self._queue.get()

    def task_done(self):
        self._queue.task_done()


def _validate_envelope(payload: dict) -> bool:
    """Check an outbound frame against WSStandardEnvelope (LLD #16). A frame that fails is still sent
    (dropping it would stall the client) but is logged by event name and counted, never by content."""
    from pydantic import ValidationError
    from app.schemas.websocket_events import WSStandardEnvelope
    try:
        WSStandardEnvelope.model_validate(payload)
        return True
    except ValidationError as ve:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr("ws.envelope_invalid")
        fields = ",".join(str(e.get("loc", ("?",))[0]) for e in ve.errors())
        logger.warning(f"[WS:Envelope] invalid frame event={payload.get('event')} fields={fields}")
        return False


async def send_ws_event(session_id: str, payload: dict, client_ws: Optional[WebSocket] = None):
    """
    Serializes all outbound WebSocket events through PriorityOutboundQueue,
    enforcing LLD v1.3 envelope structure, sequence monotonicity, and preventing race conditions.
    """
    if "protocol_version" not in payload:
        payload["protocol_version"] = 1
    # LLD #16: `type` is canonical, `event` is the alias the desktop client reads. Keep them equal.
    if not payload.get("event") and payload.get("type"):
        payload["event"] = payload["type"]
    if not payload.get("type") and payload.get("event"):
        payload["type"] = payload["event"]
    if "event_id" not in payload:
        payload["event_id"] = str(uuid.uuid4())
    if "session_id" not in payload:
        payload["session_id"] = session_id
    if "sequence" not in payload:
        payload["sequence"] = _get_next_seq(session_id)
    if "created_at" not in payload:
        payload["created_at"] = time.time()
    if not payload.get("trace_id"):
        from app.core.context import get_trace_id
        payload["trace_id"] = get_trace_id() or f"ws-{session_id}"
    _validate_envelope(payload)

    queue = _outbound_queues.get(session_id)
    if queue:
        if isinstance(queue, PriorityOutboundQueue):
            await queue.enqueue(payload)
            return
        try:
            queue.put_nowait(payload)
            return
        except asyncio.QueueFull:
            logger.warning(f"[WS:Backpressure] Bounded queue full for {session_id}. Dropping frame: {payload.get('event')}")
            return
    if client_ws:
        try:
            await client_ws.send_json(payload)
        except Exception as e:
            logger.debug(f"[WS:Send] Fallback send error: {e}")


async def _send_ws_event(client_ws: Optional[WebSocket], session_id: str, payload: dict):
    """Convenience wrapper forwarding (client_ws, session_id, payload) to send_ws_event."""
    await send_ws_event(session_id, payload, client_ws=client_ws)

async def stream_answer_over_websocket(
    session_id: str,
    question: str,
    model: Optional[str],
    client_ws: WebSocket,
    prediction_id: str,
    version: int,
    source_type: str = "transcript",
    answer_id: Optional[str] = None,
    question_id: Optional[str] = None,
    is_provisional: bool = False
):
    """
    Streams answer tokens directly over the persistent WebSocket connection
    governed by LLD v1.3 envelope, provisional/final event transitions, and Valkey distributed state.
    """
    answer_id = answer_id or str(uuid.uuid4())
    question_id = question_id or str(uuid.uuid4())
    gen_meta: Dict[str, Any] = {"model": model, "fingerprint": None, "question_version": 0}
    gen_write_lock = asyncio.Lock()

    def _record_gen(status: str, answer_text: Optional[str] = None, validation_status: Optional[str] = None) -> None:
        """answer_generations lifecycle on the live path (LLD #12/#45). Fire-and-forget, never blocks tokens.
        Writes for one generation run in order under a lock: otherwise "started" and "completed" race,
        both insert, the unique generation_id rejects one, and a fast answer's final status is lost."""
        async def _write():
            async with gen_write_lock:
                try:
                    from app.db.database import SessionLocal as _SL
                    from app.services.response_validator import AnswerProvenanceService
                    from app.services.ai_service import provider_of
                    if _SL is None:
                        return
                    async with _SL() as gdb:
                        await AnswerProvenanceService.persist_generation(
                            gdb, generation_id=answer_id, session_id=session_id, question_id=question_id,
                            question_version=int(gen_meta["question_version"] or 0), generation_version=version,
                            is_provisional=is_provisional, status=status,
                            provider=provider_of(gen_meta["model"] or ""), model_id=gen_meta["model"],
                            context_fingerprint=gen_meta["fingerprint"], answer_text=answer_text,
                            validation_status=validation_status,
                        )
                except Exception as gen_err:
                    logger.debug(f"[WS] answer_generations write skipped ({type(gen_err).__name__})")
        asyncio.create_task(_write())

    def _record_usage(duration_ms: int, answer_text: str) -> None:
        """ai_token_usage for WS answers (LLD #14), idempotent on generation_id. Fire-and-forget."""
        async def _write():
            try:
                from sqlalchemy import select
                from app.db.database import SessionLocal as _SL
                from app.db.models import AITokenUsage
                from app.services.ai_service import provider_of
                from app.core.model_registry import model_registry
                from app.core.context import get_trace_id
                if _SL is None:
                    return
                m = gen_meta["model"] or "unknown"
                p_tok = max(1, int(gen_meta.get("prompt_chars") or 0) // 4)
                c_tok = max(1, len(answer_text) // 4)
                reg_cost = model_registry.estimate_cost(m, p_tok, c_tok)
                cost = reg_cost if reg_cost is not None else 0.0
                async with _SL() as udb:
                    exists = (await udb.execute(
                        select(AITokenUsage.id).where(AITokenUsage.generation_id == answer_id)
                    )).first()
                    if exists:
                        return
                    udb.add(AITokenUsage(
                        user_id=gen_meta.get("user_id"), session_id=session_id,
                        endpoint="/ws/answer", model=m, provider=provider_of(m) or "unknown",
                        prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=p_tok + c_tok,
                        estimated_cost_usd=round(float(cost), 6), duration_ms=duration_ms,
                        trace_id=get_trace_id(), generation_id=answer_id,
                    ))
                    await udb.commit()
            except Exception as u_err:
                logger.debug(f"[WS] ai_token_usage write skipped ({type(u_err).__name__})")
        asyncio.create_task(_write())

    active_q_v, active_g_v = await ValkeySessionCoordinator.get_state(session_id, question_id=question_id)
    gen_meta["question_version"] = active_q_v
    if active_g_v != version or _generation_versions.get(session_id, 0) != version:
        logger.info(f"[WS] Aborting obsolete generation version {version} (active={active_g_v}) for session {session_id}")
        return

    start_time = time.time()
    accumulated_chunks: List[str] = []
    seq = 0
    answer_chars = 0
    truncated = False
    max_chars = int(settings.WS_MAX_ANSWER_CHARS)

    try:
        from app.db.database import SessionLocal
        from app.db.repositories import SessionRepository
        from app.services.context_service import build_session_context
        from app.services.prompt_builder import (
            build_system_prompt,
            build_context_message,
            resolve_mode,
            session_type_from_name,
        )
        from app.services.ai_service import stream_llm_with_failover

        async with SessionLocal() as db_session:
            sid = uuid.UUID(session_id) if len(session_id) == 36 else None
            sess_obj = await SessionRepository(db_session).get_by_id(sid) if sid else None
            ctx_dict = await build_session_context(session_id=sid, latest_question=question, db=db_session, session=sess_obj)
            mode = resolve_mode(question, session_type_from_name(getattr(sess_obj, "session_name", "")))
            sys_prompt = build_system_prompt(mode, ctx_dict.get("custom_prompts") or [], output="text", headline=False)
            context_prompt = build_context_message(
                question=ctx_dict.get("resolved_question") or question,
                role_info=ctx_dict.get("role_info", ""),
                jd_context=ctx_dict.get("jd_context", ""),
                resume_context=ctx_dict.get("resume_context", ""),
                knowledge_context=ctx_dict.get("knowledge_context", ""),
                history=ctx_dict.get("previous_context", ""),
                transcript="",
            )
            resolved_model = model or ctx_dict.get("model") or "gemini-3.8-flash"
            gen_meta["model"] = resolved_model
            gen_meta["allow_first_person_claims"] = bool(
                (ctx_dict.get("answerability") or {}).get("allow_first_person_claims", True)
            )
            gen_meta["user_id"] = str(sess_obj.user_id) if sess_obj is not None and getattr(sess_obj, "user_id", None) else None
            gen_meta["prompt_chars"] = len(sys_prompt) + len(context_prompt)
            gen_meta["intent"] = (ctx_dict.get("question_classification") or {}).get("primary_label")
            gen_meta["resolution"] = ctx_dict.get("pronoun_resolution")
            # Context fingerprint (LLD #39): exact identity of what the model was given. Promotion of a
            # provisional answer to final is only allowed when this matches exactly.
            import hashlib as _hashlib
            gen_meta["fingerprint"] = _hashlib.sha256(
                "".join([resolved_model, sys_prompt, context_prompt]).encode("utf-8")
            ).hexdigest()

        _record_gen("started")
        # Emit started event (provisional vs final)
        start_event = "answer.provisional.started" if is_provisional else "answer.final.started"
        await send_ws_event(session_id, {
            "protocol_version": 1,
            "event": start_event,
            "session_id": session_id,
            "question_id": question_id,
            "question_version": active_q_v,
            "prediction_id": prediction_id,
            "generation_id": answer_id,
            "answer_id": answer_id,
            "generation_version": version,
            "model": resolved_model,
            "payload": {
                "model": resolved_model,
                "is_provisional": is_provisional,
                "source_type": source_type
            }
        }, client_ws=client_ws)

        async for chunk in stream_llm_with_failover(prompt=context_prompt, system_prompt=sys_prompt, model=resolved_model):
            # STALE TOKEN GUARD: if prediction or generation was superseded/cancelled mid-stream, abort immediately
            chk_q_v, chk_g_v = await ValkeySessionCoordinator.get_state(session_id, question_id=question_id)
            if chk_g_v != version or _generation_versions.get(session_id, 0) != version:
                logger.info(f"[WS] Dropping stale token for superseded version {version} in session {session_id}")
                if is_provisional:
                    await send_ws_event(session_id, {
                        "protocol_version": 1,
                        "event": "answer.provisional.cancelled",
                        "session_id": session_id,
                        "question_id": question_id,
                        "question_version": chk_q_v,
                        "generation_id": answer_id,
                        "generation_version": version,
                        "payload": {"reason": "superseded"}
                    }, client_ws=client_ws)
                _record_gen("superseded")
                return

            if not chunk:
                continue
            if answer_chars + len(chunk) > max_chars:
                # LLD #31: bounded answer. Send what fits, then stop the provider stream.
                chunk = chunk[: max(0, max_chars - answer_chars)]
                truncated = True
            seq += 1
            answer_chars += len(chunk)
            accumulated_chunks.append(chunk)

            delta_event = "answer.provisional.delta" if is_provisional else "answer.final.delta"
            await send_ws_event(session_id, {
                "protocol_version": 1,
                "event": delta_event,
                "session_id": session_id,
                "question_id": question_id,
                "question_version": chk_q_v,
                "prediction_id": prediction_id,
                "generation_id": answer_id,
                "answer_id": answer_id,
                "generation_version": version,
                "payload": {
                    "delta_index": seq,
                    "delta_text": chunk,
                    "accumulated_length": len("".join(accumulated_chunks)),
                    "is_speculative": is_provisional
                }
            }, client_ws=client_ws)
            if truncated:
                break

        duration_ms = (time.time() - start_time) * 1000
        full_answer = "".join(accumulated_chunks)
        if not full_answer.strip():
            # LLD #31: an empty stream is a failed generation, not an empty answer.
            from app.services.ai_service import LLMStreamInterruptedError
            raise LLMStreamInterruptedError("empty model output")
        # LLD #14/#15: deterministic first-person claim guard on the live path (same check as REST).
        from app.services.response_validator import ResponseValidator
        claim = ResponseValidator.check_unsupported_first_person_claims(
            full_answer, bool(gen_meta.get("allow_first_person_claims", True))
        )
        validation = {
            "first_person_claims_ok": bool(claim["valid"]),
            "flagged_count": len(claim["flagged_phrases"]),
            "truncated": truncated,
        }
        if not claim["valid"]:
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("answers.claim_guard_flagged")
        _record_gen("completed", full_answer, "passed" if claim["valid"] else "flagged")
        _record_usage(int(duration_ms), full_answer)

        if is_provisional:
            await send_ws_event(session_id, {
                "protocol_version": 1,
                "event": "answer.provisional.updated",
                "session_id": session_id,
                "question_id": question_id,
                "question_version": active_q_v,
                "generation_id": answer_id,
                "generation_version": version,
                "payload": {
                    "full_text": full_answer,
                    "tokens": max(1, len(full_answer) // 4),
                    "duration_ms": duration_ms,
                    "validation": validation,
                }
            }, client_ws=client_ws)
        else:
            await send_ws_event(session_id, {
                "protocol_version": 1,
                "event": "answer.final.completed",
                "session_id": session_id,
                "question_id": question_id,
                "question_version": active_q_v,
                "prediction_id": prediction_id,
                "generation_id": answer_id,
                "answer_id": answer_id,
                "generation_version": version,
                "payload": {
                    "full_text": full_answer,
                    "tokens": max(1, len(full_answer) // 4),
                    "duration_ms": duration_ms,
                    "model_resolved": resolved_model,
                    "validation": validation,
                }
            }, client_ws=client_ws)

        # Decoupled persistence: save finalized QA exchange to PostgreSQL WITH DISTRIBUTED ATOMIC VERSION GUARD
        if full_answer and not is_provisional:
            async def _persist_qa(target_version: int, target_prediction_id: str, target_answer_id: str):
                try:
                    # ATOMIC CHECK 1: Ensure Valkey generation version is STILL current across all workers
                    _, active_redis_v = await ValkeySessionCoordinator.get_state(session_id)
                    if (active_redis_v > 0 and active_redis_v != target_version) or _generation_versions.get(session_id, 0) != target_version:
                        logger.info(f"[WS:Persist] Multi-worker atomic guard rejected stale QA persist v{target_version} (valkey_active={active_redis_v})")
                        return

                    from app.db.database import SessionLocal
                    from app.db.repositories import QARepository
                    async with SessionLocal() as db:
                        # ATOMIC CHECK 2: Re-verify right before committing transaction
                        _, active_redis_v2 = await ValkeySessionCoordinator.get_state(session_id)
                        if (active_redis_v2 > 0 and active_redis_v2 != target_version) or _generation_versions.get(session_id, 0) != target_version:
                            logger.info(f"[WS:Persist] Multi-worker race detected! Discarding commit for superseded v{target_version}")
                            return

                        qa_repo = QARepository(db)
                        await qa_repo.create(
                            session_id=uuid.UUID(session_id) if len(session_id) == 36 else uuid.uuid4(),
                            question=question,
                            answer=full_answer,
                            source_type=source_type
                        )
                        # conversation_turns (LLD #12/#29): one durable row per finalized Q/A turn.
                        from sqlalchemy import func, select
                        from app.db.models import ConversationTurn
                        n_turns = (await db.execute(
                            select(func.count(ConversationTurn.id)).where(ConversationTurn.session_id == session_id)
                        )).scalar() or 0
                        db.add(ConversationTurn(
                            session_id=session_id,
                            tenant_id=gen_meta.get("user_id"),
                            turn_index=int(n_turns) + 1,
                            question_id=question_id,
                            final_question=question,
                            final_answer=full_answer,
                            generation_id=target_answer_id,
                            intent=(str(gen_meta["intent"])[:100] if gen_meta.get("intent") else None),
                            latency_ms=int(duration_ms),
                            resolution_json=json.dumps(gen_meta["resolution"]) if gen_meta.get("resolution") else None,
                        ))
                        await db.commit()
                        logger.info(f"[WS:Persist] Atomically committed QA exchange for answer {target_answer_id} v{target_version}")
                except Exception as p_err:
                    logger.warning(f"Error persisting QA to DB: {p_err}")

            asyncio.create_task(_persist_qa(version, prediction_id, answer_id))

    except asyncio.CancelledError:
        _record_gen("cancelled")
        logger.info(f"[WS] Generation task {prediction_id} v{version} cancelled successfully.")
    except Exception as e:
        _record_gen("failed")
        # No QA row on failure (QA persistence only runs after a completed final stream); the
        # answer_generations row records status=failed.
        # The client gets a structured, content-free error; internal exception text stays in server logs.
        from app.services.ai_service import LLMUnavailableError, LLMStreamInterruptedError
        from app.core.context import get_trace_id
        if isinstance(e, (LLMUnavailableError, LLMStreamInterruptedError)):
            code, message = e.code, "No AI model is available to finish this answer. Please retry."
            logger.warning(f"[WS] Generation {answer_id} v{version} failed: {code}")
        else:
            code, message = "GENERATION_FAILED", "Answer generation failed. Please retry."
            logger.error(f"[WS] Error in stream_answer_over_websocket: {e}", exc_info=True)
        try:
            await send_ws_event(session_id, {
                "protocol_version": 1,
                "event": "error",
                "type": "error",
                "session_id": session_id,
                "question_id": question_id,
                "generation_id": answer_id,
                "generation_version": version,
                "code": code,
                "message": message,
                "retryable": True,
                "trace_id": get_trace_id() or None,
                "payload": {"code": code, "message": message, "retryable": True},
            }, client_ws=client_ws)
        except Exception:
            pass


async def run_background_pipeline(session_id: str, transcript_text: str, client_ws: WebSocket, pause_duration: float = 0.0):
    now = time.time()
    # Throttle: only run pipeline at most once every 400ms per session
    last_time = _last_run_time.get(session_id, 0)
    if now - last_time < 0.4:
        return

    # Check if there is a running task. Let it finish rather than thrashing/cancelling constantly
    if session_id in _active_analysis_tasks:
        old_task = _active_analysis_tasks[session_id]
        if not old_task.done():
            # Let the active task finish to write context to Redis
            return
        # Clean up completed task to prevent memory leak
        del _active_analysis_tasks[session_id]

    _last_run_time[session_id] = now
    # Start the new task
    task = asyncio.create_task(_process_pipeline(session_id, transcript_text, client_ws, pause_duration))
    _active_analysis_tasks[session_id] = task

    # Auto-remove from map when done to prevent unbounded memory growth
    def _cleanup_task(t: asyncio.Task):
        _active_analysis_tasks.pop(session_id, None)
    task.add_done_callback(_cleanup_task)

async def _process_pipeline(session_id: str, transcript_text: str, client_ws: WebSocket, pause_duration: float = 0.0):
    start_time = time.time()
    try:
        # Load previous state from Redis
        prev_state_name = "WAITING"
        cached_session = await redis_cache.get_session_state(session_id)
        
        # Skip processing if transcript is too short
        word_count = len(transcript_text.split())
        if word_count < 4:
            return

        if cached_session:
            prev_state_name = cached_session.get("state", "WAITING")
            
        # 1. Transcript Analysis (Synchronous call)
        t_start = time.time()
        analysis = transcript_engine.analyze(
            raw_transcript=transcript_text,
            previous_state=prev_state_name,
            pause_duration=pause_duration
        )
        t_duration = time.time() - t_start
        
        # 2. Context Orchestration (REDIS-ONLY FAST PATH)
        c_start = time.time()
        context = None

        # If cache exists, has metadata loaded, AND jd_context is present, use Redis directly (0 DB queries)
        # Note: jd_context guard prevents the silent "None loaded." fallback from a partial first-run write
        if cached_session and cached_session.get("metadata_loaded") and cached_session.get("jd_context"):
            context = {
                "resume_context": cached_session.get("resume_context", "None loaded."),
                "knowledge_context": cached_session.get("knowledge_context", "None loaded."),
                "jd_context": cached_session.get("jd_context", "None loaded."),
                "previous_context": cached_session.get("previous_context", "None."),
                "reasoning_focus": cached_session.get("reasoning_focus", "General technical review and validation.")
            }
        else:
            # Fallback/First Run: Load from Postgres once and cache in Redis session state
            async for db in get_db():
                user_id = None
                session_jd_id = None
                resume_content = None
                knowledge_content = None
                
                try:
                    from app.db.models import Session
                    is_valid_uuid = False
                    session_uuid = None
                    if isinstance(session_id, uuid.UUID):
                        is_valid_uuid = True
                        session_uuid = session_id
                    elif isinstance(session_id, str):
                        try:
                            session_uuid = uuid.UUID(session_id)
                            is_valid_uuid = True
                        except ValueError:
                            pass
                            
                    if is_valid_uuid and session_uuid:
                        db_session = await db.get(Session, session_uuid)
                        if db_session:
                            user_id = db_session.user_id
                            session_jd_id = db_session.job_description_id
                            resume_content = None  # Session has no resume/knowledge columns; the orchestrator loads them by user_id
                            knowledge_content = None
                except Exception as db_err:
                    logger.warning(f"Database error reading session in pipeline: {db_err}")
                    
                context = await context_orchestrator.prepare_context(
                    session_id=uuid.UUID(session_id) if isinstance(session_id, str) and len(session_id) == 36 else None,
                    user_id=user_id,
                    db=db,
                    keywords=analysis["keywords"],
                    technologies=analysis["technologies"],
                    resume_content=resume_content,
                    knowledge_content=knowledge_content,
                    session_jd_id=session_jd_id
                )
                
                # Update cached session state with metadata and context so future runs bypass DB
                if cached_session is None:
                    cached_session = {}
                cached_session.update({
                    "metadata_loaded": True,
                    "resume_context": context["resume_context"],
                    "knowledge_context": context["knowledge_context"],
                    # FIX #1: jd_context was missing — silently fell back to "None loaded." every session
                    "jd_context": context["jd_context"],
                    "previous_context": context["previous_context"],
                    "reasoning_focus": context["reasoning_focus"]
                })
                await redis_cache.set_session_state(session_id, cached_session)
                break
                
        c_duration = time.time() - c_start
        
        # 3. As Assembled Prompt and Cache Update
        p_start = time.time()
        await prompt_builder.update_session_prompt(session_id, analysis, context or {}, transcript_text)
        p_duration = time.time() - p_start
        
        # Send live state updates back to browser socket client
        try:
            await _send_ws_event(client_ws, session_id, {
                "type": "pipeline_update",
                "state": analysis["state"],
                "prediction": analysis["prediction"],
                "ready_for_answer": analysis["ready_for_answer"],
                "confidence": analysis["confidence"],
                "intent": analysis["intent"],
                "category": analysis["category"],
                "technologies": analysis["technologies"]
            })
        except Exception as ws_err:
            logger.warning(f"Failed to send pipeline_update to client WS: {ws_err}")
            
        total_duration = time.time() - start_time
        logger.info(
            f"[Pipeline] Assembled background prompt for session {session_id} in {total_duration:.4f}s. "
            f"Analysis: {t_duration*1000:.2f}ms, Context: {c_duration*1000:.2f}ms, Prompt: {p_duration*1000:.2f}ms"
        )
    except asyncio.CancelledError:
        logger.debug(f"Analysis task for session {session_id} was cancelled.")
    except Exception as e:
        logger.error(f"Error running background pipeline: {e}", exc_info=True)

async def _session_is_software(session_id: str) -> bool:
    """Role-aware vocabulary needs the session's role; the web app only sends the session id."""
    try:
        sid = uuid.UUID(session_id)
    except (ValueError, TypeError):
        return False
    try:
        from app.db import database
        from app.db.models import Session as SessionModel
        if database.SessionLocal is None:
            return False
        async with database.SessionLocal() as db:
            s = await db.get(SessionModel, sid)
            return s is not None and is_software_role(s.role_name, s.session_name)
    except Exception as e:
        logger.debug(f"Role lookup failed for session {session_id}: {e}")
        return False


def _anonymous_ws_allowed() -> bool:
    """Credential-less sockets only in local/test dev with WS_REQUIRE_AUTH off. Never in staging/prod."""
    env = (getattr(settings, "ENVIRONMENT", "local") or "local").lower()
    return env in ("local", "test") and not getattr(settings, "WS_REQUIRE_AUTH", False)


async def validate_ws_handshake(client_ws: WebSocket, session_id: str) -> Optional[dict]:
    """
    Validates the WebSocket upgrade before any audio is accepted. Fails closed:
    - Origin must be allowed (production/staging, when an Origin header is present)
    - session_id must be a UUID of an existing, non-ended session
    - the caller must authenticate (one-time ticket or JWT) and own the session
    Returns the principal dict on success, or None if rejected.
    """
    origin = client_ws.headers.get("origin")
    if origin and getattr(settings, "ENVIRONMENT", "local") in ("production", "staging"):
        allowed_origins = settings.get_cors_origins()
        if "*" not in allowed_origins and origin not in allowed_origins:
            logger.warning(f"[WS:Auth] Rejected disallowed Origin for session {session_id}")
            return None

    try:
        sid_uuid = uuid.UUID(session_id)
    except (ValueError, TypeError):
        logger.warning("[WS:Auth] Rejected handshake with non-UUID session id")
        return None

    async def _check_session_active(uid: Optional[str]) -> bool:
        """The session must exist, not be ended, and belong to uid. Any lookup error rejects."""
        try:
            async with db_module.SessionLocal() as db:
                from app.db.models import Session as SessionModel
                sess = await db.get(SessionModel, sid_uuid)
        except Exception as db_err:
            logger.warning(f"[WS:Auth] Session lookup failed for {session_id}; rejecting: {type(db_err).__name__}")
            return False
        if sess is None:
            logger.warning(f"[WS:Auth] Rejected handshake for unknown session {session_id}")
            return False
        if (sess.status or "").lower() in ("ended", "completed"):
            logger.warning(f"[WS:Auth] Rejected handshake for ended session {session_id}")
            return False
        if uid is None:
            return _anonymous_ws_allowed()
        if sess.user_id is None:
            # Legacy ownerless session: only reachable in local dev, never by an authenticated stranger in prod
            return _anonymous_ws_allowed()
        if str(sess.user_id) != uid:
            logger.warning(f"[WS:Auth] Ownership mismatch for session {session_id}")
            return False
        return True

    ticket = client_ws.query_params.get("ticket")
    if ticket:
        ticket_data = await ValkeySessionCoordinator.consume_ws_ticket(ticket, expected_session_id=str(sid_uuid))
        if not ticket_data or not ticket_data.get("user_id"):
            logger.warning(f"[WS:Auth] Invalid or expired ticket for session {session_id}")
            return None
        if not await _check_session_active(ticket_data.get("user_id")):
            return None
        return ticket_data

    auth_header = client_ws.headers.get("authorization")
    token_param = client_ws.query_params.get("token")
    if auth_header or token_param:
        raw_token = (auth_header.replace("Bearer ", "") if auth_header else (token_param or "")).strip()
        try:
            from app.core.security import decode_token_claims, is_token_revoked
            claims = decode_token_claims(raw_token)
        except Exception as e:
            logger.warning(f"[WS:Auth] Invalid JWT on handshake for session {session_id}: {type(e).__name__}")
            return None
        if not claims or not claims.get("sub"):
            logger.warning(f"[WS:Auth] Invalid JWT on handshake for session {session_id}")
            return None
        if await is_token_revoked(claims.get("jti")):
            logger.warning(f"[WS:Auth] Rejected revoked JWT for session {session_id}")
            return None
        user_id = claims.get("sub")
        if not await _check_session_active(user_id):
            return None
        return {"user_id": user_id, "session_id": str(sid_uuid)}

    if not _anonymous_ws_allowed():
        logger.warning(f"[WS:Auth] Missing credentials for session {session_id}")
        return None
    if not await _check_session_active(None):
        return None
    return {"user_id": None, "session_id": str(sid_uuid)}


async def _record_question_event(session_id: str, question_id: str, question_version: int, text: str, status: str, confidence: float = 1.0) -> None:
    """question_events lifecycle (LLD #12/#25): each (re)interpretation is a durable versioned row."""
    try:
        from app.db.database import SessionLocal
        from app.db.models import QuestionEvent
        if SessionLocal is None or not text:
            return
        async with SessionLocal() as db:
            db.add(QuestionEvent(session_id=session_id, question_id=question_id, question_version=question_version or 0,
                                 status=status, question_text=text, confidence=confidence))
            await db.commit()
    except Exception as e:
        logger.debug(f"[WS] question_events write skipped ({type(e).__name__})")


async def _record_prediction(session_id: str, prediction_id: str, question: str, confidence: float) -> None:
    """question_predictions (LLD #12/#24): every previewed speculative question, for survival-rate tracking."""
    try:
        import hashlib
        from app.db.database import SessionLocal
        from app.db.models import QuestionPrediction
        if SessionLocal is None or not question:
            return
        async with SessionLocal() as db:
            db.add(QuestionPrediction(
                prediction_id=prediction_id, session_id=session_id, question_id="default",
                predicted_question=question, confidence=float(confidence or 0.0),
                fingerprint=hashlib.sha256(question.strip().lower().encode("utf-8")).hexdigest(),
            ))
            await db.commit()
    except Exception as e:
        logger.debug(f"[WS] question_predictions write skipped ({type(e).__name__})")


async def _mark_prediction_promoted(session_id: str, prediction_id: Optional[str], question_id: str) -> None:
    """A client answer.request that echoes a preview's prediction_id promotes that prediction."""
    if not prediction_id:
        return
    try:
        from sqlalchemy import update
        from app.db.database import SessionLocal
        from app.db.models import QuestionPrediction
        if SessionLocal is None:
            return
        async with SessionLocal() as db:
            await db.execute(update(QuestionPrediction).where(
                QuestionPrediction.session_id == session_id, QuestionPrediction.prediction_id == prediction_id,
            ).values(was_promoted=True, question_id=question_id))
            await db.commit()
    except Exception as e:
        logger.debug(f"[WS] prediction promotion skipped ({type(e).__name__})")


async def _send_question_preview(client_ws: WebSocket, session_id: str, pred: dict) -> None:
    prediction_id = str(uuid.uuid4())
    asyncio.create_task(_record_prediction(session_id, prediction_id, pred["question"], pred.get("confidence", 0.0)))
    await _send_ws_event(client_ws, session_id, {
        "protocol_version": 1,
        "event": "question.preview",
        "type": "predictive_preview",
        "session_id": session_id,
        "prediction_id": prediction_id,
        "predicted_question": pred["question"],
        "confidence": pred["confidence"],
        "category": pred["category"],
        "intent": pred["intent"],
        "payload": {"prediction_id": prediction_id, "predicted_question": pred["question"],
                    "confidence": pred["confidence"]},
    })


async def _persist_gap(session_id: str, principal: Optional[dict], reason: str) -> Optional[Any]:
    """Durable discontinuity record (LLD #20). Never invents words: raw_text stays empty."""
    try:
        from app.db.database import SessionLocal
        from app.db.models import TranscriptSegment
        if SessionLocal is None:
            return None
        async with SessionLocal() as db:
            seg = TranscriptSegment(
                session_id=session_id,
                tenant_id=str(principal.get("user_id")) if principal and principal.get("user_id") else None,
                sequence=_session_sequences.get(session_id, 0),
                speaker="system",
                raw_text="",
                corrected_text=None,
                confidence=0.0,
                is_final=True,
                speech_final=True,
                processor_version="asr-gap:v1",
                is_gap=True,
                gap_reason=reason[:120],
            )
            db.add(seg)
            await db.commit()
            return seg.id
    except Exception as e:
        logger.warning(f"[ASR gap] persist failed for session {session_id}: {type(e).__name__}")
        return None


async def _close_gap(gap_id: Any, started_at: float) -> None:
    if gap_id is None:
        return
    try:
        from app.db.database import SessionLocal
        from app.db.models import TranscriptSegment
        if SessionLocal is None:
            return
        async with SessionLocal() as db:
            seg = await db.get(TranscriptSegment, gap_id)
            if seg is not None:
                seg.duration_seconds = round(time.time() - started_at, 3)
                await db.commit()
    except Exception as e:
        logger.debug(f"[ASR gap] close failed: {type(e).__name__}")


class LiveSessionMeter:
    """Meters connected live time per session against the user's server-side entitlement.

    Block k (LIVE_TOKEN_BLOCK_COST tokens for LIVE_TOKEN_BLOCK_MINUTES) is charged once the
    session's metered time reaches k blocks; block 0 at start. Metered seconds live in Valkey
    (`rm:session:{id}:metered_s`) and charges in token_ledger (unique per session+block), so
    reconnects, drains and other workers continue the same meter instead of charging again.
    In "shadow" mode a failed charge is only logged and counted; in "enforce" it ends the session.
    """
    TICK_S = 30

    def __init__(self, user_id: str, session_id: str):
        self.user_id, self.session_id = user_id, session_id
        self.key = f"rm:session:{session_id}:metered_s"
        self.paid = 0
        self.unlimited = False
        self._last = time.monotonic()

    async def _charge_next(self) -> bool:
        from app.db import database
        from app.services import entitlements as ent
        from app.core.telemetry import metrics_registry
        async with database.SessionLocal() as db:
            res = await ent.charge_live_block(db, self.user_id, self.session_id, self.paid)
        if res.reason == "unlimited":
            self.unlimited = True
            return True
        if res.ok:
            self.paid += 1
            metrics_registry.incr("entitlement.blocks_charged" if res.reason == "charged" else "entitlement.blocks_reused")
            return True
        metrics_registry.incr("entitlement.insufficient_tokens")
        logger.info(f"[Entitlement] {ent.mode()}: insufficient tokens user_id={self.user_id} block={self.paid}")
        if ent.mode() == "shadow":
            # Shadow never blocks: count the block as unpaid and move on, so the next attempt is
            # the next half hour, not every tick.
            self.paid += 1
        return False

    async def open(self) -> bool:
        """Charge whatever is due at connect (block 0 for a new session). False = not entitled."""
        from app.db import database
        from app.services import entitlements as ent
        try:
            async with database.SessionLocal() as db:
                self.paid = await ent.paid_blocks(db, self.session_id)
            used = int(await redis_cache._get(self.key) or 0)
            if used >= ent.block_due_at(self.paid):
                return await self._charge_next()
            return True
        except Exception as e:
            # Billing must not take the live path down: fail open, but loudly.
            logger.error(f"[Entitlement] check failed ({type(e).__name__}); allowing session")
            return True

    async def flush(self) -> int:
        now = time.monotonic()
        elapsed, self._last = now - self._last, now
        if elapsed < 1:
            return int(await redis_cache._get(self.key) or 0)
        return await redis_cache._incr_by(self.key, int(round(elapsed)), ttl=2 * 86400)

    async def run(self, client_ws: WebSocket) -> None:
        from app.services import entitlements as ent
        while True:
            await asyncio.sleep(self.TICK_S)
            if self.unlimited:
                await self.flush()
                continue
            try:
                used = await self.flush()
                if used < ent.block_due_at(self.paid) or await self._charge_next():
                    continue
            except Exception as e:
                logger.error(f"[Entitlement] meter tick failed ({type(e).__name__})")
                continue
            if ent.mode() != "enforce":
                continue
            try:
                await client_ws.send_json({
                    "protocol_version": 1, "event": "error", "type": "error", "session_id": self.session_id,
                    "code": "TOKENS_EXHAUSTED", "retryable": False,
                    "message": "Your session tokens are used up. Top up or upgrade to continue.",
                    "payload": {"code": "TOKENS_EXHAUSTED", "retryable": False},
                })
                await client_ws.close(code=4402, reason="Session tokens used up")
            except Exception:
                pass
            return


async def reject_ws(client_ws: WebSocket, code: int, reason: str) -> None:
    """Refuse a socket so the client actually sees `code` (LLD #44).

    Closing before accept() makes Starlette answer the HTTP upgrade with 403, and browsers then
    report close code 1006 with no reason, so the client cannot tell "log in again" (4401) from
    "too many sockets" (4429) or "restarting" (1012). Accept first, then close with the code.
    """
    from starlette.websockets import WebSocketState
    try:
        if getattr(client_ws, "client_state", None) == WebSocketState.CONNECTING:
            await client_ws.accept()
        await client_ws.close(code=code, reason=reason)
    except Exception as e:
        logger.debug(f"[WS] reject close failed: {type(e).__name__}")


async def run_websocket_proxy(client_ws: WebSocket, session_id: str):
    if _draining:
        await reject_ws(client_ws, 1012, "Server restarting")
        return
    # Auth runs on the handshake before accept(); no audio is read from an unauthenticated socket.
    principal = await validate_ws_handshake(client_ws, session_id)
    if principal is None:
        await reject_ws(client_ws, 4401, "Unauthorized WebSocket handshake")
        return

    # LLD #60 quotas, per plan (plan_limits table; NULL falls back to the global settings):
    # concurrent live sockets, one socket's lifetime, daily live-audio minutes, daily answers.
    from app.services import plan_limits as plan_quota
    user_id = principal.get("user_id")
    limits = await plan_quota.limits_for_user(user_id)
    principal["limits"] = limits
    audio_left = await plan_quota.audio_seconds_remaining(user_id, limits)
    if audio_left is not None and audio_left <= 0:
        await reject_ws(client_ws, 4430, "Daily live-audio limit reached for this plan")
        return

    # Entitlement (option A): the server decides whether this user may run live time, and meters it.
    from app.services import entitlements as ent
    meter: Optional[LiveSessionMeter] = None
    if user_id and ent.mode() != "off":
        meter = LiveSessionMeter(str(user_id), session_id)
        if not await meter.open() and ent.mode() == "enforce":
            await reject_ws(client_ws, 4402, "Not enough session tokens. Top up or upgrade to continue.")
            return
    if user_id and not await redis_cache.acquire_user_ws_slot(
        str(user_id), limits.concurrent_sockets, ttl_seconds=limits.session_seconds + 600
    ):
        await reject_ws(client_ws, 4429, "Too many live connections for this account")
        return

    run_for = limits.session_seconds if audio_left is None else min(limits.session_seconds, audio_left)
    daily_cap_hit = audio_left is not None and audio_left < limits.session_seconds

    async def _duration_watchdog():
        await asyncio.sleep(run_for)
        code, close_code, message = (
            ("DAILY_AUDIO_LIMIT", 4430, "Daily live-audio limit for this plan reached.")
            if daily_cap_hit else
            ("SESSION_DURATION_LIMIT", 4408, "Live session reached its maximum length. Reconnect to continue.")
        )
        try:
            await client_ws.send_json({
                "protocol_version": 1, "event": "error", "type": "error", "session_id": session_id,
                "code": code, "retryable": not daily_cap_hit, "message": message,
            })
            await client_ws.close(code=close_code, reason=message[:120])
        except Exception:
            pass

    started = time.monotonic()
    watchdog = asyncio.create_task(_duration_watchdog())
    meter_task = asyncio.create_task(meter.run(client_ws)) if meter is not None else None
    try:
        await _run_websocket_proxy_inner(client_ws, session_id, principal)
    finally:
        watchdog.cancel()
        if meter_task is not None:
            meter_task.cancel()
            if meter is not None:
                await meter.flush()
        if user_id:
            await redis_cache.release_user_ws_slot(str(user_id))
            await plan_quota.record_audio_seconds(user_id, time.monotonic() - started)


async def _run_websocket_proxy_inner(client_ws: WebSocket, session_id: str, principal: dict):
    await client_ws.accept()

    # Dedicated Single-Writer Outbound Queue with Priority Coalescing
    outbound_queue = PriorityOutboundQueue(maxsize=150)
    _outbound_queues[session_id] = outbound_queue

    async def dedicated_writer_loop():
        """Single dedicated coroutine to sequentially write all frames to client_ws with bounded backpressure."""
        try:
            while True:
                payload = await outbound_queue.get()
                if payload is None:
                    break
                try:
                    await client_ws.send_json(payload)
                except Exception as ws_write_err:
                    logger.debug(f"[WS:Writer] Write error: {ws_write_err}")
                    break
                finally:
                    outbound_queue.task_done()
        except asyncio.CancelledError:
            pass

    writer_task = asyncio.create_task(dedicated_writer_loop())
    await resume_from_drain_checkpoint(session_id)

    # Extract language from query params (e.g. ?language=hi or ?lang=te)
    requested_lang = (
        client_ws.query_params.get('language') or 
        client_ws.query_params.get('lang') or 
        'en'
    ).strip()

    software = await _session_is_software(session_id)
    # Audio format: the web app sends webm/opus (no params); the desktop sends raw PCM and says so
    # with ?encoding=linear16&sample_rate=16000. Values outside the allow-list fall back to containerized.
    raw_audio = parse_raw_audio_format(
        client_ws.query_params.get('encoding'), client_ws.query_params.get('sample_rate')
    )
    dg_url = DeepgramService.get_websocket_url(
        language=requested_lang, keyterms=keyterms(software), audio_format=raw_audio
    )
    client_id = str(uuid.uuid4())
    # Track this active socket connection in Redis
    await redis_cache.track_websocket(session_id, client_id, register=True)

    # Client can force provider via query parameter ?provider=deepgram or ?provider=speechmatics
    requested_provider = (client_ws.query_params.get('provider') or client_ws.query_params.get('engine') or '').lower()
    if requested_provider == 'deepgram':
        use_speechmatics = False
    elif requested_provider in ('speechmatics', 'sm'):
        use_speechmatics = True
    else:
        use_speechmatics = settings.USE_SPEECHMATICS
    
    if use_speechmatics:
        sm_url = "wss://eu.rt.speechmatics.com/v2"
        headers = {
            "Authorization": f"Bearer {settings.SPEECHMATICS_API_KEY}"
        }
        await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Connecting to Speechmatics"})
        try:
            async with websockets.connect(
                sm_url,
                additional_headers=headers,
                max_size=10_000_000,
            ) as sm_ws:
                logger.info(f"Connected to Speechmatics WebSocket for session {session_id} successfully.")
                
                # Send StartRecognition configuration message
                sm_lang = requested_lang.split("-")[0].lower() if requested_lang else "en"
                start_msg = {
                    "message": "StartRecognition",
                    "audio_format": (
                        {"type": "raw", "encoding": "pcm_s16le", "sample_rate": raw_audio["sample_rate"]}
                        if raw_audio else {"type": "file"}
                    ),
                    "transcription_config": {
                        "language": sm_lang,
                        "operating_point": "enhanced",
                        "enable_partials": True
                    }
                }
                await sm_ws.send(json.dumps(start_msg))
                await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Listening"})
                
                async def browser_to_speechmatics():
                    try:
                        while True:
                            msg = await client_ws.receive()
                            if "bytes" in msg and msg["bytes"]:
                                await sm_ws.send(msg["bytes"])
                            elif "text" in msg and msg["text"]:
                                pass
                    except WebSocketDisconnect:
                        pass
                    except Exception as e:
                        logger.debug(f"Browser connection closed or error: {e}")
                        
                async def speechmatics_to_browser():
                    async for raw in sm_ws:
                        try:
                            data = json.loads(raw)
                        except Exception:
                            continue
                            
                        sm_norm = normalize_speechmatics_event(data)
                        if sm_norm is not None:
                            transcript = correct_transcript(sm_norm.raw_text, software)
                            is_final = sm_norm.is_final
                            speech_final = sm_norm.speech_final

                            # Predictive Question Engine: Live speculation on interim speech tokens
                            if not is_final and len(transcript.split()) >= 3:
                                try:
                                    from app.services.predictive_engine import predictive_engine
                                    pred = predictive_engine.predict_from_interim(transcript)
                                    if pred.get("predicted") and pred.get("confidence", 0) >= 0.50:
                                        await _send_question_preview(client_ws, session_id, pred)
                                except Exception as pred_err:
                                    logger.debug(f"[PredictivePreview] Skipped interim speculation: {pred_err}")

                            logger.info(f"[Speechmatics] Session {session_id} - chars={len(transcript)}, is_final={is_final}")

                            if is_final:
                                current = await redis_cache.get_transcript(session_id) or ""
                                updated = f"{current} {transcript}".strip()
                                await redis_cache.set_transcript(session_id, updated)

                                # Compute real pause duration from inter-transcript gap
                                now_ts = time.time()
                                last_ts = _last_transcript_time.get(session_id, now_ts)
                                actual_pause = now_ts - last_ts
                                _last_transcript_time[session_id] = now_ts

                                asyncio.create_task(run_background_pipeline(session_id, updated, client_ws, actual_pause))

                            await _send_ws_event(client_ws, session_id, {
                                "protocol_version": 1,
                                "event": "transcript.final" if is_final else "transcript.partial",
                                "type": "transcript",
                                "session_id": session_id,
                                "text": transcript,
                                "is_final": is_final,
                                "speech_final": speech_final,
                            })

                await asyncio.gather(browser_to_speechmatics(), speechmatics_to_browser())
                return
        except Exception as sm_err:
            logger.error(f"Speechmatics connection failed: {sm_err}. Falling back to Deepgram...")
            await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Speechmatics failed, falling back to Deepgram"})

    reconnect_mgr = ASRReconnectManager(max_retries=3)
    open_gap: Optional[Tuple[Any, float]] = None  # (gap segment id, started_at) while ASR is disconnected
    try:
        while True:
            try:
                async with websockets.connect(
                    dg_url,
                    additional_headers=DeepgramService.get_auth_headers(),
                    max_size=10_000_000,
                ) as dg_ws:
                    reconnect_mgr.reset()
                    if open_gap is not None:
                        gap_id, gap_started = open_gap
                        await _close_gap(gap_id, gap_started)
                        open_gap = None
                    logger.info(f"Connected to Deepgram WebSocket for session {session_id} successfully.")
                    await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Listening"})

                    async def browser_to_deepgram():
                        audio_validator = AudioFrameValidator()
                        try:
                            while True:
                                msg = await client_ws.receive()
                                if "bytes" in msg and msg["bytes"]:
                                    val_res = audio_validator.validate_frame(msg["bytes"])
                                    if not val_res.valid:
                                        logger.debug(f"[AudioValidator] Dropping invalid frame in {session_id}: {val_res.reason}")
                                        continue
                                    await dg_ws.send(msg["bytes"])
                                elif "text" in msg and msg["text"]:
                                    try:
                                        data = json.loads(msg["text"])
                                        if isinstance(data, dict):
                                            evt_name = data.get("event") or data.get("type") or data.get("action", "")

                                            # 1. Answer Request over WebSocket (Unified Gateway)
                                            if evt_name in ("answer.request", "request_answer"):
                                                from app.services import plan_limits as plan_quota
                                                if not await plan_quota.consume_answer(
                                                    principal.get("user_id"), principal.get("limits") or plan_quota.PlanLimits("*")
                                                ):
                                                    await send_ws_event(session_id, {
                                                        "protocol_version": 1, "event": "error", "session_id": session_id,
                                                        "code": "DAILY_ANSWER_LIMIT", "retryable": False,
                                                        "message": "Daily answer limit for this plan reached.",
                                                        "payload": {"code": "DAILY_ANSWER_LIMIT", "retryable": False},
                                                    }, client_ws=client_ws)
                                                    continue
                                                question_text = data.get("question") or ""
                                                model_req = data.get("model")
                                                q_id = data.get("question_id") or "default"
                                                pred_id = data.get("prediction_id") or str(uuid.uuid4())
                                                ans_id = data.get("answer_id") or str(uuid.uuid4())
                                                _, curr_ver = await ValkeySessionCoordinator.bump_question_version(session_id, question_id=q_id)
                                                asyncio.create_task(_record_question_event(session_id, q_id, curr_ver, question_text, "finalized"))
                                                asyncio.create_task(_mark_prediction_promoted(session_id, data.get("prediction_id"), q_id))
                                                _generation_versions[session_id] = curr_ver

                                                # Cancel any previously running answer generation for this session
                                                if session_id in _active_generation_tasks:
                                                    old_gen = _active_generation_tasks.pop(session_id, None)
                                                    if old_gen and not old_gen.done():
                                                        old_gen.cancel()

                                                gen_task = asyncio.create_task(
                                                    stream_answer_over_websocket(
                                                        session_id=session_id,
                                                        question=question_text,
                                                        model=model_req,
                                                        client_ws=client_ws,
                                                        prediction_id=pred_id,
                                                        version=curr_ver,
                                                        source_type=data.get("source_type", "transcript"),
                                                        answer_id=ans_id,
                                                        question_id=q_id,
                                                    )
                                                )
                                                _active_generation_tasks[session_id] = gen_task
                                                await _send_ws_event(client_ws, session_id, {
                                                    "protocol_version": 1,
                                                    "event_id": str(uuid.uuid4()),
                                                    "event": "ack",
                                                    "reply_to": "answer.request",
                                                    "status": "started",
                                                    "answer_id": ans_id,
                                                    "prediction_id": pred_id,
                                                    "generation_version": curr_ver
                                                })

                                            # 2. Prediction / Answer Cancellation (LLD v1.3 generation.cancel)
                                            elif evt_name in ("generation.cancel", "prediction.cancel", "answer.cancel", "cancel", "abort", "cancel_stream"):
                                                cancel_q_id = data.get("question_id") or "default"
                                                curr_ver = await ValkeySessionCoordinator.cancel_generation(session_id, data.get("generation_id"), question_id=cancel_q_id)
                                                _generation_versions[session_id] = curr_ver
                                                if session_id in _active_generation_tasks:
                                                    old_gen = _active_generation_tasks.pop(session_id, None)
                                                    if old_gen and not old_gen.done():
                                                        old_gen.cancel()
                                                if session_id in _active_analysis_tasks:
                                                    old_task = _active_analysis_tasks.pop(session_id, None)
                                                    if old_task and not old_task.done():
                                                        old_task.cancel()
                                                await send_ws_event(session_id, {
                                                    "protocol_version": 1,
                                                    "event": "answer.provisional.cancelled",
                                                    "session_id": session_id,
                                                    "prediction_id": data.get("prediction_id"),
                                                    "generation_id": data.get("generation_id"),
                                                    "generation_version": curr_ver,
                                                    "payload": {"reason": data.get("reason", "user_cancelled")}
                                                }, client_ws=client_ws)

                                            # 3. Heartbeat / KeepAlive (LLD v1.3 heartbeat.ping / pong)
                                            elif evt_name in ("heartbeat.ping", "heartbeat", "ping"):
                                                await send_ws_event(session_id, {
                                                    "protocol_version": 1,
                                                    "event": "heartbeat.pong",
                                                    "session_id": session_id,
                                                    "payload": {"timestamp": time.time()}
                                                }, client_ws=client_ws)
                                            elif evt_name == "KeepAlive":
                                                await dg_ws.send(json.dumps({"type": "KeepAlive"}))

                                            # 4. Session Start Acknowledgement (LLD v1.3 session.start)
                                            elif evt_name in ("session.start", "init"):
                                                await send_ws_event(session_id, {
                                                    "protocol_version": 1,
                                                    "event": "ack",
                                                    "reply_to": "session.start",
                                                    "session_id": session_id,
                                                    "payload": {"status": "ready", "session_id": session_id}
                                                }, client_ws=client_ws)
                                    except Exception as text_err:
                                        logger.debug(f"Error parsing client text frame: {text_err}")
                        except WebSocketDisconnect:
                            pass
                        except Exception as e:
                            logger.debug(f"Browser connection closed or error: {e}")
                        finally:
                            # Browser is gone: end the Deepgram stream so deepgram_to_browser (and the gather) finish
                            # instead of the keep-alive holding an orphaned, billed connection open.
                            try:
                                await dg_ws.send(json.dumps({"type": "CloseStream"}))
                                await dg_ws.close()
                            except Exception:
                                pass

                    async def deepgram_to_browser():
                        # Track the accumulated text for the current utterance to avoid Redis duplication
                        current_utterance_parts: list = []
                        seq_counter = 0
                        last_preview_ts = 0.0
                        last_preview_q = ""

                        async for raw in dg_ws:
                            try:
                                data = json.loads(raw)
                            except Exception:
                                continue

                            try:
                                # Handle case where payload is a list or contains a list of events
                                if not isinstance(data, dict):
                                    if isinstance(data, list) and data and isinstance(data[0], dict):
                                        data = data[0]
                                    else:
                                        continue

                                msg_type = data.get("type")

                                # Handle Deepgram UtteranceEnd event (fired when utterance_end_ms silence detected)
                                # This is the most reliable "speaker stopped talking" signal
                                if msg_type == "UtteranceEnd":
                                    logger.debug(f"[Deepgram] Session {session_id} - UtteranceEnd event received")
                                    try:
                                        await _send_ws_event(client_ws, session_id, {
                                            "protocol_version": 1,
                                            "event": "asr.utterance_end",
                                            "type": "utterance_end",
                                            "session_id": session_id,
                                        })
                                    except Exception:
                                        pass
                                    continue

                                # Ignore non-transcript Deepgram lifecycle and VAD events
                                # (e.g. SpeechStarted has channel: [0, 0] which is a list of channel indices, not a channel dict)
                                if msg_type in ("SpeechStarted", "Metadata", "CloseStream", "Flushed"):
                                    logger.debug(f"[Deepgram] Session {session_id} - {msg_type} event received")
                                    continue

                                norm = DeepgramService.normalize_event(data)
                                if not norm:
                                    continue
                                # LLD #19: everything below reads the normalized event, never raw Deepgram fields.
                                dg_req_id = norm.request_id
                                dg_start = (norm.start_ms / 1000.0) if norm.start_ms is not None else None
                                dg_dur = (norm.duration_ms / 1000.0) if norm.duration_ms is not None else None

                                # Context-aware correction with confidence abstention (Item 22)
                                corr_res = correct_transcript_with_confidence(
                                    norm.raw_text,
                                    software,
                                    asr_confidence=norm.confidence,
                                )
                                transcript = corr_res["corrected_text"]

                                # Persist immutable raw transcript segment asynchronously on final segments (Item 21)
                                seq_counter += 1
                                current_seq = seq_counter
                                if norm.is_final:
                                    async def _persist_segment(
                                        raw_t: str,
                                        corr_t: str,
                                        conf: float,
                                        s_final: bool,
                                        proc_ver: str,
                                        seq_num: int,
                                        req_id: Optional[str] = None,
                                        start_s: Optional[float] = None,
                                        dur_s: Optional[float] = None,
                                        corr_reason: Optional[str] = None,
                                        corr_json: Optional[str] = None,
                                    ):
                                        try:
                                            from app.db.database import SessionLocal
                                            from app.db.models import TranscriptSegment
                                            if SessionLocal is None:
                                                return
                                            async with SessionLocal() as db:
                                                db.add(TranscriptSegment(
                                                    session_id=session_id,
                                                    tenant_id=str(principal.get("user_id")) if principal and principal.get("user_id") else None,
                                                    sequence=seq_num,
                                                    raw_text=raw_t,
                                                    corrected_text=corr_t,
                                                    confidence=conf,
                                                    is_final=True,
                                                    speech_final=s_final,
                                                    processor_version=proc_ver,
                                                    request_id=req_id,
                                                    start_seconds=start_s,
                                                    duration_seconds=dur_s,
                                                    correction_reason=corr_reason,
                                                    correction_json=corr_json,
                                                ))
                                                await db.commit()
                                        except Exception as seg_err:
                                            logger.warning(f"[TranscriptSegment] Persist failed for session {session_id}: {seg_err}")
                                    asyncio.create_task(_persist_segment(
                                        norm.raw_text,
                                        transcript,
                                        norm.confidence,
                                        norm.speech_final,
                                        corr_res["processor_version"],
                                        current_seq,
                                        dg_req_id,
                                        float(dg_start) if dg_start is not None else None,
                                        float(dg_dur) if dg_dur is not None else None,
                                        str(corr_res.get("reason") or "")[:120] or None,
                                        json.dumps({
                                            "replacements": corr_res.get("replacements") or [],
                                            "asr_alternatives": norm.alternatives,
                                        }),
                                    ))

                                # Predictive Question Engine: Debounced live speculation on interim speech tokens (Item 24)
                                if not norm.is_final and len(transcript.split()) >= 3:
                                    now_preview = time.time()
                                    if (now_preview - last_preview_ts) >= 0.6:
                                        try:
                                            from app.services.predictive_engine import predictive_engine
                                            pred = predictive_engine.predict_from_interim(transcript)
                                            if pred.get("predicted") and pred.get("confidence", 0) >= 0.50 and pred["question"] != last_preview_q:
                                                last_preview_ts = now_preview
                                                last_preview_q = pred["question"]
                                                await _send_question_preview(client_ws, session_id, pred)
                                        except Exception as pred_err:
                                            logger.debug(f"[PredictivePreview] Skipped interim speculation: {pred_err}")

                                # Properly distinguish the two Deepgram finality signals:
                                # is_final: This segment/endpoint is finalized (can happen multiple times per sentence)
                                # speech_final: The speaker has actually stopped talking (true end of turn)
                                dg_is_final = norm.is_final
                                dg_speech_final = norm.speech_final
                                # Combined: treat as "final" for display purposes only if segment is finalized
                                is_final = dg_is_final
                                # speech_final is the definitive "speaker done" signal
                                speech_final = dg_speech_final

                                logger.info(
                                    f"[Deepgram] Session {session_id} - chars={len(transcript)}, "
                                    f"is_final={dg_is_final}, speech_final={dg_speech_final}"
                                )

                                # Accumulate utterance parts for Redis (only finalized segments)
                                if dg_is_final:
                                    current_utterance_parts.append(transcript)

                                # Only commit to Redis when the speaker truly stops talking (speech_final)
                                # This prevents the same sentence being appended 3-4 times
                                if dg_speech_final and current_utterance_parts:
                                    # Join all finalized segments that formed this utterance
                                    complete_utterance = " ".join(current_utterance_parts).strip()
                                    current = await redis_cache.get_transcript(session_id) or ""
                                    updated = f"{current} {complete_utterance}".strip()
                                    await redis_cache.set_transcript(session_id, updated)
                                    current_utterance_parts.clear()

                                    # Compute real pause duration from inter-transcript gap
                                    now_ts = time.time()
                                    last_ts = _last_transcript_time.get(session_id, now_ts)
                                    actual_pause = now_ts - last_ts
                                    _last_transcript_time[session_id] = now_ts

                                    # Run pipeline on the CURRENT utterance so prediction and intent reflect this question
                                    asyncio.create_task(run_background_pipeline(session_id, complete_utterance, client_ws, actual_pause))
                                elif dg_is_final and not dg_speech_final:
                                    # For non-speech_final is_final segments, still update timestamp
                                    _last_transcript_time[session_id] = time.time()

                                await _send_ws_event(client_ws, session_id, {
                                    "protocol_version": 1,
                                    "event": "transcript.final" if is_final else "transcript.partial",
                                    "type": "transcript",
                                    "session_id": session_id,
                                    "sequence": current_seq,
                                    "text": transcript,
                                    "is_final": is_final,
                                    "speech_final": speech_final,
                                })
                            except Exception as frame_err:
                                logger.warning(f"[Deepgram] Session {session_id} - error processing message: {frame_err}")
                                continue

                    async def deepgram_keepalive():
                        # Deepgram closes the stream (NET-0001) after ~10s without data. The browser only sends
                        # audio while its MediaRecorder runs and never sends KeepAlive, so cover silent gaps here.
                        while True:
                            await asyncio.sleep(5)
                            await dg_ws.send(json.dumps({"type": "KeepAlive"}))

                    keepalive_task = asyncio.create_task(deepgram_keepalive())
                    try:
                        await asyncio.gather(browser_to_deepgram(), deepgram_to_browser())
                        break
                    finally:
                        keepalive_task.cancel()

            except WebSocketDisconnect:
                logger.info(f"WebSocket client disconnected for session {session_id} cleanly.")
                break
            except Exception as exc:
                reconnect_mgr.record_disconnect()
                if reconnect_mgr.can_retry():
                    delay = reconnect_mgr.next_backoff_seconds()
                    gap = reconnect_mgr.create_gap_marker("deepgram", reason=f"asr_disconnected:{type(exc).__name__}")
                    logger.warning(f"Deepgram disconnected for {session_id}; reconnecting in {delay}s ({type(exc).__name__})")
                    if open_gap is None:
                        open_gap = (await _persist_gap(session_id, principal, gap.gap_reason or "asr_disconnected"), time.time())
                    await _send_ws_event(client_ws, session_id, {
                        "protocol_version": 1,
                        "event": "transcript.gap",
                        "type": "status",
                        "session_id": session_id,
                        "payload": {"reason": gap.gap_reason, "provider": "deepgram"},
                        "message": "[ASR reconnecting: transcript may have a gap]",
                        "retry_delay_s": delay,
                    })
                    await asyncio.sleep(delay)
                    continue
                logger.error(f"Deepgram proxy failed after retries: {exc}")
                try:
                    await _send_ws_event(client_ws, session_id, {
                        "protocol_version": 1, "event": "error", "type": "status", "session_id": session_id,
                        "code": "ASR_UNAVAILABLE", "retryable": True,
                        "message": "Transcription service unavailable. Please reconnect.",
                    })
                    await client_ws.close()
                except Exception:
                    pass
                break
    finally:
        writer_task.cancel()
        _outbound_queues.pop(session_id, None)
        await redis_cache.track_websocket(session_id, client_id, register=False)

@router.websocket("/ws/transcribe/{session_id}")
async def transcribe_session_ws(client_ws: WebSocket, session_id: str):
    await run_websocket_proxy(client_ws, session_id)

# Legacy routes without a session id used one fixed id ("default_session" / "legacy-session-id") for
# every caller, so different users shared one outbound queue, transcript and version keys. They now
# refuse the connection; clients must use /ws/audio/{session_id} or /ws/transcribe/{session_id}.
@router.websocket("/ws/transcribe")
async def transcribe_default_ws(client_ws: WebSocket):
    await reject_ws(client_ws, 4404, "Session id required: use /ws/audio/{session_id}")

@router.websocket("/ws/deepgram")
async def legacy_deepgram_ws(client_ws: WebSocket):
    await reject_ws(client_ws, 4404, "Session id required: use /ws/audio/{session_id}")

# Scalable path endpoint (future integrations)
@router.websocket("/ws/audio/{session_id}")
async def session_deepgram_ws(client_ws: WebSocket, session_id: str):
    await run_websocket_proxy(client_ws, session_id)


@router.post("/api/v1/ws/ticket")
async def issue_websocket_ticket(
    session_id: str,
    current_user=Depends(__import__("app.core.deps", fromlist=["get_current_user"]).get_current_user),
    db=Depends(db_module.get_db),
):
    """Issues a short-lived, single-use WebSocket handshake ticket (Item 15)."""
    from fastapi import HTTPException, status as http_status
    from app.core.deps import verify_session_ownership
    try:
        sid_uuid = uuid.UUID(session_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="session_id must be a valid session UUID.")
    # 404 if the session doesn't exist, 403 if it belongs to someone else
    sess = await verify_session_ownership(sid_uuid, current_user, db, allow_anonymous_legacy=False)
    if sess.user_id is None:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="Session has no owner; create a new session.")
    if (sess.status or "").lower() in ("ended", "completed"):
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail="Cannot issue ticket for an ended session.")
    ticket = await ValkeySessionCoordinator.issue_ws_ticket(session_id=str(sid_uuid), user_id=str(current_user.id), ttl_seconds=60)
    return {"ticket": ticket, "expires_in": 60}


_draining = False


async def resume_from_drain_checkpoint(session_id: str) -> Optional[dict]:
    """LLD #55: on reconnect after a drain, continue where the old worker stopped.

    The checkpoint the draining worker wrote carries the last outbound sequence; this worker starts
    above it (so `sequence` never goes backwards for the client) and tells the client what it can
    rely on: the last sequence it was sent and the current question/generation versions. The
    checkpoint is single use. Returns the resume payload, or None if there was nothing to resume."""
    key = f"rm:drain_checkpoint:{session_id}"
    try:
        raw = await redis_cache.getdel(key)  # atomic: two reconnecting workers can't both resume
        if not raw:
            return None
        cp = json.loads(raw)
    except Exception as e:
        logger.debug(f"[WS:Resume] checkpoint unreadable ({type(e).__name__})")
        return None
    last_seq = int(cp.get("seq") or 0)
    if _session_sequences.get(session_id, 0) < last_seq:
        _session_sequences[session_id] = last_seq
    q_v, g_v = await ValkeySessionCoordinator.get_state(session_id)
    payload = {"resumed": True, "last_sequence": last_seq, "drained_at": cp.get("drained_at"),
               "question_version": q_v, "generation_version": g_v}
    await send_ws_event(session_id, {
        "protocol_version": 1, "event": "session.resumed", "session_id": session_id,
        "question_version": q_v, "generation_version": g_v, "payload": payload,
    })
    return payload


async def notify_draining(timeout_s: float = 2.0) -> int:
    """Tell every live client to reconnect elsewhere BEFORE uvicorn starts closing sockets (LLD #55)."""
    global _draining
    _draining = True
    notified = 0
    for sid, q in list(_outbound_queues.items()):
        try:
            await redis_cache.set_cached_item(
                f"rm:drain_checkpoint:{sid}",
                json.dumps({"seq": _session_sequences.get(sid, 0), "drained_at": time.time()}),
                expire_seconds=300,
            )
            if isinstance(q, PriorityOutboundQueue):
                await q.enqueue({
                    "protocol_version": 1, "event": "error", "session_id": sid,
                    "code": "SERVER_DRAINING", "retryable": True,
                    "message": "Server restarting, please reconnect with jitter.",
                })
                notified += 1
        except Exception:
            pass
    # Give the writer loops a moment to flush the notice.
    deadline = time.time() + timeout_s
    while time.time() < deadline and any(
        isinstance(q, PriorityOutboundQueue) and not q._queue.empty() for q in _outbound_queues.values()
    ):
        await asyncio.sleep(0.05)
    return notified


def install_sigterm_drain_notice() -> None:
    """Chain onto uvicorn's SIGTERM handler: notify clients first (<= ~2 s), then let uvicorn shut down."""
    import signal
    try:
        loop = asyncio.get_running_loop()
        previous = signal.getsignal(signal.SIGTERM)
    except Exception:
        return

    def _handler(signum, frame):
        async def _notify_then_exit():
            try:
                await asyncio.wait_for(notify_draining(), timeout=3.0)
            except Exception:
                pass
            if callable(previous):
                previous(signum, frame)

        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_notify_then_exit()))

    try:
        signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):  # not main thread / unsupported platform
        pass


async def graceful_drain_websockets():
    """
    LLD v1.3 Item 55: Graceful shutdown draining.
    Notifies active outbound queues, cancels active generation tasks, and drains cleanly.
    """
    for sid, task in list(_active_generation_tasks.items()):
        if task and not task.done():
            task.cancel()
    _active_generation_tasks.clear()

    for sid, q in list(_outbound_queues.items()):
        try:
            await redis_cache.set_cached_item(
                f"rm:drain_checkpoint:{sid}",
                json.dumps({"seq": _session_sequences.get(sid, 0), "drained_at": time.time()}),
                expire_seconds=300,
            )
            if isinstance(q, PriorityOutboundQueue):
                await q.enqueue({
                    "protocol_version": 1,
                    "event": "error",
                    "session_id": sid,
                    "code": "SERVER_DRAINING",
                    "message": "Server restarting, please reconnect with jitter.",
                })
                await q._queue.put(None)
            else:
                await q.put(None)
        except Exception:
            pass
    _outbound_queues.clear()
