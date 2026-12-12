"""Answer quality per (task, model), from offline evals (R7 phase 4). In-memory copy of the model_quality table.

Filled by scripts/eval_model_quality.py, which runs the golden answer set against each configured model and
writes the rule pass rate. The app reloads the table every few minutes; the router reads it from memory, so a
routing decision never waits on the database. No data = no quality term, so a cold start keeps today's order.
"""
import asyncio
import logging
import threading
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

MIN_QUALITY_SAMPLES = 10   # fewer eval items than this and the score is ignored


class QualityStore:
    def __init__(self) -> None:
        self._scores: Dict[Tuple[str, str], Tuple[float, int]] = {}
        self._lock = threading.Lock()

    def set(self, task: str, model: str, score: float, samples: int) -> None:
        with self._lock:
            self._scores[(task, model)] = (max(0.0, min(1.0, float(score))), int(samples))

    def get(self, task: str, model: str) -> Optional[float]:
        """Quality 0..1 for this task, else the model's live_answer score, else None (unknown)."""
        with self._lock:
            hit = self._scores.get((task, model)) or self._scores.get(("live_answer", model))
        if hit is None or hit[1] < MIN_QUALITY_SAMPLES:
            return None
        return hit[0]

    def snapshot(self) -> Dict[str, Dict[str, float]]:
        with self._lock:
            return {f"{t}|{m}": {"score": s, "samples": n} for (t, m), (s, n) in sorted(self._scores.items())}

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
        fresh = {(r.task, r.model_id): (float(r.score), int(r.samples)) for r in rows}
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
