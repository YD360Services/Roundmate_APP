"""Rules-based model router (app/routing): mapping fix, ordering rules, stats, decision log, wiring."""
import asyncio
import time

import pytest

from app.core.config import settings
from app.routing import RouteFeatures, decision_log, route, task_from_prompt
from app.routing.stats import MIN_SAMPLES, RouteStats
from app.services import ai_service

PROVIDERS = {"g1": "google", "g2": "google", "o1": "openai", "a1": "anthropic", "q1": "groq"}


def prov(m):
    return PROVIDERS.get(m, "other")


def healthy_all(p, m):
    return True


def feats(cands, requested="", task="live_answer"):
    return RouteFeatures(task=task, requested_model=requested, candidates=tuple(cands))


def fill(st, model, ttft_ms, n=MIN_SAMPLES, errors=0):
    for _ in range(n):
        st.record_ttft(model, ttft_ms)
        st.record_outcome(model, True)
    for _ in range(errors):
        st.record_outcome(model, False)


# ── Mapping fix ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("alias,expected", [
    ("gpt-6.3-astra", "gpt-6.1-terra"),
    ("gpt-6-astra", "gpt-6.1-terra"),
    ("gemini-4-carbon", "gemini-3.8-flash"),
    ("gemini-4-argon", "gemini-3.8-flash"),
    ("gemini-3.8-flash", "gemini-3.5-flash-lite"),
    ("claude-fable-5.2", "claude-sonnet-5-5"),
    ("claude-fable-5.1", "claude-sonnet-5-5"),
    ("gpt-6.2-sol", "gpt-6-luna"),
    ("gpt-6.1-sol", "gpt-6-luna"),
    ("claude-opus-5-5", "claude-haiku-5-5"),
    ("openai/gpt-oss-20b", "openai/gpt-oss-120b"),
    ("claude-3.5-sonnet", "claude-sonnet-5-5"),     # was sent to Gemini by the bare "3.5" check
    ("claude-3.5-haiku", "claude-haiku-5-5"),
    ("qwen/qwen3.8-27b", "qwen/qwen3.8-27b"),       # was sent to Gemini by the bare "3.8" check
    ("gemini", "gemini-3.8-flash"),
    ("gpt-4o-mini", "gpt-4o-mini"),
])
def test_alias_mapping(alias, expected):
    assert ai_service.resolve_model_by_task(alias, "interview") == expected


def test_grok_is_not_a_provider_any_more():
    # xAI (Grok) was removed: an old saved "grok" pick must never be routed to xAI.
    for alias in ("grok-3", "grok-3-mini"):
        assert not ai_service.resolve_model_by_task(alias, "interview").startswith("grok")
        assert ai_service.provider_of(alias) != "xai"
    assert not hasattr(ai_service, "get_xai_client")


# ── Router rules ─────────────────────────────────────────────────────────────────────────────────

def test_cold_start_keeps_static_order():
    plan = route(feats(["g1", "o1", "a1"]), prov, healthy_all, RouteStats())
    assert list(plan.models) == ["g1", "o1", "a1"]
    assert "static_order" in plan.reasons


def test_user_choice_first_even_if_slower():
    st = RouteStats()
    fill(st, "o1", 3000)
    fill(st, "g1", 300)
    plan = route(feats(["g1", "o1"], requested="o1"), prov, healthy_all, st)
    assert plan.primary == "o1" and "user_choice" in plan.reasons


def test_unhealthy_user_choice_falls_back_and_goes_last():
    plan = route(feats(["o1", "g1", "a1"], requested="o1"), prov, lambda p, m: m != "o1", RouteStats())
    assert plan.primary == "g1"
    assert list(plan.models)[-1] == "o1"
    assert "user_choice_unavailable" in plan.reasons and "cooling:openai" in plan.reasons


def test_scoring_promotes_fast_model_and_demotes_erroring_one():
    st = RouteStats()
    fill(st, "g1", 2400, errors=10)    # over budget and failing
    fill(st, "o1", 400)
    plan = route(feats(["g1", "o1", "a1"]), prov, healthy_all, st)
    assert plan.primary == "o1" and "scored" in plan.reasons
    assert list(plan.models).index("a1") < list(plan.models).index("g1")   # unmeasured beats a bad one


