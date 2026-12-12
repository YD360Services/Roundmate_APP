"""route(): which model answers, and which ones back it up. Plain Python, well under 1 ms, no LLM call.

Rules (LLD #10, #41, #43):
- The user's chosen model goes first whenever it is healthy.
- Otherwise healthy models are ordered by score (first-token p95 against the task budget + error rate);
  models without enough samples keep the static order, so a cold start behaves exactly like before.
- Backups prefer a different provider than the primary, so one provider outage can't take out the whole plan.
- Unhealthy models go last, only tried if every healthy one failed.
- Backups are only ever used before the first visible token (enforced by the callers).
- Quality (offline eval pass rate per task) and, for non-live tasks, price also count once measured (R7).
- Live answers get a hedge time: if the primary has no token by then, the first backup races it; the first
  stream to produce a token wins and the other is cancelled before anything from it is shown.
"""
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from app.routing.features import LIVE_ANSWER, RouteFeatures
from app.routing.policy import POLICY_VERSION, hedge_after_ms, passes_filters, score
from app.routing.quality import QualityStore, quality_store
from app.routing.stats import RouteStats, route_stats

MAX_BACKUPS = 3   # primary + 3: enough to cover one provider outage plus a rate-limited second


class ModelChain(list):
    """The ordered model list callers already iterate, plus why it is in this order (for the decision log)."""
    reasons: Tuple[str, ...] = ()
    policy_version: str = ""
    hedge_after_ms: Optional[int] = None
    task: str = ""


@dataclass(frozen=True)
class RoutePlan:
    primary: str
    backups: Tuple[str, ...]
    reasons: Tuple[str, ...]
    policy_version: str = POLICY_VERSION
    hedge_after_ms: Optional[int] = None
    task: str = ""

    @property
    def models(self) -> ModelChain:
        chain = ModelChain([self.primary, *self.backups] if self.primary else [])
        chain.reasons = self.reasons
        chain.policy_version = self.policy_version
        chain.hedge_after_ms = self.hedge_after_ms
        chain.task = self.task
        return chain


def route(features: RouteFeatures, provider_of: Callable[[str], str],
          is_healthy: Callable[[str, str], bool], stats: Optional[RouteStats] = None,
          quality: Optional[QualityStore] = None, cost_of: Optional[Callable[[str], Optional[float]]] = None,
          supports_vision: Optional[Callable[[str], bool]] = None, hedging: bool = False) -> RoutePlan:
    st = stats or route_stats
    qs = quality or quality_store
    reasons: List[str] = [f"task:{features.task}"]
    seen: List[str] = []
    for m in features.candidates:
        if m and m not in seen:
            seen.append(m)
    if features.needs_vision and supports_vision is not None:
        capable = [m for m in seen if supports_vision(m)]
        if capable and len(capable) < len(seen):
            reasons.append("vision_filter")
            seen = capable
    if not seen:
        return RoutePlan(primary="", backups=(), reasons=(*reasons, "no_candidates"), task=features.task)

    healthy = [m for m in seen if passes_filters(m, provider_of(m), is_healthy)]
    unhealthy = [m for m in seen if m not in healthy]
    for m in unhealthy:
        reasons.append(f"cooling:{provider_of(m)}")

    requested = features.requested_model
    ordered: List[str]
    if requested and requested in healthy:
        reasons.append("user_choice")
        rest = [m for m in healthy if m != requested]
        ordered = [requested, *_rank(rest, features, seen, st, qs, cost_of)]
    else:
        if requested:
            reasons.append("user_choice_unavailable")
        ranked = _rank(healthy, features, seen, st, qs, cost_of)
        if ranked and seen and ranked[0] != next((m for m in seen if m in healthy), None):
            reasons.append("scored")
        else:
            reasons.append("static_order")
        ordered = ranked

    if not ordered:
        # Every model is cooling down: still try them (static order) rather than fail without a call.
        reasons.append("all_cooling")
        ordered = list(seen)
        unhealthy = []

    primary = ordered[0]
    backups = (_diversify(primary, ordered[1:], provider_of) + unhealthy)[:MAX_BACKUPS]
    hedge: Optional[int] = None
    if hedging and features.task == LIVE_ANSWER and backups and backups[0] not in unhealthy:
        hedge = hedge_after_ms(st.get(primary), st.get(backups[0]), features.latency_budget_ms)
        reasons.append(f"hedge:{hedge}" if hedge else "no_hedge:backup_slow_or_failing")
    return RoutePlan(primary=primary, backups=tuple(backups), reasons=tuple(reasons), hedge_after_ms=hedge,
                     task=features.task)


def _rank(models: List[str], features: RouteFeatures, static: List[str], st: RouteStats,
          qs: Optional[QualityStore] = None, cost_of: Optional[Callable[[str], Optional[float]]] = None) -> List[str]:
    """Models by score (lower first); ties keep the static order. Stable and deterministic."""
    budget = features.latency_budget_ms
    keyed = []
    for m in models:
        q = qs.get(features.task, m) if qs is not None else None
        c = cost_of(m) if (cost_of is not None and features.cost_weight) else None
        keyed.append((score(st.get(m), budget, static.index(m), quality=q, cost_per_m_out=c,
                            cost_weight=features.cost_weight), static.index(m), m))
    keyed.sort()
    return [m for _, _, m in keyed]


def _diversify(primary: str, rest: List[str], provider_of: Callable[[str], str]) -> List[str]:
    """Put the first model of each other provider ahead of same-provider alternatives."""
    used = {provider_of(primary)}
    first, later = [], []
    for m in rest:
        p = provider_of(m)
        if p in used:
            later.append(m)
        else:
            used.add(p)
            first.append(m)
    return first + later
