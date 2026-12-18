"""Routing SLOs (target B.12), computed from route_decisions rows: numbers only.

Targets are the LLD's initial, unproven ones. This module measures; it never claims a target is met without rows.
"""
from typing import Any, Dict, Iterable, List, Optional

TARGETS = {
    "live_first_token_p95_ms": 1500.0,     # question finalized -> first visible token (model part), P95
    "failover_rate": 0.02,                 # answers with any failover
    "unavailable_rate": 0.001,             # answers that ended with every model failing
    "hedge_rate": 0.15,                    # live answers where a backup was started
    "auto_pool_median": 2.0,               # Auto actually varies (median pool size, at least)
}


def _pct(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    vals = sorted(values)
    return float(vals[min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))])


def _pool(reasons: str) -> Optional[int]:
    for code in (reasons or "").split(","):
        if code.startswith("varied:"):
            try:
                return int(code.split(":", 1)[1])
            except ValueError:
                return None
    return None


def compute(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """rows: dicts with task, status, failovers, first_token_ms, hedged, reasons, model_used, question_type,
    policy_version. Returns measured values, targets, and met / not met / no data per SLO."""
    rows = list(rows)
    live = [r for r in rows if r.get("task") == "live_answer"]
    ttft = [float(r["first_token_ms"]) for r in live if r.get("first_token_ms") is not None]
    total = len(rows)
    auto_pools = [p for p in (_pool(r.get("reasons") or "") for r in live) if p is not None]
    measured: Dict[str, Optional[float]] = {
        "live_first_token_p95_ms": _pct(ttft, 0.95),
        "failover_rate": (sum(1 for r in rows if (r.get("failovers") or 0) > 0) / total) if total else None,
        "unavailable_rate": (sum(1 for r in rows if r.get("status") == "error" and not r.get("model_used")) / total)
        if total else None,
        "hedge_rate": (sum(1 for r in live if r.get("hedged")) / len(live)) if live else None,
        "auto_pool_median": _pct([float(p) for p in auto_pools], 0.5),
    }
    status: Dict[str, str] = {}
    for name, target in TARGETS.items():
        value = measured[name]
        if value is None:
            status[name] = "no_data"
        elif name == "auto_pool_median":
            status[name] = "met" if value >= target else "not_met"
        else:
            status[name] = "met" if value <= target else "not_met"

    def _group(key: str) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for r in live:
            k = str(r.get(key) or "unknown")
            g = out.setdefault(k, {"answers": 0, "ttft": []})
            g["answers"] += 1
            if r.get("first_token_ms") is not None:
                g["ttft"].append(float(r["first_token_ms"]))
        return {k: {"answers": g["answers"], "first_token_p95_ms": _pct(g["ttft"], 0.95)} for k, g in sorted(out.items())}

    return {
        "rows": total,
        "live_answers": len(live),
        "measured": measured,
        "targets": TARGETS,
        "status": status,
        "by_model": _group("model_used"),
        "by_question_type": _group("question_type"),
        "by_policy": _group("policy_version"),
        "by_reason": _reasons(live),
    }


# Routing reasons worth counting in production: same model per question (sticky), scored vs cold-start order,
# hedge armed, quality source. Prefix before ":" for the parameterised ones (hedge:900 -> hedge).
REASON_KEYS = ("sticky", "sticky_unavailable", "sticky_skipped", "hedge_backup_moved", "scored", "static_order", "user_choice", "hedge", "no_hedge",
               "quality:measured", "quality:prior", "all_cooling")


def _reasons(live: List[Dict[str, Any]]) -> Dict[str, int]:
    """How many live answers carried each key routing reason (codes only, no content)."""
    counts = {k: 0 for k in REASON_KEYS}
    for r in live:
        codes = {c.strip() for c in str(r.get("reasons") or "").split(",") if c.strip()}
        for k in REASON_KEYS:
            if k in codes or (":" not in k and any(c.startswith(k + ":") for c in codes)):
                counts[k] += 1
    return counts
