"""Rolling per-model numbers the router scores with: first-token time, recent outcomes and (B.5) online quality
signals per question type.

In-process and bounded (last 200 first-token times, 50 outcomes, 200 signals per model and type), so memory stays
flat, and read synchronously by the router (no I/O on the answer path).

Shared across instances (B.7) through one Valkey key: each instance appends what it recorded since its last sync
to the stored windows (trimmed to the same bounds) and takes the merged result as its own, so every instance
scores with everyone's numbers. Idle instances only read. Restarts, deploys and free-plan sleep keep the numbers.
Valkey down = each instance keeps its own numbers (the Part A behavior), never an outage.
Holds model ids, question types and numbers only, never content.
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
PERSIST_INTERVAL_S = 5.0          # how often instances exchange numbers (ROUTING_SYNC_INTERVAL_S overrides)
SIGNAL_WINDOW = 200
MIN_SIGNALS = 20                  # online quality only moves a model after this many live answers of a type
MAX_SIGNAL_ADJUST = 0.05          # online signals move quality by at most this much; offline evals stay the anchor
SIGNAL_SCALE = 0.25               # mean signal x this = quality adjustment (all kept, +0.2 -> +0.05)

# Online quality signals (B.5), one value per live answer. No second LLM call.
SIGNAL_KEPT = 0.2                 # answer completed and kept
SIGNAL_BAD = -1.0                 # failed validation, regenerated within 30 s, or cut off after the first token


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
        self._signals: Dict[str, Dict[str, Deque[float]]] = {}    # model -> question type -> signals
        # Recorded since the last successful sync: what this instance adds to the shared windows.
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._version = 0          # bumped on every write, so the persist loop only saves when something changed

    def _pend(self, model: str) -> Dict[str, Any]:
        return self._pending.setdefault(model, {"ttft": [], "ok": [], "sig": {}})

    def record_ttft(self, model: str, ms: float) -> None:
        if not model or ms < 0:
            return
        with self._lock:
            self._ttft.setdefault(model, deque(maxlen=TTFT_WINDOW)).append(float(ms))
            pend = self._pend(model)["ttft"]
            pend.append(float(ms))
            del pend[:-TTFT_WINDOW]
            self._version += 1

    def record_outcome(self, model: str, ok: bool) -> None:
        if not model:
            return
        with self._lock:
            self._outcomes.setdefault(model, deque(maxlen=OUTCOME_WINDOW)).append(bool(ok))
            pend = self._pend(model)["ok"]
            pend.append(bool(ok))
            del pend[:-OUTCOME_WINDOW]
            self._version += 1

    def record_signal(self, model: str, question_type: str, value: float) -> None:
        """One online quality signal for a live answer (SIGNAL_KEPT or SIGNAL_BAD)."""
        if not model:
            return
        qt = question_type or "any"
        with self._lock:
            self._signals.setdefault(model, {}).setdefault(qt, deque(maxlen=SIGNAL_WINDOW)).append(float(value))
            pend = self._pend(model)["sig"].setdefault(qt, [])
            pend.append(float(value))
            del pend[:-SIGNAL_WINDOW]
            self._version += 1

    def quality_adjustment(self, model: str, question_type: str = "any") -> float:
        """Bounded online adjustment (-0.05..+0.05) to the model's quality for this question type. Falls back to
        all types together; 0 until MIN_SIGNALS answers."""
        with self._lock:
            per_type = self._signals.get(model, {})
            vals = list(per_type.get(question_type or "any", ()))
            if len(vals) < MIN_SIGNALS:
                vals = [v for d in per_type.values() for v in d][-SIGNAL_WINDOW:]
        if len(vals) < MIN_SIGNALS:
            return 0.0
        mean = sum(vals) / len(vals)
        return max(-MAX_SIGNAL_ADJUST, min(MAX_SIGNAL_ADJUST, SIGNAL_SCALE * mean))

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
                      "error_rate": round(st.error_rate, 3),
                      "quality_adjustment": round(self.quality_adjustment(m), 4)}
        return out

    def reset(self) -> None:
        with self._lock:
            self._ttft.clear()
            self._outcomes.clear()
            self._signals.clear()
            self._pending.clear()
            self._version += 1

    @property
    def version(self) -> int:
        return self._version

    def export_state(self) -> Dict[str, Dict[str, Any]]:
        """Raw windows per model (first-token ms rounded, outcomes as 1/0, signals per type): what is saved."""
        with self._lock:
            models = set(self._ttft) | set(self._outcomes) | set(self._signals)
            out: Dict[str, Dict[str, Any]] = {}
            for m in sorted(models):
                entry: Dict[str, Any] = {"ttft": [round(v) for v in self._ttft.get(m, ())],
                                         "ok": [1 if o else 0 for o in self._outcomes.get(m, ())]}
                if self._signals.get(m):
                    entry["sig"] = {qt: [round(v, 2) for v in d] for qt, d in self._signals[m].items()}
                out[m] = entry
            return out

    def take_pending(self) -> Dict[str, Dict[str, Any]]:
        """What this instance recorded since its last sync (and forget it). Put back with restore_pending()."""
        with self._lock:
            pend, self._pending = self._pending, {}
            return pend

    def restore_pending(self, pend: Dict[str, Dict[str, Any]]) -> None:
        """A sync failed: keep the deltas for the next one (older than anything recorded meanwhile)."""
        with self._lock:
            for m, d in pend.items():
                cur = self._pend(m)
                cur["ttft"][:0] = d.get("ttft", [])
                del cur["ttft"][:-TTFT_WINDOW]
                cur["ok"][:0] = d.get("ok", [])
                del cur["ok"][:-OUTCOME_WINDOW]
                for qt, vals in (d.get("sig") or {}).items():
                    lst = cur["sig"].setdefault(qt, [])
                    lst[:0] = vals
                    del lst[:-SIGNAL_WINDOW]

    def replace_state(self, state: Any) -> int:
        """Take the merged shared windows as this instance's own, then put anything recorded since the sync
        started back on top (newest end). Doesn't bump the version: nothing new to share."""
        if not isinstance(state, dict):
            return 0
        fresh = RouteStats()
        n = fresh.import_state(state)
        with self._lock:
            for m, d in self._pending.items():
                if d.get("ttft"):
                    fresh._ttft.setdefault(m, deque(maxlen=TTFT_WINDOW)).extend(d["ttft"])
                if d.get("ok"):
                    fresh._outcomes.setdefault(m, deque(maxlen=OUTCOME_WINDOW)).extend(d["ok"])
                for qt, vals in (d.get("sig") or {}).items():
                    fresh._signals.setdefault(m, {}).setdefault(qt, deque(maxlen=SIGNAL_WINDOW)).extend(vals)
            self._ttft, self._outcomes, self._signals = fresh._ttft, fresh._outcomes, fresh._signals
        return n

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
                sig = entry.get("sig")
                if isinstance(sig, dict):
                    for qt, vals in sig.items():
                        try:
                            clean = [max(-1.0, min(1.0, float(v))) for v in (vals or [])]
                        except (TypeError, ValueError):
                            continue
                        if isinstance(qt, str) and qt and clean:
                            cur = self._signals.setdefault(model, {}).get(qt, ())
                            self._signals[model][qt] = deque(clean + list(cur), maxlen=SIGNAL_WINDOW)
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


