"""Intelligence Routing LLD Part B (target design): one test group per acceptance check."""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.core.model_registry import ModelRegistry
from app.routing import RouteContext, RouteFeatures, route
from app.routing import policy as policy_mod
from app.routing.profile import question_profile
from app.routing.quality import QUALITY_PRIOR, QualityStore
from app.routing.stats import MIN_SAMPLES, SIGNAL_BAD, SIGNAL_KEPT, RouteStats

REAL = {"claude-sonnet-5-5": "anthropic", "gpt-6.1-terra": "openai", "gemini-3.8-flash": "google",
        "gemini-3.5-flash-lite": "google", "openai/gpt-oss-120b": "groq"}


def prov(m):
    return REAL.get(m, "other")


def healthy(p, m):
    return True


def warm(latencies, st=None):
    st = st or RouteStats()
    for m, ms in latencies.items():
        for _ in range(MIN_SAMPLES):
            st.record_ttft(m, ms)
            st.record_outcome(m, True)
    return st


class FakeCache:
    def __init__(self):
        self.data = {}

    async def get_cached_item(self, key):
        return self.data.get(key)

    async def set_cached_item(self, key, content, expire_seconds=0):
        self.data[key] = content


@pytest.fixture
def cache(monkeypatch):
    from app.cache import redis as redis_mod
    from app.routing import stats as stats_mod
    fake = FakeCache()
    monkeypatch.setattr(redis_mod, "redis_cache", fake)
    monkeypatch.setattr(stats_mod, "_restore_attempted", True)
    return fake


# ── B.4 question profile ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question,expected", [
    ("Write a function that reverses a linked list", "coding"),
    ("How would you design a URL shortener that scales to millions of users?", "design"),
    ("Tell me about a time you had a conflict with a teammate", "behavioral"),
    ("What is encapsulation in object oriented programming?", "conceptual"),
])
def test_question_types(question, expected):
    assert question_profile(question)[0] == expected


def test_follow_up_takes_the_previous_questions_type():
    qtype, _ = question_profile("How do you use it in practice?",
                                previous_question="Write a function that reverses a linked list")
    assert qtype == "coding"
    assert question_profile("")[0] == "any"


def test_design_questions_are_high_complexity_and_get_more_speed_budget():
    _, complexity = question_profile("How would you design a rate limiter for a public API?")
    assert complexity == "high"
    f = RouteFeatures(task="live_answer", complexity="high")
    assert f.speed_budget_ms == int(1500 * 1.3) and f.latency_budget_ms == 1500


def test_question_aware_kill_switch(monkeypatch):
    monkeypatch.setattr(settings, "ROUTING_QUESTION_AWARE", False)
    ctx = RouteContext.for_question("Write a function that reverses a linked list")
    assert (ctx.question_type, ctx.complexity) == ("any", "normal")


# ── B.3 measured quality per type, decay, kill switch ────────────────────────────────────────────

def test_per_type_quality_routes_coding_and_conceptual_differently():
    qs = QualityStore()
    for qt, good, weak in (("coding", "gpt-6.1-terra", "claude-sonnet-5-5"),
                           ("conceptual", "claude-sonnet-5-5", "gpt-6.1-terra")):
        qs.set("live_answer", good, 0.97, 30, question_type=qt)
        qs.set("live_answer", weak, 0.70, 30, question_type=qt)
    st = warm({"claude-sonnet-5-5": 900, "gpt-6.1-terra": 900})
    cands = ("claude-sonnet-5-5", "gpt-6.1-terra")
    coding = route(RouteFeatures(task="live_answer", candidates=cands, question_type="coding"), prov, healthy, st, qs)
    concept = route(RouteFeatures(task="live_answer", candidates=cands, question_type="conceptual"), prov, healthy,
                    st, qs)
    assert coding.primary == "gpt-6.1-terra" and "qtype:coding" in coding.reasons
    assert concept.primary == "claude-sonnet-5-5"
    assert "quality:measured" in coding.reasons


