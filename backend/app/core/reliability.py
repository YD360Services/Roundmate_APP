"""
Dependency health and bounded write retry (LLD #61).

Failure behaviour the LLD asks for:
  * Postgres down -> don't claim persistence; buffer only bounded, retryable writes and alert.
  * Valkey down   -> the live path keeps running on the in-process fallback, but it is reported, not silent.

`dependencies` keeps one state per dependency (postgres, valkey, asr, llm). A failure marks it degraded,
counts `dep.<name>.failures`, and logs a warning only when the state changes (not once per call), so a
dead Valkey doesn't flood the logs. Recovery logs once too. `/health` and `/ready` read `snapshot()`.

`segment_buffer` holds transcript segment rows whose insert failed. It is bounded (oldest dropped first,
counted as `persist.segment.dropped`); a background loop retries it every few seconds. Rows hold ids and
transcript text only in memory; nothing here is logged except counts and exception type names.
"""
import asyncio
import logging
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional

logger = logging.getLogger("roundmate.reliability")

DEPENDENCIES = ("postgres", "valkey", "asr", "llm")


def _metric(name: str, amount: int = 1) -> None:
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr(name, amount)
    except Exception:
        pass


def _alert(key: str, text: str) -> None:
    try:
        from app.core.alerts import send_alert
        send_alert(key, text)
    except Exception:
        pass


class DependencyStates:
    def __init__(self) -> None:
        self._state: Dict[str, Dict[str, Any]] = {}
        self.reset()

    def reset(self) -> None:
        self._state = {d: {"status": "ok", "since": time.time(), "failures": 0, "last_error": None}
                       for d in DEPENDENCIES}

    def _entry(self, dep: str) -> Dict[str, Any]:
        return self._state.setdefault(dep, {"status": "ok", "since": time.time(), "failures": 0, "last_error": None})

    def mark_failure(self, dep: str, exc: Optional[BaseException] = None, op: str = "") -> None:
        entry = self._entry(dep)
        entry["failures"] += 1
        entry["last_error"] = type(exc).__name__ if exc is not None else "unknown"
        _metric(f"dep.{dep}.failures")
        if entry["status"] != "degraded":
            entry["status"] = "degraded"
            entry["since"] = time.time()
            _metric(f"dep.{dep}.degraded")
            logger.warning("[Reliability] %s degraded (%s%s)", dep, entry["last_error"], f" during {op}" if op else "")
            _alert(f"dep.{dep}.degraded", f"{dep} DEGRADED ({entry['last_error']}{' during ' + op if op else ''})")

    def mark_ok(self, dep: str) -> None:
        entry = self._entry(dep)
        if entry["status"] != "ok":
            down_s = round(time.time() - entry["since"], 1)
            entry["status"] = "ok"
            entry["since"] = time.time()
            _metric(f"dep.{dep}.recovered")
            logger.info("[Reliability] %s recovered after %.1fs", dep, down_s)
            _alert(f"dep.{dep}.recovered", f"{dep} recovered after {down_s}s")

    def is_degraded(self, dep: str) -> bool:
        return self._entry(dep)["status"] == "degraded"

    def degraded(self) -> list:
        return [d for d, e in self._state.items() if e["status"] == "degraded"]

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        now = time.time()
        return {d: {"status": e["status"], "for_s": round(now - e["since"], 1),
                    "failures": e["failures"], "last_error": e["last_error"]}
                for d, e in self._state.items()}


dependencies = DependencyStates()


class RetryBuffer:
    """Bounded FIFO of failed writes. `flush(writer)` retries each item once; items that fail again stay
    (in order) for the next pass. Overflow drops the oldest item and counts it."""

    def __init__(self, name: str, maxlen: int = 500) -> None:
        self.name = name
        self.maxlen = maxlen
        self._items: Deque[Any] = deque()
        self.dropped = 0

    def __len__(self) -> int:
        return len(self._items)

    def add(self, item: Any) -> None:
        if len(self._items) >= self.maxlen:
            self._items.popleft()
            self.dropped += 1
            _metric(f"persist.{self.name}.dropped")
        self._items.append(item)
        _metric(f"persist.{self.name}.buffered")

    async def flush(self, writer: Callable[[Any], Any]) -> int:
        """Returns how many items were written. Stops at the first failure (the dependency is still down)."""
        written = 0
        while self._items:
            item = self._items[0]
            try:
                await writer(item)
            except Exception as exc:
                if _is_permanent(exc):
                    self._items.popleft()      # e.g. a duplicate row: retrying can never succeed
                    _metric(f"persist.{self.name}.discarded")
                    continue
                dependencies.mark_failure("postgres", exc, op=f"{self.name} retry")
                break
            self._items.popleft()
            written += 1
        if written:
            _metric(f"persist.{self.name}.recovered", written)
            dependencies.mark_ok("postgres")
        return written

    def clear(self) -> None:
        self._items.clear()
        self.dropped = 0


def _is_permanent(exc: BaseException) -> bool:
    try:
        from sqlalchemy.exc import IntegrityError, DataError
        return isinstance(exc, (IntegrityError, DataError))
    except Exception:
        return False


segment_buffer = RetryBuffer("segment", maxlen=500)


async def write_segment(row: Dict[str, Any]) -> None:
    from app.db.database import SessionLocal
    from app.db.models import TranscriptSegment
    if SessionLocal is None:
        raise RuntimeError("database not configured")
    async with SessionLocal() as db:
        db.add(TranscriptSegment(**row))
        await db.commit()


async def flush_loop(interval_s: float = 10.0) -> None:
    while True:
        await asyncio.sleep(interval_s)
        if len(segment_buffer):
            try:
                await segment_buffer.flush(write_segment)
            except Exception as exc:   # never let the loop die
                logger.warning("[Reliability] flush pass failed (%s)", type(exc).__name__)
