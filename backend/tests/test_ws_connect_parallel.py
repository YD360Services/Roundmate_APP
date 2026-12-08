"""Mic start speed: the audio socket's independent connect lookups run together, not one after another,
and a rejected connect still charges nothing."""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.api.websockets as ws_mod
from app.services import entitlements as ent
from app.services import plan_limits as pl

DELAY = 0.3


@pytest.fixture
def setup(monkeypatch):
    starts: dict = {}
    charged: list = []

    def slow(name, result=None):
        async def _f(*a, **k):
            starts[name] = time.monotonic()
            import asyncio
            await asyncio.sleep(DELAY)
            return result
        return _f

    async def _allow(_ws, sid):
        return {"user_id": "u-par", "session_id": sid}

    async def _charge(self):
        charged.append(self.session_id)
        return True

    monkeypatch.setattr(ws_mod, "validate_ws_handshake", _allow)
    monkeypatch.setattr(ent, "mode", lambda: "shadow")
    monkeypatch.setattr(ws_mod.LiveSessionMeter, "load", slow("meter", 0))
    monkeypatch.setattr(ws_mod.LiveSessionMeter, "_charge_next", _charge)
    monkeypatch.setattr(pl, "limits_for_user", slow("limits", pl.PlanLimits("p")))
    monkeypatch.setattr(pl, "audio_seconds_used", slow("audio", 0))
    monkeypatch.setattr(ws_mod, "_restore_session_sequence", slow("restore"))
    monkeypatch.setattr(ws_mod, "resume_from_drain_checkpoint", slow("resume"))
    monkeypatch.setattr(ws_mod, "_session_is_software", slow("software", False))
    monkeypatch.setattr(ws_mod, "_session_status", slow("status", "active"))

    class _NoDG:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise OSError("no deepgram in tests")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", _NoDG)
    app = FastAPI()
    app.include_router(ws_mod.router)
    return app, starts, charged


def _spread(starts, names):
    ts = [starts[n] for n in names]
    return max(ts) - min(ts)


def test_connect_lookups_run_together(setup):
    app, starts, charged = setup
    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/s-par?provider=deepgram&channel=mic&role=you") as ws:
            ws.receive_json()  # first event comes after the post-accept setup
    pre = ["limits", "audio", "meter"]
    post = ["restore", "resume", "software", "status"]
    assert all(n in starts for n in pre + post)
    # Run one after another, each would start DELAY after the previous one.
    assert _spread(starts, pre) < DELAY / 2
    assert _spread(starts, post) < DELAY / 2
    assert charged == ["s-par"]  # block 0 still charged once at connect


def test_daily_audio_reject_charges_nothing(setup, monkeypatch):
    app, starts, charged = setup

    async def _capped(*a, **k):
        return pl.PlanLimits("p", daily_audio_minutes=1)

    async def _used_up(*a, **k):
        return 120

    monkeypatch.setattr(pl, "limits_for_user", _capped)
    monkeypatch.setattr(pl, "audio_seconds_used", _used_up)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/audio/s-cap?provider=deepgram&channel=mic") as ws:
            ev = ws.receive_json()  # reject_ws sends the refusal as an error event, then closes
            assert ev.get("close_code") == 4430
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    assert charged == []
    assert "restore" not in starts  # never accepted
