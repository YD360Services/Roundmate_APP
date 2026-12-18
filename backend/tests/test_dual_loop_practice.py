"""Dual-Loop: mock-interview (Loop 1) answers reach live answers (Loop 2) from the server, per user.

Covers the three breaks found in audits/FEATURE_REVIEW_2026-12-18.md:
- P1: an active doc/prompt made the knowledge parser drop everything else (and the doc itself, in the web format);
- P2: a cached pre-warm packet replaced the request's context for every later question of the session;
- P3: practice answers lived in shared browser storage, so they could reach another account's answers.
"""
import asyncio
import json
import types
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import MockInterviewState
from app.services import practice_memory
from app.services.candidate_memory import CandidateMemoryStore
from app.services.context_orchestrator import (
    context_orchestrator,
    knowledge_selection,
    prewarm_packet_matches,
)

GOOD = {"topic": "Caching", "question": "How did you design the caching layer for your API?",
        "answer": "I put Redis in front of Postgres and cut p95 latency by 40% for the orders API.",
        "score": 85, "feedback": "good", "suggested_answer": "AI-WRITTEN-SUGGESTION"}
WEAK = {"topic": "Kafka", "question": "How did you handle Kafka consumer lag?",
        "answer": "I am not sure.", "score": 30, "feedback": "weak", "suggested_answer": "x"}


async def _db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _add_interview(Session, user_id, history):
    async with Session() as db:
        db.add(MockInterviewState(user_id=user_id, state="DONE", company="Acme", role="SWE",
                                  history_json=json.dumps(history)))
        await db.commit()


# ---------------- Loop 1 storage -> practice answers

def test_only_good_own_words_are_kept_once_per_question():
    # history is chronological: the earlier attempt at the same question comes first
    rows = [types.SimpleNamespace(history_json=json.dumps([dict(GOOD, answer="older answer"), WEAK, GOOD]),
                                  company="Acme", role="SWE")]
    answers = practice_memory._answers_from_rows(rows)
    assert [a["answer"] for a in answers] == [GOOD["answer"]]          # weak dropped, newest of a repeat wins
    assert "AI-WRITTEN-SUGGESTION" not in json.dumps(answers)        # never the AI's suggested answer


def test_unrelated_practice_answer_is_not_retrieved():
    items = CandidateMemoryStore.normalize_mock_qas([GOOD], role="SWE", company="Acme")
    store = CandidateMemoryStore()
    store.add_memories(items)
    assert store.retrieve_top_memories("binary search tree traversal", ["binary", "tree"]) == []
    assert store.retrieve_top_memories("caching layer redis", ["caching", "redis"]) != []


def test_practice_answers_reach_live_context_for_their_owner_only():
    async def run():
        engine, Session = await _db()
        alice, bob = uuid.uuid4(), uuid.uuid4()
        await _add_interview(Session, alice, [GOOD, WEAK])
        async with Session() as db:
            ctx_alice = await context_orchestrator.prepare_context(
                session_id=None, user_id=alice, db=db, keywords=["caching", "layer", "api"], technologies=["Redis"])
            ctx_bob = await context_orchestrator.prepare_context(
                session_id=None, user_id=bob, db=db, keywords=["caching", "layer", "api"], technologies=["Redis"])
        await engine.dispose()
        return ctx_alice["knowledge_context"], ctx_bob["knowledge_context"]

    alice_ctx, bob_ctx = asyncio.run(run())
    assert practice_memory.PRACTICE_HEADER in alice_ctx and "40%" in alice_ctx
    assert "not sure" not in alice_ctx                                    # weak answer never used
    assert practice_memory.PRACTICE_HEADER not in bob_ctx and "40%" not in bob_ctx


def test_client_sent_practice_block_is_ignored():
    # Older web builds sent practice answers from shared browser storage; they may belong to another account.
    async def run():
        engine, Session = await _db()
        async with Session() as db:
            ctx = await context_orchestrator.prepare_context(
                session_id=None, user_id=uuid.uuid4(), db=db, keywords=["caching"], technologies=[],
                knowledge_content="[CANDIDATE MOCK PRACTICE ANSWERS]: Practice Q (SWE @ Acme): caching -> "
                                  "Prepared Answer: SOMEONE-ELSES-STORY with caching|")
        await engine.dispose()
        return ctx["knowledge_context"]

    assert "SOMEONE-ELSES-STORY" not in asyncio.run(run())


def test_new_mock_answer_invalidates_cached_practice_answers():
    async def run():
        engine, Session = await _db()
        uid = uuid.uuid4()
        async with Session() as db:
            assert await practice_memory.load_practice_answers(db, uid) == []     # caches the empty list
        await _add_interview(Session, uid, [GOOD])
        await practice_memory.invalidate_practice_answers(uid)
        async with Session() as db:
            answers = await practice_memory.load_practice_answers(db, uid)
        await engine.dispose()
        return answers

    assert [a["answer"] for a in asyncio.run(run())] == [GOOD["answer"]]


# ---------------- P1: knowledge_content parsing