def test_unmeasured_type_falls_back_to_the_any_score_then_the_prior():
    qs = QualityStore()
    qs.set("live_answer", "gpt-6.1-terra", 0.5, 30)
    assert qs.get_or_prior("live_answer", "gpt-6.1-terra", "behavioral") == 0.5
    assert qs.get_or_prior("live_answer", "claude-sonnet-5-5", "behavioral") == QUALITY_PRIOR["claude-sonnet-5-5"]
    assert qs.source("live_answer", "claude-sonnet-5-5") == "prior"
    assert qs.source("live_answer", "made-up") == "none"


def test_stale_scores_fade_back_to_the_prior():
    qs = QualityStore()
    prior = QUALITY_PRIOR["gpt-6.1-terra"]
    now = datetime.now(timezone.utc)
    qs.set("live_answer", "gpt-6.1-terra", 0.5, 30, updated_at=now - timedelta(days=60))
    assert qs.get("live_answer", "gpt-6.1-terra") == pytest.approx((0.5 + prior) / 2, abs=0.01)
    qs.set("live_answer", "gpt-6.1-terra", 0.5, 30, updated_at=now - timedelta(days=120))
    assert qs.get_or_prior("live_answer", "gpt-6.1-terra") == pytest.approx(prior)


def test_quality_source_prior_switch_ignores_measurements(monkeypatch):
    qs = QualityStore()
    qs.set("live_answer", "gpt-6.1-terra", 0.1, 30)
    monkeypatch.setattr(settings, "ROUTING_QUALITY_SOURCE", "prior")
    assert qs.get_or_prior("live_answer", "gpt-6.1-terra") == QUALITY_PRIOR["gpt-6.1-terra"]


def test_registry_tier_overrides_the_in_code_prior(monkeypatch):
    from app.core import model_registry as reg_mod
    monkeypatch.setitem(reg_mod.model_registry._tier_priors, "gpt-6.1-terra", 0.99)
    assert QualityStore().get_or_prior("live_answer", "gpt-6.1-terra") == 0.99


# ── B.5 online quality signals ───────────────────────────────────────────────────────────────────

def test_online_signals_are_bounded_and_need_enough_answers():
    st = RouteStats()
    for _ in range(10):
        st.record_signal("m", "coding", SIGNAL_BAD)
    assert st.quality_adjustment("m", "coding") == 0.0              # fewer than MIN_SIGNALS
    for _ in range(100):
        st.record_signal("m", "coding", SIGNAL_BAD)
    assert st.quality_adjustment("m", "coding") == -0.05
    for _ in range(200):
        st.record_signal("m", "coding", SIGNAL_KEPT)
    assert st.quality_adjustment("m", "coding") == pytest.approx(0.05)


def test_a_model_failing_validation_loses_its_auto_share_within_50_answers():
    st = warm({"claude-sonnet-5-5": 1000, "gpt-6.1-terra": 1000, "gemini-3.8-flash": 1000})
    cands = ("claude-sonnet-5-5", "gpt-6.1-terra", "gemini-3.8-flash")

    def share():
        n = 0
        for x in range(200):
            plan = route(RouteFeatures(task="live_answer", candidates=cands), prov, healthy, st, QualityStore(),
                         vary_margin=0.10, rng=lambda: x / 200)
            n += plan.primary == "claude-sonnet-5-5"
        return n / 200

    before = share()
    for _ in range(50):
        st.record_signal("claude-sonnet-5-5", "any", SIGNAL_BAD)
    after = share()
    assert before > 0.3 and after < before / 2


# ── B.9 sticky routing ───────────────────────────────────────────────────────────────────────────

def test_final_answer_reuses_the_provisional_model_while_healthy():
    st = warm({"claude-sonnet-5-5": 900, "gemini-3.8-flash": 900})
    cands = ("claude-sonnet-5-5", "gemini-3.8-flash")
    plan = route(RouteFeatures(task="live_answer", candidates=cands, sticky_model="gemini-3.8-flash"), prov,
                 healthy, st, QualityStore(), vary_margin=0.2)
    assert plan.primary == "gemini-3.8-flash" and "sticky" in plan.reasons
    plan = route(RouteFeatures(task="live_answer", candidates=cands, sticky_model="gemini-3.8-flash"), prov,
                 lambda p, m: m != "gemini-3.8-flash", st, QualityStore())
    assert plan.primary == "claude-sonnet-5-5" and "sticky_unavailable" in plan.reasons


