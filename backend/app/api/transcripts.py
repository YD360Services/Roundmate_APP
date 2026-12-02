from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List
import uuid

from app.db.database import get_db
from app.db.models import User
from app.db.repositories import TranscriptRepository
from app.schemas.transcript import TranscriptCreate, TranscriptResponse
from app.core.deps import get_current_user, verify_session_ownership

router = APIRouter()


def serialize_transcript(block) -> TranscriptResponse:
    return TranscriptResponse(
        id=block.id,
        session_id=str(block.session_id),
        speaker=block.speaker,
        content=block.content,
        source=block.source,
        created_at=block.created_at,
    )


@router.post("/transcripts", response_model=TranscriptResponse)
async def create_transcript_block(
    payload: TranscriptCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    try:
        session_uuid = uuid.UUID(str(payload.session_id).strip())
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session UUID format"
        )

    await verify_session_ownership(session_uuid, current_user, db, allow_anonymous_legacy=False)
    
    repo = TranscriptRepository(db)
    block = await repo.create(
        session_id=session_uuid,
        speaker=payload.speaker,
        content=payload.get_content(),
        source=payload.source
    )
    await db.commit()
    await db.refresh(block)
    return serialize_transcript(block)

@router.get("/sessions/{session_id}/transcripts", response_model=List[TranscriptResponse])
async def list_session_transcripts(
    session_id: str,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    try:
        session_uuid = uuid.UUID(session_id) if isinstance(session_id, str) and len(session_id) == 36 else (session_id if isinstance(session_id, uuid.UUID) else None)
    except Exception:
        return []

    if not session_uuid:
        return []

    await verify_session_ownership(session_uuid, current_user, db, allow_anonymous_legacy=False)
    
    repo = TranscriptRepository(db)
    blocks = await repo.list_by_session(session_uuid)
    return [serialize_transcript(block) for block in blocks[offset:offset + limit]]

