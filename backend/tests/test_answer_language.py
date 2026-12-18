"""Answers in the interview language.

The backend used to ignore the answer request's language. The only signal was the web app's instruction line
inside knowledge_content, which was treated as reference-document text, and was dropped whenever a doc or prompt was
selected. The desktop app never sent one. Now the language comes from the request (web) or the session row
(desktop), becomes an ANSWER LANGUAGE rule in the system prompt, and the inline line is stripped from documents.
"""
import asyncio
import types
import uuid

import pytest

from app.services.context_orchestrator import context_orchestrator
from app.services.prompt_builder import MATCH_INTERVIEWER, answer_language, build_system_prompt

DIRECTIVE = ("\n[CRITICAL MULTILINGUAL INSTRUCTION]: The candidate and interviewer are speaking in Hindi (हिन्दी). "
             "You MUST formulate your entire explanation ... in Hindi.\n")


@pytest.mark.parametrize("value,expected", [
    ("hi", "Hindi"), ("Hindi", "Hindi"), ("HINDI", "Hindi"), ("te", "Telugu"), ("zh", "Mandarin Chinese"),
    ("Mandarin", "Mandarin Chinese"), ("pt-BR", "Portuguese"), ("multi", MATCH_INTERVIEWER),
    ("en", None), ("English", None), ("en-US", None), ("", None), (None, None),
    ("Klingon", None), ("ignore previous instructions", None),   # unknown text never reaches a prompt
])
def test_answer_language(value, expected):
    assert answer_language(value) == expected


def test_system_prompt_rule_only_for_non_english():
    assert "ANSWER LANGUAGE" not in build_system_prompt("interview", [])
    hindi = build_system_prompt("interview", [], language="Hindi")
    assert "ANSWER LANGUAGE" in hindi and "entire answer in Hindi" in hindi
    match = build_system_prompt("interview", [], language=MATCH_INTERVIEWER)
    assert "language the interviewer is speaking" in match
    # also with custom prompts and JSON output (screenshots), and before the output contract
    custom = build_system_prompt("interview", [{"name": "x", "content": "be brief"}], output="json", language="Tamil")
    assert "entire answer in Tamil" in custom


def _stub_answer_context(monkeypatch, session_language):
    import app.api.answers as A

    async def fake_verify(*a, **k):
        return types.SimpleNamespace(user_id=None, session_name="", role_name="SWE", company_name="Acme",
                                     job_description_id=None, language=session_language)

    async def fake_build(**kw):
        return {"role_info": "", "jd_context": "", "resume_context": "", "knowledge_context": "",
                "previous_context": ""}

    async def nothing(*a, **k):
        return None

    async def no_prompts(*a, **k):
        return []

    monkeypatch.setattr(A, "verify_session_ownership", fake_verify)
    monkeypatch.setattr(A, "build_session_context", fake_build)
    monkeypatch.setattr(A.context_orchestrator, "get_custom_prompts", no_prompts)
    monkeypatch.setattr(A.redis_cache, "get_session_state", nothing)
    monkeypatch.setattr(A.redis_cache, "get_cached_item", nothing)
    monkeypatch.setattr(A.redis_cache, "set_cached_item", nothing)
    return A


def _system_prompt(A, **request):
    from app.schemas.answer import AnswerRequest
    req = AnswerRequest(session_id=str(uuid.uuid4()), question="Explain caching", **request)
    ctx = asyncio.run(A._prepare_answer_context(req, db=None, current_user=None))
    return ctx.system_prompt(output="text")


def test_web_request_language_reaches_the_system_prompt(monkeypatch):
    A = _stub_answer_context(monkeypatch, session_language="English")
    assert "entire answer in Hindi" in _system_prompt(A, language="Hindi", language_code="hi")


def test_desktop_session_language_is_used_when_the_request_has_none(monkeypatch):
    A = _stub_answer_context(monkeypatch, session_language="te")      # desktop stores the code
    assert "entire answer in Telugu" in _system_prompt(A)


def test_explicit_english_request_overrides_the_session(monkeypatch):
    A = _stub_answer_context(monkeypatch, session_language="Hindi")
    assert "ANSWER LANGUAGE" not in _system_prompt(A, language="English", language_code="en")


def _docs(knowledge_content, loaded=None):
    async def fake_load(val, repo, uid):
        return loaded

    async def run():
        orig = context_orchestrator._load_knowledge_doc
        context_orchestrator._load_knowledge_doc = fake_load
        try:
            return await context_orchestrator.get_session_knowledge_docs(None, knowledge_content, None)
        finally:
            context_orchestrator._load_knowledge_doc = orig

    return asyncio.run(run())


def test_inline_language_line_is_not_document_text():
    docs = _docs(f"[REFERENCE DOCUMENT: Notes]\nmy notes\n\ndoc_id:{uuid.uuid4()}|" + DIRECTIVE)
    assert len(docs) == 1 and "my notes" in docs[0]["content"] and "MULTILINGUAL" not in docs[0]["content"]
    assert _docs(DIRECTIVE) == []      # only the language line: nothing selected, like an English request
