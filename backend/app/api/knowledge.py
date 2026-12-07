from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File, Form
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
import uuid
import json

from app.db.database import get_db
from app.db.models import KnowledgeDocument, User
from app.db.repositories import KnowledgeRepository
from app.schemas.knowledge import KnowledgeCreate, KnowledgeResponse
from app.core.deps import get_current_user, _is_admin_email

router = APIRouter()


@router.post("/knowledge", response_model=KnowledgeResponse)
async def create_knowledge(
    payload: KnowledgeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = KnowledgeRepository(db)
    doc = await repo.create(
        user_id=current_user.id,
        name=payload.document_name,
        doc_type=payload.document_type,
        content=payload.content
    )

    try:
        from app.cache.redis import redis_cache
        from app.core.job_queue import job_queue
        if doc and doc.id:
            await redis_cache.set_cached_item(f"knowledge:{doc.id}", payload.content)
            if payload.document_type != "prompt":
                await db.commit()  # the ingestion job reads the row by id (LLD #34); it must be visible first
                from app.core.job_queue import ingestion_payload
                job = ingestion_payload(current_user.id, "knowledge", doc.id, payload.content)
                await job_queue.enqueue(
                    "document_ingestion",
                    job,
                    idempotency_key=f"ingest:knowledge:{doc.id}:{job['checksum'][:16]}",
                    tenant_id=str(current_user.id),
                )
    except Exception as cache_err:
        import logging
        logger = logging.getLogger("roundmate.knowledge")
        logger.warning(f"Failed to cache uploaded knowledge document: {cache_err}")

    return doc

@router.get("/knowledge", response_model=List[KnowledgeResponse])
async def list_knowledge(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    repo = KnowledgeRepository(db)
    docs = await repo.list_by_user(user_id=current_user.id)
    return docs[offset:offset + limit]

@router.delete("/knowledge/{document_id}")
async def delete_knowledge(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.get(KnowledgeDocument, document_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if existing.user_id != current_user.id and not _is_admin_email(current_user.email or ""):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden: You do not own this document.")
    from app.services.scoped_deletion import delete_knowledge_cascade
    deleted = await delete_knowledge_cascade(db, document_id)  # doc + its chunks/embeddings + cache (LLD #49)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found"
        )
    return {"status": "success", "message": "Document deleted"}

@router.post("/knowledge/upload", response_model=KnowledgeResponse)
async def upload_knowledge_file(
    file: UploadFile = File(...),
    document_type: str = Form("document"),  # "document" or "prompt"
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    file_bytes = await file.read()
    file_name = file.filename or "document.txt"
    
    parsed_content = ""
    lower_name = file_name.lower()
    
    try:
        if lower_name.endswith(".pdf"):
            from app.api.resumes import extract_text_from_pdf
            parsed_content = extract_text_from_pdf(file_bytes)
        elif lower_name.endswith((".docx", ".doc")):
            from app.api.resumes import extract_text_from_docx
            try:
                parsed_content = extract_text_from_docx(file_bytes)
            except Exception:
                parsed_content = file_bytes.decode("utf-8", errors="ignore")
        else:
            parsed_content = file_bytes.decode("utf-8", errors="ignore")
    except Exception as parse_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to parse document file: {str(parse_err)}"
        )
    finally:
        await file.close()
        
    if not parsed_content.strip():
        parsed_content = f"Uploaded document file: {file_name}. Text extraction returned no content."

    repo = KnowledgeRepository(db)
    doc = await repo.create(
        user_id=current_user.id,
        name=file_name,
        doc_type=document_type,
        content=parsed_content
    )
    if doc and doc.id:
        # LLD #52: keep the original file in object storage when a bucket is configured.
        from app.services.object_storage import store_original_upload
        await store_original_upload(db, current_user.id, "knowledge", doc.id, file_bytes, file.content_type)

    try:
        from app.cache.redis import redis_cache
        from app.core.job_queue import job_queue
        if doc and doc.id:
            doc_json = json.dumps({
                "name": file_name,
                "type": document_type,
                "content": parsed_content
            })
            await redis_cache.set_cached_item(f"knowledge:{doc.id}", doc_json)
            if document_type != "prompt":
                await db.commit()  # the ingestion job reads the row by id (LLD #34); it must be visible first
                from app.core.job_queue import ingestion_payload
                job = ingestion_payload(current_user.id, "knowledge", doc.id, parsed_content)
                await job_queue.enqueue(
                    "document_ingestion",
                    job,
                    idempotency_key=f"ingest:knowledge:{doc.id}:{job['checksum'][:16]}",
                    tenant_id=str(current_user.id),
                )
    except Exception as cache_err:
        import logging
        logger = logging.getLogger("roundmate.knowledge")
        logger.warning(f"Failed to cache uploaded knowledge document: {cache_err}")

    return doc

