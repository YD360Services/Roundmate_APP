from sqlalchemy.ext.asyncio import AsyncSession
import uuid
from typing import Any, Dict, Optional

import json
import logging

logger = logging.getLogger("roundmate.context_service")

from app.db.repositories import SessionRepository, ResumeRepository, JDRepository, KnowledgeRepository, QARepository
from app.db.models import JobDescription, Resume, KnowledgeDocument

async def build_session_context(
    session_id: Optional[uuid.UUID],
    latest_question: str,
    db: AsyncSession,
    resume_content: Optional[str] = None,
    knowledge_content: Optional[str] = None,
    session=None,
    user_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Gather the candidate context for one answer. Returns data only; prompt wording lives in prompt_builder."""
    from app.core.telemetry import span_tracer
    with span_tracer.start_span("context.build") as span:
        context = await _build_session_context(session_id, latest_question, db, resume_content,
                                               knowledge_content, session, user_id)
        manifest = context.get("source_manifest") or {}
        span["attributes"].update({
            "context.has_resume": bool(manifest.get("has_resume")),
            "context.has_jd": bool(manifest.get("has_jd")),
            "context.has_knowledge": bool(manifest.get("has_knowledge")),
            "context.answerability_mode": str(manifest.get("answerability_mode") or ""),
            "context.primary_label": str(manifest.get("primary_label") or ""),
        })
        return context


async def _build_session_context(
    session_id: Optional[uuid.UUID],
    latest_question: str,
    db: AsyncSession,
    resume_content: Optional[str] = None,
    knowledge_content: Optional[str] = None,
    session=None,
    caller_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    from app.services.transcript_intelligence import transcript_engine
    from app.services.context_orchestrator import context_orchestrator

    if session is None and session_id:
        session = await SessionRepository(db).get_by_id(session_id)
    user_id = session.user_id if session else None
    # Whose resume/doc ids from the request may be loaded: the session's owner, else the authenticated caller
    # (ids that user doesn't own are ignored by the orchestrator). Without a session the caller's id is used
    # only when the request names ids, so it doesn't switch on the "load all my documents" fallbacks.
    context_owner = user_id or (caller_id if (resume_content or knowledge_content) else None)
    session_jd_id = session.job_description_id if session else None

    analysis = transcript_engine.analyze(latest_question)
    context = await context_orchestrator.prepare_context(
        session_id=session_id,
        user_id=context_owner,
        db=db,
        keywords=analysis.get("keywords", []),
        technologies=analysis.get("technologies", []),
        resume_content=resume_content,
        knowledge_content=knowledge_content,
        session_jd_id=session_jd_id,
    )

    # 3. Retrieve Technical RAG Semantic Knowledge via Hybrid + Deadline Retrieval (Tasks 36 & 37)
    if user_id:
        try:
            from app.services.rag_service import rag_service, ParallelRetrievalOrchestrator
            rag_bundle = await ParallelRetrievalOrchestrator.gather_with_deadline(
                {
                    "hybrid": rag_service.retrieve_hybrid(
                        db=db,
                        query=latest_question,
                        user_id=str(user_id),
                        top_k=3,
                    )
                },
                timeout_s=0.5,
            )
            rag_chunks = (rag_bundle.get("hybrid") or {}).get("data") or []
            if rag_chunks:
                context["rag_context"] = rag_service.format_rag_context(rag_chunks)
                # If knowledge_context was default empty, replace/augment with RAG context
                if context.get("knowledge_context") in ("None loaded.", "", None):
                    context["knowledge_context"] = context["rag_context"]
                else:
                    context["knowledge_context"] = f"{context['knowledge_context']}\n\n{context['rag_context']}"
        except Exception as e:
            logger.debug(f"[ContextService] Technical RAG retrieval skipped: {e}")

    context["role_info"] = role_info_for(session)

    # 4. Wire LLD v1.3 Answerability, Multi-Label Classification, Pronoun Resolution & Manifest (Items 28, 29, 30, 31, 32, 39, 40)
    import hashlib
    conv_state = await context_orchestrator.get_conversation_state(str(session_id)) if session_id else {"entities": []}
    pronoun_res = context_orchestrator.resolve_pronoun_reference(
        latest_question, active_entities=conv_state.get("entities", [])
    )
    # Structured, provenance-tagged project evidence (LLD #13). Falls back to raw resume text.
    if user_id:
        try:
            from app.services.candidate_facts import candidate_evidence_text
            evidence = await candidate_evidence_text(db, str(user_id))
            if evidence:
                context["candidate_evidence"] = evidence
                # Put source-tagged evidence ahead of raw resume text so first-person claims can cite it.
                raw_resume = context.get("resume_context") or ""
                context["resume_context"] = (
                    "Candidate project evidence (source-tagged; unconfirmed items are not verified):\n"
                    + evidence
                    + (f"\n\n{raw_resume}" if raw_resume else "")
                )
        except Exception as ev_err:
            logger.debug(f"[context] candidate evidence unavailable ({type(ev_err).__name__})")
    answerability = context_orchestrator.classify_answerability_mode(
        pronoun_res["resolved_question"],
        candidate_projects_text=context.get("candidate_evidence") or context.get("resume_context", ""),
    )
    q_class = transcript_engine.classify_multi_label_question(latest_question)
    # Labels are dicts; the old code compared/joined dicts as strings and raised TypeError here.
    secondary_labels = [
        lbl["label"] for lbl in (q_class.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("label") != q_class.get("primary_label")
    ]
    context["question_labels"] = [lbl["label"] for lbl in (q_class.get("labels") or []) if isinstance(lbl, dict)]
    context["question_domains"] = [d["domain"] for d in (q_class.get("domains") or [])]
    context["answer_dimensions"] = q_class.get("answer_dimensions") or {}
    if secondary_labels:
        existing_focus = context.get("reasoning_focus", "")
        context["reasoning_focus"] = f"{existing_focus} Secondary dimensions: {', '.join(secondary_labels)}.".strip()

    # Check intelligence governance consent (Item 32)
    consent_granted = False
    if user_id:
        try:
            from app.cache.redis import redis_cache
            raw_consent = await redis_cache.get_cached_item(f"rm:privacy:consent:{user_id}")
            if raw_consent:
                consent_granted = bool(json.loads(raw_consent).get("opt_in_consent", False))
        except Exception:
            consent_granted = False

    # Update conversation state with active topic, entities, and rolling summary (Item 28)
    if session_id:
        try:
            entities = list(dict.fromkeys((analysis.get("technologies") or []) + (analysis.get("keywords") or [])[:4]))
            await context_orchestrator.update_conversation_state(
                str(session_id),
                active_topic=q_class.get("primary_label", "general"),
                entities=entities,
                summary_text=context.get("previous_context", ""),
            )
        except Exception as cs_err:
            logger.debug(f"[ContextService] Conversation state update skipped: {cs_err}")

    manifest = {
        "has_resume": context.get("resume_context") not in ("None loaded.", "", None),
        "has_jd": context.get("jd_context") not in ("None loaded.", "", None),
        "has_knowledge": context.get("knowledge_context") not in ("None loaded.", "", None),
        "answerability_mode": answerability["mode"],
        "primary_label": q_class["primary_label"],
        "consent_granted": consent_granted,
    }
    fp_raw = f"{pronoun_res['resolved_question']}|{context.get('resume_context','')[:200]}|{answerability['mode']}"
    context["answerability"] = answerability
    context["question_classification"] = q_class
    context["resolved_question"] = pronoun_res["resolved_question"]
    # LLD #29: keep the resolution's confidence and evidence so it is stored with the turn.
    context["pronoun_resolution"] = {
        k: pronoun_res.get(k) for k in ("resolved", "bound_entity", "confidence", "evidence")
    }
    context["source_manifest"] = manifest
    context["context_fingerprint"] = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()
    return context


def role_info_for(session) -> str:
    role = getattr(session, "role_name", None) if session else None
    company = getattr(session, "company_name", None) if session else None
    if role and company:
        return f"Interviewing for: {role} at {company}"
    if role or company:
        return f"Interviewing for: {role or company}"
    return ""
