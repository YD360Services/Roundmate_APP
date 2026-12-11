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
from app.api.mock_interviews import router as mock_interviews_router
from app.api.admins import router as admins_router
from app.api.notifications import router as notifications_router
from app.api.tickets import router as tickets_router
from app.api.platform_health import router as platform_health_router
from app.api.privacy import router as privacy_router
from app.api.platform_reports import router as platform_reports_router
from app.api.billing import router as billing_router
from app.api.intelligence import router as intelligence_router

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
    await job_queue.start_workers()
    # LLD #61: retry transcript writes that failed while Postgres was unreachable (bounded buffer).
    import asyncio as _asyncio
    from app.core.reliability import flush_loop
    _reliability_task = _asyncio.create_task(flush_loop())
    app.state.reliability_task = _reliability_task
    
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

    # Notify live WebSocket clients on SIGTERM before uvicorn closes their sockets (LLD #55).
    from app.api.websockets import install_sigterm_drain_notice
    install_sigterm_drain_notice()

    yield
    
    # Shutdown actions
    logger.info("Cleaning up backend resources...")
    from app.api.websockets import graceful_drain_websockets
    await graceful_drain_websockets()
    # LLD #61: stop the retry loop and make one last attempt to save buffered transcript rows.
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
        (admins_router, "Admins"),
        (notifications_router, "Notifications"),
        (tickets_router, "Support Tickets"),
        (platform_health_router, "Platform Health"),
        (privacy_router, "Privacy & Consent"),
        (platform_reports_router, "Platform Test Reports"),
        (billing_router, "Billing"),
        (intelligence_router, "Interview Intelligence"),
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
