"""
Pure in-memory LRU cache layer for RoundMate AI.

Provides high-performance, thread-safe in-process caching with per-entry TTL expiry.
Fully decouples the architecture from external Redis instances and external service dependencies.
Maintains 100% backward-compatible API so all callers remain unaffected.
"""

import asyncio
import json
import logging
import time
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Set

from app.core.config import settings

from app.cache.keys import K
logger = logging.getLogger("roundmate.cache")

CONNECT_TIMEOUT_S = 3.0
RECOVERY_CHECK_S = 2.0
COMMAND_TIMEOUT_S = 3.0   # no blocking commands are used, so every answer is due in milliseconds


# ---------------------------------------------------------------------------
# Bounded in-memory LRU store with per-entry TTL
# ---------------------------------------------------------------------------

def cap_transcript(text: str, max_chars: Optional[int] = None) -> str:
    """Keep the most recent part of a cached transcript (LLD #28), cut at a word boundary."""
    limit = int(max_chars or settings.TRANSCRIPT_CACHE_MAX_CHARS or 16000)
    if not text or len(text) <= limit:
        return text
    tail = text[-limit:]
    cut = tail.find(" ")
    return tail[cut + 1:] if 0 <= cut < 200 else tail

def _glob_escape(value: str) -> str:
    """Escape Valkey MATCH glob characters so a tenant id can only match itself."""
    return "".join("\\" + c if c in "*?[]\\" else c for c in value)


def _is_outage(exc: BaseException) -> bool:
    """The server can't be reached or doesn't answer, as opposed to refusing one command."""
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
    return isinstance(exc, (RedisConnectionError, RedisTimeoutError, OSError, asyncio.TimeoutError))


def _pausing_client(cache: "RedisCache") -> Any:
    """The Redis client class, reporting an outage to `cache` whichever module made the call."""
    import redis.asyncio as aioredis

    class PausingRedis(aioredis.Redis):
        async def execute_command(self, *args: Any, **options: Any) -> Any:
            try:
                return await super().execute_command(*args, **options)
            except Exception as exc:
                if _is_outage(exc):
                    cache._pause()
                raise
    return PausingRedis


class _TTLLRUCache:
    """
    Thread-safe LRU dictionary with per-entry TTL expiry.
    maxsize: maximum number of entries — oldest evicted when exceeded.
    Entries expire silently on read once their TTL has elapsed.
    """

    def __init__(self, maxsize: int = 1024):
        self._maxsize = maxsize
        self._store: "OrderedDict[str, tuple[Any, float]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key not in self._store:
                return None
            value, expires_at = self._store[key]
            if time.monotonic() > expires_at:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: str, value: Any, ttl_seconds: int = 14400):
        with self._lock:
            expires_at = time.monotonic() + ttl_seconds
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (value, expires_at)
            if len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def delete(self, key: str):
        with self._lock:
            self._store.pop(key, None)

    def delete_matching(self, match: Callable[[str], bool]) -> int:
        """Delete every key for which match(key) is true."""
        with self._lock:
            doomed = [k for k in self._store if match(k)]
            for k in doomed:
                del self._store[k]
            return len(doomed)


