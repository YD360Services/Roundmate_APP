"""LLD #24/#26/#27: confident predictions start a provisional answer; it is cancelled (all the way to the
provider stream and retrieval) when the question changes, and promoted to final only on an exact
fingerprint match. The LLM and context builder are faked: no provider is ever called."""
import asyncio
import uuid

import pytest

from app.api import websockets as ws
from app.core.telemetry import metrics_registry
from app.services import ai_service


class FakeWS:
    pass


@pytest.fixture
def env(monkeypatch):
    events, llm_calls = [], []
    state = {"fingerprint": "fp-1", "chunks": ["Partitions ", "spread ", "load."], "delay": 0.0, "gate": None}

    async def fake_send(session_id, payload, client_ws=None):
        events.append(payload)

    async def fake_inputs(session_id, question, model):
        return {"sys_prompt": "S", "context_prompt": f"Q:{question}", "model": model or "m-1",
                "allow_first_person_claims": True, "user_id": None, "prompt_chars": 10,
                "intent": None, "resolution": None, "fingerprint": state["fingerprint"]}

    async def fake_stream(prompt, system_prompt, model=None, response_json=False, **kw):
        llm_calls.append(prompt)
        for c in state["chunks"]:
            if state["gate"] is not None:
                await state["gate"].wait()
            await asyncio.sleep(state["delay"])
            yield c

    monkeypatch.setattr(ws, "send_ws_event", fake_send)
    monkeypatch.setattr(ws, "_send_ws_event", lambda client_ws, sid, payload: fake_send(sid, payload))
    monkeypatch.setattr(ws, "_build_generation_inputs", fake_inputs)
    monkeypatch.setattr(ai_service, "stream_llm_with_failover", fake_stream)
    monkeypatch.setattr(ws.settings, "PROVISIONAL_ANSWERS_ENABLED", True)
    monkeypatch.setattr(ws.settings, "PROVISIONAL_MIN_CONFIDENCE", 0.75)
    monkeypatch.setattr(ws.settings, "PROVISIONAL_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(ws.settings, "PROVISIONAL_PROMOTION_WAIT_S", 2.0)
    sid = str(uuid.uuid4())
    yield sid, events, llm_calls, state
    ws._provisional.pop(sid, None)
    ws._active_generation_tasks.pop(sid, None)
    ws._generation_versions.pop(sid, None)


def _names(events):
    return [e.get("event") for e in events]


def _pred(q, conf=0.9):
    return {"question": q, "confidence": conf, "category": "tech", "intent": "explain", "predicted": True}


def test_disabled_or_low_confidence_predictions_never_spend_an_llm_call(env, monkeypatch):
    sid, events, llm_calls, _ = env

    async def run():
        assert not await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("What is Kafka?", 0.6))
        monkeypatch.setattr(ws.settings, "PROVISIONAL_ANSWERS_ENABLED", False)
        assert not await ws.maybe_start_provisional(FakeWS(), sid, "p2", _pred("What is Kafka?", 0.95))
    asyncio.run(run())
    assert llm_calls == [] and sid not in ws._provisional


def test_confident_prediction_streams_a_provisional_answer(env):
    sid, events, llm_calls, _ = env

    async def run():
        assert await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        return ws._provisional[sid]
    rec = asyncio.run(run())
    assert rec["status"] == "completed" and rec["full_answer"] == "Partitions spread load." and rec["fingerprint"] == "fp-1"
    names = _names(events)
    assert names[0] == "answer.provisional.started" and "answer.provisional.delta" in names
    assert names[-1] == "answer.provisional.updated" and "answer.final.completed" not in names
    assert len(llm_calls) == 1


def test_new_prediction_cancels_the_running_provisional(env):
    sid, events, llm_calls, state = env
    state["delay"] = 0.2
    before = metrics_registry.counters.get("prediction.provisional_cancelled", 0)

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        first = ws._provisional[sid]["task"]
        await asyncio.sleep(0.05)
        await ws.maybe_start_provisional(FakeWS(), sid, "p2", _pred("How does Redis persistence work?"))
        await asyncio.sleep(0)
        return first
    first = asyncio.run(run())
    assert first.cancelled() or first.done()
    cancelled = [e for e in events if e.get("event") == "answer.provisional.cancelled"]
    assert cancelled and cancelled[0]["prediction_id"] == "p1"
    assert cancelled[0]["payload"]["reason"] == "superseded_by_new_prediction"
    assert metrics_registry.counters["prediction.provisional_cancelled"] == before + 1


