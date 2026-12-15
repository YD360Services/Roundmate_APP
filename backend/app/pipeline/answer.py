"""Answer pipeline (R7 phase 3): the steps every live answer takes, in one place.

    normalize -> classify -> route -> context (fan-out, deadline) -> assemble -> generate -> validate -> persist

The context, assembly and persistence steps already live in context_service / prompt_builder / the endpoints and
stay there. What this module owns is the part the router needs to see:

- classify: an explicit routing task per answer (live_answer, live_provisional, screenshot) instead of guessing
  from words in the system prompt. Hedging only applies to live_answer; provisional answers get the tighter
  600 ms budget when models are scored.
- route: one RoutePlan per answer, made before any provider call, so the plan, the hedge time and the policy
  version are known (and logged) up front.
- generate: streams through the plan with failover/hedging only before the first token, and checks a staleness
  callback before every delta, so a superseded generation stops mid-stream (LLD #5).
- validate: the deterministic ResponseValidator checks (no second LLM call).

Behind ANSWER_PIPELINE_V2 (off = today's calls, unchanged).
"""
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

from app.routing import tasks


def routing_task(mode: str, is_provisional: bool = False) -> str:
    if (mode or "") == "screenshot":
        return tasks.SCREENSHOT
    if is_provisional:
        return tasks.LIVE_PROVISIONAL
    return tasks.LIVE_ANSWER


def enabled() -> bool:
    from app.core.config import settings
    return bool(getattr(settings, "ANSWER_PIPELINE_V2", False))


@dataclass
class AnswerState:
    question: str
    mode: str = "general"
    is_provisional: bool = False
    requested_model: Optional[str] = None
    task: str = ""
    chain: List[str] = field(default_factory=list)
    hedge_after_ms: Optional[int] = None
    reasons: tuple = ()
    chunks: int = 0
    stopped_stale: bool = False
    validation: Dict[str, Any] = field(default_factory=dict)
    route_ctx: Optional[Any] = None    # routing.RouteContext: question type, sticky model; gets model_used back


def classify(state: AnswerState) -> AnswerState:
    state.task = routing_task(state.mode, state.is_provisional)
    return state


def route(state: AnswerState, system_prompt: str) -> AnswerState:
    from app.services.ai_service import failover_model_chain
    if not state.task:
        classify(state)
    chain = failover_model_chain(state.requested_model, system_prompt, task=state.task,
                                 needs_vision=state.mode == "screenshot", route_ctx=state.route_ctx)
    state.chain = chain
    state.hedge_after_ms = getattr(chain, "hedge_after_ms", None)
    state.reasons = tuple(getattr(chain, "reasons", ()) or ())
    return state


async def generate(state: AnswerState, prompt: str, system_prompt: str, response_json: bool = False,
                   is_stale: Optional[Callable[[], Awaitable[bool]]] = None,
                   stream_fn: Optional[Callable[..., Any]] = None) -> AsyncIterator[str]:
    """Stream the answer through the routed plan. Stops (without raising) when `is_stale()` turns true.
    `stream_fn` defaults to ai_service.stream_llm_with_failover; callers pass the one they import."""
    if stream_fn is None:
        from app.services import ai_service
        stream_fn = ai_service.stream_llm_with_failover
    if not state.chain:
        route(state, system_prompt)
    extra: Dict[str, Any] = {"route_ctx": state.route_ctx} if state.route_ctx is not None else {}
    stream = stream_fn(prompt=prompt, system_prompt=system_prompt, model=state.requested_model,
                       response_json=response_json, task=state.task, chain=state.chain, **extra)
    try:
        async for chunk in stream:
            if is_stale is not None and await is_stale():
                state.stopped_stale = True
                return
            state.chunks += 1
            yield chunk
    finally:
        await stream.aclose()


def validate(state: AnswerState, answer_text: str, allow_first_person_claims: bool) -> Dict[str, Any]:
    from app.services.response_validator import ResponseValidator
    state.validation = ResponseValidator.validate_completed_answer(state.question or "", answer_text,
                                                                   allow_first_person_claims)
    return state.validation
