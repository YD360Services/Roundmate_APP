from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from app.core.rate_limiter import rate_limit
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Any, List, Optional, Dict, Set
from datetime import datetime
import logging
import uuid

from app.db.database import get_db
from app.db.models import JobDescription, Session, User
from app.core.deps import get_current_user, verify_session_ownership
from app.db.repositories import JDRepository, SessionRepository
from app.schemas.session import SessionCreate, SessionJDResponse, SessionUpdate, SessionResponse

from app.services.company_directory import remember_user_company

router = APIRouter()
logger = logging.getLogger(__name__)

# Session state machine lives in app/services/session_lifecycle.py (LLD #10); these names stay for callers.
from app.services import session_lifecycle as lifecycle  # noqa: E402

VALID_SESSION_TRANSITIONS: Dict[str, Set[str]] = lifecycle.TRANSITIONS


def validate_session_transition(current_status: str, target_status: str) -> bool:
    """Same-state transitions are idempotent (True); "completed" is treated as "ended"."""
    return lifecycle.can_transition(current_status, target_status)

async def _save_session_jd(db: AsyncSession, user: User, session: Session, text: Optional[str]) -> None:
    """Keep the session's JD text in a job_descriptions row owned by the user and linked to the session.
    An existing linked row of the user's is updated in place; otherwise a new row is created and linked."""
    text = (text or "").strip()
    if not text:
        return
    if session.job_description_id:
        jd = await db.get(JobDescription, session.job_description_id)
        if jd is not None and jd.user_id == user.id:
            if jd.description != text:
                jd.description = text
                jd.company_name = session.company_name
                jd.role_name = session.role_name
            return
    jd = await JDRepository(db).create(
        user_id=user.id, company_name=session.company_name, role_name=session.role_name, description=text,
    )
    session.job_description_id = jd.id


@router.post("/sessions", response_model=SessionResponse)
async def start_session(
    payload: SessionCreate,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = SessionRepository(db)
    if idempotency_key:
        from app.cache.redis import redis_cache
        idem_cache_key = f"rm:idem:session:{current_user.id}:{idempotency_key.strip()}"
        existing_id = await redis_cache.get_cached_item(idem_cache_key)
        if existing_id:
            try:
                existing_sess = await repo.get_by_id(uuid.UUID(existing_id))
                if existing_sess:
                    return existing_sess
            except Exception:
                pass

    session_name = payload.session_name or f"Mock Prep Session with {payload.company_name}"
    from app.services import entitlements as ent
    charge_now = payload.live and ent.mode() == "enforce"
    if charge_now and not (await ent.summary(db, current_user))["can_start_live_session"]:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED,
                            detail="Not enough session tokens to start a live session. Top up to continue.")

    session = await repo.create(
        session_name=session_name,
        company_name=payload.company_name,
        role_name=payload.role_name,
        language=payload.language or "English",
        audio_source=payload.audio_source or "browser_tab_audio",
        user_id=current_user.id,
        job_description_id=payload.job_description_id
    )
    if payload.job_description and not payload.job_description_id:
        await _save_session_jd(db, current_user, session, payload.job_description)
    await db.commit()
    await db.refresh(session)
    if payload.live and ent.mode() != "off":
        # Block 0 (0.5 tokens) is charged as the live session starts, whether or not a mic is ever turned on.
        from app.db import database
        try:
            async with database.SessionLocal() as bill_db:
                charged = await ent.settle_session(bill_db, str(current_user.id), str(session.id))
        except Exception as e:
            logger.error(f"[Entitlement] start charge failed ({type(e).__name__}); allowing session")
            charged = ent.ChargeResult(True, "check_failed")
        if not charged.ok and charge_now:
            # Spent between the check above and this charge (another tab): don't leave an unpaid session.
            from app.services.scoped_deletion import delete_session_cascade
            await delete_session_cascade(db, session.id)
            await db.commit()
            raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED,
                                detail="Not enough session tokens to start a live session. Top up to continue.")
    await remember_user_company(payload.company_name)
    if idempotency_key:
        from app.cache.redis import redis_cache
        await redis_cache.set_cached_item(f"rm:idem:session:{current_user.id}:{idempotency_key.strip()}", str(session.id), expire_seconds=86400)
    return session

