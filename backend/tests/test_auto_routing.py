"""Auto mode: per-question model variation in the router, the "auto" model value, and same-session repeat answers."""
import asyncio

from app.core.config import settings
from app.routing import RouteFeatures, route
from app.routing.router import _vary
from app.routing.stats import MIN_SAMPLES, RouteStats
from app.services import ai_service, repeat_answers

PROVIDERS = {"g1": "google", "o1": "openai", "a1": "anthropic", "q1": "groq"}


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


# ── Variation ────────────────────────────────────────────────────────────────────────────────────

def test_vary_draws_only_inside_margin_and_favours_best():
    scored = [(1.0, "a"), (1.05, "b"), (1.08, "c"), (1.5, "d")]
    picks = {_vary(scored, 0.10, lambda: x / 100)[0] for x in range(100)}
    assert picks == {"a", "b", "c"}                       # "d" is 50% worse: never drawn
    assert _vary(scored, 0.10, lambda: 0.0) == ("a", 3)
    assert _vary(scored, 0.10, lambda: 0.999) == ("c", 3)
    # weight 1/score: the best model has the largest share
    counts = {m: 0 for m in "abc"}
    for x in range(1000):
        counts[_vary(scored, 0.10, lambda: x / 1000)[0]] += 1
    assert counts["a"] > counts["b"] > counts["c"]


def test_auto_live_answer_spreads_questions_over_good_models():
    st = RouteStats()
    fill(st, "g1", 600)
    fill(st, "q1", 620)
    fill(st, "o1", 3000)                                  # twice the budget: outside the margin
    primaries = set()
    for x in range(20):
        plan = route(feats(["g1", "q1", "o1"]), prov, healthy_all, st, vary_margin=0.10, rng=lambda: x / 20)
        primaries.add(plan.primary)
        assert set(plan.models) == {"g1", "q1", "o1"}     # every model still a backup
        assert "varied:2" in plan.reasons
    assert primaries == {"g1", "q1"}


def test_failing_model_is_never_drawn():
    st = RouteStats()
    fill(st, "g1", 600)
    fill(st, "q1", 600, errors=10)
    for x in range(10):
        plan = route(feats(["g1", "q1"]), prov, healthy_all, st, vary_margin=0.10, rng=lambda: x / 10)
        assert plan.primary == "g1"


def test_user_choice_is_never_varied():
    st = RouteStats()
    fill(st, "g1", 600)
    fill(st, "q1", 600)
    for x in range(10):
        plan = route(feats(["g1", "q1"], requested="q1"), prov, healthy_all, st, vary_margin=0.10,
                     rng=lambda: x / 10)
        assert plan.primary == "q1" and not any(r.startswith("varied") for r in plan.reasons)


def test_non_live_tasks_are_not_varied():
    st = RouteStats()
    fill(st, "g1", 600)
    fill(st, "q1", 600)
    plan = route(feats(["g1", "q1"], task="summary"), prov, healthy_all, st, vary_margin=0.10, rng=lambda: 0.99)
    assert plan.primary == "g1" and not any(r.startswith("varied") for r in plan.reasons)


def test_margin_zero_keeps_top_model():
    st = RouteStats()
    fill(st, "g1", 600)
    fill(st, "q1", 600)
    plan = route(feats(["g1", "q1"]), prov, healthy_all, st, vary_margin=0.0, rng=lambda: 0.99)
    assert plan.primary == "g1"


# ── "auto" model value ───────────────────────────────────────────────────────────────────────────

def test_auto_resolves_like_no_model():
    assert ai_service.resolve_model_by_task("auto", "interview") == ai_service.resolve_model_by_task(None, "interview")
    assert ai_service.resolve_model_by_task("AUTO", "") == ai_service.resolve_model_by_task(None, "")


def test_auto_chain_has_no_user_choice(monkeypatch):
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", True)
    chain = ai_service.failover_model_chain("auto", "interview", task="live_answer")
    assert "auto" not in chain
    assert "user_choice" not in chain.reasons and "user_choice_unavailable" not in chain.reasons


# ── Same-session repeated questions: improve, never replay ───────────────────────────────────────