def _shared() -> bool:
    """B.7 kill switch: ROUTING_SHARED_STATE=false = each instance only saves its own numbers (Part A)."""
    try:
        from app.core.config import settings
        return bool(getattr(settings, "ROUTING_SHARED_STATE", True))
    except Exception:
        return True


def merge_state(stored: Any, pending: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Stored shared windows + this instance's deltas appended (newest end), trimmed to the window sizes."""
    base: Dict[str, Dict[str, Any]] = {}
    if isinstance(stored, dict):
        for m, e in stored.items():
            if isinstance(m, str) and m and isinstance(e, dict):
                raw_sig = e.get("sig")
                sig: Dict[str, Any] = raw_sig if isinstance(raw_sig, dict) else {}
                base[m] = {"ttft": list(e.get("ttft") or []), "ok": list(e.get("ok") or []),
                           "sig": {k: list(v or []) for k, v in sig.items() if isinstance(v, list)}}
    for m, d in pending.items():
        e = base.setdefault(m, {"ttft": [], "ok": [], "sig": {}})
        e["ttft"] = (e["ttft"] + [round(v) for v in d.get("ttft", [])])[-TTFT_WINDOW:]
        e["ok"] = (e["ok"] + [1 if o else 0 for o in d.get("ok", [])])[-OUTCOME_WINDOW:]
        for qt, vals in (d.get("sig") or {}).items():
            e["sig"][qt] = (e["sig"].get(qt, []) + [round(v, 2) for v in vals])[-SIGNAL_WINDOW:]
    for e in base.values():
        if not e["sig"]:
            del e["sig"]
    return base


async def save(stats: Optional[RouteStats] = None) -> bool:
    """Add this instance's new numbers to the shared windows and take the merged result. With nothing stored
    yet (or after a restart that found nothing), the local windows are the shared state."""
    st = stats or route_stats
    if not _restore_attempted:
        return False
    pending = st.take_pending()
    try:
        from app.cache.redis import redis_cache
        raw = await redis_cache.get_cached_item(PERSIST_KEY) if _shared() else None
        stored = json.loads(raw) if raw else None
        merged = merge_state(stored, pending) if stored else st.export_state()
        await redis_cache.set_cached_item(PERSIST_KEY, json.dumps(merged, separators=(",", ":")),
                                          expire_seconds=PERSIST_TTL_S)
        if stored:
            st.replace_state(merged)
        return True
    except Exception as exc:
        st.restore_pending(pending)
        logger.warning("[Routing] stats save skipped (%s)", type(exc).__name__)
        return False


async def pull(stats: Optional[RouteStats] = None) -> bool:
    """Idle instance: take the shared windows (other instances' numbers) without writing anything."""
    st = stats or route_stats
    if not _shared():
        return False
    try:
        from app.cache.redis import redis_cache
        raw = await redis_cache.get_cached_item(PERSIST_KEY)
        if not raw:
            return False
        st.replace_state(json.loads(raw))
        return True
    except Exception as exc:
        logger.debug("[Routing] stats pull skipped (%s)", type(exc).__name__)
        return False


async def persist_loop(interval_s: Optional[float] = None, stats: Optional[RouteStats] = None,
                       shared_health: bool = True) -> None:
    """Load once, then every `interval_s`: save (merge) when this instance recorded something, else pull the
    shared numbers; and exchange health cooldowns (B.7). Cancel it to stop (save once more on shutdown)."""
    st = stats or route_stats
    if interval_s is None:
        from app.core.config import settings
        interval_s = float(getattr(settings, "ROUTING_SYNC_INTERVAL_S", PERSIST_INTERVAL_S) or PERSIST_INTERVAL_S)
    await load(st)
    saved_version = st.version
    while True:
        await asyncio.sleep(interval_s)
        if st.version != saved_version:
            current = st.version
            if await save(st):
                saved_version = current
        else:
            await pull(st)
        if shared_health and stats is None and _shared():
            try:
                from app.core.model_registry import model_registry
                await model_registry.sync_cooldowns()
            except Exception as exc:   # never let the loop die
                logger.debug("[Routing] cooldown sync skipped (%s)", type(exc).__name__)
