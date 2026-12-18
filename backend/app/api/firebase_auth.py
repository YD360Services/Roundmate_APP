"""Sign-in with Firebase Authentication: Google, GitHub, Microsoft and email + password all end here.

The web app signs the person in with Firebase (on our own domain), then posts the Firebase ID token to
POST /auth/firebase. We verify it (Google's signing keys, audience/issuer = our Firebase project), require a
confirmed email, find our user by that email (so every sign-in method for one email is one RoundMate account,
including accounts created by the earlier Google flow) or create one, start a fresh single-device session and
return the same single-use handoff token as the Google OAuth callback, which the app redeems through
/auth/google/verify-token.

Never logs the token, email or name."""
import asyncio
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limiter import rate_limit
from app.core.session_tokens import assign_session_token
from app.db.database import get_db
from app.db.models import User

router = APIRouter()
logger = logging.getLogger("roundmate.auth.firebase")

GOOGLE_ONLY = "firebase_authenticated"       # users.password_hash: the password (if any) lives in Firebase
MAX_TOKEN_LEN = 8192
_http_request: Any = None


class FirebaseSignInRequest(BaseModel):
    id_token: str
    device_type: Optional[str] = None


def _verify_sync(token: str, project_id: str) -> Dict[str, Any]:
    """google-auth checks the signature against Google's securetoken keys, expiry and audience; we add issuer."""
    global _http_request
    from google.auth.transport import requests as ga_requests
    from google.oauth2 import id_token as ga_id_token

    if _http_request is None:
        _http_request = ga_requests.Request()
    claims = ga_id_token.verify_firebase_token(token, _http_request, audience=project_id, clock_skew_in_seconds=10)
    if not isinstance(claims, dict) or claims.get("iss") != f"https://securetoken.google.com/{project_id}":
        raise ValueError("wrong issuer")
    if not claims.get("sub"):
        raise ValueError("no subject")
    return claims


async def verify_firebase_id_token(token: str) -> Dict[str, Any]:
    """Claims of a valid Firebase ID token for our project; raises HTTPException(401) otherwise."""
    project_id = (settings.FIREBASE_PROJECT_ID or "").strip()
    if not project_id:
        raise HTTPException(status_code=503, detail="Sign-in is not configured on this server.")
    if not token or len(token) > MAX_TOKEN_LEN:
        raise HTTPException(status_code=401, detail="Sign-in expired. Please sign in again.")
    try:
        return await asyncio.to_thread(_verify_sync, token, project_id)
    except Exception as exc:                       # bad signature, expired, wrong project, keys unreachable
        logger.info("[FirebaseAuth] token rejected (%s)", type(exc).__name__)
        raise HTTPException(status_code=401, detail="Sign-in expired. Please sign in again.")


@router.post("/auth/firebase", dependencies=[Depends(rate_limit(max_requests=30, window_seconds=60, key_prefix="auth-firebase"))])
async def firebase_sign_in(payload: FirebaseSignInRequest, db: AsyncSession = Depends(get_db)):
    from app.api.auth import _sign_payload          # the same signed, single-use handoff as Google OAuth

    claims = await verify_firebase_id_token(payload.id_token)
    email = str(claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Your account has no email address. Use another sign-in method.")
    # Only a confirmed email may open (or create) the account for that email; otherwise anyone could sign up
    # with someone else's address and land in their account.
    if claims.get("email_verified") is not True:
        raise HTTPException(status_code=403, detail="Confirm your email first: open the link we sent you.")

    name = str(claims.get("name") or "").strip()[:255] or None
    user = (await db.execute(select(User).where(func.lower(User.email) == email))).scalars().first()
    if not user:
        user = User(id=uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{claims['sub']}"), email=email,
                    password_hash=GOOGLE_ONLY, name=name or email.split("@")[0])
        db.add(user)
    elif name and not user.name:
        user.name = name
    session_id = str(uuid.uuid4())
    assign_session_token(user, session_id)
    user.active_device_type = (payload.device_type or "web")[:100]
    user.last_active_at = datetime.utcnow()
    await db.commit()
    provider = str((claims.get("firebase") or {}).get("sign_in_provider") or "unknown")[:40]
    logger.info("[FirebaseAuth] signed in user_id=%s provider=%s", user.id, provider)
    handoff = _sign_payload({
        "uid": str(user.id), "id": str(user.id), "email": user.email,
        "displayName": user.name, "name": user.name, "photoURL": claims.get("picture"),
        "loginToken": session_id, "exp": int(time.time()) + 300, "jti": uuid.uuid4().hex,
    })
    return {"handoff_token": handoff}
