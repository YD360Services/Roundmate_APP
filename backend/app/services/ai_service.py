from app.core.config import settings
import logging
import time
import openai
import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("roundmate.ai_service")


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if PROJECT_ROOT == Path("/"):
    PROJECT_ROOT = Path("/app")
PROMPT_LOG_DIR = PROJECT_ROOT / "logs" / "prompt_debug"
PROMPT_LOG_DIR.mkdir(parents=True, exist_ok=True)
ENABLE_PROMPT_LOGGING = bool(settings.ENABLE_PROMPT_LOGGING)

def _async_write_log(filename: Path, payload: dict):
    try:
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.debug(f"Async log write failed: {e}")

def log_prompt(provider: str,
               model: str,
               system_prompt: str,
               user_prompt: str,
               response_json: bool = False,
               temperature: float = 0.3,
               stream: bool = False) -> Optional[Path]:
    if not ENABLE_PROMPT_LOGGING:
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_provider = provider.replace(":", "_").replace("/", "_")
    safe_model = (model or "unknown").replace(":", "_").replace("/", "_")
    filename = PROMPT_LOG_DIR / f"{timestamp}_{safe_provider}_{safe_model}.json"

    payload = {
        "timestamp": timestamp,
        "provider": provider,
        "model": model,
        "response_json": response_json,
        "temperature": temperature,
        "stream": stream,
        "system_prompt_chars": len(system_prompt or ""),
        "user_prompt_chars": len(user_prompt or ""),
        "total_chars": len(system_prompt or "") + len(user_prompt or ""),
        "system_prompt": system_prompt or "",
        "user_prompt": user_prompt or "",
        "messages": [
            {"role": "system", "content": system_prompt or ""},
            {"role": "user", "content": user_prompt or ""}
        ]
    }

    # Offload disk write to non-blocking daemon thread so hot path TTFT is not stalled by disk I/O
    import threading
    threading.Thread(target=_async_write_log, args=(filename, payload), daemon=True).start()
    return filename

def _async_write_response(filename: Path, response_text: Optional[str] = None, error: Optional[str] = None):
    try:
        if not filename.exists():
            return
        with open(filename, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if response_text is not None:
            payload["response_text"] = response_text
        if error is not None:
            payload["error"] = error
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.debug(f"Failed to log response to {filename}: {e}")

def log_response(filename: Path, response_text: Optional[str] = None, error: Optional[str] = None):
    if not ENABLE_PROMPT_LOGGING or not filename:
        return
    import threading
    threading.Thread(target=_async_write_response, args=(filename, response_text, error), daemon=True).start()

# Dynamic Client Initialization Helpers
genai_client = None
groq_client = None
openai_client = None
anthropic_client = None
xai_client = None
_gemini_disabled = False

def is_gemini_disabled() -> bool:
    global _gemini_disabled
    return _gemini_disabled

# Provider SDKs are big: anthropic adds ~40 MB and google.genai ~20 MB to the process, and take ~3 s and ~1 s
# to import. Load them at startup only when their key is configured (so the first answer pays no import), and
# otherwise on first use, e.g. when a key is set later (memory profile 2026-12-11, audits/).
genai: Any = None
types: Any = None
anthropic_sdk: Any = None


def _load_genai() -> Any:
    global genai, types
    if genai is None:
        from google import genai as _genai
        from google.genai import types as _types
        genai, types = _genai, _types
    return genai


def _load_anthropic() -> Any:
    global anthropic_sdk
    if anthropic_sdk is None:
        try:
            import anthropic as _anthropic
        except ImportError:
            return None
        anthropic_sdk = _anthropic
    return anthropic_sdk


if settings.GEMINI_API_KEY:
    _load_genai()
if settings.ANTHROPIC_API_KEY:
    _load_anthropic()


def disable_gemini():
    global _gemini_disabled
    _gemini_disabled = True

def get_gemini_client():
    global genai_client
    if is_gemini_disabled():
        return None
    if genai_client is None and settings.GEMINI_API_KEY:
        try:
            _load_genai()
            genai_client = genai.Client(
                api_key=settings.GEMINI_API_KEY,
                http_options=types.HttpOptions(timeout=int(settings.LLM_REQUEST_TIMEOUT_S * 1000)),
            )
            logger.info("Gemini API Client initialized successfully.")
        except Exception as e:
            logger.error(f"Error initializing Gemini client: {e}")
    return genai_client

def _client_limits() -> dict:
    """Explicit per-request timeout and retry cap for provider SDK clients (LLD #41). The SDK defaults
    (about 10 minutes, 2 retries) would hold a live answer far past any failover deadline."""
    return {"timeout": float(settings.LLM_REQUEST_TIMEOUT_S), "max_retries": int(settings.LLM_MAX_RETRIES)}


def get_groq_client():
    global groq_client
    if groq_client is None and settings.GROQ_API_KEY:
        try:
            groq_client = openai.AsyncOpenAI(
                api_key=settings.GROQ_API_KEY,
                base_url="https://api.groq.com/openai/v1",
                **_client_limits(),
            )
            logger.info("Groq API Client initialized successfully.")
        except Exception as e:
            logger.error(f"Error initializing Groq client: {e}")
    return groq_client

def get_openai_client():
    global openai_client
    if openai_client is None and settings.OPENAI_API_KEY:
        try:
            openai_client = openai.AsyncOpenAI(api_key=settings.OPENAI_API_KEY, **_client_limits())
            logger.info("OpenAI API Client initialized successfully.")
        except Exception as e:
            logger.error(f"Error initializing OpenAI client: {e}")
    return openai_client

def get_xai_client():
    global xai_client
    api_key = settings.XAI_API_KEY  # Settings also maps GROK_API_KEY
    if xai_client is None and api_key:
        try:
            xai_client = openai.AsyncOpenAI(
                api_key=api_key,
                base_url="https://api.x.ai/v1",
                **_client_limits(),
            )
            logger.info("xAI (Grok) API Client initialized successfully.")
        except Exception as e:
            logger.error(f"Error initializing xAI client: {e}")
    return xai_client

def get_anthropic_client():
    global anthropic_client
    if anthropic_client is None and settings.ANTHROPIC_API_KEY:
        try:
            if _load_anthropic() is None:
                raise ImportError("anthropic SDK is not installed")
            anthropic_client = anthropic_sdk.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY, **_client_limits())
            logger.info("Anthropic (Claude) API Client initialized successfully.")
        except Exception as e:
            logger.error(f"Error initializing Anthropic client: {e}")
    return anthropic_client

