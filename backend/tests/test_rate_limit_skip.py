"""Answer latency: a rate-limited model is recorded as such (429), backs off longer each time it repeats,
and is skipped while another attempt in the plan is healthy, so answers stop paying for it every time."""
import asyncio
import time

import pytest

import app.services.llm_adapter as llm_adapter
from app.core.model_registry import ModelRegistry
from app.services import ai_service
from app.services.prompt_builder import LIVE_SPEECH_GUIDANCE, OUTPUT_CONTRACT


class _RateLimitError(Exception):
    status_code = 429


@pytest.fixture
def registry(monkeypatch):
    reg = ModelRegistry()
    import app.core.model_registry as mr
    monkeypatch.setattr(mr, "model_registry", reg)
    return reg


def test_repeated_429s_back_off_longer_and_success_resets(registry):
    for expected in (30, 60, 120):
        registry.record_failure("openai", "m", error_code=429)
        left = registry._model_cooldowns["openai:m"] - time.time()
        assert expected - 2 < left <= expected
    registry.record_success("openai", "m")
    registry.record_failure("openai", "m", error_code=429)
    assert registry._model_cooldowns["openai:m"] - time.time() <= 30


def test_quota_exhausted_cools_the_whole_provider(registry):
    registry.record_failure("openai", "m", error_code=429, quota_exhausted=True)
    assert not registry.is_model_healthy("openai", "another-model")


def _fake_adapters(monkeypatch, behaviour, calls):
    class _Adapter:
        def __init__(self, provider):
            self.provider = provider

        def is_configured(self):
            return True

        async def stream(self, req):
            calls.append(req.model_id)
            if behaviour.get(req.model_id) == "429":
                raise _RateLimitError("rate limited")
            yield f"answer from {req.model_id}"

    monkeypatch.setattr(llm_adapter, "get_llm_adapter", lambda p: _Adapter(p))


def _collect(model):
    async def run():
        return [c async for c in ai_service.stream_llm("q", "sys", model=model)]
    return asyncio.run(run())


def test_rate_limited_model_is_recorded_then_skipped(registry, monkeypatch):
    calls: list = []
    _fake_adapters(monkeypatch, {"gpt-6.1-terra": "429"}, calls)
    assert _collect("gpt-6.1-terra") == ["answer from gpt-4o-mini"]
    assert calls == ["gpt-6.1-terra", "gpt-4o-mini"]
    assert not registry.is_model_healthy("openai", "gpt-6.1-terra")  # the 429 was recorded

    calls.clear()
    assert _collect("gpt-6.1-terra") == ["answer from gpt-4o-mini"]
    assert calls == ["gpt-4o-mini"]  # second answer skips the cooling model: no wasted round trip


def test_everything_cooling_still_tries(registry, monkeypatch):
    calls: list = []
    _fake_adapters(monkeypatch, {}, calls)
    registry.record_failure("openai", "gpt-6.1-terra", error_code=429)
    registry.record_failure("openai", "gpt-4o-mini", error_code=429)
    assert _collect("gpt-6.1-terra") == ["answer from gpt-6.1-terra"]


def test_speech_guidance_keeps_the_interviewers_words():
    assert '"models" stays models' in LIVE_SPEECH_GUIDANCE
    assert "most plausibly meant" not in LIVE_SPEECH_GUIDANCE
    assert "interviewer's own words" in OUTPUT_CONTRACT["text_headline"]