@router.get("/sessions", response_model=List[SessionResponse])
async def list_sessions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = SessionRepository(db)
    sessions = await repo.list_by_user(user_id=current_user.id)
    return sessions[offset:offset + limit]

# Summary generation lives in app/services/session_summary.py; the name stays importable from here.
from app.services.session_summary import generate_session_summary_if_needed  # noqa: E402,F401


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = SessionRepository(db)
    session = await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    # If summary is missing, attempt to generate it dynamically
    if not session.summary:
        generated_summary = await generate_session_summary_if_needed(session_id, db, repo)
        if generated_summary:
            session.summary = generated_summary
    return session

@router.get("/sessions/{session_id}/job-description", response_model=SessionJDResponse)
async def get_session_job_description(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """The JD saved with this session (shown in the session details), or description null when there is none."""
    session = await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    jd = await db.get(JobDescription, session.job_description_id) if session.job_description_id else None
    if jd is not None and jd.user_id != session.user_id:
        jd = None
    return SessionJDResponse(
        session_id=session.id,
        job_description_id=jd.id if jd else None,
        description=jd.description if jd else None,
    )


@router.post("/sessions/{session_id}/generate-summary", response_model=SessionResponse,
             dependencies=[Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="summary"))])
async def trigger_generate_summary(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = SessionRepository(db)
    session = await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    generated_summary = await generate_session_summary_if_needed(session_id, db, repo)
    if generated_summary:
        session.summary = generated_summary
    return session

@router.patch("/sessions/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: uuid.UUID,
    payload: SessionUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = SessionRepository(db)
    existing = await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    update_data = payload.dict(exclude_unset=True)
    jd_text = update_data.pop("job_description", None)

    if "status" in update_data and update_data["status"]:
        if not validate_session_transition(existing.status, update_data["status"]):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Invalid session status transition from '{existing.status}' to '{update_data['status']}'."
            )
        update_data["status"] = lifecycle.normalize(update_data["status"])
        if update_data["status"] == "ended" and not existing.ended_at:
            update_data["ended_at"] = datetime.utcnow()

    session = await repo.update(session_id, **update_data)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found"
        )
    if jd_text is not None:
        await _save_session_jd(db, current_user, session, jd_text)
    await db.commit()
    await db.refresh(session)
    if "company_name" in update_data:
        await remember_user_company(update_data["company_name"])

    # Generate summary & save transcripts if completing the session
    if payload.status in ("completed", "ended") and not session.summary:
        generated_summary = await generate_session_summary_if_needed(session_id, db, repo)
        if generated_summary:
            session.summary = generated_summary

    return session


async def _transition_session_lifecycle(
    session_id: uuid.UUID,
    target_status: str,
    current_user: User,
    db: AsyncSession,
):
    existing = await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    try:
        await lifecycle.transition(db, existing, target_status, tenant_id=str(current_user.id))
    except lifecycle.InvalidTransition as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    await db.refresh(existing)
    return existing


@router.post("/sessions/{session_id}/pause", response_model=SessionResponse)
async def pause_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _transition_session_lifecycle(session_id, "paused", current_user, db)


@router.post("/sessions/{session_id}/resume", response_model=SessionResponse)
async def resume_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _transition_session_lifecycle(session_id, "active", current_user, db)


@router.post("/sessions/{session_id}/end", response_model=SessionResponse)
async def end_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _transition_session_lifecycle(session_id, "ended", current_user, db)

@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    await verify_session_ownership(session_id, current_user, db, allow_anonymous_legacy=False)
    from app.services.scoped_deletion import delete_session_cascade
    # Session + transcripts, Q/A, live-path rows, embeddings and Valkey state (LLD #49). Account untouched.
    deleted = await delete_session_cascade(db, session_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found"
        )
    return {"status": "success", "message": "Session deleted"}
