"""
Billing / entitlement endpoints (option A).

- GET  /billing/me             current user's server-side balance, subscription and whether a live
                               session can start.
- POST /billing/payu/confirm   credit a PayU purchase. The backend asks PayU itself (verify_payment)
                               whether the transaction succeeded; nothing the browser sends about
                               the amount, plan or status is trusted. Credited once per txnid; the
                               first credit emails a receipt (services/receipt_email.py).
"""
import hashlib
import logging
import re

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import get_current_user
from app.db.database import get_db
from app.db.models import User
from app.services import entitlements as ent

router = APIRouter()
logger = logging.getLogger("roundmate.billing")

_TXNID_RE = re.compile(r"^[A-Za-z0-9_-]{1,25}$")


class PayUConfirm(BaseModel):
    txnid: str


@router.get("/billing/me")
async def billing_me(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await ent.summary(db, current_user)


async def _payu_verify(txnid: str) -> dict:
    """PayU verify_payment for one txnid. Raises 503 if payments aren't configured, 502 if PayU fails."""
    key, salt = (settings.PAYU_KEY or "").strip(), (settings.PAYU_SALT or "").strip()
    if not key or not salt:
        raise HTTPException(status_code=503, detail="Payments are not configured on this server.")
    command = "verify_payment"
    digest = hashlib.sha512(f"{key}|{command}|{txnid}|{salt}".encode("utf-8")).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(settings.PAYU_VERIFY_URL, data={"key": key, "command": command, "var1": txnid, "hash": digest})
        data = resp.json()
    except Exception as e:
        logger.warning(f"[Billing] PayU verify unavailable ({type(e).__name__})")
        raise HTTPException(status_code=502, detail="Payment verification is unavailable. Please retry.")
    return ((data or {}).get("transaction_details") or {}).get(txnid) or {}


@router.post("/billing/payu/confirm")
async def confirm_payu_purchase(
    body: PayUConfirm, background: BackgroundTasks,
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    txnid = (body.txnid or "").strip()
    if not _TXNID_RE.match(txnid):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid transaction id")
    tx = await _payu_verify(txnid)
    if str(tx.get("status") or "").lower() != "success":
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Payment not completed")
    if str(tx.get("email") or "").strip().lower() != (current_user.email or "").strip().lower():
        # A paid txnid belongs to the account that paid; it can't be redeemed by another login.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This payment belongs to another account")
    plan_id = ent.plan_id_for_productinfo(str(tx.get("productinfo") or ""))
    expected = ent.plan_total_inr(plan_id) if plan_id else None
    try:
        paid = float(tx.get("amt") or tx.get("transaction_amount") or tx.get("amount") or 0)
    except (TypeError, ValueError):
        paid = 0.0
    if plan_id is None or expected is None or abs(paid - expected) > 0.01:
        logger.warning(f"[Billing] PayU txn did not match a plan (plan={plan_id}, amount_ok={expected is not None and abs(paid - (expected or 0)) <= 0.01})")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Payment does not match a known plan")
    credited = await ent.credit_plan_purchase(db, current_user, plan_id, external_ref=f"payu:{txnid}")
    await db.refresh(current_user)
    logger.info(f"[Billing] PayU purchase plan={plan_id} credited={credited} user_id={current_user.id}")
    if credited:
        # First credit of this txnid only, so a refresh or retry never sends a second receipt. After the response.
        from app.services.receipt_email import send_payment_receipt
        background.add_task(
            send_payment_receipt, to_email=current_user.email or "", name=(current_user.name or "").strip(),
            plan_id=plan_id, txnid=txnid, tokens_balance=float(current_user.tokens_balance or 0),
            expires_at=current_user.subscription_expires_at,
        )
    return {"credited": credited, "plan_id": plan_id, **(await ent.summary(db, current_user))}
