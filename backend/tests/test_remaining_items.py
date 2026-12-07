"""Regression tests for the remaining LLD partial items (2026-12-05 pass)."""
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel


# ── #8 Idempotency-Key + one documented contract ───────────────────────────────────────────────
def _idem_app():
    from app.core.idempotency import ApiContractMiddleware
    app = FastAPI()
    app.add_middleware(ApiContractMiddleware)
    calls = {"n": 0}

    class Body(BaseModel):
        amount: int

    @app.post("/api/v1/orders")
    async def create(body: Body):
        calls["n"] += 1
        return {"order": calls["n"], "amount": body.amount}

    @app.post("/api/v1/boom")
    async def boom():
        calls["n"] += 1
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="down")

    @app.get("/api/orders")
    async def legacy():
        return {"ok": True}
    return TestClient(app), calls


def _h(key, user="user-a"):
    return {"Idempotency-Key": key, "Authorization": f"Bearer {user}"}


def test_retry_with_same_key_replays_without_running_twice():
    client, calls = _idem_app()
    key = f"k-{uuid.uuid4()}"
    first = client.post("/api/v1/orders", json={"amount": 5}, headers=_h(key))
    second = client.post("/api/v1/orders", json={"amount": 5}, headers=_h(key))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"order": 1, "amount": 5}
    assert second.headers.get("idempotent-replayed") == "true" and calls["n"] == 1


def test_same_key_different_body_is_refused_and_keys_are_per_user():
    client, calls = _idem_app()
    key = f"k-{uuid.uuid4()}"
    client.post("/api/v1/orders", json={"amount": 5}, headers=_h(key))
    clash = client.post("/api/v1/orders", json={"amount": 9}, headers=_h(key))
    assert clash.status_code == 422
    other_user = client.post("/api/v1/orders", json={"amount": 5}, headers=_h(key, user="user-b"))
    assert other_user.status_code == 200 and "idempotent-replayed" not in other_user.headers
    assert calls["n"] == 2


def test_server_errors_are_not_kept_and_bad_keys_are_rejected():
    client, calls = _idem_app()
    key = f"k-{uuid.uuid4()}"
    assert client.post("/api/v1/boom", headers=_h(key)).status_code == 503
    assert client.post("/api/v1/boom", headers=_h(key)).status_code == 503
    assert calls["n"] == 2                                   # retried for real, not replayed
    assert client.post("/api/v1/orders", json={"amount": 1}, headers=_h("bad key!")).status_code == 400
    # No key, or no credential: plain pass-through.
    client.post("/api/v1/orders", json={"amount": 1})
    client.post("/api/v1/orders", json={"amount": 1}, headers={"Idempotency-Key": "x"})
    assert calls["n"] == 4


def test_legacy_alias_is_marked_deprecated_and_hidden_from_the_schema():
    client, _ = _idem_app()
    r = client.get("/api/orders")
    assert r.headers.get("deprecation") == "true" and "/api/v1/orders" in r.headers.get("link", "")
    from app.main import create_app
    paths = create_app().openapi()["paths"]
    assert "/api/v1/sessions" in paths and "/api/sessions" not in paths
    real = TestClient(create_app())
    assert real.get("/api/sessions").status_code == 401        # legacy alias still served
    assert real.get("/api/v1/sessions").status_code == 401


# ── shared file DB ──────────────────────────────────────────────────────────────────────────────
import asyncio  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.db.database import Base  # noqa: E402
import app.db.models  # noqa: E402,F401


