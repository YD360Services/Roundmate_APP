from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
import json
import logging
import uuid
import os
from datetime import datetime
from typing import List, Optional
from app.core.config import settings
from pydantic import BaseModel, Field

from app.db.database import get_db
from app.db.models import User
from app.db.repositories import QARepository, SessionRepository
from app.core.deps import get_current_user, verify_session_ownership, has_admin_override
from app.schemas.answer import AnswerRequest, AnswerResponse
from app.services.context_service import build_session_context, role_info_for
from app.services.context_orchestrator import context_orchestrator, knowledge_selection, prewarm_packet_matches
from app.services.ai_service import (
    call_gemini,
    call_llm,
    stream_llm_with_failover,
    resolve_model_by_task,
    LLMUnavailableError,
    LLMStreamInterruptedError,
)
from app.services.prompt_builder import (
    build_system_prompt,
    has_candidate_background,
    split_headline,
    build_context_message,
    build_introduction_message,
    candidate_name_from_resume,
    followup_cache_key,
    FollowupSplitter,
    resolve_mode,
    session_type_from_name,
    answer_language,
)
from app.cache.redis import redis_cache
from app.core.rate_limiter import rate_limit
from app.core.untrusted import DATA_REMINDER, DATA_RULE, fence

router = APIRouter()
logger = logging.getLogger("roundmate.answers")

ENABLE_PROMPT_LOGGING = bool(settings.ENABLE_PROMPT_LOGGING)

def _log_prompt_to_file(question: str, system_prompt: str, user_prompt: str, prompt_type: str, source_type: str):
    """Write the exact system + user prompt sent to the LLM asynchronously to eliminate disk I/O from the hot path."""
    if not ENABLE_PROMPT_LOGGING:
        return

    def _write():
        try:
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            log_dir = os.path.join(base_dir, "logs", "prompt_debug")
            os.makedirs(log_dir, exist_ok=True)
            ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S_%f")
            fname = os.path.join(log_dir, f"{ts}_{source_type}_{prompt_type}.txt")
            with open(fname, "w", encoding="utf-8") as f:
                f.write(f"=== PROMPT DEBUG LOG ===\n")
                f.write(f"Timestamp     : {datetime.utcnow().isoformat()}\n")
                f.write(f"Source Type   : {source_type}\n")
                f.write(f"Prompt Type   : {prompt_type}\n")
                f.write(f"Question      : {question}\n")
                f.write(f"\n{'='*60}\nSYSTEM PROMPT :\n{'='*60}\n{system_prompt or '(empty)'}\n")
                f.write(f"\n{'='*60}\nUSER / CONTEXT PROMPT :\n{'='*60}\n{user_prompt or '(empty)'}\n")
        except Exception as e:
            logger.debug(f"[PromptDebug] Failed to write prompt log: {e}")

    import threading
    threading.Thread(target=_write, daemon=True).start()

def extract_question_from_transcript(transcript: str) -> str:
    """Extract the most recent meaningful question from a raw transcript, preserving multi-part questions."""
    import re
    if not transcript or len(transcript.strip()) < 5:
        return transcript
    
    clean_t = transcript.strip()
    # Strip trailing conversational filler / acknowledgments (e.g. "Okay.", "Right.", "Got it.")
    clean_t = re.sub(r'(?i)(?<=[.?!])\s+(?:okay|ok|yeah|yep|sure|right|got it|cool|fine|all right)[.?!]?\s*$', '', clean_t).strip()

    # If the transcript is relatively short (under 400 chars), return the whole segment
    if len(clean_t) < 400:
        return clean_t

    # Split on sentence-ending punctuation
    sentences = re.split(r'(?<=[.?!])\s+', clean_t)
    sentences = [s.strip() for s in sentences if s.strip() and len(s.strip()) > 5]
    if not sentences:
        return clean_t

    # Filter out trailing filler sentences from end of list
    filler_re = re.compile(r'^(?:okay|ok|yeah|yep|sure|right|got it|cool|fine|all right)[.?!]?$', re.IGNORECASE)
    while sentences and filler_re.match(sentences[-1]):
        sentences.pop()

    if not sentences:
        return clean_t

    question_words = [
        'what', 'how', 'why', 'when', 'where', 'which', 'who',
        'can you', 'could you', 'tell me', 'explain', 'describe',
        'walk me', 'have you', 'do you', 'did you', 'are you', 'would you',
        'polish', 'improve', 'optimize', 'rewrite', 'please',
        'design', 'implement', 'build', 'write', 'create'
    ]

    # Collect question sentences working backwards from the end
    question_sentences: List[str] = []
    for s in reversed(sentences[-5:]):
        s_lower = s.lower()
        is_q = s.endswith('?') or any(qw in s_lower for qw in question_words)
        if is_q or (question_sentences and len(question_sentences) < 3):
            question_sentences.insert(0, s)
        elif question_sentences:
            break

    if question_sentences:
        return ' '.join(question_sentences)

    return ' '.join(sentences[-2:]) if len(sentences) >= 2 else sentences[-1]


class _AnswerContext:
    """Prepared context bundle returned by _prepare_answer_context()."""
    __slots__ = (
        "session", "session_uuid", "latest_question", "mode",
        "custom_prompts", "context_message", "stored_introduction",
        "allow_first_person_claims", "context_fingerprint", "has_background", "source_manifest", "language",
    )

    def __init__(self, session, session_uuid, latest_question, mode,
                 custom_prompts, context_message, stored_introduction,
                 allow_first_person_claims=True, context_fingerprint="", has_background=True,
                 source_manifest=None, language=None):
        self.session = session
        self.session_uuid = session_uuid
        self.latest_question = latest_question
        self.mode = mode
        self.custom_prompts = custom_prompts
        self.context_message = context_message
        self.stored_introduction = stored_introduction
        self.allow_first_person_claims = allow_first_person_claims
        self.context_fingerprint = context_fingerprint
        self.has_background = has_background
        self.source_manifest = source_manifest
        self.language = language  # answer_language(): None = English

    def system_prompt(self, output: str, headline: bool = False, prepare_followups: bool = False) -> str:
        return build_system_prompt(self.mode, self.custom_prompts, output=output, headline=headline,
                                   has_candidate_background=self.has_background,
                                   prepare_followups=prepare_followups, language=self.language)


