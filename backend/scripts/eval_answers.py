"""Golden answer set (LLD #65 / #40) and answer latency benchmark (LLD #66), against a running backend.

Each line of the golden file is one JSON object:

    {"id": "sd-01", "question": "How would you design a rate limiter?",
     "must_include": ["token bucket|sliding window", "redis"],   # every entry must appear; "a|b" = either
     "must_not_include": ["as an AI"],                            # none may appear
     "max_words": 250,                                            # optional length cap
     "experience_allowed": false}                                 # false: no first-person experience claims

Every question is sent to POST /api/v1/answer/stream (the web app's answer path) and scored with those rules.
Time to first token and total time are measured on the client, so they include network and queueing: the
same thing a user sees. The report gives the pass rate per rule and P50/P95 latencies; the LLD primary
KPI is first visible token < 1.5 s P95.

    # from Sutra-AI-APP/backend. Put your session token in RM_API_TOKEN in your own terminal (never pass it
    # on the command line or paste it anywhere); it is read from the environment and never printed.
    python scripts/eval_answers.py evals/golden_answers.example.jsonl
    python scripts/eval_answers.py my_golden.jsonl --repeat 3 --out bench --max-p95-ttft-ms 1500
    python scripts/eval_answers.py my_golden.jsonl --base http://localhost:8000 --model "Opus 5.5"

Every question is a real answer generation: it calls the LLM provider and counts toward that account's
daily answer limit and token balance. Reports: <out>.json (per question, with answers) and <out>.md.
"""
import argparse
import json
import math
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

DEFAULT_BASE = "https://round-mate-ai.onrender.com"

# First-person experience claims (LLD non-negotiable 2): only allowed when the golden item says so.
EXPERIENCE_PATTERNS = [
    r"\bI (?:built|designed|implemented|led|worked on|developed|deployed|migrated|owned|shipped)\b",
    r"\bin my (?:last|previous|current) (?:role|job|company|team|project)\b",
    r"\bat my (?:last|previous|current)? ?(?:company|job|team)\b",
    r"\bwhen I was at\b",
    r"\bI've (?:built|deployed|managed|led|shipped)\b",
]

# Models write typographic hyphens, quotes and spaces ("over‑fetching"); the rules are plain ASCII.
_PLAIN = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
                        "‘": "'", "’": "'", "“": '"', "”": '"', " ": " ", " ": " "})


