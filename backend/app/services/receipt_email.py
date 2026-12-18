"""Payment receipt emails, sent through Resend (https://resend.com) after a purchase is credited.

- Sent once per purchase: the caller sends only when the purchase was credited for the first time, and the
  request carries an Idempotency-Key of the PayU txnid, so a retry can't make Resend send it twice.
- Off when RESEND_API_KEY is unset (local, tests): nothing is sent and the purchase is unaffected.
- Never raises and never blocks the purchase: it runs after the response, and a failure is only logged.
- Logs carry the plan, txnid and HTTP status only: never the address, name or email body (no PII in logs).

This is a payment receipt, not a GST tax invoice.
"""
import html
import logging
from datetime import datetime
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger("roundmate.receipts")

RESEND_URL = "https://api.resend.com/emails"
SUPPORT_EMAIL = "support@roundmateai.com"


def _inr(amount: float) -> str:
    return f"\u20b9{amount:,.0f}" if float(amount).is_integer() else f"\u20b9{amount:,.2f}"


def _what_you_get(plan: Dict[str, Any], expires_at: Optional[datetime]) -> str:
    if plan["kind"] == "tokens":
        n = plan["tokens"]
        minutes = int(round(float(n) / float(settings.LIVE_TOKEN_BLOCK_COST))) * int(settings.LIVE_TOKEN_BLOCK_MINUTES)
        return f"{n} session token{'s' if n != 1 else ''} ({minutes // 60} h of live interview time)"
    if plan.get("days") is None:
        return "Unlimited live interview time, for life"
    until = f", until {expires_at.strftime('%d %b %Y')}" if expires_at else ""
    return f"Unlimited live interview time for {plan['days']} days{until}"


def build_receipt(*, name: str, plan_id: str, txnid: str, paid_at: datetime,
                  tokens_balance: float, expires_at: Optional[datetime]) -> Dict[str, str]:
    """Subject, HTML and plain text for one receipt. Amounts come from the server catalogue (the same numbers
    /billing/payu/confirm checked the PayU payment against), never from the browser."""
    from app.services import entitlements as ent
    plan = ent.PLAN_CATALOG[plan_id]
    base = float(plan["base_inr"])
    total = float(ent.plan_total_inr(plan_id) or base)
    gst = total - base
    when = paid_at.strftime("%d %b %Y, %H:%M UTC")
    get = _what_you_get(plan, expires_at)
    after = ("Your plan is unlimited." if plan["kind"] != "tokens"
             else f"Your balance is now {tokens_balance:g} token{'s' if tokens_balance != 1 else ''}.")
    greeting = f"Hi {name}," if name else "Hi,"
    rows = [("Plan", plan["title"]), ("You get", get), ("Price", _inr(base)),
            (f"GST ({int(ent.GST_RATE * 100)}%)", _inr(gst)), ("Total paid", _inr(total)),
            ("Payment reference", txnid), ("Date", when)]

    text = "\n".join([
        greeting, "", "Thanks for your purchase. Here is your receipt.", "",
        *[f"{k}: {v}" for k, v in rows], "", after, "",
        f"Questions about this payment? Reply to this email or write to {SUPPORT_EMAIL}.",
        "", "RoundMate AI",
    ])
    e = html.escape
    table = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:#64748b">{e(k)}</td>'
        f'<td style="padding:6px 0;font-weight:600;color:#0f172a">{e(v)}</td></tr>' for k, v in rows)
    body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:520px;margin:0 auto;color:#0f172a">'
        '<h2 style="color:#0d9488;margin:0 0 4px">RoundMate AI</h2>'
        '<p style="margin:0 0 16px;color:#64748b">Payment receipt</p>'
        f'<p>{e(greeting)}</p><p>Thanks for your purchase. Here is your receipt.</p>'
        f'<table style="border-collapse:collapse;font-size:14px;margin:12px 0">{table}</table>'
        f'<p>{e(after)}</p>'
        f'<p style="color:#64748b;font-size:13px">Questions about this payment? Reply to this email or write to '
        f'<a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a>.</p></div>'
    )
    return {"subject": f"Your RoundMate AI receipt: {plan['title']}", "html": body, "text": text}


async def send_payment_receipt(*, to_email: str, name: str, plan_id: str, txnid: str,
                               tokens_balance: float, expires_at: Optional[datetime],
                               paid_at: Optional[datetime] = None) -> bool:
    """Email the receipt. True if Resend accepted it; False if receipts are off or sending failed."""
    key = (settings.RESEND_API_KEY or "").strip()
    if not key or not to_email:
        logger.info(f"[Receipt] not sent (receipts off) plan={plan_id} txnid={txnid}")
        return False
    try:
        msg = build_receipt(name=name, plan_id=plan_id, txnid=txnid, paid_at=paid_at or datetime.utcnow(),
                            tokens_balance=tokens_balance, expires_at=expires_at)
        payload: Dict[str, Any] = {"from": settings.RECEIPT_EMAIL_FROM, "to": [to_email], **msg}
        if settings.RECEIPT_REPLY_TO:
            payload["reply_to"] = settings.RECEIPT_REPLY_TO
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(RESEND_URL, json=payload, headers={
                "Authorization": f"Bearer {key}", "Idempotency-Key": f"receipt-{txnid}"})
        if 200 <= r.status_code < 300:
            logger.info(f"[Receipt] sent plan={plan_id} txnid={txnid}")
            return True
        logger.warning(f"[Receipt] Resend refused status={r.status_code} plan={plan_id} txnid={txnid}")
    except Exception as e:
        logger.warning(f"[Receipt] send failed ({type(e).__name__}) plan={plan_id} txnid={txnid}")
    return False
