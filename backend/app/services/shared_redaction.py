"""PII redaction for text entering the shared pool (R9): checksum recognizers plus person names.

Names use Presidio + spaCy (app.core.pii.redact_with_names), run in the CPU child process (app.services.cpu_pool)
so the web process never holds spaCy's memory, and the child exits when idle. Never used on the live path.
"""
from typing import Dict, List, Optional, Tuple

from app.core.pii import redact, redact_with_names


# Memory guard (512 MB free plan). Loading spaCy + Presidio into the CPU child costs about 130 MB, and a 22 KB page
# peaks about 60 MB more. The check is skipped, never forced, when the container lacks the room.
_warm_pool_id: Optional[int] = None     # id() of the CPU pool whose child has the NER model loaded


def _child_is_warm() -> bool:
    from app.services import cpu_pool
    return cpu_pool._pool is not None and id(cpu_pool._pool) == _warm_pool_id


def memory_allows_names() -> Tuple[bool, Optional[float]]:
    """(allowed, free_mb). Needs PII_NER_COLD_FREE_MB free when the child must load the model first, else
    PII_NER_WARM_FREE_MB. Allowed when the container has no memory limit to read (local dev)."""
    from app.core.config import settings
    from app.core.process_stats import container_memory
    mem = container_memory()
    if mem is None:
        return True, None
    need = float(getattr(settings, "PII_NER_WARM_FREE_MB", 80) if _child_is_warm()
                 else getattr(settings, "PII_NER_COLD_FREE_MB", 250))
    return mem["free_mb"] >= need, mem["free_mb"]


async def redact_shared(text: str, digit_runs: bool = False, keep: Optional[List[str]] = None) -> Tuple[str, Dict[str, int]]:
    """Checksum recognizers, plus person names when PII_NAME_DETECTION is on and memory allows. If the name check
    doesn't run, the checksum-only result is returned with counts["NER_UNAVAILABLE"] = 1 (and
    counts["NER_SKIPPED_MEMORY"] = 1 when memory was the reason), so the caller can record it."""
    global _warm_pool_id
    from app.core.config import settings
    from app.core.telemetry import metrics_registry
    if not getattr(settings, "PII_NAME_DETECTION", False):
        return redact(text, digit_runs=digit_runs)
    allowed, _free = memory_allows_names()
    if not allowed:
        metrics_registry.incr("pii.ner_skipped_memory")
        clean, counts = redact(text, digit_runs=digit_runs)
        counts["NER_UNAVAILABLE"] = 1
        counts["NER_SKIPPED_MEMORY"] = 1
        return clean, counts
    try:
        from app.services import cpu_pool
        result = await cpu_pool.run_cpu_bound(redact_with_names, text, digit_runs, list(keep or []))
        _warm_pool_id = id(cpu_pool._pool) if cpu_pool._pool is not None else None
        return result
    except Exception:
        clean, counts = redact(text, digit_runs=digit_runs)
        counts["NER_UNAVAILABLE"] = 1
        return clean, counts