class LLMUnavailableError(RuntimeError):
    """No configured provider could produce an answer. Retryable; never replaced by canned text."""
    code = "LLM_UNAVAILABLE"
    retryable = True


class LLMStreamInterruptedError(RuntimeError):
    """A provider failed after tokens were already streamed. Failing over now would splice two
    generations into one answer, so the caller must start a new generation_version instead."""
    code = "LLM_STREAM_INTERRUPTED"
    retryable = True


def fallback_answer(question: str) -> str:
    """Kept for call-site compatibility. LLD non-negotiable #1: every candidate-facing answer is
    LLM-generated, so this never returns canned or "degraded" text. It always raises."""
    raise LLMUnavailableError("All configured LLM providers are unavailable")

AUTO_MODEL = "auto"   # the model picker's "Auto" choice: no model picked, the router chooses per question


def is_auto_model(model: Optional[str]) -> bool:
    return (model or "").strip().lower() == AUTO_MODEL


def resolve_model_by_task(model: Optional[str] = None, system_prompt: str = "") -> str:
    if is_auto_model(model):
        model = None
    sys_lower = system_prompt.lower() if system_prompt else ""
    model_lower = model.lower() if model else ""

    # Task detection logic
    is_live_answer = "candidate" in sys_lower or "interview" in sys_lower or "grammar" in sys_lower
    is_screenshot = "screenshot" in model_lower or "screenshot" in sys_lower

    # Helper mapping for clean real API model strings
    def map_to_real_api_model(m: str) -> str:
        if not m:
            return ""
        # The registry is the source of truth for the aliases the apps send (the model picker ids).
        from app.core.model_registry import model_registry
        for key in (m, m.lower()):
            meta = model_registry.get_model(key)
            if meta is not None:
                return meta.real_api_model
        ml = m.lower().replace(" ", "-")

        # Provider family is decided by name first, so a bare version number ("3.5", "3.8") in a Claude,
        # Qwen or other id can never send it to Gemini (that was the old "claude-3.5-sonnet" -> Gemini bug).
        is_anthropic = any(x in ml for x in ("claude", "fable", "opus", "sonnet", "haiku"))
        is_groq = "qwen" in ml or "gpt-oss" in ml or "oss-20b" in ml or "oss" in ml
        is_xai = "grok" in ml
        is_gemini = any(x in ml for x in ("gemini", "carbon", "argon", "flash", "lite-tts"))

        # ── 1. Anthropic Claude ──
        if is_anthropic:
            if "fable" in ml or "sonnet" in ml or "3.7" in ml:
                return "claude-sonnet-5-5"
            return "claude-haiku-5-5"

        # ── 2. Groq LPU ──
        if is_groq:
            if "qwen" in ml:
                return "qwen/qwen3.8-27b"
            return "openai/gpt-oss-120b"

        # ── 3. xAI Grok ── (before OpenAI: "grok-3-mini" contains "mini")
        if is_xai:
            if "mini" in ml:
                return "grok-3-mini"
            return "grok-3"

        # ── 4. Google Gemini ── (before OpenAI: "gemini" contains "mini")
        if is_gemini:
            if "carbon" in ml or "argon" in ml:
                return "gemini-3.8-flash"
            if "3.8" in ml or "3.5" in ml or "flash-lite" in ml or "lite-tts" in ml:
                return "gemini-3.5-flash-lite"
            return "gemini-3.8-flash"

        # ── 5. OpenAI 6-series ──
        if any(x in ml for x in ["astra", "terra"]):
            return "gpt-6.1-terra"
        if any(x in ml for x in ["sol", "luna"]):
            return "gpt-6-luna"
        if "4o-mini" in ml:
            return "gpt-4o-mini"
        if "4o" in ml:
            return "gpt-4o"
        if "mini" in ml or "gpt" in ml:
            return "gpt-6-luna"

        # Bare version strings from old clients ("3.8", "3.5-flash") still mean Gemini Flash Lite.
        if "3.8" in ml or "3.5" in ml:
            return "gemini-3.5-flash-lite"

        # ── 6. Pass through all other model strings unchanged ──
        return m

    # 1. Respect model_lower if explicitly requested
    if model_lower:
        resolved = map_to_real_api_model(model_lower)
        if resolved:
            return resolved

    # 2. Fallbacks based on task types if model is not set
    if is_live_answer:
        if settings.GEMINI_API_KEY and not is_gemini_disabled():
            return "gemini-3.5-flash-lite"
        elif settings.GROQ_API_KEY:
            return settings.GROQ_MODEL or "openai/gpt-oss-120b"
        elif settings.OPENAI_API_KEY:
            return settings.OPENAI_MODEL or "gpt-6-luna"
        elif settings.ANTHROPIC_API_KEY:
            return "claude-haiku-5-5"
        return ""
    elif is_screenshot:
        if settings.GEMINI_API_KEY and not is_gemini_disabled():
            return "gemini-3.6-flash"
        elif settings.OPENAI_API_KEY:
            return settings.OPENAI_MODEL or "gpt-6-luna"
        return "gemini-3.6-flash"
    else:
        if settings.GEMINI_API_KEY and not is_gemini_disabled():
            return "gemini-3.5-flash-lite"
        elif settings.GROQ_API_KEY:
            return settings.GROQ_MODEL or "openai/gpt-oss-120b"
        elif settings.OPENAI_API_KEY:
            return settings.OPENAI_MODEL or "gpt-6-luna"
        return ""

