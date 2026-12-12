"""Rolling per-model health numbers the router scores with: first-token time and recent outcomes.

In-process and bounded (last 200 first-token times and last 50 outcomes per model), so memory stays flat.
Holds model ids and numbers only, never content.
"""
import threading
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, Optional

TTFT_WINDOW = 200
OUTCOME_WINDOW = 50
MIN_SAMPLES = 20   # below this a model has no latency score yet and keeps its static place
MIN_OUTCOMES = 5   # recent calls needed before the error rate counts (a model that always fails has no TTFT)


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

    def record_ttft(self, model: str, ms: float) -> None:
        if not model or ms < 0:
            return
        with self._lock:
            self._ttft.setdefault(model, deque(maxlen=TTFT_WINDOW)).append(float(ms))

    def record_outcome(self, model: str, ok: bool) -> None:
        if not model:
            return
        with self._lock:
            self._outcomes.setdefault(model, deque(maxlen=OUTCOME_WINDOW)).append(bool(ok))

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


route_stats = RouteStats()