def test_final_answer_does_not_stick_to_a_clearly_worse_provisional_model():
    """Quality over speed: the provisional answer (600 ms budget) went to a fast model; the final answer must not
    inherit it when a clearly better model is healthy (0.95 vs 0.78 > STICKY_QUALITY_MARGIN)."""
    st = warm({"claude-sonnet-5-5": 1000, "openai/gpt-oss-120b": 350})
    cands = ("openai/gpt-oss-120b", "claude-sonnet-5-5")
    plan = route(RouteFeatures(task="live_answer", candidates=cands, sticky_model="openai/gpt-oss-120b"), prov,
                 healthy, st, QualityStore())
    assert plan.primary == "claude-sonnet-5-5"
    assert "sticky_skipped:quality" in plan.reasons and "sticky" not in plan.reasons


def test_reasking_after_a_final_answer_is_not_pinned_to_the_same_model(cache, monkeypatch):
    from app.routing import live

    async def go():
        ctx = RouteContext(question_type="behavioral", model_used="gemini-3.8-flash")
        await live.remember("s3", "Tell me about a time you failed", ctx, final=True)
        return await live.route_context("s3", "Tell me about a time you failed")
    assert asyncio.run(go()).sticky_model == ""


def test_hedge_races_a_fast_enough_backup_when_the_first_is_too_slow():
    st = warm({"claude-sonnet-5-5": 1100, "gpt-6.1-terra": 1300, "gemini-3.8-flash": 700})
    cands = ("claude-sonnet-5-5", "gpt-6.1-terra", "gemini-3.8-flash")
    plan = route(RouteFeatures(task="live_answer", candidates=cands, question_type="behavioral"), prov, healthy, st,
                 QualityStore(), hedging=True)
    assert plan.primary == "claude-sonnet-5-5"
    assert plan.backups[0] == "gemini-3.8-flash" and "gpt-6.1-terra" in plan.backups
    assert "hedge_backup_moved" in plan.reasons
    # Never before the primary's typical first token: the backup only covers slow tails.
    assert plan.hedge_after_ms is not None and plan.hedge_after_ms >= 1100


def test_route_context_reads_the_sticky_model_and_counts_a_quick_reask(cache, monkeypatch):
    from app.routing import live, route_stats
    route_stats.reset()

    async def go():
        prov_ctx = RouteContext(question_type="coding", model_used="gemini-3.8-flash", policy_version="v")
        await live.remember("s1", "Write a function that reverses a linked list", prov_ctx, final=False)
        final_ctx = await live.route_context("s1", "Write a function that reverses a linked list")
        assert final_ctx.sticky_model == "gemini-3.8-flash"
        provisional = await live.route_context("s1", "Write a function that reverses a linked list",
                                               is_provisional=True)
        assert provisional.sticky_model == ""
        final_ctx.model_used = "gemini-3.8-flash"
        await live.remember("s1", "Write a function that reverses a linked list", final_ctx, final=True)
        await live.route_context("s1", "Write a function that reverses a linked list")   # asked again at once
    asyncio.run(go())
    sig = route_stats.export_state()["gemini-3.8-flash"]["sig"]
    assert SIGNAL_BAD in sig["coding"]
    assert "linked list" not in json.dumps(cache.data)               # hashes and ids only


def test_sticky_switch_off(cache, monkeypatch):
    from app.routing import live
    monkeypatch.setattr(settings, "ROUTING_STICKY_PER_QUESTION", False)

    async def go():
        await live.remember("s2", "Explain the CAP theorem please", RouteContext(model_used="m1"), final=False)
        return await live.route_context("s2", "Explain the CAP theorem please")
    assert asyncio.run(go()).sticky_model == ""


