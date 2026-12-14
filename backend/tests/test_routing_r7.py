"""R7 routing phases 2-4: router quality/cost/vision/hedge, hedged first-token race, answer pipeline,
mock-interview state machine, quality loop."""
import asyncio
import json
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.routing import RouteFeatures, route, tasks
from app.routing.quality import QualityStore
from app.routing.stats import RouteStats

PROV = {"g": "google", "o": "openai", "a": "anthropic"}.get


def provider(m):
    return PROV(m[0], "google")


def healthy(p, m):
    return True


def fast_stats(**ttft):
    st = RouteStats()
    for m, ms in ttft.items():
        for _ in range(25):
            st.record_ttft(m, ms)
            st.record_outcome(m, True)
    return st


# ---------------- router
def test_quality_moves_a_better_model_ahead():
    q = QualityStore()
    q.set("live_answer", "g1", 0.4, 30)
    q.set("live_answer", "o1", 0.95, 30)
    plan = route(RouteFeatures(task=tasks.LIVE_ANSWER, candidates=("g1", "o1")), provider, healthy,
                 stats=RouteStats(), quality=q)
    assert plan.primary == "o1"


def test_quality_with_few_samples_is_ignored():
    q = QualityStore()
    q.set("live_answer", "g1", 0.1, 3)
    plan = route(RouteFeatures(task=tasks.LIVE_ANSWER, candidates=("g1", "o1")), provider, healthy,
                 stats=RouteStats(), quality=q)
    assert plan.primary == "g1" and "static_order" in plan.reasons


def test_user_choice_beats_quality():
    q = QualityStore()
    q.set("live_answer", "g1", 0.1, 30)
    plan = route(RouteFeatures(task=tasks.LIVE_ANSWER, requested_model="g1", candidates=("g1", "o1")), provider,
                 healthy, stats=RouteStats(), quality=q)
    assert plan.primary == "g1"


def test_cost_counts_for_summary_not_live():
    cost = {"g1": 30.0, "o1": 0.6}.get
    f_live = RouteFeatures(task=tasks.LIVE_ANSWER, candidates=("g1", "o1"))
    f_sum = RouteFeatures(task=tasks.SUMMARY, candidates=("g1", "o1"))
    assert route(f_live, provider, healthy, stats=RouteStats(), quality=QualityStore(), cost_of=cost).primary == "g1"
    assert route(f_sum, provider, healthy, stats=RouteStats(), quality=QualityStore(), cost_of=cost).primary == "o1"


def test_vision_filter():
    plan = route(RouteFeatures(task=tasks.SCREENSHOT, needs_vision=True, candidates=("g1", "o1")), provider, healthy,
                 stats=RouteStats(), quality=QualityStore(), supports_vision=lambda m: m == "o1")
    assert plan.primary == "o1" and "vision_filter" in plan.reasons


def test_hedge_only_for_live_answers_when_enabled():
    st = fast_stats(g1=700, o1=300)
    live = RouteFeatures(task=tasks.LIVE_ANSWER, requested_model="g1", candidates=("g1", "o1"))
    assert route(live, provider, healthy, stats=st, quality=QualityStore()).hedge_after_ms is None
    plan = route(live, provider, healthy, stats=st, quality=QualityStore(), hedging=True)
    assert plan.hedge_after_ms == 700                       # min(primary p95 700, 1500 - backup p50 300)
    assert plan.models.hedge_after_ms == 700 and plan.models.task == tasks.LIVE_ANSWER
    prov = RouteFeatures(task=tasks.LIVE_PROVISIONAL, candidates=("g1", "o1"))
    assert route(prov, provider, healthy, stats=st, quality=QualityStore(), hedging=True).hedge_after_ms is None
    cold = route(live, provider, healthy, stats=RouteStats(), quality=QualityStore(), hedging=True)
    assert cold.hedge_after_ms == 900                       # default until the primary has samples


# ---------------- hedged first-token race
def _fake_stream_llm(behaviour, started):
    async def fake(prompt, system_prompt, model=None, response_json=False):
        started.append(model)
        delay, fail = behaviour[model]
        await asyncio.sleep(delay)
        if fail:
            raise RuntimeError("provider down")
        for part in (f"{model}-a", f"{model}-b"):
            yield part
    return fake


