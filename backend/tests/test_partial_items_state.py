"""Regression tests for the partial-item fixes, part 2 (audit re-score 2026-12-04):
transcript/conversation state, retrieval and jobs, scoped deletes, drain resume, plan limits."""
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
import app.db.models  # noqa: F401  (register every table before create_all)


@pytest.fixture
def db(tmp_path, monkeypatch):
    """File-backed SQLite (several concurrent sessions write) wired in as app.db.database.SessionLocal."""
    import app.db.database as dbm
    path = str(tmp_path / "state.db").replace("\\", "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dbm, "SessionLocal", Session)
    yield Session
    asyncio.run(engine.dispose())


def _count(Session, model, *where):
    async def run():
        async with Session() as s:
            return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar()
    return asyncio.run(run())


# ── #19 provider-neutral ASR events ────────────────────────────────────────────────────────────
def test_speechmatics_and_deepgram_normalize_to_the_same_contract():
    from app.services.deepgram_service import DeepgramService, normalize_speechmatics_event
    sm = normalize_speechmatics_event({
        "message": "AddTranscript",
        "metadata": {"transcript": "", "start_time": 1.0, "end_time": 2.5},
        "results": [{"alternatives": [{"content": "hello", "confidence": 0.9}]},
                    {"alternatives": [{"content": "world", "confidence": 0.7}]}],
    })
    assert sm and sm.provider == "speechmatics" and sm.raw_text == "hello world"
    assert sm.is_final and sm.speech_final and abs(sm.confidence - 0.8) < 1e-9 and sm.duration_ms == 1500.0
    assert normalize_speechmatics_event({"message": "AudioAdded"}) is None
    dg = DeepgramService.normalize_event({
        "is_final": True, "channel": {"alternatives": [{"transcript": "use cubernetes", "confidence": 0.8},
                                                       {"transcript": "use kubernetes"}]},
    })
    assert dg and dg.alternatives == ["use kubernetes"]


# ── #22 correction provenance ──────────────────────────────────────────────────────────────────
def test_correction_records_what_was_heard():
    from app.services.transcript_vocab import correct_transcript_with_confidence
    res = correct_transcript_with_confidence("we deployed it on cuber net ease", software=True)
    if res["changed"]:
        assert all("from" in r for r in res["replacements"])
    assert res["reason"] in ("applied_domain_vocab", "no_match")


# ── #28 cached transcript is bounded ───────────────────────────────────────────────────────────
def test_cached_transcript_keeps_only_the_recent_tail():
    from app.cache.redis import cap_transcript
    text = " ".join(f"word{i}" for i in range(5000))
    capped = cap_transcript(text, max_chars=1000)
    assert len(capped) <= 1000 and capped.endswith("word4999") and not capped.startswith("ord")
    assert cap_transcript("short", max_chars=1000) == "short"


# ── #25 versions never go backwards when the cache loses them ──────────────────────────────────
def test_question_version_resumes_from_postgres_after_cache_loss(db):
    from app.cache.redis import ValkeySessionCoordinator
    from app.db.models import QuestionEvent
    sid = str(uuid.uuid4())

    async def run():
        async with db() as s:
            s.add(QuestionEvent(session_id=sid, question_id="default", question_version=7, status="finalized",
                                question_text="q"))
            await s.commit()
        return await ValkeySessionCoordinator.bump_question_version(sid)
    q_v, g_v = asyncio.run(run())
    assert q_v == 8 and g_v == 8


# ── #29 pronoun resolution keeps confidence and evidence ───────────────────────────────────────
def test_pronoun_resolution_reports_confidence_and_evidence():
    from app.services.context_orchestrator import context_orchestrator as co
    one = co.resolve_pronoun_reference("how does it scale?", ["kafka"])
    many = co.resolve_pronoun_reference("how does it scale?", ["kafka", "redis"])
    none = co.resolve_pronoun_reference("how does it scale?", [])
    assert one["confidence"] > many["confidence"] > none["confidence"]
    assert none["resolved"] is False and none["evidence"] == "no_active_entities_ambiguous"
    assert many["evidence"].startswith("most_recent_active_entity")


# ── #12 predictions and conversation turns are written ─────────────────────────────────────────
def test_prediction_is_recorded_and_promoted(db):
    import app.api.websockets as ws_mod
    from app.db.models import QuestionPrediction
    sid = str(uuid.uuid4())

    async def run():
        await ws_mod._record_prediction(sid, "p-1", "What is Kafka?", 0.7)
        await ws_mod._mark_prediction_promoted(sid, "p-1", "q-9")
        async with db() as s:
            return (await s.execute(select(QuestionPrediction))).scalars().all()
    rows = asyncio.run(run())
    assert len(rows) == 1 and rows[0].was_promoted is True and rows[0].question_id == "q-9" and rows[0].fingerprint


# ── #21 retention ──────────────────────────────────────────────────────────────────────────────
def test_transcript_retention_purges_only_old_rows(db):
    from app.core.job_queue import execute_transcript_retention
    from app.db.models import TranscriptSegment, ConversationTurn
    old = datetime.utcnow() - timedelta(days=91)

    async def seed():
        async with db() as s:
            s.add(TranscriptSegment(session_id="00000000-0000-4000-8000-000000000041", raw_text="old", created_at=old))
            s.add(TranscriptSegment(session_id="00000000-0000-4000-8000-000000000041", raw_text="new"))
            s.add(ConversationTurn(session_id="00000000-0000-4000-8000-000000000041", question_id="q", final_question="old?", created_at=old))
            await s.commit()
    asyncio.run(seed())
    res = asyncio.run(execute_transcript_retention({"retention_days": 90}))
    assert res["deleted"]["transcript_segments"] == 1 and res["deleted"]["conversation_turns"] == 1
    assert _count(db, TranscriptSegment) == 1
    assert asyncio.run(execute_transcript_retention({"retention_days": 90}))["deleted"]["transcript_segments"] == 0


# ── #48 idempotency, #47 reaper ────────────────────────────────────────────────────────────────
class _FakeValkey:
    """Just the list/hash/string commands the job queue uses."""
    def __init__(self):
        self.kv, self.lists, self.hashes = {}, {}, {}

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def get(self, k):
        return self.kv.get(k)

    async def rpush(self, k, v):
        self.lists.setdefault(k, []).append(v)

    async def lrange(self, k, a, b):
        return list(self.lists.get(k, []))

    async def lrem(self, k, n, v):
        lst = self.lists.get(k, [])
        if v in lst:
            lst.remove(v)
            return 1
        return 0

    async def hget(self, k, f):
        return self.hashes.get(k, {}).get(f)

    async def hset(self, k, f, v):
        self.hashes.setdefault(k, {})[f] = v

    async def hdel(self, k, f):
        self.hashes.get(k, {}).pop(f, None)


@pytest.fixture
def fake_valkey(monkeypatch):
    from app.cache.redis import redis_cache
    fake = _FakeValkey()
    monkeypatch.setattr(redis_cache, "_client", fake)
    monkeypatch.setattr(redis_cache, "_redis_available", True)
    return fake


def test_idempotency_key_is_shared_through_valkey(fake_valkey):
    from app.core.job_queue import JobQueueManager, IDEMPOTENCY_PREFIX
    q1, q2 = JobQueueManager(), JobQueueManager()  # two workers / two processes
    a = asyncio.run(q1.enqueue("session_summary", {"session_id": "s"}, idempotency_key="summary:s"))
    b = asyncio.run(q2.enqueue("session_summary", {"session_id": "s"}, idempotency_key="summary:s"))
    assert a == b and fake_valkey.kv[IDEMPOTENCY_PREFIX + "summary:s"] == a
    assert len(fake_valkey.lists["rm:arq:jobs"]) == 1


def test_reaper_requeues_only_expired_leases(fake_valkey):
    from app.core.job_queue import JobQueueManager, LEASE_KEY, LEASE_TIMEOUT_S, PROCESSING_KEY, JOBS_KEY
    stale, fresh, legacy = (json.dumps({"id": i, "job_type": "x"}) for i in ("j-stale", "j-fresh", "j-legacy"))
    fake_valkey.lists[PROCESSING_KEY] = [stale, fresh, legacy]
    now = time.time()
    fake_valkey.hashes[LEASE_KEY] = {"j-stale": str(now - LEASE_TIMEOUT_S - 1), "j-fresh": str(now)}
    q = JobQueueManager()
    assert asyncio.run(q.reap_stale_processing(now)) == 1
    assert fake_valkey.lists[JOBS_KEY] == [stale]
    assert fake_valkey.lists[PROCESSING_KEY] == [fresh, legacy]
    assert "j-legacy" in fake_valkey.hashes[LEASE_KEY]  # first sighting starts its lease clock


def test_maintenance_enqueues_retention_once_per_day(fake_valkey):
    from app.core.job_queue import JobQueueManager
    q = JobQueueManager()
    asyncio.run(q.run_maintenance_once())
    asyncio.run(q.run_maintenance_once())
    jobs = [json.loads(j) for j in fake_valkey.lists.get("rm:arq:jobs", [])]
    assert [j["job_type"] for j in jobs] == ["transcript_retention"]


# ── #34 ingestion by id + checksum ─────────────────────────────────────────────────────────────
def test_ingestion_job_carries_no_content_and_is_idempotent_by_checksum(db, monkeypatch):
    import app.core.job_queue as jq
    from app.db.models import KnowledgeDocument, User
    from app.services.rag_service import rag_service
    calls = []

    async def fake_index(**kw):
        calls.append(kw)
        from app.db.models import SemanticEmbedding
        kw["db"].add(SemanticEmbedding(user_id=kw["user_id"], source_type=kw["source_type"], source_id=kw["source_id"],
                                       chunk_text="c", embedding_json="[]",
                                       metadata_json=json.dumps(kw.get("metadata") or {})))
        await kw["db"].flush()
        return 1
    monkeypatch.setattr(rag_service, "index_document", fake_index)
    uid, did = uuid.uuid4(), uuid.uuid4()

    async def seed():
        async with db() as s:
            s.add(User(id=uid, email="k@example.com", password_hash="x"))
            s.add(KnowledgeDocument(id=did, user_id=uid, document_name="n", content="kafka notes"))
            await s.commit()
    asyncio.run(seed())
    payload = jq.ingestion_payload(uid, "knowledge", did, "kafka notes")
    assert "content" not in payload and len(payload["checksum"]) == 64
    assert asyncio.run(jq.execute_document_ingestion(payload))["status"] == "indexed"
    assert calls[0]["text"] == "kafka notes"
    assert asyncio.run(jq.execute_document_ingestion(payload))["status"] == "unchanged"
    other = jq.ingestion_payload(uuid.uuid4(), "knowledge", did, "kafka notes")  # not the owner
    assert asyncio.run(jq.execute_document_ingestion(other)) == {"status": "skipped", "reason": "source_missing"}


# ── #37 late retrieval is cancelled, #39 context is budgeted ───────────────────────────────────
def test_retrieval_deadline_cancels_late_adapters():
    from app.services.rag_service import ParallelRetrievalOrchestrator
    state = {"cancelled": False}

    async def slow():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def fast():
        return [1]
    res = asyncio.run(ParallelRetrievalOrchestrator.gather_with_deadline({"slow": slow(), "fast": fast()}, timeout_s=0.05))
    assert res["fast"]["status"] == "ok" and res["slow"]["status"] == "timeout" and state["cancelled"]


def test_context_is_fitted_to_the_token_budget_lowest_priority_first():
    from app.services.prompt_builder import build_context_message
    msg = build_context_message(
        "Explain Kafka?", resume_context="R" * 2000, transcript="T" * 8000, history="H" * 1000,
        token_budget=1000,
    )
    assert "Explain Kafka?" in msg and msg.count("R") == 2000
    assert len(msg) <= 1000 * 4 + 400
    assert msg.count("T") < 8000


# ── #49 scoped deletes ─────────────────────────────────────────────────────────────────────────
def test_deleting_a_resume_removes_only_its_own_derived_data(db):
    from app.db.models import Resume, SemanticEmbedding, User
    from app.services.scoped_deletion import delete_resume_cascade
    uid, r1, r2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def run():
        async with db() as s:
            s.add(User(id=uid, email="r@example.com", password_hash="x"))
            for rid in (r1, r2):
                s.add(Resume(id=rid, user_id=uid, file_name="cv", parsed_content="text"))
                s.add(SemanticEmbedding(user_id=str(uid), source_type="resume", source_id=str(rid),
                                        chunk_text="c", embedding_json="[]"))
            await s.commit()
            out = await delete_resume_cascade(s, r1)
            await s.commit()
            return out
    out = asyncio.run(run())
    assert out == {"embeddings": 1, "objects": 0, "resumes": 1}  # no stored original in this test
    assert _count(db, Resume) == 1 and _count(db, SemanticEmbedding, SemanticEmbedding.source_id == str(r2)) == 1
    assert _count(db, User) == 1  # the account is untouched


def test_deleting_a_session_removes_its_live_rows_and_keeps_others(db):
    from app.db.models import (AITokenUsage, ConversationTurn, Session as SessionModel, TranscriptSegment, User)
    from app.services.scoped_deletion import delete_session_cascade
    uid, s1, s2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def run():
        async with db() as s:
            s.add(User(id=uid, email="s@example.com", password_hash="x"))
            for sid in (s1, s2):
                s.add(SessionModel(id=sid, user_id=uid, session_name="x", company_name="c", role_name="r"))
                s.add(TranscriptSegment(session_id=str(sid), raw_text="t"))
                s.add(ConversationTurn(session_id=str(sid), question_id="q", final_question="?"))
            s.add(AITokenUsage(session_id=str(s1), user_id=str(uid), model="m", provider="p"))
            await s.commit()
            await delete_session_cascade(s, s1)
            await s.commit()
    asyncio.run(run())
    assert _count(db, SessionModel) == 1 and _count(db, TranscriptSegment) == 1 and _count(db, ConversationTurn) == 1
    assert _count(db, AITokenUsage, AITokenUsage.session_id.is_(None)) == 1  # kept for cost, unlinked


# ── #55 drain checkpoint is read on reconnect ──────────────────────────────────────────────────
def test_reconnect_resumes_from_drain_checkpoint(monkeypatch):
    import app.api.websockets as ws_mod
    from app.cache.redis import redis_cache
    sid = f"drain-{uuid.uuid4()}"
    sent = []

    async def fake_send(session_id, payload, client_ws=None):
        sent.append(payload)
    monkeypatch.setattr(ws_mod, "send_ws_event", fake_send)

    async def run():
        await redis_cache.set_cached_item(f"rm:drain_checkpoint:{sid}", json.dumps({"seq": 41, "drained_at": 1.0}), 300)
        first = await ws_mod.resume_from_drain_checkpoint(sid)
        second = await ws_mod.resume_from_drain_checkpoint(sid)
        return first, second
    first, second = asyncio.run(run())
    assert first and first["last_sequence"] == 41 and second is None
    assert ws_mod._get_next_seq(sid) == 42
    assert sent[0]["event"] == "session.resumed"


# ── #60 per-plan limits are data ───────────────────────────────────────────────────────────────
def test_plan_limits_default_to_global_settings_and_follow_the_table(db):
    from app.core.config import settings
    from app.db.models import PlanLimit
    from app.services import plan_limits as pl
    pl.clear_cache()

    async def run():
        async with db() as s:
            s.add(PlanLimit(plan_name="Free Plan"))
            s.add(PlanLimit(plan_name="Pro Plan", daily_answers=2, max_concurrent_sockets=5, max_session_minutes=30))
            await s.commit()
            return await pl.get_plan_limits(s, "free plan"), await pl.get_plan_limits(s, "Pro Plan")
    free, pro = asyncio.run(run())
    assert free.daily_answers is None and free.concurrent_sockets == settings.WS_MAX_CONNECTIONS_PER_USER
    assert free.session_seconds == settings.WS_MAX_SESSION_SECONDS
    assert pro.concurrent_sockets == 5 and pro.session_seconds == 1800
    user = f"u-{uuid.uuid4()}"
    assert [asyncio.run(pl.consume_answer(user, pro)) for _ in range(3)] == [True, True, False]
    assert asyncio.run(pl.consume_answer(user, free)) is True
    pl.clear_cache()


def test_daily_audio_minutes_are_tracked():
    from app.services import plan_limits as pl
    limits = pl.PlanLimits("p", daily_audio_minutes=1)
    user = f"u-{uuid.uuid4()}"
    assert asyncio.run(pl.audio_seconds_remaining(user, limits)) == 60
    asyncio.run(pl.record_audio_seconds(user, 45))
    assert asyncio.run(pl.audio_seconds_remaining(user, limits)) == 15
    assert asyncio.run(pl.audio_seconds_remaining(user, pl.PlanLimits("p"))) is None
