"""
Module ownership map (LLD #3: modular monolith, 12 domains).

The code is still laid out by technical layer (api/, services/, core/, db/, cache/, schemas/). Moving files
into per-domain packages would touch every import in the app, the tests and the deploy, so instead every
module is assigned here to exactly one owning domain, and tests/test_module_boundaries.py enforces:

  * every module under app/ is listed (a new file must pick an owner), and every listed module exists;
  * dependency direction api -> services -> platform: nothing outside app/api (and main) imports app.api,
    and platform modules never import services or api;
  * the boundary protocols in app/core/interfaces.py are satisfied by the real implementations.

"platform" and "jobs" are the shared layers from the target layout, not domains.
"""
from typing import Dict, List

DOMAINS = (
    "identity", "users", "interviews", "audio_gateway", "transcript", "conversation",
    "questions", "candidate", "knowledge", "llm", "answers", "usage_audit",
)
LAYERS = ("platform", "jobs")

MODULE_OWNERS: Dict[str, str] = {
    # platform: config, logging, telemetry, errors, db, cache; no domain imports
    "app.main": "platform",
    "app.domains": "platform",
    "app.core.config": "platform",
    "app.core.context": "platform",
    "app.core.errors": "platform",
    "app.core.idempotency": "platform",
    "app.core.interfaces": "platform",
    "app.core.logging": "platform",
    "app.core.metric_catalog": "platform",
    "app.core.middleware": "platform",
    "app.core.process_stats": "platform",
    "app.core.rate_limiter": "platform",
    "app.core.reliability": "platform",
    "app.core.alerts": "platform",
    "app.core.telemetry": "platform",
    "app.core.uploads": "platform",
    "app.core.traffic_limits": "platform",
    "app.core.untrusted": "platform",
    "app.core.socket_events": "platform",
    "app.db.database": "platform",
    "app.db.auto_migrate": "platform",
    "app.db.types": "platform",
    "app.db.models": "platform",
    "app.db.repositories": "platform",
    "app.cache.keys": "platform",
    "app.cache.redis": "platform",
    "app.schemas.common": "platform",
    "app.schemas.ingestion": "knowledge",
    "app.api.health": "platform",
    # jobs: handlers for ingest, deletion, summaries, aggregation
    "app.core.job_queue": "jobs",
    # identity: tokens, OAuth, principal resolution
    "app.api.auth": "identity",
    "app.api.firebase_auth": "identity",
    "app.services.auth_email": "identity",
    "app.services.firebase_admin_api": "identity",
    "app.core.deps": "identity",
    "app.core.security": "identity",
    "app.core.session_tokens": "identity",
    "app.core.two_step": "identity",
    "app.api.two_step": "identity",
    "app.core.user_utils": "identity",
    # users: plans/entitlements, admin, support
    "app.api.admins": "users",
    "app.api.billing": "users",
    "app.api.notifications": "users",
    "app.api.support": "users",
    "app.api.tickets": "users",
    "app.services.entitlements": "users",
    "app.services.receipt_email": "users",
    "app.services.plan_limits": "users",
    "app.services.support_assistant": "users",
    "app.services.product_guide": "users",
    # interviews: session aggregate, state machine, retention and deletion
    "app.api.privacy": "interviews",
    "app.api.sessions": "interviews",
    "app.api.companies": "interviews",            # target-company suggestions for session setup
    "app.services.company_directory": "interviews",
    "app.schemas.session": "interviews",
    "app.services.scoped_deletion": "interviews",
    "app.services.data_export": "interviews",
    "app.services.session_lifecycle": "interviews",
    "app.services.session_cleanup": "interviews",
    "app.services.session_summary": "interviews",
    # audio_gateway: WS endpoint, framing, ASR adapters
    "app.api.websockets": "audio_gateway",
    "app.api.mock_transcription": "audio_gateway",
    "app.services.speaker_roles": "transcript",
    "app.schemas.websocket_events": "audio_gateway",
    "app.services.audio_validator": "audio_gateway",
    "app.services.deepgram_service": "audio_gateway",
    # transcript: segments, normalization, correction, vocabulary
    "app.api.transcripts": "transcript",
    "app.schemas.transcript": "transcript",
    "app.services.asr_eval": "transcript",
    "app.services.transcript_corpus": "transcript",
    "app.services.transcript_intelligence": "transcript",
    "app.services.transcript_vocab": "transcript",
    # conversation: turns, recent history, conversation state
    "app.services.context_service": "conversation",
    # questions: prediction, classification
    "app.services.predictive_engine": "questions",
    # candidate: profile facts, resumes, evidence
    "app.api.resumes": "candidate",
    "app.schemas.resume": "candidate",
    "app.services.candidate_facts": "candidate",
    "app.services.candidate_memory": "candidate",
    "app.services.practice_memory": "candidate",
    # knowledge: documents, chunks, embeddings, retrieval, interview intelligence
    "app.api.intelligence": "knowledge",
    "app.api.job_descriptions": "knowledge",
    "app.api.knowledge": "knowledge",
    "app.schemas.job_description": "knowledge",
    "app.schemas.knowledge": "knowledge",
    "app.services.document_text": "knowledge",
    "app.services.cpu_pool": "knowledge",
    "app.services.chunking": "knowledge",
    "app.services.reranking": "knowledge",
    "app.services.context_assembly": "knowledge",
    "app.services.document_profile": "knowledge",
    "app.services.public_fetcher": "knowledge",
    "app.core.pii": "platform",            # used by the log filter and by ingestion
    "app.services.embedding_service": "knowledge",
    "app.services.interview_intelligence": "knowledge",
    "app.services.shared_redaction": "knowledge",
    "app.services.object_storage": "knowledge",
    "app.services.rag_service": "knowledge",
    "app.services.query_normalization": "knowledge",
    "app.services.near_duplicates": "knowledge",
    # llm: providers, registry, prompt policy, context assembly
    "app.core.model_registry": "llm",
    "app.api.model_catalog": "llm",
    "app.services.ai_service": "llm",
    "app.services.repeat_answers": "llm",
    "app.services.context_orchestrator": "llm",
    "app.services.llm_adapter": "llm",
    "app.services.agent": "llm",
    "app.routing.features": "llm",
    "app.routing.policy": "llm",
    "app.routing.router": "llm",
    "app.routing.stats": "llm",
    "app.routing.decision_log": "llm",
    "app.routing.profile": "llm",
    "app.routing.live": "llm",
    "app.routing.evals": "llm",
    "app.routing.slo": "llm",
    "app.routing.replay": "llm",
    "app.routing.quality": "llm",
    "app.pipeline.answer": "answers",
    "app.pipeline.mock_interview": "answers",
    "app.services.mock_interviewer_tools": "answers",
    "app.services.prompt_builder": "llm",
    "app.core.tokens": "llm",
    # answers: generation entry points, validation, screenshots, mock interviews
    "app.api.answers": "answers",
    "app.api.mock_interviews": "answers",
    "app.api.screenshots": "answers",
    "app.schemas.answer": "answers",
    "app.services.response_validator": "answers",
    "app.services.screenshot_service": "answers",
    # usage_audit: platform health reports, usage
    "app.api.platform_health": "usage_audit",
    "app.api.platform_reports": "usage_audit",
}


def modules_of(owner: str) -> List[str]:
    return sorted(m for m, o in MODULE_OWNERS.items() if o == owner)
