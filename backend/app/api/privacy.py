import hashlib
import json
import uuid
from datetime import datetime
from typing import Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.deps import get_current_user, PrincipalContext, get_principal_context
from app.core.job_queue import job_queue
from app.core.rate_limiter import rate_limit

router = APIRouter()


class PrivacyConsentUpdate(BaseModel):
    opt_in_consent: bool
    withdrawn: bool = False


class PrivacyDeleteRequest(BaseModel):
    """What to delete (LLD #49). Deletes are scoped: a session request removes only that session.
    - session: one session you own (needs session_id), done immediately.
    - data (default without session_id): all your interview data; the account itself stays.
    - account: all your data and the account row.
    A raw storage key is no longer accepted: ownership of an arbitrary key can't be checked."""
    session_id: Optional[str] = None
    scope: Optional[Literal["session", "data", "account"]] = None


def subject_hash(user_id: str) -> str:
    return hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()


async def schedule_deletion(user_id: str, tenant_id: Optional[str], scope: str,
                            idempotency_key: Optional[str] = None) -> dict:
    """Record a deletion request, then queue the job that carries it out."""
    from app.db import database
    from app.db.models import DeletionRequest
    from app.core.alerts import security_event
    security_event("accounts_deleted")
    request_id = uuid.uuid4()
    async with database.SessionLocal() as db:
        db.add(DeletionRequest(id=request_id, subject_hash=subject_hash(user_id), scope=scope, status="scheduled"))
        await db.commit()
    job_id = await job_queue.enqueue(
        "privacy_deletion",
        {"user_id": user_id, "tenant_id": tenant_id, "scope": scope, "deletion_request_id": str(request_id)},
        idempotency_key=idempotency_key,
        tenant_id=tenant_id,
    )
    async with database.SessionLocal() as db:
        row = await db.get(DeletionRequest, request_id)
        if row is not None and row.status == "scheduled":
            row.job_id = str(job_id)[:64] if job_id else None
            await db.commit()
    return {"request_id": str(request_id), "job_id": job_id}


@router.get("/privacy/consent")
async def get_privacy_consent(
    principal: PrincipalContext = Depends(get_principal_context),
):
    """Your Interview Intelligence consent (LLD #32), read from Postgres, the record of truth."""
    from app.db import database
    from app.services.interview_intelligence import get_consent
    async with database.SessionLocal() as db:
        state = await get_consent(db, str(principal.user_id))
    return {"user_id": state["user_id"], "opt_in_consent": state["opt_in_consent"], "withdrawn": state["withdrawn"]}


@router.patch("/privacy/consent")
async def update_privacy_consent(
    payload: PrivacyConsentUpdate,
    principal: PrincipalContext = Depends(get_principal_context),
):
    """Opt in or out of shared Interview Intelligence. Saved durably first (a failed save is an error,
    never a cache-only consent). Withdrawing removes your contributions from every pattern and
    schedules deletion of your interview data."""
    from app.db import database
    from app.services import interview_intelligence as intel
    uid = str(principal.user_id)
    opt_in = bool(payload.opt_in_consent) and not payload.withdrawn
    async with database.SessionLocal() as db:
        state = await intel.set_consent(db, uid, opt_in, bool(payload.withdrawn))
        if payload.withdrawn or not opt_in:
            await intel.purge_user(db, uid)

    deletion_job_id = None
    if payload.withdrawn:
        scheduled = await schedule_deletion(uid, principal.tenant_id, "data", idempotency_key=f"withdraw-{uid}")
        deletion_job_id = scheduled["job_id"]

    return {
        "status": "updated",
        "user_id": uid,
        "opt_in_consent": state["opt_in_consent"],
        "withdrawn": state["withdrawn"],
        "deletion_job_id": deletion_job_id,
    }


@router.post("/privacy/delete",
             dependencies=[Depends(rate_limit(max_requests=30, window_seconds=60, key_prefix="privacy-delete"))])
async def request_privacy_deletion(
    payload: PrivacyDeleteRequest = PrivacyDeleteRequest(),
    principal: PrincipalContext = Depends(get_principal_context),
):
    uid = str(principal.user_id)
    scope = payload.scope or ("session" if payload.session_id else "data")

    if scope == "session":
        # One session only: verify ownership, delete it now, record completion. Nothing else is touched.
        from app.db import database
        from app.db.models import DeletionRequest, Session as SessionModel
        from app.services.scoped_deletion import delete_session_cascade
        try:
            sid = uuid.UUID(str(payload.session_id or ""))
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A valid session_id is required")
        async with database.SessionLocal() as db:
            sess = await db.get(SessionModel, sid)
            if sess is None or str(sess.user_id) != uid:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
            counts = await delete_session_cascade(db, sid)
            record = DeletionRequest(subject_hash=subject_hash(uid), scope="session", status="completed",
                                     stores=json.dumps(sorted(counts)), completed_at=datetime.utcnow())
            db.add(record)
            await db.commit()
            return {"status": "deleted", "scope": "session", "request_id": str(record.id), "user_id": uid}

    # Whole-account scopes also withdraw consent (durably) so nothing is re-derived while the job runs.
    from app.db import database as _database
    from app.services.interview_intelligence import set_consent
    async with _database.SessionLocal() as db:
        await set_consent(db, uid, False, True)
    scheduled = await schedule_deletion(uid, principal.tenant_id, scope)
    return {"status": "scheduled", "scope": scope, "job_id": scheduled["job_id"],
            "request_id": scheduled["request_id"], "user_id": uid}


@router.get("/privacy/export", response_class=StreamingResponse,
            dependencies=[Depends(rate_limit(max_requests=5, window_seconds=3600, key_prefix="privacy-export"))])
async def export_my_data(principal: PrincipalContext = Depends(get_principal_context)):
    """Download everything we hold about you as one JSON file. Only ever your own data: there is no user id to pass."""
    from app.db import database
    from app.services.data_export import build_export, stream_file
    async with database.SessionLocal() as db:
        try:
            file = await build_export(db, principal.user_id)
        except LookupError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    name = f"roundmate-data-{datetime.utcnow():%Y-%m-%d}.json"
    return StreamingResponse(stream_file(file), media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store, private"})


@router.get("/privacy/delete/{request_id}")
async def get_deletion_status(
    request_id: uuid.UUID,
    principal: PrincipalContext = Depends(get_principal_context),
):
    """Status of your own deletion request (scheduled / completed / failed)."""
    from app.db import database
    from app.db.models import DeletionRequest
    async with database.SessionLocal() as db:
        row = await db.get(DeletionRequest, request_id)
    if row is None or row.subject_hash != subject_hash(str(principal.user_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deletion request not found")
    return {
        "request_id": str(row.id), "scope": row.scope, "status": row.status,
        "stores": json.loads(row.stores) if row.stores else [],
        "requested_at": row.requested_at.isoformat() + "Z",
        "completed_at": row.completed_at.isoformat() + "Z" if row.completed_at else None,
    }