def test_promotion_is_rejected_when_the_route_changed(monkeypatch):
    from app.api import websockets as ws
    from app.core import model_registry as reg_mod
    rec = {"model_used": "gemini-3.8-flash", "policy_version": policy_mod.POLICY_VERSION}
    assert ws._route_mismatch("s1", rec) is None
    monkeypatch.setattr(reg_mod.model_registry, "is_model_healthy", lambda p, m: False)
    assert ws._route_mismatch("s1", rec) == "route_changed"
    assert ws._route_mismatch("s1", {"model_used": "x", "policy_version": "old"}) == "policy_changed"
    assert ws._route_mismatch("s1", {}) is None


# ── B.7 shared state ─────────────────────────────────────────────────────────────────────────────

def test_two_instances_share_speed_numbers(cache):
    from app.routing import stats as stats_mod
    a, b = RouteStats(), RouteStats()

    async def go():
        warm({"m1": 400}, a)
        assert await stats_mod.save(a)                  # nothing stored yet: a's windows become the shared state
        assert await stats_mod.pull(b)                  # b sees a's numbers without writing
        assert b.get("m1").samples == MIN_SAMPLES
        warm({"m2": 700}, b)
        assert await stats_mod.save(b)                  # b adds its own on top of the stored ones
        assert await stats_mod.pull(a)
    asyncio.run(go())
    for inst in (a, b):
        assert inst.get("m1").samples == MIN_SAMPLES and inst.get("m2").samples == MIN_SAMPLES


def test_failed_sync_keeps_the_deltas(monkeypatch):
    from app.cache import redis as redis_mod
    from app.routing import stats as stats_mod
    monkeypatch.setattr(stats_mod, "_restore_attempted", True)

    class Broken:
        async def get_cached_item(self, key):
            raise ConnectionError("down")

        async def set_cached_item(self, key, content, expire_seconds=0):
            raise ConnectionError("down")
    monkeypatch.setattr(redis_mod, "redis_cache", Broken())
    st = RouteStats()
    st.record_ttft("m1", 300)
    assert asyncio.run(stats_mod.save(st)) is False
    assert st.take_pending()["m1"]["ttft"] == [300.0]


def test_a_rate_limit_on_one_instance_protects_the_other(cache):
    a, b = ModelRegistry(), ModelRegistry()
    a.record_failure("groq", "openai/gpt-oss-120b", error_code=429)
    assert b.is_model_healthy("groq", "openai/gpt-oss-120b")

    async def go():
        await a.sync_cooldowns()
        await b.sync_cooldowns()
    asyncio.run(go())
    assert not b.is_model_healthy("groq", "openai/gpt-oss-120b")
    assert b.is_model_healthy("groq", "other-model")


def test_shared_state_switch_off_skips_pull(cache, monkeypatch):
    from app.routing import stats as stats_mod
    monkeypatch.setattr(settings, "ROUTING_SHARED_STATE", False)
    cache.data[stats_mod.PERSIST_KEY] = json.dumps({"m1": {"ttft": [1] * MIN_SAMPLES, "ok": [1]}})
    st = RouteStats()
    assert asyncio.run(stats_mod.pull(st)) is False and st.get("m1").samples == 0


# ── B.8 half-open circuits ───────────────────────────────────────────────────────────────────────

def test_half_open_lets_exactly_one_probe_through(monkeypatch):
    reg = ModelRegistry()
    reg.record_failure("groq", "m", error_code=429)
    assert reg.circuit_state("groq", "m") == "open" and not reg.is_model_healthy("groq", "m")
    reg._model_cooldowns["groq:m"] = time.time() - 1                  # cooldown over
    assert reg.circuit_state("groq", "m") == "half_open"
    assert reg.is_model_healthy("groq", "m") and reg.begin_attempt("groq", "m")
    assert not reg.begin_attempt("groq", "m") and not reg.is_model_healthy("groq", "m")   # probe in flight
    reg.record_success("groq", "m")
    assert reg.circuit_state("groq", "m") == "closed" and reg.begin_attempt("groq", "m")


