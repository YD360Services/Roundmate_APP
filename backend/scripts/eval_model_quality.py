"""Quality loop for the router (R7 phase 4): score each configured model on the golden answer set, write model_quality.

For every model, every golden question is answered in-process with the live-answer prompt (no candidate background,
so experience questions also check that nothing is invented), then scored with the same rules as
scripts/eval_answers.py. The pass rate becomes model_quality.score for task "live_answer"; the router reloads the
table every 10 minutes and adds W_QUALITY x (1 - score) to each model's routing score.

    # from Sutra-AI-APP/backend, with provider keys in your environment / backend/.env (never on the command line)
    python scripts/eval_model_quality.py evals/golden_answers.starter.jsonl --dry-run
    python scripts/eval_model_quality.py evals/golden_answers.starter.jsonl --models gemini-3.8-flash,gpt-4o-mini
    python scripts/eval_model_quality.py evals/golden_answers.starter.jsonl --write      # needs DATABASE_URL

Every question is a real provider call (costs tokens). Nothing is written unless --write is given. Answers are kept
in the local report only (<out>.json), never in the database or logs.
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from eval_answers import load_golden, score_answer  # noqa: E402

StreamFn = Callable[[str, str, str], Any]   # (prompt, system_prompt, model) -> async iterator of chunks


def default_models() -> List[str]:
    from app.services.ai_service import failover_model_chain
    return [m for m in failover_model_chain(None, "candidate interview", task="live_answer") if m]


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


async def evaluate(golden: List[Dict[str, Any]], models: List[str], stream: StreamFn,
                   concurrency: int = 3) -> Dict[str, Dict[str, Any]]:
    sem = asyncio.Semaphore(concurrency)
    results: Dict[str, Dict[str, Any]] = {}
    for model in models:
        async def run(item: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                got = await answer_one(stream, model, item["question"])
            verdict = score_answer(item, got["answer"]) if not got["error"] else {"pass": False,
                                                                                  "failures": [got["error"]]}
            return {"id": item["id"], **got, **verdict}
        rows = await asyncio.gather(*(run(it) for it in golden))
        answered = [r for r in rows if not r["error"]]
        ttfts = [r["first_token_ms"] for r in answered if r["first_token_ms"] is not None]
        results[model] = {
            # Quality is judged on answers only; provider errors (rate limits, no credits) are the router's error
            # rate, not a quality signal, so they don't count against the model here.
            "score": (sum(1 for r in answered if r["pass"]) / len(answered)) if answered else 0.0,
            "samples": len(answered),
            "errors": len(rows) - len(answered),
            "ttft_p50_ms": statistics.median(ttfts) if ttfts else None,
            "rows": rows,
        }
    return results


async def write_scores(results: Dict[str, Dict[str, Any]], task: str, eval_set: str) -> int:
    """Upsert one model_quality row per model. Models with errors on every item are skipped (no evidence)."""
    from datetime import datetime
    from sqlalchemy import select
    from app.db import database
    from app.db.models import ModelQuality
    if database.SessionLocal is None:
        raise SystemExit("DATABASE_URL is not configured")
    n = 0
    async with database.SessionLocal() as db:
        for model, r in results.items():
            if not r["samples"]:
                continue
            row = (await db.execute(select(ModelQuality).where(ModelQuality.task == task,
                                                               ModelQuality.model_id == model))).scalar_one_or_none()
            if row is None:
                row = ModelQuality(task=task, model_id=model, score=0.0, samples=0)
                db.add(row)
            row.score, row.samples, row.ttft_p50_ms = float(r["score"]), int(r["samples"]), r["ttft_p50_ms"]
            row.eval_set, row.updated_at = eval_set[:120], datetime.utcnow()
            n += 1
        await db.commit()
    return n


def _provider_stream(prompt: str, system: str, model: str):
    from app.services.ai_service import stream_llm
    return stream_llm(prompt, system, model=model)


def main(argv: Optional[List[str]] = None, stream: Optional[StreamFn] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("golden")
    ap.add_argument("--models", default="", help="comma-separated model ids (default: every configured provider)")
    ap.add_argument("--task", default="live_answer")
    ap.add_argument("--write", action="store_true", help="upsert model_quality rows (needs DATABASE_URL)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan; make no provider calls")
    ap.add_argument("--out", default="model_quality")
    ap.add_argument("--concurrency", type=int, default=3)
    args = ap.parse_args(argv)

    golden = load_golden(args.golden)
    models = [m.strip() for m in args.models.split(",") if m.strip()] or default_models()
    if args.dry_run:
        print(f"{len(golden)} questions x {len(models)} models = {len(golden) * len(models)} provider calls")
        for m in models:
            print(f"  {m}")
        return 0
    results = asyncio.run(evaluate(golden, models, stream or _provider_stream, args.concurrency))
    with open(f"{args.out}.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print("| Model | Pass rate | Answered | Errors | First token p50 ms |\n|---|---|---|---|---|")
    for m, r in results.items():
        ttft = f"{r['ttft_p50_ms']:.0f}" if r["ttft_p50_ms"] is not None else "-"
        print(f"| {m} | {r['score']:.2f} | {r['samples']} | {r['errors']} | {ttft} |")
    if args.write:
        n = asyncio.run(write_scores(results, args.task, os.path.basename(args.golden)))
        print(f"model_quality: {n} rows written for task {args.task}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