def _run_stream(monkeypatch, behaviour, hedge_ms):
    from app.routing.router import ModelChain
    from app.services import ai_service
    started = []
    monkeypatch.setattr(ai_service, "stream_llm", _fake_stream_llm(behaviour, started))
    chain = ModelChain(["g1", "o1", "a1"])
    chain.hedge_after_ms = hedge_ms
    chain.task = "live_answer"

    async def go():
        return [c async for c in ai_service.stream_llm_with_failover("p", "candidate", model="g1", chain=chain)]
    return asyncio.run(go()), started


def test_hedge_backup_wins_when_primary_is_slow(monkeypatch):
    out, started = _run_stream(monkeypatch, {"g1": (1.0, False), "o1": (0.01, False), "a1": (0, False)}, 50)
    assert out == ["o1-a", "o1-b"] and started == ["g1", "o1"]     # one model per answer, never spliced


def test_no_hedge_when_primary_is_fast(monkeypatch):
    out, started = _run_stream(monkeypatch, {"g1": (0.0, False), "o1": (0.0, False), "a1": (0, False)}, 200)
    assert out == ["g1-a", "g1-b"] and started == ["g1"]


def test_hedge_primary_fails_fast_then_backup(monkeypatch):
    out, started = _run_stream(monkeypatch, {"g1": (0.0, True), "o1": (0.05, False), "a1": (0, False)}, 500)
    assert out == ["o1-a", "o1-b"]


def test_hedge_both_fail_then_third(monkeypatch):
    out, _ = _run_stream(monkeypatch, {"g1": (0.2, True), "o1": (0.0, True), "a1": (0.0, False)}, 50)
    assert out == ["a1-a", "a1-b"]


# ---------------- answer pipeline
def test_routing_task_and_stale_stop(monkeypatch):
    from app.pipeline import answer as ap
    assert ap.routing_task("screenshot") == tasks.SCREENSHOT
    assert ap.routing_task("general", is_provisional=True) == tasks.LIVE_PROVISIONAL
    assert ap.routing_task("coding") == tasks.LIVE_ANSWER
    from app.services import ai_service
    monkeypatch.setattr(ai_service, "stream_llm", _fake_stream_llm({"g1": (0, False)}, []))
    st = ap.AnswerState(question="q", requested_model="g1", chain=["g1"], task=tasks.LIVE_ANSWER)
    calls = {"n": 0}

    async def stale():
        calls["n"] += 1
        return calls["n"] > 1

    async def go():
        return [c async for c in ap.generate(st, "p", "candidate", is_stale=stale)]
    assert asyncio.run(go()) == ["g1-a"] and st.stopped_stale


def test_failover_chain_carries_explicit_task(monkeypatch):
    from app.core.config import settings
    from app.services.ai_service import failover_model_chain
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", False)
    chain = failover_model_chain(None, "plain words", task="mock_eval")
    assert getattr(chain, "task", "") == "mock_eval"
    assert "task:mock_eval" in chain.reasons


# ---------------- mock-interview state machine
def _db():
    from app.db.models import Base
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _gen(scores, fail_on=None):
    calls = []

    async def generate(kind, prompt, system, model):
        calls.append(kind)
        if fail_on and fail_on(kind, len(calls)):
            raise RuntimeError("down")
        if kind == "question":
            return {"question": f"Q{len(calls)}?"}
        if kind == "evaluation":
            return {"score": scores.pop(0), "feedback": "fb", "suggested_answer": "sa"}
        return {"score": 72, "summary": "Solid. Add metrics."}
    return generate, calls


def test_plan_topics_rules():
    from app.pipeline.mock_interview import plan_topics
    assert plan_topics("Behavioral", "SDE")[0] == "introduction"
    assert "system-level design and mentoring" in plan_topics("Mixed", "Senior Engineer")
    assert len(plan_topics("System Design", "SWE", rounds=2)) == 2


