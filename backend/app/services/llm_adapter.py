"""
LLD v1.3 Item 41: Provider-Neutral LLM Adapter Interface.

One interface (BaseLLMAdapter: generate / stream / capabilities / is_configured) for every provider:
Google Gemini, OpenAI, Anthropic Claude and Groq. ai_service.call_llm / stream_llm pick an ordered
list of (provider, model) attempts and run each one through these adapters; no provider SDK is called
anywhere else on the answer path. All API keys stay server-side.

Clients come from ai_service.get_*_client at call time, so their timeouts / retry caps (_client_limits)
apply, and tests can patch them in one place. Which model a request uses is still decided by
ai_service.resolve_model_by_task (model mappings and prices are LLD #42, on hold).
"""
import re
import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, Optional

from app.core.config import settings
from app.core.model_registry import model_registry


@dataclass
class LLMRequest:
    prompt: str
    system_prompt: str = ""
    model_id: str = "gemini-3.8-flash"
    temperature: Optional[float] = 0.3      # None = don't send (provider default; required for o-series)
    max_tokens: Optional[int] = None         # None = provider default (Anthropic needs one: 4096)
    timeout_s: Optional[float] = None        # extra overall deadline on top of the client's own timeout
    cancel_event: Optional[asyncio.Event] = None
    response_json: bool = False


@dataclass
class LLMUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: float = 0.0


@dataclass
class LLMResponse:
    text: str
    provider: str
    model_id: str
    usage: LLMUsage = field(default_factory=LLMUsage)


class LLMProviderError(Exception):
    def __init__(
        self,
        provider: str,
        model_id: str,
        message: str,
        status_code: int = 500,
        retry_after: Optional[float] = None,
    ):
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = status_code in (408, 429, 500, 502, 503, 504)


class BaseLLMAdapter(ABC):
    provider_name: str = "base"

    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        """Returns supported capabilities (streaming, vision, max_context, configured)."""
        ...

    @abstractmethod
    def is_configured(self) -> bool:
        """True when a client for this provider exists (key set, not disabled)."""
        ...

    @abstractmethod
    async def generate(self, req: LLMRequest) -> LLMResponse:
        ...

    @abstractmethod
    def stream(self, req: LLMRequest) -> AsyncGenerator[str, None]:
        """Async generator of text chunks (implementations are `async def ... yield`)."""
        ...


def _ai_service():
    # Imported lazily: ai_service imports this module.
    from app.services import ai_service
    return ai_service


