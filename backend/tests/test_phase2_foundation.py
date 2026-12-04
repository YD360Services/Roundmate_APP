"""Phase 2 foundation: app factory, structured redacted logs, prod config sources, WS envelope."""
import asyncio
import json
import logging

from app.core import config as config_mod
from app.core.context import current_trace_id
from app.core.logging import JsonLogFormatter
from app.main import create_app


def test_create_app_builds_independent_instances():
    from fastapi.testclient import TestClient
    a, b = create_app(), create_app()
    assert a is not b
    client = TestClient(a)
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 200
    assert "/api/answer/stream" in a.openapi()["paths"]


def test_json_logs_redact_secrets_and_carry_trace_id():
    token = current_trace_id.set("trace-123")
    try:
        rec = logging.LogRecord("roundmate", logging.INFO, __file__, 1,
                                "auth Bearer abc.def.ghi for bob@example.com key sk-ABCDEFGHIJKLMNOP", None, None)
        out = json.loads(JsonLogFormatter().format(rec))
    finally:
        current_trace_id.reset(token)
    assert out["trace_id"] == "trace-123"
    assert "abc.def.ghi" not in out["msg"] and "bob@example.com" not in out["msg"] and "sk-ABCD" not in out["msg"]


def test_production_config_ignores_stray_env_files(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DEEPGRAM_API_KEY=from-file-should-not-load\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("DEEPGRAM_KEY", raising=False)
    prod = config_mod.Settings(ENVIRONMENT="production", _env_file=None)
    assert prod.DEEPGRAM_API_KEY == ""
    local = config_mod.Settings(ENVIRONMENT="local", _env_file=None)
    assert local.DEEPGRAM_API_KEY == "from-file-should-not-load"


def test_ws_events_carry_numeric_protocol_version_and_trace_id():
    import app.api.websockets as ws_mod
    sent = []

    class FakeWS:
        async def send_text(self, text):
            sent.append(json.loads(text))

        async def send_json(self, data):
            sent.append(data)

    async def run():
        await ws_mod.send_ws_event("sess-1", {"event": "status"}, client_ws=FakeWS())

    asyncio.run(run())
    assert sent, "event was not sent"
    evt = sent[-1]
    assert evt["protocol_version"] == 1 and evt["trace_id"]
    source = open(ws_mod.__file__, encoding="utf-8").read()
    assert '"protocol_version": "' not in source  # always the integer the clients expect
