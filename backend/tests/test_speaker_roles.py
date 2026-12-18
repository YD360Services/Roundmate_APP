"""Issue #69: mic = "you", speaker audio = interviewers, separated by voice (Interviewer, Interviewer 2, ...);
the stored transcript carries the same speaker; the candidate's speech never feeds question detection."""
import asyncio
import json
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.websockets as ws_mod
from app.services.deepgram_service import DeepgramService, normalize_speechmatics_event
from app.services.speaker_roles import SpeakerLabeler, display_label, majority_speaker, socket_role


@pytest.fixture(autouse=True)
def _no_billing(monkeypatch):
    """These socket tests use made-up sessions with no row to charge; billing is covered in test_entitlements.py."""
    from app.core.config import settings
    monkeypatch.setattr(settings, "ENTITLEMENT_MODE", "off")


def test_socket_role_from_channel_and_role():
    assert socket_role("mic", None) == "you"
    assert socket_role("mic", "interviewer") == "interviewer"   # interviewer in the same room, on the mic
    assert socket_role("system", None) == "interviewer"
    assert socket_role("desktop", None) == "interviewer"
    assert socket_role(None, "you") == "you"


def test_labels_in_order_of_first_voice_and_interims_never_allocate():
    lab = SpeakerLabeler()
    assert lab.label("c1", 0, final=True) == "interviewer"
    assert lab.label("c1", 1, final=False) == "interviewer"      # interim guess: no phantom label
    assert lab.label("c1", 1, final=True) == "interviewer_2"
    assert lab.label("c1", 0, final=True) == "interviewer"
    assert lab.label("c1", 2, final=True) == "interviewer_3"
    assert lab.label("c1", None, final=True) == "interviewer_3"  # no diarization info: last speaker
    # ASR reconnect: numbering restarts; the new connection's first voice reuses the first label
    assert lab.label("c2", 5, final=True) == "interviewer"
    assert lab.label("c2", 7, final=True) == "interviewer_2"
    assert [display_label(x) for x in ("you", "interviewer", "interviewer_2")] == ["You", "Interviewer", "Interviewer 2"]


def test_majority_speaker():
    assert majority_speaker([0, 1, 1, None]) == 1
    assert majority_speaker([None]) is None


def test_deepgram_words_and_diarize_url():
    ev = DeepgramService.normalize_event({"is_final": True, "channel": {"alternatives": [{
        "transcript": "tell me about kafka", "confidence": 0.9,
        "words": [{"word": "tell", "speaker": 1}, {"word": "me", "speaker": 1}, {"word": "about", "speaker": 0},
                  {"word": "kafka", "speaker": 1}]}]}})
    assert ev.speaker_index == 1
    q = urllib.parse.parse_qs(urllib.parse.urlparse(DeepgramService.get_websocket_url("en", diarize=True)).query)
    assert q["diarize"] == ["true"]
    assert "diarize" not in DeepgramService.get_websocket_url("en")


def test_speechmatics_speaker_labels():
    ev = normalize_speechmatics_event({"message": "AddTranscript", "metadata": {"transcript": "hi there"},
                                       "results": [{"alternatives": [{"content": "hi", "speaker": "S2"}]},
                                                   {"alternatives": [{"content": "there", "speaker": "S2"}]}]})
    assert ev.speaker_index == 1


def _dg_final(text, speaker, speech_final=True):
    return json.dumps({"type": "Results", "is_final": True, "speech_final": speech_final, "channel": {
        "alternatives": [{"transcript": text, "confidence": 0.95,
                          "words": [{"word": w, "speaker": speaker} for w in text.split()]}]}})