class _ProviderAdapter(BaseLLMAdapter):
    """Shared plumbing: client lookup, capabilities, cancellation, deadline, usage, registry outcome."""

    client_getter: str = ""
    api_key_attr: str = ""

    def __init__(self, default_model: str):
        self._default_model = default_model

    def _client(self):
        return getattr(_ai_service(), self.client_getter)()

    def is_configured(self) -> bool:
        return self._client() is not None

    def capabilities(self) -> Dict[str, Any]:
        meta = model_registry.get_model(self._default_model)
        key = getattr(settings, self.api_key_attr, "") or ""
        return {
            "provider": self.provider_name,
            "configured": bool(key.strip()),
            "streaming": True,
            "vision": meta.supports_vision if meta else False,
            "context_window": meta.context_window if meta else 128000,
        }

    def _require_client(self, req: LLMRequest):
        if req.cancel_event and req.cancel_event.is_set():
            raise asyncio.CancelledError("Request cancelled before dispatch")
        client = self._client()
        if client is None:
            raise LLMProviderError(self.provider_name, req.model_id, "provider not configured", status_code=503)
        return client

    async def generate(self, req: LLMRequest) -> LLMResponse:
        client = self._require_client(req)
        t0 = time.perf_counter()
        call = self._complete(client, req)
        text, usage = await (asyncio.wait_for(call, timeout=req.timeout_s) if req.timeout_s else call)
        usage.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if not usage.total_tokens:
            usage.prompt_tokens = max(1, (len(req.prompt) + len(req.system_prompt)) // 4)
            usage.completion_tokens = max(1, len(text) // 4)
            usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
        return LLMResponse(text=text, provider=self.provider_name, model_id=req.model_id, usage=usage)

    async def stream(self, req: LLMRequest) -> AsyncGenerator[str, None]:
        client = self._require_client(req)
        async for chunk in self._stream(client, req):
            if req.cancel_event and req.cancel_event.is_set():
                return
            yield chunk

    @abstractmethod
    async def _complete(self, client, req: LLMRequest):
        """Returns (text, LLMUsage)."""
        ...

    @abstractmethod
    def _stream(self, client, req: LLMRequest) -> AsyncGenerator[str, None]:
        ...


# OpenAI models that accept only the default temperature (1): the GPT-5+ families (GPT 6 Terra, GPT 6 Luna) and
# the o-series. Sending any other value is a 400, so the adapter leaves temperature out for them. Groq ids such as
# "openai/gpt-oss-120b" don't match and keep their temperature.
_FIXED_TEMPERATURE = re.compile(r"^(gpt-(?:[5-9]|\d{2,})|o\d)", re.IGNORECASE)


def accepts_temperature(model_id: str) -> bool:
    return not _FIXED_TEMPERATURE.match((model_id or "").strip())


def _usage_from_openai(resp: Any) -> LLMUsage:
    u = getattr(resp, "usage", None)
    if u is None:
        return LLMUsage()
    p = int(getattr(u, "prompt_tokens", 0) or 0)
    c = int(getattr(u, "completion_tokens", 0) or 0)
    return LLMUsage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c)


class OpenAICompatibleAdapter(_ProviderAdapter):
    """OpenAI chat-completions API: OpenAI itself and Groq (same wire format, different base URL)."""

    def __init__(self, provider_name: str, client_getter: str, api_key_attr: str, default_model: str):
        super().__init__(default_model)
        self.provider_name = provider_name
        self.client_getter = client_getter
        self.api_key_attr = api_key_attr

    @staticmethod
    def _kwargs(req: LLMRequest, stream: bool) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "model": req.model_id,
            "messages": [
                {"role": "system", "content": req.system_prompt},
                {"role": "user", "content": req.prompt},
            ],
        }
        if req.temperature is not None and accepts_temperature(req.model_id):
            kwargs["temperature"] = req.temperature
        if req.response_json:
            kwargs["response_format"] = {"type": "json_object"}
        if req.max_tokens:
            kwargs["max_completion_tokens"] = req.max_tokens   # newer OpenAI models refuse max_tokens
        if stream:
            kwargs["stream"] = True
        return kwargs

    async def _complete(self, client, req: LLMRequest):
        resp = await client.chat.completions.create(**self._kwargs(req, stream=False))
        return (resp.choices[0].message.content or ""), _usage_from_openai(resp)

    async def _stream(self, client, req: LLMRequest) -> AsyncGenerator[str, None]:
        resp = await client.chat.completions.create(**self._kwargs(req, stream=True))
        async for chunk in resp:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content


class AnthropicAdapter(_ProviderAdapter):
    """Anthropic Messages API: the system prompt is a top-level parameter, not a message."""

    provider_name = "anthropic"
    client_getter = "get_anthropic_client"
    api_key_attr = "ANTHROPIC_API_KEY"
    DEFAULT_MAX_TOKENS = 4096

    def _kwargs(self, req: LLMRequest) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "model": req.model_id,
            "max_tokens": req.max_tokens or self.DEFAULT_MAX_TOKENS,
            "system": req.system_prompt,
            "messages": [{"role": "user", "content": req.prompt}],
        }
        if req.temperature is not None:
            kwargs["temperature"] = req.temperature
        return kwargs

    async def _complete(self, client, req: LLMRequest):
        resp = await client.messages.create(**self._kwargs(req))
        u = getattr(resp, "usage", None)
        p = int(getattr(u, "input_tokens", 0) or 0) if u else 0
        c = int(getattr(u, "output_tokens", 0) or 0) if u else 0
        return (resp.content[0].text or ""), LLMUsage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c)

    async def _stream(self, client, req: LLMRequest) -> AsyncGenerator[str, None]:
        async with client.messages.stream(**self._kwargs(req)) as stream:
            async for text in stream.text_stream:
                yield text


_GEMINI_KEY_ERRORS = ("403", "PERMISSION_DENIED", "leaked", "API_KEY_INVALID")

# Lowest-latency thinking setting, tried in this order. Gemini models disagree on what they accept:
# gemini-3.8-flash takes thinking_budget=0 but rejects thinking_level="minimal"; gemini-3.5-flash-lite rejects
# budget 0 (400 INVALID_ARGUMENT) and answers in ~0.4 s with "minimal". Leaving thinking on default costs
# 5-7 s on the bigger models. The first setting a model accepts is remembered for the process.
_GEMINI_THINKING_ORDER = ("budget0", "minimal", "default")
_gemini_thinking_ok: Dict[str, str] = {}
_gemini_thinking_bad: Dict[str, set] = {}