def candidate_pool(requested: Optional[str], system_prompt: str = "", task: Optional[str] = None) -> List[str]:
    """Every model the router may choose from for this call, before routing: the requested/task model, one default
    per configured provider and, for Auto live answers, the strong models (limited to the registry's live list when
    one is set). De-duplicated real ids. The quality eval uses this to test the whole Auto pool."""
    if is_auto_model(requested):
        requested = None
    candidates: List[str] = []
    if requested:
        candidates.append(requested)
    candidates.append("")  # task default from resolve_model_by_task
    if settings.GEMINI_API_KEY and not is_gemini_disabled():
        candidates.append("gemini")
    if settings.GROQ_API_KEY:
        candidates.append(settings.GROQ_MODEL or "openai/gpt-oss-120b")
    if settings.OPENAI_API_KEY:
        candidates.append(settings.OPENAI_MODEL or "gpt-6-luna")
    if settings.ANTHROPIC_API_KEY:
        candidates.append("claude-haiku-5-5")
    if getattr(settings, "XAI_API_KEY", ""):
        candidates.append("grok-3")
    auto_live = not requested and (task or "") in ("live_answer", "live_provisional")
    if auto_live:
        # Auto mode, live answers: the strong models are candidates too, so quality can win (the router scores
        # quality first; one over the time budget still sinks). Not added when the user picked a model.
        if settings.ANTHROPIC_API_KEY:
            candidates.append("claude-sonnet-5-5")
        if settings.OPENAI_API_KEY:
            candidates.append("gpt-6.1-terra")
        if settings.GEMINI_API_KEY and not is_gemini_disabled():
            candidates.append("gemini-4-carbon")     # alias that resolves to the real gemini-3.8-flash
    from app.core.model_registry import model_registry
    chain: List[str] = []
    for cand in candidates:
        resolved = resolve_model_by_task(cand, system_prompt)
        if resolved and resolved not in chain:
            chain.append(resolved)
    if auto_live:
        # Models the admin catalog lets Auto use (with a configured key), as provider model ids (not re-resolved:
        # a provider id can also be an app-facing name, e.g. "gemini-3.8-flash"). Unmeasured ones get a cautious
        # quality until the eval scores them (routing.quality.UNKNOWN_QUALITY), so they never jump ahead.
        for real_id in sorted(model_registry.catalog_auto_models()):
            if real_id not in chain and _provider_configured(provider_of(real_id)):
                chain.append(real_id)
    eligible = model_registry.live_eligible() if auto_live else None
    if eligible:
        eligible = set(eligible) | model_registry.catalog_auto_models()
        # B.11: the registry lists which models Auto may use for live answers; only those (with a configured key).
        # Real API ids from the table, appended as they are (model-name mappings are unchanged).
        for real_id in sorted(eligible):
            if real_id not in chain and _provider_configured(provider_of(real_id)):
                chain.append(real_id)
        chain = [m for m in chain if m in eligible] or chain
    return chain


def failover_model_chain(requested: Optional[str], system_prompt: str = "", task: Optional[str] = None,
                         needs_vision: bool = False, route_ctx: Optional[Any] = None) -> List[str]:
    """Ordered, de-duplicated models for NON-streaming calls: the requested/task model first, then one
    default per other configured provider. Rules-based (no LLM picks the LLM). Only use this where no
    output has reached the user yet, so switching models never splices two models into one answer."""
    if is_auto_model(requested):
        requested = None
    chain = candidate_pool(requested, system_prompt, task)
    from app.core.model_registry import model_registry
    from app.routing import ModelChain, RouteFeatures, route, task_from_prompt
    # Explicit task from the caller (R7); the prompt-keyword guess is only the fallback for old call sites.
    task = task or task_from_prompt(system_prompt, requested or "")
    if settings.SMART_ROUTING_ENABLED:
        # Rules-based router (app/routing): user's choice first when healthy, then by measured first-token
        # time, error rate, eval quality and (non-live tasks) price; backups spread across providers.
        # Same candidates as below, so no new models.
        features = RouteFeatures(
            task=task,
            requested_model=resolve_model_by_task(requested, system_prompt) if requested else "",
            needs_vision=needs_vision,
            candidates=tuple(chain),
            question_type=getattr(route_ctx, "question_type", "any") or "any",
            complexity=getattr(route_ctx, "complexity", "normal") or "normal",
            sticky_model=getattr(route_ctx, "sticky_model", "") or "",
            bucket_key=getattr(route_ctx, "bucket_key", "") or "",
        )

        def _cost(m: str) -> Optional[float]:
            meta = model_registry.get_model(m)
            return meta.cost_per_m_out if meta else None

        def _vision(m: str) -> bool:
            # The registry's vision flags are unset today, so fall back to the provider family: Groq's open models
            # (gpt-oss, llama, qwen) are text-only; Gemini, GPT-4o/5+, Claude and Grok read images.
            meta = model_registry.get_model(m)
            if meta and meta.supports_vision:
                return True
            return provider_of(m) != "groq" and "tts" not in m.lower()

        from app.core.telemetry import metrics_registry
        t_route = time.perf_counter()
        plan = route(features, provider_of=provider_of, is_healthy=model_registry.is_model_healthy,
                     cost_of=_cost, supports_vision=_vision,
                     hedging=bool(getattr(settings, "LLM_HEDGING_ENABLED", False)),
                     vary_margin=float(getattr(settings, "ROUTING_VARIATION_MARGIN", 0.0) or 0.0))
        metrics_registry.observe("routing.decide_ms", (time.perf_counter() - t_route) * 1000.0)
        if route_ctx is not None:
            route_ctx.policy_version = plan.policy_version
        return plan.models
    # Health-aware (LLD #43): models whose provider/model circuit is open move to the back,
    # so they are only tried if every healthy option already failed.
    healthy = [m for m in chain if model_registry.is_model_healthy(provider_of(m), m)]
    legacy = ModelChain(healthy + [m for m in chain if m not in healthy])
    legacy.reasons = (f"task:{task}", "legacy")
    legacy.task = task
    return legacy


