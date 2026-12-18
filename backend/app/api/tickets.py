import json
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, user_is_admin
from app.db.database import get_db
from app.db.models import SupportTicket, User

# Every ticket route needs a signed-in user. Users see and change only their own tickets (matched on the
# authenticated email, never on an email from the request); admins see and answer all of them.
router = APIRouter(prefix="/tickets", tags=["Support Tickets"], dependencies=[Depends(get_current_user)])

# Attachments are inline data URLs, so they get a generous but finite cap.
MAX_ATTACHMENT_CHARS = 8_000_000
STAFF_SENDERS = {"admin", "support"}


class TicketMessage(BaseModel):
    id: str = Field(..., max_length=255)
    sender: str = Field(..., max_length=20)  # 'user' | 'admin' | 'support'
    senderName: Optional[str] = Field("User", max_length=255)
    text: str = Field(..., max_length=20_000)
    attachment: Optional[str] = Field(None, max_length=MAX_ATTACHMENT_CHARS)
    time: str = Field(..., max_length=100)

class TicketCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=255)
    userEmail: str = Field(..., max_length=255)
    userName: str = Field("Anonymous", max_length=255)
    userPhoto: Optional[str] = Field(None, max_length=2048)
    subject: str = Field(..., max_length=500)
    category: str = Field("General", max_length=100)
    status: str = Field("Open", max_length=50)
    priority: str = Field("Medium", max_length=50)
    createdTime: str = Field("Recently", max_length=100)
    messages: List[TicketMessage] = Field(default_factory=list, max_length=500)

class TicketReply(BaseModel):
    message: TicketMessage
    status: Optional[str] = Field(None, max_length=50)

class TicketStatusUpdate(BaseModel):
    status: str = Field(..., max_length=50)


def _email(user: User) -> str:
    return (user.email or "").strip().lower()


def _as_user_message(msg: TicketMessage, user: User) -> dict:
    """A non-admin can't post as staff: their messages are always recorded as the user's own."""
    data = msg.model_dump()
    if data.get("sender") in STAFF_SENDERS:
        data["sender"] = "user"
    return data


async def _get_owned_ticket(ticket_id: str, user: User, is_admin: bool, db: AsyncSession) -> SupportTicket:
    ticket = (await db.execute(select(SupportTicket).where(SupportTicket.id == ticket_id))).scalar_one_or_none()
    # 404 for someone else's ticket too, so ticket ids can't be probed.
    if not ticket or (not is_admin and (ticket.user_email or "").lower() != _email(user)):
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


@router.get("")
async def list_tickets(
    user_email: Optional[str] = Query(None),
    is_admin: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = select(SupportTicket)
    # The admin view is decided by the server. A non-admin asking for it gets their own tickets.
    if is_admin and await user_is_admin(current_user, db):
        if user_email:
            stmt = stmt.where(SupportTicket.user_email == user_email.lower())
    else:
        stmt = stmt.where(SupportTicket.user_email == _email(current_user))

    stmt = stmt.order_by(SupportTicket.updated_at.desc())
    result = await db.execute(stmt)
    tickets = result.scalars().all()

    out = []
    for t in tickets:
        msgs = []
        try:
            msgs = json.loads(t.messages_json or "[]")
        except Exception:
            msgs = []
        out.append({
            "id": t.id,
            "userEmail": t.user_email,
            "userName": t.user_name,
            "userPhoto": t.user_photo,
            "subject": t.subject,
            "category": t.category,
            "status": t.status,
            "priority": t.priority,
            "createdTime": t.created_time,
            "createdAt": int(t.created_at.timestamp() * 1000) if t.created_at else 0,
            "updatedAt": int(t.updated_at.timestamp() * 1000) if t.updated_at else 0,
            "messages": msgs
        })
    return out

@router.post("")
async def create_or_upsert_ticket(
    payload: TicketCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    admin = await user_is_admin(current_user, db)
    stmt = select(SupportTicket).where(SupportTicket.id == payload.id)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if existing and not admin and (existing.user_email or "").lower() != _email(current_user):
        # The id belongs to another user's ticket: don't reveal or overwrite it.
        raise HTTPException(status_code=404, detail="Ticket not found")

    if admin:
        owner_email = (existing.user_email if existing else payload.userEmail).lower()
        msgs = [m.model_dump() for m in payload.messages]
    else:
        owner_email = _email(current_user)
        msgs = [_as_user_message(m, current_user) for m in payload.messages]
    msgs_json = json.dumps(msgs)
    # Status and priority are the support team's: a user's request can't set them (a new ticket starts Open/Medium,
    # an edit keeps what the team set).
    if admin:
        new_status, new_priority = payload.status, payload.priority
    elif existing:
        new_status, new_priority = existing.status, existing.priority
    else:
        new_status, new_priority = "Open", "Medium"

    if existing:
        existing.user_email = owner_email
        existing.user_name = payload.userName
        existing.user_photo = payload.userPhoto
        existing.subject = payload.subject
        existing.category = payload.category
        existing.status = new_status
        existing.priority = new_priority
        existing.messages_json = msgs_json
        existing.updated_at = datetime.utcnow()
        await db.commit()
        await db.refresh(existing)
        return {"status": "ok", "id": existing.id}
    else:
        ticket = SupportTicket(
            id=payload.id,
            user_email=owner_email,
            user_name=payload.userName,
            user_photo=payload.userPhoto,
            subject=payload.subject,
            category=payload.category,
            status=new_status,
            priority=new_priority,
            created_time=payload.createdTime,
            messages_json=msgs_json,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow()
        )
        db.add(ticket)
        await db.commit()
        await db.refresh(ticket)
        return {"status": "ok", "id": ticket.id}

@router.post("/{ticket_id}/reply")
async def add_reply(
    ticket_id: str,
    payload: TicketReply,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    admin = await user_is_admin(current_user, db)
    ticket = await _get_owned_ticket(ticket_id, current_user, admin, db)

    msgs = []
    try:
        msgs = json.loads(ticket.messages_json or "[]")
    except Exception:
        msgs = []

    message = payload.message.model_dump() if admin else _as_user_message(payload.message, current_user)
    msgs.append(message)
    ticket.messages_json = json.dumps(msgs)
    if payload.status and admin:
        ticket.status = payload.status
    elif message.get("sender") == "user":
        ticket.status = "Open"

    ticket.updated_at = datetime.utcnow()
    await db.commit()
    return {"status": "ok", "id": ticket_id}

@router.patch("/{ticket_id}/status")
async def update_status(
    ticket_id: str,
    payload: TicketStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    admin = await user_is_admin(current_user, db)
    if not admin:
        raise HTTPException(status_code=403, detail="Only the support team can change a ticket's status.")
    ticket = await _get_owned_ticket(ticket_id, current_user, admin, db)

    ticket.status = payload.status
    ticket.updated_at = datetime.utcnow()
    await db.commit()
    return {"status": "ok", "id": ticket_id, "new_status": payload.status}
