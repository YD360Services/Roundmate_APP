"""Outage test against a real local server (server.py): break one dependency at a time while people use the app.

    cd backend
    .venv\\Scripts\\python.exe scripts\\loadtest\\outage.py        # about a minute

  1. cache hangs     the cache accepts connections but stops answering (worse than a clean failure)
  2. AI down         every provider is unavailable
  3. database stuck  another process holds the database locked
  4. server killed   no clean shutdown, then a restart on the same database

For each: nobody waits longer than LIMIT_S, nobody gets a made-up success, and service returns by itself once the
dependency is back. Exit code 1 when any check fails. Everything is local and simulated; it costs nothing.
"""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Tuple

import httpx

import run as lt

WORK = os.path.join(lt.HERE, ".work", "outage")
DOWN = os.path.join(WORK, "ai-down")
DB = os.path.join(WORK, "loadtest.db")
PORT, PEOPLE, LIMIT_S = 8775, 10, 20.0
failures: List[str] = []


class FakeCache:
    """The few commands the app needs, in memory. Anything else is an error, which the app must tolerate too."""

    def __init__(self) -> None:
        self.data: Dict[bytes, bytes] = {}
        self.hung = False
        self.calls = 0
        self.port = 0

    async def start(self) -> None:
        server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]

    def _answer(self, a: List[bytes]) -> bytes:
        cmd = a[0].upper()
        if cmd == b"PING":
            return b"+PONG\r\n"
        if cmd == b"GET":
            v = self.data.get(a[1])
            return b"$-1\r\n" if v is None else b"$%d\r\n%s\r\n" % (len(v), v)
        if cmd == b"SET":
            if b"NX" in [x.upper() for x in a[3:]] and a[1] in self.data:
                return b"$-1\r\n"
            self.data[a[1]] = a[2]
            return b"+OK\r\n"
        if cmd == b"DEL":
            return b":%d\r\n" % sum(self.data.pop(k, None) is not None for k in a[1:])
        return b"-ERR unknown command\r\n"

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while True:
                n = int((await r.readuntil(b"\r\n"))[1:])
                args = []
                for _ in range(n):
                    size = int((await r.readuntil(b"\r\n"))[1:])
                    args.append((await r.readexactly(size + 2))[:-2])
                self.calls += 1
                while self.hung:
                    await asyncio.sleep(0.1)
                w.write(self._answer(args))
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            w.close()


def check(name: str, ok: bool, detail: Any = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    if not ok:
        failures.append(name)


async def ask_all(base: str, people: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    async def one(tok: str, sid: str) -> Dict[str, Any]:
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(base_url=base, timeout=60.0) as c:
                r = await c.post("/api/v1/answer/stream", headers={"Authorization": f"Bearer {tok}"},
                                 json={"session_id": sid, "question": lt.QUESTION})
            return {"status": r.status_code, "s": time.perf_counter() - t0, "answered": "token bucket" in r.text}
        except httpx.HTTPError as e:
            return {"status": type(e).__name__, "s": time.perf_counter() - t0, "answered": False}
    return list(await asyncio.gather(*(one(*p) for p in people)))


def seen(rs: List[Dict[str, Any]]) -> str:
    return f"answered {sum(r['answered'] for r in rs)}/{len(rs)}, statuses " \
           f"{sorted({str(r['status']) for r in rs})}, slowest {max(r['s'] for r in rs):.1f}s"


def all_answered(rs: List[Dict[str, Any]]) -> bool:
    return all(r["answered"] for r in rs)


def in_time(rs: List[Dict[str, Any]]) -> bool:
    return max(r["s"] for r in rs) < LIMIT_S


async def main() -> None:
    os.makedirs(WORK, exist_ok=True)
    for f in ("loadtest.db", "loadtest.db-journal", "tokens.json", "ai-down"):
        if os.path.exists(os.path.join(WORK, f)):
            os.remove(os.path.join(WORK, f))
    cache = FakeCache()
    await cache.start()
    env = dict(os.environ, LT_PORT=str(PORT), LT_DG_PORT=str(PORT + 1), LT_WORKDIR=WORK, LT_USERS=str(PEOPLE),
               LT_TOKENS_FILE=os.path.join(WORK, "tokens.json"), LT_MEM_FILE=os.path.join(WORK, "memory.jsonl"),
               LT_REDIS_URL=f"redis://127.0.0.1:{cache.port}/0?protocol=2", LT_AI_DOWN_FILE=DOWN,
               JWT_SECRET="local-outage-test-only-" + "x" * 32, ENTITLEMENT_MODE="off", PYTHONIOENCODING="utf-8")
    base = f"http://127.0.0.1:{PORT}"
    proc = await asyncio.to_thread(lt.start_server, env)
    try:
        tokens = json.load(open(os.path.join(WORK, "tokens.json"), encoding="utf-8"))
        people = list((await lt.prepare_sessions(base, tokens)).items())
        print("Normal")
        rs = await ask_all(base, people)
        check("everyone is answered", all_answered(rs), seen(rs))
        check("the cache is really in use", cache.calls > 10, f"{cache.calls} calls")

        print("Cache hangs")
        cache.hung = True
        rs = await ask_all(base, people)
        check("everyone is still answered", all_answered(rs), seen(rs))
        check(f"within {LIMIT_S:.0f}s", in_time(rs))
        rs = await ask_all(base, people)
        check("second round too", all_answered(rs) and in_time(rs), seen(rs))
        cache.hung = False
        rs = await ask_all(base, people)
        check("normal again afterwards", all_answered(rs), seen(rs))

        print("AI providers down")
        open(DOWN, "w").close()
        rs = await ask_all(base, people)
        check("no made-up answers", not any(r["answered"] for r in rs), seen(rs))
        check("told quickly", in_time(rs))
        os.remove(DOWN)
        rs = await ask_all(base, people)
        check("normal again afterwards", all_answered(rs), seen(rs))

        print("Database locked by something else")
        lock = sqlite3.connect(DB, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        rs = await ask_all(base, people)
        check("nobody hangs", in_time(rs), seen(rs))
        async with httpx.AsyncClient(base_url=base, timeout=60.0) as c:
            r = await c.post("/api/v1/sessions", headers={"Authorization": f"Bearer {people[0][0]}"},
                             json={"company_name": "Lost", "role_name": "X"})
            check("a save that failed is not reported as saved", r.status_code >= 400, r.status_code)
        lock.execute("ROLLBACK")
        lock.close()
        rs = await ask_all(base, people)
        check("normal again afterwards", all_answered(rs), seen(rs))

        print("Server killed in the middle of answers")
        asking = asyncio.create_task(ask_all(base, people))
        await asyncio.sleep(0.8)
        proc.kill()
        proc.wait(timeout=20)
        rs = await asking
        check("a cut-off answer is an error, not a short answer", not any(r["status"] == 200 for r in rs), seen(rs))
        proc = await asyncio.to_thread(lt.start_server, env)
        async with httpx.AsyncClient(base_url=base, timeout=30.0) as c:
            kept = 0
            for tok, sid in people:
                r = await c.get("/api/v1/sessions", headers={"Authorization": f"Bearer {tok}"})
                kept += r.status_code == 200 and any(s["id"] == sid for s in r.json())
        check("everyone's sessions are still there after the restart", kept == len(people), f"{kept}/{len(people)}")
        rs = await ask_all(base, people)
        check("answers work after the restart", all_answered(rs), seen(rs))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
    print(f"\n{'ALL PASSED' if not failures else 'FAILED: ' + '; '.join(failures)}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
