"""Follow-up questions are linked to the previous question (not a guessed keyword), every question asked so far is
in the prompt, and the recent transcript goes in on both answer paths."""
import asyncio

import pytest

from app.services import context_orchestrator as co_mod
from app.services.context_orchestrator import context_orchestrator as co
from app.services.prompt_builder import build_context_message


class FakeCache:
    def __init__(self):
        self.data = {}

    async def get_cached_item(self, key):
        return self.data.get(key)

    async def set_cached_item(self, key, content, expire_seconds=0):
        self.data[key] = content


@pytest.mark.parametrize("question", [
    "How do you use it?",
    "Okay. And how do you use it in your project?",
    "Can you give an example?",
    "Why?",
    "How so?",
    "What about thread safety?",
    "Where would you use that?",
    "Tell me more about the trade-offs",
])
def test_followups_are_detected(question):
    assert co.is_followup(question)


@pytest.mark.parametrize("question", [
    "What is Docker?",
    "Do you know encapsulation?",
    "Explain the CAP theorem",
    "Design a URL shortener",
    "What are the features of OOPS?",
])
def test_new_questions_are_not_followups(question):
    assert not co.is_followup(question)


def test_followup_links_to_previous_question_not_a_stale_keyword():
    asked = ["Tell me about your last project", "Do you know encapsulation?"]
    res = co.link_followup("How do you use it?", asked, active_entities=["kafka"])   # Kafka came up earlier
    assert res["resolved"] and res["evidence"] == "previous_question"
    assert 'previous question: "Do you know encapsulation?"' in res["resolved_question"]
    assert "kafka" not in res["resolved_question"].lower()
    assert "encapsulation" in res["search_query"].lower() and "how do you use it" in res["search_query"].lower()


def test_new_question_is_left_as_it_is():
    res = co.link_followup("What is Docker?", ["Do you know encapsulation?"], active_entities=["kafka"])
    assert not res["resolved"] and res["resolved_question"] == "What is Docker?"
    assert res["search_query"] == "What is Docker?"


def test_repeat_of_the_last_question_links_to_the_one_before():
    asked = ["What is polymorphism?", "Do you know encapsulation?"]
    res = co.link_followup("Do you know encapsulation? How is it used?", asked)
    assert "Do you know encapsulation?" in res["resolved_question"]
    res = co.link_followup("Do you know encapsulation", ["What is polymorphism?", "Do you know encapsulation?"])
    assert not res["resolved"]                                  # not a follow-up: no hint at all


def test_first_question_falls_back_to_entity_rule():
    res = co.link_followup("How does it scale?", [], active_entities=["kafka"])
    assert res["bound_entity"] == "kafka" and res["search_query"] == "How does it scale?"


def test_question_list_is_kept_in_order_without_consecutive_repeats(monkeypatch):
    fake = FakeCache()
    monkeypatch.setattr(co_mod, "redis_cache", fake)

    async def run():
        await co.record_question("s1", "Do you know encapsulation?")
        await co.record_question("s1", "do you know encapsulation")          # same question again: kept once
        await co.record_question("s1", "How do you use it?")
        await co.record_question("s1", "")
        await co.record_question(None, "ignored")
        for i in range(60):
            await co.record_question("s2", f"question number {i}")
        return await co.get_questions("s1"), await co.get_questions("s2"), await co.get_questions("nope")

    s1, s2, none = asyncio.run(run())
    assert s1 == ["Do you know encapsulation?", "How do you use it?"]
    assert len(s2) == co.MAX_QUESTIONS_KEPT and s2[-1] == "question number 59"
    assert none == []
    assert co.format_questions(s1) == "1. Do you know encapsulation?\n2. How do you use it?"


def test_prompt_carries_the_questions_so_far_section():
    msg = build_context_message(question="How do you use it?", transcript="...so how do you use it?",
                                questions_so_far="1. Do you know encapsulation?")
    assert "<questions_asked_so_far>\n1. Do you know encapsulation?\n</questions_asked_so_far>" in msg
    assert "<conversation_so_far>" in msg
    assert msg.index("<questions_asked_so_far>") < msg.index("<question>")
    assert "<questions_asked_so_far>" not in build_context_message(question="Q?")


def test_ws_inputs_include_transcript_but_fingerprint_ignores_it(monkeypatch):
    """A provisional started mid-question must still match its final: the growing transcript is left out of the
    fingerprint, everything else stays in it."""
    from app.api import websockets as ws
    from app.services import context_service

    transcript = {"text": "Interviewer: do you know encapsulation"}

    async def fake_get_transcript(session_id):
        return transcript["text"]

    async def fake_build(**kw):
        return {"resolved_question": kw["latest_question"], "role_info": "", "jd_context": "",
                "resume_context": "", "knowledge_context": "", "previous_context": "",
                "questions_so_far": "1. Do you know encapsulation?", "custom_prompts": []}

    class FakeSessionCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    from app.cache import redis as redis_mod
    from app.db import database
    monkeypatch.setattr(redis_mod.redis_cache, "get_transcript", fake_get_transcript)
    monkeypatch.setattr(context_service, "build_session_context", fake_build)
    monkeypatch.setattr(database, "SessionLocal", lambda: FakeSessionCtx())

    async def run():
        a = await ws._build_generation_inputs("sess-x", "How do you use it?", "auto")
        transcript["text"] += " ... and how do you use it?"
        b = await ws._build_generation_inputs("sess-x", "How do you use it?", "auto")
        return a, b

    a, b = asyncio.run(run())
    assert "<conversation_so_far>" in a["context_prompt"] and "encapsulation" in a["context_prompt"]
    assert "<questions_asked_so_far>" in a["context_prompt"]
    assert a["context_prompt"] != b["context_prompt"]
    assert a["fingerprint"] == b["fingerprint"]
