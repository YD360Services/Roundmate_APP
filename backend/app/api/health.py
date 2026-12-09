"""
System Health, Readiness & Diagnostics Endpoint for RoundMate AI.
Complies with modern API health standards (IETF Health Check Response Format).
"""

from fastapi import APIRouter, Depends, Header, status
from fastapi.responses import JSONResponse
import time
import os
from typing import Dict, Any

from app.core.config import settings
from app.cache.redis import redis_cache
from app.db import database as db_module
from app.core.deps import get_current_user_optional

router = APIRouter()
START_TIME = time.time()
_CODE_HEADS: "list[str] | None" = None


def code_migration_heads() -> "list[str]":
    """Alembic head revision(s) shipped with this build (read once from migrations/, no DB access)."""
    global _CODE_HEADS
    if _CODE_HEADS is None:
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory
            base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            cfg = Config()
            cfg.set_main_option("script_location", os.path.join(base, "migrations"))
            _CODE_HEADS = sorted(ScriptDirectory.from_config(cfg).get_heads())
        except Exception:
            _CODE_HEADS = []
    return _CODE_HEADS


async def schema_status(session) -> Dict[str, Any]:
    """LLD #9/#50: is the database at this build's Alembic head? "pending" means a deploy shipped code whose
    migration has not been applied (e.g. the Render pre-deploy command is not set)."""
    from sqlalchemy import text
    heads = code_migration_heads()
    try:
        rows = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
    except Exception:
        return {"status": "unknown", "db": None, "code_head": heads}
    db = sorted(str(r) for r in rows)
    if not heads:
        state = "unknown"
    elif db == heads:
        state = "current"
    else:
        state = "pending"
    return {"status": state, "db": db, "code_head": heads}


@router.get("/health", tags=["Health"])
@router.get("/healthz", tags=["Health"])
async def health_check():
    """
    Comprehensive system health and readiness check.
    Probes database, in-memory cache, and AI model configurations.
    """
    uptime_seconds = int(time.time() - START_TIME)
    checks: Dict[str, Any] = {}
    is_healthy = True

    # 1. Database Connectivity Probe
    db_status = "unavailable"
    db_latency_ms = None
    try:
        t0 = time.perf_counter()
        async with db_module.SessionLocal() as session:  # read at call time; it is rebuilt on DB fallback
            from sqlalchemy import text
            await session.execute(text("SELECT 1"))
        db_latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        db_status = "connected"
        from app.core.reliability import dependencies
        dependencies.mark_ok("postgres")  # a passing probe clears an earlier failure, like /ready does
    except Exception as e:
        db_status = f"error: {type(e).__name__}"
        from app.core.reliability import dependencies
        dependencies.mark_failure("postgres", e, op="health probe")
        # If DB is down, system is degraded but may serve cached requests
        is_healthy = False

    checks["database"] = {
        "status": db_status,
        "latency_ms": db_latency_ms
    }

    # 2. Cache Layer Probe (Live Redis/Valkey + Hit/Miss Stats)
    cache_status = "ready"
    cache_latency_ms = None
    cache_stats = {}
    try:
        t0 = time.perf_counter()
        await redis_cache.set("health:probe", "ok", ttl_seconds=10)
        probe_val = await redis_cache.get("health:probe")
        cache_latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        if probe_val != "ok":
            cache_status = "degraded"
        cache_stats = await redis_cache.get_cache_stats()
    except Exception as ce:
        cache_status = f"error: {type(ce).__name__}"
        cache_stats = {"type": "unknown", "connected": False}

    checks["cache"] = {
        "status": cache_status,
        "latency_ms": cache_latency_ms,
        **cache_stats,
    }

    # 3. Upstream AI Providers Config
    checks["ai_providers"] = {
        "gemini_configured": bool(settings.GEMINI_API_KEY and settings.GEMINI_API_KEY.strip()),
        "deepgram_configured": bool(settings.DEEPGRAM_API_KEY and settings.DEEPGRAM_API_KEY.strip()),
        "openai_configured": bool(settings.OPENAI_API_KEY and settings.OPENAI_API_KEY.strip()),
        "groq_configured": bool(settings.GROQ_API_KEY and settings.GROQ_API_KEY.strip()),
        "anthropic_configured": bool(settings.ANTHROPIC_API_KEY and settings.ANTHROPIC_API_KEY.strip()),
        "xai_configured": bool(settings.XAI_API_KEY and settings.XAI_API_KEY.strip()),
        "default_model": settings.GEMINI_MODEL
    }

    # 4. Dependency states seen by live traffic (LLD #61): failures on real requests, not just this probe.
    from app.core.reliability import dependencies, segment_buffer
    checks["dependencies"] = dependencies.snapshot()
    checks["pending_writes"] = {"transcript_segments": len(segment_buffer), "dropped": segment_buffer.dropped}
    if dependencies.is_degraded("valkey") and cache_status == "ready":
        cache_status = "degraded"
        checks["cache"]["status"] = cache_status

    response_payload = {
        "status": "healthy" if is_healthy else "degraded",
        "version": "1.0.0",
        "uptime_seconds": uptime_seconds,
        "timestamp": int(time.time()),
        "checks": checks
    }

    status_code = status.HTTP_200_OK if is_healthy else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(status_code=status_code, content=response_payload)