@pytest.fixture
def db(tmp_path, monkeypatch):
    import app.db.database as dbm
    path = str(tmp_path / "rem.db").replace("\\", "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dbm, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


def _run(Session, fn):
    async def go():
        async with Session() as s:
            return await fn(s)
    return asyncio.run(go())


# ── #14 ASR minutes are usage rows ─────────────────────────────────────────────────────────────
def test_live_audio_connection_writes_one_asr_usage_row(db, monkeypatch):
    from app.api.websockets import record_asr_usage
    from app.core.config import settings
    from app.db.models import AITokenUsage
    monkeypatch.setattr(settings, "ASR_COST_PER_MINUTE_USD", 0.01)
    asyncio.run(record_asr_usage("00000000-0000-4000-8000-000000000021", "00000000-0000-4000-8000-000000000022", "deepgram", 90.0))
    asyncio.run(record_asr_usage("00000000-0000-4000-8000-000000000021", "00000000-0000-4000-8000-000000000022", None, 90.0))        # provider never chosen: nothing written
    asyncio.run(record_asr_usage("00000000-0000-4000-8000-000000000021", "00000000-0000-4000-8000-000000000022", "deepgram", 0.2))   # < 1 s: nothing written
    rows = _run(db, lambda s: s.execute(select(AITokenUsage)))
    rows = [r[0] for r in rows.all()] if hasattr(rows, "all") else rows
    assert len(rows) == 1
    r = rows[0]
    assert r.endpoint == "/ws/audio" and r.provider == "deepgram" and r.duration_ms == 90000
    assert r.total_tokens == 0 and abs(r.estimated_cost_usd - 0.015) < 1e-9


# ── #12 superseded_by_id is a real reference ───────────────────────────────────────────────────
def test_superseded_by_points_at_an_existing_generation():
    from app.db.models import AnswerGeneration
    fks = list(AnswerGeneration.__table__.c.superseded_by_id.foreign_keys)
    assert len(fks) == 1 and fks[0].target_fullname == "answer_generations.generation_id"
    assert fks[0].ondelete == "SET NULL"


# ── #44 relevance ──────────────────────────────────────────────────────────────────────────────
def test_relevance_flags_off_topic_answers_and_never_judges_short_questions():
    from app.services.response_validator import ResponseValidator as RV
    q = "How would you design a rate limiter for a distributed API gateway?"
    on = RV.check_relevance(q, "I'd use a token bucket per client, stored in Redis so every gateway node shares the limit...")
    off = RV.check_relevance(q, "My favourite holiday was a trip to the mountains with family last summer.")
    assert on["judged"] and on["relevant"]
    assert off["judged"] and not off["relevant"]
    short = RV.check_relevance("Tell me about yourself.", "Sure, I'm a backend engineer.")
    assert short["judged"] is False and short["relevant"] is True
    combined = RV.validate_completed_answer(q, "My favourite holiday was in the mountains.", True)
    assert combined["status"] == "flagged" and combined["claim"]["valid"]


# ── #49 scoped, recorded deletion ──────────────────────────────────────────────────────────────
def _seed_user_with_two_sessions(Session):
    from app.db.models import Session as SessionModel, User

    async def go(s):
        u = User(email=f"{uuid.uuid4().hex[:8]}@example.test", password_hash="x", tokens_balance=1.0, tokens_used=0.0)
        s.add(u)
        await s.flush()
        a = SessionModel(user_id=u.id, session_name="a", company_name="c", role_name="r")
        b = SessionModel(user_id=u.id, session_name="b", company_name="c", role_name="r")
        s.add_all([a, b])
        await s.commit()
        return u.id, a.id, b.id
    return _run(Session, go)


def _count(Session, model, *where):
    return _run(Session, lambda s: s.execute(select(func.count()).select_from(model).where(*where))).scalar()


def _principal(uid):
    from app.core.deps import PrincipalContext
    return PrincipalContext(user_id=uid, tenant_id="t1", email="x@example.test", plan="free")


def test_deleting_one_session_through_privacy_endpoint_keeps_everything_else(db):
    from app.api.privacy import PrivacyDeleteRequest, request_privacy_deletion
    from app.db.models import DeletionRequest, Session as SessionModel, User
    uid, a, b = _seed_user_with_two_sessions(db)
    res = asyncio.run(request_privacy_deletion(PrivacyDeleteRequest(session_id=str(a)), principal=_principal(uid)))
    assert res["status"] == "deleted" and res["scope"] == "session"
    assert _count(db, SessionModel, SessionModel.id == a) == 0
    assert _count(db, SessionModel, SessionModel.id == b) == 1          # the other session survives
    assert _count(db, User, User.id == uid) == 1
    assert _count(db, DeletionRequest, DeletionRequest.status == "completed") == 1
    # Someone else's session is not found (and not deleted).
    other_uid, other_a, _ = _seed_user_with_two_sessions(db)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        asyncio.run(request_privacy_deletion(PrivacyDeleteRequest(session_id=str(other_a)), principal=_principal(uid)))
    assert e.value.status_code == 404 and _count(db, SessionModel, SessionModel.id == other_a) == 1


def test_account_deletion_removes_the_user_row_and_records_completion(db):
    from app.api.privacy import schedule_deletion, subject_hash
    from app.core.job_queue import execute_privacy_deletion
    from app.db.models import DeletionRequest, Session as SessionModel, TokenLedger, User
    uid, a, b = _seed_user_with_two_sessions(db)

    async def add_ledger(s):
        s.add(TokenLedger(user_id=str(uid), kind="purchase", amount=1.0, balance_after=1.0, reason="x"))
        await s.commit()
    _run(db, add_ledger)

    captured = {}

    async def fake_enqueue(job_type, payload, **_):
        captured["payload"] = payload
        return "job-1"
    import app.api.privacy as privacy
    orig = privacy.job_queue.enqueue
    privacy.job_queue.enqueue = fake_enqueue
    try:
        scheduled = asyncio.run(schedule_deletion(str(uid), "t1", "account"))
    finally:
        privacy.job_queue.enqueue = orig
    asyncio.run(execute_privacy_deletion(captured["payload"]))

    assert _count(db, User, User.id == uid) == 0
    assert _count(db, SessionModel, SessionModel.user_id == uid) == 0
    assert _count(db, TokenLedger, TokenLedger.user_id == str(uid)) == 0
    assert _count(db, TokenLedger, TokenLedger.user_id.like("deleted:%")) == 1    # kept, de-identified
    rec = _run(db, lambda s: s.get(DeletionRequest, uuid.UUID(scheduled["request_id"])))
    assert rec.status == "completed" and rec.completed_at is not None and rec.subject_hash == subject_hash(str(uid))
    assert "account" in rec.stores


def test_old_queued_session_job_no_longer_wipes_the_account(db):
    from app.core.job_queue import execute_privacy_deletion
    from app.db.models import Session as SessionModel, User
    uid, a, b = _seed_user_with_two_sessions(db)
    asyncio.run(execute_privacy_deletion({"user_id": str(uid), "tenant_id": "t1", "session_id": str(a)}))
    assert _count(db, SessionModel, SessionModel.id == a) == 0
    assert _count(db, SessionModel, SessionModel.id == b) == 1 and _count(db, User, User.id == uid) == 1


# ── #46 key design ─────────────────────────────────────────────────────────────────────────────
def test_every_catalogued_key_is_namespaced_and_session_keys_cover_live_state():
    from app.cache.keys import K, session_keys
    sid, uid = "s-1", "u-1"
    built = [getattr(K, n)(sid) for n in (
        "session_state", "session_local_state", "transcript", "prepared_prompt", "prediction", "conv_state",
        "recent_turns", "context_summary", "drain_checkpoint", "metered_seconds", "fence_epoch", "fence_owner", "lifecycle",
    )] + [K.active_login(uid), K.active_device(uid), K.ws_count(uid), K.resume_text("r"), K.rate_limit(uid, "answer:user:u-1", 7)]
    assert all(k.startswith("rm:") for k in built)
    assert K.rate_limit(uid, "b", 7).startswith(f"rm:tenant:{uid}:rate_limit:")
    keys = session_keys(sid)
    assert K.transcript(sid) in keys and "transcript:s-1" in keys      # legacy name cleaned up too


def test_local_fallback_counters_are_consistent():
    from app.cache.redis import redis_cache
    a, b = f"rm:test:{uuid.uuid4()}", f"rm:test:{uuid.uuid4()}"
    assert asyncio.run(redis_cache.incr_pair(a, b, ttl=60)) == (1, 1)
    assert asyncio.run(redis_cache.incr_pair(a, b, ttl=60)) == (2, 2)
    w = f"rm:test:{uuid.uuid4()}"
    assert [asyncio.run(redis_cache.incr_window(w, 60)) for _ in range(3)] == [1, 2, 3]


# ── #18 bounded queues + slow-client policy ────────────────────────────────────────────────────
def test_full_queue_of_critical_frames_marks_the_client_slow_instead_of_dropping_silently(monkeypatch):
    from app.api.websockets import PriorityOutboundQueue
    monkeypatch.setattr(PriorityOutboundQueue, "CRITICAL_ENQUEUE_TIMEOUT_S", 0.05)

    async def go():
        q = PriorityOutboundQueue(maxsize=2)
        ok = [await q.enqueue({"event": "answer.final.delta"}) for _ in range(3)]
        after = await q.enqueue({"event": "answer.final.completed"})
        interim = await q.enqueue({"event": "transcript.interim"})
        return ok, after, interim, q.slow_client.is_set()
    ok, after, interim, slow = asyncio.run(go())
    assert ok == [True, True, False] and slow and after is False and interim is False


def test_writer_closes_a_client_whose_writes_exceed_the_deadline(monkeypatch):
    from app.api import websockets as ws
    from app.core.config import settings
    monkeypatch.setattr(settings, "WS_WRITE_DEADLINE_S", 0.05)
    closed = {}

    class StuckWS:
        async def send_json(self, _):
            await asyncio.sleep(5)

        async def close(self, code=1000, reason=""):
            closed["code"] = code

    async def go():
        q = ws.PriorityOutboundQueue()
        await q.enqueue({"event": "answer.final.delta"})
        # Same loop body as the per-socket writer: one bounded write, then the slow-client close.
        payload = await q.get()
        try:
            await asyncio.wait_for(StuckWS().send_json(payload), timeout=settings.WS_WRITE_DEADLINE_S)
        except asyncio.TimeoutError:
            await ws._close_slow_client(StuckWS(), "s")
    asyncio.run(go())
    assert closed["code"] == 1013


def test_session_state_is_released_and_sequence_survives_reconnect():
    from app.api import websockets as ws
    sid = f"s-{uuid.uuid4()}"

    async def go():
        for _ in range(7):
            ws._get_next_seq(sid)
        ws._generation_versions[sid] = 3
        ws._last_transcript_time[sid] = 1.0
        await ws._release_session_state(sid)
        released = sid not in ws._session_sequences and sid not in ws._generation_versions and sid not in ws._last_transcript_time
        await ws._restore_session_sequence(sid)
        return released, ws._get_next_seq(sid)
    released, nxt = asyncio.run(go())
    assert released and nxt == 8


# ── #10 one state machine for REST and the live socket ─────────────────────────────────────────
def test_state_machine_treats_completed_as_ended_and_ended_as_terminal():
    from app.services import session_lifecycle as lc
    assert lc.can_transition("created", "active") and lc.can_transition("active", "paused")
    assert lc.can_transition("paused", "active") and lc.can_transition("active", "completed")
    assert lc.can_transition("ended", "ended")                      # idempotent repeat
    assert not lc.can_transition("completed", "active") and not lc.can_transition("ended", "paused")
    assert not lc.can_transition("active", "created") and not lc.can_transition("active", "bogus")


def test_live_socket_pause_resume_end_go_through_the_state_machine(db, monkeypatch):
    from app.api.websockets import apply_ws_lifecycle
    from app.db.models import Session as SessionModel
    import app.core.job_queue as jq
    queued = []

    async def fake_enqueue(job_type, payload, **_):
        queued.append(job_type)
        return "j"
    monkeypatch.setattr(jq.job_queue, "enqueue", fake_enqueue)
    uid, a, _ = _seed_user_with_two_sessions(db)
    sid = str(a)
    assert asyncio.run(apply_ws_lifecycle(sid, str(uid), "paused"))["status"] == "paused"
    assert asyncio.run(apply_ws_lifecycle(sid, str(uid), "active"))["status"] == "active"
    other = asyncio.run(apply_ws_lifecycle(sid, str(uuid.uuid4()), "ended"))
    assert other["ok"] is False                                      # not the owner
    end = asyncio.run(apply_ws_lifecycle(sid, str(uid), "ended"))
    assert end["ok"] and end["status"] == "ended"
    again = asyncio.run(apply_ws_lifecycle(sid, str(uid), "active"))
    assert again["ok"] is False and "Cannot transition" in again["message"]
    row = _run(db, lambda s: s.get(SessionModel, a))
    assert row.status == "ended" and row.ended_at is not None
    assert queued == ["session_summary", "usage_reconciliation"]


# ── #56 lease/epoch fencing per (session, channel) ─────────────────────────────────────────────
def test_newer_connection_fences_the_older_one_but_channels_are_independent():
    from app.api.websockets import _still_owner
    from app.cache.redis import SessionFenceManager as F
    sid = f"s-{uuid.uuid4()}"

    async def go():
        mic1 = await F.acquire_epoch(sid, "mic")
        system = await F.acquire_epoch(sid, "system")
        old = {"fence": ("mic", mic1)}
        sys_p = {"fence": ("system", system)}
        before = await _still_owner(sid, old)
        await F.acquire_epoch(sid, "mic")                 # a second tab opens the mic channel
        after = await _still_owner(sid, old)
        return before, after, old.get("fenced_out"), await _still_owner(sid, sys_p)
    before, after, flagged, system_ok = asyncio.run(go())
    assert before and not after and flagged and system_ok
    assert F.channel_from("MIC") == "mic" and F.channel_from("evil") == "default"
