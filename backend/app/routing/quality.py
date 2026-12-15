"""Answer quality per (task, question type, model), from offline evals (R7 phase 4, target B.3). In-memory copy of the model_quality table.

Filled by scripts/eval_model_quality.py, which runs the golden answer set against each configured model and
writes the rule pass rate. The app reloads the table every few minutes; the router reads it from memory, so a
routing decision never waits on the database. No data = no quality term, so a cold start keeps today's order.
"""
import asyncio
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

MIN_QUALITY_SAMPLES = 10   # fewer eval items than this and the score is ignored

# Built-in quality tiers (0..1) per real API model id, used until offline evals measure a model
# (scripts/eval_model_quality.py --write). A judgment of relative strength for interview answers, not a
# measurement: any eval score with enough items replaces it. Unknown models get no quality term.
QUALITY_PRIOR: Dict[str, float] = {
    "claude-sonnet-5-5": 0.95,
    "gpt-6.1-terra": 0.93,
    "gemini-3.8-flash": 0.88,
    "gpt-6-luna": 0.82,
    "claude-haiku-5-5": 0.80,
    "openai/gpt-oss-120b": 0.78,
    "grok-3": 0.76,
    "gemini-3.5-flash-lite": 0.72,
}


# A model with neither measured quality nor a built-in tier (e.g. just added in the admin model catalog) is scored as
# this, below the measured models, until the eval measures it. Without it the model would get no quality term at
# all and beat every measured model.
UNKNOWN_QUALITY = 0.70

ANY = "any"
STALE_AFTER_DAYS = 30.0     # a measured score older than this starts fading back toward the prior
FORGET_AFTER_DAYS = 90.0    # ... and is fully back on the prior at this age
DROP_ALERT = 0.10           # a re-measured score this much lower than before logs a warning


def _measured_enabled() -> bool:
    try:
        from app.core.config import settings
        return str(getattr(settings, "ROUTING_QUALITY_SOURCE", "measured") or "measured").lower() != "prior"
    except Exception:
        return True


def prior_for(model: str) -> Optional[float]:
    """Cold-start quality: the tier set in llm_model_registry (B.11) if any, else the in-code QUALITY_PRIOR."""
    try:
        from app.core.model_registry import model_registry
        tier = model_registry.tier_prior(model)
        if tier is not None:
            return tier
    except Exception:
        pass
    return QUALITY_PRIOR.get(model)


def _age_weight(updated_at: Optional[datetime], now: Optional[datetime] = None) -> float:
    """1.0 for a fresh score, falling linearly to 0.0 between STALE_AFTER_DAYS and FORGET_AFTER_DAYS."""
    if updated_at is None:
        return 1.0
    now = now or datetime.now(timezone.utc)
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    days = (now - updated_at).total_seconds() / 86400.0
    if days <= STALE_AFTER_DAYS:
        return 1.0
    if days >= FORGET_AFTER_DAYS:
        return 0.0
    return 1.0 - (days - STALE_AFTER_DAYS) / (FORGET_AFTER_DAYS - STALE_AFTER_DAYS)


class QualityStore:
    """Measured quality per (task, question_type, model). question_type "any" is the all-questions score."""

    def __init__(self) -> None:
        self._scores: Dict[Tuple[str, str, str], Tuple[float, int, Optional[datetime]]] = {}
        self._lock = threading.Lock()

    def set(self, task: str, model: str, score: float, samples: int, question_type: str = ANY,
            updated_at: Optional[datetime] = None) -> None:
        with self._lock:
            self._scores[(task, question_type or ANY, model)] = (max(0.0, min(1.0, float(score))), int(samples),
                                                                 updated_at)

    def _lookup(self, task: str, model: str, question_type: str) -> Optional[Tuple[float, int, Optional[datetime]]]:
        """Most specific measurement with enough items: (task, type), (task, any), (live_answer, type),
        (live_answer, any)."""
        qt = question_type or ANY
        keys = [(task, qt, model), (task, ANY, model), ("live_answer", qt, model), ("live_answer", ANY, model)]
        with self._lock:
            for key in keys:
                hit = self._scores.get(key)
                if hit is not None and hit[1] >= MIN_QUALITY_SAMPLES:
                    return hit
        return None

    def get(self, task: str, model: str, question_type: str = ANY) -> Optional[float]:
        """Measured quality 0..1 (most specific first), else None. Stale scores fade toward the prior."""
        if not _measured_enabled():
            return None
        hit = self._lookup(task, model, question_type)
        if hit is None:
            return None
        weight = _age_weight(hit[2])
        prior = prior_for(model)
        if weight >= 1.0 or prior is None:
            return hit[0] if weight > 0 or prior is None else prior
        return weight * hit[0] + (1.0 - weight) * prior

    def source(self, task: str, model: str, question_type: str = ANY) -> str:
        """"measured" | "prior" | "none", for the decision log."""
        hit = self._lookup(task, model, question_type) if _measured_enabled() else None
        if hit is not None and _age_weight(hit[2]) > 0:
            return "measured"
        return "prior" if prior_for(model) is not None else "none"

    def get_or_prior(self, task: str, model: str, question_type: str = ANY) -> Optional[float]:
        """Measured quality when there is enough of it, else the built-in tier, else None."""
        measured = self.get(task, model, question_type)
        return measured if measured is not None else prior_for(model)

    def snapshot(self) -> Dict[str, Dict[str, object]]:
        with self._lock:
            return {f"{t}|{q}|{m}": {"score": s, "samples": n,
                                     "updated_at": u.isoformat() if u else None}
                    for (t, q, m), (s, n, u) in sorted(self._scores.items())}

    def reset(self) -> None:
        with self._lock:
            self._scores.clear()

    async def refresh(self) -> int:
        from app.db import database
        if database.SessionLocal is None:
            return 0
        from sqlalchemy import select
        from app.db.models import ModelQuality
        async with database.SessionLocal() as db:
            rows = (await db.execute(select(ModelQuality))).scalars().all()
        fresh: Dict[Tuple[str, str, str], Tuple[float, int, Optional[datetime]]] = {
            (str(r.task), str(getattr(r, "question_type", None) or ANY), str(r.model_id)):
            (float(r.score), int(r.samples), r.updated_at) for r in rows}
        with self._lock:
            self._scores = fresh
        return len(fresh)


quality_store = QualityStore()


async def refresh_loop(interval_s: float = 600.0, initial_delay_s: float = 30.0) -> None:
    await asyncio.sleep(initial_delay_s)      # let startup migrations create the table first
    while True:
        try:
            await quality_store.refresh()
        except Exception as exc:   # never let the loop die; keep the last good copy
            logger.warning("[Routing] quality refresh failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval_s)