# ---------------------------------------------------------------------------
# Unified Cache Class (Maintains RedisCache interface for zero breakage)
# ---------------------------------------------------------------------------
class RedisCache:
    def __init__(self):
        self._local_cache = _TTLLRUCache(maxsize=1024)
        self._ws_clients: Dict[str, Set[str]] = {}
        self._user_ws_counts: Dict[str, int] = {}
        self._ws_lock = threading.Lock()
        self._client: Any = None
        self._connected = False
        self._paused = False
        self._recovery: Optional["asyncio.Task[None]"] = None
        self._hits = 0
        self._misses = 0

    # ------------------------------------------------------------------
    # Lifecycle (Render Key Value / Valkey with local LRU fallback)
    # ------------------------------------------------------------------
    async def connect(self):
        """Connects to Render Key Value (Valkey) if REDIS_URL is set, else uses in-memory LRU."""
        import os
        redis_url = settings.REDIS_URL
        if redis_url:
            try:
                from redis.asyncio.retry import Retry
                from redis.backoff import ConstantBackoff
                from redis.exceptions import ConnectionError as RedisConnectionError
                # Without timeouts a cache that accepts connections but stops answering would hang every request
                # that touches it. With them, the call fails within seconds and the in-process fallback answers.
                self._client = _pausing_client(self).from_url(
                    redis_url, decode_responses=True,
                    socket_connect_timeout=CONNECT_TIMEOUT_S, socket_timeout=COMMAND_TIMEOUT_S,
                    socket_keepalive=True, health_check_interval=30,
                    # One more try for a connection the server closed while idle; never for a timeout.
                    retry=Retry(ConstantBackoff(0.05), 1, supported_errors=(RedisConnectionError,)),
                )
                await self._client.ping()
                self._redis_available = True
                logger.info("Connected to Valkey / Redis instance via REDIS_URL.")
                return
            except Exception as e:
                logger.warning(f"Valkey connection failed ({type(e).__name__}). Falling back to in-memory LRU cache.")
                from app.core.reliability import dependencies
                dependencies.mark_failure("valkey", e, op="connect")
                self._client = None
                self._redis_available = False
        logger.info("In-memory LRU cache active (local dev / test mode).")

    @property
    def _redis_available(self) -> bool:
        """True when the cache server may be used right now. Every caller checks this before a cache call."""
        return self._connected and not self._paused

    @_redis_available.setter
    def _redis_available(self, value: bool) -> None:
        self._connected, self._paused = bool(value), False

    def _pause(self) -> None:
        """The cache server stopped answering. One request makes many cache calls, so without this each of them
        would wait for its own timeout and a hung cache would take every answer down with it. Until the server
        answers a ping again, callers use the in-process fallback straight away."""
        if self._paused or not self._connected:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._paused = True
        logger.warning("Valkey stopped answering; using the in-process fallback until it is back.")
        self._recovery = loop.create_task(self._wait_for_recovery())

    async def _wait_for_recovery(self) -> None:
        while self._paused and self._client is not None:
            await asyncio.sleep(RECOVERY_CHECK_S)
            try:
                await self._client.ping()
            except Exception:
                continue
            self._paused = False
            self._on_ok()
            logger.info("Valkey is answering again.")

    async def disconnect(self):
        """Clean shutdown hook."""
        if self._recovery is not None:
            self._recovery.cancel()
            self._recovery = None
        if self._client:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None
            self._redis_available = False

    # ------------------------------------------------------------------
    # Internal read/write helpers (Valkey atomic or in-memory fallback)
    # ------------------------------------------------------------------
    def _on_error(self, op: str, exc: BaseException) -> None:
        """A Valkey call failed and the in-process fallback answered instead (LLD #61): report it once
        per outage (state change), count every fallback, never log the key or value."""
        from app.core.reliability import dependencies, _metric
        dependencies.mark_failure("valkey", exc, op=op)
        if _is_outage(exc):     # transactions don't go through execute_command below
            self._pause()
        _metric("cache.valkey_fallback")

    def _on_ok(self) -> None:
        from app.core.reliability import dependencies
        if dependencies.is_degraded("valkey"):
            dependencies.mark_ok("valkey")

    async def _get(self, key: str) -> Optional[str]:
        val = None
        if self._redis_available and self._client:
            try:
                val = await self._client.get(key)
                self._on_ok()
                if val is not None:
                    self._hits += 1
                else:
                    self._misses += 1
                return val
            except Exception as e:
                self._on_error("_get", e)
        val = self._local_cache.get(key)
        if val is not None:
            self._hits += 1
        else:
            self._misses += 1
        return val

    async def get(self, key: str) -> Optional[str]:
        return await self._get(key)

    async def set(self, key: str, value: str, ttl_seconds: int = 14400):
        await self._set(key, value, ttl=ttl_seconds)

    async def get_cache_stats(self) -> Dict[str, Any]:
        """Returns live Redis/Valkey keyspace hit/miss ratio or local LRU fallback stats."""
        if self._redis_available and self._client:
            try:
                stats = await self._client.info("stats")
                hits = int(stats.get("keyspace_hits", 0))
                misses = int(stats.get("keyspace_misses", 0))
                total = hits + misses
                return {
                    "type": "valkey_redis",
                    "connected": True,
                    "hits": hits,
                    "misses": misses,
                    "hit_ratio_pct": round((hits / total) * 100, 2) if total else 0.0,
                }
            except Exception as e:
                self._on_error("stats", e)

        total = self._hits + self._misses
        return {
            "type": "in_memory_ttl_lru",
            "connected": False,
            "hits": self._hits,
            "misses": self._misses,
            "hit_ratio_pct": round((self._hits / total) * 100, 2) if total else 0.0,
        }

    async def _set(self, key: str, value: str, ttl: int = 14400):
        if self._redis_available and self._client:
            try:
                await self._client.set(key, value, ex=ttl)
                return
            except Exception as e:
                self._on_error("_set", e)
        self._local_cache.set(key, value, ttl_seconds=ttl)

    async def _set_nx(self, key: str, value: str, ttl: int = 86400) -> bool:
        """Set only if absent. Returns True if this call set it."""
        if self._redis_available and self._client:
            try:
                return bool(await self._client.set(key, value, ex=ttl, nx=True))
            except Exception as e:
                self._on_error("_set_nx", e)
        if self._local_cache.get(key) is not None:
            return False
        self._local_cache.set(key, value, ttl_seconds=ttl)
        return True

    async def _incr_by(self, key: str, amount: int, ttl: int = 86400) -> int:
        """Atomic INCRBY + EXPIRE (one MULTI/EXEC), so a counter can never be left without a TTL (LLD #46)."""
        if self._redis_available and self._client:
            try:
                async with self._client.pipeline(transaction=True) as pipe:
                    pipe.incrby(key, amount)
                    pipe.expire(key, ttl)
                    val, _ = await pipe.execute()
                return int(val)
            except Exception as e:
                self._on_error("_incr_by", e)
        current = self._local_cache.get(key)
        new_val = (int(current) if current is not None else 0) + int(amount)
        self._local_cache.set(key, str(new_val), ttl_seconds=ttl)
        return new_val

    async def _incr(self, key: str, ttl: int = 86400) -> int:
        return await self._incr_by(key, 1, ttl=ttl)

    async def incr_pair(self, key_a: str, key_b: str, ttl: int = 86400) -> tuple:
        """Increment two counters in one transaction (question + generation version move together)."""
        if self._redis_available and self._client:
            try:
                async with self._client.pipeline(transaction=True) as pipe:
                    pipe.incr(key_a)
                    pipe.expire(key_a, ttl)
                    pipe.incr(key_b)
                    pipe.expire(key_b, ttl)
                    a, _, b, _ = await pipe.execute()
                return int(a), int(b)
            except Exception as e:
                self._on_error("incr_pair", e)
        with self._local_cache._lock:
            out = []
            for key in (key_a, key_b):
                entry = self._local_cache._store.get(key)
                cur = int(entry[0]) if entry and time.monotonic() <= entry[1] else 0
                self._local_cache._store[key] = (str(cur + 1), time.monotonic() + ttl)
                out.append(cur + 1)
        return out[0], out[1]

    async def incr_window(self, key: str, ttl: int) -> int:
        """Fixed-window counter: INCR, and set the TTL only when the window starts (atomic)."""
        if self._redis_available and self._client:
            try:
                async with self._client.pipeline(transaction=True) as pipe:
                    pipe.incr(key)
                    pipe.expire(key, ttl, nx=True)
                    val, _ = await pipe.execute()
                return int(val)
            except Exception as e:
                self._on_error("incr_window", e)
        current = self._local_cache.get(key)
        new_val = (int(current) if current is not None else 0) + 1
        self._local_cache.set(key, str(new_val), ttl_seconds=ttl)
        return new_val

    async def getdel(self, key: str) -> Optional[str]:
        """Atomic read-and-delete (single use). Uses GETDEL on Valkey/Redis >= 6.2."""
        if self._redis_available and self._client:
            try:
                return await self._client.getdel(key)
            except Exception as e:
                self._on_error("getdel", e)
        with self._local_cache._lock:
            entry = self._local_cache._store.pop(key, None)
        if entry is None:
            return None
        value, expires_at = entry
        return None if time.monotonic() > expires_at else value

    async def _del(self, key: str):
        if self._redis_available and self._client:
            try:
                await self._client.delete(key)
                return
            except Exception as e:
                self._on_error("_del", e)
        self._local_cache.delete(key)

    # ------------------------------------------------------------------
    # Session state
    # ------------------------------------------------------------------
    async def get_session_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        raw = self._local_cache.get(K.session_local_state(session_id))
        if raw is not None:
            return raw if isinstance(raw, dict) else json.loads(raw)
        return None

    async def set_session_state(
        self, session_id: str, state: Dict[str, Any], expire_seconds: int = 14400
    ):
        self._local_cache.set(K.session_local_state(session_id), state, ttl_seconds=expire_seconds)

    # ------------------------------------------------------------------
    # Transcript
    # ------------------------------------------------------------------
    async def get_transcript(self, session_id: str) -> Optional[str]:
        return await self._get(K.transcript(session_id))

    async def set_transcript(
        self, session_id: str, transcript: str, expire_seconds: int = 14400
    ):
        await self._set(K.transcript(session_id), cap_transcript(transcript), expire_seconds)

    # ------------------------------------------------------------------
    # Prepared prompt
    # ------------------------------------------------------------------
    async def get_prepared_prompt(self, session_id: str) -> Optional[str]:
        return await self.get_cached_item(K.prepared_prompt(session_id))

    async def set_prepared_prompt(
        self, session_id: str, prompt: str, expire_seconds: int = 14400
    ):
        await self.set_cached_item(K.prepared_prompt(session_id), prompt, expire_seconds)

    # ------------------------------------------------------------------
    # Resume
    # ------------------------------------------------------------------
    async def get_resume(self, resume_id: str) -> Optional[str]:
        return await self.get_cached_item(K.resume_text(resume_id))

    async def set_resume(
        self, resume_id: str, content: str, expire_seconds: int = 14400
    ):
        await self.set_cached_item(K.resume_text(resume_id), content, expire_seconds)

    # ------------------------------------------------------------------
    # Generic key/value
    # ------------------------------------------------------------------
    async def get_cached_item(self, key: str) -> Optional[str]:
        return await self._get(key)

    async def set_cached_item(
        self, key: str, content: str, expire_seconds: int = 14400
    ):
        await self._set(key, content, expire_seconds)

    async def delete_cached_item(self, key: str):
        await self._del(key)

    # ------------------------------------------------------------------
    # Predictive Question & RAG Cache
    # ------------------------------------------------------------------
    async def get_predictive_cache(self, session_id: str) -> Optional[Dict[str, Any]]:
        raw = self._local_cache.get(K.prediction(session_id))
        if raw is not None:
            return raw if isinstance(raw, dict) else json.loads(raw)
        return None

    async def set_predictive_cache(
        self, session_id: str, data: Dict[str, Any], expire_seconds: int = 120
    ):
        self._local_cache.set(K.prediction(session_id), data, ttl_seconds=expire_seconds)

    # ------------------------------------------------------------------
    # Versioned & Tenant-Scoped Supporting Evidence Cache (LLD v1.3 Item 38)
    # ------------------------------------------------------------------
    async def set_versioned_evidence(
        self,
        tenant_id: str,
        key: str,
        data: Any,
        source_version: str,
        context_fingerprint: str,
        ttl_seconds: int = 300,
    ) -> None:
        scoped_key = K.evidence(tenant_id, key)
        envelope = {
            "data": data,
            "source_version": source_version,
            "context_fingerprint": context_fingerprint,
            "created_at": time.time(),
        }
        await self._set(scoped_key, json.dumps(envelope), ttl=ttl_seconds)

    async def get_versioned_evidence(
        self,
        tenant_id: str,
        key: str,
        expected_source_version: str,
        expected_fingerprint: str,
    ) -> Optional[Any]:
        """Rejects stale or fingerprint-mismatched evidence."""
        scoped_key = K.evidence(tenant_id, key)
        raw = await self._get(scoped_key)
        if not raw:
            return None
        try:
            env = json.loads(raw)
            if env.get("source_version") != expected_source_version:
                return None
            if env.get("context_fingerprint") != expected_fingerprint:
                return None
            return env.get("data")
        except Exception:
            return None

    async def corpus_version(self, tenant_id: Optional[str], include_public: bool = False) -> str:
        """Version stamp for a tenant's retrievable corpus (LLD #38): global epoch, the tenant's own
        counter and, when shared chunks are searched too, the public counter. Any change to the chunks
        bumps one of them, so evidence cached under an older stamp is never served."""
        parts = [await self._get(K.corpus_epoch()) or "0", await self._get(K.corpus_version(tenant_id or "public")) or "0"]
        if include_public and tenant_id:
            parts.append(await self._get(K.corpus_version("public")) or "0")
        return ":".join(str(p) for p in parts)

    async def bump_corpus_version(self, tenant_id: Optional[str] = None) -> None:
        """tenant_id None bumps the global epoch (every tenant's evidence cache becomes stale).
        The bump alone makes old entries unreadable; they are also deleted right away, so deleted
        chunks don't sit in the cache until their TTL runs out."""
        key = K.corpus_version(tenant_id) if tenant_id else K.corpus_epoch()
        await self._incr_by(key, 1, ttl=30 * 86400)
        await self.purge_evidence(tenant_id)

    async def purge_sessions(self, session_ids: List[str]) -> int:
        """Delete every key under rm:session:{id}: for these sessions, including ones with a hash in the name
        (earlier answers, routing records) that can't be listed up front. One SCAN pass, never KEYS."""
        wanted = {str(s) for s in session_ids if s}
        if not wanted:
            return 0

        def match(k: str) -> bool:
            parts = k.split(":", 3)
            return len(parts) == 4 and parts[0] == "rm" and parts[1] == "session" and parts[2] in wanted

        removed = self._local_cache.delete_matching(match)
        if self._redis_available and self._client:
            try:
                batch: List[str] = []
                async for k in self._client.scan_iter(match="rm:session:*", count=500):
                    k = k.decode() if isinstance(k, bytes) else k
                    if match(k):
                        batch.append(k)
                    if len(batch) >= 500:
                        removed += int(await self._client.delete(*batch))
                        batch = []
                if batch:
                    removed += int(await self._client.delete(*batch))
                self._on_ok()
            except Exception as e:
                self._on_error("purge_sessions", e)
        return removed

    async def purge_evidence(self, tenant_id: Optional[str] = None) -> int:
        """Delete cached evidence for one tenant, or for everyone when tenant_id is None or "public"
        (shared chunks can be in any tenant's evidence). Uses SCAN, never KEYS. Returns keys removed."""
        if tenant_id and tenant_id != "public":
            prefix = K.evidence(str(tenant_id), "")
            pattern = K.evidence(_glob_escape(str(tenant_id)), "*")

            def match(k: str) -> bool:
                return k.startswith(prefix)
        else:
            pattern = K.evidence("*", "*")

            def match(k: str) -> bool:
                return k.startswith("rm:cache:") and ":evidence:" in k
        removed = self._local_cache.delete_matching(match)
        if self._redis_available and self._client:
            try:
                batch: List[str] = []
                async for k in self._client.scan_iter(match=pattern, count=500):
                    batch.append(k)
                    if len(batch) >= 500:
                        removed += int(await self._client.delete(*batch))
                        batch = []
                if batch:
                    removed += int(await self._client.delete(*batch))
                self._on_ok()
            except Exception as e:
                self._on_error("purge_evidence", e)
        return removed

    # ------------------------------------------------------------------
    # Distributed Generation & Question Version Guard (LLD v1.3 Valkey)
    # ------------------------------------------------------------------
    async def get_generation_version(self, session_id: str) -> int:
        val = await self._get(f"gen_ver:{session_id}")
        return int(val) if val is not None else 1

    async def increment_generation_version(self, session_id: str) -> int:
        current = await self.get_generation_version(session_id)
        new_val = current + 1
        await self._set(f"gen_ver:{session_id}", str(new_val), ttl=86400)
        return new_val

    async def get_question_version(self, session_id: str) -> int:
        val = await self._get(f"q_ver:{session_id}")
        return int(val) if val is not None else 1

    async def increment_question_version(self, session_id: str) -> int:
        current = await self.get_question_version(session_id)
        new_val = current + 1
        await self._set(f"q_ver:{session_id}", str(new_val), ttl=86400)
        return new_val

    async def cancel_generation(self, session_id: str, generation_id: Optional[str] = None) -> int:
        """
        Increments the session's generation_version to invalidate in-flight generators.
        Optionally sets a direct cancellation flag for generation_id.
        """
        new_gen_ver = await self.increment_generation_version(session_id)
        if generation_id:
            await self._set(f"cancelled_gen:{generation_id}", "1", ttl=300)
        return new_gen_ver

    async def is_generation_cancelled(self, generation_id: str) -> bool:
        flag = await self._get(f"cancelled_gen:{generation_id}")
        return flag == "1"

    # ------------------------------------------------------------------
    # WebSocket tracking (thread-safe in-memory)
    # ------------------------------------------------------------------
    async def track_websocket(
        self, session_id: str, client_id: str, register: bool = True
    ):
        with self._ws_lock:
            key = f"ws:{session_id}"
            if key not in self._ws_clients:
                self._ws_clients[key] = set()
            if register:
                self._ws_clients[key].add(client_id)
            else:
                self._ws_clients[key].discard(client_id)

    async def acquire_user_ws_slot(self, user_id: str, limit: int, ttl_seconds: int) -> bool:
        """Atomically claim one of `limit` concurrent live sockets for a user (shared across workers via Valkey)."""
        key = f"rm:user:{user_id}:ws_count"
        if self._redis_available and self._client:
            try:
                count = await self._client.incr(key)
                await self._client.expire(key, ttl_seconds)  # self-heals if a worker dies without releasing
                if count > limit:
                    await self._client.decr(key)
                    return False
                return True
            except Exception:
                pass
        with self._ws_lock:
            current = self._user_ws_counts.get(key, 0)
            if current >= limit:
                return False
            self._user_ws_counts[key] = current + 1
            return True

    async def release_user_ws_slot(self, user_id: str) -> None:
        key = f"rm:user:{user_id}:ws_count"
        if self._redis_available and self._client:
            try:
                if int(await self._client.decr(key)) <= 0:
                    await self._client.delete(key)
                return
            except Exception:
                pass
        with self._ws_lock:
            remaining = self._user_ws_counts.get(key, 0) - 1
            if remaining > 0:
                self._user_ws_counts[key] = remaining
            else:
                self._user_ws_counts.pop(key, None)

    async def count_active_websockets(self, session_id: str) -> int:
        with self._ws_lock:
            key = f"ws:{session_id}"
            return len(self._ws_clients.get(key, set()))


