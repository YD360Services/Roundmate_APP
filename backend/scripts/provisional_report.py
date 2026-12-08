"""Provisional answer report (LLD #26, #27, #45): how many provisional answers were used and how many were wasted.

Read-only. Counts `answer_generations` rows by outcome over the last N days; prints no answer text, no ids.
  promoted    the provisional answer became the final answer (exact input/context/policy match, LLD #27)
  superseded  a fresh final answer replaced it (question changed)
  discarded   thrown away without a final answer (prediction abandoned, session ended)
  other       still open or cancelled/failed

    # from Sutra-AI-APP/backend, with DATABASE_URL set in your own terminal (never paste it into chat)
    python scripts/provisional_report.py               # last 7 days
    python scripts/provisional_report.py --days 30 --json

Survival rate = promoted / (promoted + superseded + discarded). It tells whether provisional generation pays for
its extra LLM cost; with PROVISIONAL_ANSWERS_ENABLED off the report is empty.
"""
import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

OUTCOMES = ("promoted", "superseded", "discarded")

SQL = """
SELECT is_provisional, status, COALESCE(model_id, '') AS model_id, COUNT(*) AS n
FROM answer_generations
WHERE created_at >= :since
GROUP BY is_provisional, status, COALESCE(model_id, '')
"""


def summarize(rows: Iterable[Tuple[Any, str, str, int]]) -> Dict[str, Any]:
    """rows: (is_provisional, status, model_id, count)."""
    prov: Dict[str, int] = {k: 0 for k in (*OUTCOMES, "other")}
    by_model: Dict[str, Dict[str, int]] = {}
    finals = 0
    for is_prov, status, model, n in rows:
        n = int(n)
        if not bool(is_prov):
            finals += n
            continue
        key = status if status in OUTCOMES else "other"
        prov[key] += n
        m = by_model.setdefault(model or "unknown", {k: 0 for k in (*OUTCOMES, "other")})
        m[key] += n

    def rate(d: Dict[str, int]) -> Optional[float]:
        decided = sum(d[k] for k in OUTCOMES)
        return round(d["promoted"] / decided, 3) if decided else None

    return {
        "provisional": prov,
        "provisional_total": sum(prov.values()),
        "survival_rate": rate(prov),
        "final_generations": finals,
        "by_model": {m: {**d, "survival_rate": rate(d)} for m, d in sorted(by_model.items())},
    }


async def fetch(database_url: str, days: int) -> List[Tuple[Any, str, str, int]]:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    url = database_url
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    engine = create_async_engine(url)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        async with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            else:
                since = since.replace(tzinfo=None)
            res = await conn.execute(text(SQL), {"since": since})
            return [tuple(r) for r in res.all()]  # type: ignore[misc]
    finally:
        await engine.dispose()


def render(report: Dict[str, Any], days: int) -> str:
    p = report["provisional"]
    sr = report["survival_rate"]
    lines = [
        f"Provisional answers, last {days} days: {report['provisional_total']}",
        f"  promoted {p['promoted']}  superseded {p['superseded']}  discarded {p['discarded']}  other {p['other']}",
        f"  survival rate: {'n/a (no decided provisional answers)' if sr is None else f'{sr:.1%}'}",
        f"Final generations: {report['final_generations']}",
    ]
    if report["by_model"]:
        lines.append("By model:")
        for m, d in report["by_model"].items():
            r = d["survival_rate"]
            lines.append(f"  {m:<32} promoted {d['promoted']:>5}  superseded {d['superseded']:>5}  "
                         f"discarded {d['discarded']:>5}  survival {'n/a' if r is None else f'{r:.1%}'}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print("DATABASE_URL is not set (set it in your own terminal).", file=sys.stderr)
        return 2
    report = summarize(asyncio.run(fetch(url, args.days)))
    print(json.dumps(report, indent=2) if args.json else render(report, args.days))
    return 0


if __name__ == "__main__":
    sys.exit(main())
