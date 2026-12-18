"""Admin calls to Firebase Authentication (Identity Toolkit REST API), signed in as the project's service account.

Used after a person proves they own an email by typing the code we sent (services/auth_email.py):
- mark_email_verified(uid): Firebase then issues ID tokens with email_verified = true, which POST /auth/firebase requires.
- set_password(uid, password): the "Forgot password" code flow.
- lookup_by_email(email): find the Firebase account for a reset.

The service-account key is FIREBASE_SERVICE_ACCOUNT_JSON (a Render secret, the JSON text of a key from Firebase console
→ Project settings → Service accounts). Without it these raise AdminUnavailable and the endpoints answer 503.
google-auth (already a dependency) mints the access token; no firebase-admin package.

Never logs the email, password or token.
"""
import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger("roundmate.firebase_admin")

_SCOPES = ["https://www.googleapis.com/auth/identitytoolkit", "https://www.googleapis.com/auth/cloud-platform"]
_BASE = "https://identitytoolkit.googleapis.com/v1/projects/{project}/accounts:{op}"
_creds: Any = None
_lock = asyncio.Lock()


class AdminUnavailable(Exception):
    """No service account configured, or Google refused the call."""


def _load_credentials() -> Any:
    raw = (settings.FIREBASE_SERVICE_ACCOUNT_JSON or "").strip()
    if not raw:
        raise AdminUnavailable("FIREBASE_SERVICE_ACCOUNT_JSON is not set")
    from google.oauth2 import service_account
    try:
        info = json.loads(raw)
    except ValueError:
        raise AdminUnavailable("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON")
    return service_account.Credentials.from_service_account_info(info, scopes=_SCOPES)


def _refresh_sync(creds: Any) -> None:
    from google.auth.transport import requests as ga_requests
    creds.refresh(ga_requests.Request())


async def _access_token() -> str:
    global _creds
    async with _lock:
        if _creds is None:
            _creds = _load_credentials()
        expiry = getattr(_creds, "expiry", None)
        stale = not _creds.token or (expiry is not None and expiry.timestamp() - time.time() < 120)
        if stale:
            try:
                await asyncio.to_thread(_refresh_sync, _creds)
            except Exception as e:
                logger.warning(f"[FirebaseAdmin] token refresh failed ({type(e).__name__})")
                raise AdminUnavailable("could not get a Google access token")
        return str(_creds.token)


async def _call(op: str, body: Dict[str, Any]) -> Dict[str, Any]:
    project = (settings.FIREBASE_PROJECT_ID or "").strip()
    if not project:
        raise AdminUnavailable("FIREBASE_PROJECT_ID is not set")
    token = await _access_token()
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(_BASE.format(project=project, op=op), json=body,
                              headers={"Authorization": f"Bearer {token}"})
    if r.status_code >= 300:
        try:
            msg = str(r.json().get("error", {}).get("message", ""))[:80]
        except Exception:
            msg = ""
        logger.warning(f"[FirebaseAdmin] {op} refused status={r.status_code} reason={msg}")
        raise AdminUnavailable(f"{op} refused")
    return r.json() if r.content else {}


async def lookup_by_email(email: str) -> Optional[Dict[str, Any]]:
    """The Firebase account for this email, or None."""
    data = await _call("lookup", {"email": [email]})
    users = data.get("users") or []
    return users[0] if users else None


async def mark_email_verified(uid: str) -> None:
    await _call("update", {"localId": uid, "emailVerified": True})


async def set_password(uid: str, password: str) -> None:
    # The code proved they own the inbox, so the email counts as confirmed too.
    await _call("update", {"localId": uid, "password": password, "emailVerified": True})
