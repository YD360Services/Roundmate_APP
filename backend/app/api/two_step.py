"""Admin two-step login endpoints (app/core/two_step.py). All of them need an admin sign-in; only the reset needs the
second step itself, since the others are how an admin gets it."""
import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import two_step
from app.core.alerts import send_alert
from app.core.deps import require_admin_identity, require_admin_user
from app.core.rate_limiter import rate_limit
from app.db.database import get_db
from app.db.models import AdminTwoStep, User

logger = logging.getLogger("roundmate.two_step")
router = APIRouter()
_guess_limit = Depends(rate_limit(max_requests=5, window_seconds=60, key_prefix="admin-two-step"))


class CodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=40)


class TwoStepStatus(BaseModel):
    required: bool
    enrolled: bool
    verified: bool
    available: bool


class SetupOut(BaseModel):
    secret: str
    otpauth_uri: str


class ConfirmOut(BaseModel):
    recovery_codes: List[str]


def _wrong_code() -> HTTPException:
    # One answer for wrong, already used and locked, so a guesser learns nothing from it.
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                         detail="That code didn't work. Wait for a new one and try again. After 10 wrong codes "
                                "this is locked for an hour.")


def _not_configured() -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                         detail="Two-step login isn't set up on the server yet (ADMIN_TWO_STEP_KEY).")


@router.get("/admins/two-step", response_model=TwoStepStatus)
async def two_step_status(admin: User = Depends(require_admin_identity), db: AsyncSession = Depends(get_db)):
    row = await db.get(AdminTwoStep, admin.id)
    return TwoStepStatus(required=two_step.required(), enrolled=bool(row and row.enabled_at),
                         verified=await two_step.is_verified(db, admin), available=two_step.available())


@router.post("/admins/two-step/setup", response_model=SetupOut, dependencies=[_guess_limit])
async def two_step_setup(admin: User = Depends(require_admin_identity), db: AsyncSession = Depends(get_db)):
    try:
        return await two_step.start_setup(db, admin)
    except two_step.NotConfigured:
        raise _not_configured()
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Two-step login is already set up. Another admin can reset it.")


@router.post("/admins/two-step/confirm", response_model=ConfirmOut, dependencies=[_guess_limit])
async def two_step_confirm(body: CodeIn, admin: User = Depends(require_admin_identity),
                           db: AsyncSession = Depends(get_db)):
    """Finish setup with a first code. The recovery codes are shown this once and stored only as hashes."""
    try:
        codes = await two_step.check_code(db, admin, body.code, confirming=True)
    except two_step.NotConfigured:
        raise _not_configured()
    if codes is None:
        raise _wrong_code()
    logger.info("Two-step login set up by admin_id=%s", admin.id)
    send_alert(f"admin.two_step.enabled.{admin.id}", f"SECURITY: two-step login was set up for admin id {admin.id}")
    return ConfirmOut(recovery_codes=codes)


@router.post("/admins/two-step/verify", status_code=status.HTTP_204_NO_CONTENT, dependencies=[_guess_limit])
async def two_step_verify(body: CodeIn, admin: User = Depends(require_admin_identity),
                          db: AsyncSession = Depends(get_db)):
    try:
        ok = await two_step.check_code(db, admin, body.code)
    except two_step.NotConfigured:
        raise _not_configured()
    if ok is None:
        raise _wrong_code()


@router.delete("/admins/two-step/{email}", status_code=status.HTTP_204_NO_CONTENT)
async def two_step_reset(email: str, admin: User = Depends(require_admin_user), db: AsyncSession = Depends(get_db)):
    """Clear another admin's authenticator (lost phone). Not your own: a stolen session must not remove the step."""
    target = (await db.execute(select(User).where(func.lower(User.email) == email.strip().lower()))).scalars().first()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if target.id == admin.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Ask another admin to reset yours.")
    await db.execute(delete(AdminTwoStep).where(AdminTwoStep.user_id == target.id))
    await db.commit()
    logger.info("Two-step login of admin_id=%s reset by admin_id=%s", target.id, admin.id)
    send_alert(f"admin.two_step.reset.{target.id}",
               f"SECURITY: two-step login of admin id {target.id} was reset by admin id {admin.id}")
