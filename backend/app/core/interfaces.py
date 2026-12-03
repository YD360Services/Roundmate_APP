"""
Modular-Monolith Module Boundary Interfaces & Ownership (LLD v1.3 Item 3).
Defines typed Protocols separating core layers:
- Cache / Key-Value coordination (app.cache)
- Background Job Queue (app.core.job_queue)
- Provider-neutral LLM Adapter (app.services.llm_adapter)
- Hybrid / Semantic Retrieval (app.services.rag_service)
"""
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, runtime_checkable


@runtime_checkable
class CacheBackendProtocol(Protocol):
    async def get(self, key: str) -> Optional[str]: ...
    async def set(self, key: str, value: str, ttl_seconds: int = 14400) -> None: ...
    async def delete_cached_item(self, key: str) -> None: ...


@runtime_checkable
class JobQueueProtocol(Protocol):
    async def enqueue(
        self,
        job_type: str,
        payload: Dict[str, Any],
        max_retries: int = 3,
        idempotency_key: Optional[str] = None,
        correlation_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> str: ...
    async def start_workers(self) -> None: ...
    async def stop_workers(self) -> None: ...


@runtime_checkable
class LLMAdapterProtocol(Protocol):
    async def generate(self, prompt: str, system_prompt: str, model: str, **kwargs: Any) -> str: ...
    async def stream(self, prompt: str, system_prompt: str, model: str, **kwargs: Any) -> AsyncIterator[str]: ...


@runtime_checkable
class RetrieverProtocol(Protocol):
    async def retrieve_hybrid(
        self,
        db: Any,
        query: str,
        user_id: Optional[str] = None,
        top_k: int = 4,
    ) -> List[Dict[str, Any]]: ...
