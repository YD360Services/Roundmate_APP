"""
LLD v1.3 Items 57 & 58: OpenTelemetry-Compatible Span Tracing & Operational Metrics.
Propagates trace/correlation IDs across WS, ASR, RAG, LLM, DB, and Workers without attaching PII/audio.
"""
import asyncio
import hashlib
import logging
import re
import time
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Deque, Dict, Any, List, Optional

from app.core.config import settings

_log = logging.getLogger("roundmate.telemetry")


class MetricsRegistry:
    """In-process counters and latency histograms. Names come from app/core/metric_catalog.py (LLD #58);
    an undeclared name is still recorded but counted in `metrics.uncatalogued`."""

    def __init__(self):
        from app.core.metric_catalog import CATALOG
        self.counters: Dict[str, int] = {n: 0 for n, d in CATALOG.items() if d.kind == "counter"}
        self.histograms: Dict[str, List[float]] = {n: [] for n, d in CATALOG.items() if d.kind == "histogram"}
        self.gauges: Dict[str, float] = {}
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

    def set_gauge(self, name: str, value: float) -> None:
        """Current value (memory, threads, startup time): replaced on each sample, not accumulated."""
        self._check(name)
        self.gauges[name] = float(value)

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
            "gauges": dict(self.gauges),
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
            elif d.kind == "gauge":
                row["value"] = self.gauges.get(name)
            else:
                vals = self.histograms.get(name, [])
                row.update(count=len(vals), p50=self.percentile(name, 0.5), p95=self.p95(name))
            out.append(row)
        return out

    def prometheus_text(self) -> str:
        """Prometheus exposition format (counters as *_total, histograms as summary quantiles)."""
        from app.core.metric_catalog import CATALOG
        lines: List[str] = []
        for name in sorted(set(self.counters) | set(self.histograms) | set(self.gauges)):
            prom = "roundmate_" + name.replace(".", "_")
            d = CATALOG.get(name)
            if name in self.gauges:
                lines.append(f"# HELP {prom} {d.description if d else 'uncatalogued'}")
                lines.append(f"# TYPE {prom} gauge")
                lines.append(f"{prom} {self.gauges[name]}")
            elif name in self.histograms:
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


# Span attribute names that could carry content: never recorded or exported (LLD #57, privacy).
_BLOCKED_ATTRS = {"raw_audio", "audio", "transcript", "prompt", "answer", "question", "text", "email", "resume"}
_current_span: "ContextVar[Optional[str]]" = ContextVar("rm_current_span", default=None)
_current_trace: "ContextVar[Optional[str]]" = ContextVar("rm_current_trace", default=None)
_EXPORT_QUEUE_MAX = 2000
_EXPORT_BATCH = 500
_EXPORT_INTERVAL_S = 5.0


def otlp_trace_id(trace_id: Optional[str]) -> str:
    """32-hex OTLP trace id for a RoundMate trace id. W3C `traceparent` and 32-hex ids pass through; anything
    else (e.g. `rm-<16 hex>`) is hashed, so every span of one request lands in the same trace."""
    t = (trace_id or "").strip().lower()
    m = re.fullmatch(r"00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}", t)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9a-f]{32}", t):
        return t
    if not t:
        return uuid.uuid4().hex
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:32]


