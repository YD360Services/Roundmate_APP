from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import logging
from contextlib import asynccontextmanager

from app.core.config import settings
from app.core.logging import setup_logging, logger
from app.cache.redis import redis_cache

# Routers
from app.api.health import router as health_router
from app.api.sessions import router as sessions_router
from app.api.transcripts import router as transcripts_router
from app.api.answers import router as answers_router
from app.api.screenshots import router as screenshots_router
from app.api.resumes import router as resumes_router
from app.api.knowledge import router as knowledge_router
from app.api.job_descriptions import router as jds_router
from app.api.websockets import router as websockets_router
from app.api.auth import router as auth_router
from app.api.firebase_auth import router as firebase_auth_router
from app.api.mock_interviews import router as mock_interviews_router
from app.api.two_step import router as two_step_router
from app.api.admins import router as admins_router
from app.api.notifications import router as notifications_router
from app.api.tickets import router as tickets_router
from app.api.platform_health import router as platform_health_router
from app.api.privacy import router as privacy_router
from app.api.platform_reports import router as platform_reports_router
from app.api.billing import router as billing_router
from app.api.intelligence import router as intelligence_router
from app.api.support import router as support_router
from app.api.model_catalog import router as model_catalog_router
from app.api.companies import router as companies_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    setup_logging()
    logger.info("Initializing Roundmate AI backend services...")
    settings.validate_critical_config(fail_fast=(settings.ENVIRONMENT in ("production", "staging")))
    logger.info(f"Config summary: {settings.redacted_summary()}")
    
    # Connect to Redis / Valkey (falls back to in-memory LRU if REDIS_URL is unset)
    await redis_cache.connect()
    from app.core.job_queue import job_queue
    # Jobs run here unless a separate worker service (backend/worker.py) consumes the Valkey queue instead.
    if settings.RUN_JOBS_IN_WEB or not settings.REDIS_URL:
        await job_queue.start_workers()
    else:
        logger.info("Background jobs are handled by the separate worker service (RUN_JOBS_IN_WEB=false)")
    # LLD #61: retry transcript writes that failed while Postgres was unreachable (bounded buffer).
    import asyncio as _asyncio
    from app.core.reliability import flush_loop
    _reliability_task = _asyncio.create_task(flush_loop())
    app.state.reliability_task = _reliability_task
    # Model routing: write buffered route_decisions rows in the background (never on the answer path).
    from app.routing import decision_log as _route_log
    _route_log_task = _asyncio.create_task(_route_log.flush_loop())
    # R7: eval quality scores for the router, reloaded from model_quality every 10 minutes.
    from app.routing.quality import refresh_loop as _quality_refresh
    _quality_task = _asyncio.create_task(_quality_refresh())
    # Router numbers are shared through Valkey (every 5 s) and survive restarts and free-plan sleeps; the same
    # loop shares health cooldowns between instances.
    from app.routing import stats as _route_stats
    _route_stats_task = _asyncio.create_task(_route_stats.persist_loop())
    
    # LLD #9/#50: bring the schema to this build's Alembic head before serving (no paid Pre-Deploy needed).
    # A failure stops startup, so Render keeps the previous deploy live.
    from app.db.auto_migrate import migrate_on_startup
    await migrate_on_startup()

    # Initialize database tables with fallback support
    from app.db.database import verify_and_initialize_db, close_database_pool
    await verify_and_initialize_db()

    # LLD #42: model availability and prices come from llm_model_registry (seeded on first run).
    try:
        from app.db import database as _database
        from app.core.model_registry import model_registry
        if _database.SessionLocal is not None:
            async with _database.SessionLocal() as _db:
                await model_registry.sync_with_db(_db)
    except Exception as reg_err:
        logger.warning(f"Model registry DB sync skipped ({type(reg_err).__name__}); using built-in defaults")
    # B.11: registry edits (is_active, live_eligible, tier_prior) apply within a minute, no restart.
    from app.core.model_registry import registry_refresh_loop as _registry_refresh
    _registry_task = _asyncio.create_task(_registry_refresh())

    # Notify live WebSocket clients on SIGTERM before uvicorn closes their sockets (LLD #55).
    from app.api.websockets import install_sigterm_drain_notice
    install_sigterm_drain_notice()

    # Memory, threads and startup time as metrics (Prometheus /metrics + admin catalogue), sampled every 15 s.
    from app.core import process_stats as _proc
    _proc.record_startup()
    _proc_task = _asyncio.create_task(_proc.sample_loop())

    # End live sessions with no activity for SESSION_INACTIVE_END_MINUTES (tab closed, crash, sign-out, or a stuck
    # client holding its socket), then close their open sockets.
    from app.api import websockets as _ws
    from app.services.session_cleanup import cleanup_loop as _session_cleanup
    _session_cleanup_task = _asyncio.create_task(
        _session_cleanup(_ws.last_live_activity, on_ended=_ws.close_ended_session_sockets))

    yield

    _proc_task.cancel()
    _session_cleanup_task.cancel()
    
    # Shutdown actions
    logger.info("Cleaning up backend resources...")
    from app.api.websockets import graceful_drain_websockets
    await graceful_drain_websockets()
    # LLD #61: stop the retry loop and make one last attempt to save buffered transcript rows.
    from app.services import cpu_pool as _cpu_pool
    _cpu_pool.shutdown()
    _route_log_task.cancel()
    _quality_task.cancel()
    _registry_task.cancel()
    _route_stats_task.cancel()
    try:
        await _asyncio.wait_for(_route_stats.save(), timeout=3.0)
    except BaseException:
        pass
    try:
        await _route_log_task
    except BaseException:
        pass
    try:
        await _route_log.flush()
    except Exception:
        pass
    _reliability_task.cancel()
    try:
        await _reliability_task
    except BaseException:
        pass
    from app.core.reliability import segment_buffer, write_segment
    if len(segment_buffer):
        try:
            await _asyncio.wait_for(segment_buffer.flush(write_segment), timeout=5.0)
        except Exception:
            pass
        if len(segment_buffer):
            logger.warning(f"[Reliability] {len(segment_buffer)} transcript segment(s) could not be saved before shutdown")
    await job_queue.stop_workers()
    await redis_cache.disconnect()
    await close_database_pool()

