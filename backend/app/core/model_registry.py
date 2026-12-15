import asyncio
import random
import time
import logging
from contextlib import asynccontextmanager
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field

logger = logging.getLogger("roundmate.model_registry")

_KNOWN_PROVIDERS = {"openai", "google", "anthropic", "groq", "xai"}

COOLDOWNS_KEY = "rm:routing:cooldowns:v1"   # shared across instances (B.7): {"p:<provider>"|"m:<provider>:<model>": until}
PROBE_TIMEOUT_S = 60.0                      # a half-open probe that never reports back frees the slot after this

@dataclass
class ModelMetadata:
    id: str
    provider: str
    real_api_model: str
    display_name: str
    context_window: int = 128000
    supports_streaming: bool = True
    supports_vision: bool = False
    cost_per_m_in: float = 0.15
    cost_per_m_out: float = 0.60
    recommended_rank: int = 99

class ModelRegistry:
    """
    Centralized Model Registry and Granular Circuit Breaker.
    Tracks model-level and provider-level health, Retry-After cooldowns,
    and dynamically routes to the healthiest available alternative.
    """
    def __init__(self):
        self._registry: Dict[str, ModelMetadata] = {}
        self._model_cooldowns: Dict[str, float] = {}      # f"{provider}:{model}" -> cooldown timestamp
        self._provider_cooldowns: Dict[str, float] = {}   # provider -> cooldown timestamp
        self._model_failures: Dict[str, int] = {}
        self._provider_failures: Dict[str, int] = {}
        self._provider_semaphores: Dict[str, asyncio.Semaphore] = {}
        self._provider_concurrency_limits: Dict[str, int] = {
            "openai": 20,
            "google": 30,
            "anthropic": 15,
            "groq": 25,
        }
        self._failure_threshold = 3
        self._default_cooldown_seconds = 30.0
        # Repeated 429s on one model back off further each time (30 s, 60 s, 2 min ... up to 15 min), so a
        # model that stays rate-limited is not tried first on every answer; a success resets the streak.
        self._rate_limit_streak: Dict[str, int] = {}
        self._max_rate_limit_cooldown_seconds = 900.0
        self._disabled: set = set()  # real_api_model ids switched off in llm_model_registry (is_active=false)
        # B.8 half-open circuits. A key ("p:<provider>" or "m:<provider>:<model>") stays in _tripped after its
        # cooldown ends until a probe succeeds; meanwhile only one real request at a time may go through.
        self._tripped: Dict[str, float] = {}     # key -> last cooldown length (s)
        self._probing: Dict[str, float] = {}     # key -> when its probe started
        self._live_eligible: Optional[set] = None   # B.11: real ids allowed in Auto live answers (None = in-code list)
        self._tier_priors: Dict[str, float] = {}    # B.11: quality tier per real id from the registry table
        self._last_sync_fingerprint: Optional[tuple] = None   # last registry sync outcome (log only on change)
        # Admin model catalog (model_catalog table): provider per real model id, and which real ids Auto may use.
        self._catalog_providers: Dict[str, str] = {}
        self._catalog_auto: set = set()
        self._init_default_models()

    def _init_default_models(self):
        models = [
            ModelMetadata(
                id="gemini-4-carbon",
                provider="google",
                real_api_model="gemini-3.8-flash",
                display_name="Gemini 4 Carbon (Recommended)",
                context_window=1000000,
                cost_per_m_in=0.075,
                cost_per_m_out=0.30,
                recommended_rank=1
            ),
            ModelMetadata(
                id="gpt-6.3-astra",
                provider="openai",
                real_api_model="gpt-6.1-terra",
                display_name="GPT-6.3 Astra",
                context_window=128000,
                cost_per_m_in=2.50,
                cost_per_m_out=10.00,
                recommended_rank=2
            ),
            ModelMetadata(
                id="gemini-3.8-flash",
                provider="google",
                real_api_model="gemini-3.5-flash-lite",
                display_name="Gemini 3.8 Flash (Ultra-Fast)",
                context_window=1000000,
                cost_per_m_in=0.075,
                cost_per_m_out=0.30,
                recommended_rank=3
            ),
            ModelMetadata(
                id="claude-fable-5.2",
                provider="anthropic",
                real_api_model="claude-sonnet-5-5",
                display_name="Claude Fable 5.2 (High Reasoning)",
                context_window=200000,
                cost_per_m_in=3.00,
                cost_per_m_out=15.00,
                recommended_rank=4
            ),
            ModelMetadata(
                id="gpt-6.2-sol",
                provider="openai",
                real_api_model="gpt-6-luna",
                display_name="GPT-6.2 Sol",
                context_window=128000,
                cost_per_m_in=0.15,
                cost_per_m_out=0.60,
                recommended_rank=5
            ),
            ModelMetadata(
                id="claude-opus-5-5",
                provider="anthropic",
                real_api_model="claude-haiku-5-5",
                display_name="Claude Opus 5.5",
                context_window=200000,
                cost_per_m_in=0.25,
                cost_per_m_out=1.25,
                recommended_rank=6
            ),
            ModelMetadata(
                id="openai/gpt-oss-20b",
                provider="groq",
                real_api_model="openai/gpt-oss-120b",
                display_name="Groq LPU (GPT-OSS 120B)",
                context_window=128000,
                cost_per_m_in=0.10,
                cost_per_m_out=0.30,
                recommended_rank=7
            )
        ]
        for m in models:
            self._registry[m.id] = m

    def get_model(self, model_id: str) -> Optional[ModelMetadata]:
        return self._registry.get(model_id) or next(
            (m for m in self._registry.values() if m.real_api_model == model_id), None
        )

    def apply_catalog(self, rows: List[Any]) -> int:
        """Admin model catalog -> registry. Each active row registers its alias (the name the apps send) as a
        mapping to the provider's model id, records that model's provider, and (in_auto) lets Auto use it.
        Inactive rows are only hidden from the pickers: their alias keeps resolving, so saved choices still work.
        Rows with an unknown provider or empty ids are ignored. Returns how many rows were applied."""
        providers: Dict[str, str] = {}
        auto: set = set()
        applied = 0
        for r in rows:
            alias = (getattr(r, "alias", "") or "").strip()
            real = (getattr(r, "real_model_id", "") or "").strip()
            provider = (getattr(r, "provider", "") or "").strip()
            if not alias or not real or provider not in _KNOWN_PROVIDERS:
                continue
            if not getattr(r, "is_active", True):
                continue
            base = self.get_model(real)
            self._registry[alias] = ModelMetadata(
                id=alias, provider=provider, real_api_model=real,
                display_name=getattr(r, "display_name", "") or alias,
                context_window=base.context_window if base else 128000,
                supports_streaming=base.supports_streaming if base else True,
                supports_vision=base.supports_vision if base else False,
                cost_per_m_in=base.cost_per_m_in if base else 0.15,
                cost_per_m_out=base.cost_per_m_out if base else 0.60,
                recommended_rank=int(getattr(r, "sort_order", 99) or 99),
            )
            providers[real] = provider
            if getattr(r, "in_auto", False):
                auto.add(real)
            applied += 1
        self._catalog_providers = providers
        self._catalog_auto = auto
        return applied

    def catalog_provider(self, real_model_id: str) -> Optional[str]:
        """Provider an admin set for this provider model id in the catalog, if any."""
        return self._catalog_providers.get(real_model_id)

    def catalog_auto_models(self) -> set:
        """Provider model ids the catalog lets Auto route to."""
        return set(self._catalog_auto)

    def estimate_cost(self, model_id: str, prompt_tokens: int, completion_tokens: int) -> Optional[float]:
        """USD cost from registry pricing (DB-backed when synced). None if the model is unknown."""
        meta = self.get_model(model_id)
        if meta is None:
            return None
        return (prompt_tokens * meta.cost_per_m_in + completion_tokens * meta.cost_per_m_out) / 1_000_000

    async def sync_with_db(self, db) -> Dict[str, int]:
        """LLD #42: the llm_model_registry table is the source of truth for models and prices.

        - Empty table: seeded from the in-code defaults (so ops can then edit prices/availability in SQL).
        - Active rows: override context window, streaming support and per-1M prices (or add new models).
        - Inactive rows: the model is treated as unhealthy and never routed to.
        Rows with an unknown provider or empty id are ignored (validated, never trusted blindly)."""
        from sqlalchemy import select
        from app.db.models import LLMModelRegistryRecord

        rows = (await db.execute(select(LLMModelRegistryRecord))).scalars().all()
        seeded = 0
        if not rows:
            seen = set()
            for m in self._registry.values():
                if m.real_api_model in seen:
                    continue
                seen.add(m.real_api_model)
                db.add(LLMModelRegistryRecord(
                    provider=m.provider, model_id=m.real_api_model, supports_streaming=m.supports_streaming,
                    context_window=m.context_window, input_cost_per_1m=m.cost_per_m_in,
                    output_cost_per_1m=m.cost_per_m_out, is_active=True,
                ))
                seeded += 1
            await db.commit()
            rows = (await db.execute(select(LLMModelRegistryRecord))).scalars().all()

        applied = disabled = ignored = 0
        self._disabled = set()
        eligible: set = set()
        any_flag = False
        tiers: Dict[str, float] = {}
        for r in rows:
            if not r.model_id or r.provider not in _KNOWN_PROVIDERS:
                ignored += 1
                continue
            flag = getattr(r, "live_eligible", None)
            if flag is not None:
                any_flag = True
                if flag and r.is_active:
                    eligible.add(r.model_id)
            tier = getattr(r, "tier_prior", None)
            if tier is not None and 0.0 <= float(tier) <= 1.0:
                tiers[r.model_id] = float(tier)
            if not r.is_active:
                self._disabled.add(r.model_id)
                disabled += 1
                continue
            meta = self.get_model(r.model_id)
            if meta is None:
                meta = ModelMetadata(id=r.model_id, provider=r.provider, real_api_model=r.model_id, display_name=r.model_id)
                self._registry[r.model_id] = meta
            meta.context_window = r.context_window
            meta.supports_streaming = r.supports_streaming
            meta.cost_per_m_in = r.input_cost_per_1m
            meta.cost_per_m_out = r.output_cost_per_1m
            applied += 1
        catalog_applied = 0
        try:
            from app.db.models import ModelCatalogEntry
            catalog_rows = (await db.execute(select(ModelCatalogEntry))).scalars().all()
            catalog_applied = self.apply_catalog(list(catalog_rows))
        except Exception as exc:     # table missing on an old database: keep the in-code names
            logger.debug(f"[ModelRegistry] model catalog not loaded ({type(exc).__name__})")
        # B.11: live_eligible set on any row = the registry decides Auto's live candidates; all NULL = in-code list.
        self._live_eligible = eligible if any_flag else None
        self._tier_priors = tiers
        # The refresh loop runs every minute: log at INFO only on the first sync and when the outcome changed
        # (counts, switched-off models, Auto's live list, tiers), so an unchanged table adds no log lines.
        fingerprint = (seeded, applied, disabled, ignored, catalog_applied, tuple(sorted(self._catalog_providers.items())),
                       tuple(sorted(self._catalog_auto)), tuple(sorted(self._disabled)),
                       tuple(sorted(eligible)) if any_flag else None, tuple(sorted(tiers.items())))
        changed = fingerprint != self._last_sync_fingerprint
        self._last_sync_fingerprint = fingerprint
        (logger.info if changed else logger.debug)(
            f"[ModelRegistry] synced with DB: seeded={seeded} applied={applied} disabled={disabled} ignored={ignored} "
            f"live_eligible={len(eligible) if any_flag else 'code'} tiers={len(tiers)} catalog={catalog_applied}")
        return {"seeded": seeded, "applied": applied, "disabled": disabled, "ignored": ignored}

    # ── half-open circuits (B.8) ──────────────────────────────────────────────────────────────────────────
    def _cool(self, key: str, seconds: float) -> None:
        """Open a circuit. If its probe just failed, the cooldown doubles (capped), so a still-broken provider
        isn't retried by every request when the cooldown ends."""
        if key in self._probing and seconds < 86400.0:
            seconds = min(max(seconds, 2.0 * self._tripped.get(key, seconds)), self._max_rate_limit_cooldown_seconds)
        self._probing.pop(key, None)
        self._tripped[key] = seconds
        until = time.time() + seconds
        if key.startswith("p:"):
            self._provider_cooldowns[key[2:]] = until
        else:
            self._model_cooldowns[key[2:]] = until

    def _probe_busy(self, key: str, now: float) -> bool:
        started = self._probing.get(key)
        return started is not None and now - started < PROBE_TIMEOUT_S

    def circuit_state(self, provider: str, model_id: str) -> str:
        """closed | open | half_open (cooldown over, waiting for a successful probe)."""
        now = time.time()
        if now < self._provider_cooldowns.get(provider, 0.0) or now < self._model_cooldowns.get(f"{provider}:{model_id}", 0.0):
            return "open"
        if f"p:{provider}" in self._tripped or f"m:{provider}:{model_id}" in self._tripped:
            return "half_open"
        return "closed"

    def begin_attempt(self, provider: str, model_id: str) -> bool:
        """Claim the right to call this model now. False only for a half-open circuit whose single probe is
        already in flight: the caller skips the model (not a failure) and tries the next one."""
        now = time.time()
        keys = [k for k in (f"p:{provider}", f"m:{provider}:{model_id}") if k in self._tripped]
        if any(self._probe_busy(k, now) for k in keys):
            return False
        for k in keys:
            self._probing[k] = now
        return True

    def export_cooldowns(self) -> Dict[str, float]:
        now = time.time()
        out = {f"p:{p}": u for p, u in self._provider_cooldowns.items() if u > now}
        out.update({f"m:{m}": u for m, u in self._model_cooldowns.items() if u > now})
        return out

    def import_cooldowns(self, remote: Any) -> int:
        """Adopt cooldowns another instance saw (only ones that end later than ours). Returns how many."""
        if not isinstance(remote, dict):
            return 0
        now, n = time.time(), 0
        for key, until in remote.items():
            try:
                until = float(until)
            except (TypeError, ValueError):
                continue
            if not isinstance(key, str) or until <= now or key[:2] not in ("p:", "m:") or len(key) < 3:
                continue
            table = self._provider_cooldowns if key.startswith("p:") else self._model_cooldowns
            if until > table.get(key[2:], 0.0):
                table[key[2:]] = min(until, now + 86400.0)
                self._tripped[key] = max(self._tripped.get(key, 0.0), until - now)
                n += 1
        return n

    async def sync_cooldowns(self) -> bool:
        """B.7: exchange open circuits with the other instances through Valkey. Never raises."""
        try:
            from app.cache.redis import redis_cache
            import json as _json
            raw = await redis_cache.get_cached_item(COOLDOWNS_KEY)
            remote = _json.loads(raw) if raw else {}
            self.import_cooldowns(remote)
            mine = self.export_cooldowns()
            now = time.time()
            live_remote = {k: float(v) for k, v in (remote or {}).items()
                           if isinstance(v, (int, float)) and float(v) > now}
            if any(u > live_remote.get(k, 0.0) + 0.5 for k, u in mine.items()) or len(live_remote) != len(remote or {}):
                merged = {**live_remote, **{k: max(u, live_remote.get(k, 0.0)) for k, u in mine.items()}}
                ttl = int(max([60.0] + [u - now for u in merged.values()]))
                await redis_cache.set_cached_item(COOLDOWNS_KEY, _json.dumps(merged, separators=(",", ":")),
                                                  expire_seconds=min(ttl, 86400))
            return True
        except Exception as exc:
            logger.debug(f"[CircuitBreaker] cooldown sync skipped ({type(exc).__name__})")
            return False

    def live_eligible(self) -> Optional[set]:
        """B.11: real model ids the registry allows in Auto live answers, or None (use the in-code list)."""
        return self._live_eligible

    def tier_prior(self, model_id: str) -> Optional[float]:
        return self._tier_priors.get(model_id)

    def is_model_healthy(self, provider: str, model_id: str) -> bool:
        """
        Checks if a model or its upstream provider is currently healthy.
        Separates model-specific quota rate-limits from whole-provider outages.
        A half-open circuit counts as healthy unless its one probe is already in flight (B.8).
        """
        if model_id in self._disabled:
            return False
        now = time.time()
        if any(self._probe_busy(k, now) for k in (f"p:{provider}", f"m:{provider}:{model_id}") if k in self._tripped):
            return False
        # 1. Check if the entire provider is cooling down (e.g. 503 outage or 401 auth failure)
        prov_cooldown = self._provider_cooldowns.get(provider, 0.0)
        if time.time() < prov_cooldown:
            logger.debug(f"[CircuitBreaker] Entire provider '{provider}' is cooling down ({prov_cooldown - time.time():.1f}s remaining)")
            return False

        # 2. Check if this specific model is cooling down (e.g. model-specific 429 Retry-After)
        model_key = f"{provider}:{model_id}"
        model_cooldown = self._model_cooldowns.get(model_key, 0.0)
        if time.time() < model_cooldown:
            logger.debug(f"[CircuitBreaker] Model '{model_key}' is cooling down ({model_cooldown - time.time():.1f}s remaining)")
            return False

        return True

    def record_success(self, provider: str, model_id: str):
        """Resets failure counts on successful execution."""
        model_key = f"{provider}:{model_id}"
        self._model_failures[model_key] = 0
        self._provider_failures[provider] = 0
        self._model_cooldowns.pop(model_key, None)
        self._rate_limit_streak.pop(model_key, None)
        for k in (f"p:{provider}", f"m:{model_key}"):   # a successful probe closes the circuit
            self._tripped.pop(k, None)
            self._probing.pop(k, None)

    def record_failure(
        self,
        provider: str,
        model_id: str,
        error_code: int = 500,
        retry_after: Optional[float] = None,
        quota_exhausted: bool = False,
    ):
        """
        Categorized failure handler:
        - 429: Model-specific quota rate limit -> cools down ONLY this model. Other models on this provider stay healthy.
        - 401: Invalid API credentials -> cools down the entire provider.
        - 5xx: Provider outage / server error -> trips provider circuit breaker after repeated threshold.
        """
        model_key = f"{provider}:{model_id}"
        cooldown_duration = retry_after if retry_after else self._default_cooldown_seconds

        if error_code == 429 and quota_exhausted:
            # The account is out of quota: every model on this key fails the same way until it is topped up.
            self._cool(f"p:{provider}", max(cooldown_duration, self._max_rate_limit_cooldown_seconds))
            logger.warning(f"[CircuitBreaker] Quota exhausted for provider '{provider}'. All its models cooling down.")
        elif error_code == 429:
            # Model-specific quota or rate-limit: cool down ONLY this model, longer each time in a row
            streak = self._rate_limit_streak.get(model_key, 0) + 1
            self._rate_limit_streak[model_key] = streak
            if not retry_after:
                cooldown_duration = min(self._default_cooldown_seconds * (2 ** (streak - 1)),
                                        self._max_rate_limit_cooldown_seconds)
            self._cool(f"m:{model_key}", cooldown_duration)
            logger.warning(
                f"[CircuitBreaker] Model-level 429 rate limit on '{model_key}'. "
                f"Isolated cooldown for {cooldown_duration}s. Other '{provider}' models remain healthy."
            )
        elif error_code == 401:
            # Authentication failure: disable provider
            self._cool(f"p:{provider}", 86400.0)
            logger.error(f"[CircuitBreaker] 401 Unauthorized for provider '{provider}'. Disabled for 24h.")
        else:
            # 5xx Server Error or Connection Timeout: track provider-level failures
            prov_fails = self._provider_failures.get(provider, 0) + 1
            self._provider_failures[provider] = prov_fails
            if prov_fails >= self._failure_threshold:
                self._cool(f"p:{provider}", cooldown_duration)
                cooldown_duration = self._tripped[f"p:{provider}"]
                logger.error(
                    f"[CircuitBreaker] Provider-wide circuit TRIPPED for '{provider}' after {prov_fails} consecutive errors. "
                    f"All models under '{provider}' cooling down for {cooldown_duration}s."
                )
        # A failed probe that didn't re-open the circuit frees the probe slot for the next request.
        for k in (f"p:{provider}", f"m:{model_key}"):
            self._probing.pop(k, None)

    def get_healthiest_alternative(
        self,
        current_model_id: str,
        task_type: str = "live_answer"
    ) -> str:
        """
        Dynamically finds the healthiest available fallback model matching the task,
        skipping all models currently under cooldown.
        """
        candidates = sorted(self._registry.values(), key=lambda x: x.recommended_rank)
        for cand in candidates:
            if cand.id == current_model_id:
                continue
            if self.is_model_healthy(cand.provider, cand.real_api_model):
                return cand.real_api_model
        # If all cooled down, return zero-budget flash
        return "gemini-3.8-flash"

    def select_model(
        self,
        complexity: str = "medium",
        min_context_window: int = 8000,
        max_cost_per_m_out: Optional[float] = None,
        require_vision: bool = False,
    ) -> ModelMetadata:
        """
        LLD v1.3 Item 42: Rules-based model router (zero extra LLM calls).
        Filters by capability, context budget, cost ceiling, and live health.
        """
        eligible = []
        for m in self._registry.values():
            if not self.is_model_healthy(m.provider, m.real_api_model):
                continue
            if m.context_window < min_context_window:
                continue
            if require_vision and not m.supports_vision:
                continue
            if max_cost_per_m_out is not None and m.cost_per_m_out > max_cost_per_m_out:
                continue
            eligible.append(m)

        if not eligible:
            return self._registry["gemini-3.8-flash"]

        if complexity == "low":
            eligible.sort(key=lambda m: (m.cost_per_m_out, m.recommended_rank))
        elif complexity == "high":
            eligible.sort(key=lambda m: m.recommended_rank)
        else:
            eligible.sort(key=lambda m: (m.recommended_rank, m.cost_per_m_out))
        return eligible[0]

    @staticmethod
    def compute_retry_delay_with_jitter(attempt: int, base_s: float = 0.25, max_s: float = 3.0) -> float:
        """Bounded exponential backoff with full jitter for transient provider errors."""
        exp = min(max_s, base_s * (2 ** max(0, attempt)))
        return round(exp * random.uniform(0.5, 1.0), 3)

    @asynccontextmanager
    async def provider_concurrency_guard(self, provider: str, timeout_s: float = 5.0):
        """Enforces per-provider concurrency limits without starving other providers."""
        limit = self._provider_concurrency_limits.get(provider, 20)
        sem = self._provider_semaphores.get(provider)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            self._provider_semaphores[provider] = sem
        await asyncio.wait_for(sem.acquire(), timeout=timeout_s)
        try:
            yield
        finally:
            sem.release()

    @staticmethod
    def requires_new_generation_on_failover(visible_output_started: bool) -> bool:
        """
        LLD v1.3 Item 43 invariant:
        If visible tokens already reached the client, a provider switch MUST create a
        new generation_version and supersede the prior output rather than splicing streams.
        """
        return bool(visible_output_started)

model_registry = ModelRegistry()


async def registry_refresh_loop(interval_s: float = 60.0) -> None:
    """B.11: re-read llm_model_registry every minute, so switching a model's is_active / live_eligible / tier_prior
    in the table takes effect without a deploy. Never raises; keeps the last good copy on error."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            from app.db import database
            if database.SessionLocal is None:
                continue
            async with database.SessionLocal() as db:
                await model_registry.sync_with_db(db)
        except Exception as exc:
            logger.debug(f"[ModelRegistry] refresh skipped ({type(exc).__name__})")