def _provider_configured(provider: str) -> bool:
    keys = {"google": "GEMINI_API_KEY", "groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY", "xai": "XAI_API_KEY"}
    if provider == "google" and is_gemini_disabled():
        return False
    return bool(getattr(settings, keys.get(provider, ""), "") or "")


def provider_of(model: str) -> str:
    """Provider family for a resolved model id (same dispatch rules as call_llm/stream_llm). A provider an admin
    set for this model id in the model catalog wins; otherwise the provider is decided by the name."""
    from app.core.model_registry import model_registry
    declared = model_registry.catalog_provider(model or "")
    if declared:
        return declared
    ml = (model or "").lower()
    if "llama" in ml or "mixtral" in ml or "gemma2" in ml or "groq" in ml or "qwen" in ml or "oss" in ml or "/" in ml:
        return "groq"
    if "claude" in ml or "fable" in ml or "opus" in ml:
        return "anthropic"
    if "grok" in ml:
        return "xai"
    if "gpt" in ml or "o3" in ml or "terra" in ml or "sol" in ml or "luna" in ml:
        return "openai"
    return "google"


def record_model_outcome(model: str, ok: bool, exc: Optional[BaseException] = None) -> None:
    from app.core.model_registry import model_registry
    from app.routing import route_stats
    route_stats.record_outcome(model, ok)
    provider = provider_of(model)
    if ok:
        model_registry.record_success(provider, model)
        return
    code = getattr(exc, "status_code", None) or getattr(exc, "status", None) or 500
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = 500
    model_registry.record_failure(provider, model, error_code=code)


async def _first_token(prompt: str, system_prompt: str, candidate: str, response_json: bool):
    """Start one model's stream and wait for its first chunk. Returns (stream, first, ms) or (stream, None, ms)
    for an empty answer. Raises whatever the provider raised."""
    t = time.perf_counter()
    stream = stream_llm(prompt, system_prompt, model=candidate, response_json=response_json)
    try:
        first = await stream.__anext__()
    except StopAsyncIteration:
        return stream, None, (time.perf_counter() - t) * 1000.0
    return stream, first, (time.perf_counter() - t) * 1000.0


async def _close_quietly(task: "asyncio.Task") -> None:
    """Cancel a losing attempt; if it already produced a first chunk, close its stream. Nothing of it is shown."""
    if not task.done():
        task.cancel()
    try:
        res = await task
    except BaseException:
        return
    try:
        await res[0].aclose()
    except BaseException:
        pass


async def _hedged_first_token(prompt: str, system_prompt: str, primary: str, backup: str, hedge_ms: int,
                              response_json: bool):
    """R7 hedging, before any visible output: start the primary; if it has no first token by hedge_ms, start the
    backup too. The first to produce a token wins; the other is cancelled and never shown.
    Returns (winner, stream, first, ms, failures, started) where failures lists (model, exc) for attempts that
    raised, winner is None when both failed, and started says whether the backup was actually called."""
    from app.core.telemetry import metrics_registry
    tasks = {asyncio.ensure_future(_first_token(prompt, system_prompt, primary, response_json)): primary}
    failures: List[Tuple[str, BaseException]] = []
    done, _ = await asyncio.wait(set(tasks), timeout=hedge_ms / 1000.0)
    started = False
    if not done:
        metrics_registry.incr("llm.hedge_started")
        started = True
        tasks[asyncio.ensure_future(_first_token(prompt, system_prompt, backup, response_json))] = backup
    elif next(iter(done)).exception() is not None:
        # The primary failed before the hedge time: the backup is simply the next failover, start it now.
        tasks[asyncio.ensure_future(_first_token(prompt, system_prompt, backup, response_json))] = backup
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                model = tasks[t]
                exc = t.exception()
                if exc is not None:
                    failures.append((model, exc))
                    continue
                stream, first, ms = t.result()
                for other in pending:
                    await _close_quietly(other)
                for other in done:
                    if other is not t and other.exception() is None:
                        await _close_quietly(other)
                if model == backup:
                    metrics_registry.incr("llm.hedge_won")
                return model, stream, first, ms, failures, started
        return None, None, None, 0.0, failures, started
    except BaseException:
        for t in tasks:
            await _close_quietly(t)
        raise


# Room left for the answer when checking a prompt against a model's context window.
OUTPUT_RESERVE_TOKENS = 2048
DEFAULT_CONTEXT_WINDOW = 128000


def _prompt_tokens(prompt: str, system_prompt: str) -> int:
    from app.core.tokens import count_tokens
    return count_tokens(prompt or "") + count_tokens(system_prompt or "")


