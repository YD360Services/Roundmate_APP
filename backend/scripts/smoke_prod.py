"""Read-only production smoke test for deploys and the staged cutover (LLD #68, runbook section 6).

Checks, without credentials and without writing anything:
  1. /health is healthy and every dependency (postgres, valkey, asr, llm) is ok
  2. /ready returns 200 (only fatal config errors make it 503) and the DB is at this build's Alembic head
  3. the OpenAPI schema serves the /api/v1 contract (answer stream, WS ticket, sessions)
  4. /health/redis-e2e is admin-only (403 without auth = production mode is on)
  5. a socket with no credentials is refused: WS_REJECTED with close_code 4401 within 3 s
  6. a socket from a foreign Origin is refused the same way
  7. legacy fixed-id socket routes are closed (WS_REJECTED 4404)
  8. /metrics is not public (404 when off, 401 without the scrape token)

    # from Sutra-AI-APP/backend
    python scripts/smoke_prod.py                       # against https://round-mate-ai.onrender.com
    python scripts/smoke_prod.py --base https://staging.example.com

Exit code 0 when every check passes, 1 otherwise. Run it after every deploy and before shifting traffic.
"""
import argparse
import asyncio
import json
import sys
import uuid
from typing import Callable, List, Optional, Tuple

DEFAULT_BASE = "https://round-mate-ai.onrender.com"


async def ws_refusal(url: str, origin: Optional[str], timeout_s: float = 3.0) -> Tuple[Optional[int], str]:
    """(close_code announced by WS_REJECTED or carried by the close frame, detail)."""
    import websockets
    headers = {"Origin": origin} if origin else {}
    try:
        async with websockets.connect(url, additional_headers=headers, open_timeout=15, ping_interval=None) as ws:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout_s)
            except websockets.ConnectionClosed as e:
                return (e.rcvd.code if e.rcvd else None), "closed without a notice"
            except asyncio.TimeoutError:
                return None, f"no refusal within {timeout_s:.0f}s"
            try:
                msg = json.loads(raw)
            except ValueError:
                return None, "non-JSON first frame"
            if msg.get("code") == "WS_REJECTED":
                return int(msg.get("close_code") or 0), "WS_REJECTED"
            return None, f"unexpected first event {msg.get('event') or msg.get('type')}"
    except Exception as exc:  # handshake refused outright also counts as "not accepted"
        return 0, f"handshake refused ({type(exc).__name__})"


def run(base: str) -> List[Tuple[str, bool, str]]:
    import httpx
    base = base.rstrip("/")
    wss = base.replace("https://", "wss://").replace("http://", "ws://")
    results: List[Tuple[str, bool, str]] = []

    def check(name: str, fn: Callable[[], Tuple[bool, str]]) -> None:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"error: {type(exc).__name__}"
        results.append((name, ok, detail))

    with httpx.Client(timeout=20.0) as c:
        def health():
            r = c.get(f"{base}/health")
            body = r.json()
            deps = body.get("checks", {}).get("dependencies", {})
            bad = [d for d, v in deps.items() if v.get("status") != "ok"]
            return (r.status_code == 200 and body.get("status") == "healthy" and not bad,
                    f"HTTP {r.status_code}, status {body.get('status')}, degraded: {bad or 'none'}")
        check("health", health)

        def ready():
            r = c.get(f"{base}/ready")
            body = r.json()
            schema = body.get("schema") or {}
            pending = schema.get("status") == "pending"
            detail = f"HTTP {r.status_code} {body.get('status')}, schema {schema.get('status', 'not reported')}"
            if pending:
                detail += f" (db {schema.get('db')} vs code {schema.get('code_head')}: run alembic upgrade head)"
            return r.status_code == 200 and not pending, detail
        check("ready", ready)

        def openapi():
            r = c.get(f"{base}/openapi.json")
            paths = r.json().get("paths", {}) if r.status_code == 200 else {}
            need = ["/api/v1/answer/stream", "/api/v1/ws/ticket", "/api/v1/sessions"]
            missing = [p for p in need if p not in paths]
            return r.status_code == 200 and not missing, f"HTTP {r.status_code}, missing: {missing or 'none'}"
        check("openapi /api/v1", openapi)

        def redis_e2e():
            r = c.get(f"{base}/health/redis-e2e")
            return r.status_code in (401, 403), f"HTTP {r.status_code} (expect 401/403 in production)"
        check("admin-only diagnostics", redis_e2e)

        def metrics():
            r = c.get(f"{base}/metrics")
            return r.status_code in (401, 404), f"HTTP {r.status_code} (expect 404 off / 401 no token)"
        check("metrics not public", metrics)

    def ws_check(path: str, origin: Optional[str], want: int) -> Tuple[bool, str]:
        code, detail = asyncio.run(ws_refusal(f"{wss}{path}", origin))
        return code == want, f"close_code {code} ({detail}), want {want}"

    sid = str(uuid.uuid4())
    check("ws refuses no credentials", lambda: ws_check(f"/ws/audio/{sid}", "https://www.roundmateai.com", 4401))
    check("ws refuses foreign Origin", lambda: ws_check(f"/ws/audio/{sid}", "https://evil.example.com", 4401))
    check("legacy ws routes closed", lambda: ws_check("/ws/deepgram", "https://www.roundmateai.com", 4404))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=DEFAULT_BASE)
    args = ap.parse_args(argv)
    results = run(args.base)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<28} {detail}")
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed against {args.base}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
