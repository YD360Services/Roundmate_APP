import logging
from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
import uuid

logger = logging.getLogger("roundmate.resumes")

# Extraction lives in app/services/document_text.py (shared with the ingestion worker); the names stay importable here.
from app.services.document_text import extract_text_from_docx, extract_text_from_pdf  # noqa: E402,F401
from app.services.document_text import read_upload_text  # noqa: E402

from app.db.database import get_db
from app.db.models import Resume, User
from app.db.repositories import ResumeRepository
from app.schemas.resume import ResumeCreate, ResumeResponse
from app.core.deps import get_current_user, has_admin_override
from app.core.uploads import read_upload_limited
from app.core.rate_limiter import rate_limit

router = APIRouter()

async def _enqueue_profile_refresh(user_id) -> None:
    """Resume facts (LLD #13) follow the active resume: refresh on upload/activate/delete.
    The cached pointer to the active resume (live context) is dropped here too."""
    from app.services.context_orchestrator import invalidate_user_context
    await invalidate_user_context(user_id)
    try:
        from app.core.job_queue import job_queue
        await job_queue.enqueue(
            "candidate_profile_refresh", {"user_id": str(user_id)},
            idempotency_key=f"profile:{user_id}:{uuid.uuid4().hex[:8]}", tenant_id=str(user_id),
        )
    except Exception as e:
        logger.debug(f"[resumes] profile refresh enqueue skipped ({type(e).__name__})")


UNREADABLE_RESUME = ("We couldn't read any text from this resume. Upload a PDF or Word file with selectable text "
                     "(not a scanned image), or paste the text instead.")


async def _summarize(parsed_content: str) -> dict:
    # Looked up at call time so tests can replace the provider call.
    from app.services import ai_service
    return await ai_service.generate_resume_summaries(parsed_content)


@router.post("/resumes", response_model=ResumeResponse)
async def upload_resume(
    payload: ResumeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not (payload.parsed_content or "").strip():
        raise HTTPException(status_code=422, detail=UNREADABLE_RESUME)
    repo = ResumeRepository(db)
    resume = await repo.create(
        user_id=current_user.id,
        file_name=payload.file_name,
        parsed_content=payload.parsed_content,
        summaries=await _summarize(payload.parsed_content),
    )
    try:
        from app.core.job_queue import job_queue
        await db.commit()  # the ingestion job reads the row by id (LLD #34); it must be visible first
        from app.core.job_queue import ingestion_payload
        job = ingestion_payload(current_user.id, "resume", resume.id, payload.parsed_content)
        await job_queue.enqueue(
            "document_ingestion",
            job,
            idempotency_key=f"ingest:resume:{resume.id}:{job['checksum'][:16]}",
            tenant_id=str(current_user.id),
        )
    except Exception:
        pass
    await _enqueue_profile_refresh(current_user.id)
    return resume

@router.post("/resumes/upload", response_model=ResumeResponse,
             dependencies=[Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="upload"))])
async def upload_resume_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    file_bytes = await read_upload_limited(file)
    file_name = file.filename or "resume.pdf"
    
    try:
        parsed_content, extraction = await read_upload_text(file_bytes, file_name, "resume")
    finally:
        await file.close()
    if not int((extraction or {}).get("chars") or 0):
        # Nothing readable: don't save a resume with no content or spend an AI call summarizing it.
        if any(str(w).startswith("extraction failed") for w in (extraction or {}).get("warnings") or []):
            raise HTTPException(status_code=503, detail="We couldn't process this file just now. Please try again.")
        raise HTTPException(status_code=422, detail=UNREADABLE_RESUME)

    repo = ResumeRepository(db)
    resume = await repo.create(
        user_id=current_user.id,
        file_name=file_name,
        parsed_content=parsed_content,
        summaries=await _summarize(parsed_content),
    )
    if resume is not None:
        setattr(resume, "extraction", extraction)  # not a column: returned to the client with this response only
    if resume and resume.id:
        # LLD #52: keep the original file in object storage when a bucket is configured.
        from app.services.object_storage import store_original_upload
        await store_original_upload(db, current_user.id, "resume", resume.id, file_bytes, file.content_type)

    try:
        from app.cache.redis import redis_cache
        from app.core.job_queue import job_queue
        if resume and resume.id:
            await redis_cache.set_resume(str(resume.id), parsed_content)
            await db.commit()  # the ingestion job reads the row by id (LLD #34); it must be visible first
            from app.core.job_queue import ingestion_payload
            job = ingestion_payload(current_user.id, "resume", resume.id, parsed_content)
            await job_queue.enqueue(
                "document_ingestion",
                job,
                idempotency_key=f"ingest:resume:{resume.id}:{job['checksum'][:16]}",
                tenant_id=str(current_user.id),
            )
    except Exception as cache_err:
        logger.warning(f"Failed to cache uploaded resume: {cache_err}")

    await _enqueue_profile_refresh(current_user.id)
    return resume

@router.get("/resumes", response_model=List[ResumeResponse])
async def list_resumes(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = ResumeRepository(db)
    resumes = await repo.list_by_user(user_id=current_user.id)
    return resumes[offset:offset + limit]

@router.patch("/resumes/{resume_id}/activate", response_model=ResumeResponse)
async def activate_resume(
    resume_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.get(Resume, resume_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")
    if existing.user_id != current_user.id and not await has_admin_override(current_user, db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this resume.")
    repo = ResumeRepository(db)
    resume = await repo.activate(user_id=existing.user_id, resume_id=resume_id)
    if not resume:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resume not found"
        )
    await _enqueue_profile_refresh(existing.user_id)
    return resume

@router.delete("/resumes/{resume_id}")
async def delete_resume(
    resume_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.get(Resume, resume_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")
    if existing.user_id != current_user.id and not await has_admin_override(current_user, db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this resume.")
    from app.services.scoped_deletion import delete_resume_cascade
    deleted = await delete_resume_cascade(db, resume_id)  # resume + its chunks/embeddings + cache (LLD #49)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resume not found"
        )
    await _enqueue_profile_refresh(existing.user_id)
    return {"status": "success", "message": "Resume deleted"}
