"""route(): which model answers, and which ones back it up. Plain Python, well under 1 ms, no LLM call.

Rules (LLD #10, #41, #43):
- The user's chosen model goes first whenever it is healthy.
- Otherwise healthy models are ordered by score (first-token p95 against the task budget + error rate);
  models without enough samples keep the static order, so a cold start behaves exactly like before.
- Backups prefer a different provider than the primary, so one provider outage can't take out the whole plan.
- Unhealthy models go last, only tried if every healthy one failed.
- Backups are only ever used before the first visible token (enforced by the callers).
- Quality comes first: offline eval pass rate per task, else a built-in tier per model (quality.QUALITY_PRIOR).
  Speed gives a small edge within the budget and a large penalty beyond it; price counts for non-live tasks.
- Auto mode (no model picked, live answers only): the primary is drawn at random among the healthy models
  scoring within `vary_margin` of the best, weighted toward the better score, so questions are spread over
  every good model and each keeps being measured. A slow or failing model is never inside the margin.
- Live answers get a hedge time: if the primary has no token by then, the first backup races it; the first
  stream to produce a token wins and the other is cancelled before anything from it is shown.
- Target B.4: quality is looked up per question type (coding / design / behavioral / conceptual) and nudged by
  online signals (B.5); a hard question is scored against 1.3x the speed budget.
- Target B.9: the final answer of a question reuses the model that answered its provisional answer while that
  model is healthy and its quality is within STICKY_QUALITY_MARGIN of the best (sticky), so the provisional
  answer can be promoted. A clearly better model wins instead (quality over speed).
- If the first backup can't win a hedge race, the best backup that can is raced instead.
- Target B.12: a share of sessions (stable per session) can run a canary policy with its own version.
"""
import random
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from app.routing.features import LIVE_ANSWER, LIVE_PROVISIONAL, RouteFeatures
from app.routing.policy import (DEFAULT_POLICY, POLICY_VERSION, W_STATIC, Policy, hedge_after_ms, passes_filters,
                                 policy_for, score)
from app.routing.quality import UNKNOWN_QUALITY, QualityStore, quality_store
from app.routing.stats import MIN_SAMPLES, RouteStats, route_stats

MAX_BACKUPS = 3   # primary + 3: enough to cover one provider outage plus a rate-limited second
# Sticky (B.9) only while the provisional answer's model answers about as well as the best healthy model: a near-tie
# in quality, the same margin within which speed may decide (owner rule: quality over speed). The provisional answer
# runs on a 600 ms budget, so it usually goes to a fast model; the final answer must not inherit that trade-off.
STICKY_QUALITY_MARGIN = 0.10
VARIED_TASKS = (LIVE_ANSWER, LIVE_PROVISIONAL)   # tasks where auto mode spreads questions over good models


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
          supports_vision: Optional[Callable[[str], bool]] = None, hedging: bool = False,
          vary_margin: float = 0.0, rng: Optional[Callable[[], float]] = None,
          policy: Optional[Policy] = None) -> RoutePlan:
    st = stats or route_stats
    qs = quality or quality_store
    policy = policy or policy_for(features.bucket_key)
    if policy.vary_margin is not None:
        vary_margin = policy.vary_margin
    reasons: List[str] = [f"task:{features.task}"]
    if features.question_type and features.question_type != "any":
        reasons.append(f"qtype:{features.question_type}")
    if features.complexity == "high":
        reasons.append("complex:high")
    if policy is not DEFAULT_POLICY:
        reasons.append("policy:canary")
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
        return RoutePlan(primary="", backups=(), reasons=(*reasons, "no_candidates"), task=features.task,
                         policy_version=policy.version)

    healthy = [m for m in seen if passes_filters(m, provider_of(m), is_healthy)]
    unhealthy = [m for m in seen if m not in healthy]
    for m in unhealthy:
        reasons.append(f"cooling:{provider_of(m)}")

    requested = features.requested_model
    ordered: List[str]
    sticky = features.sticky_model
    if requested and requested in healthy:
        reasons.append("user_choice")
        rest = [m for m in healthy if m != requested]
        ordered = [requested, *_rank(rest, features, seen, st, qs, cost_of, policy)]
    elif sticky and sticky in healthy and _sticky_close_enough(sticky, healthy, features, st, qs):
        # Same model as this question's provisional answer, so that answer can be promoted (B.9).
        reasons.append("sticky")
        rest = [m for m in healthy if m != sticky]
        ordered = [sticky, *_rank(rest, features, seen, st, qs, cost_of, policy)]
    else:
        if requested:
            reasons.append("user_choice_unavailable")
        if sticky:
            reasons.append("sticky_unavailable" if sticky not in healthy else "sticky_skipped:quality")
        scored = _scored(healthy, features, seen, st, qs, cost_of, policy)
        ranked = [m for _, m in scored]
        reordered = bool(ranked and seen and ranked[0] != next((m for m in seen if m in healthy), None))
        # "static_order" only when nothing was measured yet (cold start). With measured speed or quality the
        # pick was scored, even when the winner happens to be first in the built-in list.
        measured = any(st.get(m).samples >= MIN_SAMPLES for m in healthy) or (
            qs is not None and any(qs.source(features.task, m, features.question_type) == "measured" for m in healthy))
        reasons.append("scored" if (reordered or measured) else "static_order")
        ordered = ranked
        if vary_margin > 0 and features.task in VARIED_TASKS and len(scored) > 1:
            # Compare merit only: the static-order tie-break would otherwise push equally good models out.
            merit = sorted(((sc - W_STATIC * seen.index(m), m) for sc, m in scored), key=lambda t: (t[0], seen.index(t[1])))
            pick, pool = _vary(merit, vary_margin, rng or random.random)
            if pool > 1:
                reasons.append(f"varied:{pool}")
                ordered = [pick, *[m for m in ranked if m != pick]]

    if not ordered:
        # Every model is cooling down: still try them (static order) rather than fail without a call.
        reasons.append("all_cooling")
        ordered = list(seen)
        unhealthy = []

    primary = ordered[0]
    if qs is not None:
        reasons.append(f"quality:{qs.source(features.task, primary, features.question_type)}")
    backups = (_diversify(primary, ordered[1:], provider_of) + unhealthy)[:MAX_BACKUPS]
    hedge: Optional[int] = None
    if hedging and features.task == LIVE_ANSWER and backups and backups[0] not in unhealthy:
        hedge = hedge_after_ms(st.get(primary), st.get(backups[0]), features.latency_budget_ms)
        if not hedge:
            # The first backup is too slow (or failing) to win a race. Race the best healthy backup that can, so a
            # good-but-slow-tailed primary (e.g. Sonnet) still gets its late first tokens covered. The others keep
            # their order as failovers.
            for i, b in enumerate(backups[1:], start=1):
                if b in unhealthy:
                    break
                at = hedge_after_ms(st.get(primary), st.get(b), features.latency_budget_ms)
                if at:
                    backups = [b, *backups[:i], *backups[i + 1:]]
                    hedge = at
                    reasons.append("hedge_backup_moved")
                    break
        reasons.append(f"hedge:{hedge}" if hedge else "no_hedge:backup_slow_or_failing")
    return RoutePlan(primary=primary, backups=tuple(backups), reasons=tuple(reasons), hedge_after_ms=hedge,
                     task=features.task, policy_version=policy.version)