def test_failed_probe_doubles_the_cooldown():
    reg = ModelRegistry()
    reg.record_failure("google", "x", error_code=500)
    reg.record_failure("google", "x", error_code=500)
    reg.record_failure("google", "x", error_code=500)                # provider circuit opens (30 s)
    first = reg._tripped["p:google"]
    reg._provider_cooldowns["google"] = time.time() - 1
    assert reg.begin_attempt("google", "x")                           # the probe
    reg.record_failure("google", "x", error_code=500)
    assert reg._tripped["p:google"] == 2 * first
    assert reg.circuit_state("google", "x") == "open"


def test_stream_skips_a_model_whose_probe_is_running(monkeypatch):
    from app.core import model_registry as reg_mod
    from app.services import ai_service
    reg = ModelRegistry()
    monkeypatch.setattr(reg_mod, "model_registry", reg)
    reg._tripped["m:google:busy"] = 30.0
    reg._probing["m:google:busy"] = time.time()
    used = []

    async def first_token(prompt, system, model, response_json):
        used.append(model)

        async def rest():
            if False:
                yield ""
        return rest(), "hi", 10.0
    monkeypatch.setattr(ai_service, "_first_token", first_token)
    monkeypatch.setattr(ai_service, "provider_of", lambda m: "google" if m == "busy" else "openai")
    ctx = RouteContext()

    async def go():
        return [c async for c in ai_service.stream_llm_with_failover("p", "s", chain=["busy", "ok"], route_ctx=ctx)]
    assert asyncio.run(go()) == ["hi"]
    assert used == ["ok"] and ctx.model_used == "ok"


# ── B.11 registry-driven candidates ──────────────────────────────────────────────────────────────

def test_registry_live_eligible_limits_auto_live_candidates(monkeypatch):
    from app.core import model_registry as reg_mod
    from app.services import ai_service
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", False)
    for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(settings, key, "test-key")
    monkeypatch.setattr(ai_service, "is_gemini_disabled", lambda: False)
    monkeypatch.setattr(reg_mod.model_registry, "_live_eligible", {"claude-sonnet-5-5", "gpt-6.1-terra"})
    chain = ai_service.failover_model_chain("auto", "candidate interview", task="live_answer")
    assert set(chain) == {"claude-sonnet-5-5", "gpt-6.1-terra"}
    picked = ai_service.failover_model_chain("gemini-3.8-flash", "candidate interview", task="live_answer")
    assert len(set(picked) - {"claude-sonnet-5-5", "gpt-6.1-terra"}) > 0      # a hand-picked model isn't limited
    monkeypatch.setattr(reg_mod.model_registry, "_live_eligible", None)
    assert len(ai_service.failover_model_chain("auto", "candidate interview", task="live_answer")) > 2


def test_registry_sync_reads_live_eligible_and_tiers():
    from app.db.models import LLMModelRegistryRecord
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.db.database import Base

    async def go():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        reg = ModelRegistry()
        async with Session() as db:
            db.add(LLMModelRegistryRecord(provider="anthropic", model_id="claude-sonnet-5-5", live_eligible=True,
                                          tier_prior=0.9))
            db.add(LLMModelRegistryRecord(provider="groq", model_id="openai/gpt-oss-120b", live_eligible=False))
            await db.commit()
            await reg.sync_with_db(db)
        await engine.dispose()
        return reg
    reg = asyncio.run(go())
    assert reg.live_eligible() == {"claude-sonnet-5-5"} and reg.tier_prior("claude-sonnet-5-5") == 0.9


# ── B.12 canary, SLOs, replay ────────────────────────────────────────────────────────────────────

def test_canary_is_stable_per_session_and_tagged(monkeypatch):
    monkeypatch.setattr(settings, "ROUTING_CANARY_PERCENT", 50.0)
    monkeypatch.setattr(settings, "ROUTING_CANARY_WEIGHTS", '{"w_quality": 0.0}')
    sessions = [f"s{i}" for i in range(200)]
    canary = [s for s in sessions if policy_mod.policy_for(s) is not policy_mod.DEFAULT_POLICY]
    assert 60 < len(canary) < 140
    assert all(policy_mod.policy_for(s).version.startswith(policy_mod.POLICY_VERSION + "+canary-") for s in canary)
    assert [s for s in sessions if policy_mod.policy_for(s) is not policy_mod.DEFAULT_POLICY] == canary   # stable
    st = warm({"claude-sonnet-5-5": 1300, "openai/gpt-oss-120b": 300})
    plan = route(RouteFeatures(task="live_answer", candidates=("claude-sonnet-5-5", "openai/gpt-oss-120b"),
                               bucket_key=canary[0]), prov, healthy, st, QualityStore())
    assert plan.primary == "openai/gpt-oss-120b"                       # quality weight 0: speed decides
    assert "policy:canary" in plan.reasons and plan.policy_version.endswith(policy_mod.policy_for(canary[0]).version[-6:])


