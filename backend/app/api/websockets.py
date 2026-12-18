from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from typing import Optional, Dict, Any, List, Set, Tuple
import asyncio
import json
import re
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
# Issue #69: a session can have two live sockets (mic + speaker). Events go out through the newest one; when it
# closes, the next still-open socket takes over instead of the session looking socket-less (which used to cancel
# a running answer and leave the other socket without session events).
_session_queue_stack: Dict[str, List[Any]] = {}
# Each socket's own queue, by id(websocket). An event sent with a client_ws (its transcripts, status, gap notices,
# the answers its speech triggered) goes back on that socket. Session-wide sends (no client_ws) use the newest
# socket. Before this, the mic socket's transcripts went out on the speaker socket when that one was newer, and
# the web app labelled the candidate's own words as "Interviewer".
_socket_queues: Dict[int, Any] = {}
_session_sequences: dict = {} # session_id -> int for strictly increasing packet sequence
_last_run_time: dict = {}
# session_id -> the provisional answer started from a predicted question (LLD #26/#27)
_provisional: Dict[str, Dict[str, Any]] = {}
# LLD #45: a rejected provisional answer is marked "superseded" by the final answer that replaced it.
# Keyed by that final answer id -> (provisional generation id, session id); applied by the final's
# own "started" write, so the row it points at already exists (superseded_by_id is a foreign key).
_pending_supersede: Dict[str, Tuple[str, str]] = {}
# LLD #45: outcome of a provisional answer (status, superseded_by, question_version), by generation id.
# The stream's own answer_generations row is written fire-and-forget, so the outcome UPDATE can run before
# that row exists and match nothing. The outcome is kept here and applied again after the stream's write.
_generation_outcomes: Dict[str, Tuple[str, Optional[str], Optional[int]]] = {}
_GENERATION_OUTCOMES_MAX = 2000
# Pause between a refusal's `error` event and its close frame (see reject_ws).
REJECT_CLOSE_DELAY_S = 0.25
# Per-session last transcript timestamp for pause duration detection
_last_transcript_time: dict = {}
# Open live sockets per session in this process, so the inactivity cleanup can close them when it ends a session.
_session_sockets: Dict[str, set] = {}
INACTIVE_CLOSE_CODE = 4404   # clients treat 44xx as final: "This session has ended", no reconnect


def last_live_activity(session_id: str) -> Optional[float]:
    """Unix time of the last transcript a live socket of this session received here, or None."""
    return _last_transcript_time.get(session_id)


async def close_ended_session_sockets(session_id: str) -> None:
    """The session was ended server-side (no activity): tell each open socket and close it with 4404."""
    for ws in list(_session_sockets.get(session_id, ())):
        await reject_ws(ws, INACTIVE_CLOSE_CODE, "Session ended after 10 minutes with no activity.")

async def _close_slow_client(client_ws, session_id: str) -> None:
    try:
        await asyncio.wait_for(client_ws.close(code=1013, reason="Client too slow; reconnect"), timeout=2.0)
    except Exception:
        pass


def _detach_outbound_queue(session_id: str, queue: Any) -> None:
    """A socket closed: drop its queue; if another socket of the session is still open, it carries events now."""
    stack = _session_queue_stack.get(session_id, [])
    if queue in stack:
        stack.remove(queue)
    if stack:
        _outbound_queues[session_id] = stack[-1]
    else:
        _session_queue_stack.pop(session_id, None)
        if _outbound_queues.get(session_id) is queue:
            _outbound_queues.pop(session_id, None)


async def _release_session_state(session_id: str) -> None:
    """Free the per-session in-process state once this worker has no socket left for the session
    (LLD #18: these maps used to grow for the life of the process). The outbound sequence is kept in
    Valkey for a day so a reconnect continues above it: clients drop frames at or below their last one."""
    if session_id in _outbound_queues:
        return  # another socket for this session is still open on this worker
    seq = _session_sequences.pop(session_id, 0)
    if seq:
        from app.cache.keys import K
        await redis_cache._set(K.session_seq(session_id), str(seq), ttl=86400)
    for task_map in (_active_analysis_tasks, _active_generation_tasks):
        task = task_map.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()
    prov = _provisional.pop(session_id, None)
    if prov:
        if prov.get("task") is not None and not prov["task"].done():
            prov["task"].cancel()
        asyncio.create_task(_mark_generation_disposition(prov["generation_id"], "discarded"))
    for final_id in [k for k, (_, sid) in _pending_supersede.items() if sid == session_id]:
        _pending_supersede.pop(final_id, None)
    for m in (_generation_versions, _last_run_time, _last_transcript_time):
        m.pop(session_id, None)


async def _restore_session_sequence(session_id: str) -> None:
    from app.cache.keys import K
    raw = await redis_cache._get(K.session_seq(session_id))
    if raw and raw.isdigit() and _session_sequences.get(session_id, 0) < int(raw):
        _session_sequences[session_id] = int(raw)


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
    # Slow-client policy (LLD #18): a critical frame that can't be queued within this time, or a single
    # socket write that takes longer than WS_WRITE_DEADLINE_S, means the client can't keep up. Silently
    # dropping an answer chunk would leave it showing a wrong answer, so the socket is closed with 1013
    # instead and the client reconnects and resyncs.
    CRITICAL_ENQUEUE_TIMEOUT_S = 2.0

    def __init__(self, maxsize: int = 150):
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._maxsize = maxsize
        self.dropped_interim_count = 0
        self.slow_client = asyncio.Event()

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

        # Critical events: never dropped silently. If the client can't drain in time it is cut off.
        if self.slow_client.is_set():
            return False
        try:
            await asyncio.wait_for(self._queue.put(payload), timeout=self.CRITICAL_ENQUEUE_TIMEOUT_S)
            return True
        except asyncio.TimeoutError:
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("ws.slow_client_disconnects")
            logger.error(f"[WS:Backpressure] slow client, closing session_id={payload.get('session_id')} event={evt_name}")
            self.slow_client.set()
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

    queue = _socket_queues.get(id(client_ws)) if client_ws is not None else None
    if queue is None:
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

async def _build_generation_inputs(session_id: str, question: str, model: Optional[str]) -> Dict[str, Any]:
    """Everything the model will be given for one answer, plus its fingerprint (LLD #39). The fingerprint
    covers the input (question), the context and the policy (system prompt + model), so equal
    fingerprints mean an earlier provisional answer was produced from exactly the same inputs (#27)."""
    import hashlib as _hashlib
    from app.db.database import SessionLocal
    from app.db.repositories import SessionRepository
    from app.services.context_service import build_session_context
    from app.services.prompt_builder import (
        build_system_prompt, build_context_message, resolve_mode, session_type_from_name, has_candidate_background,
    )
    async with SessionLocal() as db_session:
        sid = uuid.UUID(session_id) if len(session_id) == 36 else None
        sess_obj = await SessionRepository(db_session).get_by_id(sid) if sid else None
        ctx_dict = await build_session_context(session_id=sid, latest_question=question, db=db_session, session=sess_obj)
    mode = resolve_mode(question, session_type_from_name(getattr(sess_obj, "session_name", "")))
    sys_prompt = build_system_prompt(mode, ctx_dict.get("custom_prompts") or [], output="text", headline=False,
                                     has_candidate_background=has_candidate_background(ctx_dict))
    # The most recent end of the interview transcript goes in too (same cap as the REST path).
    from app.cache.redis import redis_cache as _rc
    transcript_chars = int(getattr(settings, "LIVE_TRANSCRIPT_CHARS", 3000) or 0)
    transcript_tail = ""
    if transcript_chars > 0:
        try:
            transcript_tail = ((await _rc.get_transcript(session_id)) or "")[-transcript_chars:]
        except Exception:
            transcript_tail = ""

    def _message(transcript: str) -> str:
        return build_context_message(
            question=ctx_dict.get("resolved_question") or question,
            role_info=ctx_dict.get("role_info", ""),
            jd_context=ctx_dict.get("jd_context", ""),
            resume_context=ctx_dict.get("resume_context", ""),
            knowledge_context=ctx_dict.get("knowledge_context", ""),
            history=ctx_dict.get("previous_context", ""),
            transcript=transcript,
            questions_so_far=ctx_dict.get("questions_so_far", ""),
        )
    context_prompt = _message(transcript_tail)
    # The fingerprint leaves the raw transcript out: it grows with every word the interviewer says, so a
    # provisional started mid-question could never match its final. The question itself, the resolved follow-up,
    # the questions so far and every other section are still covered (LLD #27).
    fingerprint_prompt = _message("") if transcript_tail else context_prompt
    resolved_model = model or ctx_dict.get("model") or "gemini-3.8-flash"
    return {
        "sys_prompt": sys_prompt,
        "context_prompt": context_prompt,
        "model": resolved_model,
        "allow_first_person_claims": bool((ctx_dict.get("answerability") or {}).get("allow_first_person_claims", True)),
        "user_id": str(sess_obj.user_id) if sess_obj is not None and getattr(sess_obj, "user_id", None) else None,
        "prompt_chars": len(sys_prompt) + len(context_prompt),
        "intent": (ctx_dict.get("question_classification") or {}).get("primary_label"),
        "resolution": ctx_dict.get("pronoun_resolution"),
        "manifest": (ctx_dict.get("source_manifest") or {}).get("retrieval") or None,
        "fingerprint": _hashlib.sha256(
            "\x1f".join([resolved_model, sys_prompt, fingerprint_prompt]).encode("utf-8")
        ).hexdigest(),
    }