def _clean_attrs(attributes: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (attributes or {}).items():
        if k.lower() in _BLOCKED_ATTRS or any(b in k.lower() for b in ("transcript", "prompt", "answer_text")):
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v[:200] if isinstance(v, str) else v
    return out


def _otlp_value(v: Any) -> Dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


class SpanTracer:
    """Spans for the answer path (LLD #57). Kept in memory (last 200) and, when OTEL_EXPORTER_OTLP_ENDPOINT is
    set, exported as OTLP/HTTP JSON to any OpenTelemetry backend (Grafana Tempo, Honeycomb, Jaeger, an OTel
    Collector...). Spans carry ids, timings, model names and counts only: never transcript, prompt or answer
    text. Export is batched in the background and bounded: it can't slow a request or grow memory."""

    def __init__(self):
        self.recent_spans: List[Dict[str, Any]] = []
        self._queue: Deque[Dict[str, Any]] = deque(maxlen=_EXPORT_QUEUE_MAX)
        self._flush_task: Optional[asyncio.Task] = None

    @property
    def otlp_endpoint(self) -> str:
        return (getattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "") or "").strip()

    @contextmanager
    def start_span(self, name: str, trace_id: Optional[str] = None, attributes: Optional[Dict[str, Any]] = None,
                   kind: int = 1):
        """Context manager. The yielded dict's "attributes" can be updated before the span ends."""
        span_id = uuid.uuid4().hex[:16]
        parent = _current_span.get()
        trace = trace_id or _current_trace.get() or _ctx_trace_id()
        token = _current_span.set(span_id)
        trace_token = _current_trace.set(trace)
        start_ns = time.time_ns()
        span: Dict[str, Any] = {"trace_id": trace, "span_id": span_id, "name": name,
                                "attributes": dict(attributes or {})}
        status = "ok"
        try:
            yield span
        except BaseException as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
            raise
        finally:
            try:
                _current_span.reset(token)
                _current_trace.reset(trace_token)
            except ValueError:
                pass  # ended in another context (e.g. a streaming response); the parent link is still right
            self.record_span(name, start_ns, time.time_ns(), status=status, attributes=span["attributes"],
                             trace_id=span["trace_id"], parent_span_id=parent, span_id=span_id, kind=kind)

    def current_span_id(self) -> Optional[str]:
        return _current_span.get()

    def current_trace_id(self) -> Optional[str]:
        return _current_trace.get()

    def record_span(self, name: str, start_ns: int, end_ns: int, status: str = "ok",
                    attributes: Optional[Dict[str, Any]] = None, trace_id: Optional[str] = None,
                    parent_span_id: Optional[str] = None, span_id: Optional[str] = None, kind: int = 1) -> None:
        record = {
            "name": name,
            "trace_id": trace_id or _current_trace.get() or _ctx_trace_id(),
            "span_id": span_id or uuid.uuid4().hex[:16],
            "parent_span_id": parent_span_id,
            "start_ns": start_ns,
            "end_ns": end_ns,
            "duration_ms": round((end_ns - start_ns) / 1e6, 2),
            "status": status,
            "kind": kind,
            "attributes": _clean_attrs(attributes),
        }
        self.recent_spans.append(record)
        if len(self.recent_spans) > 200:
            del self.recent_spans[: len(self.recent_spans) - 200]
        if self.otlp_endpoint:
            if len(self._queue) == self._queue.maxlen:
                metrics_registry.incr("trace.spans_dropped")
            self._queue.append(record)
            self._ensure_flusher()

    def _ensure_flusher(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flush_task = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while self._queue:
            await asyncio.sleep(_EXPORT_INTERVAL_S)
            await self.flush()

    def otlp_payload(self, spans: List[Dict[str, Any]]) -> Dict[str, Any]:
        env = getattr(settings, "ENVIRONMENT", "") or "local"
        service = getattr(settings, "OTEL_SERVICE_NAME", "") or "roundmate-backend"
        out = []
        for s in spans:
            span = {
                "traceId": otlp_trace_id(s["trace_id"]),
                "spanId": s["span_id"],
                "name": s["name"],
                "kind": s.get("kind", 1),
                "startTimeUnixNano": str(s["start_ns"]),
                "endTimeUnixNano": str(s["end_ns"]),
                "attributes": [{"key": k, "value": _otlp_value(v)} for k, v in s["attributes"].items()]
                + [{"key": "rm.trace_id", "value": {"stringValue": str(s["trace_id"] or "")}}],
                "status": {"code": 2 if s["status"] == "error" else 1},
            }
            if s.get("parent_span_id"):
                span["parentSpanId"] = s["parent_span_id"]
            out.append(span)
        return {"resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service}},
                {"key": "deployment.environment", "value": {"stringValue": env}},
            ]},
            "scopeSpans": [{"scope": {"name": "roundmate"}, "spans": out}],
        }]}

    async def flush(self) -> int:
        """Send up to one batch of queued spans. Returns how many were exported (0 on failure: they are dropped,
        counted, never retried in a loop that could pile up)."""
        endpoint = self.otlp_endpoint
        if not endpoint or not self._queue:
            return 0
        batch = [self._queue.popleft() for _ in range(min(_EXPORT_BATCH, len(self._queue)))]
        url = endpoint.rstrip("/")
        if not url.endswith("/v1/traces"):
            url += "/v1/traces"
        headers = {"Content-Type": "application/json"}
        for pair in (getattr(settings, "OTEL_EXPORTER_OTLP_HEADERS", "") or "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                headers[k.strip()] = v.strip()
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.post(url, json=self.otlp_payload(batch), headers=headers)
            if res.status_code >= 400:
                raise RuntimeError(f"HTTP {res.status_code}")
        except Exception as exc:
            metrics_registry.incr("trace.export_failed")
            metrics_registry.incr("trace.spans_dropped", len(batch))
            _log.warning("[Trace] OTLP export failed (%s); %d spans dropped", type(exc).__name__, len(batch))
            return 0
        metrics_registry.incr("trace.spans_exported", len(batch))
        return len(batch)


def _ctx_trace_id() -> str:
    try:
        from app.core.context import get_trace_id
        return get_trace_id() or ""
    except Exception:
        return ""


metrics_registry = MetricsRegistry()
span_tracer = SpanTracer()
