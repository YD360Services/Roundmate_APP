"""Second sign-in step for admins: a 6-digit code from an authenticator app (TOTP, RFC 6238).

Off unless ADMIN_TWO_STEP_REQUIRED=true, and it changes nothing for anybody while off. Admins can set up their
authenticator beforehand (that only needs ADMIN_TWO_STEP_KEY), so switching it on locks nobody out.

When on, being an admin is not enough to use admin powers: the sign-in in use must also have passed the code within
ADMIN_TWO_STEP_HOURS. The pass is tied to that one sign-in, so a stolen admin session is worth nothing by itself and
a new sign-in asks again. The secret is encrypted with its own key (not JWT_SECRET, so rotating that one doesn't
disable every authenticator); a code works once; wrong codes lock the step for an hour.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
from datetime import datetime, timedelta
from typing import Any, List, Optional
from urllib.parse import quote

from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AdminTwoStep, User

STEP_S = 30
DRIFT_STEPS = 1          # accept the code before and after, for a phone clock that is a little off
MAX_FAILURES = 10
LOCK_FOR = timedelta(hours=1)
RECOVERY_CODES = 8
MIN_KEY_CHARS = 32


class NotConfigured(Exception):
    """ADMIN_TWO_STEP_KEY is missing or too short."""


def required() -> bool:
    return bool(settings.ADMIN_TWO_STEP_REQUIRED)


def _fernet():
    from cryptography.fernet import Fernet
    key = (settings.ADMIN_TWO_STEP_KEY or "").strip()
    if len(key) < MIN_KEY_CHARS:
        raise NotConfigured()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"admin-two-step:" + key.encode("utf-8")).digest()))


def available() -> bool:
    """The key is in place, so admins can set up an authenticator."""
    try:
        return _fernet() is not None
    except NotConfigured:
        return False


def credential_hash(token: str) -> str:
    return hashlib.sha256(b"two-step:" + token.encode("utf-8")).hexdigest()


def remember_credential(user: Any, token: str) -> None:
    """Note on the request's user object which sign-in authenticated it (a hash; never stored with the user)."""
    user._credential_hash = credential_hash(token)


def totp(secret_b32: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    at = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _clean(code: str) -> str:
    return re.sub(r"[\s-]", "", code or "").upper()


def _recovery_hash(code: str) -> str:
    return hashlib.sha256(_clean(code).encode("utf-8")).hexdigest()


async def is_verified(db: AsyncSession, user: Optional[User]) -> bool:
    """True when this request may use admin powers as far as the second step goes."""
    if not required():
        return True
    credential = getattr(user, "_credential_hash", None)
    if user is None or not credential:
        return False
    row = await db.get(AdminTwoStep, user.id)
    return bool(row and row.enabled_at and row.verified_credential and row.verified_until
                and row.verified_until > datetime.utcnow()
                and hmac.compare_digest(row.verified_credential, credential))


async def start_setup(db: AsyncSession, user: User) -> dict:
    """A new secret for an account with no working authenticator. Raises PermissionError once one is set up."""
    box = _fernet()
    row = await db.get(AdminTwoStep, user.id)
    if row is not None and row.enabled_at is not None:
        raise PermissionError("already set up")
    secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    encrypted = box.encrypt(secret.encode("ascii")).decode("ascii")
    if row is None:
        db.add(AdminTwoStep(user_id=user.id, secret_encrypted=encrypted))
    else:
        row.secret_encrypted = encrypted
    await db.commit()
    label = quote(f"RoundMate Admin:{user.email}")
    return {"secret": secret, "otpauth_uri": f"otpauth://totp/{label}?secret={secret}&issuer=RoundMate%20Admin"}


async def check_code(db: AsyncSession, user: User, code: str, *, confirming: bool = False) -> Optional[List[str]]:
    """Accept a code for the current sign-in. Returns None when it is wrong, used or locked out; the new recovery
    codes when `confirming` finishes the setup; otherwise an empty list."""
    row = await db.get(AdminTwoStep, user.id, populate_existing=True)
    now = datetime.utcnow()
    if row is None or bool(row.enabled_at) is confirming or (row.locked_until and row.locked_until > now):
        return None
    given = _clean(code)
    changes: dict = {}
    if re.fullmatch(r"[0-9]{6}", given):
        secret = _fernet().decrypt(row.secret_encrypted.encode("ascii")).decode("ascii")
        current = int(time.time()) // STEP_S
        for step in range(current - DRIFT_STEPS, current + DRIFT_STEPS + 1):
            if step > row.last_step and hmac.compare_digest(totp(secret, step), given):
                changes["last_step"] = step
                break
    elif not confirming and given:
        unused = json.loads(row.recovery_json or "[]")
        if _recovery_hash(given) in unused:
            changes["recovery_json"] = json.dumps([h for h in unused if h != _recovery_hash(given)])

    if not changes:
        # Counted in SQL, so parallel guesses can't share one count.
        await db.execute(update(AdminTwoStep).where(AdminTwoStep.user_id == user.id)
                         .values(failed_count=AdminTwoStep.failed_count + 1))
        res = await db.execute(update(AdminTwoStep)
                               .where(AdminTwoStep.user_id == user.id, AdminTwoStep.failed_count >= MAX_FAILURES)
                               .values(failed_count=0, locked_until=now + LOCK_FOR))
        await db.commit()
        if getattr(res, "rowcount", 0):
            from app.core.alerts import send_alert
            send_alert(f"admin.two_step.locked.{user.id}",
                       f"SECURITY: {MAX_FAILURES} wrong two-step codes for admin id {user.id}; locked for an hour")
        return None

    codes: List[str] = []
    if confirming:
        raw = [base64.b32encode(secrets.token_bytes(10)).decode("ascii") for _ in range(RECOVERY_CODES)]
        codes = [f"{c[:4]}-{c[4:8]}-{c[8:12]}-{c[12:]}" for c in raw]
        changes.update(enabled_at=now, recovery_json=json.dumps([_recovery_hash(c) for c in codes]))
    changes.update(failed_count=0, locked_until=None, verified_credential=getattr(user, "_credential_hash", None),
                   verified_until=now + timedelta(hours=max(1, int(settings.ADMIN_TWO_STEP_HOURS or 12))))
    # Only if nobody used the same code in the meantime, and the lock hasn't come down since the read above.
    res = await db.execute(update(AdminTwoStep).where(
        AdminTwoStep.user_id == user.id, AdminTwoStep.last_step == row.last_step,
        AdminTwoStep.recovery_json == row.recovery_json,
        AdminTwoStep.secret_encrypted == row.secret_encrypted,
        or_(AdminTwoStep.locked_until.is_(None), AdminTwoStep.locked_until <= now)).values(**changes))
    await db.commit()
    return codes if getattr(res, "rowcount", 0) == 1 else None