def test_bad_canary_weights_are_ignored(monkeypatch):
    assert policy_mod.canary_policy("not json") is None
    assert policy_mod.canary_policy('{"w_quality": -1}') is None
    assert policy_mod.canary_policy("") is None


def test_slo_compute():
    from app.routing import slo
    rows = ([{"task": "live_answer", "status": "ok", "failovers": 0, "first_token_ms": 800, "hedged": False,
              "reasons": "task:live_answer,varied:3", "model_used": "a", "question_type": "coding"}] * 19
            + [{"task": "live_answer", "status": "ok", "failovers": 1, "first_token_ms": 2500, "hedged": True,
                "reasons": "task:live_answer", "model_used": "b", "question_type": "design"}])
    out = slo.compute(rows)
    assert out["measured"]["failover_rate"] == 0.05 and out["status"]["failover_rate"] == "not_met"
    assert out["status"]["live_first_token_p95_ms"] == "met"
    assert out["measured"]["auto_pool_median"] == 3.0
    assert out["by_question_type"]["design"]["answers"] == 1
    assert slo.compute([])["status"]["hedge_rate"] == "no_data"


def test_replay_reports_how_picks_would_change():
    from app.routing.replay import replay
    rows = []
    for i in range(30):
        rows.append({"task": "live_answer", "chain": "claude-sonnet-5-5,openai/gpt-oss-120b",
                     "model_used": "claude-sonnet-5-5", "first_token_ms": 1300, "status": "ok",
                     "question_type": "conceptual", "created_at": f"2026-12-14T10:{i:02d}"})
        rows.append({"task": "live_answer", "chain": "claude-sonnet-5-5,openai/gpt-oss-120b",
                     "model_used": "openai/gpt-oss-120b", "first_token_ms": 300, "status": "ok",
                     "question_type": "conceptual", "created_at": f"2026-12-14T11:{i:02d}"})
    report = replay(rows, '{"w_quality": 0.0}', QualityStore(), provider_of=prov)
    assert report["replayed"] == 60 and report["changed_share"] == 1.0
    assert report["picks"]["baseline"] == {"claude-sonnet-5-5": 60}
    assert report["picks"]["candidate"] == {"openai/gpt-oss-120b": 60}
    assert report["expected_quality"]["baseline"] > report["expected_quality"]["candidate"]
    with pytest.raises(ValueError):
        replay(rows, "", QualityStore(), provider_of=prov)


def test_golden_set_names_only():
    from app.routing.evals import golden_path
    assert golden_path("golden_answers.starter.jsonl").endswith("golden_answers.starter.jsonl")
    for bad in ("../.env", "evals/golden_answers.starter.jsonl", "x.txt", "missing.jsonl"):
        with pytest.raises(ValueError):
            golden_path(bad)


def test_registry_sync_logs_at_info_only_when_something_changed():
    import logging
    from sqlalchemy import update
    from app.db.models import LLMModelRegistryRecord
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.db.database import Base

    records = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(record)

    log = logging.getLogger("roundmate.model_registry")
    handler, old_level, old_disabled = Grab(level=logging.DEBUG), log.level, log.disabled
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    log.disabled = False

    def infos():
        n = sum(1 for r in records if r.levelno == logging.INFO and "synced" in r.getMessage())
        records.clear()
        return n

    async def go():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        reg = ModelRegistry()
        out = []
        async with Session() as db:
            for _ in range(3):                                   # first sync seeds, then two unchanged syncs
                records.clear()
                await reg.sync_with_db(db)
                out.append(infos())
            await db.execute(update(LLMModelRegistryRecord).where(LLMModelRegistryRecord.model_id == "claude-sonnet-5-5")
                             .values(live_eligible=True))
            await db.commit()
            await reg.sync_with_db(db)                           # Auto's live list changed
            out.append(infos())
        await engine.dispose()
        return out

    try:
        assert asyncio.run(go()) == [1, 1, 0, 1]
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)
        log.disabled = old_disabled