def _fits_context(model: str, prompt_tokens: int) -> bool:
    """True when the prompt plus room for the answer fits the model's context window (registry, else 128k)."""
    from app.core.model_registry import model_registry
    meta = model_registry.get_model(model) if model else None
    window = int(getattr(meta, "context_window", 0) or DEFAULT_CONTEXT_WINDOW)
    return prompt_tokens + OUTPUT_RESERVE_TOKENS <= window


def _filter_by_context(models: List[str], prompt: str, system_prompt: str) -> List[str]:
    """Drop models whose context window can't hold this prompt, before any provider call (no wasted 400s)."""
    from app.core.telemetry import metrics_registry
    n = _prompt_tokens(prompt, system_prompt)
    kept = [m for m in models if _fits_context(m, n)]
    if len(kept) < len(models):
        metrics_registry.incr("llm.skipped_context_window", len(models) - len(kept))
    return kept


async def stream_llm_with_failover(prompt: str, system_prompt: str, model: Optional[str] = None,
                                   response_json: bool = False, task: Optional[str] = None,
                                   chain: Optional[List[str]] = None, route_ctx: Optional[Any] = None):
    """Like stream_llm, but if a model fails BEFORE its first token, the next healthy provider's model
    starts the answer instead. Once a token has been yielded the model is fixed for this generation;
    a later failure raises LLMStreamInterruptedError (never splices a second model into one answer).
    `task` (R7) tells the router what this call is; `chain` lets a caller pass a plan it already routed.
    With hedging on, a live answer whose primary is slow races its first backup (first token wins)."""
    from app.core.telemetry import metrics_registry, span_tracer
    last_exc: Optional[BaseException] = None
    t0 = time.perf_counter()
    # A span is recorded by hand: a ContextVar set inside an async generator would leak into the consumer.
    start_ns = time.time_ns()
    parent = span_tracer.current_span_id()
    trace = span_tracer.current_trace_id()
    attrs: Dict[str, Any] = {"llm.requested_model": model or "", "llm.failovers": 0, "llm.chunks": 0}
    status = "error"
    try:
        if not chain:
            extra: Dict[str, Any] = {"route_ctx": route_ctx} if route_ctx is not None else {}
            chain = (failover_model_chain(model, system_prompt, task=task, **extra) if task
                     else failover_model_chain(model, system_prompt, **extra)) or [model or ""]
        from app.core.model_registry import model_registry as _registry
        remaining = _filter_by_context(list(chain), prompt, system_prompt)
        if not remaining:
            metrics_registry.incr("llm.prompt_too_large")
            attrs["llm.error"] = "PromptTooLarge"
            raise LLMUnavailableError("The prompt is larger than every available model's context window")
        hedge_ms = getattr(chain, "hedge_after_ms", None)

        def _claim_next() -> None:
            # B.8: skip (without counting a failure) a model whose half-open probe is already running elsewhere.
            while remaining and remaining[0] and not _registry.begin_attempt(provider_of(remaining[0]), remaining[0]):
                metrics_registry.incr("routing.probe_skipped")
                remaining.pop(0)

        while remaining:
            _claim_next()
            if not remaining:
                break
            if (hedge_ms and len(remaining) >= 2 and attrs["llm.failovers"] == 0 and "llm.hedge_armed" not in attrs
                    and (not remaining[1] or _registry.begin_attempt(provider_of(remaining[1]), remaining[1]))):
                attrs["llm.hedge_armed"] = True
                primary, backup = remaining[0], remaining[1]
                remaining = remaining[2:]
                winner, stream, first, cand_ms, failures, started = await _hedged_first_token(
                    prompt, system_prompt, primary, backup, int(hedge_ms), response_json)
                if started:
                    # "hedged" = the backup really raced the primary (the SLO's hedge rate), not just armed.
                    attrs["llm.hedged"] = True
                    if route_ctx is not None:
                        route_ctx.hedged = True
                for failed_model, exc in failures:
                    last_exc = exc
                    record_model_outcome(failed_model, ok=False, exc=exc)
                    metrics_registry.incr("llm.failover_before_first_token")
                    attrs["llm.failovers"] += 1
                if winner is None:
                    continue
                candidate = winner
            else:
                candidate = remaining.pop(0)
                try:
                    stream, first, cand_ms = await _first_token(prompt, system_prompt, candidate, response_json)
                except (LLMUnavailableError, Exception) as exc:
                    last_exc = exc
                    record_model_outcome(candidate, ok=False, exc=exc)
                    logger.warning(f"[LLM] {candidate} failed before first token ({type(exc).__name__}); trying next provider")
                    metrics_registry.incr("llm.failover_before_first_token")
                    attrs["llm.failovers"] += 1
                    continue
            attrs["llm.model"] = candidate
            attrs["llm.provider"] = provider_of(candidate) if candidate else ""
            if route_ctx is not None:
                route_ctx.model_used = candidate
            if first is None:
                record_model_outcome(candidate, ok=True)
                status = "ok"
                return
            record_model_outcome(candidate, ok=True)
            first_ms = (time.perf_counter() - t0) * 1000.0
            from app.routing import route_stats
            # Per-model first-token time counts from this model's own start, not earlier failed attempts.
            route_stats.record_ttft(candidate, cand_ms)
            metrics_registry.observe("llm.first_token_ms", first_ms)
            attrs["llm.first_token_ms"] = round(first_ms, 1)
            attrs["llm.chunks"] += 1
            yield first
            async for chunk in stream:
                attrs["llm.chunks"] += 1
                yield chunk
            gen_ms = (time.perf_counter() - t0) * 1000.0
            metrics_registry.observe("llm.generation_ms", gen_ms)
            attrs["llm.generation_ms"] = round(gen_ms, 1)
            status = "ok"
            return
        metrics_registry.incr("llm.unavailable")
        attrs["llm.error"] = "LLMUnavailableError"
        raise LLMUnavailableError("All configured LLM providers are unavailable") from last_exc
    except (asyncio.CancelledError, GeneratorExit):
        status = "cancelled"
        raise
    except BaseException as exc:
        attrs.setdefault("llm.error", type(exc).__name__)
        if attrs.get("llm.first_token_ms") is not None and attrs.get("llm.model"):
            # B.5: a stream that broke after its first token is a bad answer for that model.
            if route_ctx is not None:
                route_ctx.interrupted = True
            from app.routing import route_stats
            from app.routing.stats import SIGNAL_BAD
            route_stats.record_signal(attrs["llm.model"], getattr(route_ctx, "question_type", "any") or "any",
                                      SIGNAL_BAD)
        raise
    finally:
        span_tracer.record_span("llm.stream", start_ns, time.time_ns(), status=status, attributes=attrs,
                                parent_span_id=parent, trace_id=trace)
        _log_route_decision(chain or [], model, system_prompt, attrs, status, trace, route_ctx)


