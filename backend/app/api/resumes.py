import logging
from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
import uuid
import io

logger = logging.getLogger("roundmate.resumes")

try:
    import pypdf
except ImportError:
    pypdf = None  # type: ignore[assignment]

try:
    import docx
except ImportError:
    docx = None  # type: ignore[assignment]

from app.db.database import get_db
from app.db.models import Resume, User
from app.db.repositories import ResumeRepository
from app.schemas.resume import ResumeCreate, ResumeResponse
from app.core.deps import get_current_user, _is_admin_email

router = APIRouter()

async def _enqueue_profile_refresh(user_id) -> None:
    """Resume facts (LLD #13) follow the active resume: refresh on upload/activate/delete."""
    try:
        from app.core.job_queue import job_queue
        await job_queue.enqueue(
            "candidate_profile_refresh", {"user_id": str(user_id)},
            idempotency_key=f"profile:{user_id}:{uuid.uuid4().hex[:8]}", tenant_id=str(user_id),
        )
    except Exception as e:
        logger.debug(f"[resumes] profile refresh enqueue skipped ({type(e).__name__})")


@router.post("/resumes", response_model=ResumeResponse)
async def upload_resume(
    payload: ResumeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = ResumeRepository(db)
    resume = await repo.create(
        user_id=current_user.id,
        file_name=payload.file_name,
        parsed_content=payload.parsed_content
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

def extract_text_from_pdf(file_bytes: bytes) -> str:
    if not pypdf:
        raise ImportError("The 'pypdf' package is not installed. Please run 'pip install pypdf' in your active environment.")
    pdf = pypdf.PdfReader(io.BytesIO(file_bytes))
    text = ""
    for page in pdf.pages:
        text += page.extract_text() or ""
    return text.strip()

def extract_text_from_docx(file_bytes: bytes) -> str:
    if not docx:
        raise ImportError("The 'python-docx' package is not installed. Please run 'pip install python-docx' in your active environment.")
    doc = docx.Document(io.BytesIO(file_bytes))
    text = ""
    for para in doc.paragraphs:
        text += para.text + "\n"
    return text.strip()

@router.post("/resumes/upload", response_model=ResumeResponse)
async def upload_resume_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    file_bytes = await file.read()
    file_name = file.filename or "resume.pdf"
    
    parsed_content = ""
    lower_name = file_name.lower()
    
    try:
        if lower_name.endswith(".pdf"):
            parsed_content = extract_text_from_pdf(file_bytes)
        elif lower_name.endswith((".docx", ".doc")):
            try:
                parsed_content = extract_text_from_docx(file_bytes)
            except Exception:
                parsed_content = file_bytes.decode("utf-8", errors="ignore")
        else:
            parsed_content = file_bytes.decode("utf-8", errors="ignore")
    except Exception as parse_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to parse resume file: {str(parse_err)}"
        )
    finally:
        await file.close()
        
    if not parsed_content.strip():
        parsed_content = f"Uploaded resume file: {file_name}. Text extraction returned no content."

    repo = ResumeRepository(db)
    resume = await repo.create(
        user_id=current_user.id,
        file_name=file_name,
        parsed_content=parsed_content
    )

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
    if existing.user_id != current_user.id and not _is_admin_email(current_user.email or ""):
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
    if existing.user_id != current_user.id and not _is_admin_email(current_user.email or ""):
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
