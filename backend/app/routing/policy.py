"""Scoring for automatic model choice. Pure functions over numbers: deterministic and unit-testable."""
from typing import Callable, Optional

from app.routing.stats import MIN_OUTCOMES, MIN_SAMPLES, ModelStats

POLICY_VERSION = "route-2026-12-14.2"

# Quality first, speed second (owner decision 2026-12-14). Lower total is better.
# - Quality is the biggest term: (1 - quality) x W_QUALITY, quality from offline evals, else the built-in tier.
# - Speed still counts, but gently while a model is within the task's budget (a fast model gets a small edge,
#   not a win), and steeply once its p95 first-token time goes over the budget (missing it is a real failure).
# - Errors stay heavy: a failing model sinks whatever its quality.
W_LATENCY = 0.5       # p95 first-token time as a share of the budget, up to the budget (0..0.5)
W_LATENCY_OVER = 2.0  # per budget-share beyond the budget (p95 = 1.5x budget adds 1.0)
W_ERRORS = 2.0        # recent error rate (0..1)
W_QUALITY = 5.0       # (1 - quality): 0.95 vs 0.72 quality = 1.15 apart, more than any within-budget speed gap
W_STATIC = 0.05       # per place in the static order, so a scored model only moves past a clearly worse one
COST_REF_PER_M_OUT = 15.0   # $/M output tokens that counts as "1.0" on the cost scale

# Hedging (live answers only): start the first backup if the primary has no token by this point.
HEDGE_MIN_MS = 400
HEDGE_DEFAULT_MS = 900      # used while the primary has too few samples to know its p95


def score(stats: ModelStats, budget_ms: int, static_index: int, quality: Optional[float] = None,
          cost_per_m_out: Optional[float] = None, cost_weight: float = 0.0) -> float:
    """Lower is better. A model with too few samples is scored as neutral on speed (exactly on budget) and errors
    (none), so with no data the quality tiers decide, and a measured model's speed moves it a little within the
    budget and a lot once it goes over."""
    ratio = 1.0 if (stats.samples < MIN_SAMPLES or stats.ttft_p95_ms is None) else stats.ttft_p95_ms / max(1, budget_ms)
    latency = W_LATENCY * min(ratio, 1.0) + W_LATENCY_OVER * max(0.0, ratio - 1.0)
    # Error rate counts once there are a few outcomes, even with no first-token samples: a model that fails every
    # call never produces a TTFT, and must still sink.
    errors = stats.error_rate if stats.outcomes >= MIN_OUTCOMES else 0.0
    total = latency + W_ERRORS * errors + W_STATIC * static_index
    if quality is not None:
        total += W_QUALITY * (1.0 - quality)
    if cost_weight and cost_per_m_out is not None:
        total += cost_weight * min(2.0, cost_per_m_out / COST_REF_PER_M_OUT)
    return total


def passes_filters(model: str, provider: str, is_healthy: Callable[[str, str], bool]) -> bool:
    """Hard filters before scoring: provider/model circuit closed and the model not switched off."""
    return bool(model) and is_healthy(provider, model)


def hedge_after_ms(primary: ModelStats, backup: ModelStats, budget_ms: int) -> Optional[int]:
    """When to start the backup: min(primary p95, budget - backup p50), never earlier than HEDGE_MIN_MS.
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
    return int(max(HEDGE_MIN_MS, min(at, budget_ms)))