def test_fixed_temperature_models_get_no_temperature():
    from app.services.llm_adapter import LLMRequest, OpenAICompatibleAdapter, accepts_temperature
    for m in ("gpt-6.1-terra", "gpt-6-luna", "gpt-5", "o3-mini", "o1"):
        assert not accepts_temperature(m), m
        assert "temperature" not in OpenAICompatibleAdapter._kwargs(LLMRequest(prompt="q", model_id=m), stream=True)
    for m in ("gpt-4o", "gpt-4o-mini", "openai/gpt-oss-120b", "llama-3.3-70b"):
        assert accepts_temperature(m), m
        assert OpenAICompatibleAdapter._kwargs(LLMRequest(prompt="q", model_id=m), stream=True)["temperature"] == 0.3


def test_eval_default_models_cover_the_whole_auto_pool(monkeypatch):
    from app.core.config import settings
    from app.services import ai_service
    from app.routing.evals import default_models
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(settings, k, "x", raising=False)
    monkeypatch.setattr(ai_service, "is_gemini_disabled", lambda: False)
    models = default_models()
    chain = ai_service.failover_model_chain(None, "candidate interview", task="live_answer")
    assert set(chain) <= set(models)
    assert {"claude-sonnet-5-5", "gpt-6.1-terra", "gpt-6-luna", "claude-haiku-5-5",
            "openai/gpt-oss-120b", "gemini-3.8-flash"} <= set(models)
    assert len(models) == len(set(models)) == 7          # 7 since xAI (Grok) was removed; the routed chain is only primary + backups


# ── hedge rate counts real races; labels; eval speed and no-fallback ─────────────────────────────────────────────

def _hedge_run(monkeypatch, primary_delay):
    from app.routing import RouteContext
    from app.routing.router import ModelChain
    from app.services import ai_service

    async def fake(prompt, system_prompt, model=None, response_json=False):
        await asyncio.sleep(primary_delay if model == "g1" else 0.0)
        yield f"{model}-a"
    monkeypatch.setattr(ai_service, "stream_llm", fake)
    chain = ModelChain(["g1", "o1"])
    chain.hedge_after_ms, chain.task = 100, "live_answer"
    ctx = RouteContext()

    async def go():
        return [c async for c in ai_service.stream_llm_with_failover("p", "candidate", model="g1", chain=chain,
                                                                     route_ctx=ctx)]
    return asyncio.run(go()), ctx


def test_fast_primary_is_not_counted_as_hedged(monkeypatch):
    out, ctx = _hedge_run(monkeypatch, 0.0)
    assert out == ["g1-a"] and ctx.hedged is False      # the backup was armed but never called


def test_slow_primary_is_counted_as_hedged(monkeypatch):
    out, ctx = _hedge_run(monkeypatch, 0.5)
    assert out == ["o1-a"] and ctx.hedged is True


def test_scored_label_when_measured_quality_keeps_the_static_winner():
    from app.routing.stats import RouteStats
    q = QualityStore()
    for m, s in (("g1", 1.0), ("o1", 0.5)):
        q.set("live_answer", m, s, 30)
    plan = route(RouteFeatures(task="live_answer", candidates=("g1", "o1")), lambda m: m, lambda p, m: True,
                 stats=RouteStats(), quality=q)
    assert plan.primary == "g1" and "scored" in plan.reasons and "static_order" not in plan.reasons


def test_eval_feeds_first_token_times_to_router_stats():
    from app.routing import route_stats
    from app.routing.evals import record_speed
    model = "eval-speed-test-model"
    before = route_stats.get(model).samples
    n = record_speed({model: {"rows": [{"error": None, "first_token_ms": 400.0},
                                       {"error": "RateLimitError", "first_token_ms": None},
                                       {"error": None, "first_token_ms": 600.0}]}})
    assert n == 2 and route_stats.get(model).samples == before + 2


