"""LLD #58: every metric name the code emits is declared in the catalogue."""
import pathlib
import re

from app.core.metric_catalog import CATALOG, TEMPLATE_PREFIXES
from app.core.telemetry import MetricsRegistry

APP = pathlib.Path(__file__).resolve().parents[1] / "app"
LITERAL = re.compile(r"""(?:metrics_registry|_mr|_metric|_job_metric)\.?(?:incr|observe|set_gauge)?\(\s*["']([a-z0-9_.]+)["']""")
TERNARY = re.compile(r"""incr\(\s*["']([a-z0-9_.]+)["']\s+if\s+.+?\s+else\s+["']([a-z0-9_.]+)["']""")


def _emitted():
    names = set()
    for f in APP.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        names.update(LITERAL.findall(text))
        for a, b in TERNARY.findall(text):
            names.update((a, b))
    return names


def test_every_emitted_metric_is_catalogued():
    emitted = _emitted()
    assert len(emitted) > 15  # the scan actually finds the call sites
    missing = sorted(n for n in emitted if n not in CATALOG)
    assert not missing, f"add these to app/core/metric_catalog.py: {missing}"


def test_templated_metrics_expand_and_names_follow_the_rules():
    assert "dep.postgres.failures" in CATALOG and "persist.segment.dropped" in CATALOG
    assert all(p.endswith(".") for p in TEMPLATE_PREFIXES)
    for name, d in CATALOG.items():
        assert re.fullmatch(r"[a-z0-9_]+(\.[a-z0-9_]+)+", name), name
        assert d.kind in ("counter", "histogram", "gauge")
        if d.kind == "gauge":
            assert d.unit in ("mb", "ms", "count"), name
        if d.kind == "histogram":
            assert name.endswith("_ms") and d.unit == "ms", name


def test_uncatalogued_names_are_counted_not_raised():
    reg = MetricsRegistry()
    reg.incr("made.up_metric")
    reg.incr("made.up_metric")
    assert reg.counters["made.up_metric"] == 2
    assert reg.counters["metrics.uncatalogued"] == 1
    assert "made.up_metric" in reg.snapshot()["uncatalogued"]


def test_prometheus_export_and_catalogue_view():
    reg = MetricsRegistry()
    reg.incr("jobs.completed", 3)
    reg.observe("llm.first_token_ms", 900.0)
    text = reg.prometheus_text()
    assert "roundmate_jobs_completed_total 3" in text
    assert 'roundmate_llm_first_token_ms{quantile="0.95"} 900.0' in text
    view = {r["name"]: r for r in reg.catalogue_view()}
    assert view["jobs.completed"]["value"] == 3 and view["llm.first_token_ms"]["count"] == 1


def test_metrics_endpoint_is_admin_only():
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/api/v1/admins/metrics").status_code in (401, 403)


def test_process_gauges_are_sampled_and_exported():
    from app.core import process_stats
    from app.core.telemetry import metrics_registry
    m = process_stats.record_gauges()
    assert m["rss_mb"] > 10 and m["private_mb"] > 10 and m["threads"] >= 1
    assert process_stats.process_start_epoch() is not None
    ms = process_stats.record_startup()
    assert ms is not None and ms > 0
    text = metrics_registry.prometheus_text()
    assert "# TYPE roundmate_process_private_mb gauge" in text and "roundmate_process_startup_ms " in text
    view = {r["name"]: r for r in metrics_registry.catalogue_view()}
    assert view["process.rss_mb"]["value"] and view["process.rss_mb"]["kind"] == "gauge"