@router.get("/ready", tags=["Health"])
@router.get("/readyz", tags=["Health"])
async def readiness_check():
    """
    Separate Kubernetes/Render readiness probe.
    Returns 200 only when the database is reachable and critical config is valid.
    """
    # Only fatal config errors make the service not ready; warnings (same rule as startup) are reported.
    config_errors, config_warnings = settings.config_problems()
    if config_errors:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "invalid_config", "errors": config_errors},
        )
    try:
        from sqlalchemy import text
        async with db_module.SessionLocal() as session:
            await session.execute(text("SELECT 1"))
            schema = await schema_status(session)
        from app.core.reliability import dependencies
        dependencies.mark_ok("postgres")
        # Valkey degraded and pending migrations are reported but not fatal (a 503 here would take a running
        # service out of rotation); smoke_prod.py fails the deploy check on "pending".
        return JSONResponse(status_code=status.HTTP_200_OK,
                            content={"status": "ready", "degraded": dependencies.degraded(),
                                     "config_warnings": config_warnings, "schema": schema})
    except Exception as exc:
        from app.core.reliability import dependencies
        dependencies.mark_failure("postgres", exc, op="readiness probe")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "database_unavailable", "error_type": type(exc).__name__},
        )


@router.get("/health/redis-e2e", tags=["Health"])
async def redis_e2e_check(current_user=Depends(get_current_user_optional)):
    """
    Ad-Hoc End-to-End Redis/Valkey Verification Endpoint (no Render Shell required).
    Tests miss, write, hit, delete, version bumps, one-time WS tickets, and fencing.
    It writes keys, so in staging/production only an admin may run it.
    """
    from app.core.deps import _is_admin_email
    if (settings.ENVIRONMENT or "local").lower() in ("production", "staging"):
        if current_user is None or not _is_admin_email(current_user.email or ""):
            return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"status": "forbidden"})
    import uuid
    from app.cache.redis import ValkeySessionCoordinator, SessionFenceManager

    t0 = time.perf_counter()
    test_key = f"adhoc:e2e:{uuid.uuid4()}"
    sid = f"e2e-sess-{uuid.uuid4()}"

    # 1. Miss -> Write -> Hit -> Delete
    miss_val = await redis_cache.get(test_key)
    await redis_cache.set(test_key, "e2e-ok", ttl_seconds=30)
    hit_val = await redis_cache.get(test_key)
    await redis_cache.delete_cached_item(test_key)
    after_del = await redis_cache.get(test_key)

    # 2. Question-scoped version & cancellation
    qv, gv = await ValkeySessionCoordinator.bump_question_version(sid, "q1")
    gv_cancel = await ValkeySessionCoordinator.cancel_generation(sid, "gen-e2e", question_id="q1")
    is_cancelled = await ValkeySessionCoordinator.is_cancelled("gen-e2e")

    # 3. One-time WS ticket
    ticket = await ValkeySessionCoordinator.issue_ws_ticket(sid, "e2e-user")
    first_consume = await ValkeySessionCoordinator.consume_ws_ticket(ticket, sid)
    replay_consume = await ValkeySessionCoordinator.consume_ws_ticket(ticket, sid)

    # 4. Session fencing
    e1 = await SessionFenceManager.acquire_epoch(sid)
    e2 = await SessionFenceManager.acquire_epoch(sid)
    old_valid = await SessionFenceManager.validate_epoch(sid, e1)
    new_valid = await SessionFenceManager.validate_epoch(sid, e2)

    stats = await redis_cache.get_cache_stats()
    all_passed = (
        miss_val is None
        and hit_val == "e2e-ok"
        and after_del is None
        and qv >= 1 and gv >= 1
        and gv_cancel == gv + 1
        and is_cancelled is True
        and first_consume is not None
        and replay_consume is None
        and not old_valid
        and new_valid
    )

    return {
        "status": "passed" if all_passed else "failed",
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        "cache_stats": stats,
        "steps": {
            "miss_then_hit_then_delete": (miss_val is None and hit_val == "e2e-ok" and after_del is None),
            "version_bump_and_cancel": (qv >= 1 and gv >= 1 and gv_cancel == gv + 1 and is_cancelled),
            "one_time_ws_ticket": (first_consume is not None and replay_consume is None),
            "session_epoch_fencing": (not old_valid and new_valid),
        },
    }


@router.get("/metrics", tags=["Health"], include_in_schema=False)
async def prometheus_metrics(authorization: str = Header(default="")):
    """LLD #58: Prometheus text format for a scraper. Off (404) unless METRICS_SCRAPE_TOKEN is set; then it
    needs `Authorization: Bearer <token>`. Counters are per worker process and reset on restart."""
    import hmac
    from fastapi.responses import PlainTextResponse
    from app.core.telemetry import metrics_registry
    expected = (getattr(settings, "METRICS_SCRAPE_TOKEN", "") or "").strip()
    if not expected:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Not Found"})
    supplied = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": "Unauthorized"})
    return PlainTextResponse(metrics_registry.prometheus_text(), media_type="text/plain; version=0.0.4")