def _log_route_decision(chain: List[str], requested: Optional[str], system_prompt: str,
                        attrs: Dict[str, Any], status: str, trace_id: Optional[str],
                        route_ctx: Optional[Any] = None) -> None:
    """Queue one route_decisions row (model ids, reason codes and timings only; never content)."""
    try:
        from app.routing import decision_log, task_from_prompt
        reasons = tuple(getattr(chain, "reasons", ()) or ())
        answered = attrs.get("llm.first_token_ms") is not None   # a model actually produced tokens
        decision_log.record(
            trace_id=trace_id or None,
            task=getattr(chain, "task", "") or task_from_prompt(system_prompt, requested or ""),
            routing_mode="smart" if settings.SMART_ROUTING_ENABLED else "legacy",
            policy_version=getattr(chain, "policy_version", "") or None,
            requested_model=requested or None,
            chain=",".join(m for m in chain if m) or None,
            reasons=",".join(reasons) or None,
            model_used=(attrs.get("llm.model") or None) if answered else None,
            provider=(attrs.get("llm.provider") or None) if answered else None,
            failovers=int(attrs.get("llm.failovers") or 0),
            first_token_ms=attrs.get("llm.first_token_ms"),
            status=status,
            question_type=getattr(route_ctx, "question_type", None) or None,
            hedged=bool(attrs.get("llm.hedged")),
        )
    except Exception as exc:   # logging must never break an answer
        logger.debug(f"[Routing] decision not logged ({type(exc).__name__})")


@dataclass
class _Attempt:
    """One (provider, model) try on the answer path (LLD #41). Plans are built by _attempt_plan."""
    provider: str                      # adapter name: google | openai | anthropic | groq | xai
    model: str
    temperature: Optional[float]       # None = not sent
    response_json: bool = False
    stream: bool = True                # streaming path: False = one complete response, yielded once (xAI)
    primary: bool = False
    after_primary_error: bool = False  # only tried if the primary attempt was made and raised


@dataclass
class _AttemptPlan:
    attempts: List[_Attempt]
    exhausted_message: str             # ValueError text for throw_on_error when nothing answered
    reraise_primary: bool = False      # throw_on_error re-raises the primary's own error instead


def _openai_backup() -> str:
    """The OpenAI model every OpenAI backup uses (GPT 6 Terra)."""
    return "gpt-6.1-terra"


def _openai_fallback_for(model_lower: str, provider: str) -> str:
    if provider == "anthropic":
        return "gpt-4o" if ("sonnet" in model_lower or "fable" in model_lower) else _openai_backup()
    if provider == "xai":
        return "gpt-4o" if "mini" not in model_lower else _openai_backup()
    return _openai_backup()


def _attempt_plan(model: str, response_json: bool, temperature: float, streaming: bool) -> _AttemptPlan:
    """Ordered provider attempts for one resolved model. Rules only (no LLM picks the LLM). This keeps
    the per-provider fallbacks the answer path has always used; changing which models are tried is
    LLD #42 (on hold). Streaming always uses temperature 0.3, as before."""
    ml = model.lower()
    provider = provider_of(model)
    t = 0.3 if streaming else temperature
    groq_default = settings.GROQ_MODEL or "openai/gpt-oss-120b"

    if provider == "groq":
        return _AttemptPlan([
            _Attempt("groq", model, t, response_json, primary=True),
            _Attempt("openai", _openai_backup(), t, response_json and not streaming),
        ], "Groq API not available and failover exhausted.")

    if provider == "anthropic":
        return _AttemptPlan([
            _Attempt("anthropic", model, None, False, primary=True),
            _Attempt("openai", _openai_fallback_for(ml, "anthropic"), t, response_json and not streaming),
        ], "Anthropic API not available and failover exhausted.")

    if provider == "xai":
        # xAI is called without streaming on both paths; its result is yielded as one chunk.
        return _AttemptPlan([
            _Attempt("xai", model, 0.3, response_json, stream=False, primary=True),
            _Attempt("openai", _openai_fallback_for(ml, "xai"), t, response_json, stream=False),
        ], "xAI (Grok) API not available and failover exhausted.")

    if provider == "openai":
        primary_t = None if ml.startswith("o") else t
        attempts = [_Attempt("openai", model, primary_t, response_json, primary=True)]
        fallback_m = _openai_backup() if (streaming or "luna" in ml or "mini" in ml) else "gpt-4o"
        if model != fallback_m:
            attempts.append(_Attempt("openai", fallback_m, t, response_json and not streaming))
        return _AttemptPlan(attempts, "OpenAI API Key or Client not configured.", reraise_primary=True)

    # Google Gemini, with Groq then OpenAI behind it.
    gemini_model = model if model else settings.GEMINI_MODEL
    rj_fb = response_json and not streaming
    if streaming and is_gemini_disabled():
        return _AttemptPlan([
            _Attempt("groq", groq_default, t, False),
            _Attempt("openai", _openai_backup(), t, False),
        ], "Gemini Client not configured (no key).")
    after = not streaming or get_gemini_client() is not None
    return _AttemptPlan([
        _Attempt("google", gemini_model, t, response_json, primary=True),
        _Attempt("groq", groq_default, t, rj_fb, after_primary_error=after),
        _Attempt("openai", _openai_backup(), t, rj_fb, after_primary_error=after),
    ], "Gemini Client not configured (no key).", reraise_primary=True)


