"""Rolling per-model health numbers the router scores with: first-token time and recent outcomes.

In-process and bounded (last 200 first-token times and last 50 outcomes per model), so memory stays flat, and
read synchronously by the router (no I/O on the answer path). A background loop copies the numbers to Valkey every
PERSIST_INTERVAL_S and on shutdown, and loads them at startup, so a restart, deploy or free-plan sleep doesn't send
the router back to a cold start. Holds model ids and numbers only, never content.
"""
import asyncio
import json
import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional

logger = logging.getLogger(__name__)

TTFT_WINDOW = 200
OUTCOME_WINDOW = 50
MIN_SAMPLES = 20   # below this a model has no latency score yet and keeps its static place
MIN_OUTCOMES = 5   # recent calls needed before the error rate counts (a model that always fails has no TTFT)
PERSIST_KEY = "rm:routing:stats:v1"
PERSIST_TTL_S = 7 * 24 * 3600     # numbers older than a week of silence are stale anyway
PERSIST_INTERVAL_S = 30.0


@dataclass(frozen=True)
class ModelStats:
    samples: int
    ttft_p50_ms: Optional[float]
    ttft_p95_ms: Optional[float]
    error_rate: float
    outcomes: int = 0


def _percentile(sorted_vals, q: float) -> float:
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return float(sorted_vals[idx])


class RouteStats:
    def __init__(self) -> None:
        self._ttft: Dict[str, Deque[float]] = {}
        self._outcomes: Dict[str, Deque[bool]] = {}
        self._lock = threading.Lock()
        self._version = 0          # bumped on every write, so the persist loop only saves when something changed

    def record_ttft(self, model: str, ms: float) -> None:
        if not model or ms < 0:
            return
        with self._lock:
            self._ttft.setdefault(model, deque(maxlen=TTFT_WINDOW)).append(float(ms))
            self._version += 1

    def record_outcome(self, model: str, ok: bool) -> None:
        if not model:
            return
        with self._lock:
            self._outcomes.setdefault(model, deque(maxlen=OUTCOME_WINDOW)).append(bool(ok))
            self._version += 1

    def get(self, model: str) -> ModelStats:
        with self._lock:
            ttft = sorted(self._ttft.get(model, ()))
            outcomes = list(self._outcomes.get(model, ()))
        error_rate = (outcomes.count(False) / len(outcomes)) if outcomes else 0.0
        if not ttft:
            return ModelStats(0, None, None, error_rate, len(outcomes))
        return ModelStats(len(ttft), _percentile(ttft, 0.5), _percentile(ttft, 0.95), error_rate, len(outcomes))

    def snapshot(self) -> Dict[str, Dict[str, object]]:
        """For the admin/metrics view: numbers per model id, no content."""
        with self._lock:
            models = set(self._ttft) | set(self._outcomes)
        out: Dict[str, Dict[str, object]] = {}
        for m in sorted(models):
            st = self.get(m)
            out[m] = {"samples": st.samples, "ttft_p50_ms": st.ttft_p50_ms, "ttft_p95_ms": st.ttft_p95_ms,
                      "error_rate": round(st.error_rate, 3)}
        return out

    def reset(self) -> None:
        with self._lock:
            self._ttft.clear()
            self._outcomes.clear()
            self._version += 1

    @property
    def version(self) -> int:
        return self._version

    def export_state(self) -> Dict[str, Dict[str, list]]:
        """Raw windows per model (first-token ms rounded, outcomes as 1/0): what is saved to Valkey."""
        with self._lock:
            models = set(self._ttft) | set(self._outcomes)
            return {m: {"ttft": [round(v) for v in self._ttft.get(m, ())],
                        "ok": [1 if o else 0 for o in self._outcomes.get(m, ())]} for m in sorted(models)}

    def import_state(self, state: Any) -> int:
        """Merge saved windows in, older than anything recorded since startup (saved first, live numbers after).
        Malformed entries are skipped. Returns how many models were loaded."""
        if not isinstance(state, dict):
            return 0
        loaded = 0
        with self._lock:
            for model, entry in state.items():
                if not isinstance(model, str) or not model or not isinstance(entry, dict):
                    continue
                try:
                    ttft = [float(v) for v in (entry.get("ttft") or []) if float(v) >= 0]
                    oks = [bool(v) for v in (entry.get("ok") or [])]
                except (TypeError, ValueError):
                    continue
                if ttft:
                    self._ttft[model] = deque(ttft + list(self._ttft.get(model, ())), maxlen=TTFT_WINDOW)
                if oks:
                    self._outcomes[model] = deque(oks + list(self._outcomes.get(model, ())), maxlen=OUTCOME_WINDOW)
                loaded += 1
            self._version += 1
        return loaded


route_stats = RouteStats()


_restore_attempted = False   # save() waits for this, so a shutdown right after startup can't wipe the saved numbers


async def load(stats: Optional[RouteStats] = None) -> int:
    """Startup: merge the numbers saved before the last restart. Never raises."""
    global _restore_attempted
    st = stats or route_stats
    try:
        from app.cache.redis import redis_cache
        raw = await redis_cache.get_cached_item(PERSIST_KEY)
        n = st.import_state(json.loads(raw)) if raw else 0
        if n:
            logger.info("[Routing] restored stats for %d model(s)", n)
        return n
    except Exception as exc:
        logger.warning("[Routing] stats restore skipped (%s)", type(exc).__name__)
        return 0
    finally:
        _restore_attempted = True


async def save(stats: Optional[RouteStats] = None) -> bool:
    st = stats or route_stats
    if not _restore_attempted:
        return False
    try:
        from app.cache.redis import redis_cache
        await redis_cache.set_cached_item(PERSIST_KEY, json.dumps(st.export_state(), separators=(",", ":")),
                                          expire_seconds=PERSIST_TTL_S)
        return True
    except Exception as exc:
        logger.warning("[Routing] stats save skipped (%s)", type(exc).__name__)
        return False


async def persist_loop(interval_s: float = PERSIST_INTERVAL_S, stats: Optional[RouteStats] = None) -> None:
    """Load once, then save every `interval_s` when anything changed. Cancel it to stop (save once more on
    shutdown with `save()`)."""
    st = stats or route_stats
    await load(st)
    saved_version = st.version
    while True:
        await asyncio.sleep(interval_s)
        if st.version != saved_version:
            current = st.version
            if await save(st):
                saved_version = current
