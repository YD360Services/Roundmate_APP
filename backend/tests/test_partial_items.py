"""Regression tests for the partial-item fixes (audit re-score 2026-12-04)."""
import asyncio
import uuid
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import User


def _db(path=None):
    """In-memory DB for single-session tests; pass a file path when several concurrent sessions
    write (one shared in-memory connection lets one session's rollback discard another's insert)."""
    if path:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    else:
        from sqlalchemy.pool import StaticPool
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ── #6 session tokens: hashed at rest, sliding expiry, legacy rows upgraded ──────────────────────
def test_session_token_is_stored_hashed_and_authenticates():
    from app.core.deps import _user_from_session_token
    from app.core.session_tokens import assign_session_token, hash_session_token
    engine, Session = _db()
    token = str(uuid.uuid4())

    async def run():
        async with Session() as db:
            u = User(id=uuid.uuid4(), email="a@example.com", password_hash="x")
            assign_session_token(u, token)
            db.add(u)
            await db.commit()
            assert u.active_session_token == hash_session_token(token) and token not in u.active_session_token
            assert (await _user_from_session_token(token, db)) is not None
            assert (await _user_from_session_token(hash_session_token(token), db)) is None  # the hash is not a credential
        await engine.dispose()
    asyncio.run(run())


def test_legacy_plaintext_token_still_works_once_and_is_upgraded():
    from app.core.deps import _user_from_session_token
    from app.core.session_tokens import hash_session_token
    engine, Session = _db()
    token = str(uuid.uuid4())

    async def run():
        async with Session() as db:
            u = User(id=uuid.uuid4(), email="b@example.com", password_hash="x", active_session_token=token)
            db.add(u)
            await db.commit()
            assert (await _user_from_session_token(token, db)) is not None
            await db.refresh(u)
            assert u.active_session_token == hash_session_token(token)
            assert u.active_session_expires_at is not None
        await engine.dispose()
    asyncio.run(run())


def test_expired_session_token_is_rejected():
    from app.core.deps import _user_from_session_token
    from app.core.session_tokens import assign_session_token
    engine, Session = _db()
    token = str(uuid.uuid4())

    async def run():
        async with Session() as db:
            u = User(id=uuid.uuid4(), email="c@example.com", password_hash="x")
            assign_session_token(u, token)
            u.active_session_expires_at = datetime.utcnow() - timedelta(minutes=1)
            db.add(u)
            await db.commit()
            assert (await _user_from_session_token(token, db)) is None
        await engine.dispose()
    asyncio.run(run())


def test_oauth_signing_refuses_without_secret(monkeypatch):
    import pytest
    from fastapi import HTTPException
    import app.api.auth as auth_mod
    monkeypatch.setattr(auth_mod.settings, "JWT_SECRET", "")
    with pytest.raises(HTTPException):
        auth_mod._sign_payload({"x": 1})
    assert auth_mod._verify_token("abc.def") is None


# ── #4 typed config ─────────────────────────────────────────────────────────────────────────────
def test_config_has_no_personal_admin_defaults_and_uses_nova3():
    from app.core.config import Settings
    s = Settings(ENVIRONMENT="production", _env_file=None, INITIAL_ADMIN_EMAILS="")
    assert s.INITIAL_ADMIN_EMAILS == "" and s.DEEPGRAM_MODEL == "nova-3"
    assert any("INITIAL_ADMIN_EMAILS" in e for e in s.validate_critical_config())


def test_no_module_reads_env_outside_settings():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    offenders = [
        str(p.relative_to(root)) for p in root.rglob("*.py")
        if p.name != "config.py" and re.search(r"os\.(getenv|environ)", p.read_text(encoding="utf-8"))
    ]
    assert offenders == [], offenders