def test_web_format_loads_selected_doc_and_does_not_look_up_text_as_ids():
    doc_id, prompt_id = str(uuid.uuid4()), str(uuid.uuid4())
    web = (f"[REFERENCE DOCUMENT: Notes]\nsome, text, with commas\n\ndoc_id:{doc_id}|"
           f"[SYSTEM PROMPT DIRECTIVE: Style]\nbe brief\n\nprompt_id:{prompt_id}|"
           "[CANDIDATE MOCK PRACTICE ANSWERS]: Practice Q (a @ b): q -> Prepared Answer: a|")
    tried = []

    async def fake_load(val, repo, uid):
        tried.append(val)
        return {"name": "Notes", "type": "document", "content": "stored doc"} if val == doc_id else None

    async def run():
        orig = context_orchestrator._load_knowledge_doc
        context_orchestrator._load_knowledge_doc = fake_load
        try:
            return await context_orchestrator.get_session_knowledge_docs(uuid.uuid4(), web, None)
        finally:
            context_orchestrator._load_knowledge_doc = orig

    docs = asyncio.run(run())
    assert tried == [doc_id, prompt_id]                       # only real ids, no text fragments
    assert docs == [{"name": "Notes", "type": "document", "content": "stored doc"}]


def test_inline_text_is_kept_when_no_id_resolves():
    async def none_load(val, repo, uid):
        return None

    async def run():
        orig = context_orchestrator._load_knowledge_doc
        context_orchestrator._load_knowledge_doc = none_load
        try:
            return await context_orchestrator.get_session_knowledge_docs(
                uuid.uuid4(), f"[REFERENCE DOCUMENT: Notes]\nlocal only text\n\ndoc_id:{uuid.uuid4()}|", None)
        finally:
            context_orchestrator._load_knowledge_doc = orig

    docs = asyncio.run(run())
    assert len(docs) == 1 and "local only text" in docs[0]["content"] and "doc_id" not in docs[0]["content"]


def test_old_desktop_comma_joined_ids_still_parse():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert knowledge_selection(f"prompt_id:{a},{b}|") == sorted([a, b])
    assert knowledge_selection(f"doc_id:{a.upper()}|") == [a]


# ---------------- P2: pre-warmed context

def _packet(question, knowledge=""):
    return {"for_question": question, "selection": knowledge_selection(knowledge),
            "resume_context": "PACKET-RESUME", "candidate_memories": "PACKET-KNOWLEDGE"}


def test_prewarm_packet_matches_only_its_question_and_selection():
    d = str(uuid.uuid4())
    pkt = _packet("How did you design the caching layer", f"doc_id:{d}")
    assert prewarm_packet_matches(pkt, "How did you design the caching layer for your API?", f"doc_id:{d}|")
    assert not prewarm_packet_matches(pkt, "Tell me about a conflict with your manager", f"doc_id:{d}|")
    assert not prewarm_packet_matches(pkt, "How did you design the caching layer for your API?", "")
    assert not prewarm_packet_matches({"resume_context": "old packet without markers"}, "anything", "")


def test_answer_uses_fresh_context_when_the_packet_is_for_another_question(monkeypatch):
    import app.api.answers as A
    from app.schemas.answer import AnswerRequest

    sid = str(uuid.uuid4())
    built = []
    state = {}

    async def fake_verify(*a, **k):
        return types.SimpleNamespace(user_id=None, session_name="", role_name="SWE", company_name="Acme",
                                     job_description_id=None)

    async def fake_build(**kw):
        built.append(kw)
        return {"role_info": "", "jd_context": "", "resume_context": "FRESH-RESUME",
                "knowledge_context": "FRESH-KNOWLEDGE", "previous_context": ""}

    async def get_state(s):
        return state.get(s)

    async def nothing(*a, **k):
        return None

    async def no_prompts(*a, **k):
        return []

    monkeypatch.setattr(A, "verify_session_ownership", fake_verify)
    monkeypatch.setattr(A, "build_session_context", fake_build)
    monkeypatch.setattr(A.context_orchestrator, "get_custom_prompts", no_prompts)
    monkeypatch.setattr(A.redis_cache, "get_session_state", get_state)
    monkeypatch.setattr(A.redis_cache, "get_cached_item", nothing)
    monkeypatch.setattr(A.redis_cache, "set_cached_item", nothing)

    async def ask(question):
        built.clear()
        req = AnswerRequest(session_id=sid, question=question)
        ctx = await A._prepare_answer_context(req, db=None, current_user=None)
        return bool(built), ctx.context_message

    state[sid] = {"prewarmed_context": _packet("How did you design the caching layer")}
    fresh, msg = asyncio.run(ask("Tell me about a conflict with your manager"))
    assert fresh and "FRESH-KNOWLEDGE" in msg and "PACKET-RESUME" not in msg

    fresh, msg = asyncio.run(ask("How did you design the caching layer for your API?"))
    assert not fresh and "PACKET-KNOWLEDGE" in msg                   # same question: the packet is still used