def test_eval_calls_the_model_itself_without_fallback(monkeypatch):
    from app.routing import evals
    from app.services import llm_adapter
    calls = []

    class Failing:
        def stream(self, req):
            calls.append(req.model_id)

            async def gen():
                raise RuntimeError("rate limited")
                yield ""                                   # pragma: no cover
            return gen()
    monkeypatch.setattr(llm_adapter, "get_llm_adapter", lambda provider: Failing())

    async def go():
        return await evals.answer_one(evals._provider_stream, "openai/gpt-oss-120b", "What is a primary key?")
    got = asyncio.run(go())
    assert got["error"] == "RuntimeError" and calls == ["openai/gpt-oss-120b"]   # no backup answered for it


def test_slo_counts_routing_reasons():
    from app.routing import slo
    rows = [{"task": "live_answer", "status": "ok", "failovers": 0, "first_token_ms": 700,
             "reasons": "task:live_answer,qtype:coding,sticky,quality:measured,hedge:900"},
            {"task": "live_answer", "status": "ok", "failovers": 0, "first_token_ms": 800,
             "reasons": "task:live_answer,scored,quality:measured,no_hedge:backup_slow_or_failing"}]
    got = slo.compute(rows)["by_reason"]
    assert got["sticky"] == 1 and got["scored"] == 1 and got["quality:measured"] == 2
    assert got["hedge"] == 1 and got["no_hedge"] == 1 and got["sticky_unavailable"] == 0


# ── question type: naming a technology is background, never the type ─────────────────────────────────────────

@pytest.mark.parametrize("question, expected", [
    ("Write a function to reverse a linked list.", "coding"),
    ("Write a Python function to reverse a linked list.", "coding"),
    ("Design a URL shortener using Redis and PostgreSQL.", "design"),
    ("How would you scale a Kafka consumer?", "design"),
    ("Tell me about a time you disagreed with your manager.", "behavioral"),
    ("Tell me about yourself", "behavioral"),
    ("Can you introduce yourself?", "behavioral"),
    ("What is the difference between Docker and Kubernetes?", "conceptual"),
    ("Explain how Redis persistence works", "conceptual"),
])
def test_question_type_ignores_named_technologies(question, expected):
    assert question_profile(question)[0] == expected


def test_tech_mention_stays_a_label_but_not_the_primary():
    from app.services.transcript_intelligence import transcript_engine as te
    r = te.classify_multi_label_question("Write a Python function to reverse a linked list.")
    names = [lbl["label"] for lbl in r["labels"]]
    assert r["primary_label"] == "coding" and "technical" in names and r["technologies"]
    assert te.classify_multi_label_question("Tell me something")["primary_label"] == "technical"   # nothing matched


def test_question_types_match_every_typed_golden_item():
    """Routing reads quality per question type, so a misread type routes to the wrong model. Was 34/48."""
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "evals", "golden_answers.starter.jsonl")
    typed = [json.loads(line) for line in open(path, encoding="utf-8")
             if line.strip() and not line.startswith("#") and '"type"' in line]
    assert len(typed) >= 40
    wrong = [(d["id"], d["type"], question_profile(d["question"])[0]) for d in typed
             if question_profile(d["question"])[0] != d["type"]]
    assert wrong == []


@pytest.mark.parametrize("question, expected", [
    ("Describe a time you had to make an important decision with incomplete data.", "behavioral"),
    ("How do you handle a teammate who keeps missing their commitments?", "behavioral"),
    ("Why do you want to leave your current job?", "behavioral"),
    ("Given an array of integers and a target, return the indices of two numbers that add up to it.", "coding"),
    ("How would you merge k sorted linked lists efficiently?", "coding"),
    ("What is a binary search tree?", "conceptual"),
    ("How would you design a rate limiter for a public API?", "design"),
])
def test_question_type_wording_rules(question, expected):
    assert question_profile(question)[0] == expected