class _ScriptedDG:
    """Deepgram stand-in: after the first audio chunk, plays back a script of results, then waits."""

    def __init__(self, script):
        self.script, self.sent = list(script), []
        self.q: asyncio.Queue = asyncio.Queue()
        self.closed = asyncio.Event()

    async def send(self, data):
        self.sent.append(data)
        if isinstance(data, (bytes, bytearray)) and self.script:
            for m in self.script:
                await self.q.put(m)
            self.script = []

    async def close(self):
        self.closed.set()
        await self.q.put(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        m = await self.q.get()
        if m is None:
            raise StopAsyncIteration
        return m


@pytest.fixture
def harness(monkeypatch):
    urls, rows, pipeline = [], [], []

    def make(script):
        fake = _ScriptedDG(script)

        class _Connect:
            def __init__(self, url, *a, **kw):
                urls.append(url)

            async def __aenter__(self):
                return fake

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(ws_mod.websockets, "connect", _Connect)
        return fake

    async def _allow(_ws, sid):
        return {"user_id": "u-test", "session_id": sid}

    async def _capture_row(row):
        rows.append(row)

    async def _no_pipeline(session_id, text, *a, **k):
        pipeline.append(text)

    async def _owner(*a, **k):
        return True

    monkeypatch.setattr(ws_mod, "validate_ws_handshake", _allow)
    monkeypatch.setattr(ws_mod, "run_background_pipeline", _no_pipeline)
    monkeypatch.setattr(ws_mod, "_still_owner", _owner)
    import app.core.reliability as rel
    monkeypatch.setattr(rel, "write_segment", _capture_row)
    app = FastAPI()
    app.include_router(ws_mod.router)
    return make, urls, rows, pipeline, app


def _collect_transcripts(ws, n):
    out = []
    while len(out) < n:
        m = ws.receive_json()
        if m.get("type") == "transcript":
            out.append(m)
    return out


def test_speaker_socket_labels_each_interviewer_and_stores_it(harness):
    make, urls, rows, pipeline, app = harness
    make([_dg_final("hello and welcome", 0), _dg_final("tell me about your kafka project", 1),
          _dg_final("and how did you scale it", 0)])
    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/s-int?provider=deepgram&channel=system") as ws:
            assert ws.receive_json()["message"] == "Listening"
            ws.send_bytes(b"\x00\x01")
            got = _collect_transcripts(ws, 3)
    assert [(m["speaker"], m["speaker_label"]) for m in got] == [
        ("interviewer", "Interviewer"), ("interviewer_2", "Interviewer 2"), ("interviewer", "Interviewer")]
    assert "diarize=true" in urls[0]
    for _ in range(50):
        if len(rows) >= 3:
            break
        asyncio.run(asyncio.sleep(0.02))
    assert sorted(r["speaker"] for r in rows) == ["interviewer", "interviewer", "interviewer_2"]
    assert len(pipeline) == 3  # interviewer speech feeds question detection


def test_mic_socket_is_you_stored_as_you_and_never_a_question(harness):
    make, urls, rows, pipeline, app = harness
    make([_dg_final("what is the difference between kafka and rabbitmq?", 0)])
    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/s-mic?provider=deepgram&channel=mic") as ws:
            assert ws.receive_json()["message"] == "Listening"
            ws.send_bytes(b"\x00\x01")
            got = _collect_transcripts(ws, 1)
    assert got[0]["speaker"] == "you" and got[0]["speaker_label"] == "You"
    assert "diarize" not in urls[0]
    for _ in range(50):
        if rows:
            break
        asyncio.run(asyncio.sleep(0.02))
    assert [r["speaker"] for r in rows] == ["you"]
    assert pipeline == []  # the candidate's own question-shaped words don't trigger an answer


def test_desktop_mixed_stream_is_not_diarized(harness):
    make, urls, rows, pipeline, app = harness
    make([_dg_final("hello", 0)])
    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/s-desk?provider=deepgram&channel=desktop") as ws:
            ws.receive_json()
            ws.send_bytes(b"\x00\x01")
            got = _collect_transcripts(ws, 1)
    assert "diarize" not in urls[0] and got[0]["speaker"] == "interviewer"


def test_detach_queue_hands_over_to_the_other_socket():
    sid = "s-detach"
    a, b = object(), object()
    ws_mod._session_queue_stack[sid] = [a, b]
    ws_mod._outbound_queues[sid] = b
    ws_mod._detach_outbound_queue(sid, b)  # newest (mic) closes: speaker socket carries events again
    assert ws_mod._outbound_queues[sid] is a
    ws_mod._detach_outbound_queue(sid, a)
    assert sid not in ws_mod._outbound_queues and sid not in ws_mod._session_queue_stack


def test_closing_the_mic_socket_keeps_the_speaker_socket_registered(harness):
    make, urls, rows, pipeline, app = harness
    make([])
    sid = "s-two"
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/audio/{sid}?provider=deepgram&channel=system") as spk:
            assert spk.receive_json()["message"] == "Listening"
            with client.websocket_connect(f"/ws/audio/{sid}?provider=deepgram&channel=mic") as mic:
                assert mic.receive_json()["message"] == "Listening"
                assert len(ws_mod._session_queue_stack[sid]) == 2
            for _ in range(100):  # the server notices the mic close asynchronously
                if len(ws_mod._session_queue_stack.get(sid, [])) == 1:
                    break
                asyncio.run(asyncio.sleep(0.02))
            stack = ws_mod._session_queue_stack.get(sid, [])
            assert len(stack) == 1 and ws_mod._outbound_queues.get(sid) is stack[0]
    for _ in range(100):
        if sid not in ws_mod._outbound_queues:
            break
        asyncio.run(asyncio.sleep(0.02))
    assert sid not in ws_mod._outbound_queues


def test_mic_transcripts_go_back_on_the_mic_socket_not_the_newer_speaker_socket(harness, monkeypatch):
    """Two sockets on one session (web app: mic opened first, then speaker). The mic's own transcripts must come
    back on the mic socket; they used to go out on the newest socket (the speaker), where the web app labels
    everything "Interviewer"."""
    make, urls, rows, pipeline, app = harness
    mic_dg, spk_dg = _ScriptedDG([_dg_final("i would use a token bucket", 0)]), _ScriptedDG([])
    fakes = [mic_dg, spk_dg]

    class _Connect:
        def __init__(self, url, *a, **kw):
            urls.append(url)
            self.fake = fakes.pop(0)

        async def __aenter__(self):
            return self.fake

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", _Connect)
    sid = "s-route"
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/audio/{sid}?provider=deepgram&channel=mic&role=you") as mic:
            assert mic.receive_json()["message"] == "Listening"
            with client.websocket_connect(f"/ws/audio/{sid}?provider=deepgram&channel=system") as spk:
                assert spk.receive_json()["message"] == "Listening"
                assert ws_mod._outbound_queues[sid] is ws_mod._session_queue_stack[sid][-1]  # speaker is newest
                mic.send_bytes(b"\x00\x01")
                got = _collect_transcripts(mic, 1)
    assert got[0]["speaker"] == "you" and got[0]["speaker_label"] == "You"
    assert not ws_mod._socket_queues or all(q not in ws_mod._session_queue_stack.get(sid, []) for q in ws_mod._socket_queues.values())


def test_session_wide_send_still_uses_the_newest_socket():
    sid = "s-wide"
    sent = []

    class _Q:
        def put_nowait(self, p):
            sent.append(p)

    q = _Q()
    ws_mod._outbound_queues[sid] = q
    try:
        asyncio.run(ws_mod.send_ws_event(sid, {"type": "status", "message": "x"}))
        asyncio.run(ws_mod.send_ws_event(sid, {"type": "status", "message": "y"}, client_ws=object()))  # unknown socket
    finally:
        ws_mod._outbound_queues.pop(sid, None)
    assert [p["message"] for p in sent] == ["x", "y"]