def test_backups_prefer_other_providers_and_are_capped():
    plan = route(feats(["g1", "g2", "o1", "a1", "q1"]), prov, healthy_all, RouteStats())
    assert plan.primary == "g1"
    assert list(plan.backups[:3]) == ["o1", "a1", "q1"]
    assert len(plan.backups) == 3


def test_all_cooling_still_tries_static_order():
    plan = route(feats(["g1", "o1"]), prov, lambda p, m: False, RouteStats())
    assert list(plan.models) == ["g1", "o1"] and "all_cooling" in plan.reasons


def test_no_candidates():
    plan = route(feats([]), prov, healthy_all, RouteStats())
    assert plan.primary == "" and list(plan.models) == []


def test_route_is_fast():
    st = RouteStats()
    for m in PROVIDERS:
        fill(st, m, 500)
    f = feats(list(PROVIDERS))
    t = time.perf_counter()
    for _ in range(1000):
        route(f, prov, healthy_all, st)
    assert (time.perf_counter() - t) / 1000 < 0.001   # well under 1 ms per decision


def test_stats_windows_are_bounded():
    st = RouteStats()
    for i in range(1000):
        st.record_ttft("m", float(i))
        st.record_outcome("m", i % 2 == 0)
    s = st.get("m")
    assert s.samples == 200 and 0.4 <= s.error_rate <= 0.6


def test_task_from_prompt():
    assert task_from_prompt("You are helping a candidate in an interview") == "live_answer"
    assert task_from_prompt("Read this screenshot") == "screenshot"
    assert task_from_prompt("Summarize the notes") == "general"


# ── Wiring ───────────────────────────────────────────────────────────────────────────────────────

def test_flag_off_returns_legacy_chain(monkeypatch):
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", False)
    chain = ai_service.failover_model_chain("gpt-4o-mini", "interview")
    assert chain[0] == "gpt-4o-mini"
    assert "legacy" in chain.reasons


def test_flag_on_uses_router_and_keeps_user_choice(monkeypatch):
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", True)
    chain = ai_service.failover_model_chain("gpt-4o-mini", "interview")
    assert chain[0] == "gpt-4o-mini"
    assert "user_choice" in chain.reasons and chain.policy_version


def test_stream_records_ttft_and_queues_decision_without_content(monkeypatch):
    from app.routing import route_stats
    decision_log.clear()
    route_stats.reset()
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda m, s="": ["bad-model", "good-model"])

    async def fake_stream(prompt, system_prompt, model=None, response_json=False):
        if model == "bad-model":
            raise RuntimeError("down")
        yield "hello"

    monkeypatch.setattr(ai_service, "stream_llm", fake_stream)

    async def run():
        return [c async for c in ai_service.stream_llm_with_failover("SECRET QUESTION", "interview prompt")]

    assert asyncio.run(run()) == ["hello"]
    assert route_stats.get("good-model").samples == 1
    assert route_stats.get("bad-model").error_rate == 1.0
    rows = decision_log.pending()
    assert len(rows) == 1
    row = rows[0]
    assert row["model_used"] == "good-model" and row["failovers"] == 1 and row["status"] == "ok"
    assert row["chain"] == "bad-model,good-model" and row["task"] == "live_answer"
    assert "SECRET" not in repr(row) and "interview prompt" not in repr(row)
    decision_log.clear()


def test_decision_log_drops_unknown_fields_and_truncates():
    decision_log.clear()
    decision_log.record(task="general", routing_mode="legacy", status="ok", prompt="leak", chain="x" * 900)
    row = decision_log.pending()[0]
    assert "prompt" not in row and len(row["chain"]) == 500
    decision_log.clear()


def test_decision_log_flush_writes_rows(tmp_path, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db import database
    from app.db.database import Base
    from app.db.models import RouteDecision

    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "SessionLocal", maker)
        decision_log.clear()
        decision_log.record(task="live_answer", routing_mode="smart", status="ok", model_used="m", failovers=0,
                            first_token_ms=420.0)
        assert await decision_log.flush() == 1
        async with maker() as db:
            rows = (await db.execute(select(RouteDecision))).scalars().all()
        await engine.dispose()
        return rows

    rows = asyncio.run(run())
    assert len(rows) == 1 and rows[0].model_used == "m" and rows[0].first_token_ms == 420.0
    assert decision_log.pending() == []
