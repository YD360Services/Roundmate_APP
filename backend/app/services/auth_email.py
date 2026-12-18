"""One-time email codes for sign-up confirmation and password reset, sent through Resend.

Firebase's own emails (links) are not used: the project can't set a custom action URL
(EMAIL_TEMPLATE_UPDATE_NOT_ALLOWED), and a 6-digit code keeps people on roundmateai.com.

- A code is 6 digits, valid 10 minutes, single use. Only an HMAC of it is stored (shared cache: Valkey on Render,
  so every worker sees it). 5 wrong tries delete it; a new one must be requested.
- Sending is limited per email (one a minute, five an hour) on top of the per-IP route limit.
- Never logs the email address, the code or the name.
"""
import hashlib
import hmac
import html
import json
import logging
import secrets
from typing import Optional

import httpx

from app.cache.redis import redis_cache
from app.core.config import settings

logger = logging.getLogger("roundmate.auth_email")

RESEND_URL = "https://api.resend.com/emails"
CODE_TTL_SECONDS = 600
MAX_TRIES = 5
PURPOSES = ("verify", "reset")


class EmailUnavailable(Exception):
    """Resend isn't configured or refused the email."""


class TooManyCodes(Exception):
    """This email asked for codes too often."""


def _email_key(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


def _digest(purpose: str, email: str, code: str) -> str:
    secret = (settings.JWT_SECRET or "roundmate-email-code").encode()
    return hmac.new(secret, f"{purpose}:{email.strip().lower()}:{code}".encode(), hashlib.sha256).hexdigest()


def _keys(purpose: str, email: str):
    k = _email_key(email)
    return f"rm:emailcode:{purpose}:{k}", f"rm:emailcode:{purpose}:{k}:tries"


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


async def _check_send_limits(purpose: str, email: str) -> None:
    k = _email_key(email)
    if await redis_cache.incr_window(f"rm:emailcode:{purpose}:{k}:min", 60) > 1:
        raise TooManyCodes()
    if await redis_cache.incr_window(f"rm:emailcode:{purpose}:{k}:hour", 3600) > 5:
        raise TooManyCodes()


async def store_code(purpose: str, email: str, uid: str, code: str) -> None:
    key, tries = _keys(purpose, email)
    await redis_cache._set(key, json.dumps({"h": _digest(purpose, email, code), "uid": uid}), ttl=CODE_TTL_SECONDS)
    await redis_cache._del(tries)


async def check_code(purpose: str, email: str, code: str) -> Optional[str]:
    """The Firebase uid the code was issued for, if the code is right (and then it is used up); else None."""
    code = (code or "").strip()
    key, tries = _keys(purpose, email)
    raw = await redis_cache._get(key)
    if not raw or len(code) != 6 or not code.isdigit():
        return None
    try:
        saved = json.loads(raw)
    except ValueError:
        return None
    if not hmac.compare_digest(str(saved.get("h", "")), _digest(purpose, email, code)):
        if await redis_cache.incr_window(tries, CODE_TTL_SECONDS) >= MAX_TRIES:
            await redis_cache._del(key)
        return None
    if await redis_cache.getdel(key) is None:      # someone else used it a moment ago
        return None
    await redis_cache._del(tries)
    return str(saved.get("uid") or "")


def build_email(purpose: str, code: str, name: str = "") -> dict:
    greeting = f"Hi {name}," if name else "Hi,"
    if purpose == "verify":
        subject = f"{code} is your RoundMate AI confirmation code"
        lead = "Enter this code on RoundMate AI to confirm your email and finish creating your account:"
        tail = "If you didn't create a RoundMate AI account, you can ignore this email."
    else:
        subject = f"{code} is your RoundMate AI password reset code"
        lead = "Enter this code on RoundMate AI to choose a new password:"
        tail = "If you didn't ask to reset your password, you can ignore this email; your password stays the same."
    text = (f"{greeting}\n\n{lead}\n\n    {code}\n\nThe code works for 10 minutes and only once.\n\n{tail}\n\n"
            "RoundMate AI")
    e = html.escape
    body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;margin:0 auto;color:#0f172a">'
        '<h2 style="color:#0d9488;margin:0 0 16px">RoundMate AI</h2>'
        f'<p>{e(greeting)}</p><p>{e(lead)}</p>'
        f'<p style="font-size:32px;font-weight:700;letter-spacing:8px;background:#f1f5f9;border-radius:8px;'
        f'padding:16px;text-align:center;margin:20px 0">{code}</p>'
        '<p style="color:#64748b;font-size:13px">The code works for 10 minutes and only once.</p>'
        f'<p style="color:#64748b;font-size:13px">{e(tail)}</p></div>'
    )
    return {"subject": subject, "html": body, "text": text}


async def send_code(purpose: str, email: str, uid: str, name: str = "") -> None:
    """Make, store and email a code. Raises TooManyCodes or EmailUnavailable."""
    assert purpose in PURPOSES
    key = (settings.RESEND_API_KEY or "").strip()
    if not key:
        raise EmailUnavailable("RESEND_API_KEY is not set")
    await _check_send_limits(purpose, email)
    code = new_code()
    payload = {"from": settings.AUTH_EMAIL_FROM, "to": [email], **build_email(purpose, code, name)}
    if settings.RECEIPT_REPLY_TO:
        payload["reply_to"] = settings.RECEIPT_REPLY_TO
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(RESEND_URL, json=payload, headers={"Authorization": f"Bearer {key}"})
    except Exception as e:
        logger.warning(f"[AuthEmail] send failed ({type(e).__name__}) purpose={purpose}")
        raise EmailUnavailable("send failed")
    if not 200 <= r.status_code < 300:
        logger.warning(f"[AuthEmail] Resend refused status={r.status_code} purpose={purpose}")
        raise EmailUnavailable("Resend refused")
    await store_code(purpose, email, uid, code)     # only once the email is on its way
    logger.info(f"[AuthEmail] code sent purpose={purpose}")
