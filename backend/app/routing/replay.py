"""Replay a candidate routing policy over past decisions (target B.12), before it reaches any user.

Input: route_decisions rows (ids, model ids, timings and reason codes only). Speed numbers are rebuilt from the
rows themselves; quality comes from the same store the live router uses. Each live row is routed again with its
own candidate list and question type, once under the live policy and once under the candidate, without random
variation, so the two top picks are compared directly. Health is assumed good (past outages don't replay).
"""
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

from app.routing.features import LIVE_ANSWER, LIVE_PROVISIONAL, RouteFeatures
from app.routing.policy import DEFAULT_POLICY, Policy, canary_policy
from app.routing.quality import QualityStore
from app.routing.router import route
from app.routing.stats import RouteStats


def stats_from_rows(rows: List[Dict[str, Any]]) -> RouteStats:
    st = RouteStats()
    for r in sorted(rows, key=lambda r: str(r.get("created_at") or "")):
        model = r.get("model_used")
        if not model:
            continue
        if r.get("first_token_ms") is not None:
            st.record_ttft(model, float(r["first_token_ms"]))
        st.record_outcome(model, r.get("status") == "ok")
    return st


def replay(rows: Iterable[Dict[str, Any]], candidate_weights: str, quality: QualityStore,
           provider_of=None) -> Dict[str, Any]:
    rows = list(rows)
    candidate: Optional[Policy] = canary_policy(candidate_weights)
    if candidate is None:
        raise ValueError("candidate weights: a JSON object of numbers, e.g. {\"w_quality\": 4.0}")
    if provider_of is None:
        from app.services.ai_service import provider_of as _p
        provider_of = _p
    st = stats_from_rows(rows)
    live = [r for r in rows if r.get("task") in (LIVE_ANSWER, LIVE_PROVISIONAL) and r.get("chain")]
    base_picks: Counter = Counter()
    cand_picks: Counter = Counter()
    changed = 0
    by_type: Dict[str, Counter] = {}
    quality_sum = {"baseline": 0.0, "candidate": 0.0}
    ttft95: Dict[str, List[float]] = {"baseline": [], "candidate": []}
    for r in live:
        chain = tuple(m for m in str(r["chain"]).split(",") if m)
        qt = r.get("question_type") or "any"
        feats = RouteFeatures(task=r["task"], candidates=chain, question_type=qt)
        picks = {}
        for name, pol in (("baseline", DEFAULT_POLICY), ("candidate", candidate)):
            plan = route(feats, provider_of, lambda p, m: True, stats=st, quality=quality, policy=pol,
                         vary_margin=0.0)
            picks[name] = plan.primary
            q = quality.get_or_prior(r["task"], plan.primary, qt)
            quality_sum[name] += q if q is not None else 0.0
            p95 = st.get(plan.primary).ttft_p95_ms
            if p95 is not None:
                ttft95[name].append(p95)
        base_picks[picks["baseline"]] += 1
        cand_picks[picks["candidate"]] += 1
        if picks["baseline"] != picks["candidate"]:
            changed += 1
            by_type.setdefault(qt, Counter())[f"{picks['baseline']} -> {picks['candidate']}"] += 1
    n = len(live)

    def _mean(v: List[float]) -> Optional[float]:
        return round(sum(v) / len(v), 1) if v else None

    return {
        "rows": len(rows), "replayed": n, "candidate_version": candidate.version,
        "changed_share": round(changed / n, 3) if n else None,
        "picks": {"baseline": dict(base_picks.most_common()), "candidate": dict(cand_picks.most_common())},
        "expected_quality": {k: round(v / n, 3) if n else None for k, v in quality_sum.items()},
        "expected_first_token_p95_ms": {k: _mean(v) for k, v in ttft95.items()},
        "changes_by_question_type": {qt: dict(c.most_common(5)) for qt, c in sorted(by_type.items())},
    }
