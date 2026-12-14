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