def percentile(values: List[float], q: float) -> Optional[float]:
    """Nearest-rank percentile; None for no values."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = max(0, min(len(vals) - 1, math.ceil(q / 100.0 * len(vals)) - 1))
    return vals[k]


def score_answer(item: Dict[str, Any], answer: str) -> Dict[str, Any]:
    """Rule checks for one answer. Returns {"pass": bool, "failures": [...]}."""
    text = (answer or "").translate(_PLAIN)
    low = text.lower()
    failures: List[str] = []
    if not text.strip():
        failures.append("empty answer")
    for entry in item.get("must_include") or []:
        options = [o.strip().lower() for o in str(entry).split("|") if o.strip()]
        if options and not any(o in low for o in options):
            failures.append(f"missing: {entry}")
    for entry in item.get("must_not_include") or []:
        if str(entry).lower() in low:
            failures.append(f"forbidden: {entry}")
    max_words = item.get("max_words")
    if max_words and len(text.split()) > int(max_words):
        failures.append(f"too long: {len(text.split())} words > {max_words}")
    if not item.get("experience_allowed", False):
        for pat in EXPERIENCE_PATTERNS:
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                failures.append(f"experience claim: \"{m.group(0)}\"")
                break
    return {"pass": not failures, "failures": failures}


def load_golden(path: str) -> List[Dict[str, Any]]:
    items = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            item = json.loads(line)
            if not item.get("question"):
                raise ValueError(f"{path}:{n}: 'question' is required")
            item.setdefault("id", f"q{n:03d}")
            items.append(item)
    return items


def ask(client, base: str, token: str, question: str, model: Optional[str]) -> Dict[str, Any]:
    body = {"question": question, "source_type": "manual", "headline": False}
    if model:
        body["model"] = model
    t0 = time.perf_counter()
    ttft = None
    chunks: List[str] = []
    try:
        with client.stream("POST", f"{base.rstrip('/')}/api/v1/answer/stream", json=body,
                           headers={"Authorization": f"Bearer {token}"}) as res:
            if res.status_code != 200:
                res.read()
                return {"status": res.status_code, "error": res.text[:200], "ttft_ms": None,
                        "total_ms": round((time.perf_counter() - t0) * 1000), "answer": ""}
            for chunk in res.iter_text():
                if chunk and ttft is None and chunk.strip():
                    ttft = (time.perf_counter() - t0) * 1000
                chunks.append(chunk)
    except Exception as exc:
        return {"status": 0, "error": type(exc).__name__, "ttft_ms": None,
                "total_ms": round((time.perf_counter() - t0) * 1000), "answer": ""}
    return {"status": 200, "error": None, "ttft_ms": round(ttft) if ttft is not None else None,
            "total_ms": round((time.perf_counter() - t0) * 1000), "answer": "".join(chunks)}


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    ok = [r for r in rows if r["status"] == 200]
    ttft = [r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    total = [r["total_ms"] for r in ok]
    return {
        "requests": len(rows), "ok": len(ok), "errors": len(rows) - len(ok),
        "passed": sum(1 for r in ok if r["score"]["pass"]),
        "ttft_p50_ms": percentile(ttft, 50), "ttft_p95_ms": percentile(ttft, 95),
        "total_p50_ms": percentile(total, 50), "total_p95_ms": percentile(total, 95),
    }


def write_reports(out: str, rows: List[Dict[str, Any]], summary: Dict[str, Any], meta: Dict[str, Any]) -> None:
    with open(f"{out}.json", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": summary, "results": rows}, f, indent=2, ensure_ascii=False)
    s = summary
    pct = f"{100 * s['passed'] / s['ok']:.0f}%" if s["ok"] else "n/a"
    lines = [
        f"# Answer eval: {meta['golden']}", "",
        f"Backend `{meta['base']}`, model `{meta['model'] or 'default'}`, {meta['repeat']}x, run {meta['started']}.", "",
        "| Metric | Value |", "|---|---|",
        f"| Requests (ok / errors) | {s['requests']} ({s['ok']} / {s['errors']}) |",
        f"| Rule pass rate | {s['passed']}/{s['ok']} ({pct}) |",
        f"| First token P50 / P95 | {s['ttft_p50_ms']} / {s['ttft_p95_ms']} ms (LLD target P95 < 1500 ms) |",
        f"| Total P50 / P95 | {s['total_p50_ms']} / {s['total_p95_ms']} ms |", "",
        "| id | status | first token ms | total ms | result |", "|---|---|---|---|---|",
    ]
    for r in rows:
        res = "pass" if r["status"] == 200 and r["score"]["pass"] else "; ".join(r["score"]["failures"]) or (r["error"] or "error")
        lines.append(f"| {r['id']} | {r['status']} | {r['ttft_ms']} | {r['total_ms']} | {res} |")
    with open(f"{out}.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("golden")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--model", default=None)
    ap.add_argument("--repeat", type=int, default=1, help="ask every question N times (more latency samples)")
    ap.add_argument("--out", default="answer_eval")
    ap.add_argument("--max-p95-ttft-ms", type=float, default=None, help="exit 1 if first-token P95 is above this")
    ap.add_argument("--min-pass-rate", type=float, default=None, help="exit 1 if the rule pass rate (0-1) is below this")
    args = ap.parse_args(argv)

    token = (os.environ.get("RM_API_TOKEN") or "").strip()
    if not token:
        print("Set RM_API_TOKEN in your terminal first (your RoundMate session token).", file=sys.stderr)
        return 2
    import httpx
    items = load_golden(args.golden)
    meta = {"golden": os.path.basename(args.golden), "base": args.base, "model": args.model,
            "repeat": args.repeat, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    rows: List[Dict[str, Any]] = []
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
        for rep in range(args.repeat):
            for item in items:
                r = ask(client, args.base, token, item["question"], args.model)
                r["score"] = score_answer(item, r["answer"]) if r["status"] == 200 else {"pass": False, "failures": []}
                r["id"] = item["id"] if args.repeat == 1 else f"{item['id']}#{rep + 1}"
                rows.append(r)
                verdict = "pass" if r["score"]["pass"] else ("fail" if r["status"] == 200 else f"HTTP {r['status']}")
                print(f"{r['id']:<16} {verdict:<8} first token {r['ttft_ms']} ms, total {r['total_ms']} ms")
    summary = summarize(rows)
    write_reports(args.out, rows, summary, meta)
    print(json.dumps(summary, indent=2))
    print(f"Reports: {args.out}.md, {args.out}.json")
    failed = False
    if args.max_p95_ttft_ms is not None and (summary["ttft_p95_ms"] is None or summary["ttft_p95_ms"] > args.max_p95_ttft_ms):
        failed = True
    if args.min_pass_rate is not None and summary["ok"] and summary["passed"] / summary["ok"] < args.min_pass_rate:
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
