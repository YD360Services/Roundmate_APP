"""Fixes for the last audit findings: Speechmatics honours pause/resume/end, deleting chunks also deletes
their cached evidence right away, and there is no JWT secret in source code to forge tokens with."""
import ast
import asyncio
import inspect
import uuid

from app.api import websockets as ws
from app.cache.keys import K
from app.cache.redis import redis_cache
from app.core import config as config_mod


# ── Speechmatics pause / resume / end ──────────────────────────────────────────────────────────────
class FakeSocket:
    def __init__(self):
        self.closed = None

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


def _lifecycle_env(monkeypatch, status_after):
    sent = []

    async def fake_apply(session_id, user_id, target):
        return {"ok": True, "status": status_after.get(target, target), "message": ""}

    async def fake_send(session_id, payload, client_ws=None):
        sent.append(payload)
    monkeypatch.setattr(ws, "apply_ws_lifecycle", fake_apply)
    monkeypatch.setattr(ws, "send_ws_event", fake_send)
    return sent


def test_lifecycle_helper_pauses_resumes_and_ends(monkeypatch):
    sent = _lifecycle_env(monkeypatch, {})
    sock, state = FakeSocket(), {"paused": False}

    async def run():
        assert await ws.handle_ws_lifecycle_event(sock, "s1", {"user_id": "u"}, "session.pause", state) is False
        assert state["paused"] is True
        assert await ws.handle_ws_lifecycle_event(sock, "s1", {"user_id": "u"}, "session.resume", state) is False
        assert state["paused"] is False
        assert await ws.handle_ws_lifecycle_event(sock, "s1", {"user_id": "u"}, "session.end", state) is True
    asyncio.run(run())
    assert [p["event"] for p in sent] == ["ack", "ack", "ack"]
    assert sock.closed == (1000, "Session ended")


def test_refused_transition_is_an_error_and_changes_nothing(monkeypatch):
    sent = []

    async def refuse(session_id, user_id, target):
        return {"ok": False, "status": "ended", "message": "Session already ended"}

    async def fake_send(session_id, payload, client_ws=None):
        sent.append(payload)
    monkeypatch.setattr(ws, "apply_ws_lifecycle", refuse)
    monkeypatch.setattr(ws, "send_ws_event", fake_send)
    state = {"paused": False}
    assert asyncio.run(ws.handle_ws_lifecycle_event(FakeSocket(), "s1", {}, "session.pause", state)) is False
    assert state["paused"] is False and sent[0]["code"] == "INVALID_TRANSITION"


def _inner_function(name):
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(ws._run_websocket_proxy_inner)))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return ast.unparse(node)
    raise AssertionError(name)


def test_speechmatics_loop_gates_audio_on_pause_and_handles_lifecycle():
    # Both providers share live_state and the same helper (the Deepgram loop always did this).
    for loop in ("browser_to_speechmatics", "browser_to_deepgram"):
        body = _inner_function(loop)
        assert "live_state['paused']" in body, loop
        assert "handle_ws_lifecycle_event" in body, loop
        # accept() runs validate_frame plus the LLD #17 rm1 header checks (sequence, capture timestamp).
        assert "audio_validator.accept(" in body, loop


# ── Evidence is deleted, not just made unreadable ──────────────────────────────────────────────────
def _put(tenant, fp="fp"):
    return redis_cache.set_versioned_evidence(tenant, fp, ["chunk"], "v", "ctx")


def _has(tenant, fp="fp"):
    return redis_cache._local_cache.get(K.evidence(tenant, fp)) is not None


def test_bumping_a_tenant_deletes_only_that_tenants_evidence():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())

    async def run():
        await _put(a)
        await _put(a, "fp2")
        await _put(b)
        await redis_cache.bump_corpus_version(a)
    asyncio.run(run())
    assert not _has(a) and not _has(a, "fp2") and _has(b)


def test_global_and_public_bumps_delete_everyones_evidence():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    asyncio.run(_put(a))
    asyncio.run(_put(b))
    asyncio.run(redis_cache.bump_corpus_version(None))
    assert not _has(a) and not _has(b)
    asyncio.run(_put(a))
    asyncio.run(redis_cache.bump_corpus_version("public"))
    assert not _has(a)


def test_tenant_ids_cannot_act_as_wildcards():
    victim = str(uuid.uuid4())
    asyncio.run(_put(victim))
    asyncio.run(redis_cache.purge_evidence("*"))
    asyncio.run(redis_cache.purge_evidence(victim[:8] + "*"))
    assert _has(victim)
    from app.cache.redis import _glob_escape
    assert _glob_escape("a*b?[c]") == "a\\*b\\?\\[c\\]"


# ── No JWT secret in source ────────────────────────────────────────────────────────────────────────
def _fresh_settings(monkeypatch, **values):
    for k in ("JWT_SECRET", "SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: False)  # no .env files
    return config_mod.Settings(_env_file=None, **values)


def test_local_fallback_secret_is_random_per_process(monkeypatch):
    s1 = _fresh_settings(monkeypatch, ENVIRONMENT="local")
    s2 = _fresh_settings(monkeypatch, ENVIRONMENT="local")
    assert len(s1.JWT_SECRET) >= 32 and s1.JWT_SECRET != s2.JWT_SECRET
    assert "roundmate" not in s1.JWT_SECRET
    assert 'self.JWT_SECRET = "' not in inspect.getsource(config_mod)  # never assigned a literal


def test_production_never_gets_a_fallback_and_rejects_weak_secrets(monkeypatch):
    prod = _fresh_settings(monkeypatch, ENVIRONMENT="production")
    assert prod.JWT_SECRET == ""
    assert any("JWT_SECRET" in e for e in prod.validate_critical_config())
    for weak in ("roundmate-local-dev-secret-do-not-use-in-prod", "short"):
        prod.JWT_SECRET = weak
        assert any("JWT_SECRET" in e for e in prod.validate_critical_config()), weak
    prod.JWT_SECRET = "x" * 48
    assert not any("JWT_SECRET" in e for e in prod.validate_critical_config())


def test_only_fatal_problems_stop_startup(monkeypatch):
    import pytest
    prod = _fresh_settings(monkeypatch, ENVIRONMENT="production", DATABASE_URL="postgresql+asyncpg://x/y")
    prod.INITIAL_ADMIN_EMAILS = ""
    prod.JWT_SECRET = "short-but-set"
    problems = prod.validate_critical_config(fail_fast=True)  # advisory only: must not raise
    assert any("shorter than 32" in p for p in problems) and any("INITIAL_ADMIN_EMAILS" in p for p in problems)
    prod.JWT_SECRET = "roundmate-local-dev-secret-do-not-use-in-prod"
    with pytest.raises(RuntimeError):
        prod.validate_critical_config(fail_fast=True)