from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError
from app.core.errors import (
    APIException,
    api_exception_handler,
    http_exception_handler,
    validation_exception_handler,
    unhandled_exception_handler,
)
from app.core.middleware import EnterpriseGatewayMiddleware
from app.services.ai_service import LLMUnavailableError, LLMStreamInterruptedError


async def root():
    return {
        "message": "Welcome to the Roundmate AI Modular Realtime API",
        "health_check": "/health",
        "documentation": None if (settings.ENVIRONMENT or "local").lower() in ("production", "staging") else "/docs"
    }


async def _llm_unavailable_handler(request: Request, exc: Exception):
    """No provider produced an answer: explicit retryable 503, never canned answer text."""
    return await api_exception_handler(
        request,
        APIException(
            status_code=503,
            title="LLM Unavailable",
            detail="No AI model is available to answer right now. Please retry shortly.",
            error_code=getattr(exc, "code", "LLM_UNAVAILABLE"),
            headers={"Retry-After": "5"},
        ),
    )


def create_app() -> FastAPI:
    """App factory (LLD #5): builds a fully wired app; tests may call it for an isolated instance."""
    # No interactive API console (/docs, /redoc) in production/staging. /openapi.json stays: the prod smoke
    # check and client type generation read it, and the routes are public in the repo anyway.
    _public_env = (settings.ENVIRONMENT or "local").lower() in ("production", "staging")
    application = FastAPI(
        title=settings.PROJECT_NAME,
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None if _public_env else "/docs",
        redoc_url=None if _public_env else "/redoc",
    )

    # Idempotency-Key + legacy-path deprecation headers (LLD #8). Added before CORS so it sits inside
    # it: replayed responses still get CORS headers.
    from app.core.idempotency import ApiContractMiddleware
    application.add_middleware(ApiContractMiddleware)
    # Outside the idempotency layer (which buffers bodies), inside CORS (so a 413 is readable by the web app).
    from app.core.traffic_limits import BodyLimitMiddleware
    application.add_middleware(BodyLimitMiddleware)

    # Configure CORS
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.get_cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Centralized RFC 7807 Standard Error Handlers

    application.add_exception_handler(APIException, api_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(Exception, unhandled_exception_handler)
    application.add_exception_handler(LLMUnavailableError, _llm_unavailable_handler)
    application.add_exception_handler(LLMStreamInterruptedError, _llm_unavailable_handler)

    # Enterprise Observability & Gateway Middleware (Trace ID Correlation, Latency Tracking, Tenant Context)
    application.add_middleware(EnterpriseGatewayMiddleware)

    # Register legacy websockets directly at root for current frontend compatibility
    application.include_router(websockets_router)
    from app.api.mock_transcription import router as mock_transcription_router
    application.include_router(mock_transcription_router, tags=["Mock Interview"])

    # Register REST endpoints under both /api (legacy compatibility) and /api/v1 (LLD v1.3 contract)
    application.include_router(health_router, tags=["Health"])
    _rest_routers = [
        (sessions_router, "Sessions"),
        (transcripts_router, "Transcripts"),
        (answers_router, "Answers"),
        (screenshots_router, "Screenshots"),
        (resumes_router, "Resumes"),
        (knowledge_router, "Knowledge"),
        (jds_router, "Job Descriptions"),
        (mock_interviews_router, "Mock Interview"),
        (auth_router, "Authentication"),
        (firebase_auth_router, "Authentication"),
        (two_step_router, "Admins"),   # before admins: its paths are more specific
        (admins_router, "Admins"),
        (notifications_router, "Notifications"),
        (tickets_router, "Support Tickets"),
        (platform_health_router, "Platform Health"),
        (privacy_router, "Privacy & Consent"),
        (platform_reports_router, "Platform Test Reports"),
        (billing_router, "Billing"),
        (intelligence_router, "Interview Intelligence"),
        (support_router, "Support AI"),
        (model_catalog_router, "Model Catalog"),
        (companies_router, "Companies"),
    ]
    # /api/v1 is the documented contract (one copy in the OpenAPI schema, which shared client types are
    # generated from). The legacy /api alias stays mounted for the current web/desktop clients, hidden
    # from the schema and answering with `Deprecation: true` + a successor `Link` (ApiContractMiddleware).
    for _r, _tag in _rest_routers:
        application.include_router(_r, prefix="/api/v1", tags=[_tag])
        if settings.API_V1_STR != "/api/v1":
            application.include_router(_r, prefix=settings.API_V1_STR, include_in_schema=False)

    application.add_api_route("/", root, methods=["GET", "HEAD"])
    return application


app = create_app()
