"""POST /api/tts/speak must never pass the voice provider's status code through.

A provider 401/403 (an expired or rejected Deepgram key) used to reach the browser as a 401, which the web app reads as
"your sign-in is no longer valid" and answers with a "Session active on another device" prompt in the middle of a
mock interview. Any provider failure is now a 502. No real provider is called.
"""
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import mock_interviews
from app.core.config import settings
from app.core.deps import get_current_user


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "DEEPGRAM_API_KEY", "test-key-not-real")
    app = FastAPI()
    app.include_router(mock_interviews.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: object()
    return TestClient(app)


def _provider_returns(monkeypatch, status_code):
    real = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(status_code, content=b"audio"))
        return real(*args, **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)


@pytest.mark.parametrize("provider_status", [401, 403, 429, 500])
def test_provider_failure_is_a_502_never_a_401(client, monkeypatch, provider_status):
    _provider_returns(monkeypatch, provider_status)
    r = client.post("/api/tts/speak", json={"text": "Tell me about yourself."})
    assert r.status_code == 502


def test_provider_success_returns_audio(client, monkeypatch):
    _provider_returns(monkeypatch, 200)
    r = client.post("/api/tts/speak", json={"text": "Tell me about yourself."})
    assert r.status_code == 200 and r.content == b"audio"
