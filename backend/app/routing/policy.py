"""Scoring for automatic model choice. Pure functions over numbers: deterministic and unit-testable."""
from typing import Callable, Optional

from app.routing.stats import MIN_OUTCOMES, MIN_SAMPLES, ModelStats

POLICY_VERSION = "route-2026-12-12.3"

# Weights: a model that errors often, misses the latency budget or scores badly on evals sinks; ties keep the
# static order. Lower total is better.
W_LATENCY = 1.0       # p95 first-token time as a share of the task's budget
W_ERRORS = 2.0        # recent error rate (0..1)
W_QUALITY = 1.0       # (1 - eval pass rate); unknown quality adds nothing
W_STATIC = 0.05       # per place in the static order, so a scored model only moves past a clearly worse one
COST_REF_PER_M_OUT = 15.0   # $/M output tokens that counts as "1.0" on the cost scale

# Hedging (live answers only): start the first backup if the primary has no token by this point.
HEDGE_MIN_MS = 400
HEDGE_DEFAULT_MS = 900      # used while the primary has too few samples to know its p95


def score(stats: ModelStats, budget_ms: int, static_index: int, quality: Optional[float] = None,
          cost_per_m_out: Optional[float] = None, cost_weight: float = 0.0) -> float:
    """Lower is better. A model with too few samples is scored as neutral: exactly on budget, no errors.
    So with no data at all the static order wins, and a measured model faster than its budget moves ahead."""
    latency = 1.0 if (stats.samples < MIN_SAMPLES or stats.ttft_p95_ms is None) else stats.ttft_p95_ms / max(1, budget_ms)
    # Error rate counts once there are a few outcomes, even with no first-token samples: a model that fails every
    # call never produces a TTFT, and must still sink.
    errors = stats.error_rate if stats.outcomes >= MIN_OUTCOMES else 0.0
    total = W_LATENCY * latency + W_ERRORS * errors + W_STATIC * static_index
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
