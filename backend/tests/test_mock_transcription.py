"""Mock-interview mic transcription over Speechmatics: ticket-gated, transcripts only, one socket per user,
a live-session ticket can't open it, provider failures are reported (no fake text)."""
import asyncio
import json
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import mock_transcription as mt
from app.cache.redis import ValkeySessionCoordinator
from app.core.deps import get_current_user

USER = types.SimpleNamespace(id="11111111-1111-1111-1111-111111111111")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(mt.settings, "SPEECHMATICS_API_KEY", "test-key-not-real", raising=False)
    monkeypatch.setattr(mt.settings, "MOCK_ASR_MAX_SECONDS", 30, raising=False)
    app = FastAPI()
    app.include_router(mt.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    with TestClient(app) as c:
        yield c


class FakeSM:
    """Speechmatics stand-in: answers each audio chunk with a partial, then a final on EndOfStream."""

    def __init__(self, fail_with_error=False):
        self.sent = []
        self.fail = fail_with_error
        self._q: asyncio.Queue = asyncio.Queue()

    async def send(self, data):
        self.sent.append(data)
        if isinstance(data, (bytes, bytearray)):
            if self.fail:
                await self._q.put(json.dumps({"message": "Error", "type": "quota_exceeded", "reason": "x"}))
            else:
                await self._q.put(json.dumps({"message": "AddPartialTranscript", "metadata": {"transcript": "I built"}}))
        elif json.loads(data).get("message") == "EndOfStream":
            await self._q.put(json.dumps({"message": "AddTranscript",
                                          "metadata": {"transcript": "I built a Kafka pipeline.", "start_time": 0,
                                                       "end_time": 1}}))
            await self._q.put(json.dumps({"message": "EndOfTranscript"}))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._q.get()

    async def close(self):
        pass


def _frame(seq: int) -> bytes:
    from app.services.audio_validator import build_frame
    return build_frame(seq, 1000.0 + seq * 250, b"\x00\x00" * 4000)  # 250 ms of 16 kHz silence


def _patch_sm(monkeypatch, fake):
    import websockets

    async def connect(url, **kw):
        assert kw["additional_headers"]["Authorization"] == "Bearer test-key-not-real"
        return fake
    monkeypatch.setattr(websockets, "connect", connect)


def test_ticket_needs_speechmatics_configured(client, monkeypatch):
    assert client.post("/api/v1/mock-interview/asr-ticket").json()["expires_in"] == 60
    monkeypatch.setattr(mt.settings, "SPEECHMATICS_API_KEY", "", raising=False)
    assert client.post("/api/v1/mock-interview/asr-ticket").status_code == 503


def test_socket_refused_without_ticket_or_with_a_live_session_ticket(client):
    with client.websocket_connect("/ws/mock/transcribe") as ws:
        msg = ws.receive_json()
        assert msg["code"] == "WS_REJECTED" and msg["close_code"] == 4401
    live = asyncio.run(ValkeySessionCoordinator.issue_ws_ticket("22222222-2222-2222-2222-222222222222", USER.id))
    with client.websocket_connect(f"/ws/mock/transcribe?ticket={live}") as ws:
        assert ws.receive_json()["close_code"] == 4401


def test_transcripts_flow_and_nothing_else(client, monkeypatch):
    fake = FakeSM()
    _patch_sm(monkeypatch, fake)
    ticket = client.post("/api/v1/mock-interview/asr-ticket").json()["ticket"]
    url = f"/ws/mock/transcribe?ticket={ticket}&language=en&encoding=linear16&sample_rate=16000&framing=rm1"
    with client.websocket_connect(url) as ws:
        assert ws.receive_json() == {"type": "status", "message": "Listening"}
        ws.send_bytes(_frame(0))
        part = ws.receive_json()
        assert part["event"] == "transcript.partial" and part["text"] == "I built" and not part["is_final"]
        ws.send_text(json.dumps({"event": "session.end"}))
        final = ws.receive_json()
        assert final["event"] == "transcript.final" and final["text"] == "I built a Kafka pipeline."
    start = json.loads(fake.sent[0])
    assert start["message"] == "StartRecognition"
    assert start["audio_format"] == {"type": "raw", "encoding": "pcm_s16le", "sample_rate": 16000}
    assert isinstance(fake.sent[1], bytes) and len(fake.sent[1]) == 8000  # rm1 header stripped
    # the ticket was single use
    with client.websocket_connect(f"/ws/mock/transcribe?ticket={ticket}") as ws:
        assert ws.receive_json()["close_code"] == 4401


def test_one_mock_socket_per_user(client, monkeypatch):
    _patch_sm(monkeypatch, FakeSM())
    t1 = client.post("/api/v1/mock-interview/asr-ticket").json()["ticket"]
    t2 = client.post("/api/v1/mock-interview/asr-ticket").json()["ticket"]
    with client.websocket_connect(f"/ws/mock/transcribe?ticket={t1}") as ws1:
        assert ws1.receive_json()["message"] == "Listening"
        with client.websocket_connect(f"/ws/mock/transcribe?ticket={t2}") as ws2:
            assert ws2.receive_json()["close_code"] == 4429
        ws1.send_text(json.dumps({"event": "session.end"}))


def test_provider_error_is_reported_not_papered_over(client, monkeypatch):
    _patch_sm(monkeypatch, FakeSM(fail_with_error=True))
    ticket = client.post("/api/v1/mock-interview/asr-ticket").json()["ticket"]
    with client.websocket_connect(f"/ws/mock/transcribe?ticket={ticket}&encoding=linear16&sample_rate=16000&framing=rm1") as ws:
        ws.receive_json()
        ws.send_bytes(_frame(0))
        err = ws.receive_json()
        assert err["code"] == "ASR_UNAVAILABLE" and err["retryable"] is True