class FakeCache:
    def __init__(self):
        self.data = {}

    async def get_cached_item(self, key):
        return self.data.get(key)

    async def set_cached_item(self, key, content, expire_seconds=0):
        self.data[key] = content


def _fake_cache(monkeypatch):
    from app.cache import redis as redis_mod
    fake = FakeCache()
    monkeypatch.setattr(redis_mod, "redis_cache", fake)
    return fake


def test_key_ignores_lead_in_and_punctuation_and_never_holds_text():
    k1 = repeat_answers.cache_key("s1", "What are the features of OOPS?")
    k2 = repeat_answers.cache_key("s1", "Okay, so what are the features of OOPS")
    assert k1 and k1 == k2 and "oops" not in k1.lower()
    assert repeat_answers.cache_key("s2", "What are the features of OOPS?") != k1      # per session
    assert repeat_answers.cache_key("s1", "why?") is None                              # too short
    assert repeat_answers.cache_key(None, "What are the features of OOPS?") is None


def test_key_is_none_when_turned_off(monkeypatch):
    monkeypatch.setattr(settings, "REPEAT_ANSWER_TTL_S", 0)
    assert repeat_answers.cache_key("s1", "What are the features of OOPS?") is None


def test_previous_answer_round_trip_latest_wins(monkeypatch):
    _fake_cache(monkeypatch)
    q = "What are the features of OOPS?"

    async def run():
        assert await repeat_answers.previous_answer("s1", q) is None
        await repeat_answers.store("s1", q, "Encapsulation and inheritance.")
        assert await repeat_answers.previous_answer("s1", "Okay so what are the features of OOPS") == \
            "Encapsulation and inheritance."
        await repeat_answers.store("s1", q, "Better: four pillars, with an example.")
        assert await repeat_answers.previous_answer("s1", q) == "Better: four pillars, with an example."
        await repeat_answers.store("s1", q, "   ")                                       # blank never overwrites
        assert await repeat_answers.previous_answer("s1", q) == "Better: four pillars, with an example."

    asyncio.run(run())


def test_improve_instruction_carries_the_earlier_answer_and_asks_for_better():
    text = repeat_answers.improve_instruction("Encapsulation and inheritance.")
    assert "Encapsulation and inheritance." in text
    assert "asked this question again" in text and "better answer" in text.lower()
    long = repeat_answers.improve_instruction("Z" * 10000)
    assert long.count("Z") == repeat_answers.MAX_PREVIOUS_CHARS


# ── Quality first, speed second ──────────────────────────────────────────────────────────────────

from app.routing.quality import QUALITY_PRIOR, QualityStore   # noqa: E402

REAL = {"claude-sonnet-5-5": "anthropic", "gpt-6.1-terra": "openai", "gemini-3.8-flash": "google",
        "gemini-3.5-flash-lite": "google", "openai/gpt-oss-120b": "groq"}


def real_prov(m):
    return REAL.get(m, "other")


def _warm_real(latencies):
    st = RouteStats()
    for m, ms in latencies.items():
        fill(st, m, ms)
    return st


def test_quality_beats_speed_within_budget():
    st = _warm_real({"gemini-3.5-flash-lite": 450, "openai/gpt-oss-120b": 350, "claude-sonnet-5-5": 1300})
    plan = route(feats(["gemini-3.5-flash-lite", "openai/gpt-oss-120b", "claude-sonnet-5-5"]), real_prov,
                 healthy_all, st, QualityStore())
    assert plan.primary == "claude-sonnet-5-5"


def test_speed_still_breaks_near_ties():
    st = _warm_real({"gpt-6.1-terra": 1400, "claude-sonnet-5-5": 300})
    plan = route(feats(["gpt-6.1-terra", "claude-sonnet-5-5"]), real_prov, healthy_all, st, QualityStore())
    assert plan.primary == "claude-sonnet-5-5"
    st = _warm_real({"gpt-6.1-terra": 300, "claude-sonnet-5-5": 1450})
    plan = route(feats(["claude-sonnet-5-5", "gpt-6.1-terra"]), real_prov, healthy_all, st, QualityStore())
    assert plan.primary == "gpt-6.1-terra"           # 0.02 quality apart: the much faster one wins


