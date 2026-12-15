"""Measured quality (target B.3): run the golden answer set against each model, score it with the same rules as
scripts/eval_answers.py, and write model_quality rows per (task, question type, model).

Used by scripts/eval_model_quality.py (command line) and by the "model_quality_eval" job, which an admin starts
with POST /api/admins/routing/evals. There is no automatic schedule: every run is real provider calls and costs
tokens (owner decision 2026-12-14). Answers stay in memory for scoring; only scores and counts are written, and
nothing is logged except model ids and numbers.
"""
import asyncio
import importlib.util
import logging
import os
import statistics
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

StreamFn = Callable[[str, str, str], Any]   # (prompt, system_prompt, model) -> async iterator of chunks

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EVALS_DIR = os.path.join(BACKEND_DIR, "evals")
DEFAULT_GOLDEN = "golden_answers.starter.jsonl"


def _eval_rules():
    """scripts/eval_answers.py (load_golden, score_answer), loaded by path: one set of scoring rules."""
    path = os.path.join(BACKEND_DIR, "scripts", "eval_answers.py")
    spec = importlib.util.spec_from_file_location("rm_eval_answers", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("eval rules not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def golden_path(name: str) -> str:
    """A golden set by file name inside backend/evals only (no paths from a request)."""
    base = os.path.basename(name or DEFAULT_GOLDEN)
    if base != (name or DEFAULT_GOLDEN) or not base.endswith(".jsonl"):
        raise ValueError("golden set must be a .jsonl file name in backend/evals")
    path = os.path.join(EVALS_DIR, base)
    if not os.path.isfile(path):
        raise ValueError("golden set not found")
    return path


def item_type(item: Dict[str, Any]) -> str:
    """The item's routing type: its "type" field if valid, else classified from the question (same rules as live)."""
    from app.routing.profile import TYPES, question_profile
    declared = str(item.get("type") or "").strip().lower()
    if declared in TYPES:
        return declared
    return question_profile(str(item.get("question") or ""))[0]


async def answer_one(stream: StreamFn, model: str, question: str) -> Dict[str, Any]:
    from app.services.prompt_builder import build_context_message, build_system_prompt
    system = build_system_prompt("general", [], output="text", headline=False, has_candidate_background=False)
    prompt = build_context_message(question=question)
    t0 = time.perf_counter()
    first_ms: Optional[float] = None
    parts: List[str] = []
    try:
        async for chunk in stream(prompt, system, model):
            if first_ms is None:
                first_ms = (time.perf_counter() - t0) * 1000.0
            parts.append(chunk)
    except Exception as exc:
        return {"answer": "", "error": type(exc).__name__, "first_token_ms": None}
    return {"answer": "".join(parts), "error": None, "first_token_ms": first_ms}


def _summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    answered = [r for r in rows if not r["error"]]
    ttfts = [r["first_token_ms"] for r in answered if r["first_token_ms"] is not None]
    return {
        # Quality is judged on answers only; provider errors (rate limits, no credits) are the router's error
        # rate, not a quality signal, so they don't count against the model here.
        "score": (sum(1 for r in answered if r["pass"]) / len(answered)) if answered else 0.0,
        "samples": len(answered),
        "errors": len(rows) - len(answered),
        "ttft_p50_ms": statistics.median(ttfts) if ttfts else None,
    }


async def evaluate(golden: List[Dict[str, Any]], models: List[str], stream: StreamFn,
                   concurrency: int = 3) -> Dict[str, Dict[str, Any]]:
    """Per model: overall score plus "by_type" scores (coding / design / behavioral / conceptual)."""
    rules = _eval_rules()
    sem = asyncio.Semaphore(concurrency)
    types = {it.get("id") or str(i): item_type(it) for i, it in enumerate(golden)}
    results: Dict[str, Dict[str, Any]] = {}
    for model in models:
        async def run(item: Dict[str, Any], idx: int) -> Dict[str, Any]:
            async with sem:
                got = await answer_one(stream, model, item["question"])
            verdict = rules.score_answer(item, got["answer"]) if not got["error"] else {"pass": False,
                                                                                        "failures": [got["error"]]}
            return {"id": item.get("id") or str(idx), "type": types[item.get("id") or str(idx)], **got, **verdict}
        rows = await asyncio.gather(*(run(it, i) for i, it in enumerate(golden)))
        by_type: Dict[str, Dict[str, Any]] = {}
        for qt in sorted({r["type"] for r in rows}):
            by_type[qt] = _summary([r for r in rows if r["type"] == qt])
        results[model] = {**_summary(rows), "by_type": by_type, "rows": rows}
    return results


async def write_scores(results: Dict[str, Dict[str, Any]], task: str, eval_set: str) -> int:
    """Upsert model_quality rows: one "any" row per model plus one per question type it answered. Models with
    errors on every item are skipped (no evidence). Returns how many models were written. A score that dropped by
    more than DROP_ALERT since the last run is logged as a warning (and still written)."""
    from sqlalchemy import select
    from app.db import database
    from app.db.models import ModelQuality
    from app.routing.quality import ANY, DROP_ALERT
    if database.SessionLocal is None:
        raise RuntimeError("DATABASE_URL is not configured")
    now = datetime.now(timezone.utc)
    written = 0
    async with database.SessionLocal() as db:
        for model, r in results.items():
            if not r["samples"]:
                continue
            per_type = [(ANY, r)] + [(qt, v) for qt, v in (r.get("by_type") or {}).items() if v["samples"]]
            for qt, v in per_type:
                row = (await db.execute(select(ModelQuality).where(
                    ModelQuality.task == task, ModelQuality.question_type == qt,
                    ModelQuality.model_id == model))).scalar_one_or_none()
                if row is None:
                    row = ModelQuality(task=task, question_type=qt, model_id=model, score=0.0, samples=0)
                    db.add(row)
                elif row.samples and float(row.score) - float(v["score"]) > DROP_ALERT:
                    logger.warning("[Routing] quality drop model=%s task=%s type=%s %.2f -> %.2f",
                                   model, task, qt, float(row.score), float(v["score"]))
                row.score, row.samples, row.ttft_p50_ms = float(v["score"]), int(v["samples"]), v["ttft_p50_ms"]
                row.eval_set, row.updated_at = eval_set[:120], now
            written += 1
        await db.commit()
    return written


def default_models(task: str = "live_answer") -> List[str]:
    """Every model Auto may use for live answers (the candidate list with every key configured)."""
    from app.services.ai_service import candidate_pool
    return [m for m in candidate_pool(None, "candidate interview", task=task) if m]


async def _provider_stream(prompt: str, system: str, model: str):
    """The model itself, with no fallback: a backup answering for a failed or rate-limited model would be scored
    (and timed) as that model. A failure is an error row instead, which doesn't count against quality."""
    from app.services import ai_service
    from app.services.llm_adapter import get_llm_adapter
    real = ai_service.resolve_model_by_task(model, system) or model
    plan = ai_service._attempt_plan(real, False, 0.3, streaming=True)
    att = next((a for a in plan.attempts if a.primary), plan.attempts[0])
    adapter = get_llm_adapter(att.provider)
    req = ai_service._request(prompt, system, att)
    if att.stream:
        async for chunk in adapter.stream(req):
            yield chunk
    else:
        yield (await adapter.generate(req)).text


def record_speed(results: Dict[str, Dict[str, Any]]) -> int:
    """Feed the eval's first-token times to the router's speed stats (B.4), so hedge timing and the speed part of
    the score start from real numbers instead of defaults after a deploy with no live traffic. Same server, same
    prompt shape as live answers. Returns how many samples were recorded."""
    from app.routing import route_stats
    n = 0
    for model, r in results.items():
        for row in r.get("rows") or []:
            ms = row.get("first_token_ms")
            if not row.get("error") and ms is not None:
                route_stats.record_ttft(model, float(ms))
                n += 1
    return n


async def run_job(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The "model_quality_eval" job: evaluate, write, reload the router's copy. Numbers only in the result."""
    golden_name = str(payload.get("golden") or DEFAULT_GOLDEN)
    task = str(payload.get("task") or "live_answer")
    rules = _eval_rules()
    golden = rules.load_golden(golden_path(golden_name))
    models = [m for m in (payload.get("models") or []) if isinstance(m, str) and m] or default_models(task)
    results = await evaluate(golden, models, _provider_stream, int(payload.get("concurrency") or 3))
    written = await write_scores(results, task, golden_name)
    speed_samples = record_speed(results)
    from app.routing.quality import quality_store
    await quality_store.refresh()
    summary = {m: {"score": round(r["score"], 3), "samples": r["samples"], "errors": r["errors"],
                   "by_type": {qt: round(v["score"], 3) for qt, v in r["by_type"].items()}}
               for m, r in results.items()}
    logger.info("[Routing] quality eval done: %d model(s), %d item(s), %d speed sample(s), task=%s",
                written, len(golden), speed_samples, task)
    return {"models_written": written, "items": len(golden), "task": task, "speed_samples": speed_samples,
            "results": summary}