def test_full_interview_probe_then_next_then_summary():
    from app.pipeline import mock_interview as sm
    engine, Session = _db()
    generate, calls = _gen([40, 85, 90])

    async def go():
        async with Session() as db:
            row = await sm.start(db, "11111111-1111-1111-1111-111111111111", company="Acme", role="SWE",
                                 interview_type="Coding", jd="", model="", generate=generate, rounds=2)
            assert row.state == sm.WAITING and row.current_question
            r1 = await sm.answer(db, row, row.version, "weak answer", generate)
            assert r1["decision"] == "probe" and row.round == 0 and row.state == sm.WAITING
            r2 = await sm.answer(db, row, row.version, "better answer", generate)
            assert r2["decision"] == "next" and row.round == 1
            r3 = await sm.answer(db, row, row.version, "good answer", generate)
            assert r3["decision"] == "summary" and row.state == sm.DONE
            v = sm.view(row)
            assert v["summary"]["score"] == 72 and len(v["history"]) == 3 and v["question"] is None
        await engine.dispose()
    asyncio.run(go())
    assert calls == ["question", "evaluation", "question", "evaluation", "question", "evaluation", "summary"]


def test_stale_version_and_wrong_state_rejected():
    from app.pipeline import mock_interview as sm
    engine, Session = _db()
    generate, _ = _gen([80, 80])

    async def go():
        async with Session() as db:
            row = await sm.start(db, "11111111-1111-1111-1111-111111111111", company="A", role="R",
                                 interview_type="HR", jd="", model="", generate=generate)
            with pytest.raises(sm.VersionConflict):
                await sm.answer(db, row, row.version - 1, "x", generate)
            with pytest.raises(sm.InvalidTransition):
                await sm.resume_ask(db, row, row.version, generate)
            with pytest.raises(sm.InvalidTransition):
                await sm.finish(db, row, row.version, generate)     # nothing answered yet
        await engine.dispose()
    asyncio.run(go())


def test_provider_failure_rolls_state_back():
    from app.pipeline import mock_interview as sm
    engine, Session = _db()
    generate, _ = _gen([80], fail_on=lambda kind, n: kind == "evaluation")

    async def go():
        async with Session() as db:
            row = await sm.start(db, "11111111-1111-1111-1111-111111111111", company="A", role="R",
                                 interview_type="HR", jd="", model="", generate=generate)
            q = row.current_question
            with pytest.raises(RuntimeError):
                await sm.answer(db, row, row.version, "my answer", generate)
            assert row.state == sm.WAITING and row.current_question == q    # can resubmit the same answer
        await engine.dispose()
    asyncio.run(go())


def test_endpoints_hidden_when_flag_off(monkeypatch):
    from fastapi import HTTPException
    from app.api import mock_interviews
    from app.core.config import settings
    monkeypatch.setattr(settings, "MOCK_STATE_MACHINE_ENABLED", False, raising=False)
    with pytest.raises(HTTPException) as exc:
        mock_interviews._require_state_machine()
    assert exc.value.status_code == 404


def test_answer_eval_parser():
    from app.api.mock_interviews import _parse_answer_eval
    assert _parse_answer_eval({"score": "77", "feedback": "f", "suggested_answer": "s"})["score"] == 77
    assert _parse_answer_eval({"score": 77, "feedback": "", "suggested_answer": "s"}) is None


# ---------------- quality loop
def test_eval_model_quality_writes_scores_router_reads_them(monkeypatch):
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
    import eval_model_quality as emq
    from app.db import database
    from app.routing.quality import QualityStore
    golden = [{"id": f"q{i}", "question": "How would you design a rate limiter?", "must_include": ["token bucket"]}
              for i in range(12)]

    def stream(prompt, system, model):
        async def gen():
            yield "Use a token bucket in Redis." if model == "good" else "Just add servers."
        return gen()

    engine, Session = _db()
    monkeypatch.setattr(database, "SessionLocal", Session)

    async def go():
        res = await emq.evaluate(golden, ["good", "bad"], stream)
        n = await emq.write_scores(res, "live_answer", "test")
        n2 = await emq.write_scores(res, "live_answer", "test")      # upsert, no duplicates
        qs = QualityStore()
        loaded = await qs.refresh()
        await engine.dispose()
        return res, n, n2, qs, loaded
    res, n, n2, qs, loaded = asyncio.run(go())
    assert res["good"]["score"] == 1.0 and res["bad"]["score"] == 0.0
    assert n == n2 == 2 and loaded == 4          # per model: an "any" row + one for the question type (design)
    assert res["good"]["by_type"]["design"]["score"] == 1.0
    assert qs.get("live_answer", "good", "design") == 1.0
    assert qs.get("live_answer", "good") == 1.0 and qs.get("mock_eval", "bad") == 0.0   # falls back to live_answer
    plan = route(RouteFeatures(task=tasks.LIVE_ANSWER, candidates=("bad", "good")), lambda m: "google", healthy,
                 stats=RouteStats(), quality=qs)
    assert plan.primary == "good"
    json.dumps(res)


