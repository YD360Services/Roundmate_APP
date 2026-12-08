"""LLD #65/#66 tooling: golden-answer rule scoring and latency percentiles (no network)."""
import importlib.util
import json
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("eval_answers", os.path.join(HERE, "scripts", "eval_answers.py"))
ea = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ea)


def test_scoring_rules():
    item = {"must_include": ["token bucket|sliding window", "redis"], "must_not_include": ["as an AI"],
            "max_words": 12, "experience_allowed": False}
    assert ea.score_answer(item, "Use a token bucket stored in Redis per client.")["pass"]
    r = ea.score_answer(item, "Use a sliding window. As an AI I built this at my company with Redis.")
    assert not r["pass"]
    joined = " ".join(r["failures"])
    assert "forbidden: as an AI" in joined and "experience claim" in joined
    assert ea.score_answer(item, "Use a leaky bucket in memory.")["failures"][:2] == [
        "missing: token bucket|sliding window", "missing: redis"]
    assert "too long" in " ".join(ea.score_answer(item, "token bucket redis " + "word " * 20)["failures"])
    assert ea.score_answer({"experience_allowed": True}, "I built a rate limiter at my last company.")["pass"]
    assert ea.score_answer({}, "  ")["failures"] == ["empty answer"]


def test_percentiles_and_summary():
    assert ea.percentile([], 95) is None
    assert ea.percentile([100, 200, 300, 400], 50) == 200
    assert ea.percentile(list(range(1, 101)), 95) == 95
    rows = [{"status": 200, "ttft_ms": 800, "total_ms": 3000, "score": {"pass": True}},
            {"status": 200, "ttft_ms": 1600, "total_ms": 4000, "score": {"pass": False}},
            {"status": 503, "ttft_ms": None, "total_ms": 50, "score": {"pass": False}}]
    s = ea.summarize(rows)
    assert (s["ok"], s["errors"], s["passed"], s["ttft_p95_ms"]) == (2, 1, 1, 1600)


def test_example_golden_file_loads():
    items = ea.load_golden(os.path.join(HERE, "evals", "golden_answers.example.jsonl"))
    assert len(items) == 5 and all(i["question"] and i["id"] for i in items)
    json.dumps(items)


def test_refuses_to_run_without_a_token(monkeypatch):
    monkeypatch.delenv("RM_API_TOKEN", raising=False)
    assert ea.main([os.path.join(HERE, "evals", "golden_answers.example.jsonl")]) == 2