def test_over_budget_sinks_even_the_best_quality_model():
    st = _warm_real({"claude-sonnet-5-5": 2100, "gemini-3.8-flash": 600})
    plan = route(feats(["claude-sonnet-5-5", "gemini-3.8-flash"]), real_prov, healthy_all, st, QualityStore())
    assert plan.primary == "gemini-3.8-flash"


def test_measured_eval_quality_replaces_the_built_in_tier():
    qs = QualityStore()
    qs.set("live_answer", "gemini-3.5-flash-lite", 0.99, 50)
    st = _warm_real({"gemini-3.5-flash-lite": 450, "claude-sonnet-5-5": 1300})
    plan = route(feats(["claude-sonnet-5-5", "gemini-3.5-flash-lite"]), real_prov, healthy_all, st, qs)
    assert plan.primary == "gemini-3.5-flash-lite"
    assert qs.get_or_prior("live_answer", "claude-sonnet-5-5") == QUALITY_PRIOR["claude-sonnet-5-5"]
    assert qs.get_or_prior("live_answer", "unknown-model") is None


def test_auto_varies_among_the_top_quality_models_only():
    st = _warm_real({"claude-sonnet-5-5": 1300, "gpt-6.1-terra": 1250, "gemini-3.8-flash": 600,
                     "gemini-3.5-flash-lite": 450, "openai/gpt-oss-120b": 350})
    picks = set()
    for x in range(40):
        plan = route(feats(list(REAL)), real_prov, healthy_all, st, QualityStore(), vary_margin=0.20,
                     rng=lambda: x / 40)
        picks.add(plan.primary)
    assert picks == {"claude-sonnet-5-5", "gpt-6.1-terra", "gemini-3.8-flash"}


def test_strong_models_join_the_auto_live_chain_only(monkeypatch):
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", True)
    for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(settings, key, "test-key")
    monkeypatch.setattr(settings, "XAI_API_KEY", "")
    monkeypatch.setattr(ai_service, "is_gemini_disabled", lambda: False)
    from app.routing import route_stats
    route_stats.reset()

    def candidates(requested, task):
        seen = []
        orig = ai_service.resolve_model_by_task

        def spy(m, sp=""):
            r = orig(m, sp)
            seen.append(r)
            return r
        monkeypatch.setattr(ai_service, "resolve_model_by_task", spy)
        ai_service.failover_model_chain(requested, "candidate interview", task=task)
        monkeypatch.setattr(ai_service, "resolve_model_by_task", orig)
        return set(seen)

    strong = {"claude-sonnet-5-5", "gpt-6.1-terra", "gemini-3.8-flash"}
    assert strong <= candidates("auto", "live_answer")
    assert strong <= candidates(None, "live_provisional")
    assert not ({"claude-sonnet-5-5", "gpt-6.1-terra"} & candidates("gemini-3.8-flash", "live_answer"))
    assert not ({"claude-sonnet-5-5", "gpt-6.1-terra"} & candidates(None, "summary"))


def test_slow_tail_does_not_beat_quality():
    """Owner rule: answer quality outranks speed. A model that is usually fast (p50 within budget) but has a slow
    tail (p95 over) keeps its place over a clearly weaker fast model; hedging handles the slow tail."""
    st = RouteStats()
    fill(st, "claude-sonnet-5-5", 600, n=60)
    fill(st, "claude-sonnet-5-5", 3000, n=8)          # p95 about 3 s, p50 0.6 s
    fill(st, "gemini-3.8-flash", 600, n=68)
    qs = QualityStore()
    qs.set("live_answer", "claude-sonnet-5-5", 0.77, 13, question_type="behavioral")
    qs.set("live_answer", "gemini-3.8-flash", 0.54, 13, question_type="behavioral")
    f = RouteFeatures(task="live_answer", candidates=("gemini-3.8-flash", "claude-sonnet-5-5"),
                      question_type="behavioral")
    plan = route(f, real_prov, healthy_all, st, qs)
    assert plan.primary == "claude-sonnet-5-5"
