from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, delete, update, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, user_is_admin
from app.db.database import get_db
from app.db.models import Notification, User

# Every route needs a signed-in user. A user reads and changes only their own notifications (matched on the
# authenticated id/email, never on identifiers from the request). Only admins may send one to another user
# (e.g. a support-desk reply). The user_id/user_email query parameters are accepted for compatibility with
# existing clients and ignored.
router = APIRouter(prefix="/notifications", tags=["Notifications"], dependencies=[Depends(get_current_user)])

class NotificationCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=255)
    user_id: Optional[str] = Field(None, max_length=255)
    user_email: Optional[str] = Field(None, max_length=255)
    type: str = Field("info", max_length=50)
    title: str = Field(..., max_length=500)
    message: Optional[str] = Field("", max_length=5000)
    duration: int = Field(4500, ge=0, le=600_000)
    target_screen: Optional[str] = Field(None, max_length=255)
    target_tab: Optional[str] = Field(None, max_length=255)

class NotificationResponse(BaseModel):
    id: str
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    type: str
    title: str
    message: Optional[str] = ""
    read: bool
    duration: int
    target_screen: Optional[str] = None
    target_tab: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


def _owned_by(user: User):
    """Rows addressed to this user, by id or by email."""
    email = (user.email or "").strip().lower()
    conds = [Notification.user_id == str(user.id)]
    if email:
        conds.append(Notification.user_email == email)
    return or_(*conds)


def _is_mine(row: Notification, user: User) -> bool:
    email = (user.email or "").strip().lower()
    return row.user_id == str(user.id) or (bool(email) and (row.user_email or "").lower() == email)


@router.get("", response_model=List[NotificationResponse])
async def list_notifications(
    user_id: Optional[str] = Query(None),
    user_email: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = select(Notification).where(_owned_by(current_user))
    stmt = stmt.order_by(Notification.created_at.desc()).limit(50)
    result = await db.execute(stmt)
    return result.scalars().all()

@router.post("", response_model=NotificationResponse)
async def create_or_upsert_notification(
    payload: NotificationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    admin = await user_is_admin(current_user, db)
    my_email = (current_user.email or "").strip().lower()
    target_email = payload.user_email.lower() if payload.user_email else None
    target_id = payload.user_id

    if not admin:
        # A non-admin can only notify themselves: another recipient email is rejected, not silently rewritten.
        # The client's user_id may be a Firebase UID rather than ours, so it is replaced, not compared.
        if target_email and target_email != my_email:
            raise HTTPException(status_code=403, detail="You can only create notifications for yourself.")
        target_email = my_email or None
        target_id = str(current_user.id)

    stmt = select(Notification).where(Notification.id == payload.id)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if existing:
        if not admin and not _is_mine(existing, current_user):
            raise HTTPException(status_code=404, detail="Notification not found")
        existing.title = payload.title
        existing.message = payload.message
        existing.type = payload.type
        existing.duration = payload.duration
        existing.target_screen = payload.target_screen
        existing.target_tab = payload.target_tab
        if target_email:
            existing.user_email = target_email
        if target_id:
            existing.user_id = target_id
        await db.commit()
        await db.refresh(existing)
        return existing
    else:
        new_notif = Notification(
            id=payload.id,
            user_id=target_id,
            user_email=target_email,
            type=payload.type,
            title=payload.title,
            message=payload.message or "",
            read=False,
            duration=payload.duration,
            target_screen=payload.target_screen,
            target_tab=payload.target_tab,
            created_at=datetime.utcnow()
        )
        db.add(new_notif)
        await db.commit()
        await db.refresh(new_notif)
        return new_notif

@router.patch("/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (update(Notification)
            .where(Notification.id == notification_id, _owned_by(current_user))
            .values(read=True))
    await db.execute(stmt)
    await db.commit()
    return {"status": "ok", "id": notification_id}

@router.post("/mark-all-read")
async def mark_all_read(
    user_email: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = update(Notification).where(_owned_by(current_user)).values(read=True)
    await db.execute(stmt)
    await db.commit()
    return {"status": "ok"}

@router.delete("/{notification_id}")
async def delete_notification(
    notification_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = delete(Notification).where(Notification.id == notification_id, _owned_by(current_user))
    await db.execute(stmt)
    await db.commit()
    return {"status": "ok", "id": notification_id}

@router.delete("")
async def clear_all_notifications(
    user_email: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = delete(Notification).where(_owned_by(current_user))
    await db.execute(stmt)
    await db.commit()
    return {"status": "ok"}
