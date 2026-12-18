from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
import uuid

from app.db.database import get_db
from app.db.models import JobDescription, User
from app.db.repositories import JDRepository
from app.schemas.job_description import JDCreate, JDResponse
from app.core.deps import get_current_user, has_admin_override
from app.services.context_orchestrator import invalidate_user_context

router = APIRouter()

@router.post("/job-descriptions", response_model=JDResponse)
async def create_job_description(
    payload: JDCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = JDRepository(db)
    jd = await repo.create(
        user_id=current_user.id,
        company_name=payload.company_name,
        role_name=payload.role_name,
        description=payload.description
    )
    await invalidate_user_context(current_user.id)
    return jd

@router.get("/job-descriptions", response_model=List[JDResponse])
async def list_job_descriptions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = JDRepository(db)
    jds = await repo.list_by_user(user_id=current_user.id)
    return jds[offset:offset + limit]

@router.patch("/job-descriptions/{jd_id}/activate", response_model=JDResponse)
async def activate_job_description(
    jd_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.get(JobDescription, jd_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job description not found")
    if existing.user_id != current_user.id and not await has_admin_override(current_user, db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this job description.")
    repo = JDRepository(db)
    jd = await repo.activate(user_id=existing.user_id, jd_id=jd_id)
    await invalidate_user_context(existing.user_id, jd_id)
    if not jd:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job description not found"
        )
    return jd

@router.delete("/job-descriptions/{jd_id}")
async def delete_job_description(
    jd_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.get(JobDescription, jd_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job description not found")
    if existing.user_id != current_user.id and not await has_admin_override(current_user, db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this job description.")
    repo = JDRepository(db)
    deleted = await repo.delete(jd_id)
    await invalidate_user_context(existing.user_id, jd_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job description not found"
        )
    return {"status": "success", "message": "Job description deleted"}
