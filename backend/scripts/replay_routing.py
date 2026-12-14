"""Replay a candidate routing policy over past route_decisions (Intelligence Routing LLD B.12).

    # from Sutra-AI-APP/backend, with DATABASE_URL in your environment / backend/.env (never on the command line)
    python scripts/replay_routing.py --weights '{"w_quality": 4.0, "w_latency": 0.8}' --days 7
    python scripts/replay_routing.py --weights '{"vary_margin": 0.1}' --from-json decisions.json

Makes no provider calls and changes nothing. Reads ids, model ids, timings and reason codes only. To try the
candidate on real traffic afterwards: ROUTING_CANARY_WEIGHTS=<same JSON> and ROUTING_CANARY_PERCENT=10.
"""
import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

_FIELDS = ("created_at", "task", "chain", "model_used", "first_token_ms", "status", "question_type", "failovers",
           "hedged", "reasons", "policy_version")


async def load_rows(days: float) -> List[Dict[str, Any]]:
    from sqlalchemy import select
    from app.db import database
    from app.db.models import RouteDecision
    if database.SessionLocal is None:
        raise SystemExit("DATABASE_URL is not configured")
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with database.SessionLocal() as db:
        rows = (await db.execute(select(RouteDecision).where(RouteDecision.created_at >= since))).scalars().all()
    return [{f: getattr(r, f, None) for f in _FIELDS} for r in rows]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--weights", required=True, help="JSON weight overrides for the candidate policy")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--from-json", default="", help="a JSON list of decision rows instead of the database")
    args = ap.parse_args(argv)
    if args.from_json:
        with open(args.from_json, encoding="utf-8") as f:
            rows = json.load(f)
    else:
        rows = asyncio.run(load_rows(args.days))
    from app.routing.quality import quality_store
    from app.routing.replay import replay
    if not args.from_json:
        asyncio.run(quality_store.refresh())
    report: Dict[str, Any] = replay(rows, args.weights, quality_store)
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