async def stream_answer_over_websocket(session_id: str, question: str, model: Optional[str], client_ws: WebSocket,
                                       prediction_id: str, version: int, source_type: str = "transcript",
                                       answer_id: Optional[str] = None, question_id: Optional[str] = None,
                                       is_provisional: bool = False, record: Optional[Dict[str, Any]] = None,
                                       inputs: Optional[Dict[str, Any]] = None):
    """One trace per live answer (LLD #57): context, retrieval and LLM spans nest under `ws.answer`.
    Ids and flags only; the question is never recorded."""
    from app.core.telemetry import span_tracer
    answer_id = answer_id or str(uuid.uuid4())
    with span_tracer.start_span("ws.answer", trace_id=f"ans-{answer_id}", kind=1, attributes={
        "answer.provisional": bool(is_provisional), "answer.source": source_type or "",
        "answer.generation_version": int(version or 0), "rm.session_id": session_id,
    }) as span:
        result = await _stream_answer_over_websocket(
            session_id, question, model, client_ws, prediction_id, version, source_type, answer_id,
            question_id, is_provisional, record, inputs)
        if record is not None and record.get("status"):
            span["attributes"]["answer.status"] = str(record["status"])
        return result


async def _stream_answer_over_websocket(
    session_id: str,
    question: str,
    model: Optional[str],
    client_ws: WebSocket,
    prediction_id: str,
    version: int,
    source_type: str = "transcript",
    answer_id: Optional[str] = None,
    question_id: Optional[str] = None,
    is_provisional: bool = False,
    record: Optional[Dict[str, Any]] = None,
    inputs: Optional[Dict[str, Any]] = None,
):
    """
    `record` (provisional answers, LLD #26/#27) is filled with the fingerprint, status and final text so
    the answer can later be promoted; `inputs` lets a caller pass prompts it already built.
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
                            validation_status=validation_status, source_manifest=gen_meta.get("manifest"),
                        )
                    if is_provisional:
                        # The outcome may have been decided before this row existed (LLD #45).
                        await _apply_generation_outcome(answer_id)
                    replaced = _pending_supersede.pop(answer_id, None) if not is_provisional else None
                    if replaced:
                        await _mark_generation_disposition(replaced[0], "superseded", superseded_by=answer_id)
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
    max_chars = settings.WS_MAX_ANSWER_CHARS

    try:
        from app.services.ai_service import stream_llm_with_failover
        built = inputs or await _build_generation_inputs(session_id, question, model)
        sys_prompt, context_prompt, resolved_model = built["sys_prompt"], built["context_prompt"], built["model"]
        for _k in ("model", "allow_first_person_claims", "user_id", "prompt_chars", "intent", "resolution", "fingerprint",
                   "manifest"):
            gen_meta[_k] = built.get(_k)
        if record is not None:
            record["fingerprint"] = gen_meta["fingerprint"]
            record["model"] = resolved_model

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

        from app.pipeline import answer as answer_pipeline
        from app.services import repeat_answers
        from app.routing import live as route_live
        # Asked again in this session: give the model the earlier answer and ask for a better one.
        previous = await repeat_answers.previous_answer(session_id, question)
        if previous:
            context_prompt = context_prompt + repeat_answers.improve_instruction(previous)
        # Routing target: question type, the provisional answer's model for the final (sticky), canary bucket.
        route_ctx = await route_live.route_context(session_id, question, is_provisional=is_provisional)
        if answer_pipeline.enabled():
            # R7 phase 3: provisional answers route as live_provisional (no hedging), finals as live_answer.
            a_state = answer_pipeline.AnswerState(question=question, is_provisional=is_provisional,
                                                  requested_model=resolved_model, route_ctx=route_ctx)
            answer_pipeline.route(answer_pipeline.classify(a_state), sys_prompt)
            llm_iter = answer_pipeline.generate(a_state, context_prompt, sys_prompt)
        else:
            llm_iter = stream_llm_with_failover(prompt=context_prompt, system_prompt=sys_prompt, model=resolved_model,
                                                route_ctx=route_ctx)
        async for chunk in llm_iter:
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
                if record is not None:
                    record["status"] = "superseded"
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
        checks = ResponseValidator.validate_completed_answer(
            question or "", full_answer, bool(gen_meta.get("allow_first_person_claims", True))
        )
        claim, relevance = checks["claim"], checks["relevance"]
        validation = {
            "first_person_claims_ok": bool(claim["valid"]),
            "flagged_count": len(claim["flagged_phrases"]),
            "relevant": bool(relevance["relevant"]),
            "relevance_judged": bool(relevance["judged"]),
            "truncated": truncated,
        }
        from app.core.telemetry import metrics_registry
        if not claim["valid"]:
            metrics_registry.incr("answers.claim_guard_flagged")
        if not relevance["relevant"]:
            metrics_registry.incr("answers.relevance_flagged")
        _record_gen("completed", full_answer, checks["status"])
        _record_usage(int(duration_ms), full_answer)
        answer_valid = bool(claim["valid"]) and bool(relevance["relevant"])
        if record is not None:
            record.update(status="completed", full_answer=full_answer, validation=validation,
                          duration_ms=duration_ms, question_version=active_q_v,
                          model_used=route_ctx.model_used, policy_version=route_ctx.policy_version,
                          route_ctx=route_ctx, answer_valid=answer_valid)
        # Remember which model answered, so the final can reuse it (B.9) and a quick re-ask counts against it (B.5).
        asyncio.create_task(route_live.remember(session_id, question, route_ctx, final=not is_provisional))
        if not is_provisional:
            route_live.answer_finished(route_ctx, answer_valid)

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

        # Decoupled persistence of the finalized Q/A, guarded by the distributed generation version.
        if full_answer and not is_provisional:
            # Kept so a repeat of this question can improve on it, and so later follow-ups can be linked to it
            # (a provisional is kept when promoted).
            asyncio.create_task(repeat_answers.store(session_id, question, full_answer))
            asyncio.create_task(context_orchestrator.record_question(session_id, question))
            asyncio.create_task(_persist_final_turn(
                session_id, question, full_answer, source_type, question_id, answer_id, version,
                gen_meta, int(duration_ms),
            ))

    except asyncio.CancelledError:
        _record_gen("cancelled")
        if record is not None:
            record["status"] = "cancelled"
        logger.info(f"[WS] Generation task {prediction_id} v{version} cancelled successfully.")
    except Exception as e:
        _record_gen("failed")
        if record is not None:
            record["status"] = "failed"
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


async def _persist_final_turn(session_id: str, question: str, full_answer: str, source_type: str,
                              question_id: str, answer_id: str, target_version: int,
                              gen_meta: Dict[str, Any], duration_ms: int) -> None:
    """Save a finalized Q/A exchange (question_answers + conversation_turns) unless a newer generation
    version has superseded it on any worker (checked before and inside the transaction)."""
    try:
        _, active_redis_v = await ValkeySessionCoordinator.get_state(session_id)
        if (active_redis_v > 0 and active_redis_v != target_version) or _generation_versions.get(session_id, 0) != target_version:
            logger.info(f"[WS:Persist] Multi-worker atomic guard rejected stale QA persist v{target_version} (valkey_active={active_redis_v})")
            return
        from app.db.database import SessionLocal
        from app.db.repositories import QARepository
        async with SessionLocal() as db:
            _, active_redis_v2 = await ValkeySessionCoordinator.get_state(session_id)
            if (active_redis_v2 > 0 and active_redis_v2 != target_version) or _generation_versions.get(session_id, 0) != target_version:
                logger.info(f"[WS:Persist] Multi-worker race detected! Discarding commit for superseded v{target_version}")
                return
            await QARepository(db).create(
                session_id=uuid.UUID(session_id) if len(session_id) == 36 else uuid.uuid4(),
                question=question,
                answer=full_answer,
                source_type=source_type,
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
                turn_index=n_turns + 1,
                question_id=question_id,
                final_question=question,
                final_answer=full_answer,
                generation_id=answer_id,
                intent=(str(gen_meta["intent"])[:100] if gen_meta.get("intent") else None),
                latency_ms=duration_ms,
                resolution_json=json.dumps(gen_meta["resolution"]) if gen_meta.get("resolution") else None,
            ))
            await db.commit()
            logger.info(f"[WS:Persist] Atomically committed QA exchange for answer {answer_id} v{target_version}")
    except Exception as p_err:
        logger.warning(f"Error persisting QA to DB ({type(p_err).__name__})")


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


# ── Provisional answers: predict → speculate → promote or discard (LLD #24/#26/#27) ─────────────────

def _norm_question(text: Optional[str]) -> str:
    # Question part only (lead-in like "Okay, so" dropped), same rule the predictor uses (LLD #24/#27).
    from app.services.predictive_engine import normalize_question
    return normalize_question(text)


def _final_in_flight(session_id: str) -> bool:
    task = _active_generation_tasks.get(session_id)
    return task is not None and not task.done()


async def _cancel_provisional(session_id: str, reason: str, client_ws: Optional[WebSocket] = None,
                              replaced_by: Optional[str] = None) -> None:
    """Stop the session's provisional answer (provider stream and retrieval are cancelled with the task)
    and tell the client to discard it. Its answer_generations row ends as "superseded" (linked to the final
    answer `replaced_by`) or "discarded" (LLD #45), so used and wasted provisional answers can be counted."""
    rec = _provisional.pop(session_id, None)
    if not rec:
        return
    task = rec.get("task")
    if task is not None and not task.done():
        task.cancel()
    from app.core.telemetry import metrics_registry
    metrics_registry.incr("prediction.provisional_cancelled")
    if replaced_by:
        _pending_supersede[replaced_by] = (rec["generation_id"], session_id)
        metrics_registry.incr("prediction.provisional_superseded")
    else:
        asyncio.create_task(_mark_generation_disposition(rec["generation_id"], "discarded"))
        metrics_registry.incr("prediction.provisional_discarded")
    try:
        await send_ws_event(session_id, {
            "protocol_version": 1, "event": "answer.provisional.cancelled", "session_id": session_id,
            "prediction_id": rec["prediction_id"], "generation_id": rec["generation_id"],
            "generation_version": rec["version"], "payload": {"reason": reason},
        }, client_ws=client_ws)
    except Exception:
        pass


async def maybe_start_provisional(client_ws: WebSocket, session_id: str, prediction_id: str, pred: dict) -> bool:
    """#24/#26: a confident prediction starts a provisional answer (retrieval + generation) so the final
    answer can be ready sooner. Never while a final answer is streaming; a newer prediction replaces an
    older provisional (cancelled), debounced so a stream of interim words doesn't thrash the provider."""
    if not settings.PROVISIONAL_ANSWERS_ENABLED:
        return False
    if float(pred.get("confidence") or 0.0) < float(settings.PROVISIONAL_MIN_CONFIDENCE):
        return False
    if _final_in_flight(session_id):
        return False
    now = time.monotonic()
    prev = _provisional.get(session_id)
    if prev and prev.get("promoting"):
        return False
    if prev:
        if _norm_question(prev["question"]) == _norm_question(pred.get("question")):
            return False  # already speculating on this question
        if now - prev["started_at"] < float(settings.PROVISIONAL_DEBOUNCE_S):
            return False
        await _cancel_provisional(session_id, "superseded_by_new_prediction", client_ws)
    _, version = await ValkeySessionCoordinator.get_state(session_id, question_id="default")
    _generation_versions.setdefault(session_id, version)
    if _generation_versions[session_id] != version:
        return False
    rec: Dict[str, Any] = {
        "prediction_id": prediction_id, "question": pred.get("question") or "", "version": version,
        "generation_id": str(uuid.uuid4()), "started_at": now, "status": "running",
    }
    rec["task"] = asyncio.create_task(stream_answer_over_websocket(
        session_id=session_id, question=rec["question"], model=None, client_ws=client_ws,
        prediction_id=prediction_id, version=version, answer_id=rec["generation_id"],
        question_id="default", is_provisional=True, record=rec,
    ))
    _provisional[session_id] = rec
    from app.core.telemetry import metrics_registry
    metrics_registry.incr("prediction.provisional_started")
    return True


def _route_mismatch(session_id: str, rec: Dict[str, Any]) -> Optional[str]:
    """B.9 / parent LLD #5: the policy fingerprint includes the routing decision. A provisional answer is promoted
    only if the final answer would come from the same model under the same policy: the model that answered it is
    still healthy (the final would reuse it, sticky) and the session's policy version hasn't changed."""
    model = rec.get("model_used")
    if not model:
        return None   # nothing recorded (older record or routing off): the other fingerprints decide
    from app.core.model_registry import model_registry
    from app.routing.policy import policy_for
    from app.services.ai_service import provider_of
    if rec.get("policy_version") and rec["policy_version"] != policy_for(session_id).version:
        return "policy_changed"
    if not model_registry.is_model_healthy(provider_of(model), model):
        return "route_changed"
    return None


async def try_promote_provisional(client_ws: WebSocket, session_id: str, question: str, model: Optional[str],
                                  prediction_id: Optional[str], question_id: str, answer_id: str,
                                  source_type: str, fresh_final_follows: bool = True,
                                  max_wait_s: Optional[float] = None) -> bool:
    """#27: the final question arrived. Promote the provisional answer only if its input, context and
    policy fingerprints match exactly (same question, same context, same prompt/model). Otherwise discard
    it and let the caller run a fresh final generation. Returns True if promoted."""
    from app.core.telemetry import metrics_registry
    rec = _provisional.get(session_id)
    if not rec:
        return False
    reason = None
    if prediction_id and prediction_id != rec["prediction_id"] and _norm_question(question) != _norm_question(rec["question"]):
        reason = "different_question"
    elif _norm_question(question) != _norm_question(rec["question"]):
        reason = "input_changed"
    if reason is None and rec["status"] == "running":
        try:
            wait_s = float(settings.PROVISIONAL_PROMOTION_WAIT_S)
            if max_wait_s is not None:
                wait_s = min(wait_s, max_wait_s)
            await asyncio.wait_for(asyncio.shield(rec["task"]), timeout=wait_s)
        except Exception:
            reason = "not_ready"
    if reason is None and rec.get("status") != "completed":
        reason = f"provisional_{rec.get('status')}"
    built: Optional[Dict[str, Any]] = None
    if reason is None:
        try:
            built = await _build_generation_inputs(session_id, question, model or rec.get("model"))
        except Exception:
            reason = "context_unavailable"
    if reason is None and built is not None and built["fingerprint"] != rec.get("fingerprint"):
        reason = "fingerprint_mismatch"
    if reason is None:
        reason = _route_mismatch(session_id, rec)
    if reason is not None:
        metrics_registry.incr("prediction.rejected")
        # Linked to the fresh final answer that follows; with promote_only no final follows here (the client
        # answers over REST), so the provisional is simply discarded.
        await _cancel_provisional(session_id, reason, client_ws,
                                  replaced_by=answer_id if fresh_final_follows else None)
        return False

    assert built is not None
    _provisional.pop(session_id, None)
    _, curr_ver = await ValkeySessionCoordinator.bump_question_version(session_id, question_id=question_id)
    _generation_versions[session_id] = curr_ver
    asyncio.create_task(_record_question_event(session_id, question_id, curr_ver, question, "finalized"))
    asyncio.create_task(_mark_prediction_promoted(session_id, rec["prediction_id"], question_id))
    gen_id, full = rec["generation_id"], rec["full_answer"]
    from app.services import repeat_answers
    asyncio.create_task(repeat_answers.store(session_id, question, full))
    asyncio.create_task(context_orchestrator.record_question(session_id, question))
    route_ctx = rec.get("route_ctx")
    if route_ctx is not None:
        # The promoted provisional is now the final answer: same routing bookkeeping as a fresh final.
        from app.routing import live as route_live
        asyncio.create_task(route_live.remember(session_id, question, route_ctx, final=True))
        route_live.answer_finished(route_ctx, bool(rec.get("answer_valid", True)))
    base = {"protocol_version": 1, "session_id": session_id, "question_id": question_id,
            "question_version": curr_ver, "prediction_id": rec["prediction_id"], "generation_id": gen_id,
            "answer_id": gen_id, "generation_version": curr_ver}
    await send_ws_event(session_id, {**base, "event": "answer.final.started", "model": rec.get("model"),
                                     "payload": {"model": rec.get("model"), "is_provisional": False,
                                                 "source_type": source_type, "promoted": True}}, client_ws=client_ws)
    await send_ws_event(session_id, {**base, "event": "answer.final.delta",
                                     "payload": {"delta_index": 1, "delta_text": full, "accumulated_length": len(full),
                                                 "is_speculative": False}}, client_ws=client_ws)
    await send_ws_event(session_id, {**base, "event": "answer.final.completed",
                                     "payload": {"full_text": full, "tokens": max(1, len(full) // 4),
                                                 "duration_ms": rec.get("duration_ms"), "model_resolved": rec.get("model"),
                                                 "validation": rec.get("validation"), "promoted": True,
                                                 "promoted_from_generation_id": gen_id}}, client_ws=client_ws)
    asyncio.create_task(_mark_generation_promoted(gen_id, curr_ver))
    asyncio.create_task(_persist_final_turn(session_id, question, full, source_type, question_id, gen_id,
                                            curr_ver, built, int(rec.get("duration_ms") or 0)))
    metrics_registry.incr("prediction.promoted")
    return True


async def _start_final_answer(client_ws: WebSocket, session_id: str, req: Dict[str, Any]) -> None:
    """Fresh final generation for an answer.request: bump the question version, start streaming, ack."""
    q_id = req["question_id"]
    _, curr_ver = await ValkeySessionCoordinator.bump_question_version(session_id, question_id=q_id)
    asyncio.create_task(_record_question_event(session_id, q_id, curr_ver, req["question"], "finalized"))
    asyncio.create_task(_mark_prediction_promoted(session_id, req.get("echoed_prediction_id"), q_id))
    _generation_versions[session_id] = curr_ver
    gen_task = asyncio.create_task(stream_answer_over_websocket(
        session_id=session_id, question=req["question"], model=req["model"], client_ws=client_ws,
        prediction_id=req["prediction_id"], version=curr_ver, source_type=req["source_type"],
        answer_id=req["answer_id"], question_id=q_id,
    ))
    current = asyncio.current_task()
    prev = _active_generation_tasks.get(session_id)
    if prev is not None and prev is not current and not prev.done():
        prev.cancel()
    _active_generation_tasks[session_id] = gen_task
    await _send_ws_event(client_ws, session_id, {
        "protocol_version": 1, "event_id": str(uuid.uuid4()), "event": "ack", "reply_to": "answer.request",
        "status": "started", "answer_id": req["answer_id"], "prediction_id": req["prediction_id"],
        "generation_version": curr_ver,
    })
    if prev is current:
        await gen_task  # keep this wrapper task "in flight" until the answer finishes


async def _promote_or_start_final(client_ws: WebSocket, session_id: str, req: Dict[str, Any]) -> None:
    try:
        if await try_promote_provisional(client_ws, session_id, req["question"], req["model"],
                                         req.get("echoed_prediction_id"), req["question_id"], req["answer_id"],
                                         req["source_type"]):
            await _send_ws_event(client_ws, session_id, {
                "protocol_version": 1, "event_id": str(uuid.uuid4()), "event": "ack", "reply_to": "answer.request",
                "status": "promoted", "prediction_id": req["prediction_id"],
                "generation_version": _generation_versions.get(session_id),
            })
            return
        await _start_final_answer(client_ws, session_id, req)
    except asyncio.CancelledError:
        await _cancel_provisional(session_id, "cancelled", client_ws)
        raise


# Strong references for promote_only tasks (they are not answer generations, so not in _active_generation_tasks).
_promote_only_tasks: Set["asyncio.Task[None]"] = set()


async def _promote_only(client_ws: WebSocket, session_id: str, principal: Dict[str, Any], data: Dict[str, Any]) -> None:
    """answer.request with promote_only (#27): promote a matching provisional answer, or ack "not_promoted"."""
    answer_id = data.get("answer_id") or str(uuid.uuid4())
    status = "not_promoted"
    try:
        from app.services import plan_limits as plan_quota
        if session_id in _provisional and not _final_in_flight(session_id):
            _provisional[session_id]["promoting"] = True
            promoted = await try_promote_provisional(
                client_ws, session_id, data.get("question") or "", data.get("model"),
                data.get("prediction_id"), data.get("question_id") or "default", answer_id,
                data.get("source_type", "transcript"), fresh_final_follows=False,
                max_wait_s=float(settings.PROVISIONAL_PROMOTE_ONLY_WAIT_S),
            )
            if promoted:
                status = "promoted"
                await plan_quota.consume_answer(
                    principal.get("user_id"), principal.get("limits") or plan_quota.PlanLimits("*"))
            elif session_id in _provisional:
                _provisional[session_id]["promoting"] = False
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"[WS] promote_only failed ({type(e).__name__})")
    await _send_ws_event(client_ws, session_id, {
        "protocol_version": 1, "event_id": str(uuid.uuid4()), "event": "ack", "reply_to": "answer.request",
        "status": status, "answer_id": answer_id, "prediction_id": data.get("prediction_id"),
        "generation_version": _generation_versions.get(session_id),
    })


def _remember_generation_outcome(generation_id: str, status: str, superseded_by: Optional[str] = None,
                                 question_version: Optional[int] = None) -> None:
    current = _generation_outcomes.get(generation_id)
    if current and current[0] == "promoted" and status != "promoted":
        return  # a promoted answer stays promoted
    _generation_outcomes.pop(generation_id, None)
    _generation_outcomes[generation_id] = (status, superseded_by, question_version)
    while len(_generation_outcomes) > _GENERATION_OUTCOMES_MAX:
        _generation_outcomes.pop(next(iter(_generation_outcomes)))


async def _apply_generation_outcome(generation_id: str) -> None:
    """Write the remembered outcome to the answer_generations row (a no-op while the row does not exist yet)."""
    outcome = _generation_outcomes.get(generation_id)
    if outcome is None:
        return
    status, superseded_by, question_version = outcome
    try:
        from sqlalchemy import update
        from app.db.database import SessionLocal
        from app.db.models import AnswerGeneration
        if SessionLocal is None:
            return
        values: Dict[str, Any] = {"status": status}
        if superseded_by:
            values["superseded_by_id"] = superseded_by
        if question_version is not None:
            values["question_version"] = question_version
        stmt = update(AnswerGeneration).where(AnswerGeneration.generation_id == generation_id)
        if status != "promoted":
            stmt = stmt.where(AnswerGeneration.status != "promoted")
        async with SessionLocal() as db:
            await db.execute(stmt.values(**values))
            await db.commit()
    except Exception as e:
        logger.debug(f"[WS] provisional outcome write skipped ({type(e).__name__})")


async def _mark_generation_disposition(generation_id: str, status: str, superseded_by: Optional[str] = None) -> None:
    """Final outcome of a provisional answer (LLD #45): "discarded", or "superseded" by a final answer."""
    _remember_generation_outcome(generation_id, status, superseded_by=superseded_by)
    await _apply_generation_outcome(generation_id)


async def _mark_generation_promoted(generation_id: str, question_version: int) -> None:
    _remember_generation_outcome(generation_id, "promoted", question_version=question_version)
    await _apply_generation_outcome(generation_id)



async def _maybe_preview(client_ws: WebSocket, session_id: str, gate: Any, text: str) -> None:
    """Send a question.preview if the gate says this interim is worth one (LLD #24). Never raises."""
    try:
        pred = gate.consider(text)
        if pred is not None:
            await _send_question_preview(client_ws, session_id, pred)
    except Exception as pred_err:
        logger.debug(f"[PredictivePreview] skipped ({type(pred_err).__name__})")


async def _send_question_preview(client_ws: WebSocket, session_id: str, pred: dict) -> None:
    prediction_id = str(uuid.uuid4())
    try:
        await maybe_start_provisional(client_ws, session_id, prediction_id, pred)
    except Exception as prov_err:
        logger.debug(f"[Provisional] not started ({type(prov_err).__name__})")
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
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("asr.gaps_recorded")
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

    async def load(self) -> int:
        """Reads only, nothing charged: blocks already paid for this session (DB) and its metered
        seconds (Valkey), fetched together. Safe to start before the other connect checks."""
        from app.db import database
        from app.services import entitlements as ent

        async def _paid() -> int:
            async with database.SessionLocal() as db:
                return await ent.paid_blocks(db, self.session_id)

        paid, used = await asyncio.gather(_paid(), redis_cache._get(self.key))
        self.paid = paid
        return int(used or 0)

    async def open(self, loaded: "Optional[asyncio.Task[int]]" = None) -> bool:
        """Charge whatever is due at connect (block 0 for a new session). False = not entitled.
        `loaded` is a load() already started by the caller, so its lookups overlap other checks."""
        from app.services import entitlements as ent
        try:
            used = await (loaded if loaded is not None else self.load())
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
        return await redis_cache._incr_by(self.key, round(elapsed), ttl=2 * 86400)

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


async def record_asr_usage(user_id: Optional[str], session_id: str, provider: Optional[str], seconds: float) -> None:
    """One `ai_token_usage` row per live-audio connection (LLD #14): ASR minutes become auditable next
    to LLM usage. Tokens are 0; cost uses ASR_COST_PER_MINUTE_USD (0 = not priced yet). Never raises."""
    if not provider or seconds < 1:
        return
    try:
        from app.db import database
        from app.db.models import AITokenUsage
        model = settings.DEEPGRAM_MODEL if provider == "deepgram" else "speechmatics-rt"
        async with database.SessionLocal() as db:
            db.add(AITokenUsage(
                user_id=user_id or None, session_id=session_id, endpoint="/ws/audio",
                model=model, provider=provider, prompt_tokens=0, completion_tokens=0, total_tokens=0,
                estimated_cost_usd=round(seconds / 60.0 * float(settings.ASR_COST_PER_MINUTE_USD), 6),
                duration_ms=int(seconds * 1000), generation_id=f"asr:{uuid.uuid4()}",
            ))
            await db.commit()
    except Exception as e:
        logger.warning(f"[Usage] ASR usage row not written ({type(e).__name__})")


FENCE_CHECK_S = 5.0
# While a live-session socket is open, the owner's session token is marked active this often, so the
# server-side idle limit (SESSION_IDLE_TIMEOUT_MINUTES) never signs a candidate out mid-interview, even
# when they don't touch the app and no REST call is made. Well under the 30-minute limit.
LIVE_ACTIVITY_INTERVAL_S = 120.0


async def mark_live_session_activity(user_id: Optional[str]) -> None:
    """Slide the idle window of the user's session token because a live session is running.
    Only the authenticated principal's user id is used. Best effort: a DB error never affects the stream."""
    if not user_id:
        return
    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return
    try:
        from app.db.database import SessionLocal
        from app.db.models import User
        from app.core.session_tokens import mark_session_activity
        async with SessionLocal() as db_session:
            user = await db_session.get(User, uid)
            if user is not None and user.active_session_token and mark_session_activity(user):
                await db_session.commit()
    except Exception as e:
        logger.debug("live-session activity mark failed: %s", type(e).__name__)




async def _still_owner(session_id: str, principal: Optional[dict]) -> bool:
    """LLD #56: durable writes from a socket that lost ownership are dropped (and counted)."""
    if not principal:
        return True
    if principal.get("fenced_out"):
        return False
    fence = principal.get("fence")
    if not fence:
        return True
    from app.cache.redis import SessionFenceManager
    if await SessionFenceManager.validate_epoch(session_id, fence[1], fence[0]):
        return True
    from app.core.telemetry import metrics_registry
    metrics_registry.incr("ws.fenced_write_dropped")
    principal["fenced_out"] = True
    return False


async def _session_status(session_id: str) -> Optional[str]:
    try:
        from app.db import database
        from app.db.models import Session as SessionModel
        from app.services import session_lifecycle as lifecycle
        async with database.SessionLocal() as db:
            sess = await db.get(SessionModel, uuid.UUID(session_id))
            if sess is None:
                return None
            # The first live connection starts a created session.
            if lifecycle.normalize(sess.status) == "created":
                await lifecycle.transition(db, sess, "active", tenant_id=str(sess.user_id) if sess.user_id else None)
            return lifecycle.normalize(sess.status)
    except Exception:
        return None


async def apply_ws_lifecycle(session_id: str, user_id: Optional[str], target: str) -> Dict[str, Any]:
    """Apply a session.pause / resume / end from the live socket through the shared state machine."""
    from app.db import database
    from app.db.models import Session as SessionModel
    from app.services import session_lifecycle as lifecycle
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        return {"ok": False, "status": None, "message": "Unknown session"}
    async with database.SessionLocal() as db:
        sess = await db.get(SessionModel, sid)
        if sess is None or (user_id and str(sess.user_id) != user_id):
            return {"ok": False, "status": None, "message": "Unknown session"}
        try:
            await lifecycle.transition(db, sess, target, tenant_id=user_id or None)
        except lifecycle.InvalidTransition as e:
            return {"ok": False, "status": lifecycle.normalize(sess.status), "message": str(e)}
        return {"ok": True, "status": lifecycle.normalize(sess.status), "message": ""}


LIFECYCLE_EVENTS = {"session.pause": "paused", "session.resume": "active", "session.end": "ended"}


async def handle_ws_lifecycle_event(client_ws: WebSocket, session_id: str, principal: Dict[str, Any],
                                    evt_name: str, live_state: Dict[str, Any]) -> bool:
    """session.pause / resume / end from a live socket, for every ASR provider (LLD #10).
    Updates live_state["paused"], acks (or errors), and closes the socket on end.
    Returns True when the session ended and the caller should stop reading."""
    result = await apply_ws_lifecycle(session_id, principal.get("user_id"), LIFECYCLE_EVENTS[evt_name])
    if result["ok"]:
        live_state["paused"] = result["status"] == "paused"
    await send_ws_event(session_id, {
        "protocol_version": 1, "event": "ack" if result["ok"] else "error",
        "reply_to": evt_name, "session_id": session_id,
        **({} if result["ok"] else {"code": "INVALID_TRANSITION", "retryable": False,
                                    "message": result["message"]}),
        "payload": {"status": result["status"]},
    }, client_ws=client_ws)
    if result["ok"] and result["status"] == "ended":
        await asyncio.sleep(0.2)  # let the ack flush
        await client_ws.close(code=1000, reason="Session ended")
        return True
    return False


async def reject_ws(client_ws: WebSocket, code: int, reason: str) -> None:
    """Refuse a socket so the client actually sees `code` (LLD #44).

    Closing before accept() makes Starlette answer the HTTP upgrade with 403, and browsers then
    report close code 1006 with no reason, so the client cannot tell "log in again" (4401) from
    "too many sockets" (4429) or "restarting" (1012). Accept first, then close with the code.

    Behind Render's proxy the close frame of a socket refused right after the handshake does not reach
    the client (it sees 1006 about 20 s later; locally the code arrives at once). So the refusal is also
    sent as an `error` event carrying `close_code`, which clients treat like the close code, and the
    close follows a short pause.
    """
    from starlette.websockets import WebSocketState
    try:
        if getattr(client_ws, "client_state", None) == WebSocketState.CONNECTING:
            await client_ws.accept()
        retryable = code in (1012, 4429)
        try:
            await client_ws.send_text(json.dumps({
                "protocol_version": 1, "event": "error", "type": "error",
                "code": "WS_REJECTED", "close_code": code, "retryable": retryable, "message": reason,
                "payload": {"code": "WS_REJECTED", "close_code": code, "retryable": retryable},
            }))
            await asyncio.sleep(REJECT_CLOSE_DELAY_S)
        except Exception as e:
            logger.debug(f"[WS] reject notice not sent: {type(e).__name__}")  # still close below
        await client_ws.close(code=code, reason=reason)
    except Exception as e:
        logger.debug(f"[WS] reject close failed: {type(e).__name__}")


async def run_websocket_proxy(client_ws: WebSocket, session_id: str):
    if _draining:
        await reject_ws(client_ws, 1012, "Server restarting")
        return
    # Auth runs on the handshake before accept(); no audio is read from an unauthenticated socket.
    t0 = time.monotonic()
    marks: Dict[str, float] = {}  # connect step durations in ms, for the timing log line (no content)

    def _mark(name: str, since: float) -> float:
        now = time.monotonic()
        marks[name] = round((now - since) * 1000)
        return now

    principal = await validate_ws_handshake(client_ws, session_id)
    if principal is None:
        await reject_ws(client_ws, 4401, "Unauthorized WebSocket handshake")
        return
    t = _mark("auth", t0)

    # LLD #60 quotas, per plan (plan_limits table; NULL falls back to the global settings):
    # concurrent live sockets, one socket's lifetime, daily live-audio minutes, daily answers.
    from app.services import plan_limits as plan_quota
    from app.services import entitlements as ent
    user_id = principal.get("user_id")
    # The plan, today's audio use and the session's meter state are independent reads, so they run
    # together (each is a network round trip). Nothing is charged or reserved until all checks pass.
    # Entitlement (option A): the server decides whether this user may run live time, and meters it.
    meter: Optional[LiveSessionMeter] = None
    meter_load: Optional["asyncio.Task[int]"] = None
    if user_id and ent.mode() != "off":
        meter = LiveSessionMeter(str(user_id), session_id)
        meter_load = asyncio.create_task(meter.load())
    limits, audio_used = await asyncio.gather(
        plan_quota.limits_for_user(user_id), plan_quota.audio_seconds_used(user_id)
    )
    principal["limits"] = limits
    t = _mark("plan", t)
    audio_left = plan_quota.audio_seconds_left(limits, audio_used) if user_id else None
    if audio_left is not None and audio_left <= 0:
        if meter_load is not None:
            meter_load.cancel()
        await reject_ws(client_ws, 4430, "Daily live-audio limit reached for this plan")
        return

    if meter is not None:
        if not await meter.open(meter_load) and ent.mode() == "enforce":
            await reject_ws(client_ws, 4402, "Not enough session tokens. Top up or upgrade to continue.")
            return
    t = _mark("meter", t)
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

    # LLD #56: this connection owns (session, channel) until a newer one takes over. A stale owner
    # stops writing and is closed with 4409, so two workers never both write the same live stream.
    from app.cache.redis import SessionFenceManager
    channel = SessionFenceManager.channel_from(client_ws.query_params.get("channel"))
    t = _mark("slot", t)
    principal["fence"] = (channel, await SessionFenceManager.acquire_epoch(session_id, channel))
    _mark("fence", t)
    marks["accept_total"] = round((time.monotonic() - t0) * 1000)
    principal["_connect_t0"] = t0
    principal["_connect_marks"] = marks
    conn_state: Dict[str, Any] = principal  # same dict; non-optional so the closure below type-checks

    async def _live_activity():
        # An open live session is activity: keep the session token alive while the socket is open.
        while True:
            await mark_live_session_activity(user_id)
            await asyncio.sleep(LIVE_ACTIVITY_INTERVAL_S)

    async def _fence_watch():
        while True:
            await asyncio.sleep(FENCE_CHECK_S)
            ch, epoch = conn_state["fence"]
            if not await SessionFenceManager.validate_epoch(session_id, epoch, ch):
                from app.core.telemetry import metrics_registry
                metrics_registry.incr("ws.fenced_out")
                conn_state["fenced_out"] = True
                try:
                    await client_ws.send_json({
                        "protocol_version": 1, "event": "error", "type": "error", "session_id": session_id,
                        "code": "SESSION_TAKEN_OVER", "retryable": False,
                        "message": "This session was opened on another connection.",
                    })
                    await client_ws.close(code=4409, reason="Session taken over by a newer connection")
                except Exception:
                    pass
                return

    started = time.monotonic()
    from app.core.telemetry import metrics_registry as _mr
    _mr.incr("ws.connections_opened")
    watchdog = asyncio.create_task(_duration_watchdog())
    fence_task = asyncio.create_task(_fence_watch())
    activity_task = asyncio.create_task(_live_activity())
    meter_task = asyncio.create_task(meter.run(client_ws)) if meter is not None else None
    try:
        await _run_websocket_proxy_inner(client_ws, session_id, principal)
    finally:
        watchdog.cancel()
        fence_task.cancel()
        activity_task.cancel()
        if meter_task is not None:
            meter_task.cancel()
            if meter is not None:
                await meter.flush()
        if user_id:
            await redis_cache.release_user_ws_slot(str(user_id))
            await plan_quota.record_audio_seconds(user_id, time.monotonic() - started)
        await record_asr_usage(user_id, session_id, principal.get("asr_provider"), time.monotonic() - started)
        _mr.incr("ws.connections_closed")
        _mr.incr("asr.session_seconds", int(time.monotonic() - started))


async def _run_websocket_proxy_inner(client_ws: WebSocket, session_id: str, principal: dict):
    await client_ws.accept()

    # Dedicated Single-Writer Outbound Queue with Priority Coalescing
    outbound_queue = PriorityOutboundQueue(maxsize=150)
    _outbound_queues[session_id] = outbound_queue
    _session_queue_stack.setdefault(session_id, []).append(outbound_queue)
    _socket_queues[id(client_ws)] = outbound_queue
    _session_sockets.setdefault(session_id, set()).add(client_ws)

    async def dedicated_writer_loop():
        """Single writer: frames go out in order, each write bounded by WS_WRITE_DEADLINE_S (LLD #18)."""
        try:
            while True:
                getter = asyncio.ensure_future(outbound_queue.get())
                slow = asyncio.ensure_future(outbound_queue.slow_client.wait())
                try:
                    done, _ = await asyncio.wait({getter, slow}, return_when=asyncio.FIRST_COMPLETED)
                except asyncio.CancelledError:
                    # asyncio.wait does not cancel what it waits on: without this, every closed session left
                    # these two tasks (and its queue) pending forever.
                    getter.cancel()
                    slow.cancel()
                    raise
                if slow in done:
                    getter.cancel()
                    await _close_slow_client(client_ws, session_id)
                    break
                slow.cancel()
                payload = getter.result()
                if payload is None:
                    break
                try:
                    await asyncio.wait_for(client_ws.send_json(payload), timeout=settings.WS_WRITE_DEADLINE_S)
                except asyncio.TimeoutError:
                    from app.core.telemetry import metrics_registry
                    metrics_registry.incr("ws.slow_client_disconnects")
                    await _close_slow_client(client_ws, session_id)
                    break
                except Exception as ws_write_err:
                    logger.debug(f"[WS:Writer] Write error: {ws_write_err}")
                    break
                finally:
                    outbound_queue.task_done()
        except asyncio.CancelledError:
            pass

    writer_task = asyncio.create_task(dedicated_writer_loop())
    client_id = str(uuid.uuid4())
    # Independent setup lookups, run together (each is a DB or Valkey round trip). The sequence restore
    # and the drain resume only ever raise the session's sequence, so their order does not matter.
    t_setup = time.monotonic()
    _, _, software, _, session_status = await asyncio.gather(
        _restore_session_sequence(session_id),
        resume_from_drain_checkpoint(session_id),
        _session_is_software(session_id),
        redis_cache.track_websocket(session_id, client_id, register=True),  # track this active socket
        _session_status(session_id),
    )

    # Extract language from query params (e.g. ?language=hi or ?lang=te)
    requested_lang = (
        client_ws.query_params.get('language') or 
        client_ws.query_params.get('lang') or 
        'en'
    ).strip()

    # Audio format: the web app sends webm/opus (no params); the desktop sends raw PCM and says so
    # with ?encoding=linear16&sample_rate=16000. Values outside the allow-list fall back to containerized.
    raw_audio = parse_raw_audio_format(
        client_ws.query_params.get('encoding'), client_ws.query_params.get('sample_rate')
    )
    # Issue #69: who speaks on this socket. Mic = the candidate (unless switched to "Interviewer"), speaker
    # audio = interviewers, whose voices the ASR separates (Interviewer, Interviewer 2, ...).
    from app.services.speaker_roles import ROLE_YOU, display_label, labeler_for, socket_role
    speaker_role = socket_role(client_ws.query_params.get('channel'), client_ws.query_params.get('role'))
    # Not on the desktop channel: it mixes mic and speaker audio into one stream, so separating voices there
    # would label the candidate as "Interviewer 2".
    diarize = (speaker_role != ROLE_YOU and bool(settings.ASR_DIARIZE)
               and (client_ws.query_params.get('channel') or '').lower() != 'desktop')
    speaker_labeler = labeler_for(session_id)
    principal["speaker_role"] = speaker_role
    dg_url = DeepgramService.get_websocket_url(
        language=requested_lang, keyterms=keyterms(software), audio_format=raw_audio, diarize=diarize
    )

    # Client can force provider via query parameter ?provider=deepgram or ?provider=speechmatics
    requested_provider = (client_ws.query_params.get('provider') or client_ws.query_params.get('engine') or '').lower()
    if requested_provider == 'deepgram':
        use_speechmatics = False
    elif requested_provider in ('speechmatics', 'sm'):
        use_speechmatics = True
    else:
        use_speechmatics = settings.USE_SPEECHMATICS
    
    principal["asr_provider"] = "speechmatics" if use_speechmatics else "deepgram"
    live_state = {"paused": session_status == "paused"}  # shared by both providers
    connect_marks: Dict[str, float] = principal.get("_connect_marks") or {}
    connect_marks["setup"] = round((time.monotonic() - t_setup) * 1000)
    t_asr = time.monotonic()
    timing_logged = False
    # LLD #17: one validator per client socket (it outlives ASR reconnects, so sequence continuity
    # is tracked across them). ?framing=rm1 = every frame carries sequence + capture timestamp.
    from app.core.traffic_limits import SocketGuard
    guarded = SocketGuard(client_ws)   # one budget per client socket, also across ASR reconnects
    audio_validator = AudioFrameValidator(
        framed=(client_ws.query_params.get('framing') or '').lower() == 'rm1',
        pcm=raw_audio is not None,
    )
    if use_speechmatics:
        sm_url = settings.SPEECHMATICS_RT_URL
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
                        "enable_partials": True,
                        **({"diarization": "speaker"} if diarize else {}),
                    }
                }
                await sm_ws.send(json.dumps(start_msg))
                await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Listening"})
                
                async def browser_to_speechmatics():
                    try:
                        while True:
                            msg = await guarded.receive()
                            if "bytes" in msg and msg["bytes"]:
                                if live_state["paused"]:
                                    continue  # LLD #10: paused sessions send no audio to ASR
                                audio, val_res = audio_validator.accept(msg["bytes"])
                                if audio is None:
                                    logger.debug(f"[AudioValidator] Dropping invalid frame in {session_id}: {val_res.reason}")
                                    continue
                                if val_res.gap_detected:
                                    logger.info(f"[AudioValidator] Frame gap in {session_id}: expected {val_res.expected_sequence}, got {val_res.received_sequence}")
                                await sm_ws.send(audio)
                            elif "text" in msg and msg["text"]:
                                try:
                                    data = json.loads(msg["text"])
                                except ValueError:
                                    continue
                                if not isinstance(data, dict):
                                    continue
                                evt_name = data.get("event") or data.get("type") or data.get("action", "")
                                if evt_name in LIFECYCLE_EVENTS:
                                    if await handle_ws_lifecycle_event(client_ws, session_id, principal, evt_name, live_state):
                                        try:
                                            await sm_ws.close()  # stops speechmatics_to_browser too
                                        except Exception:
                                            pass
                                        return
                                elif evt_name in ("heartbeat.ping", "heartbeat", "ping"):
                                    await send_ws_event(session_id, {
                                        "protocol_version": 1, "event": "heartbeat.pong", "session_id": session_id,
                                        "payload": {"timestamp": time.time()},
                                    }, client_ws=client_ws)
                    except WebSocketDisconnect:
                        pass
                    except Exception as e:
                        logger.debug(f"Browser connection closed or error: {e}")
                        
                async def speechmatics_to_browser():
                    from app.services.predictive_engine import PreviewGate
                    sm_preview_gate = PreviewGate()
                    sm_conn_id = uuid.uuid4().hex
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
                            seg_speaker = speaker_role if speaker_role == ROLE_YOU else speaker_labeler.label(
                                sm_conn_id, sm_norm.speaker_index, final=is_final)

                            # Predictive Question Engine (LLD #24): same gated previews as the Deepgram path.
                            # The candidate's own speech is never treated as a question (issue #69).
                            if speaker_role != ROLE_YOU:
                                if not is_final:
                                    await _maybe_preview(client_ws, session_id, sm_preview_gate, transcript)
                                elif speech_final:
                                    sm_preview_gate.reset()

                            logger.info(f"[Speechmatics] Session {session_id} - chars={len(transcript)}, is_final={is_final}")

                            if is_final and speaker_role != ROLE_YOU:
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
                                "speaker": seg_speaker,
                                "speaker_label": display_label(seg_speaker),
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
                    if not timing_logged:
                        timing_logged = True
                        connect_marks["deepgram"] = round((time.monotonic() - t_asr) * 1000)
                        t0c = principal.get("_connect_t0")
                        if t0c is not None:
                            connect_marks["total"] = round((time.monotonic() - t0c) * 1000)
                        logger.info("[WS:Timing] session=%s %s", session_id,
                                    " ".join(f"{k}={v}ms" for k, v in connect_marks.items()))
                    await _send_ws_event(client_ws, session_id, {"type": "status", "message": "Listening"})

                    async def browser_to_deepgram():
                        try:
                            while True:
                                msg = await guarded.receive()
                                if "bytes" in msg and msg["bytes"]:
                                    if live_state["paused"]:
                                        continue  # LLD #10: paused sessions send no audio to ASR
                                    audio, val_res = audio_validator.accept(msg["bytes"])
                                    if audio is None:
                                        logger.debug(f"[AudioValidator] Dropping invalid frame in {session_id}: {val_res.reason}")
                                        continue
                                    if val_res.gap_detected:
                                        logger.info(f"[AudioValidator] Frame gap in {session_id}: expected {val_res.expected_sequence}, got {val_res.received_sequence}")
                                    await dg_ws.send(audio)
                                elif "text" in msg and msg["text"]:
                                    try:
                                        data = json.loads(msg["text"])
                                        if isinstance(data, dict):
                                            evt_name = data.get("event") or data.get("type") or data.get("action", "")

                                            # 1. Answer Request over WebSocket (Unified Gateway)
                                            if evt_name in ("answer.request", "request_answer") and data.get("promote_only"):
                                                # #27 for clients that stream answers over REST: return the provisional
                                                # answer only if it can be promoted (same question, same context
                                                # fingerprint). Otherwise ack "not_promoted" and start nothing, so the
                                                # client's own REST answer is the only generation and the only charge.
                                                _t = asyncio.create_task(_promote_only(client_ws, session_id, principal, data))
                                                _promote_only_tasks.add(_t)
                                                _t.add_done_callback(_promote_only_tasks.discard)
                                                continue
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
                                                # Cancel any previously running answer generation for this session
                                                old_gen = _active_generation_tasks.pop(session_id, None)
                                                if old_gen and not old_gen.done():
                                                    old_gen.cancel()
                                                req = dict(question=question_text, model=model_req, question_id=q_id,
                                                           prediction_id=pred_id, answer_id=ans_id,
                                                           echoed_prediction_id=data.get("prediction_id"),
                                                           source_type=data.get("source_type", "transcript"))
                                                if session_id in _provisional:
                                                    # LLD #27: promotion may wait for the provisional answer to finish, so it
                                                    # runs as its own task; audio keeps flowing meanwhile.
                                                    _provisional[session_id]["promoting"] = True
                                                    _active_generation_tasks[session_id] = asyncio.create_task(
                                                        _promote_or_start_final(client_ws, session_id, req))
                                                else:
                                                    await _start_final_answer(client_ws, session_id, req)

                                            # 2. Prediction / Answer Cancellation (LLD v1.3 generation.cancel)
                                            elif evt_name in ("generation.cancel", "prediction.cancel", "answer.cancel", "cancel", "abort", "cancel_stream"):
                                                cancel_q_id = data.get("question_id") or "default"
                                                await _cancel_provisional(session_id, data.get("reason", "user_cancelled"), client_ws)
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

                                            # 5. Lifecycle over the socket (LLD #10): pause / resume / end.
                                            elif evt_name in LIFECYCLE_EVENTS:
                                                if await handle_ws_lifecycle_event(client_ws, session_id, principal, evt_name, live_state):
                                                    return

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
                        persist_state: Dict[str, bool] = {}
                        from app.services.predictive_engine import PreviewGate
                        preview_gate = PreviewGate()
                        dg_conn_id = uuid.uuid4().hex  # provider voice numbers restart with each upstream connection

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
                                seg_speaker = speaker_role if speaker_role == ROLE_YOU else speaker_labeler.label(
                                    dg_conn_id, norm.speaker_index, final=norm.is_final)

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
                                        seg_speaker_at_write: str = "interviewer",
                                    ):
                                        from app.core.reliability import dependencies, segment_buffer, write_segment
                                        if not await _still_owner(session_id, principal):
                                            return
                                        row = dict(
                                                    session_id=session_id,
                                                    tenant_id=str(principal.get("user_id")) if principal and principal.get("user_id") else None,
                                                    sequence=seq_num,
                                                    speaker=seg_speaker_at_write,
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
                                        )
                                        try:
                                            await write_segment(row)
                                            dependencies.mark_ok("postgres")
                                            if persist_state.get("warned"):
                                                # Saving works again: let the client clear its notice (the
                                                # buffered rows are retried in the background). Warn again
                                                # if it fails again.
                                                persist_state["warned"] = False
                                                try:
                                                    await send_ws_event(session_id, {
                                                        "type": "status", "event": "persistence.recovered",
                                                        "code": "PERSISTENCE_RECOVERED",
                                                        "message": "Transcript saving has recovered.",
                                                    }, client_ws=client_ws)
                                                except Exception:
                                                    pass
                                        except Exception as seg_err:
                                            # LLD #61: don't claim persistence. Keep the row in a bounded retry
                                            # buffer and tell the client once per session.
                                            dependencies.mark_failure("postgres", seg_err, op="transcript segment")
                                            segment_buffer.add(row)
                                            if not persist_state.get("warned"):
                                                persist_state["warned"] = True
                                                try:
                                                    await send_ws_event(session_id, {
                                                        "type": "status", "event": "persistence.degraded",
                                                        "code": "PERSISTENCE_DEGRADED", "retryable": True,
                                                        "message": "Transcript saving is delayed; it will be retried.",
                                                    }, client_ws=client_ws)
                                                except Exception:
                                                    pass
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
                                        seg_speaker,
                                    ))

                                # Predictive Question Engine (LLD #24): predict from the whole utterance so far (its
                                # finalized segments + this interim), so a question spoken across segments is seen whole.
                                # The candidate's own speech is never treated as a question (issue #69).
                                if not norm.is_final and speaker_role != ROLE_YOU:
                                    await _maybe_preview(client_ws, session_id, preview_gate,
                                                         " ".join(current_utterance_parts + [transcript]))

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
                                if dg_speech_final and current_utterance_parts and speaker_role == ROLE_YOU:
                                    # Candidate's own words: stored and shown, but they don't feed question detection.
                                    current_utterance_parts.clear()
                                    _last_transcript_time[session_id] = time.time()
                                elif dg_speech_final and current_utterance_parts:
                                    # Join all finalized segments that formed this utterance
                                    complete_utterance = " ".join(current_utterance_parts).strip()
                                    current = await redis_cache.get_transcript(session_id) or ""
                                    updated = f"{current} {complete_utterance}".strip()
                                    await redis_cache.set_transcript(session_id, updated)
                                    current_utterance_parts.clear()
                                    preview_gate.reset()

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
                                    "speaker": seg_speaker,
                                    "speaker_label": display_label(seg_speaker),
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
        if audio_validator.total_frames:
            stats = audio_validator.summary()
            if stats["gaps"] or stats["duplicates"] or stats["out_of_order"] or stats["bad_headers"] or stats["timestamp_regressions"]:
                logger.info(f"[AudioValidator] Session {session_id} audio stream: {stats}")
        if _socket_queues.get(id(client_ws)) is outbound_queue:
            _socket_queues.pop(id(client_ws), None)
        _detach_outbound_queue(session_id, outbound_queue)
        socks = _session_sockets.get(session_id)
        if socks is not None:
            socks.discard(client_ws)
            if not socks:
                _session_sockets.pop(session_id, None)
        await redis_cache.track_websocket(session_id, client_id, register=False)
        await _release_session_state(session_id)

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