def test_always_failing_model_sinks_without_ttft_samples():
    st = RouteStats()
    for _ in range(6):
        st.record_outcome("g1", False)            # never produced a token, so no TTFT samples
    plan = route(RouteFeatures(task=tasks.SUMMARY, candidates=("g1", "o1")), provider, healthy, stats=st,
                 quality=QualityStore())
    assert plan.primary == "o1"


def test_real_vision_rule_drops_text_only_groq(monkeypatch):
    from app.core.config import settings
    from app.services.ai_service import failover_model_chain
    monkeypatch.setattr(settings, "SMART_ROUTING_ENABLED", True)
    chain = failover_model_chain("openai/gpt-oss-120b", "screenshot", task="screenshot", needs_vision=True)
    assert "openai/gpt-oss-120b" not in list(chain) or len(list(chain)) == 1


def test_no_hedge_when_backup_cannot_beat_budget():
    st = fast_stats(g1=700, o1=3000)
    plan = route(RouteFeatures(task=tasks.LIVE_ANSWER, requested_model="g1", candidates=("g1", "o1")), provider,
                 healthy, stats=st, quality=QualityStore(), hedging=True)
    assert plan.hedge_after_ms is None and "no_hedge:backup_slow_or_failing" in plan.reasons


def test_mock_session_endpoints_end_to_end(monkeypatch):
    """HTTP contract the web app uses: start -> answer (409 on stale version) -> finish; others' ids look missing."""
    import uuid as _uuid
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import mock_interviews as mi
    from app.core.config import settings
    from app.core.deps import get_current_user
    from app.db.database import get_db
    from app.db.models import User

    engine, Session = _db()
    uid = _uuid.UUID("11111111-1111-1111-1111-111111111111")

    async def add_user():
        async with Session() as db:
            db.add(User(id=uid, email="t@example.com", name="T", password_hash="x"))
            await db.commit()
    asyncio.run(add_user())
    generate, _ = _gen([85, 90, 90, 90, 90, 90, 90])
    monkeypatch.setattr(mi, "_state_machine_generator", lambda user: generate)
    monkeypatch.setattr(settings, "MOCK_STATE_MACHINE_ENABLED", True, raising=False)
    app = FastAPI()
    app.include_router(mi.router, prefix="/api/v1")

    class Principal:
        id = uid

    async def db_dep():
        async with Session() as db:
            yield db
    app.dependency_overrides[get_current_user] = lambda: Principal()
    app.dependency_overrides[get_db] = db_dep
    c = TestClient(app)

    r = c.post("/api/v1/mock-interview/sessions", json={"company": "Acme", "role": "SWE", "interview_type": "HR"})
    assert r.status_code == 201, r.text
    view = r.json()
    assert view["state"] == "WAITING" and view["question"] and view["rounds_total"] >= 1
    iid, v = view["interview_id"], view["version"]
    r = c.post(f"/api/v1/mock-interview/sessions/{iid}/answer", json={"version": v, "answer": "My answer"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["evaluation"]["score"] == 85 and body["interview"]["history"][0]["score"] == 85
    assert c.post(f"/api/v1/mock-interview/sessions/{iid}/answer", json={"version": v, "answer": "dup"}).status_code == 409
    v2 = body["interview"]["version"]
    r = c.post(f"/api/v1/mock-interview/sessions/{iid}/finish", json={"version": v2})
    assert r.status_code == 200 and r.json()["state"] == "DONE" and r.json()["summary"]["score"] == 72
    assert c.get(f"/api/v1/mock-interview/sessions/{_uuid.uuid4()}").status_code == 404
    asyncio.run(engine.dispose())