def _format_client_qa_history(qa_history) -> str:
    entries = []
    if isinstance(qa_history, list):
        for item in qa_history:
            if not isinstance(item, dict) or not item.get("question"):
                continue
            q_txt = str(item.get("question", "")).strip()
            a_txt = str(item.get("answer", "")).strip()
            if a_txt:
                a_snippet = a_txt[:300] + "..." if len(a_txt) > 300 else a_txt
                entries.append(f"Q: {q_txt}\nA: {a_snippet}")
            else:
                entries.append(f"Q: {q_txt}")
    return "\n\n".join(entries)


async def _prepare_answer_context(
    payload: "AnswerRequest",
    db: AsyncSession,
    current_user: Optional[User] = None,
) -> _AnswerContext:
    """
    Shared by /answer and /answer/stream: resolves the session, extracts the question,
    picks the answer mode, gathers context + the user's custom prompts, and builds the
    user message. The system prompt is built by the caller (JSON vs plain-text output).
    """
    # 1. Resolve session & enforce ownership
    session = None
    session_uuid = None
    if payload.session_id:
        try:
            session_uuid = (
                uuid.UUID(payload.session_id)
                if isinstance(payload.session_id, str) and len(payload.session_id) == 36
                else (payload.session_id if isinstance(payload.session_id, uuid.UUID) else None)
            )
            if session_uuid:
                session = await verify_session_ownership(session_uuid, current_user, db, allow_anonymous_legacy=False)
        except HTTPException:
            raise
        except Exception:
            pass

    # 2. Extract question
    raw_transcript = payload.transcript or ""
    if payload.question:
        latest_question = payload.question
    elif raw_transcript:
        latest_question = extract_question_from_transcript(raw_transcript)
    else:
        latest_question = ""

    # 3. Answer mode: the session type the user picked wins, then the question itself
    if payload.source_type == "screenshot":
        mode = "screenshot"
    else:
        mode = resolve_mode(latest_question, session_type_from_name(getattr(session, "session_name", "")))

    # 4. Context: prewarmed packet from speculative retrieval (0ms DB) or build it now
    context = None
    if payload.session_id:
        try:
            cached_session = await redis_cache.get_session_state(str(payload.session_id))
            pw = cached_session.get("prewarmed_context") if cached_session else None
            # The packet was ranked for one partial question and one doc/prompt selection. Reuse it only for
            # that question and selection; otherwise build fresh context (older packets have no markers).
            if isinstance(pw, dict) and not prewarm_packet_matches(pw, latest_question, payload.knowledge_content):
                pw = None
            if isinstance(pw, dict):
                context = {
                    "role_info": role_info_for(session) or pw.get("role_info", ""),
                    "jd_context": pw.get("jd_context", ""),
                    "resume_context": pw.get("resume_context", ""),
                    "knowledge_context": pw.get("candidate_memories", ""),
                    "previous_context": pw.get("previous_context", ""),
                }
                logger.info(f"[FastPath] Using prewarmed context for session {payload.session_id}")
        except Exception as e:
            logger.warning(f"Error reading prewarmed context from Redis: {e}")

    if context is None:
        context = await build_session_context(
            session_id=session_uuid,
            latest_question=latest_question,
            db=db,
            resume_content=payload.resume_content,
            knowledge_content=payload.knowledge_content,
            session=session,
            user_id=current_user.id if current_user else None,
        )

    # 5. Custom prompts the user selected — these override the default answer style
    if "custom_prompts" in context:
        custom_prompts = context["custom_prompts"]
    else:
        custom_prompts = await context_orchestrator.get_custom_prompts(
            payload.knowledge_content, db,
            user_id=(session.user_id if session is not None and session.user_id else (current_user.id if current_user else None)),
        )

    # 6. Stored self-introduction (+ non-blocking self-heal of missing resume summaries)
    stored_introduction = None
    resume_obj = None
    if payload.resume_content and len(payload.resume_content) < 100:
        try:
            from app.db.models import Resume
            candidate_resume = await db.get(Resume, uuid.UUID(payload.resume_content))
            if candidate_resume and (
                not current_user
                or (candidate_resume.user_id != current_user.id and not await has_admin_override(current_user, db))
            ):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this resume.")
            resume_obj = candidate_resume
        except HTTPException:
            raise
        except Exception:
            pass
    if not resume_obj and session and session.user_id:
        try:
            from app.db.repositories import ResumeRepository
            resume_obj = await ResumeRepository(db).get_active(session.user_id)
        except Exception:
            pass

    if resume_obj and not resume_obj.introduction:
        async def _async_heal_resume(r_id, r_content):
            try:
                from app.services.ai_service import generate_resume_summaries
                from app.db.database import SessionLocal
                from app.db.models import Resume
                summaries = await generate_resume_summaries(r_content)
                async with SessionLocal() as db_heal:
                    r = await db_heal.get(Resume, r_id)
                    if r:
                        r.introduction = summaries.get("introduction")
                        r.professional_summary = summaries.get("professional_summary")
                        r.career_journey = summaries.get("career_journey")
                        r.strengths = summaries.get("strengths")
                        r.project_summary = summaries.get("project_summary")
                        await db_heal.commit()
                        logger.info(f"[Self-Healing] Async summaries generated and saved for resume: {r_id}")
            except Exception as she:
                logger.warning(f"[Self-Healing] Failed to generate resume summaries: {she}")

        import asyncio
        asyncio.create_task(_async_heal_resume(resume_obj.id, resume_obj.parsed_content))

    if resume_obj and resume_obj.introduction and mode != "screenshot":
        q_clean = latest_question.lower().strip().replace("?", "").replace(".", "").replace(",", "")
        intro_triggers = [
            "tell me about yourself", "introduce yourself",
            "walk me through your resume", "walk me through your background",
            "talk about yourself", "who are you",
        ]
        if any(t in q_clean for t in intro_triggers):
            stored_introduction = resume_obj.introduction
            logger.info(f"Found stored introduction for question chars={len(latest_question)}")

    # 7. User message: data only, no instructions
    if stored_introduction:
        mode = "introduction"
        context_message = build_introduction_message(
            stored_introduction,
            candidate_name=candidate_name_from_resume(getattr(resume_obj, "parsed_content", "") or ""),
        )
    else:
        q_class = context.get("question_classification") or {}
        if mode == "general" and q_class.get("primary_label") in ("behavioral", "system_design", "coding"):
            mode = q_class["primary_label"]
        resolved_q = context.get("resolved_question") or latest_question
        transcript_chars = int(getattr(settings, "LIVE_TRANSCRIPT_CHARS", 3000) or 0)
        bounded_transcript = raw_transcript[-transcript_chars:] if (raw_transcript and transcript_chars > 0) else ""
        if payload.session_id and context.get("source_manifest"):
            try:
                await redis_cache.set_cached_item(
                    f"rm:manifest:{payload.session_id}",
                    json.dumps(context["source_manifest"]),
                    expire_seconds=3600,
                )
            except Exception:
                pass
        history = _format_client_qa_history(getattr(payload, "qa_history", None)) or context.get("previous_context", "")
        # Notes the previous answer prepared for likely follow-ups (context only, never the answer itself).
        followup_prep = ""
        if payload.session_id:
            try:
                followup_prep = await redis_cache.get_cached_item(followup_cache_key(str(payload.session_id))) or ""
            except Exception:
                followup_prep = ""
        context_message = build_context_message(
            question=resolved_q,
            role_info=context.get("role_info", ""),
            jd_context=context.get("jd_context", ""),
            resume_context=context.get("resume_context", ""),
            knowledge_context=context.get("knowledge_context", ""),
            history=history,
            transcript=bounded_transcript,
            followup_prep=followup_prep,
            questions_so_far=context.get("questions_so_far", ""),
        )

    ans_meta = context.get("answerability") or {}
    return _AnswerContext(
        session=session,
        session_uuid=session_uuid,
        latest_question=latest_question,
        mode=mode,
        custom_prompts=custom_prompts,
        context_message=context_message,
        stored_introduction=stored_introduction,
        allow_first_person_claims=bool(ans_meta.get("allow_first_person_claims", True)),
        context_fingerprint=context.get("context_fingerprint", ""),
        has_background=has_candidate_background(context),
        source_manifest=(context.get("source_manifest") or {}).get("retrieval") or None,
        # The request's language wins (web sends it each time); else the session's (desktop sets it at creation).
        language=answer_language(payload.language_code or payload.language or getattr(session, "language", None)),
    )


