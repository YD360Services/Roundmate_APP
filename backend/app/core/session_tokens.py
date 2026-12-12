"""
Per-login session tokens (`login-token` on the web app, `stealth_login_token` on desktop) — LLD #6.

The token is an opaque bearer credential, so it is stored only as a SHA-256 hash (prefixed
``sha256:``), never in plaintext, and it carries a sliding expiry. Rows written before this change
hold the plaintext token; they still match once and are upgraded to the hash on first use, so no
signed-in user is logged out by the deploy.

Besides that expiry (days), a token is signed out after SESSION_IDLE_TIMEOUT_MINUTES with no authenticated
activity (``active_session_last_seen_at``). Authenticated requests and open live-session WebSockets count
as activity; the passive ``/auth/check-session`` poll does not.
"""
import hashlib
import hmac
from datetime import datetime, timedelta
from typing import Any, Optional

from app.core.config import settings

_PREFIX = "sha256:"


def hash_session_token(token: str) -> str:
    return _PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_hashed(stored: Optional[str]) -> bool:
    return bool(stored) and str(stored).startswith(_PREFIX)


def lookup_values(presented: str) -> tuple:
    """Values a DB lookup may match: the hash, plus the plaintext for not-yet-upgraded legacy rows.
    A presented value that already looks like a hash is never matched as plaintext, so a leaked
    stored hash is not usable as a credential."""
    if not presented:
        return ()
    if presented.startswith(_PREFIX):
        return (hash_session_token(presented),)
    return (hash_session_token(presented), presented)


def stored_matches(stored: Optional[str], presented: Optional[str]) -> bool:
    """Constant-time comparison of a presented token with the stored value (hash, or legacy plaintext)."""
    if not stored or not presented:
        return False
    if is_hashed(stored):
        return hmac.compare_digest(stored, hash_session_token(presented))
    if presented.startswith(_PREFIX):
        return False
    return hmac.compare_digest(str(stored), presented)


def _ttl() -> timedelta:
    return timedelta(days=max(1, int(settings.SESSION_TOKEN_TTL_DAYS or 30)))


def assign_session_token(user: Any, token: str) -> None:
    """Make `token` the user's active session token (hashed) with a fresh expiry."""
    now = datetime.utcnow()
    user.active_session_token = hash_session_token(token)
    user.active_session_expires_at = now + _ttl()
    user.active_session_last_seen_at = now


def touch_session(user: Any) -> None:
    """Slide the expiry forward on use; upgrades nothing by itself."""
    user.active_session_expires_at = datetime.utcnow() + _ttl()


# How often an authenticated request writes last-seen. Activity inside this window is not written again,
# so a busy client costs one UPDATE a minute, not one per request.
ACTIVITY_WRITE_INTERVAL = timedelta(seconds=60)


def idle_timeout() -> Optional[timedelta]:
    """The server-side idle limit (SESSION_IDLE_TIMEOUT_MINUTES), or None when it is turned off."""
    minutes = int(settings.SESSION_IDLE_TIMEOUT_MINUTES or 0)
    return timedelta(minutes=minutes) if minutes > 0 else None


def session_idle_expired(user: Any, now: Optional[datetime] = None) -> bool:
    """True when the token has had no activity for longer than the idle limit (plus grace).
    NULL last-seen (rows from before migration 0015) is "not tracked yet", never expired, so the
    deploy logs nobody out; the next request starts tracking it."""
    limit = idle_timeout()
    seen = getattr(user, "active_session_last_seen_at", None)
    if limit is None or seen is None:
        return False
    grace = timedelta(seconds=max(0, int(settings.SESSION_IDLE_GRACE_SECONDS or 0)))
    return seen + limit + grace < (now or datetime.utcnow())


def session_expired(user: Any) -> bool:
    """The token is no longer usable: past its absolute (sliding, days) expiry or idle for too long."""
    exp = getattr(user, "active_session_expires_at", None)
    if exp is not None and exp < datetime.utcnow():
        return True
    return session_idle_expired(user)


def expiry_reason(user: Any) -> Optional[str]:
    """Why session_expired() is True: "idle_timeout", "expired", or None if the session is still live."""
    if session_idle_expired(user):
        return "idle_timeout"
    exp = getattr(user, "active_session_expires_at", None)
    if exp is not None and exp < datetime.utcnow():
        return "expired"
    return None


def mark_session_activity(user: Any, now: Optional[datetime] = None) -> bool:
    """Record authenticated activity on the session token (sliding idle window). Writes at most once per
    ACTIVITY_WRITE_INTERVAL. Returns True if the row changed and needs a commit. Call it only after the
    token was accepted: activity never revives an expired session."""
    now = now or datetime.utcnow()
    seen = getattr(user, "active_session_last_seen_at", None)
    if seen is not None and now - seen < ACTIVITY_WRITE_INTERVAL:
        return False
    user.active_session_last_seen_at = now
    return True


def upgrade_legacy(user: Any, presented: str) -> bool:
    """If the row still holds the plaintext token, replace it with the hash. Returns True if changed."""
    if user.active_session_token and not is_hashed(user.active_session_token):
        user.active_session_token = hash_session_token(presented)
        if getattr(user, "active_session_expires_at", None) is None:
            user.active_session_expires_at = datetime.utcnow() + _ttl()
        return True
    return False
