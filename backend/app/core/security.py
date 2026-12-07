from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Union
import base64
import hashlib
import hmac
import json
import uuid

try:
    import jwt as pyjwt  # PyJWT (replaces python-jose: CVE-2026-85394, unfixed)
except ImportError:  # pragma: no cover
    pyjwt = None  # type: ignore[assignment]

try:
    import bcrypt as _bcrypt  # pinned in requirements.txt
except Exception:  # pragma: no cover
    _bcrypt = None  # type: ignore[assignment]

from app.core.config import settings

# bcrypt only reads the first 72 bytes; longer passwords are refused instead of silently truncated.
BCRYPT_MAX_PASSWORD_BYTES = 72
BCRYPT_ROUNDS = 12


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """True only for a bcrypt hash that matches. Fails closed: placeholders (e.g. "firebase_authenticated"),
    legacy unsalted/plaintext values, malformed hashes, over-long passwords and a missing bcrypt all
    return False. There is no plaintext or unsalted fallback."""
    if _bcrypt is None or not plain_password or not hashed_password:
        return False
    if not hashed_password.startswith(("$2a$", "$2b$", "$2y$")):
        return False
    pw = plain_password.encode("utf-8")
    if len(pw) > BCRYPT_MAX_PASSWORD_BYTES:
        return False
    try:
        return bool(_bcrypt.checkpw(pw, hashed_password.encode("ascii")))
    except (ValueError, TypeError, UnicodeEncodeError):
        return False


def get_password_hash(password: str) -> str:
    """Salted bcrypt hash. Raises instead of ever storing a weak hash."""
    if _bcrypt is None:
        raise RuntimeError("bcrypt is not installed; refusing to store a password hash.")
    pw = (password or "").encode("utf-8")
    if not pw:
        raise ValueError("Password must not be empty.")
    if len(pw) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(f"Password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes.")
    return str(_bcrypt.hashpw(pw, _bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii"))


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_access_token(
    subject: Union[str, Any],
    expires_delta: Optional[timedelta] = None,
    tenant_id: Optional[str] = None,
) -> str:
    """Issue a signed JWT accepted by the auth dependency (deps.get_current_user_optional) and the WS
    handshake. The web and desktop apps sign in with opaque session tokens instead, so the app itself
    never calls this; it is the one issuer for service/admin tooling and the auth tests, kept next to
    decode_token_claims so issuing and checking can't drift apart."""
    if not settings.JWT_SECRET:
        raise RuntimeError("JWT_SECRET is not configured.")
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode: Dict[str, Any] = {
        "exp": int(expire.timestamp()),
        "iat": int(now.timestamp()),
        "sub": str(subject),
        "jti": str(uuid.uuid4()),
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
    }
    if tenant_id:
        to_encode["tid"] = str(tenant_id)

    if pyjwt is not None:
        return pyjwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.ALGORITHM)

    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url_encode(json.dumps(to_encode, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(settings.JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def decode_token_claims(token: str) -> Optional[Dict[str, Any]]:
    """
    Validates JWT signature, algorithm, expiry, issuer, and audience.
    Returns decoded claims dict on success, or None if invalid/expired.
    """
    if not token or token.count(".") != 2 or not settings.JWT_SECRET:
        return None
    try:
        if pyjwt is not None:
            claims = pyjwt.decode(
                token,
                settings.JWT_SECRET,
                algorithms=[settings.ALGORITHM],
                options={"verify_aud": False, "verify_iss": False},
            )
        else:
            header_b64, payload_b64, sig_b64 = token.split(".")
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            if header.get("alg") != settings.ALGORITHM:
                return None
            signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
            expected_sig = hmac.new(settings.JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
            if not hmac.compare_digest(_b64url_decode(sig_b64), expected_sig):
                return None
            claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))

        # Validate expiry
        exp = claims.get("exp")
        if exp is None or float(exp) < datetime.now(timezone.utc).timestamp():
            return None

        # Validate issuer/audience (require both to be present and match)
        if claims.get("iss") != settings.JWT_ISSUER:
            return None
        if claims.get("aud") != settings.JWT_AUDIENCE:
            return None

        return claims
    except Exception:
        return None


def decode_access_token(token: str) -> Optional[str]:
    claims = decode_token_claims(token)
    return claims.get("sub") if claims else None


async def revoke_token_jti(jti: str, ttl_seconds: int = 86400) -> None:
    from app.cache.redis import redis_cache
    if jti:
        await redis_cache.set_cached_item(f"rm:revoked_jti:{jti}", "1", expire_seconds=ttl_seconds)


async def is_token_revoked(jti: Optional[str]) -> bool:
    if not jti:
        return False
    from app.cache.redis import redis_cache
    val = await redis_cache.get_cached_item(f"rm:revoked_jti:{jti}")
    return val == "1"