# ── #41 provider clients have explicit timeouts/retries ─────────────────────────────────────────
def test_llm_clients_get_explicit_timeout_and_retry_cap(monkeypatch):
    import app.services.ai_service as ai
    monkeypatch.setattr(ai.settings, "OPENAI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(ai.settings, "ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(ai, "openai_client", None)
    monkeypatch.setattr(ai, "anthropic_client", None)
    oc, ac = ai.get_openai_client(), ai.get_anthropic_client()
    assert oc.max_retries == ai.settings.LLM_MAX_RETRIES and ac.max_retries == ai.settings.LLM_MAX_RETRIES
    assert float(oc.timeout) == ai.settings.LLM_REQUEST_TIMEOUT_S and float(ac.timeout) == ai.settings.LLM_REQUEST_TIMEOUT_S


# ── #44 refused sockets carry a close code the browser can see ─────────────────────────────────
def test_refused_websocket_is_accepted_then_closed_with_code():
    import pytest
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    import app.api.websockets as ws_mod
    app = FastAPI()
    app.include_router(ws_mod.router)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/deepgram") as ws:
            # The refusal is announced as an event first (its close frame can be lost behind a proxy).
            notice = ws.receive_json()
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
    assert notice["event"] == "error" and notice["code"] == "WS_REJECTED"
    assert notice["close_code"] == 4404 and notice["retryable"] is False
    assert exc.value.code == 4404


# ── #16 envelope: `type` canonical, `event` alias, validated, no duplicated top-level fields ────
def test_send_ws_event_sets_type_and_event_and_validates(monkeypatch):
    import app.api.websockets as ws_mod
    sent = []

    class FakeWS:
        async def send_json(self, p):
            sent.append(p)

    monkeypatch.setattr(ws_mod, "_outbound_queues", {})
    asyncio.run(ws_mod.send_ws_event("s1", {"event": "answer.final.delta", "payload": {"delta_text": "x"}}, FakeWS()))
    asyncio.run(ws_mod.send_ws_event("s1", {"type": "transcript", "text": "hi"}, FakeWS()))
    assert sent[0]["type"] == sent[0]["event"] == "answer.final.delta"
    assert sent[1]["type"] == sent[1]["event"] == "transcript"
    assert sent[0]["sequence"] < sent[1]["sequence"]
    assert ws_mod._validate_envelope(dict(sent[0])) is True
    assert ws_mod._validate_envelope({"payload": "not-a-dict"}) is False


def _run_stream(monkeypatch, tmp_path, chunks, *, allow_claims=True, max_chars=6000):
    db_file = str(tmp_path / f"ws-{uuid.uuid4().hex}.db").replace("\\", "/")
    """Drive stream_answer_over_websocket with a fake model and in-memory DB; return (frames, db sessionmaker)."""
    import contextlib
    import app.api.websockets as ws_mod
    import app.db.database as dbm
    import app.services.ai_service as ai
    import app.services.context_service as cs
    engine, Session = _db(db_file)
    frames = []
    sid = str(uuid.uuid4())

    class FakeWS:
        async def send_json(self, p):
            frames.append(p)

    async def fake_stream(**kw):
        for c in chunks:
            yield c

    async def fake_ctx(**kw):
        return {"answerability": {"allow_first_person_claims": allow_claims}}

    async def fake_state(session_id, question_id="default"):
        return (1, 1)

    monkeypatch.setattr(ai, "stream_llm_with_failover", fake_stream)
    monkeypatch.setattr(cs, "build_session_context", fake_ctx)
    monkeypatch.setattr(ws_mod.ValkeySessionCoordinator, "get_state", staticmethod(fake_state))
    monkeypatch.setattr(dbm, "SessionLocal", Session)
    monkeypatch.setattr(ws_mod, "_outbound_queues", {})
    monkeypatch.setattr(ws_mod.settings, "WS_MAX_ANSWER_CHARS", max_chars)
    monkeypatch.setitem(ws_mod._generation_versions, sid, 1)

    async def run():
        await ws_mod.stream_answer_over_websocket(sid, "q?", "gemini-test", FakeWS(), "p1", 1, answer_id="gen-1")
        for _ in range(50):  # let the fire-and-forget DB writes finish
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
    with contextlib.suppress(Exception):
        asyncio.run(run())
    return frames, Session, engine


def test_ws_answer_writes_usage_once_and_validation(monkeypatch, tmp_path):
    from sqlalchemy import select
    from app.db.models import AITokenUsage, AnswerGeneration
    frames, Session, engine = _run_stream(monkeypatch, tmp_path, ["Hello ", "there."])
    deltas = [f for f in frames if f["event"] == "answer.final.delta"]
    done = [f for f in frames if f["event"] == "answer.final.completed"][0]
    assert [d["payload"]["delta_index"] for d in deltas] == [1, 2]
    assert all("seq" not in d and "text" not in d for d in deltas)
    assert "full_answer" not in done and done["payload"]["full_text"] == "Hello there."
    assert done["payload"]["validation"]["first_person_claims_ok"] is True

    async def check():
        async with Session() as db:
            usage = (await db.execute(select(AITokenUsage.generation_id, AITokenUsage.endpoint))).all()
            gen = (await db.execute(select(AnswerGeneration.validation_status))).all()
        await engine.dispose()
        return usage, gen
    usage, gen = asyncio.run(check())
    assert [tuple(r) for r in usage] == [("gen-1", "/ws/answer")]
    assert [tuple(r) for r in gen] == [("passed",)]


def test_ws_answer_flags_unsupported_first_person_claims(monkeypatch, tmp_path):
    frames, _, engine = _run_stream(monkeypatch, tmp_path, ["At my previous company I built the billing service."], allow_claims=False)
    asyncio.run(engine.dispose())
    done = [f for f in frames if f["event"] == "answer.final.completed"][0]
    assert done["payload"]["validation"]["first_person_claims_ok"] is False


def test_ws_answer_is_capped_and_empty_output_is_an_error(monkeypatch, tmp_path):
    frames, _, engine = _run_stream(monkeypatch, tmp_path, ["a" * 30, "b" * 30, "c" * 30], max_chars=40)
    asyncio.run(engine.dispose())
    done = [f for f in frames if f["event"] == "answer.final.completed"][0]
    assert len(done["payload"]["full_text"]) == 40 and done["payload"]["validation"]["truncated"] is True
    frames, _, engine = _run_stream(monkeypatch, tmp_path, ["", "  "])
    asyncio.run(engine.dispose())
    assert [f["event"] for f in frames][-1] == "error"
    assert not any(f["event"] == "answer.final.completed" for f in frames)


# ── #62 WS contract fixtures: real outbound frames match tests/fixtures/ws_contract.json ────────
def _contract():
    import json
    import pathlib
    return json.loads((pathlib.Path(__file__).parent / "fixtures" / "ws_contract.json").read_text(encoding="utf-8"))


def _assert_frame_matches_contract(frame, contract):
    import app.api.websockets as ws_mod
    ev = frame["event"]
    missing = [k for k in contract["envelope"] if k not in frame]
    assert not missing, (ev, missing)
    assert frame["type"] == ev
    assert not [k for k in contract["forbidden_top_level"] if k in frame], ev
    spec = contract["events"].get(ev)
    assert spec is not None, f"event {ev} is not in the contract fixture"
    assert not [k for k in spec["top"] if k not in frame], ev
    assert not [k for k in spec["payload"] if k not in frame.get("payload", {})], ev
    assert ws_mod._validate_envelope(dict(frame)) is True


def test_answer_stream_frames_match_ws_contract(monkeypatch, tmp_path):
    contract = _contract()
    frames, _, engine = _run_stream(monkeypatch, tmp_path, ["Hello ", "there."])
    asyncio.run(engine.dispose())
    assert {f["event"] for f in frames} == {"answer.final.started", "answer.final.delta", "answer.final.completed"}
    for f in frames:
        _assert_frame_matches_contract(f, contract)
    frames, _, engine = _run_stream(monkeypatch, tmp_path, [""])
    asyncio.run(engine.dispose())
    _assert_frame_matches_contract(frames[-1], contract)


def test_session_resumed_frame_matches_ws_contract(monkeypatch):
    import json
    import app.api.websockets as ws_mod
    from app.cache.redis import redis_cache
    sid = f"c-{uuid.uuid4()}"
    sent = []

    class FakeWS:
        async def send_json(self, p):
            sent.append(p)
    monkeypatch.setattr(ws_mod, "_outbound_queues", {})
    real_send = ws_mod.send_ws_event

    async def send(session_id, payload, client_ws=None):
        await real_send(session_id, payload, client_ws=FakeWS())
    monkeypatch.setattr(ws_mod, "send_ws_event", send)

    async def run():
        await redis_cache.set_cached_item(f"rm:drain_checkpoint:{sid}", json.dumps({"seq": 3}), 300)
        await ws_mod.resume_from_drain_checkpoint(sid)
    asyncio.run(run())
    _assert_frame_matches_contract(sent[0], _contract())
