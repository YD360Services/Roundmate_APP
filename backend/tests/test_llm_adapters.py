"""LLD #41: every provider goes through one adapter interface; ai_service holds no SDK calls."""
import asyncio
import inspect

import pytest

from app.services import ai_service as ai
from app.services.llm_adapter import (
    AnthropicAdapter,
    BaseLLMAdapter,
    GeminiAdapter,
    LLMProviderError,
    LLMRequest,
    OpenAICompatibleAdapter,
    get_llm_adapter,
)


class _Usage:
    prompt_tokens = 11
    completion_tokens = 7


class _Msg:
    def __init__(self, text):
        self.content = text


class _Choice:
    def __init__(self, text):
        self.message = _Msg(text)
        self.delta = _Msg(text)


class _Resp:
    def __init__(self, text):
        self.choices = [_Choice(text)]
        self.usage = _Usage()


def _openai_client(record, text="ok", fail=None):
    class Completions:
        async def create(self, **kw):
            record.append(kw)
            if fail:
                raise fail
            return _Resp(text)
    return type("C", (), {"chat": type("Chat", (), {"completions": Completions()})()})()


def _no_clients(monkeypatch):
    for getter in ("get_groq_client", "get_openai_client", "get_gemini_client", "get_anthropic_client", "get_xai_client"):
        monkeypatch.setattr(ai, getter, lambda: None)


def test_every_provider_has_an_adapter():
    for name, cls in (("google", GeminiAdapter), ("openai", OpenAICompatibleAdapter), ("anthropic", AnthropicAdapter),
                      ("groq", OpenAICompatibleAdapter), ("xai", OpenAICompatibleAdapter)):
        adapter = get_llm_adapter(name)
        assert isinstance(adapter, BaseLLMAdapter) and isinstance(adapter, cls)
        assert adapter.capabilities()["streaming"] is True
    with pytest.raises(ValueError):
        get_llm_adapter("nope")


def test_answer_path_calls_no_provider_sdk_directly():
    for fn in (ai.call_llm, ai.stream_llm):
        src = inspect.getsource(fn)
        for sdk_call in ("chat.completions", "messages.create", "messages.stream", "generate_content"):
            assert sdk_call not in src, f"{fn.__name__} calls {sdk_call} directly; use an adapter"


def test_adapter_follows_client_getter(monkeypatch):
    _no_clients(monkeypatch)
    adapter = get_llm_adapter("openai")
    assert adapter.is_configured() is False
    with pytest.raises(LLMProviderError) as exc:
        asyncio.run(adapter.generate(LLMRequest(prompt="q", model_id="gpt-4o-mini")))
    assert exc.value.status_code == 503 and exc.value.retryable

    calls = []
    monkeypatch.setattr(ai, "get_openai_client", lambda: _openai_client(calls))
    assert adapter.is_configured() is True


def test_openai_compatible_request_shape_and_usage(monkeypatch):
    calls = []
    monkeypatch.setattr(ai, "get_groq_client", lambda: _openai_client(calls, text="hello"))
    adapter = get_llm_adapter("groq")
    resp = asyncio.run(adapter.generate(LLMRequest(prompt="q", system_prompt="s", model_id="m", temperature=None,
                                                   response_json=True)))
    assert resp.text == "hello" and resp.provider == "groq"
    assert resp.usage.prompt_tokens == 11 and resp.usage.completion_tokens == 7 and resp.usage.total_tokens == 18
    kw = calls[0]
    assert "temperature" not in kw  # None = not sent (o-series models reject it)
    assert kw["response_format"] == {"type": "json_object"}
    assert kw["messages"][0] == {"role": "system", "content": "s"}


def test_cancelled_request_is_not_dispatched(monkeypatch):
    calls = []
    monkeypatch.setattr(ai, "get_openai_client", lambda: _openai_client(calls))
    ev = asyncio.Event()
    ev.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(get_llm_adapter("openai").generate(LLMRequest(prompt="q", model_id="m", cancel_event=ev)))
    assert calls == []


def test_anthropic_defaults_max_tokens_and_top_level_system(monkeypatch):
    seen = {}

    class Messages:
        async def create(self, **kw):
            seen.update(kw)
            return type("R", (), {"content": [type("T", (), {"text": "hi"})()], "usage": None})()
    monkeypatch.setattr(ai, "get_anthropic_client", lambda: type("C", (), {"messages": Messages()})())
    resp = asyncio.run(get_llm_adapter("anthropic").generate(
        LLMRequest(prompt="q", system_prompt="sys", model_id="claude-haiku-5-5", temperature=None)))
    assert resp.text == "hi"
    assert seen["max_tokens"] == 4096 and seen["system"] == "sys" and "temperature" not in seen
    assert seen["messages"] == [{"role": "user", "content": "q"}]


def test_rejected_gemini_key_disables_gemini_and_falls_back(monkeypatch):
    _no_clients(monkeypatch)
    monkeypatch.setattr(ai, "_gemini_disabled", False)

    class Models:
        async def generate_content(self, **kw):
            raise RuntimeError("403 PERMISSION_DENIED: API key was reported as leaked")
    monkeypatch.setattr(ai, "get_gemini_client", lambda: type("G", (), {"aio": type("A", (), {"models": Models()})()})())
    groq_calls = []
    monkeypatch.setattr(ai, "get_groq_client", lambda: _openai_client(groq_calls, text="from-groq"))

    out = asyncio.run(ai.call_llm("q", "Summarize.", model="gemini-3.8-flash"))
    assert out == "from-groq"
    assert ai.is_gemini_disabled() is True
    assert len(groq_calls) == 1


def test_stream_runs_through_adapters_with_failover_before_first_token(monkeypatch):
    _no_clients(monkeypatch)
    groq_calls, openai_calls = [], []
    monkeypatch.setattr(ai, "get_groq_client", lambda: _openai_client(groq_calls, fail=RuntimeError("down")))

    class _Stream:
        def __init__(self):
            self.left = ["a", "b"]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.left:
                raise StopAsyncIteration
            return _Resp(self.left.pop(0))

    class Completions:
        async def create(self, **kw):
            openai_calls.append(kw)
            return _Stream()
    monkeypatch.setattr(ai, "get_openai_client",
                        lambda: type("C", (), {"chat": type("Chat", (), {"completions": Completions()})()})())

    async def collect():
        return [c async for c in ai.stream_llm("q", "sys", model="openai/gpt-oss-120b")]
    assert asyncio.run(collect()) == ["a", "b"]
    assert len(groq_calls) == 1
    assert openai_calls[0]["model"] == "gpt-6.1-terra" and openai_calls[0]["stream"] is True
