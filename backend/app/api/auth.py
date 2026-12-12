from datetime import datetime
from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel
from typing import Optional
import hmac
import json
import uuid
import logging
import time

from app.db.database import get_db
from app.db.repositories import UserRepository
from app.cache.redis import redis_cache
from app.core.config import settings
from app.core.session_tokens import (
    assign_session_token, expiry_reason, hash_session_token, idle_timeout, session_expired, stored_matches,
    touch_session, upgrade_legacy,
)
from app.core.deps import get_current_user, get_current_user_optional, _is_admin_email
from app.core.security import decode_token_claims, revoke_token_jti

router = APIRouter()
logger = logging.getLogger("roundmate.auth")


def _bearer_token(authorization: Optional[str]) -> Optional[str]:
    """Raw credential from an Authorization header ("Bearer x" or bare "x"), else None."""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    if len(parts) == 1:
        return parts[0]
    return None

class GoogleAuthRequest(BaseModel):
    firebase_uid: str
    email: str
    name: Optional[str] = None
    access_token: Optional[str] = None
    is_mock: Optional[bool] = False
    login_token: Optional[str] = None
    device_type: Optional[str] = None
    force: Optional[bool] = False

class GoogleAuthResponse(BaseModel):
    id: uuid.UUID
    email: str
    name: Optional[str]
    created_at: str

    class Config:
        from_attributes = True

@router.post("/auth/google")
async def google_auth(
    payload: GoogleAuthRequest,
    db: AsyncSession = Depends(get_db)
):
    user_repo = UserRepository(db)
    
    # Require access token and verify with Google API (Critical security enforcement)
    if not payload.access_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google access token is required."
        )

    try:
        import httpx
        async with httpx.AsyncClient() as client:
            res = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                params={"access_token": payload.access_token}
            )
            if res.status_code == 200:
                info = res.json()
                verified_sub = info.get("sub")
                verified_email = info.get("email")
                if not verified_sub or not verified_email:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Google token did not contain valid identity info."
                    )
                if str(info.get("email_verified", "")).lower() not in ("true", "1"):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Google account email is not verified."
                    )
                # Audience check: the access token must have been issued to one of OUR OAuth clients,
                # otherwise a token minted for any other Google app could sign in here.
                allowed_client_ids = settings.google_allowed_client_ids()
                if allowed_client_ids:
                    ti = await client.get(
                        "https://oauth2.googleapis.com/tokeninfo",
                        params={"access_token": payload.access_token},
                    )
                    ti_data = ti.json() if ti.status_code == 200 else {}
                    token_aud = {ti_data.get("aud"), ti_data.get("azp")} - {None, ""}
                    if ti.status_code != 200 or ti_data.get("sub") != verified_sub or not (token_aud & allowed_client_ids):
                        logger.warning("Google token rejected: audience not in GOOGLE_ALLOWED_CLIENT_IDS")
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Google token was not issued for this application."
                        )
                elif (settings.ENVIRONMENT or "local").lower() in ("production", "staging"):
                    logger.warning("GOOGLE_ALLOWED_CLIENT_IDS is unset: Google token audience is NOT being verified.")
                # Securely enforce values directly from Google's verified response
                payload.firebase_uid = verified_sub
                payload.email = verified_email
                if info.get("name"):
                    payload.name = info.get("name")
            else:
                logger.error(f"Google token verification failed: status={res.status_code}")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired Google Access Token"
                )
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        logger.error(f"Error validating Google token: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google authentication verification failed."
        )
            
    # Generate a deterministic UUID from the Firebase UID
    user_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{payload.firebase_uid}")
    
    logger.info(f"Authenticating user {payload.email} with Firebase UID {payload.firebase_uid} -> Mapped UUID {user_id}")
    
    # Check if user exists
    user = await user_repo.get_by_id(user_id)
    if not user:
        # Check by email as fallback
        user_by_email = await user_repo.get_by_email(payload.email)
        if user_by_email:
            user = user_by_email
            logger.info(f"User found by email {payload.email}, but ID does not match. Linking to ID: {user.id}")
        else:
            # Create user
            logger.info(f"User {payload.email} not found. Creating new user record in DB with ID: {user_id}")
            user = await user_repo.create(
                id=user_id,
                email=payload.email,
                password_hash="firebase_authenticated",
                name=payload.name
            )
            # Commit handled by the async session dependency or save manually
            await db.commit()
    
    from app.cache.keys import K
    user_key = K.active_login(user.id)
    device_key = K.active_device(user.id)
    
    if payload.login_token:
        # Explicit login: assign new token and overwrite active session
        login_token = payload.login_token
        assign_session_token(user, login_token)
        user.active_device_type = payload.device_type or "Desktop / Laptop"
        user.last_active_at = datetime.utcnow()
        await db.commit()
        await redis_cache.set_cached_item(user_key, hash_session_token(login_token), expire_seconds=86400)
        if payload.device_type:
            await redis_cache.set_cached_item(device_key, payload.device_type, expire_seconds=86400)
        logger.info(f"[LOGIN] Active session claimed for user_id={user.id} device={user.active_device_type}")
    else:
        # App reload / sync: the stored token is only a hash, so it cannot be returned. Keep the active
        # session untouched; issue a new token only when the user has none (or it expired).
        login_token = ""
        if not user.active_session_token or session_expired(user):
            login_token = str(uuid.uuid4())
            assign_session_token(user, login_token)
            user.last_active_at = datetime.utcnow()
            await db.commit()
            await redis_cache.set_cached_item(user_key, hash_session_token(login_token), expire_seconds=86400)
        logger.info(f"[SYNC] Returning existing session token for user_id={user.id}")
    
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "created_at": user.created_at.isoformat(),
        "login_token": login_token
    }


