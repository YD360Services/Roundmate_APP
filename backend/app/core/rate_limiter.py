"""
Distributed-ready Sliding Window Rate Limiter for RoundMate AI.
Protects AI endpoints and authentication routes against denial-of-wallet and brute-force attacks.
"""

import time
import threading
from typing import Dict, List, Tuple, Optional
from fastapi import Depends, Request, Response
import logging

from app.core.alerts import security_event
from app.core.errors import RateLimitExceededException

logger = logging.getLogger("roundmate.ratelimit")


class SlidingWindowRateLimiter:
    """
    Thread-safe in-memory sliding window rate limiter.
    Stores timestamps of requests per client key.
    Automatically evicts expired timestamps on evaluation.
    """
    def __init__(self):
        self._lock = threading.Lock()
        # key -> list of float timestamps
        self._windows: Dict[str, List[float]] = {}
        # Track last sweep to clean up dead keys periodically
        self._last_sweep = time.monotonic()

    def _sweep_stale_keys(self, now: float, window_seconds: float):
        """Removes empty keys to prevent unbounded memory growth."""
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        stale_keys = [k for k, timestamps in self._windows.items() if not timestamps or (now - timestamps[-1]) > window_seconds]
        for k in stale_keys:
            del self._windows[k]

    def check(self, key: str, max_requests: int, window_seconds: int = 60) -> Tuple[bool, int, int]:
        """
        Check if a request is allowed.
        Returns:
            (is_allowed: bool, remaining_requests: int, reset_seconds: int)
        """
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            self._sweep_stale_keys(now, float(window_seconds))
            
            timestamps = self._windows.setdefault(key, [])
            # Filter out timestamps older than the sliding window
            self._windows[key] = [t for t in timestamps if t > cutoff]
            current_count = len(self._windows[key])

            if current_count >= max_requests:
                oldest = self._windows[key][0]
                reset_seconds = max(1, int(window_seconds - (now - oldest)))
                return False, 0, reset_seconds

            self._windows[key].append(now)
            remaining = max(0, max_requests - (current_count + 1))
            return True, remaining, window_seconds


# Global singleton instance
rate_limiter = SlidingWindowRateLimiter()


def client_ip_for_limits(request: Request) -> str:
    """
    Client IP for rate limiting. Behind a proxy, X-Forwarded-For's left-most entries are whatever the
    client sent, so they can't be trusted. Each trusted proxy appends one entry; with
    TRUSTED_PROXY_HOPS=N the real client is the N-th entry from the right.
    """
    from app.core.config import settings
    client_host = request.client.host if request.client else "unknown"
    if (settings.ENVIRONMENT or "local").lower() not in ("production", "staging"):
        return client_host
    parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
    hops = max(1, int(getattr(settings, "TRUSTED_PROXY_HOPS", 1) or 1))
    if len(parts) >= hops:
        return parts[-hops]
    return client_host


def rate_limit(max_requests: int = 60, window_seconds: int = 60, key_prefix: str = "global"):
    """
    FastAPI dependency for rate limiting endpoints.
    Usage:
        @router.post("/stream", dependencies=[Depends(rate_limit(max_requests=20, window_seconds=60))])
    Keys on the authenticated user when there is one (resolved here, so it works even though route-level
    dependencies run before the endpoint's own auth dependency; FastAPI caches it for the endpoint),
    otherwise on the trusted client IP.
    """
    from app.core.deps import get_current_user_optional

    async def dependency(request: Request, response: Response, current_user=Depends(get_current_user_optional)):
        from app.cache.redis import redis_cache

        identifier = f"user:{current_user.id}" if current_user is not None else f"ip:{client_ip_for_limits(request)}"
        limit_key = f"{key_prefix}:{identifier}"

        allowed = True
        remaining = max_requests - 1
        reset_sec = window_seconds

        if redis_cache._redis_available and redis_cache._client:
            try:
                from app.cache.keys import K
                tenant = str(current_user.id) if current_user is not None else "public"
                rkey = K.rate_limit(tenant, limit_key, int(time.time() // window_seconds))
                cnt = await redis_cache.incr_window(rkey, window_seconds)
                allowed = cnt <= max_requests
                remaining = max(0, max_requests - cnt)
            except Exception:
                allowed, remaining, reset_sec = rate_limiter.check(limit_key, max_requests, window_seconds)
        else:
            allowed, remaining, reset_sec = rate_limiter.check(limit_key, max_requests, window_seconds)

        response.headers["X-RateLimit-Limit"] = str(max_requests)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(reset_sec)

        if not allowed:
            logger.warning(f"Rate limit exceeded for key {limit_key} on {request.url.path}")
            security_event("rate_limited")
            raise RateLimitExceededException(
                detail=f"Too many requests. Limit is {max_requests} per {window_seconds}s.",
                retry_after=reset_sec
            )

    return dependency