def test_exact_match_is_promoted_without_a_second_llm_call(env):
    sid, events, llm_calls, _ = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        req = dict(question="How do Kafka partitions work?", model=None, question_id="default",
                   prediction_id="p1", answer_id="a1", echoed_prediction_id="p1", source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
    asyncio.run(run())
    assert len(llm_calls) == 1
    completed = [e for e in events if e.get("event") == "answer.final.completed"]
    assert completed and completed[0]["payload"]["promoted"] is True
    assert completed[0]["payload"]["full_text"] == "Partitions spread load."
    assert any(e.get("event") == "ack" and e.get("status") == "promoted" for e in events)
    assert sid not in ws._provisional


def test_promotion_waits_for_a_provisional_that_is_still_streaming(env):
    sid, events, llm_calls, state = env
    state["delay"] = 0.05

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("Explain consumer groups"))
        req = dict(question="Explain consumer groups?", model=None, question_id="default",
                   prediction_id="p1", answer_id="a1", echoed_prediction_id="p1", source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
    asyncio.run(run())
    assert len(llm_calls) == 1
    assert any(e.get("event") == "answer.final.completed" and e["payload"].get("promoted") for e in events)


def test_context_change_rejects_promotion_and_runs_a_fresh_final(env):
    sid, events, llm_calls, state = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        state["fingerprint"] = "fp-2"  # e.g. a new turn changed the history in the context
        req = dict(question="How do Kafka partitions work?", model=None, question_id="default",
                   prediction_id="p1", answer_id="a1", echoed_prediction_id="p1", source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
        await ws._active_generation_tasks[sid]
    asyncio.run(run())
    reasons = [e["payload"]["reason"] for e in events if e.get("event") == "answer.provisional.cancelled"]
    assert reasons == ["fingerprint_mismatch"]
    final = [e for e in events if e.get("event") == "answer.final.completed"]
    assert final and not final[0]["payload"].get("promoted") and len(llm_calls) == 2


def test_repeated_question_is_regenerated_with_the_earlier_answer_to_improve_on(env):
    """LLD #1 holds: a repeat is a new model call; the first answer only goes in as context to improve on."""
    sid, events, llm_calls, state = env

    async def ask(answer_id):
        req = dict(question="How do Kafka partitions work?", model=None, question_id="default",
                   prediction_id=None, answer_id=answer_id, echoed_prediction_id=None, source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
        await ws._active_generation_tasks[sid]
        await asyncio.sleep(0)                                 # let the background store finish

    async def run():
        await ask("a1")
        state["chunks"] = ["Partitions split a topic ", "so consumers share the load."]
        await ask("a2")
    asyncio.run(run())
    finals = [e["payload"]["full_text"] for e in events if e.get("event") == "answer.final.completed"]
    assert finals == ["Partitions spread load.", "Partitions split a topic so consumers share the load."]
    assert len(llm_calls) == 2
    assert "Earlier answer" not in llm_calls[0]
    assert "asked this question again" in llm_calls[1] and "Partitions spread load." in llm_calls[1]


def test_different_question_rejects_promotion(env):
    sid, events, llm_calls, _ = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        req = dict(question="What is your notice period?", model=None, question_id="default",
                   prediction_id="p9", answer_id="a1", echoed_prediction_id=None, source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
        await ws._active_generation_tasks[sid]
    asyncio.run(run())
    reasons = [e["payload"]["reason"] for e in events if e.get("event") == "answer.provisional.cancelled"]
    assert reasons == ["input_changed"] and len(llm_calls) == 2


def test_no_provisional_while_a_final_answer_is_streaming(env):
    sid, events, llm_calls, state = env
    state["delay"] = 0.1

    async def run():
        req = dict(question="Tell me about yourself", model=None, question_id="default",
                   prediction_id="p0", answer_id="a0", echoed_prediction_id=None, source_type="transcript")
        await ws._start_final_answer(FakeWS(), sid, req)
        started = await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._active_generation_tasks[sid]
        return started
    assert asyncio.run(run()) is False and len(llm_calls) == 1


def test_cancelling_retrieval_cancels_its_adapters():
    from app.services.rag_service import ParallelRetrievalOrchestrator
    flag = {"cancelled": False}

    async def slow():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            flag["cancelled"] = True
            raise

    async def run():
        task = asyncio.create_task(ParallelRetrievalOrchestrator.gather_with_deadline({"x": slow()}, timeout_s=5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
    asyncio.run(run())
    assert flag["cancelled"]


# ── #45: every provisional answer ends with a recorded outcome ─────────────────────────────────────
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

import app.db.database as db_mod  # noqa: E402
from app.db.database import Base  # noqa: E402
from app.db.models import AnswerGeneration  # noqa: E402


@pytest.fixture
def gen_db(tmp_path, monkeypatch):
    path = str(tmp_path / "gen.db").replace("\\", "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


async def _drain():
    """Let the fire-and-forget DB writes finish before the loop closes."""
    for _ in range(5):
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def _rows(Session):
    async def go():
        async with Session() as s:
            return {r.generation_id: r for r in (await s.execute(select(AnswerGeneration))).scalars().all()}
    return asyncio.run(go())


def test_provisional_replaced_by_a_newer_prediction_is_discarded(env, gen_db):
    sid, events, llm_calls, state = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        first = ws._provisional[sid]
        await first["task"]
        await ws.maybe_start_provisional(FakeWS(), sid, "p2", _pred("How does Redis persistence work?"))
        await ws._provisional[sid]["task"]
        await _drain()
        return first["generation_id"]
    first_id = asyncio.run(run())
    rows = _rows(gen_db)
    assert rows[first_id].is_provisional and rows[first_id].status == "discarded"
    assert rows[first_id].answer_text == "Partitions spread load."  # the text is kept for analysis


def test_rejected_provisional_is_superseded_by_the_final_that_replaced_it(env, gen_db):
    sid, events, llm_calls, state = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        prov_id = ws._provisional[sid]["generation_id"]
        await ws._provisional[sid]["task"]
        state["fingerprint"] = "fp-2"
        req = dict(question="How do Kafka partitions work?", model=None, question_id="default",
                   prediction_id="p1", answer_id="final-1", echoed_prediction_id="p1", source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
        await ws._active_generation_tasks[sid]
        await _drain()
        return prov_id
    prov_id = asyncio.run(run())
    rows = _rows(gen_db)
    assert rows[prov_id].status == "superseded" and rows[prov_id].superseded_by_id == "final-1"
    assert rows["final-1"].status == "completed" and not rows["final-1"].is_provisional
    assert "final-1" not in ws._pending_supersede


def test_promoted_provisional_stays_promoted(env, gen_db):
    sid, events, llm_calls, state = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        prov_id = ws._provisional[sid]["generation_id"]
        await ws._provisional[sid]["task"]
        req = dict(question="How do Kafka partitions work?", model=None, question_id="default",
                   prediction_id="p1", answer_id="a1", echoed_prediction_id="p1", source_type="transcript")
        await ws._promote_or_start_final(FakeWS(), sid, req)
        await _drain()
        await ws._release_session_state(sid)  # session end must not demote it
        await _drain()
        return prov_id
    prov_id = asyncio.run(run())
    assert _rows(gen_db)[prov_id].status == "promoted"


def test_late_stream_writes_cannot_overwrite_an_outcome(gen_db):
    from app.services.response_validator import AnswerProvenanceService

    async def run():
        async with gen_db() as s:
            common = dict(session_id="00000000-0000-4000-8000-000000000051", question_id="q", question_version=1, generation_version=1, is_provisional=True)
            await AnswerProvenanceService.persist_generation(s, generation_id="g", status="started", **common)
            await s.commit()
            await AnswerProvenanceService.persist_generation(s, generation_id="g", status="discarded", **common)
            await s.commit()
            await AnswerProvenanceService.persist_generation(s, generation_id="g", status="cancelled", **common)
            await s.commit()
    asyncio.run(run())
    assert _rows(gen_db)["g"].status == "discarded"


# promote_only (#27 for the web app, which streams its own answers over REST): promote or say no, never generate.

@pytest.fixture
def quota(monkeypatch):
    from app.services import plan_limits
    charged = []

    async def fake_consume(user_id, limits):
        charged.append(user_id)
        return True
    monkeypatch.setattr(plan_limits, "consume_answer", fake_consume)
    return charged


def _promote_only_req(question, prediction_id="p1", answer_id="po-1"):
    return {"event": "answer.request", "promote_only": True, "question": question,
            "prediction_id": prediction_id, "answer_id": answer_id}


def test_promote_only_returns_a_matching_provisional_and_charges_once(env, quota):
    sid, events, llm_calls, _ = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        await ws._promote_only(FakeWS(), sid, {"user_id": "u1"}, _promote_only_req("How do Kafka partitions work?"))
    asyncio.run(run())
    assert len(llm_calls) == 1 and quota == ["u1"]
    assert any(e.get("event") == "answer.final.completed" and e["payload"].get("promoted") for e in events)
    assert any(e.get("event") == "ack" and e.get("status") == "promoted" for e in events)


def test_promote_only_without_a_match_starts_nothing_and_charges_nothing(env, quota):
    sid, events, llm_calls, _ = env

    async def run():
        await ws.maybe_start_provisional(FakeWS(), sid, "p1", _pred("How do Kafka partitions work?"))
        await ws._provisional[sid]["task"]
        await ws._promote_only(FakeWS(), sid, {"user_id": "u1"},
                               _promote_only_req("What is your notice period?", prediction_id="p9",
                                                 answer_id="po-nomatch"))
    asyncio.run(run())
    assert len(llm_calls) == 1 and quota == []  # only the provisional; no fresh final
    assert not any(e.get("event", "").startswith("answer.final") for e in events)
    acks = [e for e in events if e.get("event") == "ack"]
    assert acks and acks[-1]["status"] == "not_promoted" and acks[-1]["answer_id"] == "po-nomatch"
    assert "po-nomatch" not in ws._pending_supersede  # nothing waits for a final that will never come
    assert sid not in ws._active_generation_tasks


def test_promote_only_with_no_provisional_acks_not_promoted(env, quota):
    sid, events, llm_calls, _ = env
    asyncio.run(ws._promote_only(FakeWS(), sid, {"user_id": "u1"}, _promote_only_req("Anything?")))
    assert llm_calls == [] and quota == []
    assert [e.get("status") for e in events if e.get("event") == "ack"] == ["not_promoted"]


def test_outcome_decided_before_the_stream_row_exists_is_kept(gen_db):
    """The outcome UPDATE can run before the stream's fire-and-forget insert (CI run #33): it must still land."""
    from app.services.response_validator import AnswerProvenanceService
    common = dict(session_id="00000000-0000-4000-8000-000000000052", question_id="q", question_version=1,
                  generation_version=1, is_provisional=True)

    async def run():
        await ws._mark_generation_disposition("g-early", "discarded")  # no row yet: the UPDATE matches nothing
        await ws._mark_generation_promoted("g-early-p", 2)
        async with gen_db() as s:
            await AnswerProvenanceService.persist_generation(s, generation_id="g-early", status="completed", **common)
            await AnswerProvenanceService.persist_generation(s, generation_id="g-early-p", status="completed", **common)
        await ws._apply_generation_outcome("g-early")  # what the stream's own write does next
        await ws._apply_generation_outcome("g-early-p")
    try:
        asyncio.run(run())
        rows = _rows(gen_db)
        assert rows["g-early"].status == "discarded"
        assert rows["g-early-p"].status == "promoted" and rows["g-early-p"].question_version == 2
    finally:
        ws._generation_outcomes.pop("g-early", None)
        ws._generation_outcomes.pop("g-early-p", None)
