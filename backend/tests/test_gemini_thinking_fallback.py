"""Gemini thinking-setting fallback (LLD #66 latency): models disagree on which "no thinking" setting they accept.
gemini-3.5-flash-lite rejects thinking_budget=0 with 400 INVALID_ARGUMENT, so every default live answer used to
pay a failed call before failing over to another provider."""
import asyncio

import pytest

from app.services import llm_adapter
from app.services.llm_adapter import GeminiAdapter, LLMRequest


class _Chunk:
    def __init__(self, text):
        self.text = text


class _Resp:
    def __init__(self, text):
        self.text = text
        self.usage_metadata = None


def _setting(config):
    tc = getattr(config, "thinking_config", None)
    if tc is None:
        return "default"
    if getattr(tc, "thinking_budget", None) == 0:
        return "budget0"
    return str(getattr(tc, "thinking_level", "")).lower().split(".")[-1]


class _FakeModels:
    def __init__(self, rejects):
        self.rejects = set(rejects)
        self.calls = []

    async def generate_content_stream(self, model, contents, config):
        s = _setting(config)
        self.calls.append(s)
        if s in self.rejects:
            raise RuntimeError("400 INVALID_ARGUMENT. Request contains an invalid argument.")

        async def gen():
            yield _Chunk("Hello")
            yield _Chunk(" there")
        return gen()

    async def generate_content(self, model, contents, config):
        s = _setting(config)
        self.calls.append(s)
        if s in self.rejects:
            raise RuntimeError("400 INVALID_ARGUMENT. Request contains an invalid argument.")
        return _Resp("Hello there")


class _FakeClient:
    def __init__(self, rejects):
        self.aio = type("Aio", (), {})()
        self.aio.models = _FakeModels(rejects)


@pytest.fixture(autouse=True)
def _reset_memory():
    llm_adapter._gemini_thinking_ok.clear()
    llm_adapter._gemini_thinking_bad.clear()
    yield
    llm_adapter._gemini_thinking_ok.clear()
    llm_adapter._gemini_thinking_bad.clear()


def _req(model="gemini-3.5-flash-lite"):
    return LLMRequest(prompt="q", system_prompt="s", model_id=model)


async def _collect(adapter, client, req):
    return "".join([t async for t in adapter._stream(client, req)])


def test_stream_falls_back_to_minimal_and_remembers_it():
    adapter = GeminiAdapter("gemini-3.8-flash")
    client = _FakeClient(rejects={"budget0"})
    assert asyncio.run(_collect(adapter, client, _req())) == "Hello there"
    assert client.aio.models.calls == ["budget0", "minimal"]
    # Second answer goes straight to the setting that worked: no failed call.
    client.aio.models.calls.clear()
    asyncio.run(_collect(adapter, client, _req()))
    assert client.aio.models.calls == ["minimal"]


def test_model_that_accepts_budget0_keeps_it():
    adapter = GeminiAdapter("gemini-3.8-flash")
    client = _FakeClient(rejects={"minimal"})
    asyncio.run(_collect(adapter, client, _req("gemini-3.8-flash")))
    assert client.aio.models.calls == ["budget0"]


def test_falls_back_to_default_when_both_rejected():
    adapter = GeminiAdapter("gemini-3.8-flash")
    client = _FakeClient(rejects={"budget0", "minimal"})
    assert asyncio.run(_collect(adapter, client, _req("gemini-x"))) == "Hello there"
    assert client.aio.models.calls == ["budget0", "minimal", "default"]


def test_other_errors_are_not_retried():
    adapter = GeminiAdapter("gemini-3.8-flash")

    class _Boom(_FakeModels):
        async def generate_content_stream(self, model, contents, config):
            self.calls.append(_setting(config))
            raise RuntimeError("503 UNAVAILABLE")

    client = _FakeClient(rejects=set())
    client.aio.models = _Boom(set())
    with pytest.raises(RuntimeError, match="503"):
        asyncio.run(_collect(adapter, client, _req()))
    assert client.aio.models.calls == ["budget0"]


def test_complete_uses_the_same_fallback():
    adapter = GeminiAdapter("gemini-3.8-flash")
    client = _FakeClient(rejects={"budget0"})
    text, _usage = asyncio.run(adapter._complete(client, _req()))
    assert text == "Hello there"
    assert client.aio.models.calls == ["budget0", "minimal"]
