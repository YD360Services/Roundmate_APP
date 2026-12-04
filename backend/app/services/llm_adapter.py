"""
LLD v1.3 Item 41: Provider-Neutral LLM Adapter Interface.
Unifies requests, streaming, usage, normalized errors, timeouts, cancellation,
and capabilities across Google Gemini, OpenAI, Anthropic Claude, and Groq.
All provider API keys remain strictly server-side.
"""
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
    temperature: float = 0.3
    max_tokens: int = 1024
    timeout_s: float = 20.0
    cancel_event: Optional[asyncio.Event] = None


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
    async def generate(self, req: LLMRequest) -> LLMResponse:
        ...

    @abstractmethod
    def stream(self, req: LLMRequest) -> AsyncGenerator[str, None]:
        """Async generator of text chunks (implementations are `async def ... yield`)."""
        ...


class _AIServiceBackedAdapter(BaseLLMAdapter):
    def __init__(self, provider_name: str, api_key: str, default_model: str):
        self.provider_name = provider_name
        self._api_key = api_key
        self._default_model = default_model

    def capabilities(self) -> Dict[str, Any]:
        meta = model_registry.get_model(self._default_model)
        return {
            "provider": self.provider_name,
            "configured": bool(self._api_key and self._api_key.strip()),
            "streaming": True,
            "vision": meta.supports_vision if meta else False,
            "context_window": meta.context_window if meta else 128000,
        }

    async def generate(self, req: LLMRequest) -> LLMResponse:
        if req.cancel_event and req.cancel_event.is_set():
            raise asyncio.CancelledError("Request cancelled before dispatch")
        from app.services.ai_service import call_llm
        t0 = time.perf_counter()
        async with model_registry.provider_concurrency_guard(self.provider_name):
            text = await asyncio.wait_for(
                call_llm(
                    prompt=req.prompt,
                    system_prompt=req.system_prompt,
                    model=req.model_id,
                    temperature=req.temperature,
                ),
                timeout=req.timeout_s,
            )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        est_out = max(1, len(text or "") // 4)
        est_in = max(1, (len(req.prompt) + len(req.system_prompt)) // 4)
        model_registry.record_success(self.provider_name, req.model_id)
        return LLMResponse(
            text=text,
            provider=self.provider_name,
            model_id=req.model_id,
            usage=LLMUsage(
                prompt_tokens=est_in,
                completion_tokens=est_out,
                total_tokens=est_in + est_out,
                latency_ms=latency_ms,
            ),
        )

    async def stream(self, req: LLMRequest) -> AsyncGenerator[str, None]:
        from app.services.ai_service import stream_llm
        async with model_registry.provider_concurrency_guard(self.provider_name):
            async for chunk in stream_llm(
                prompt=req.prompt,
                system_prompt=req.system_prompt,
                model=req.model_id,
            ):
                if req.cancel_event and req.cancel_event.is_set():
                    return
                yield chunk
            model_registry.record_success(self.provider_name, req.model_id)


def get_llm_adapter(provider: str) -> BaseLLMAdapter:
    p = (provider or "google").lower().strip()
    if p in ("google", "gemini"):
        return _AIServiceBackedAdapter("google", settings.GEMINI_API_KEY, "gemini-3.8-flash")
    if p == "openai":
        return _AIServiceBackedAdapter("openai", settings.OPENAI_API_KEY, "gpt-6-astra")
    if p in ("anthropic", "claude"):
        return _AIServiceBackedAdapter("anthropic", settings.ANTHROPIC_API_KEY, "claude-fable-5.1")
    if p == "groq":
        return _AIServiceBackedAdapter("groq", settings.GROQ_API_KEY, "openai/gpt-oss-20b")
    raise ValueError(f"Unsupported LLM provider: {provider}")
