"""Provider SDKs load at startup only when their key is configured (memory profile 2026-12-11: anthropic ~40 MB,
google.genai ~20 MB). With a key set they still load at startup, so the first answer pays no ~3 s import.
No real provider is called."""
import os
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_PROBE = """
import sys
from app.core.config import settings
for k in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
    setattr(settings, k, sys.argv[1])
import app.main
print("anthropic" in sys.modules, "google.genai" in sys.modules)
"""


def _probe(key_value: str):
    env = dict(os.environ, DATABASE_URL="sqlite+aiosqlite:///:memory:", PYTHONPATH=BACKEND)
    out = subprocess.run([sys.executable, "-c", _PROBE, key_value], cwd=BACKEND, env=env,
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout.strip().splitlines()[-1]


def test_sdks_are_not_imported_without_keys():
    assert _probe("") == "False False"


def test_sdks_are_imported_at_startup_when_keys_are_set():
    assert _probe("test-not-a-real-key") == "True True"


@pytest.fixture
def ai(monkeypatch):
    from app.services import ai_service
    monkeypatch.setattr(ai_service, "anthropic_client", None)
    monkeypatch.setattr(ai_service, "genai_client", None)
    monkeypatch.setattr(ai_service, "_gemini_disabled", False, raising=False)
    return ai_service


def test_anthropic_client_loads_the_sdk_on_first_use(ai, monkeypatch):
    made = {}

    class FakeAsyncAnthropic:
        def __init__(self, **kw):
            made.update(kw)

    monkeypatch.setattr(ai, "anthropic_sdk", None)
    monkeypatch.setattr(ai, "_load_anthropic", lambda: setattr(ai, "anthropic_sdk", NS(AsyncAnthropic=FakeAsyncAnthropic))
                        or ai.anthropic_sdk)
    monkeypatch.setattr(ai.settings, "ANTHROPIC_API_KEY", "test-not-a-real-key")
    client = ai.get_anthropic_client()
    assert isinstance(client, FakeAsyncAnthropic) and made["api_key"] == "test-not-a-real-key"


def test_anthropic_missing_sdk_returns_no_client(ai, monkeypatch):
    monkeypatch.setattr(ai, "anthropic_sdk", None)
    monkeypatch.setattr(ai, "_load_anthropic", lambda: None)
    monkeypatch.setattr(ai.settings, "ANTHROPIC_API_KEY", "test-not-a-real-key")
    assert ai.get_anthropic_client() is None


def test_gemini_client_loads_the_sdk_on_first_use(ai, monkeypatch):
    class FakeClient:
        def __init__(self, **kw):
            self.kw = kw

    fake_types = NS(HttpOptions=lambda timeout: ("opts", timeout))

    def load():
        ai.genai, ai.types = NS(Client=FakeClient), fake_types
        return ai.genai

    monkeypatch.setattr(ai, "genai", None)
    monkeypatch.setattr(ai, "types", None)
    monkeypatch.setattr(ai, "_load_genai", load)
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "test-not-a-real-key")
    client = ai.get_gemini_client()
    assert isinstance(client, FakeClient) and client.kw["api_key"] == "test-not-a-real-key"


def test_real_loaders_import_the_sdks():
    from app.services import ai_service
    assert ai_service._load_genai() is not None and ai_service.types is not None
    assert ai_service._load_anthropic() is not None