def _request(prompt: str, system_prompt: str, att: _Attempt):
    from app.services.llm_adapter import LLMRequest
    return LLMRequest(
        prompt=prompt, system_prompt=system_prompt, model_id=att.model,
        temperature=att.temperature, response_json=att.response_json, timeout_s=None,
    )


def _runnable(att: _Attempt, primary_error: Optional[BaseException], skip_cooling: bool = False):
    """The attempt's adapter, or None if this attempt is skipped (not configured / gated on an error /
    cooling down after a rate limit, when the plan still has a healthy attempt)."""
    from app.services.llm_adapter import get_llm_adapter
    if att.after_primary_error and primary_error is None:
        return None
    if skip_cooling and not _attempt_healthy(att):
        logger.info(f"[LLM] skipping {att.provider} {att.model}: cooling down after recent failures")
        return None
    adapter = get_llm_adapter(att.provider)
    return adapter if adapter.is_configured() else None


def _attempt_healthy(att: _Attempt) -> bool:
    from app.core.model_registry import model_registry
    return model_registry.is_model_healthy(att.provider, att.model)


def _plan_has_healthy(plan: "_AttemptPlan") -> bool:
    """Skip cooling attempts only while another attempt in the plan is healthy; if all are cooling, try them."""
    return any(_attempt_healthy(a) for a in plan.attempts)


def _http_status(exc: BaseException) -> Optional[int]:
    code = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _note_attempt_failure(att: _Attempt, exc: BaseException) -> None:
    """Record a rate limit (429) against the exact model that hit it, so the next answer skips it instead
    of paying the round trip again. Other errors are left to the caller's outcome accounting."""
    if _http_status(exc) != 429 and "RateLimit" not in type(exc).__name__:
        return
    from app.core.model_registry import model_registry
    retry_after: Optional[float] = None
    try:
        headers = getattr(getattr(exc, "response", None), "headers", None) or {}
        ra = headers.get("retry-after") if hasattr(headers, "get") else None
        retry_after = float(ra) if ra else None
    except (TypeError, ValueError):
        retry_after = None
    quota = "insufficient_quota" in str(getattr(exc, "code", "") or "")
    model_registry.record_failure(att.provider, att.model, error_code=429,
                                  retry_after=retry_after, quota_exhausted=quota)


async def call_llm(prompt: str, system_prompt: str, model: Optional[str] = None, response_json: bool = False, throw_on_error: bool = False, temperature: float = 0.3) -> str:
    """One complete answer through the provider adapters (LLD #41), trying the plan's attempts in order."""
    model = resolve_model_by_task(model, system_prompt)
    if not model:
        if throw_on_error:
            raise ValueError("No LLM API keys configured.")
        logger.warning("No LLM keys configured.")
        return fallback_answer(prompt)

    plan = _attempt_plan(model, response_json, temperature, streaming=False)
    primary_error: Optional[BaseException] = None
    log_file = None
    skip_cooling = _plan_has_healthy(plan)
    n_prompt = _prompt_tokens(prompt, system_prompt)
    for att in plan.attempts:
        if not _fits_context(att.model, n_prompt):
            from app.core.telemetry import metrics_registry
            metrics_registry.incr("llm.skipped_context_window")
            continue
        adapter = _runnable(att, primary_error, skip_cooling)
        if adapter is None:
            continue
        if att.primary:
            log_file = log_prompt(provider=att.provider, model=att.model, system_prompt=system_prompt, user_prompt=prompt,
                                  response_json=response_json, temperature=att.temperature or 0.0, stream=False)
        try:
            resp = await adapter.generate(_request(prompt, system_prompt, att))
        except Exception as exc:
            if att.primary:
                primary_error = exc
            _note_attempt_failure(att, exc)
            logger.error(f"[LLM] {att.provider} {att.model} failed ({type(exc).__name__}); trying next attempt")
            if log_file:
                log_response(log_file, error=str(exc))
            continue
        if log_file:
            log_response(log_file, response_text=resp.text)
        return resp.text

    if throw_on_error:
        if plan.reraise_primary and primary_error is not None:
            raise primary_error
        raise ValueError(plan.exhausted_message)
    return fallback_answer(prompt)

async def call_gemini(prompt: str, system_prompt: str, response_json: bool = False, model: Optional[str] = None) -> str:
    return await call_llm(prompt=prompt, system_prompt=system_prompt, model=model, response_json=response_json)