def _sticky_close_enough(sticky: str, healthy: List[str], features: RouteFeatures, st: RouteStats,
                         qs: Optional[QualityStore]) -> bool:
    """The sticky model's quality is within STICKY_QUALITY_MARGIN of the best healthy model's (no quality data: yes)."""
    if qs is None:
        return True
    mine = _quality(qs, st, features, sticky)
    best = max((q for q in (_quality(qs, st, features, m) for m in healthy) if q is not None), default=None)
    if mine is None or best is None:
        return True
    return best - mine <= STICKY_QUALITY_MARGIN + 1e-9


def _rank(models: List[str], features: RouteFeatures, static: List[str], st: RouteStats,
          qs: Optional[QualityStore] = None, cost_of: Optional[Callable[[str], Optional[float]]] = None,
          policy: Policy = DEFAULT_POLICY) -> List[str]:
    """Models by score (lower first); ties keep the static order. Stable and deterministic."""
    return [m for _, m in _scored(models, features, static, st, qs, cost_of, policy)]


def _quality(qs: Optional[QualityStore], st: RouteStats, features: RouteFeatures, model: str) -> Optional[float]:
    """Measured (per question type) or prior quality, nudged by online signals (B.5, at most +-0.05)."""
    if qs is None:
        return None
    q = qs.get_or_prior(features.task, model, features.question_type)
    if q is None:
        q = UNKNOWN_QUALITY      # never measured and no tier: cautious, not free
    q = float(q)
    from app.core.config import settings
    if not getattr(settings, "ROUTING_ONLINE_QUALITY", True):
        return q
    return max(0.0, min(1.0, q + st.quality_adjustment(model, features.question_type)))


def _scored(models: List[str], features: RouteFeatures, static: List[str], st: RouteStats,
            qs: Optional[QualityStore] = None,
            cost_of: Optional[Callable[[str], Optional[float]]] = None,
            policy: Policy = DEFAULT_POLICY) -> List[Tuple[float, str]]:
    """(score, model) pairs, best (lowest) first; ties keep the static order."""
    budget = features.speed_budget_ms
    keyed = []
    for m in models:
        q = _quality(qs, st, features, m)
        c = cost_of(m) if (cost_of is not None and features.cost_weight) else None
        keyed.append((score(st.get(m), budget, static.index(m), quality=q, cost_per_m_out=c,
                            cost_weight=features.cost_weight, policy=policy), static.index(m), m))
    keyed.sort()
    return [(sc, m) for sc, _, m in keyed]


def _vary(scored: List[Tuple[float, str]], margin: float, rng: Callable[[], float]) -> Tuple[str, int]:
    """Weighted draw among the models scoring within `margin` (a share, 0.1 = 10%) of the best score.
    Weight = 1/score, so the best model stays the most likely pick. Returns (model, size of the pool)."""
    best = scored[0][0]
    limit = best + margin * abs(best) + 1e-9
    pool = [(sc, m) for sc, m in scored if sc <= limit]
    weights = [1.0 / max(sc, 1e-3) for sc, _ in pool]
    point = rng() * sum(weights)
    for w, (_, m) in zip(weights, pool):
        point -= w
        if point < 0:
            return m, len(pool)
    return pool[-1][1], len(pool)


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
