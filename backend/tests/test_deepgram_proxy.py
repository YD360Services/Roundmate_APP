"""
The web app streams audio/webm;codecs=opus through /ws/audio/{id}. Commit 1b0de43 copied the
desktop app's raw-PCM params (encoding=linear16&sample_rate=16000) into the proxy URL, so Deepgram
decoded WebM as noise and no transcript came back; it also dropped utterance_end_ms/vad_events,
which auto-answer relies on. And with no KeepAlive, any ~10s silent gap ended the stream (NET-0001).
"""
import asyncio
import json
import urllib.parse

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.websockets as ws_mod
from app.services.deepgram_service import DeepgramService, parse_raw_audio_format


def _params(url):
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


def test_proxy_url_lets_deepgram_detect_webm_container():
    p = _params(DeepgramService.get_websocket_url("en"))
    for raw_pcm_param in ("encoding", "sample_rate", "channels"):
        assert raw_pcm_param not in p, f"{raw_pcm_param} forces raw PCM; the web app sends WebM/Opus"
    assert p["utterance_end_ms"] and p["vad_events"] == "true" and p["interim_results"] == "true"
    assert p["model"] == "nova-3" and p["language"] == "en"


def test_proxy_url_languages():
    assert _params(DeepgramService.get_websocket_url("hi-IN"))["language"] == "hi"
    multi = _params(DeepgramService.get_websocket_url("multi"))
    assert multi["language"] == "multi" and "detect_language" not in multi


def test_proxy_url_raw_pcm_for_desktop():
    fmt = parse_raw_audio_format("linear16", "16000")
    assert fmt == {"encoding": "linear16", "sample_rate": 16000}
    p = _params(DeepgramService.get_websocket_url("en", audio_format=fmt))
    assert p["encoding"] == "linear16" and p["sample_rate"] == "16000" and p["channels"] == "1"


def test_raw_audio_format_allow_list():
    # No encoding (the web app) means containerized audio.
    assert parse_raw_audio_format(None, None) is None
    assert parse_raw_audio_format("", "16000") is None
    # Anything outside the allow-list can't reach the upstream URL.
    assert parse_raw_audio_format("linear16&callback=x", "16000") is None
    assert parse_raw_audio_format("opus", "48000") is None
    assert parse_raw_audio_format("LINEAR16", "abc")["sample_rate"] == 16000
    assert parse_raw_audio_format("linear16", "16000&x=1")["sample_rate"] == 16000
    assert parse_raw_audio_format("linear16", "12345")["sample_rate"] == 16000
    assert parse_raw_audio_format("linear16", "48000")["sample_rate"] == 48000


class _FakeDeepgram:
    def __init__(self):
        self.sent = []
        self.closed = asyncio.Event()

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.closed.wait()
        raise StopAsyncIteration


def test_proxy_forwards_audio_and_closes_deepgram_when_browser_leaves(monkeypatch):
    fake = _FakeDeepgram()

    class _Connect:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return fake

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", _Connect)
    # Transport test: handshake auth is covered in test_phase0_security.py
    async def _allow(_ws, sid):
        return {"user_id": "u-test", "session_id": sid}
    monkeypatch.setattr(ws_mod, "validate_ws_handshake", _allow)
    # Billing is covered in test_entitlements.py; this made-up session has no row to charge.
    from app.core.config import settings
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "off")
    app = FastAPI()
    app.include_router(ws_mod.router)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/test-session?provider=deepgram&language=en") as ws:
            assert ws.receive_json()["message"] == "Listening"
            ws.send_bytes(b"\x1aE\xdf\xa3webm-bytes")
        # Leaving the `with` disconnects the browser; the proxy must end the Deepgram stream
        # (otherwise the keep-alive would hold it open forever).

    assert b"\x1aE\xdf\xa3webm-bytes" in fake.sent
    assert fake.closed.is_set()
    assert any(isinstance(m, str) and json.loads(m).get("type") == "CloseStream" for m in fake.sent)
