"""Interview Intelligence API (LLD #32/#33): contribute questions under consent, read anonymized patterns."""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import PrincipalContext, get_principal_context
from app.db.database import get_db

router = APIRouter()


class ExperienceSubmission(BaseModel):
    questions: List[str] = Field(..., min_length=1, max_length=20)
    company: Optional[str] = Field(None, max_length=120)
    role: Optional[str] = Field(None, max_length=120)
    stage: Optional[str] = Field(None, max_length=60)
    session_id: Optional[str] = None


@router.post("/intelligence/experiences", status_code=status.HTTP_202_ACCEPTED)
async def submit_experience(
    payload: ExperienceSubmission,
    principal: PrincipalContext = Depends(get_principal_context),
    db: AsyncSession = Depends(get_db),
):
    """Share interview questions you were asked. Needs opt-in consent (PATCH /privacy/consent).
    Text is anonymized before it is stored; it only counts toward shared patterns while you stay opted in."""
    from app.services import interview_intelligence as intel
    session_id = None
    if payload.session_id:
        import uuid as _uuid
        from app.db.models import Session as SessionModel
        try:
            sess = await db.get(SessionModel, _uuid.UUID(payload.session_id))
        except ValueError:
            sess = None
        if sess is None or str(sess.user_id) != str(principal.user_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
        session_id = str(sess.id)
    try:
        ids = await intel.submit_experiences(db, str(principal.user_id), payload.questions, payload.company,
                                             payload.role, payload.stage, session_id=session_id)
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Opt in to sharing interview intelligence first (PATCH /privacy/consent).")
    return {"status": "accepted", "experience_ids": ids}


@router.get("/intelligence/patterns")
async def read_patterns(
    company: Optional[str] = Query(None, max_length=120),
    role: Optional[str] = Query(None, max_length=120),
    stage: Optional[str] = Query(None, max_length=60),
    principal: PrincipalContext = Depends(get_principal_context),
    db: AsyncSession = Depends(get_db),
):
    """Anonymized topic counts for a company/role/stage. Only topics reported by enough different
    contributors are shown; this is a RoundMate dataset observation, not official company data."""
    from app.services import interview_intelligence as intel
    return await intel.get_patterns(db, company, role, stage)
