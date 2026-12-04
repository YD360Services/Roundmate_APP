"""Phase 4 routing: health-aware chain, pre-token cross-provider failover, no post-token splice."""
import asyncio

import pytest

from app.core.model_registry import model_registry
from app.services import ai_service
from app.services.ai_service import LLMStreamInterruptedError, LLMUnavailableError


@pytest.fixture(autouse=True)
def _reset_breakers():
    model_registry._provider_cooldowns.clear()
    model_registry._model_cooldowns.clear()
    model_registry._provider_failures.clear()
    model_registry._model_failures.clear()
    yield
    model_registry._provider_cooldowns.clear()
    model_registry._provider_failures.clear()


def _keys(monkeypatch):
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setattr(ai_service.settings, k, "test-not-real")
    monkeypatch.setattr(ai_service.settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(ai_service.settings, "XAI_API_KEY", "")


def test_provider_with_open_circuit_moves_to_back_of_chain(monkeypatch):
    _keys(monkeypatch)
    for _ in range(3):
        model_registry.record_failure("openai", "gpt-4o-mini", error_code=503)
    chain = ai_service.failover_model_chain("gpt-4o-mini", "interview")
    assert ai_service.provider_of(chain[0]) != "openai"
    assert ai_service.provider_of(chain[-1]) == "openai"


def _fake_stream_factory(behaviour):
    def fake_stream_llm(prompt, system_prompt, model=None, response_json=False):
        async def gen():
            action = behaviour[model]
            if action == "down":
                raise LLMUnavailableError("down")
            for i, tok in enumerate(["a", "b", "c"]):
                if action == "break_after_1" and i == 1:
                    raise LLMStreamInterruptedError("broke")
                yield f"{model}:{tok}"
        return gen()
    return fake_stream_llm


def _collect(gen):
    async def run():
        return [c async for c in gen]
    return asyncio.run(run())


def test_failover_before_first_token_uses_next_provider(monkeypatch):
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda m, s="": ["m1", "m2"])
    monkeypatch.setattr(ai_service, "stream_llm", _fake_stream_factory({"m1": "down", "m2": "ok"}))
    out = _collect(ai_service.stream_llm_with_failover("q", "sys", model="m1"))
    assert out == ["m2:a", "m2:b", "m2:c"]


def test_no_second_model_after_visible_tokens(monkeypatch):
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda m, s="": ["m1", "m2"])
    monkeypatch.setattr(ai_service, "stream_llm", _fake_stream_factory({"m1": "break_after_1", "m2": "ok"}))
    seen = []

    async def run():
        async for c in ai_service.stream_llm_with_failover("q", "sys", model="m1"):
            seen.append(c)

    with pytest.raises(LLMStreamInterruptedError):
        asyncio.run(run())
    assert seen == ["m1:a"]  # m2 never spliced in


def test_all_providers_down_raises_unavailable(monkeypatch):
    monkeypatch.setattr(ai_service, "failover_model_chain", lambda m, s="": ["m1", "m2"])
    monkeypatch.setattr(ai_service, "stream_llm", _fake_stream_factory({"m1": "down", "m2": "down"}))
    with pytest.raises(LLMUnavailableError):
        _collect(ai_service.stream_llm_with_failover("q", "sys", model="m1"))