def _is_invalid_argument(exc: BaseException) -> bool:
    text = str(exc)
    return "400" in text and "INVALID_ARGUMENT" in text


class GeminiAdapter(_ProviderAdapter):
    """Google Gemini (google-genai). A rejected or leaked key disables Gemini for the process."""

    provider_name = "google"
    client_getter = "get_gemini_client"
    api_key_attr = "GEMINI_API_KEY"

    @staticmethod
    def _config(req: LLMRequest, thinking: str = "budget0"):
        from google.genai import types
        config = types.GenerateContentConfig(system_instruction=req.system_prompt, temperature=req.temperature)
        if req.max_tokens:
            config.max_output_tokens = req.max_tokens
        if thinking == "budget0":
            config.thinking_config = types.ThinkingConfig(thinking_budget=0)
        elif thinking == "minimal":
            config.thinking_config = types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
        if req.response_json:
            config.response_mime_type = "application/json"
        return config

    @staticmethod
    def _thinking_options(model_id: str):
        known = _gemini_thinking_ok.get(model_id)
        if known:
            return [known]
        bad = _gemini_thinking_bad.get(model_id, set())
        return [t for t in _GEMINI_THINKING_ORDER if t not in bad] or ["default"]

    @staticmethod
    def _note_thinking(model_id: str, thinking: str, ok: bool) -> None:
        if ok:
            _gemini_thinking_ok[model_id] = thinking
        else:
            _gemini_thinking_ok.pop(model_id, None)
            _gemini_thinking_bad.setdefault(model_id, set()).add(thinking)

    @staticmethod
    def _note_error(exc: BaseException) -> None:
        if any(k in str(exc) for k in _GEMINI_KEY_ERRORS):
            _ai_service().disable_gemini()

    async def _complete(self, client, req: LLMRequest):
        options = self._thinking_options(req.model_id)
        for i, thinking in enumerate(options):
            try:
                resp = await client.aio.models.generate_content(
                    model=req.model_id, contents=req.prompt, config=self._config(req, thinking)
                )
            except Exception as exc:
                if thinking != "default" and i < len(options) - 1 and _is_invalid_argument(exc):
                    self._note_thinking(req.model_id, thinking, ok=False)
                    continue
                self._note_error(exc)
                raise
            self._note_thinking(req.model_id, thinking, ok=True)
            u = getattr(resp, "usage_metadata", None)
            p = int(getattr(u, "prompt_token_count", 0) or 0) if u else 0
            c = int(getattr(u, "candidates_token_count", 0) or 0) if u else 0
            return (resp.text or ""), LLMUsage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c)
        raise RuntimeError("no Gemini thinking option left")  # unreachable: the last option re-raises

    async def _stream(self, client, req: LLMRequest) -> AsyncGenerator[str, None]:
        options = self._thinking_options(req.model_id)
        for i, thinking in enumerate(options):
            sent = False
            try:
                resp = await client.aio.models.generate_content_stream(
                    model=req.model_id, contents=req.prompt, config=self._config(req, thinking)
                )
                async for chunk in resp:
                    if chunk.text:
                        if not sent:
                            self._note_thinking(req.model_id, thinking, ok=True)
                        sent = True
                        yield chunk.text
                if not sent:
                    self._note_thinking(req.model_id, thinking, ok=True)
                return
            except Exception as exc:
                # Retry with the next thinking setting only before any text was sent (no mid-answer splice).
                if (not sent and thinking != "default" and i < len(options) - 1
                        and _is_invalid_argument(exc)):
                    self._note_thinking(req.model_id, thinking, ok=False)
                    continue
                self._note_error(exc)
                raise


def get_llm_adapter(provider: str) -> BaseLLMAdapter:
    p = (provider or "google").lower().strip()
    if p in ("google", "gemini"):
        return GeminiAdapter("gemini-3.8-flash")
    if p == "openai":
        return OpenAICompatibleAdapter("openai", "get_openai_client", "OPENAI_API_KEY", "gpt-6.3-astra")
    if p in ("anthropic", "claude"):
        return AnthropicAdapter("claude-fable-5.2")
    if p == "groq":
        return OpenAICompatibleAdapter("groq", "get_groq_client", "GROQ_API_KEY", "openai/gpt-oss-20b")
    raise ValueError(f"Unsupported LLM provider: {provider}")
