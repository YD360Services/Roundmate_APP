from fastapi import APIRouter, Depends, HTTPException, status, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel, EmailStr
from typing import List, Optional
import uuid
from datetime import datetime, timedelta

from app.core.config import settings
from app.core.deps import require_admin_user
from app.db.database import get_db
from app.db.models import AdminEmail, User, Session
import logging

router = APIRouter()
logger = logging.getLogger("roundmate.admins")

class AdminEmailCreate(BaseModel):
    email: EmailStr

async def verify_admin_user(
    x_admin_email: Optional[str] = Header(None, alias="X-Admin-Email"),
    db: AsyncSession = Depends(get_db)
):
    """
    Security check: Validates if the requesting user's email is stored in the database admin_emails table.
    """
    if not x_admin_email:
        return None
        
    target_email = x_admin_email.lower().strip()
    result = await db.execute(select(AdminEmail).where(AdminEmail.email.ilike(target_email)))
    admin = result.scalar_one_or_none()
    
    if not admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized: User email is not registered in the admin database."
        )
    return target_email

@router.get("/admins", response_model=List[str])
async def get_admins(admin: User = Depends(require_admin_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AdminEmail.email))
    admins = result.scalars().all()
    
    if not admins:
        logger.info("No admins found in DB, seeding default admins from config.")
        initial_seeds = [
            e.strip().lower() 
            for e in getattr(settings, "INITIAL_ADMIN_EMAILS", "").split(",") 
            if e.strip()
        ]
        for email in initial_seeds:
            new_admin = AdminEmail(email=email)
            db.add(new_admin)
        await db.commit()
        return initial_seeds
        
    return list(admins)

@router.post("/admins", response_model=str)
async def add_admin(
    payload: AdminEmailCreate,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db)
):
    target_email = payload.email.lower().strip()
    result = await db.execute(select(AdminEmail).where(AdminEmail.email.ilike(target_email)))
    existing = result.scalar_one_or_none()
    
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admin already exists"
        )
        
    new_admin = AdminEmail(email=target_email)
    db.add(new_admin)
    await db.commit()
    
    logger.info(f"Added new admin: {target_email}")
    return target_email

@router.delete("/admins/{email}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_admin(
    email: str,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db)
):
    target_email = email.lower().strip()
    result = await db.execute(select(AdminEmail).where(AdminEmail.email.ilike(target_email)))
    admin_row = result.scalar_one_or_none()
    
    if not admin_row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Admin not found"
        )
        
    count_result = await db.execute(select(AdminEmail))
    count = len(count_result.scalars().all())
    
    if count <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove the last admin"
        )
        
    await db.delete(admin_row)
    await db.commit()
    
    logger.info(f"Removed admin: {target_email}")
    return None

class UserPlanUpdate(BaseModel):
    plan: str
    tokens_balance: Optional[float] = None
    expires_at: Optional[str] = None

# Support both /api/admins/users and /api/users routes
@router.get("/admins/users")
@router.get("/users")
async def get_users(
    plan: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    recent_days: Optional[int] = None,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db)
):
    query = select(User)
    
    if plan and plan.lower() != 'all':
        query = query.where(User.plan.ilike(plan))
        
    if recent_days and recent_days > 0:
        cutoff = datetime.utcnow() - timedelta(days=recent_days)
        query = query.where(User.created_at >= cutoff)
        
    if start_date:
        try:
            sd = datetime.fromisoformat(start_date)
            query = query.where(User.created_at >= sd)
        except Exception:
            pass
            
    if end_date:
        try:
            ed = datetime.fromisoformat(end_date)
            if len(end_date) <= 10:
                ed = ed.replace(hour=23, minute=59, second=59)
            query = query.where(User.created_at <= ed)
        except Exception:
            pass

    query = query.order_by(User.created_at.desc())
    result = await db.execute(query)
    users = result.scalars().all()
    
    output = []
    for u in users:
        sess_result = await db.execute(select(Session).where(Session.user_id == u.id))
        user_sessions = sess_result.scalars().all()
        session_count = len(user_sessions)
        # Derived only from recorded session time; users with no sessions report 0 (no placeholder values).
        tokens_used = sum((s.duration_seconds or 0) * 15 for s in user_sessions)
        
        output.append({
            "id": str(u.id),
            "email": u.email,
            "name": u.name or (u.email.split('@')[0].capitalize() if u.email else "Candidate User"),
            "plan": u.plan or "Free",
            "tokens_used": tokens_used,
            "session_count": session_count,
            "created_at": u.created_at.isoformat() if u.created_at else datetime.utcnow().isoformat()
        })
    return output

