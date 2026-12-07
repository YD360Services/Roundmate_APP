"""
LLD v1.3 Items 57 & 58: OpenTelemetry-Compatible Span Tracing & Operational Metrics.
Propagates trace/correlation IDs across WS, ASR, RAG, LLM, DB, and Workers without attaching PII/audio.
"""
import time
import uuid
from contextlib import contextmanager
from typing import Dict, Any, List, Optional

from app.core.config import settings


class MetricsRegistry:
    """In-process counters and latency histograms. Names come from app/core/metric_catalog.py (LLD #58);
    an undeclared name is still recorded but counted in `metrics.uncatalogued`."""

    def __init__(self):
        from app.core.metric_catalog import CATALOG
        self.counters: Dict[str, int] = {n: 0 for n, d in CATALOG.items() if d.kind == "counter"}
        self.histograms: Dict[str, List[float]] = {n: [] for n, d in CATALOG.items() if d.kind == "histogram"}
        self.uncatalogued: set = set()

    def _check(self, name: str) -> None:
        from app.core.metric_catalog import is_catalogued
        if not is_catalogued(name) and name not in self.uncatalogued:
            self.uncatalogued.add(name)
            self.counters["metrics.uncatalogued"] = self.counters.get("metrics.uncatalogued", 0) + 1

    def incr(self, name: str, amount: int = 1) -> None:
        self._check(name)
        self.counters[name] = self.counters.get(name, 0) + amount

    def observe(self, name: str, value_ms: float) -> None:
        self._check(name)
        bucket = self.histograms.setdefault(name, [])
        bucket.append(round(value_ms, 2))
        if len(bucket) > 1000:
            del bucket[: len(bucket) - 1000]

    def percentile(self, name: str, q: float) -> float:
        vals = sorted(self.histograms.get(name, []))
        if not vals:
            return 0.0
        return vals[min(len(vals) - 1, int(q * len(vals)))]

    def p95(self, name: str) -> float:
        return self.percentile(name, 0.95)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "counters": dict(self.counters),
            "p95_ms": {k: self.p95(k) for k in self.histograms},
            "uncatalogued": sorted(self.uncatalogued),
        }

    def catalogue_view(self) -> List[Dict[str, Any]]:
        """Every catalogued metric with its current value (admin view)."""
        from app.core.metric_catalog import CATALOG
        out: List[Dict[str, Any]] = []
        for name, d in sorted(CATALOG.items()):
            row: Dict[str, Any] = {"name": name, "kind": d.kind, "unit": d.unit,
                                   "description": d.description, "alert": d.alert}
            if d.kind == "counter":
                row["value"] = self.counters.get(name, 0)
            else:
                vals = self.histograms.get(name, [])
                row.update(count=len(vals), p50=self.percentile(name, 0.5), p95=self.p95(name))
            out.append(row)
        return out

    def prometheus_text(self) -> str:
        """Prometheus exposition format (counters as *_total, histograms as summary quantiles)."""
        from app.core.metric_catalog import CATALOG
        lines: List[str] = []
        for name in sorted(set(self.counters) | set(self.histograms)):
            prom = "roundmate_" + name.replace(".", "_")
            d = CATALOG.get(name)
            if name in self.histograms:
                lines.append(f"# HELP {prom} {d.description if d else 'uncatalogued'}")
                lines.append(f"# TYPE {prom} summary")
                for q in (0.5, 0.95):
                    lines.append(f'{prom}{{quantile="{q}"}} {self.percentile(name, q)}')
                lines.append(f"{prom}_count {len(self.histograms[name])}")
            else:
                lines.append(f"# HELP {prom}_total {d.description if d else 'uncatalogued'}")
                lines.append(f"# TYPE {prom}_total counter")
                lines.append(f"{prom}_total {self.counters.get(name, 0)}")
        return "\n".join(lines) + "\n"


class SpanTracer:
    def __init__(self):
        self.otlp_endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT
        self.recent_spans: List[Dict[str, Any]] = []

    @contextmanager
    def start_span(self, name: str, trace_id: Optional[str] = None, attributes: Optional[Dict[str, Any]] = None):
        span_id = uuid.uuid4().hex[:16]
        t_start = time.perf_counter()
        status = "ok"
        try:
            yield {"trace_id": trace_id or uuid.uuid4().hex, "span_id": span_id, "name": name}
        except Exception:
            status = "error"
            raise
        finally:
            duration_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            record = {
                "name": name,
                "trace_id": trace_id,
                "span_id": span_id,
                "duration_ms": duration_ms,
                "status": status,
                "attributes": {
                    k: v for k, v in (attributes or {}).items()
                    if k not in ("raw_audio", "transcript", "prompt", "answer")
                },
            }
            self.recent_spans.append(record)
            if len(self.recent_spans) > 200:
                del self.recent_spans[: len(self.recent_spans) - 200]


metrics_registry = MetricsRegistry()
span_tracer = SpanTracer()
