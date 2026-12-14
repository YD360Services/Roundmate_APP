"""Quality loop for the router (R7 phase 4): score each configured model on the golden answer set, write model_quality
(one row per model for all questions, plus one per question type: coding / design / behavioral / conceptual).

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
import sys
from typing import Any, Callable, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from eval_answers import load_golden  # noqa: E402

StreamFn = Callable[[str, str, str], Any]   # (prompt, system_prompt, model) -> async iterator of chunks


# The scoring and writing live in app/routing/evals.py, shared with the admin-triggered job
# (POST /api/admins/routing/evals). Kept importable from here for existing callers.
from app.routing.evals import (answer_one, default_models, evaluate,  # noqa: E402,F401
                               write_scores, _provider_stream)


def main(argv: Optional[List[str]] = None, stream: Optional[StreamFn] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("golden")
    ap.add_argument("--models", default="", help="comma-separated model ids (default: every model Auto may use)")
    ap.add_argument("--task", default="live_answer")
    ap.add_argument("--write", action="store_true", help="upsert model_quality rows (needs DATABASE_URL)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan; make no provider calls")
    ap.add_argument("--out", default="model_quality")
    ap.add_argument("--concurrency", type=int, default=3)
    args = ap.parse_args(argv)

    golden = load_golden(args.golden)
    models = [m.strip() for m in args.models.split(",") if m.strip()] or default_models(args.task)
    if args.dry_run:
        print(f"{len(golden)} questions x {len(models)} models = {len(golden) * len(models)} provider calls")
        for m in models:
            print(f"  {m}")
        return 0
    results = asyncio.run(evaluate(golden, models, stream or _provider_stream, args.concurrency))
    with open(f"{args.out}.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print("| Model | Pass rate | Answered | Errors | First token p50 ms | By type |\n|---|---|---|---|---|---|")
    for m, r in results.items():
        ttft = f"{r['ttft_p50_ms']:.0f}" if r["ttft_p50_ms"] is not None else "-"
        by_type = ", ".join(f"{qt} {v['score']:.2f} ({v['samples']})" for qt, v in r.get("by_type", {}).items())
        print(f"| {m} | {r['score']:.2f} | {r['samples']} | {r['errors']} | {ttft} | {by_type} |")
    if args.write:
        n = asyncio.run(write_scores(results, args.task, os.path.basename(args.golden)))
        print(f"model_quality: {n} rows written for task {args.task}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
