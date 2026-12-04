"""
Per-login session tokens (`login-token` on the web app, `stealth_login_token` on desktop) — LLD #6.

The token is an opaque bearer credential, so it is stored only as a SHA-256 hash (prefixed
``sha256:``), never in plaintext, and it carries a sliding expiry. Rows written before this change
hold the plaintext token; they still match once and are upgraded to the hash on first use, so no
signed-in user is logged out by the deploy.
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
    user.active_session_token = hash_session_token(token)
    user.active_session_expires_at = datetime.utcnow() + _ttl()


def touch_session(user: Any) -> None:
    """Slide the expiry forward on use; upgrades nothing by itself."""
    user.active_session_expires_at = datetime.utcnow() + _ttl()


def session_expired(user: Any) -> bool:
    exp = getattr(user, "active_session_expires_at", None)
    return exp is not None and exp < datetime.utcnow()


def upgrade_legacy(user: Any, presented: str) -> bool:
    """If the row still holds the plaintext token, replace it with the hash. Returns True if changed."""
    if user.active_session_token and not is_hashed(user.active_session_token):
        user.active_session_token = hash_session_token(presented)
        if getattr(user, "active_session_expires_at", None) is None:
            user.active_session_expires_at = datetime.utcnow() + _ttl()
        return True
    return False
