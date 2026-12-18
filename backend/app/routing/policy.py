"""Scoring for automatic model choice. Pure functions over numbers: deterministic and unit-testable."""
import hashlib
import json
import logging
from dataclasses import dataclass, replace
from typing import Callable, Optional

from app.routing.stats import MIN_OUTCOMES, MIN_SAMPLES, ModelStats

logger = logging.getLogger(__name__)

POLICY_VERSION = "route-2026-12-17.1"

# Quality first, speed second (owner decision 2026-12-14). Lower total is better.
# - Quality is the biggest term: (1 - quality) x W_QUALITY, quality from offline evals, else the built-in tier.
# - Speed is a tie-breaker: at most W_LATENCY (0.5) from the p95 first-token time within the budget, so a quality
#   gap of 0.1 or more always beats a speed gap. Only a model whose *typical* (p50) first token misses the budget
#   is pushed down steeply. A slow tail (p95 over budget, p50 within) is not a reason to give a worse answer:
#   hedging covers it by starting the backup when the primary is late.
# - Errors stay heavy: a failing model sinks whatever its quality.
W_LATENCY = 0.5       # p95 first-token time as a share of the budget, capped at the budget (0..0.5)
W_LATENCY_OVER = 2.0  # per budget-share the p50 is beyond the budget (p50 = 1.5x budget adds 1.0)
W_ERRORS = 2.0        # recent error rate (0..1)
W_QUALITY = 5.0       # (1 - quality): 0.95 vs 0.72 quality = 1.15 apart, more than any within-budget speed gap
W_STATIC = 0.05       # per place in the static order, so a scored model only moves past a clearly worse one
COST_REF_PER_M_OUT = 15.0   # $/M output tokens that counts as "1.0" on the cost scale

# Hedging (live answers only): start the first backup if the primary has no token by this point.
HEDGE_MIN_MS = 400
HEDGE_DEFAULT_MS = 900      # used while the primary has too few samples to know its p95


@dataclass(frozen=True)
class Policy:
    """One set of weights. The live policy is DEFAULT_POLICY; a canary (B.12) overrides some weights for a share
    of sessions and carries its own version, so route_decisions rows tell the two apart."""
    version: str = POLICY_VERSION
    w_quality: float = W_QUALITY
    w_latency: float = W_LATENCY
    w_latency_over: float = W_LATENCY_OVER
    w_errors: float = W_ERRORS
    vary_margin: Optional[float] = None    # None = the ROUTING_VARIATION_MARGIN setting


DEFAULT_POLICY = Policy()
_CANARY_FIELDS = ("w_quality", "w_latency", "w_latency_over", "w_errors", "vary_margin")


def canary_policy(overrides_json: str) -> Optional[Policy]:
    """Policy from ROUTING_CANARY_WEIGHTS (JSON of weight overrides), or None when empty or invalid."""
    if not (overrides_json or "").strip():
        return None
    try:
        raw = json.loads(overrides_json)
        values = {k: float(raw[k]) for k in _CANARY_FIELDS if k in raw}
    except (ValueError, TypeError, AttributeError):
        logger.warning("[Routing] ROUTING_CANARY_WEIGHTS ignored (not a JSON object of numbers)")
        return None
    if not values or any(v < 0 for v in values.values()):
        return None
    tag = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:6]
    return replace(DEFAULT_POLICY, version=f"{POLICY_VERSION}+canary-{tag}", **values)


def in_canary(bucket_key: str, percent: float) -> bool:
    """Stable per key (a session never switches policy midway). percent 0..100."""
    if not bucket_key or percent <= 0:
        return False
    return int(hashlib.sha256(bucket_key.encode()).hexdigest()[:8], 16) % 100 < min(100.0, percent)


def policy_for(bucket_key: str) -> Policy:
    from app.core.config import settings
    percent = float(getattr(settings, "ROUTING_CANARY_PERCENT", 0) or 0)
    if not in_canary(bucket_key, percent):
        return DEFAULT_POLICY
    return canary_policy(str(getattr(settings, "ROUTING_CANARY_WEIGHTS", "") or "")) or DEFAULT_POLICY


def score(stats: ModelStats, budget_ms: int, static_index: int, quality: Optional[float] = None,
          cost_per_m_out: Optional[float] = None, cost_weight: float = 0.0,
          policy: Policy = DEFAULT_POLICY) -> float:
    """Lower is better. A model with too few samples is scored as neutral on speed (exactly on budget) and errors
    (none), so with no data the quality tiers decide. A measured model's speed moves it a little (p95, capped at
    the budget), and a lot only when its typical first token (p50) is over the budget."""
    measured = stats.samples >= MIN_SAMPLES and stats.ttft_p95_ms is not None
    tail = stats.ttft_p95_ms / max(1, budget_ms) if measured and stats.ttft_p95_ms is not None else 1.0
    typical = stats.ttft_p50_ms / max(1, budget_ms) if measured and stats.ttft_p50_ms is not None else 1.0
    latency = policy.w_latency * min(tail, 1.0) + policy.w_latency_over * max(0.0, typical - 1.0)
    # Error rate counts once there are a few outcomes, even with no first-token samples: a model that fails every
    # call never produces a TTFT, and must still sink.
    errors = stats.error_rate if stats.outcomes >= MIN_OUTCOMES else 0.0
    total = latency + policy.w_errors * errors + W_STATIC * static_index
    if quality is not None:
        total += policy.w_quality * (1.0 - quality)
    if cost_weight and cost_per_m_out is not None:
        total += cost_weight * min(2.0, cost_per_m_out / COST_REF_PER_M_OUT)
    return total


def passes_filters(model: str, provider: str, is_healthy: Callable[[str, str], bool]) -> bool:
    """Hard filters before scoring: provider/model circuit closed and the model not switched off."""
    return bool(model) and is_healthy(provider, model)


def hedge_after_ms(primary: ModelStats, backup: ModelStats, budget_ms: int) -> Optional[int]:
    """When to start the backup: min(primary p95, budget - backup p50), but never before the primary's p50 or
    HEDGE_MIN_MS.
    Without enough primary samples, HEDGE_DEFAULT_MS. None (no hedge) when the backup is measured as too slow to
    beat the budget (it would only add a paid call) or keeps failing."""
    if backup.samples >= MIN_SAMPLES and backup.ttft_p50_ms is not None and backup.ttft_p50_ms >= budget_ms - HEDGE_MIN_MS:
        return None
    if backup.outcomes >= MIN_OUTCOMES and backup.error_rate > 0.5:
        return None
    if primary.samples < MIN_SAMPLES or primary.ttft_p95_ms is None:
        at = float(HEDGE_DEFAULT_MS)
    else:
        at = primary.ttft_p95_ms
        if backup.samples >= MIN_SAMPLES and backup.ttft_p50_ms is not None:
            at = min(at, budget_ms - backup.ttft_p50_ms)
        # Never before the primary's typical first token: a hedge covers slow tails, it doesn't replace a better
        # (slower) model on ordinary answers or start a second paid call on most of them.
        if primary.ttft_p50_ms is not None:
            at = max(at, primary.ttft_p50_ms)
        return int(max(HEDGE_MIN_MS, at))
    return int(max(HEDGE_MIN_MS, min(at, budget_ms)))
