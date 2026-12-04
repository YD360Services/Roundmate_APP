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
        return {
            "success": True,
            "user_id": str(user.id),
            "plan": payload.plan,
            "tokens_balance": payload.tokens_balance,
            "expires_at": payload.expires_at
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Error updating user plan: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
