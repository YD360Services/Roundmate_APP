"""Resume match score: falls through to the next configured model when one fails, reads the first number
("85/100" is 85), and answers 503 without provider error text when every model fails."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.answers as answers
from app.core.deps import get_current_user
from app.services import ai_service


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(answers.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: object()
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda *a, **k: ["model-a", "", "model-b"])
    return TestClient(app)


def _payload():
    return {"resume_content": "Java, Spring Boot, 5 years", "jd_content": "Java developer", "role": "SDE"}


def test_score_falls_through_to_the_next_model_and_reads_the_first_number(client, monkeypatch):
    calls = []

    async def _llm(prompt, system_prompt, model=None, **kw):
        calls.append(model)
        if model == "model-a":
            raise RuntimeError("rate limited: secret-provider-detail")
        return "85/100"

    monkeypatch.setattr(answers, "call_llm", _llm)
    res = client.post("/api/v1/answers/transcript", json=_payload())
    assert res.status_code == 200
    assert res.json() == {"answer": "85"}
    assert calls == ["model-a", None]


def test_score_skips_non_numeric_replies(client, monkeypatch):
    replies = iter(["I cannot rate this.", "72"])

    async def _llm(*a, **kw):
        return next(replies)

    monkeypatch.setattr(answers, "call_llm", _llm)
    assert client.post("/api/v1/answers/transcript", json=_payload()).json() == {"answer": "72"}


def test_score_all_models_failing_is_503_without_provider_text(client, monkeypatch):
    async def _llm(*a, **kw):
        raise RuntimeError("rate limited: secret-provider-detail")

    monkeypatch.setattr(answers, "call_llm", _llm)
    res = client.post("/api/v1/answers/transcript", json=_payload())
    assert res.status_code == 503
    assert "secret-provider-detail" not in res.text
