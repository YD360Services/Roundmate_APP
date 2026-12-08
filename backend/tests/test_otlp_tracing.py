"""LLD #57: vendor-neutral OTLP/HTTP span export. No content in spans, bounded queue, parent linking."""
import asyncio
from unittest.mock import patch

import pytest

from app.core import telemetry
from app.core.middleware import route_template
from app.core.telemetry import SpanTracer, metrics_registry, otlp_trace_id


def test_otlp_trace_id_shapes():
    tp = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    assert otlp_trace_id(tp) == "a" * 32
    assert otlp_trace_id("C" * 32) == "c" * 32
    rm = otlp_trace_id("rm-0123456789abcdef")
    assert len(rm) == 32 and rm == otlp_trace_id("rm-0123456789abcdef")
    assert len(otlp_trace_id(None)) == 32


def test_content_attributes_are_never_recorded():
    t = SpanTracer()
    t.record_span("x", 0, 1_000_000, attributes={
        "transcript": "hello", "prompt_text": "p", "answer": "a", "question": "q", "email": "e",
        "llm.model": "m", "count": 3, "nested": {"a": 1}, "long": "z" * 500,
    })
    attrs = t.recent_spans[-1]["attributes"]
    assert set(attrs) == {"llm.model", "count", "long"}
    assert len(attrs["long"]) == 200


def test_start_span_links_parent_and_records_status():
    t = SpanTracer()
    with t.start_span("outer", trace_id="rm-1") as outer:
        with t.start_span("inner") as inner:
            inner["attributes"]["n"] = 1
        with pytest.raises(ValueError):
            with t.start_span("failing"):
                raise ValueError("boom")
    by_name = {s["name"]: s for s in t.recent_spans}
    assert by_name["inner"]["parent_span_id"] == outer["span_id"]
    assert by_name["inner"]["attributes"] == {"n": 1}
    assert by_name["failing"]["status"] == "error"
    assert by_name["outer"]["parent_span_id"] is None
    assert t.current_span_id() is None


def test_payload_shape():
    t = SpanTracer()
    t.record_span("GET /api/v1/sessions/{id}", 10, 20, status="error", attributes={"http.status_code": 500, "ok": True,
                  "ratio": 0.5}, trace_id="rm-abc", parent_span_id="1" * 16, span_id="2" * 16, kind=2)
    body = t.otlp_payload(t.recent_spans)
    rs = body["resourceSpans"][0]
    assert {"key": "service.name", "value": {"stringValue": "roundmate-backend"}} in rs["resource"]["attributes"]
    span = rs["scopeSpans"][0]["spans"][0]
    assert span["traceId"] == otlp_trace_id("rm-abc")
    assert span["spanId"] == "2" * 16 and span["parentSpanId"] == "1" * 16
    assert span["kind"] == 2 and span["status"] == {"code": 2}
    assert span["startTimeUnixNano"] == "10" and span["endTimeUnixNano"] == "20"
    values = {a["key"]: a["value"] for a in span["attributes"]}
    assert values["http.status_code"] == {"intValue": "500"}
    assert values["ok"] == {"boolValue": True}
    assert values["ratio"] == {"doubleValue": 0.5}
    assert values["rm.trace_id"] == {"stringValue": "rm-abc"}


def test_no_queue_without_endpoint(monkeypatch):
    monkeypatch.setattr(telemetry.settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "", raising=False)
    t = SpanTracer()
    t.record_span("x", 0, 1)
    assert len(t._queue) == 0 and len(t.recent_spans) == 1


class _Resp:
    def __init__(self, code):
        self.status_code = code


class _Client:
    calls: list = []
    code = 200

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        _Client.calls.append((url, json, headers))
        return _Resp(_Client.code)