async def _enforce_answer_entitlement(current_user: User, session_uuid) -> None:
    """Tokens: a session must be paid for; answers without one use the daily free allowance (402 otherwise)."""
    from app.services import entitlements as ent
    gate = await ent.check_answer(current_user, str(session_uuid) if session_uuid else None)
    if not gate.ok:
        raise HTTPException(status_code=402, detail=ent.ANSWER_REFUSED_MESSAGES.get(gate.reason, "Not enough tokens."))


async def _enforce_daily_answer_limit(current_user: User, db: AsyncSession) -> None:
    """LLD #60: per-plan daily answer cap (plan_limits.daily_answers; NULL = unlimited)."""
    from app.services import plan_limits as plan_quota
    limits = await plan_quota.get_plan_limits(db, getattr(current_user, "plan", None))
    if not await plan_quota.consume_answer(str(current_user.id), limits):
        raise HTTPException(status_code=429, detail="Daily answer limit for this plan reached.")


@router.post("/answer", response_model=AnswerResponse, dependencies=[Depends(rate_limit(max_requests=120, window_seconds=60, key_prefix="answer"))])
async def generate_answer(
    payload: AnswerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    await _enforce_daily_answer_limit(current_user, db)
    ctx = await _prepare_answer_context(payload, db, current_user=current_user)
    await _enforce_answer_entitlement(current_user, ctx.session_uuid)
    sys_prompt = ctx.system_prompt(output="json")

    # Log prompt
    _source = (
        payload.source_type
        if payload.source_type in ("manual", "transcript", "screenshot")
        else ("manual" if payload.question else "transcript")
    )
    _log_prompt_to_file(
        question=ctx.latest_question,
        system_prompt=sys_prompt,
        user_prompt=ctx.context_message,
        prompt_type=ctx.mode,
        source_type=_source,
    )

    # Call LLM
    import time as _time
    t_start = _time.perf_counter()
    resolved_model = resolve_model_by_task(payload.model, sys_prompt)
    raw_response = await call_gemini(
        prompt=ctx.context_message,
        system_prompt=sys_prompt,
        response_json=True,
        model=payload.model,
    )
    elapsed_ms = max(1, int((_time.perf_counter() - t_start) * 1000))

    # Parse response
    question = ctx.latest_question
    answer = raw_response
    try:
        cleaned = raw_response.strip()
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        elif cleaned.startswith("```"):
            cleaned = cleaned[3:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
        start_idx = cleaned.find('{')
        end_idx   = cleaned.rfind('}')
        if start_idx != -1 and end_idx != -1:
            cleaned = cleaned[start_idx:end_idx + 1]
        data = json.loads(cleaned, strict=False)
        ai_question = (data.get("question") or "").strip()
        # The model's version is the cleaned-up question (fragments rebuilt, clearly misheard words fixed, same topic);
        # the raw transcript slice is only a fallback.
        question = ai_question or ctx.latest_question or "Interview Question"
        answer   = data.get("answer",   raw_response).strip()
    except Exception as e:
        logger.warning("Answer was not valid JSON (%s, chars=%d); using it as plain text", type(e).__name__, len(raw_response or ""))

    # Save to DB and update Redis previous_context
    if ctx.session and ctx.session_uuid:
        qa_repo = QARepository(db)
        qa = await qa_repo.create(
            session_id=ctx.session_uuid,
            question=question,
            answer=answer,
            source_type=payload.source_type,
        )
        try:
            from app.db.models import AITokenUsage
            from app.core.context import get_trace_id, get_user_id
            from app.services.response_validator import ResponseValidator, AnswerProvenanceService
            from app.core.telemetry import metrics_registry

            val_res = ResponseValidator.validate_completed_answer(ctx.latest_question or "", answer, ctx.allow_first_person_claims)
            if not val_res["claim"]["valid"]:
                metrics_registry.incr("answers.claim_guard_flagged")
            if not val_res["relevance"]["relevant"]:
                metrics_registry.incr("answers.relevance_flagged")
            metrics_registry.incr("answers.completed")
            metrics_registry.observe("answers.latency_ms", float(elapsed_ms))

            gen_id = getattr(payload, "generation_id", None) or f"gen-{uuid.uuid4().hex[:12]}"
            p_tok = max(1, (len(sys_prompt) + len(ctx.context_message)) // 4)
            c_tok = max(1, len(answer) // 4)
            m_low = (resolved_model or "gemini").lower()
            provider_name = "gemini" if "gemini" in m_low else ("anthropic" if "claude" in m_low or "fable" in m_low else "openai")
            from app.core.model_registry import model_registry
            reg_cost = model_registry.estimate_cost(resolved_model or "", p_tok, c_tok)
            cost = reg_cost if reg_cost is not None else (p_tok * 0.10 + c_tok * 0.30) / 1_000_000
            db.add(AITokenUsage(
                user_id=str(get_user_id()) if get_user_id() else (str(ctx.session.user_id) if ctx.session and ctx.session.user_id else None),
                session_id=str(ctx.session_uuid) if ctx.session_uuid else None,
                endpoint="/api/answer",
                model=resolved_model or "unknown",
                provider=provider_name,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=p_tok + c_tok,
                estimated_cost_usd=round(cost, 6),
                duration_ms=elapsed_ms,
                trace_id=get_trace_id(),
                generation_id=gen_id,
            ))
            await AnswerProvenanceService.persist_generation(
                db=db,
                generation_id=gen_id,
                session_id=str(ctx.session_uuid),
                question_id="default",
                question_version=1,
                generation_version=1,
                is_provisional=False,
                status="completed",
                provider=provider_name,
                model_id=resolved_model or "unknown",
                context_fingerprint=ctx.context_fingerprint,
                answer_text=answer,
                validation_status="passed" if val_res["valid"] else "flagged",
                source_manifest=ctx.source_manifest,
            )
        except Exception as usage_err:
            logger.debug(f"Failed to record token usage in /answer: {usage_err}")
        try:
            cached_session = await redis_cache.get_session_state(str(payload.session_id))
            if cached_session:
                prev_ctx = cached_session.get("previous_context", "")
                answer_snippet = answer[:150] + "..." if len(answer) > 150 else answer
                new_entry = f"Q: {question}\nA: {answer_snippet}"
                if prev_ctx and prev_ctx != "None.":
                    parts = [p.strip() for p in prev_ctx.split("Q: ") if p.strip()]
                    parts.append(f"{question}\nA: {answer_snippet}")
                    cached_session["previous_context"] = "\n".join(
                        [f"Q: {p}" for p in parts[-2:]]
                    )
                else:
                    cached_session["previous_context"] = new_entry
                await redis_cache.set_session_state(str(payload.session_id), cached_session)
        except Exception as e:
            logger.warning(f"Failed to update previous_context in Redis cache: {e}")
        return qa
    else:
        import datetime as _dt
        return {
            "id":           uuid.uuid4(),
            "session_id":   None,
            "question":     question,
            "answer":       answer,
            "source_type":  payload.source_type,
            "created_at":   _dt.datetime.utcnow(),
        }


_background_saves: set = set()


def _spawn_background(coro) -> None:
    """Run a post-response save without blocking the response; keep a reference so it is not GC'd mid-run."""
    import asyncio
    task = asyncio.create_task(coro)
    _background_saves.add(task)
    task.add_done_callback(_background_saves.discard)


@router.post("/answer/stream", dependencies=[Depends(rate_limit(max_requests=120, window_seconds=60, key_prefix="stream"))])
async def generate_answer_stream(
    payload: AnswerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    await _enforce_daily_answer_limit(current_user, db)
    ctx = await _prepare_answer_context(payload, db, current_user=current_user)
    await _enforce_answer_entitlement(current_user, ctx.session_uuid)
    # Screenshots keep the JSON contract (the client parses it); everything else streams plain text.
    use_headline = bool(payload.headline) and ctx.mode != "screenshot"
    # Notes for likely follow-ups come after a marker; the client only ever gets the text before it.
    prepare_followups = bool(payload.session_id) and ctx.mode not in ("screenshot", "introduction")
    sys_prompt = ctx.system_prompt(output="json" if ctx.mode == "screenshot" else "text", headline=use_headline,
                                   prepare_followups=prepare_followups)
    # Same resolution stream_llm does internally — used for the token-cost ledger below.
    resolved_model = resolve_model_by_task(payload.model, sys_prompt)

    _source_stream = (
        payload.source_type
        if payload.source_type in ("manual", "transcript", "screenshot")
        else ("manual" if payload.question else "transcript")
    )
    _log_prompt_to_file(
        question=ctx.latest_question,
        system_prompt=sys_prompt,
        user_prompt=ctx.context_message,
        prompt_type=ctx.mode,
        source_type=_source_stream,
    )

    import time as _time
    stream_t0 = _time.perf_counter()
    from app.pipeline import answer as answer_pipeline
    from app.services import repeat_answers
    # Asked again in this session: give the model the earlier answer and ask for a better one.
    # Screenshots are left out: the same words can come with a different image.
    repeat_sid = str(payload.session_id) if (payload.session_id and ctx.mode != "screenshot") else None
    user_message = ctx.context_message
    previous = await repeat_answers.previous_answer(repeat_sid, ctx.latest_question)
    if previous:
        user_message = user_message + repeat_answers.improve_instruction(previous)
    # Routing target: question type (a follow-up takes the previous question's), canary bucket; screenshots route
    # by vision, not by question type.
    from app.routing import live as route_live
    route_ctx = (await route_live.route_context(repeat_sid, ctx.latest_question)
                 if ctx.mode != "screenshot" else None)
    if answer_pipeline.enabled():
        # R7 phase 3: explicit routing task (live_answer / screenshot), one plan up front, hedging for live answers.
        a_state = answer_pipeline.AnswerState(question=ctx.latest_question or "", mode=ctx.mode,
                                              requested_model=payload.model, route_ctx=route_ctx)
        answer_pipeline.route(answer_pipeline.classify(a_state), sys_prompt)
        llm_stream = answer_pipeline.generate(a_state, user_message, sys_prompt,
                                              stream_fn=stream_llm_with_failover)
    else:
        llm_stream = stream_llm_with_failover(
            prompt=user_message,
            system_prompt=sys_prompt,
            model=payload.model,
            response_json=False,  # plain-text stream (sub-1s TTFT)
            route_ctx=route_ctx,
        )
    # Pull the first chunk before the response starts so "no provider available" becomes a
    # 503 problem response (handled in main.py) instead of a half-open stream. Never canned text.
    try:
        first_chunk = await llm_stream.__anext__()
    except StopAsyncIteration:
        first_chunk = None

    async def stream_generator():
        gen_id = getattr(payload, "generation_id", None) or f"gen-{uuid.uuid4().hex[:12]}"
        splitter = FollowupSplitter() if prepare_followups else None
        accumulated_chunks = []
        rest_pending = False  # the follow-up notes are still streaming after the client's answer ended
        if first_chunk:
            accumulated_chunks.append(first_chunk)
            out = splitter.feed(first_chunk) if splitter else first_chunk
            if out:
                yield out
        try:
            if splitter and splitter.found:
                rest_pending = True
            else:
                async for chunk in llm_stream:
                    accumulated_chunks.append(chunk)
                    out = splitter.feed(chunk) if splitter else chunk
                    if out:
                        yield out
                    if splitter and splitter.found:
                        # The answer is complete: end the client's stream now, collect the notes in the background.
                        rest_pending = True
                        break
        except (LLMUnavailableError, LLMStreamInterruptedError) as stream_err:
            # Provider failed after visible output: end the stream and persist nothing, so a
            # partial/spliced answer is never stored as complete. The client retries as a new generation.
            logger.warning(f"[AnswerStream] Stream interrupted ({type(stream_err).__name__}); answer not persisted.")
            return
        if splitter and not splitter.found:
            tail = splitter.flush()
            if tail:
                yield tail

        async def _finish() -> None:
            if splitter is not None:
                if rest_pending:
                    try:
                        async for chunk in llm_stream:
                            splitter.feed(chunk)
                    except Exception as notes_err:  # the notes are optional; the answer is already complete
                        logger.info(f"[AnswerStream] Follow-up notes cut short ({type(notes_err).__name__})")
                key = followup_cache_key(str(payload.session_id))
                try:
                    notes = splitter.followups[:1500]
                    if notes:
                        await redis_cache.set_cached_item(key, notes, expire_seconds=1800)
                    else:
                        await redis_cache.delete_cached_item(key)  # don't carry an older answer's notes forward
                except Exception as cache_err:
                    logger.warning(f"[AnswerStream] Could not cache follow-up notes: {type(cache_err).__name__}")
            await _after_stream(splitter.answer if splitter is not None else "".join(accumulated_chunks), gen_id)

        _spawn_background(_finish())

    async def _after_stream(full_response: str, gen_id: str) -> None:
        # Parse the question line off and save to DB
        question = ctx.latest_question
        answer = full_response

        if use_headline:
            clean_q, rest = split_headline(full_response)
            if clean_q:
                question, answer = clean_q, rest

        # Handle JSON fallback (backwards compatibility)
        if full_response.strip().startswith("{"):
            try:
                cleaned = full_response.strip()
                if cleaned.startswith("```json"):
                    cleaned = cleaned[7:]
                elif cleaned.startswith("```"):
                    cleaned = cleaned[3:]
                if cleaned.endswith("```"):
                    cleaned = cleaned[:-3]
                cleaned = cleaned.strip()
                start_idx = cleaned.find('{')
                end_idx   = cleaned.rfind('}')
                if start_idx != -1 and end_idx != -1:
                    cleaned = cleaned[start_idx:end_idx + 1]
                data = json.loads(cleaned, strict=False)
                ai_question = (data.get("question") or "").strip()
                question = ai_question or ctx.latest_question or "Interview Question"
                answer   = data.get("answer", full_response).strip()
            except Exception as e:
                logger.warning("Streamed answer was not valid JSON (%s, chars=%d); using it as plain text",
                               type(e).__name__, len(full_response or ""))

        # Kept so a repeat of this question in the session can improve on it, and so later follow-ups
        # ("how do you use it?") can be linked to it.
        await repeat_answers.store(repeat_sid, ctx.latest_question, answer)
        if route_ctx is not None and answer:
            # B.5 / B.9: which model answered, and whether the answer passed the deterministic checks.
            try:
                from app.services.response_validator import ResponseValidator
                checks = ResponseValidator.validate_completed_answer(ctx.latest_question or "", answer,
                                                                     ctx.allow_first_person_claims)
                route_live.answer_finished(route_ctx, bool(checks["claim"]["valid"])
                                           and bool(checks["relevance"]["relevant"]))
            except Exception as sig_err:
                logger.debug(f"[AnswerStream] routing signal skipped ({type(sig_err).__name__})")
            await route_live.remember(repeat_sid, ctx.latest_question, route_ctx, final=True)
        if repeat_sid:
            from app.services.context_orchestrator import context_orchestrator
            await context_orchestrator.record_question(repeat_sid, question or ctx.latest_question)

        # Save after the stream has closed, so the client gets its end-of-answer at once instead of
        # waiting for the QA row, token ledger, provenance and cache writes (several DB round trips).
        async def _save_after_stream() -> None:
            if ctx.session and ctx.session_uuid:
                try:
                    from app.db.database import SessionLocal
                    async with SessionLocal() as db_session:
                        qa_repo = QARepository(db_session)
                        await qa_repo.create(
                            session_id=ctx.session_uuid,
                            question=question,
                            answer=answer,
                            source_type=payload.source_type,
                        )
                        await db_session.commit()

                        # Record AI token usage & estimated cost ledger
                        try:
                            p_len = len(sys_prompt) + len(ctx.context_message)
                            p_tok = max(1, p_len // 4)
                            c_tok = max(1, len(answer) // 4)
                            from app.core.model_registry import model_registry
                            reg_cost = model_registry.estimate_cost(resolved_model or "", p_tok, c_tok)
                            cost = 0.0
                            m_low = (resolved_model or "gemini").lower()
                            if "flash" in m_low: cost = (p_tok * 0.075 + c_tok * 0.30) / 1_000_000
                            elif "4o-mini" in m_low or "luna" in m_low or "sol" in m_low: cost = (p_tok * 0.15 + c_tok * 0.60) / 1_000_000
                            elif "opus" in m_low or "haiku" in m_low: cost = (p_tok * 0.25 + c_tok * 1.25) / 1_000_000
                            elif "fable" in m_low or "sonnet" in m_low: cost = (p_tok * 3.00 + c_tok * 15.00) / 1_000_000
                            elif "astra" in m_low or "terra" in m_low or "gpt-4o" in m_low: cost = (p_tok * 2.50 + c_tok * 10.00) / 1_000_000
                            else: cost = (p_tok * 0.10 + c_tok * 0.30) / 1_000_000
                            if reg_cost is not None:
                                cost = reg_cost  # DB-backed registry pricing wins over the legacy heuristics

                            from app.db.models import AITokenUsage
                            from app.core.context import get_trace_id, get_user_id
                            from sqlalchemy import select
                            existing_usage = (
                                await db_session.execute(select(AITokenUsage).where(AITokenUsage.generation_id == gen_id))
                            ).scalar_one_or_none()
                            if existing_usage is None:
                                u_id = get_user_id()
                                t_id = get_trace_id()
                                elapsed_ms = max(1, int((_time.perf_counter() - stream_t0) * 1000))
                                from app.services.response_validator import ResponseValidator, AnswerProvenanceService
                                from app.core.telemetry import metrics_registry

                                val_res = ResponseValidator.validate_completed_answer(ctx.latest_question or "", answer, ctx.allow_first_person_claims)
                                if not val_res["claim"]["valid"]:
                                    metrics_registry.incr("answers.claim_guard_flagged")
                                if not val_res["relevance"]["relevant"]:
                                    metrics_registry.incr("answers.relevance_flagged")
                                metrics_registry.incr("answers.stream_completed")
                                metrics_registry.observe("answers.stream_latency_ms", float(elapsed_ms))

                                provider_name = "gemini" if "gemini" in m_low else ("anthropic" if "claude" in m_low or "fable" in m_low else "openai")
                                token_record = AITokenUsage(
                                    user_id=str(u_id) if u_id else (str(ctx.session.user_id) if ctx.session and ctx.session.user_id else None),
                                    session_id=str(ctx.session_uuid) if ctx.session_uuid else None,
                                    endpoint="/api/answer/stream",
                                    model=resolved_model or "unknown",
                                    provider=provider_name,
                                    prompt_tokens=p_tok,
                                    completion_tokens=c_tok,
                                    total_tokens=p_tok + c_tok,
                                    estimated_cost_usd=round(cost, 6),
                                    duration_ms=elapsed_ms,
                                    trace_id=t_id,
                                    generation_id=gen_id,
                                )
                                db_session.add(token_record)
                                await AnswerProvenanceService.persist_generation(
                                    db=db_session,
                                    generation_id=gen_id,
                                    session_id=str(ctx.session_uuid),
                                    question_id="default",
                                    question_version=1,
                                    generation_version=1,
                                    is_provisional=False,
                                    status="completed",
                                    provider=provider_name,
                                    model_id=resolved_model or "unknown",
                                    context_fingerprint=ctx.context_fingerprint,
                                    answer_text=answer,
                                    validation_status="passed" if val_res["valid"] else "flagged",
                                    source_manifest=ctx.source_manifest,
                                )
                                await db_session.commit()
                        except Exception as t_err:
                            logger.debug(f"Failed to record token usage in stream: {t_err}")
                        try:
                            cached_session = await redis_cache.get_session_state(
                                str(payload.session_id)
                            )
                            if cached_session:
                                prev_ctx = cached_session.get("previous_context", "")
                                answer_snippet = answer[:150] + "..." if len(answer) > 150 else answer
                                new_entry = f"Q: {question}\nA: {answer_snippet}"
                                if prev_ctx and prev_ctx != "None.":
                                    parts = [
                                        p.strip() for p in prev_ctx.split("Q: ") if p.strip()
                                    ]
                                    parts.append(f"{question}\nA: {answer_snippet}")
                                    cached_session["previous_context"] = "\n".join(
                                        [f"Q: {p}" for p in parts[-2:]]
                                    )
                                else:
                                    cached_session["previous_context"] = new_entry
                                await redis_cache.set_session_state(
                                    str(payload.session_id), cached_session
                                )
                        except Exception as e:
                            logger.warning(
                                f"Failed to update previous_context in Redis cache inside "
                                f"stream generator: {e}"
                            )
                except Exception as db_err:
                    logger.error(f"Failed to save QA record in streaming endpoint: {db_err}")

        await _save_after_stream()

    # The request session is done (the generator saves with its own session). Commit now so its connection
    # goes back to the pool instead of sitting idle in a transaction for the whole stream: the server drops
    # such connections, and get_db's commit after the stream then failed with PendingRollbackError.
    await db.commit()
    return StreamingResponse(
        stream_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )

@router.get("/sessions/{session_id}/answers", response_model=List[AnswerResponse])
async def list_session_answers(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    
    repo = QARepository(db)
    qas = await repo.list_by_session(session_id)
    return qas


class ScoreResumeRequest(BaseModel):
    resume_content: Optional[str] = None
    jd_content: Optional[str] = None
    role: Optional[str] = None
    company: Optional[str] = None
    model: Optional[str] = None
    transcript: Optional[str] = None

@router.post("/answers/transcript",
             dependencies=[Depends(rate_limit(max_requests=20, window_seconds=60, key_prefix="score"))])
async def score_resume_transcript(
    payload: ScoreResumeRequest,
    current_user: User = Depends(get_current_user),
):
    resume_text = payload.resume_content or ""
    jd_text = payload.jd_content or ""
    role = payload.role or "Software Engineer"
    company = payload.company or "Target Company"

    from datetime import datetime
    now = datetime.utcnow()
    current_date_str = now.strftime("%B %d, %Y")
    current_year = now.year

    if payload.transcript and not (resume_text or jd_text):
        prompt = payload.transcript
    else:
        if not jd_text:
            jd_info = f"Target Role: {role} at {company}"
        else:
            jd_info = f"Job Description:\n{fence('job_description', jd_text)}"

        prompt = f"""
Analyze the candidate's Resume against the Target Job/Role details.
Rate the suitability and match strength from 0 to 100 based on specific criteria.

Rules for Scoring:
- Compare the technical stack, programming languages, frameworks, databases, and tools in the candidate's resume to the job description.
- Calculate the percentage of required skills and years of experience that the candidate possesses.
- Award points based on role relevancy and past projects matching the target job description.
- The current date is {current_date_str} (Year: {current_year}). Calculate all years of experience relative to this date.
- Do NOT penalize the candidate or lower the score because a job has ended in the past, or because its dates are below the current date/month/year. All historical experience listed counts fully towards their experience match.
- If the candidate meets the core technical requirements (e.g., Java, Spring Boot, etc. for a Java Developer role), grade them highly.
- You must respond with ONLY a single integer score between 0 and 100 based on your calculation. Do NOT include any other text, reasoning, markdown or explanation.

{jd_info}

Candidate Resume:
{fence('resume', resume_text) if resume_text else "No resume content provided. Assume generic match."}

{DATA_REMINDER}

Score:
""".strip()

    system_prompt = "You are an expert technical recruiter. You rate resume match strength precisely. " + DATA_RULE

    # A score is one number and nothing is shown until it returns, so any configured provider may produce it:
    # try the rules-based failover chain (it used to be pinned to one OpenAI model, which failed whenever
    # that provider was rate-limited).
    import re
    from app.services.ai_service import failover_model_chain
    last_error = "no model available"
    for model_name in failover_model_chain(None, system_prompt):
        try:
            raw_score = await call_llm(
                prompt=prompt,
                system_prompt=system_prompt,
                model=model_name or None,
                throw_on_error=True,
                temperature=0.0,
            )
        except Exception as e:
            last_error = type(e).__name__
            logger.warning(f"[ResumeScore] model {model_name or 'default'} failed ({last_error}); trying next")
            continue
        match = re.search(r"\d{1,3}", raw_score or "")  # first number: "85/100" is 85, not 85100
        if not match:
            last_error = "non-numeric response"
            logger.warning(f"[ResumeScore] model {model_name or 'default'} returned no number; trying next")
            continue
        return {"answer": str(max(0, min(100, int(match.group(0)))))}
    logger.error(f"[ResumeScore] all models failed (last: {last_error})")
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The AI scoring service is unavailable right now. Try again in a moment.",
    )

class WarmupRequest(BaseModel):
    resume_id: Optional[str] = None
    resume_content: Optional[str] = None
    doc_id: Optional[str] = None
    doc_content: Optional[str] = None
    prompt_id: Optional[str] = None
    prompt_content: Optional[str] = None

@router.post("/answers/warmup", dependencies=[Depends(rate_limit(max_requests=30, window_seconds=60, key_prefix="warmup"))])
async def warmup_cache(
    payload: WarmupRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Load the caller's own resume / knowledge doc / prompt into the cache from the database.
    The *_content fields are ignored: cached text always comes from rows the caller owns, so this endpoint
    can't be used to plant text under another user's ids (it used to write client text under any id)."""
    from app.db.repositories import JDRepository
    from app.db.models import Resume
    if payload.resume_id:
        try:
            resume = await db.get(Resume, uuid.UUID(payload.resume_id))
        except (ValueError, TypeError):
            resume = None
        if resume is not None and resume.user_id == current_user.id and resume.parsed_content:
            await redis_cache.set_resume(str(resume.id), resume.parsed_content)
    for doc_id in (payload.doc_id, payload.prompt_id):
        if doc_id:
            # Loads from the DB with the ownership check and caches the doc with its owner.
            await context_orchestrator._load_knowledge_doc(doc_id, JDRepository(db), current_user.id)
    return {"status": "success"}


class PrewarmQuestionRequest(BaseModel):
    session_id: Optional[str] = None
    partial_question: str
    resume_content: Optional[str] = None
    knowledge_content: Optional[str] = None

@router.post("/answers/prewarm-question", dependencies=[Depends(rate_limit(max_requests=60, window_seconds=60, key_prefix="prewarm"))])
async def prewarm_question_context(
    payload: PrewarmQuestionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Pre-warms the full prompt context into Redis as soon as the interviewer starts
    forming a question. By the time the user clicks Answer, context is already cached
    and the backend skips straight to the LLM call — eliminating preparation latency.
    """
    import asyncio
    from app.services.prompt_builder import prompt_builder
    from app.services.transcript_intelligence import transcript_engine
    from app.services.context_orchestrator import context_orchestrator
    from app.db.database import SessionLocal

    # The prepared context is cached under the session id and later used for that session's answers, so
    # only the session's owner may prepare it. Without a session there is nothing to cache it under.
    try:
        session_id_parsed = uuid.UUID(payload.session_id) if payload.session_id else None
    except (ValueError, TypeError):
        session_id_parsed = None
    if session_id_parsed is None:
        return {"status": "skipped"}
    await verify_session_ownership(session_id_parsed, current_user, db, allow_anonymous_legacy=False)

    try:
        # Detect intent + technologies from partial question text (Synchronous call)
        analysis = transcript_engine.analyze(payload.partial_question)
        keywords = list(analysis.get("detected_technologies", set())) + list(analysis.get("keywords", []))

        # Build and cache the full prepared prompt in the background (fire-and-forget)
        async def _build_and_cache():
            try:
                # Open a safe, independent DB session specifically for the background thread
                async with SessionLocal() as db:
                    user_id = current_user.id
                    session_jd_id = None
                    db_session = None
                    resume_content = payload.resume_content
                    knowledge_content = payload.knowledge_content

                    if session_id_parsed:
                        try:
                            from app.db.models import Session
                            db_session = await db.get(Session, session_id_parsed)
                            if db_session:
                                user_id = db_session.user_id
                                session_jd_id = db_session.job_description_id
                        except Exception as dbe:
                            logger.debug(f"Pre-warm session lookup fallback: {dbe}")
                            db_session = None

                    context = await context_orchestrator.prepare_context(
                        session_id=session_id_parsed,
                        user_id=user_id,
                        db=db,
                        keywords=keywords,
                        technologies=list(analysis.get("detected_technologies", set())),
                        resume_content=resume_content,
                        knowledge_content=knowledge_content,
                        session_jd_id=session_jd_id
                    )

                    # Update prompt builder with context
                    await prompt_builder.update_session_prompt(
                        str(session_id_parsed),
                        analysis,
                        context,
                        payload.partial_question
                    )

                    # Update cached session state with metadata and prewarmed_context packet
                    cached_session = await redis_cache.get_session_state(str(session_id_parsed))
                    if not cached_session:
                        cached_session = {}
                    
                    role_info = f"Role: {db_session.role_name if db_session else 'Software Engineer'} at {db_session.company_name if db_session else 'Target Company'}"
                    cached_session.update({
                        "metadata_loaded": True,
                        "resume_context": context["resume_context"],
                        "knowledge_context": context["knowledge_context"],
                        "jd_context": context.get("jd_context", "None loaded."),
                        "previous_context": context["previous_context"],
                        "reasoning_focus": context["reasoning_focus"],
                        "prewarmed_context": {
                            "role_info": role_info,
                            "jd_context": context.get("jd_context", "None loaded."),
                            "resume_context": context.get("resume_context", "None loaded."),
                            "candidate_memories": context.get("knowledge_context", "None loaded."),
                            "previous_context": context.get("previous_context", "None."),
                            "keywords": keywords,
                            # what this packet was built for (prewarm_packet_matches); in-process cache only
                            "for_question": payload.partial_question,
                            "selection": knowledge_selection(knowledge_content),
                        }
                    })
                    await redis_cache.set_session_state(str(session_id_parsed), cached_session)

                logger.info(f"Pre-warm complete for session {payload.session_id}: chars={len(payload.partial_question)}")
            except Exception as e:
                logger.warning(f"Pre-warm background task failed: {e}")

        asyncio.ensure_future(_build_and_cache())
        return {"status": "pre-warming"}
    except Exception as e:
        logger.warning(f"Pre-warm request error: {e}")
        return {"status": "skipped"}

class SessionOverviewRequest(BaseModel):
    session_id: Optional[str] = None
    transcript: str = Field(..., max_length=200_000)
    qa_history: Optional[str] = Field(None, max_length=100_000)

@router.post("/sessions/overview", dependencies=[Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="overview"))])
async def generate_session_overview(
    payload: SessionOverviewRequest,
    current_user: User = Depends(get_current_user),
):
    system_prompt = (
        "You are an expert interviewer. You review the candidate's live interview transcripts "
        "and Q&A answers, and provide a concise overview of their performance: key strengths, "
        "improvement points, and recommendations. Respond in clear, professional paragraphs.\n"
        + DATA_RULE
    )
    prompt = (
        f"Based on the following transcript and Q&A history, generate a structured overview of the session:\n\n"
        f"{fence('transcript', payload.transcript)}\n\n"
    )
    if payload.qa_history:
        prompt += f"{fence('qa_history', payload.qa_history)}\n\n"
        
    prompt += DATA_REMINDER

    try:
        raw_overview = await call_llm(
            prompt=prompt,
            system_prompt=system_prompt,
            model=settings.OPENAI_MODEL,   # gpt-4.1-mini obeyed instructions hidden in the text (redteam_prompts.py)
            throw_on_error=True,
            temperature=0.3
        )
        return {"overview": raw_overview}
    except Exception as e:
        logger.error(f"Error generating session overview: {e}")
        return {"overview": "Failed to generate AI session overview."}
