"""
Mock interview endpoints never fabricate content (LLD gap audit 2026-12-04, kept outside the repo in ../audits/, Phase 0).

Before: an LLM outage returned a canned opening question, a word-count heuristic score and a template
"suggested answer" that invented candidate experience ("increased throughput by 40%").
Now: the request fails over to the next configured provider's model; only when every provider is
down -> 503 LLM_UNAVAILABLE, and when they answered but never usably -> 502 LLM_BAD_OUTPUT.
"""
import pytest
from fastapi.testclient import TestClient

import app.api.mock_interviews as mock_mod
from app.main import app
from app.core.deps import get_current_user

# These tests exercise endpoint behaviour; auth is covered by test_mock_tts_require_auth below.
@pytest.fixture(autouse=True)
def _signed_in(request):
    if request.node.name.startswith('test_mock_tts_require_auth'):
        yield
        return
    app.dependency_overrides[get_current_user] = lambda: object()
    yield
    app.dependency_overrides.pop(get_current_user, None)
from app.services.ai_service import LLMUnavailableError

FEEDBACK_BODY = {"question": "Tell me about a project.", "user_answer": "I built a cache."}
EVAL_BODY = {"history": [{"question": "Q", "answer": "A"}]}


CHAIN = ["model-a", "model-b", "model-c"]


@pytest.fixture(autouse=True)
def _no_agent(monkeypatch):
    """These tests cover the plain-generation fallback; the tool-calling agent has its own tests
    (test_agent.py). Make the agent step aside so nothing here can reach a real provider."""
    import app.services.agent as agent

    async def unavailable(*args, **kwargs):
        raise agent.AgentError("agent disabled in this test")
    monkeypatch.setattr(agent, "run_agent", unavailable)


def _patch_llm(monkeypatch, result, calls=None):
    """result: one value for every model, or a dict model -> value. Exceptions are raised."""
    monkeypatch.setattr(mock_mod, "failover_model_chain", lambda requested, system_prompt="", **kw: list(CHAIN))

    async def fake_call_llm(prompt, system_prompt, model=None, **kwargs):
        if calls is not None:
            calls.append(model)
        value = result.get(model) if isinstance(result, dict) else result
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(mock_mod, "call_llm", fake_call_llm)


@pytest.mark.parametrize("path,body", [
    ("/api/mock-interview/first-question", {}),
    ("/api/mock-interview/feedback", FEEDBACK_BODY),
    ("/api/mock-interview/evaluate", EVAL_BODY),
])
def test_llm_outage_is_explicit_503_not_canned_content(monkeypatch, path, body):
    _patch_llm(monkeypatch, LLMUnavailableError("down"))
    r = TestClient(app).post(path, json=body)
    assert r.status_code == 503
    assert r.json()["error_code"] == "LLM_UNAVAILABLE"
    text = r.text.lower()
    assert "40%" not in text and "introduce yourself" not in text and "score" not in r.json()


@pytest.mark.parametrize("path,body,reply", [
    ("/api/mock-interview/first-question", {}, "not json"),
    ("/api/mock-interview/feedback", FEEDBACK_BODY, '{"feedback": "ok", "suggested_answer": "x", "next_question": "y"}'),
    ("/api/mock-interview/feedback", FEEDBACK_BODY, '{"score": 250, "feedback": "ok", "suggested_answer": "x", "next_question": "y"}'),
    ("/api/mock-interview/evaluate", EVAL_BODY, '{"score": 70}'),
])
def test_malformed_model_output_is_502_without_invented_defaults(monkeypatch, path, body, reply):
    _patch_llm(monkeypatch, reply)
    r = TestClient(app).post(path, json=body)
    assert r.status_code == 502
    assert r.json()["error_code"] == "LLM_BAD_OUTPUT"


def test_valid_model_output_passes_through(monkeypatch):
    _patch_llm(monkeypatch, '{"score": "87", "feedback": "f", "suggested_answer": "s", "next_question": "n"}')
    r = TestClient(app).post("/api/mock-interview/feedback", json=FEEDBACK_BODY)
    assert r.status_code == 200
    assert r.json() == {"score": 87, "feedback": "f", "suggested_answer": "s", "next_question": "n"}


def test_empty_history_is_not_given_a_made_up_score():
    r = TestClient(app).post("/api/mock-interview/evaluate", json={"history": []})
    assert r.status_code == 422


def test_tts_model_cannot_inject_query_params(monkeypatch):
    monkeypatch.setattr(mock_mod.settings, "DEEPGRAM_API_KEY", "test-not-a-real-key")
    r = TestClient(app).post("/api/tts/speak", json={"text": "hi", "model": "aura&callback=https://evil.example"})
    assert r.status_code == 422


def test_fails_over_to_next_provider_when_first_is_down(monkeypatch):
    calls = []
    _patch_llm(monkeypatch, {
        "model-a": LLMUnavailableError("down"),
        "model-b": RuntimeError("timeout"),
        "model-c": '{"question": "Why this team?"}',
    }, calls)
    r = TestClient(app).post("/api/mock-interview/first-question", json={})
    assert r.status_code == 200 and r.json() == {"question": "Why this team?"}
    assert calls == CHAIN


def test_fails_over_when_first_model_returns_unusable_output(monkeypatch):
    calls = []
    _patch_llm(monkeypatch, {
        "model-a": '{"feedback": "missing score"}',
        "model-b": '{"score": 64, "feedback": "f", "suggested_answer": "s", "next_question": "n"}',
    }, calls)
    r = TestClient(app).post("/api/mock-interview/feedback", json=FEEDBACK_BODY)
    assert r.status_code == 200 and r.json()["score"] == 64
    assert calls == ["model-a", "model-b"]


def test_chain_puts_requested_model_first_and_dedupes(monkeypatch):
    from app.services import ai_service
    monkeypatch.setattr(ai_service.settings, "OPENAI_API_KEY", "test-not-real")
    monkeypatch.setattr(ai_service.settings, "ANTHROPIC_API_KEY", "test-not-real")
    chain = ai_service.failover_model_chain("gpt-4o-mini", "mock interview")
    assert chain[0] == "gpt-4o-mini"
    assert len(chain) == len(set(chain))
    assert "claude-haiku-5-5" in chain


@pytest.mark.parametrize("path", [
    "/api/tts/speak", "/api/mock-interview/first-question", "/api/mock-interview/feedback",
    "/api/mock-interview/evaluate", "/api/mock-interview/normalize-memories",
    "/api/v1/mock-interview/first-question",
])
def test_mock_tts_require_auth(path):
    r = TestClient(app).post(path, json={})
    assert r.status_code == 401