redis_cache = RedisCache()

class ValkeyKeyFactory:
    """Enforces LLD v1.3 hierarchical key naming across distributed workers."""

    @staticmethod
    def question_version(session_id: str, question_id: str = "default") -> str:
        return f"rm:session:{session_id}:question:{question_id}:version"

    @staticmethod
    def generation_version(session_id: str, question_id: str = "default") -> str:
        return f"rm:session:{session_id}:question:{question_id}:generation_version"

    @staticmethod
    def active_generation(session_id: str, question_id: str = "default") -> str:
        return f"rm:session:{session_id}:question:{question_id}:active_generation"

    @staticmethod
    def generation_cancelled(generation_id: str) -> str:
        return f"rm:generation:{generation_id}:cancelled"

    @staticmethod
    def ws_ticket(ticket: str) -> str:
        return f"rm:ws_ticket:{ticket}"


class ValkeySessionCoordinator:
    """
    LLD v1.3 State Coordinator for Render Key Value (Valkey) and in-memory caches.
    Ensures monotonic question and generation lifecycles across distributed workers.
    """
    @staticmethod
    async def get_state(session_id: str, question_id: str = "default"):
        q_key = ValkeyKeyFactory.question_version(session_id, question_id)
        g_key = ValkeyKeyFactory.generation_version(session_id, question_id)
        q_v = await redis_cache._get(q_key)
        g_v = await redis_cache._get(g_key)
        return (int(q_v) if q_v is not None else 0, int(g_v) if g_v is not None else 0)

    @staticmethod
    async def _seed_from_db(session_id: str, question_id: str, q_key: str, g_key: str) -> None:
        """LLD #25: versions must never go backwards. If the counters are missing (Valkey restarted,
        key expired, or this worker fell back to its in-process cache) start them from the highest
        version already recorded in Postgres, so a fresh counter cannot re-issue an old version."""
        if await redis_cache._get(q_key) is not None and await redis_cache._get(g_key) is not None:
            return
        q_floor = g_floor = 0
        try:
            from sqlalchemy import func, select
            from app.db import database
            from app.db.models import AnswerGeneration, QuestionEvent
            if database.SessionLocal is not None:
                async with database.SessionLocal() as db:
                    q_floor = int((await db.execute(
                        select(func.coalesce(func.max(QuestionEvent.question_version), 0)).where(
                            QuestionEvent.session_id == session_id, QuestionEvent.question_id == question_id)
                    )).scalar() or 0)
                    g_floor = int((await db.execute(
                        select(func.coalesce(func.max(AnswerGeneration.generation_version), 0)).where(
                            AnswerGeneration.session_id == session_id, AnswerGeneration.question_id == question_id)
                    )).scalar() or 0)
        except Exception as e:
            logger.debug(f"[Versions] DB floor lookup failed ({type(e).__name__}); starting from cache")
        floor = max(q_floor, g_floor)
        if floor:
            await redis_cache._set_nx(q_key, str(floor), ttl=86400)
            await redis_cache._set_nx(g_key, str(floor), ttl=86400)

    @staticmethod
    async def bump_question_version(session_id: str, question_id: str = "default"):
        q_key = ValkeyKeyFactory.question_version(session_id, question_id)
        g_key = ValkeyKeyFactory.generation_version(session_id, question_id)
        await ValkeySessionCoordinator._seed_from_db(session_id, question_id, q_key, g_key)
        q_v, g_v = await redis_cache.incr_pair(q_key, g_key, ttl=86400)
        return (q_v, g_v)

    @staticmethod
    async def set_active_generation(session_id: str, question_id: str, generation_id: str):
        key = ValkeyKeyFactory.active_generation(session_id, question_id)
        await redis_cache._set(key, generation_id, ttl=3600)

    @staticmethod
    async def get_active_generation(session_id: str, question_id: str = "default") -> Optional[str]:
        key = ValkeyKeyFactory.active_generation(session_id, question_id)
        return await redis_cache._get(key)

    @staticmethod
    async def cancel_generation(
        session_id: str,
        generation_id: Optional[str] = None,
        question_id: str = "default"
    ) -> int:
        g_key = ValkeyKeyFactory.generation_version(session_id, question_id)
        new_gen_ver = await redis_cache._incr(g_key, ttl=86400)
        if generation_id:
            c_key = ValkeyKeyFactory.generation_cancelled(generation_id)
            await redis_cache._set(c_key, "1", ttl=300)
        return new_gen_ver

    @staticmethod
    async def is_cancelled(generation_id: str) -> bool:
        c_key = ValkeyKeyFactory.generation_cancelled(generation_id)
        flag = await redis_cache._get(c_key)
        return flag == "1"

    @staticmethod
    async def issue_ws_ticket(session_id: str, user_id: str, ttl_seconds: int = 60) -> str:
        import uuid
        ticket = str(uuid.uuid4())
        payload = json.dumps({"session_id": session_id, "user_id": user_id})
        await redis_cache._set(ValkeyKeyFactory.ws_ticket(ticket), payload, ttl=ttl_seconds)
        return ticket

    @staticmethod
    async def consume_ws_ticket(ticket: str, expected_session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        key = ValkeyKeyFactory.ws_ticket(ticket)
        # One-time use: atomic read-and-delete so two concurrent handshakes cannot both consume it
        raw = await redis_cache.getdel(key)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if expected_session_id and data.get("session_id") != expected_session_id:
                return None
            return data
        except Exception:
            return None


class SessionFenceManager:
    """
    LLD v1.3 Item 56: Lease/epoch fencing mechanism across multi-instance Render deploys.
    Prevents an old worker from committing writes after a new connection takes ownership.
    """
    CHANNELS = {"default", "mic", "system", "desktop"}

    @staticmethod
    def _key(session_id: str, channel: str = "default") -> str:
        from app.cache.keys import K
        base = K.fence_epoch(session_id)
        return base if channel in ("", "default") else f"{base}:{channel}"

    @staticmethod
    def channel_from(raw: Optional[str]) -> str:
        c = (raw or "").strip().lower()
        return c if c in SessionFenceManager.CHANNELS else "default"

    @staticmethod
    async def acquire_epoch(session_id: str, channel: str = "default") -> int:
        """A new connection for (session, audio channel) takes ownership; older ones become stale.
        Channels keep the web app's mic and system-audio sockets from fencing each other."""
        return await redis_cache._incr(SessionFenceManager._key(session_id, channel), ttl=86400)

    @staticmethod
    async def validate_epoch(session_id: str, expected_epoch: int, channel: str = "default") -> bool:
        val = await redis_cache._get(SessionFenceManager._key(session_id, channel))
        if val is None:
            return True  # cache lost: no newer owner is known, keep going
        return int(val) == expected_epoch