# Support both /api/admins/users/{user_id}/plan and /api/users/{user_id}/plan
@router.patch("/admins/users/{user_id}/plan")
@router.patch("/users/{user_id}/plan")
async def update_user_plan(
    user_id: str,
    payload: UserPlanUpdate,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db)
):
    try:
        user = None
        try:
            uid = uuid.UUID(user_id)
            result = await db.execute(select(User).where(User.id == uid))
            user = result.scalar_one_or_none()
        except ValueError:
            pass

        if not user:
            result = await db.execute(select(User).where(User.email.ilike(user_id)))
            user = result.scalar_one_or_none()

        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found in database")
            
        user.plan = payload.plan
        await db.commit()
        # Entitlements (option A): the balance and expiry the admin sets are now stored on the
        # server (they used to be echoed back and dropped). Each change is a ledger row.
        from app.services import entitlements as ent
        if payload.tokens_balance is not None:
            delta = max(0.0, float(payload.tokens_balance)) - float(user.tokens_balance or 0)
            if delta:
                await ent.credit(db, user, kind="adjust", tokens=delta, reason=f"admin set balance ({payload.plan})"[:200],
                                 created_by=str(admin.id))
        if payload.expires_at:
            try:
                exp = datetime.fromisoformat(payload.expires_at.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="expires_at must be ISO 8601")
            low = (payload.plan or "").lower()
            kind = "lifetime" if ("lifetime" in low or exp.year >= 2090) else (
                "yearly" if "year" in low else "weekly" if "week" in low else "monthly")
            user.subscription_plan = kind
            user.subscription_expires_at = None if kind == "lifetime" else exp
            await db.commit()
        await db.refresh(user)
        return {
            "success": True,
            "user_id": str(user.id),
            "plan": payload.plan,
            "tokens_balance": float(user.tokens_balance or 0),
            "expires_at": user.subscription_expires_at.isoformat() + "Z" if user.subscription_expires_at else payload.expires_at,
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Error updating user plan: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


# ── Per-plan limits (LLD #60): data, not code. NULL = no plan-specific limit. ──────────────────
class PlanLimitBody(BaseModel):
    daily_audio_minutes: Optional[int] = None
    daily_answers: Optional[int] = None
    max_concurrent_sockets: Optional[int] = None
    max_session_minutes: Optional[int] = None


def _plan_limit_out(row) -> dict:
    return {
        "plan_name": row.plan_name,
        "daily_audio_minutes": row.daily_audio_minutes,
        "daily_answers": row.daily_answers,
        "max_concurrent_sockets": row.max_concurrent_sockets,
        "max_session_minutes": row.max_session_minutes,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/admins/plan-limits")
async def list_plan_limits(admin: User = Depends(require_admin_user), db: AsyncSession = Depends(get_db)):
    from app.db.models import PlanLimit
    rows = (await db.execute(select(PlanLimit).order_by(PlanLimit.plan_name))).scalars().all()
    return [_plan_limit_out(r) for r in rows]


@router.put("/admins/plan-limits/{plan_name}")
async def upsert_plan_limit(
    plan_name: str,
    body: PlanLimitBody,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Create or replace the limits for one plan (name as stored on users.plan; "*" = default)."""
    from app.db.models import PlanLimit
    from app.services.plan_limits import clear_cache
    name = plan_name.strip()
    if not name or len(name) > 100:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid plan name")
    values = body.model_dump()
    for field_name, v in values.items():
        if v is not None and v < 0:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field_name} must be >= 0")
    row = await db.get(PlanLimit, name)
    if row is None:
        row = PlanLimit(plan_name=name)
        db.add(row)
    for field_name, v in values.items():
        setattr(row, field_name, v)
    row.updated_by = str(admin.id)
    row.updated_at = datetime.utcnow()
    await db.flush()
    clear_cache()
    logger.info(f"[Admin] plan limits updated for plan_name={name!r}")
    return _plan_limit_out(row)


# ── Entitlements (option A): admin token grants / corrections, recorded in token_ledger ────────
class TokenGrantBody(BaseModel):
    tokens: float
    reason: str = ""


@router.post("/admins/users/{user_id}/tokens")
async def grant_user_tokens(
    user_id: str,
    body: TokenGrantBody,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Add (positive) or remove (negative) session tokens. The balance never goes below 0.
    Used to move existing users' purchased balances onto the server before ENTITLEMENT_MODE=enforce."""
    from app.services import entitlements as ent
    try:
        user = await db.get(User, uuid.UUID(user_id))
    except ValueError:
        user = (await db.execute(select(User).where(User.email.ilike(user_id)))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not body.tokens or abs(body.tokens) > 1000:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="tokens must be non-zero and at most 1000")
    await ent.credit(db, user, kind="grant" if body.tokens > 0 else "adjust", tokens=float(body.tokens),
                     reason=body.reason or "admin grant", created_by=str(admin.id))
    await db.refresh(user)
    logger.info(f"[Admin] token grant user_id={user.id} delta={body.tokens}")
    return await ent.summary(db, user)


@router.get("/admins/metrics")
async def get_metrics(format: str = "json", admin: User = Depends(require_admin_user)):
    """LLD #58: every catalogued metric with its current value (this process only; counters reset on
    restart). `?format=prometheus` returns the Prometheus text format for a scraper."""
    from fastapi.responses import PlainTextResponse
    from app.core.telemetry import metrics_registry
    if format == "prometheus":
        return PlainTextResponse(metrics_registry.prometheus_text(), media_type="text/plain; version=0.0.4")
    return {"metrics": metrics_registry.catalogue_view(), "uncatalogued": sorted(metrics_registry.uncatalogued)}


class PublicSourceRequest(BaseModel):
    url: str
    label: Optional[str] = None


@router.post("/admins/public-sources", status_code=status.HTTP_202_ACCEPTED)
async def queue_public_source(body: PublicSourceRequest, admin: User = Depends(require_admin_user)):
    """R6: queue one allowlisted public page for the shared pool. The URL must be https and its host on
    PUBLIC_SOURCE_ALLOWLIST; robots.txt, rate limits and login/paywall checks run in the job."""
    from app.core.job_queue import job_queue, public_source_id
    from app.services.public_fetcher import FetchRefused, allowlist, check_url
    try:
        check_url(body.url, allowlist())
    except FetchRefused as refused:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"refused: {refused.reason}")
    job_id = await job_queue.enqueue(
        "public_source_fetch", {"url": body.url, "requested_by": str(admin.id), "label": body.label},
        idempotency_key=f"public_fetch:{public_source_id(body.url)}:{datetime.utcnow():%Y%m%d%H}",
    )
    logger.info(f"[Admin] public source queued admin_id={admin.id} job_id={job_id}")
    return {"job_id": job_id, "source_id": public_source_id(body.url)}


@router.post("/admins/rag/reembed", status_code=status.HTTP_202_ACCEPTED)
async def queue_reembed(admin: User = Depends(require_admin_user)):
    """R8: re-embed every chunk stored under an older embedding model with the current primary model.
    Runs in background batches; safe to call again (rows already on the current model are skipped)."""
    from app.core.job_queue import job_queue
    from app.services.embedding_service import EmbeddingService
    target = EmbeddingService.primary_model()
    job_id = await job_queue.enqueue("embedding_reembed", {},
                                     idempotency_key=f"reembed:{target}:{datetime.utcnow():%Y%m%d%H}")
    logger.info(f"[Admin] re-embed queued admin_id={admin.id} job_id={job_id} model={target}")
    return {"job_id": job_id, "model": target}


@router.delete("/admins/public-sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_public_source(source_id: str, admin: User = Depends(require_admin_user),
                               db: AsyncSession = Depends(get_db)):
    """R6: remove a public page's chunks and provenance from the shared pool."""
    from sqlalchemy import delete
    from app.db.models import SemanticEmbedding, SourceProvenance
    if not source_id.startswith("web-"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a public source")
    await db.execute(delete(SemanticEmbedding).where(SemanticEmbedding.source_type == "public_web",
                                                     SemanticEmbedding.source_id == source_id,
                                                     SemanticEmbedding.user_id.is_(None)))
    await db.execute(delete(SourceProvenance).where(SourceProvenance.document_id == source_id,
                                                    SourceProvenance.access_scope == "public"))
    await db.commit()
    logger.info(f"[Admin] public source deleted admin_id={admin.id} source_id={source_id}")


# ── Model routing (Intelligence Routing LLD, Part B) ────────────────────────────────────────────────────────────

class RoutingEvalRequest(BaseModel):
    golden: Optional[str] = None          # a .jsonl file name in backend/evals (default: the starter set)
    models: Optional[List[str]] = None    # default: every model Auto may use for live answers
    task: Optional[str] = None            # default: live_answer


@router.post("/admins/routing/evals", status_code=status.HTTP_202_ACCEPTED)
async def queue_routing_eval(body: RoutingEvalRequest, admin: User = Depends(require_admin_user)):
    """B.3: measure answer quality per model and question type on the golden set. Real provider calls (costs
    tokens), so it only runs when an admin starts it, and a failed run is not retried."""
    from app.core.job_queue import job_queue
    from app.routing import tasks as route_tasks
    from app.routing.evals import DEFAULT_GOLDEN, golden_path
    golden = body.golden or DEFAULT_GOLDEN
    try:
        golden_path(golden)
    except ValueError as bad:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(bad))
    task = body.task or route_tasks.LIVE_ANSWER
    if task not in route_tasks.TASKS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="unknown task")
    models = [m.strip()[:120] for m in (body.models or []) if m and m.strip()][:20]
    job_id = await job_queue.enqueue(
        "model_quality_eval", {"golden": golden, "models": models, "task": task},
        idempotency_key=f"quality_eval:{task}:{golden}:{datetime.utcnow():%Y%m%d%H}", max_retries=0,
    )
    logger.info(f"[Admin] routing eval queued admin_id={admin.id} job_id={job_id} task={task}")
    return {"job_id": job_id, "golden": golden, "task": task, "models": models or "auto"}


@router.get("/admins/routing/state")
async def routing_state(admin: User = Depends(require_admin_user)):
    """What the router is working from right now: policies, speed/error numbers, quality, circuits. Numbers and
    model ids only."""
    from app.core.model_registry import model_registry
    from app.routing import quality_store, route_stats
    from app.routing.policy import POLICY_VERSION, canary_policy
    from app.services.ai_service import provider_of
    canary = canary_policy(str(settings.ROUTING_CANARY_WEIGHTS or ""))
    stats = route_stats.snapshot()
    eligible = model_registry.live_eligible()
    return {
        "policy_version": POLICY_VERSION,
        "canary": {"percent": float(settings.ROUTING_CANARY_PERCENT or 0),
                   "version": canary.version if canary else None},
        "switches": {k: getattr(settings, k) for k in (
            "SMART_ROUTING_ENABLED", "LLM_HEDGING_ENABLED", "ROUTING_VARIATION_MARGIN", "ROUTING_QUALITY_SOURCE",
            "ROUTING_QUESTION_AWARE", "ROUTING_ONLINE_QUALITY", "ROUTING_SHARED_STATE",
            "ROUTING_STICKY_PER_QUESTION")},
        "live_eligible": sorted(eligible) if eligible is not None else "code",
        "stats": stats,
        "quality": quality_store.snapshot(),
        "circuits": {m: model_registry.circuit_state(provider_of(m), m) for m in stats},
    }


@router.get("/admins/routing/slo")
async def routing_slo(hours: float = 24.0, admin: User = Depends(require_admin_user),
                      db: AsyncSession = Depends(get_db)):
    """B.12: routing SLOs measured from route_decisions over the last `hours` (1..720)."""
    from app.db.models import RouteDecision
    from app.routing import slo
    hours = max(1.0, min(720.0, float(hours)))
    since = datetime.utcnow() - timedelta(hours=hours)
    rows = (await db.execute(select(
        RouteDecision.task, RouteDecision.status, RouteDecision.failovers, RouteDecision.first_token_ms,
        RouteDecision.hedged, RouteDecision.reasons, RouteDecision.model_used, RouteDecision.question_type,
        RouteDecision.policy_version,
    ).where(RouteDecision.created_at >= since))).mappings().all()
    return {"hours": hours, **slo.compute(dict(r) for r in rows)}