class CheckExistingSessionRequest(BaseModel):
    firebase_uid: str
    email: Optional[str] = None
    current_token: Optional[str] = None
    device_type: Optional[str] = None

@router.post("/auth/check-existing-session")
async def check_existing_session(
    payload: CheckExistingSessionRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Checks if a user already has an active session on another device before completing sign-in.
    Does not issue or alter any active tokens.
    """
    user_repo = UserRepository(db)
    user_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{payload.firebase_uid}")
    # Look up by the Google subject only. No email fallback, so the endpoint can't be used to probe
    # arbitrary email addresses.
    user = await user_repo.get_by_id(user_id)

    if not user:
        return {
            "has_conflict": False,
            "user_id": str(user_id)
        }
    
    existing_token = user.active_session_token
    if existing_token and session_expired(user):
        # Signed out by expiry or inactivity: nothing is live on the other device any more.
        return {
            "has_conflict": False,
            "user_id": str(user.id)
        }
    if not existing_token:
        from app.cache.keys import K
        existing_token = await redis_cache.get_cached_item(K.active_login(user.id))
    
    if not existing_token:
        return {
            "has_conflict": False,
            "user_id": str(user.id)
        }
    
    # If the request originates from the same device / current token, it's not a conflict
    if payload.current_token and stored_matches(existing_token, payload.current_token):
        return {
            "has_conflict": False,
            "user_id": str(user.id)
        }
        
    return {
        "has_conflict": True,
        "user_id": str(user.id),
        "existing_device": user.active_device_type or "Another Device",
    }


class LogoutRequest(BaseModel):
    user_id: Optional[str] = None
    firebase_uid: Optional[str] = None
    email: Optional[str] = None
    login_token: Optional[str] = None


async def _clear_active_session(user, db: AsyncSession) -> None:
    user.active_session_token = None
    user.active_session_expires_at = None
    await db.commit()
    from app.cache.keys import K
    for _k in [K.active_login(user.id), K.active_device(user.id), *K.legacy_user_keys(user.id)]:
        await redis_cache.delete_cached_item(_k)


async def _find_user_by_identifiers(user_repo: UserRepository, user_id=None, firebase_uid=None, email=None):
    user = None
    if user_id:
        try:
            user = await user_repo.get_by_id(uuid.UUID(user_id))
        except Exception:
            pass
    if not user and firebase_uid:
        try:
            user = await user_repo.get_by_id(uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{firebase_uid}"))
        except Exception:
            pass
    if not user and email:
        user = await user_repo.get_by_email(email)
    return user


@router.post("/auth/logout")
async def logout(
    payload: LogoutRequest,
    authorization: Optional[str] = Header(None),
    current_user=Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db)
):
    """
    Logs the caller out. The caller must prove the session: either a valid Authorization credential,
    or the user's current login_token in the body (web app logout). Identifiers alone (email, uid)
    are never enough, so nobody can log out another user.
    """
    raw_token = _bearer_token(authorization)
    if raw_token:
        claims = decode_token_claims(raw_token)
        if claims and claims.get("jti"):
            await revoke_token_jti(claims["jti"])

    user = current_user
    if user is None and payload.login_token:
        candidate = await _find_user_by_identifiers(
            UserRepository(db), payload.user_id, payload.firebase_uid, payload.email
        )
        # Proving the token is enough to clear it, even after it expired or idled out (the client's
        # idle logout races the server's own idle limit); it can only end the caller's own session.
        if candidate is not None and stored_matches(candidate.active_session_token, payload.login_token):
            user = candidate

    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required to log out.")

    await _clear_active_session(user, db)
    logger.info(f"User {user.id} logged out; active session revoked.")
    return {"success": True, "message": "Logged out successfully"}


class ForceLogoutRequest(BaseModel):
    user_id: Optional[str] = None
    firebase_uid: Optional[str] = None
    email: Optional[str] = None

@router.post("/auth/force-logout")
async def force_logout(
    payload: ForceLogoutRequest,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Invalidates the authenticated caller's own active session token. Body identifiers are ignored
    (kept only so existing clients don't get a validation error).
    """
    await _clear_active_session(current_user, db)
    logger.info(f"Force-logout executed for user {current_user.id}; active session revoked.")
    return {"success": True, "message": "Previous session invalidated"}


class CheckSessionRequest(BaseModel):
    user_id: Optional[str] = None
    email: Optional[str] = None
    firebase_uid: Optional[str] = None
    login_token: Optional[str] = None

@router.post("/auth/check-session")
async def check_session(
    payload: CheckSessionRequest,
    db: AsyncSession = Depends(get_db)
):
    user_repo = UserRepository(db)
    user = None
    if payload.user_id:
        try:
            user = await user_repo.get_by_id(uuid.UUID(payload.user_id))
        except Exception:
            pass
    if not user and payload.firebase_uid:
        try:
            uid = uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{payload.firebase_uid}")
            user = await user_repo.get_by_id(uid)
        except Exception:
            pass
    if not user and payload.email:
        user = await user_repo.get_by_email(payload.email)
        
    if not user:
        return {"valid": True, "has_session": False}

    # Admins (settings.INITIAL_ADMIN_EMAILS) may stay signed in on several devices, but only after
    # the user record is resolved. A bare email in the request body no longer short-circuits to valid.
    if _is_admin_email(user.email or "") and payload.login_token:
        return {"valid": True, "has_session": True}

    if user.active_session_token and session_expired(user):
        # Idle (SESSION_IDLE_TIMEOUT_MINUTES) or past its expiry. `reason` lets current clients say why;
        # older clients only read `valid` and sign out as before.
        # The reason is told only to the holder of that token, not to anyone who knows the user's id.
        if payload.login_token and stored_matches(user.active_session_token, payload.login_token):
            reason = expiry_reason(user) or "expired"
        else:
            reason = "logged_out"
        message = {
            "idle_timeout": "You were signed out after inactivity",
            "expired": "Session has expired",
        }.get(reason, "Session has been logged out")
        return {"valid": False, "has_session": False, "reason": reason, "message": message}
    if not user.active_session_token:
        # User has no active token (e.g. logged out from web), reject client session
        return {"valid": False, "has_session": False, "reason": "logged_out", "message": "Session has been logged out"}

    # This endpoint is a passive poll (the desktop calls it every 30 s), so it does not count as
    # activity for the idle limit; only authenticated API calls and live-session sockets do.
    is_valid = not payload.login_token or stored_matches(user.active_session_token, payload.login_token)
    if is_valid:
        user.last_active_at = datetime.utcnow()
        if payload.login_token:
            upgrade_legacy(user, payload.login_token)
            touch_session(user)
        await db.commit()

    return {
        "valid": is_valid,
        "has_session": True,
        "active_device": user.active_device_type or "Another Device",
        "device": user.active_device_type or "Another Device"
    }


@router.post("/auth/activity")
async def report_activity(current_user=Depends(get_current_user)):
    """Activity heartbeat. The web and desktop clients call it (at most once a minute) while the user is
    active or a live session is running. Authenticating the request is what slides the idle window
    (deps.get_current_user_optional), so the body is empty and identity comes only from the token.
    An idle-expired token gets 401 here like on every other endpoint."""
    limit = idle_timeout()
    return {
        "ok": True,
        "idle_timeout_seconds": int(limit.total_seconds()) if limit else None,
    }


from fastapi.responses import HTMLResponse

@router.get("/auth/sync", response_class=HTMLResponse)
async def sync_page(port: int = 48999):
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Stealth AI - Sync Account</title>
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <style>
            body {
                background: #09090e;
                color: #fff;
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                display: flex;
                align-items: center;
                justify-content: center;
                height: 100vh;
                margin: 0;
                overflow: hidden;
            }
            .card {
                background: rgba(15, 15, 22, 0.96);
                backdrop-filter: blur(12px);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 16px;
                padding: 40px;
                text-align: center;
                max-width: 400px;
                box-shadow: 0 20px 50px rgba(0, 0, 0, 0.5), inset 0 1px 1px rgba(255, 255, 255, 0.05);
                position: relative;
            }
            .logo {
                width: 48px;
                height: 48px;
                background: linear-gradient(135deg, #a78bfa, #7c3aed);
                border-radius: 12px;
                display: inline-flex;
                align-items: center;
                justify-content: center;
                margin-bottom: 20px;
                box-shadow: 0 8px 24px rgba(124, 58, 237, 0.4);
            }
            h1 { font-size: 20px; font-weight: 700; margin: 0 0 10px 0; color: #fff; }
            p { font-size: 13.5px; color: #9ca3af; line-height: 1.6; margin: 0 0 30px 0; }
            .btn {
                background: linear-gradient(135deg, #8b5cf6, #6d28d9);
                border: none;
                color: #fff;
                padding: 12px 28px;
                border-radius: 8px;
                font-size: 14px;
                font-weight: 600;
                cursor: pointer;
                box-shadow: 0 4px 15px rgba(139, 92, 246, 0.4);
                transition: all 0.2s ease;
                outline: none;
                width: 100%;
                box-sizing: border-box;
            }
            .btn:hover {
                transform: translateY(-1px);
                box-shadow: 0 6px 20px rgba(139, 92, 246, 0.5);
            }
            .btn:active {
                transform: translateY(1px);
            }
        </style>
    </head>
    <body>
        <div class="card">
            <div class="logo">
                <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.5">
                    <path d="M23 12a11 11 0 1 1-2.07-6.56L23 8"></path>
                    <path d="M17 8h6V2"></path>
                </svg>
            </div>
            <h1>Link Desktop Application</h1>
            <p>Would you like to sync the Stealth Desktop application with your web account session?</p>
            <button class="btn" onclick="syncApp()">Authorize Desktop App</button>
        </div>
        <script>
            function syncApp() {
                const port = """ + str(port) + """;
                // Standard default user details for auth mock
                const email = 'premium@stealth.ai';
                const token = 'mock-secure-token-12345';
                
                fetch(`http://127.0.0.1:${port}/auth-callback?email=${email}&token=${token}`)
                    .then(res => res.json())
                    .then(data => {
                        if (data.success) {
                            document.querySelector('.card').innerHTML = `
                                <div class="logo" style="background: linear-gradient(135deg, #10b981, #059669); box-shadow: 0 8px 24px rgba(16, 185, 129, 0.4);">
                                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="3">
                                        <polyline points="20 6 9 17 4 12"></polyline>
                                    </svg>
                                </div>
                                <h1>Successfully Synced!</h1>
                                <p style="margin-bottom: 0;">You can now close this browser window and return to the Stealth Desktop Application.</p>
                            `;
                        }
                    })
                    .catch(err => {
                        alert('Error: Could not link app. Please make sure the Stealth desktop application is running on your machine.');
                    });
            }
        </script>
    </body>
    </html>
    """
    return html_content


# ── Desktop Cloud Sync Relay Endpoints ─────────────────────────────────────────
# The web Sync page (signed in) hands its session to the desktop app, which polls with a one-time
# code it generated. Security rules:
#   * POST requires the caller to be authenticated, and the relayed token must be the caller's own
#     credential. Identity fields are taken from the verified user, never from the body.
#   * GET is by code only (never by email) and is single-use: the record is deleted atomically on read.
#   * Records live in the shared cache (Valkey) with a 10-minute TTL, so every worker sees them.
import hashlib as _hashlib
import re as _re

_SYNC_CODE_RE = _re.compile(r"^[a-z0-9_-]{16,128}$")
_SYNC_TTL_SECONDS = 600


def _sync_key(code: str) -> str:
    return "rm:auth_sync:" + _hashlib.sha256(code.encode("utf-8")).hexdigest()


def _normalize_sync_code(code: Optional[str]) -> Optional[str]:
    c = (code or "").strip().lower()
    return c if _SYNC_CODE_RE.match(c) else None


class SyncSessionPayload(BaseModel):
    code: Optional[str] = None
    email: Optional[str] = None
    token: str
    user_id: Optional[str] = None
    is_pro: Optional[bool] = False
    tokens: Optional[dict] = None
    tokens_balance: Optional[float] = None
    subscription: Optional[dict] = None
    plan_title: Optional[str] = None
    expires_at: Optional[str] = None


@router.post("/auth/sync-session")
async def post_sync_session(
    payload: SyncSessionPayload,
    authorization: Optional[str] = Header(None),
    current_user=Depends(get_current_user),
):
    code = _normalize_sync_code(payload.code)
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A valid one-time sync code is required.")
    presented = _bearer_token(authorization)
    if not presented or not hmac.compare_digest(presented, payload.token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sync token must be your own current credential.")
    data = payload.model_dump()
    data.update({
        "code": code,
        "email": current_user.email,
        "user_id": str(current_user.id),
        "timestamp": time.time(),
    })
    await redis_cache.set_cached_item(_sync_key(code), json.dumps(data), expire_seconds=_SYNC_TTL_SECONDS)
    logger.info(f"Desktop sync session stored for user_id={current_user.id}")
    return {"success": True, "code": code}


@router.get("/auth/sync-session")
async def get_sync_session(code: Optional[str] = None):
    norm = _normalize_sync_code(code)
    if not norm:
        return {"success": False, "waiting": True}
    raw = await redis_cache.getdel(_sync_key(norm))
    if not raw:
        return {"success": False, "waiting": True}
    try:
        session_data = json.loads(raw)
    except Exception:
        return {"success": False, "waiting": True}
    if time.time() - float(session_data.get("timestamp", 0)) > _SYNC_TTL_SECONDS:
        return {"success": False, "expired": True}
    return {"success": True, **session_data}


# ─────────────────────────────────────────────────────────────────────────────
# Backend-driven Google OAuth (full-tab redirect, no Firebase popup needed)
# Flow: Frontend → GET /api/auth/google/login
#       → Google accounts.google.com (current tab, full screen)
#       → GET /api/auth/google/callback?code=…
#       → Verify with Google API → redirect to frontend with user payload
# ─────────────────────────────────────────────────────────────────────────────

import hashlib
import urllib.parse
from fastapi.responses import RedirectResponse

# Typed config only (LLD #4): no ad-hoc .env scanning here.
GOOGLE_CLIENT_ID     = settings.GOOGLE_CLIENT_ID
GOOGLE_CLIENT_SECRET = settings.GOOGLE_CLIENT_SECRET
BACKEND_OAUTH_CALLBACK = settings.GOOGLE_OAUTH_REDIRECT_URI
FRONTEND_BASE = settings.FRONTEND_URL


def _signing_key() -> bytes:
    """Key for the short-lived signed login handoff. Never a hard-coded fallback (LLD #6):
    local/test get a dev secret from Settings; production refuses to sign without JWT_SECRET."""
    if not settings.JWT_SECRET:
        raise HTTPException(status_code=503, detail="Sign-in is not configured on this server.")
    return settings.JWT_SECRET.encode()

# Frontends allowed to receive the signed login token. Exact origin match only;
# add more (comma-separated) with the OAUTH_ALLOWED_ORIGINS env var.
_OAUTH_ALLOWED_ORIGINS = {
    "https://roundmateai.com",
    "https://www.roundmateai.com",
    "http://localhost:5173",
    "http://localhost:4173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    FRONTEND_BASE.rstrip("/"),
} | {o.strip().rstrip("/") for o in settings.OAUTH_ALLOWED_ORIGINS.split(",") if o.strip()}


def _safe_redirect_path(path) -> str:
    """Only same-site absolute paths ("/x"), never "//host", backslashes or control chars."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return "/"
    if chr(92) in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return "/"
    return path


def _sign_payload(payload: dict) -> str:
    """Encode payload as base64url JSON + HMAC signature."""
    import base64
    body = json.dumps(payload, separators=(",", ":"))
    body_b64 = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    sig = hmac.new(_signing_key(), body_b64.encode(), hashlib.sha256).hexdigest()
    return f"{body_b64}.{sig}"

def _verify_token(token: str) -> dict | None:
    """Verify and decode a signed token. Returns payload or None."""
    import base64
    try:
        body_b64, sig = token.rsplit(".", 1)
        expected = hmac.new(_signing_key(), body_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padding = 4 - len(body_b64) % 4
        body = base64.urlsafe_b64decode(body_b64 + "=" * padding)
        return json.loads(body)
    except Exception:
        return None


@router.get("/auth/google/login")
async def google_oauth_login(
    redirect_after: str = "/",
    frontend_origin: str = "",
):
    """
    Initiates Google OAuth full-tab redirect.
    Frontend navigates the current tab to this endpoint, which immediately
    redirects to Google's account chooser — no popup involved.

    frontend_origin: the caller's domain (e.g. http://localhost:5173 or
    https://roundmateai.com) so the callback knows where to send the user back.
    """
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=501,
            detail="GOOGLE_CLIENT_ID not configured. Add it to backend .env"
        )

    # Encode both redirect path and frontend origin in state (re-validated in the callback)
    origin = (frontend_origin or "").rstrip("/")
    if origin not in _OAUTH_ALLOWED_ORIGINS:
        origin = FRONTEND_BASE.rstrip("/")
    state_data = json.dumps({"path": _safe_redirect_path(redirect_after), "origin": origin})
    state_encoded = urllib.parse.quote(state_data)

    params = {
        "client_id":     GOOGLE_CLIENT_ID,
        "redirect_uri":  BACKEND_OAUTH_CALLBACK,
        "response_type": "code",
        "scope":         "openid email profile",
        "access_type":   "online",
        "prompt":        "select_account",
        "state":         state_encoded,
    }
    google_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    return RedirectResponse(url=google_url, status_code=302)


@router.get("/auth/google/callback")
async def google_oauth_callback(
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Google redirects here after user authenticates.
    Exchanges the code for user info, upserts the user in DB,
    then redirects the browser back to the frontend with a signed token.
    """
    # Decode state: may be JSON {path, origin} or plain path string (legacy)
    frontend_url = FRONTEND_BASE.rstrip("/")
    redirect_path = "/"
    try:
        state_str = urllib.parse.unquote(state or "{}")
        state_data = json.loads(state_str)
        redirect_path = _safe_redirect_path(state_data.get("path", "/"))
        origin = str(state_data.get("origin", "")).rstrip("/")
        # Exact-match allow-list: prefix checks would accept e.g. http://localhost.attacker.com
        if origin in _OAUTH_ALLOWED_ORIGINS:
            frontend_url = origin
        else:
            frontend_url = FRONTEND_BASE

        # Validate redirect_path: strictly require starting with single '/' and no open-redirect characters
        if not redirect_path.startswith("/") or redirect_path.startswith("//") or "@" in redirect_path or "\\" in redirect_path:
            redirect_path = "/"
    except Exception:
        redirect_path = _safe_redirect_path(urllib.parse.unquote(state or "/"))

    if error or not code:
        return RedirectResponse(
            url=f"{frontend_url}/?auth_error={error or 'cancelled'}",
            status_code=302,
        )

    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return RedirectResponse(
            url=f"{frontend_url}/?auth_error=server_not_configured",
            status_code=302,
        )

    try:
        import httpx

        # 1. Exchange authorization code for access token
        async with httpx.AsyncClient() as client:
            token_res = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code":          code,
                    "client_id":     GOOGLE_CLIENT_ID,
                    "client_secret": GOOGLE_CLIENT_SECRET,
                    "redirect_uri":  BACKEND_OAUTH_CALLBACK,
                    "grant_type":    "authorization_code",
                },
            )
            if token_res.status_code != 200:
                logger.error(f"Token exchange failed: {token_res.text}")
                return RedirectResponse(url=f"{frontend_url}/?auth_error=token_exchange_failed")

            token_data   = token_res.json()
            access_token = token_data.get("access_token")

            # 2. Fetch user info from Google
            userinfo_res = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                params={"access_token": access_token},
            )
            if userinfo_res.status_code != 200:
                return RedirectResponse(url=f"{frontend_url}/?auth_error=userinfo_failed")

            info = userinfo_res.json()

        email        = info.get("email", "")
        name         = info.get("name", "")
        firebase_uid = info.get("sub", "")   # Google's unique user ID
        photo_url    = info.get("picture", "")

        if not email or not firebase_uid:
            return RedirectResponse(url=f"{frontend_url}/?auth_error=missing_user_info")

        # 3. Upsert user in database
        user_repo = UserRepository(db)
        session_id = str(uuid.uuid4())
        device_type = "web"

        try:
            # Same identity mapping as POST /auth/google: deterministic UUID from the Google sub,
            # falling back to an existing account with the same email.
            mapped_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"firebase:{firebase_uid}")
            db_user = await user_repo.get_by_id(mapped_id) or await user_repo.get_by_email(email)
            if not db_user:
                db_user = await user_repo.create(
                    id=mapped_id,
                    email=email,
                    password_hash="firebase_authenticated",
                    name=name,
                )
            elif name and not db_user.name:
                db_user.name = name
            assign_session_token(db_user, session_id)
            db_user.active_device_type = device_type
            db_user.last_active_at = datetime.utcnow()
            await db.commit()
            db_id = str(db_user.id)
        except Exception as e:
            await db.rollback()
            logger.exception(f"DB upsert failed in OAuth callback: {e}")
            return RedirectResponse(url=f"{frontend_url}/?auth_error=server_error")

        # 4. Build signed token and redirect back to the originating frontend
        payload = {
            "uid":         firebase_uid,
            "id":          db_id,
            "email":       email,
            "displayName": name,
            "name":        name,
            "photoURL":    photo_url,
            "loginToken":  session_id,
            "exp":         int(time.time()) + 300,
        }
        signed = _sign_payload(payload)

        sep = "&" if "?" in redirect_path else "?"
        return RedirectResponse(
            url=f"{frontend_url}{redirect_path}{sep}roundmate_auth_token={signed}&sutra_auth_token={signed}",
            status_code=302,
        )

    except Exception as e:
        logger.exception(f"OAuth callback error: {e}")
        return RedirectResponse(url=f"{frontend_url}/?auth_error=server_error")


@router.get("/auth/google/verify-token")
async def verify_oauth_token(token: str):
    """
    Frontend calls this to verify a roundmate_auth_token received in the URL.
    Returns the user payload if valid, 401 if not.
    """
    payload = _verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="Token expired")
    return payload