async def stream_llm(prompt: str, system_prompt: str, model: Optional[str] = None, response_json: bool = False):
    """Streamed answer through the provider adapters (LLD #41). Once any token reached the caller, a
    failure raises LLMStreamInterruptedError: another provider/model is never spliced into the same stream
    (a provider switch after visible output must be a new generation_version)."""
    model = resolve_model_by_task(model, system_prompt)
    if not model:
        yield fallback_answer(prompt)
        return

    plan = _attempt_plan(model, response_json, 0.3, streaming=True)
    primary_error: Optional[BaseException] = None
    emitted = False
    skip_cooling = _plan_has_healthy(plan)
    for att in plan.attempts:
        adapter = _runnable(att, primary_error, skip_cooling)
        if adapter is None:
            continue
        if att.primary:
            log_prompt(provider=att.provider, model=att.model, system_prompt=system_prompt, user_prompt=prompt,
                       response_json=response_json, temperature=att.temperature or 0.0, stream=att.stream)
        req = _request(prompt, system_prompt, att)
        try:
            if att.stream:
                async for chunk in adapter.stream(req):
                    emitted = True
                    yield chunk
            else:
                resp = await adapter.generate(req)
                emitted = True
                yield resp.text
            return
        except Exception as exc:
            if emitted:
                raise LLMStreamInterruptedError("LLM stream failed after visible output") from exc
            if att.primary:
                primary_error = exc
            _note_attempt_failure(att, exc)
            logger.error(f"[LLM] {att.provider} {att.model} stream failed ({type(exc).__name__}); trying next attempt")

    yield fallback_answer(prompt)

async def generate_resume_summaries(parsed_content: str) -> dict:
    import json
    prompt = f"""
Analyze the following parsed resume content and generate 5 distinct sections in JSON format:
1. "introduction": A comprehensive and natural speakable introduction (about 2-3 paragraphs) as if the candidate is answering the question: "Tell me about yourself" or "Introduce yourself" during an interview. Keep it engaging, professional, and detailed.
2. "professional_summary": A professional high-level summary of the candidate's core expertise, roles, and achievements.
3. "career_journey": A detailed walk-through of the candidate's career progression, highlighting their growth, transitions, and key experiences.
4. "strengths": A summary of their top technical and soft skills and match strengths.
5. "project_summary": A detailed summary of key projects, technologies used, and outcomes achieved.

CRITICAL REQUIREMENT: You MUST write ALL 5 sections (including introduction, professional_summary, career_journey, strengths, and project_summary) in the FIRST-PERSON perspective using 'I', 'my', 'me', 'myself' as if written/spoken directly by the candidate. NEVER use the candidate's name or third-person pronouns ('he', 'she', 'his', 'her', 'him', 'them') to describe the candidate.

You must respond with ONLY a valid raw JSON object matching this schema. Do not include markdown wrappers (like ```json), labels, or headers in your response.

Schema:
{{
  "introduction": "...",
  "professional_summary": "...",
  "career_journey": "...",
  "strengths": "...",
  "project_summary": "..."
}}

Resume Content:
{parsed_content}
"""
    system_prompt = (
        "You are an expert recruiter and candidate profile writer. "
        "You write high-quality, professional, and extremely natural candidate summaries and speakable introductions. "
        "Write ALL sections (introduction, professional_summary, career_journey, strengths, and project_summary) "
        "exclusively in the FIRST-PERSON perspective ('I', 'my', 'me', 'myself') as if written or spoken directly by the candidate. "
        "Do NOT use robotic openings or AI conversational fillers like 'Certainly', 'Sure', 'Absolutely', or 'My name is [Your Name]'. "
        "Start directly and naturally (e.g. 'I am a software engineer with...'). "
        "Ensure it sounds conversational, professional, and human."
    )
    
    try:
        raw_resp = await call_llm(
            prompt=prompt,
            system_prompt=system_prompt,
            model="gpt-4.1-mini",
            throw_on_error=True,
            temperature=0.3
        )
        cleaned = raw_resp.strip()
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
        data = json.loads(cleaned)
        return {
            "introduction": data.get("introduction", ""),
            "professional_summary": data.get("professional_summary", ""),
            "career_journey": data.get("career_journey", ""),
            "strengths": data.get("strengths", ""),
            "project_summary": data.get("project_summary", "")
        }
    except Exception as e:
        logger.error(f"Error generating resume summaries: {e}")
        return {
            "introduction": "",
            "professional_summary": "",
            "career_journey": "",
            "strengths": "",
            "project_summary": ""
        }

async def extract_latest_question(text: str, model: Optional[str] = None) -> str:
    import re
    text_clean = text.strip()
    if not text_clean:
        return ""
        
    # If the text is short (< 15 words), it is likely already just the question.
    if len(text_clean.split()) < 15:
        return text_clean
        
    system_prompt = (
        "You are an expert interviewer. Your task is to identify and extract only the latest actual question "
        "being asked by the interviewer from the provided transcript. Ignore irrelevant talk, noise, "
        "or filler words. Return ONLY the clean, clear question text itself. Do not include any preambles, "
        "explanations, or markdown formatting."
    )
    try:
        # Use a fast model for this extraction task
        model_to_use = model if (model and not is_auto_model(model)) else (settings.OPENAI_MODEL or "gpt-6-luna")
        extracted = await call_llm(
            prompt=text_clean,
            system_prompt=system_prompt,
            model=model_to_use,
            throw_on_error=True,
            temperature=0.0
        )
        extracted = extracted.strip()
        if extracted:
            return extracted
    except Exception as e:
        logger.warning(f"Failed to extract question using LLM, using fallback heuristic: {e}")
        
    # Fallback heuristic: take the last 2 sentences
    sentences = re.split(r'(?<=[.?!])\s+', text_clean)
    if len(sentences) <= 1:
        return text_clean
    return " ".join(sentences[-2:])