def test_flush_posts_batch_with_headers(monkeypatch):
    monkeypatch.setattr(telemetry.settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com/", raising=False)
    monkeypatch.setattr(telemetry.settings, "OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=abc, x-team = t1", raising=False)
    _Client.calls, _Client.code = [], 200
    t = SpanTracer()
    t.record_span("a", 0, 1)
    t.record_span("b", 0, 1)
    before = metrics_registry.counters.get("trace.spans_exported", 0)
    with patch("httpx.AsyncClient", _Client):
        sent = asyncio.run(t.flush())
    assert sent == 2 and len(t._queue) == 0
    url, body, headers = _Client.calls[0]
    assert url == "https://otel.example.com/v1/traces"
    assert headers["x-api-key"] == "abc" and headers["x-team"] == "t1"
    assert len(body["resourceSpans"][0]["scopeSpans"][0]["spans"]) == 2
    assert metrics_registry.counters["trace.spans_exported"] == before + 2


def test_flush_failure_drops_and_counts(monkeypatch):
    monkeypatch.setattr(telemetry.settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com/v1/traces",
                        raising=False)
    _Client.calls, _Client.code = [], 503
    t = SpanTracer()
    t.record_span("a", 0, 1)
    failed = metrics_registry.counters.get("trace.export_failed", 0)
    with patch("httpx.AsyncClient", _Client):
        assert asyncio.run(t.flush()) == 0
    assert _Client.calls[0][0] == "https://otel.example.com/v1/traces"
    assert metrics_registry.counters["trace.export_failed"] == failed + 1
    assert len(t._queue) == 0


def test_queue_is_bounded(monkeypatch):
    monkeypatch.setattr(telemetry.settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com", raising=False)
    t = SpanTracer()
    dropped = metrics_registry.counters.get("trace.spans_dropped", 0)
    for _ in range(telemetry._EXPORT_QUEUE_MAX + 5):
        t.record_span("x", 0, 1)
    assert len(t._queue) == telemetry._EXPORT_QUEUE_MAX
    assert metrics_registry.counters["trace.spans_dropped"] == dropped + 5


def test_route_template_strips_ids():
    assert route_template("/api/v1/sessions/123e4567-e89b-12d3-a456-426614174000/turns/42") == \
        "/api/v1/sessions/{id}/turns/{id}"
    assert route_template("/health") == "/health"


def test_llm_stream_span(monkeypatch):
    from app.services import ai_service

    async def fake_stream(prompt, system_prompt, model=None, response_json=False):
        for c in ("a", "b", "c"):
            yield c

    monkeypatch.setattr(ai_service, "stream_llm", fake_stream)
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda m, s: ["gpt-4o-mini"])
    monkeypatch.setattr(ai_service, "record_model_outcome", lambda *a, **k: None)

    async def run():
        return [c async for c in ai_service.stream_llm_with_failover("secret prompt", "sys", model="gpt-4o-mini")]

    assert asyncio.run(run()) == ["a", "b", "c"]
    span = telemetry.span_tracer.recent_spans[-1]
    assert span["name"] == "llm.stream" and span["status"] == "ok"
    assert span["attributes"]["llm.chunks"] == 3 and span["attributes"]["llm.model"] == "gpt-4o-mini"
    assert "secret prompt" not in str(span)


def test_child_spans_inherit_the_parent_trace():
    t = SpanTracer()
    with t.start_span("ws.answer", trace_id="ans-1"):
        with t.start_span("context.build"):
            pass
        t.record_span("llm.stream", 0, 1, parent_span_id=t.current_span_id())
    assert {s["trace_id"] for s in t.recent_spans} == {"ans-1"}
    assert t.current_trace_id() is None


def test_job_attempt_is_spanned_without_payload():
    from app.core.job_queue import Job, JobQueueManager

    q = JobQueueManager(num_workers=0)

    async def handler(payload):
        return None

    q.register_handler("unit_test_job", handler)
    job = Job(id="j1", job_type="unit_test_job", payload={"email": "x@example.com"}, correlation_id="rm-abc")
    assert asyncio.run(q.process_single_job(job))
    span = telemetry.span_tracer.recent_spans[-1]
    assert span["name"] == "job.unit_test_job" and span["trace_id"] == "rm-abc"
    assert span["attributes"] == {"job.type": "unit_test_job", "job.attempt": 1}
    assert "example.com" not in str(span)
