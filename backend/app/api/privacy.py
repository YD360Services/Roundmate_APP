import json
from typing import Optional
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core.deps import get_current_user, PrincipalContext, get_principal_context
from app.cache.redis import redis_cache
from app.core.job_queue import job_queue

router = APIRouter()


class PrivacyConsentUpdate(BaseModel):
    opt_in_consent: bool
    withdrawn: bool = False


class PrivacyDeleteRequest(BaseModel):
    session_id: Optional[str] = None
    storage_key: Optional[str] = None


def _consent_key(user_id: str) -> str:
    return f"rm:privacy:consent:{user_id}"


@router.get("/privacy/consent")
async def get_privacy_consent(
    principal: PrincipalContext = Depends(get_principal_context),
):
    uid = str(principal.user_id)
    raw = await redis_cache.get_cached_item(_consent_key(uid))
    if raw:
        try:
            data = json.loads(raw)
            return {
                "user_id": uid,
                "opt_in_consent": bool(data.get("opt_in_consent", False)),
                "withdrawn": bool(data.get("withdrawn", False)),
            }
        except Exception:
            pass
    # Durable DB fallback if cache was evicted (Task 32)
    try:
        from app.db import database
        from app.db.models import CandidateProfile
        from sqlalchemy import select
        if database.SessionLocal is not None:
            async with database.SessionLocal() as db:
                prof = (await db.execute(select(CandidateProfile).where(CandidateProfile.user_id == uid))).scalar_one_or_none()
                if prof:
                    opted_in = prof.verification_status == "consented"
                    withdrawn = prof.verification_status == "withdrawn"
                    await redis_cache.set_cached_item(_consent_key(uid), json.dumps({"opt_in_consent": opted_in, "withdrawn": withdrawn}), expire_seconds=31536000)
                    return {"user_id": uid, "opt_in_consent": opted_in, "withdrawn": withdrawn}
    except Exception:
        pass
    return {
        "user_id": uid,
        "opt_in_consent": False,
        "withdrawn": False,
    }


@router.patch("/privacy/consent")
async def update_privacy_consent(
    payload: PrivacyConsentUpdate,
    principal: PrincipalContext = Depends(get_principal_context),
):
    uid = str(principal.user_id)
    state = {
        "opt_in_consent": bool(payload.opt_in_consent) and not payload.withdrawn,
        "withdrawn": bool(payload.withdrawn),
    }
    await redis_cache.set_cached_item(_consent_key(uid), json.dumps(state), expire_seconds=31536000)

    # Persist consent state durably in PostgreSQL CandidateProfile (Task 32)
    try:
        from app.db import database
        from app.db.models import CandidateProfile
        from sqlalchemy import select
        from datetime import datetime
        if database.SessionLocal is not None:
            async with database.SessionLocal() as db:
                prof = (await db.execute(select(CandidateProfile).where(CandidateProfile.user_id == uid))).scalar_one_or_none()
                new_status = "withdrawn" if state["withdrawn"] else ("consented" if state["opt_in_consent"] else "declined")
                if prof:
                    prof.verification_status = new_status
                    prof.updated_at = datetime.utcnow()
                else:
                    db.add(CandidateProfile(
                        user_id=uid,
                        tenant_id=principal.tenant_id,
                        verification_status=new_status,
                        updated_at=datetime.utcnow(),
                    ))
                await db.commit()
    except Exception:
        pass

    deletion_job_id = None
    if payload.withdrawn:
        deletion_job_id = await job_queue.enqueue(
            "privacy_deletion",
            {"user_id": uid, "tenant_id": principal.tenant_id},
            idempotency_key=f"withdraw-{uid}",
            tenant_id=principal.tenant_id,
        )

    return {
        "status": "updated",
        "user_id": uid,
        "opt_in_consent": state["opt_in_consent"],
        "withdrawn": state["withdrawn"],
        "deletion_job_id": deletion_job_id,
    }


@router.post("/privacy/delete")
async def request_privacy_deletion(
    payload: PrivacyDeleteRequest = PrivacyDeleteRequest(),
    principal: PrincipalContext = Depends(get_principal_context),
):
    uid = str(principal.user_id)
    await redis_cache.set_cached_item(
        _consent_key(uid),
        json.dumps({"opt_in_consent": False, "withdrawn": True}),
        expire_seconds=31536000,
    )
    job_id = await job_queue.enqueue(
        "privacy_deletion",
        {
            "user_id": uid,
            "tenant_id": principal.tenant_id,
            "session_id": payload.session_id,
            "storage_key": payload.storage_key,
        },
        tenant_id=principal.tenant_id,
    )
    return {"status": "scheduled", "job_id": job_id, "user_id": uid}
