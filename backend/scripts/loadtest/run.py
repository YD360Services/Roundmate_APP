"""Sustained-load and concurrent-request test against a real local server (see server.py).

    cd backend
    .venv\\Scripts\\python.exe scripts\\loadtest\\run.py                 # full run, about 3-4 minutes
    .venv\\Scripts\\python.exe scripts\\loadtest\\run.py --quick         # smoke run, under a minute
    .venv\\Scripts\\python.exe scripts\\loadtest\\run.py --parse thread  # parse uploads in-thread (old behaviour)

Phases:
  1. Concurrency ladder: C concurrent clients streaming answers (POST /api/v1/answer/stream), C in 1/10/25/50.
     Time to first answer byte (TTFB) and full-answer time are measured at the client; the simulated provider
     adds LT_TTFT_MS (400 ms) before its first token, so anything above that is our own overhead.
  2. Live answers while documents upload: 10 concurrent answer streams while 3 clients upload a 60-page PDF
     over and over. Compares answer TTFB with phase 1 at C=10. This is what parser isolation is for.
  3. Live WebSocket sessions: C concurrent /ws/audio connections (ticket auth) streaming audio frames; a fake
     Deepgram speaks a question every 6 s and the server answers over the socket. Measures final transcript ->
     first answer token at the client (the LLD's < 1.5 s KPI, minus the simulated provider's 400 ms), heartbeat
     round trips, and server memory before/after disconnect (per-session state must be released).

Server memory (RSS and private) is sampled every 0.5 s for the whole run. Results go to
.work/results-<timestamp>.json, and a summary is printed. No content is logged; the PDF and answers are synthetic.
"""
import argparse
import asyncio
import json
import os
import statistics
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, ".work")
QUESTION = "How would you design a rate limiter for a public API?"


def pct(vals: List[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, int(q * len(s)))], 1)


def summary(vals: List[float]) -> Dict[str, float]:
    return {"n": len(vals), "p50": pct(vals, 0.5), "p95": pct(vals, 0.95), "max": round(max(vals), 1) if vals else 0.0}


def error_kinds(rs: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rs:
        if not r.get("ok"):
            k = r.get("error") or f"http_{r.get('status')}"
            out[k] = out.get(k, 0) + 1
    return out


def make_pdf(pages: int = 60, lines: int = 45) -> bytes:
    """A plain multi-page text PDF built by hand (no extra dependency), about 2,700 lines of text to parse."""
    objs: List[bytes] = []
    kids = []
    font_id = 3
    page_ids = []
    next_id = 4
    content_ids = []
    for p in range(pages):
        page_ids.append(next_id)
        content_ids.append(next_id + 1)
        next_id += 2
    for p in range(pages):
        kids.append(f"{page_ids[p]} 0 R")
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for p in range(pages):
        text_ops = ["BT /F1 9 Tf 40 800 Td 11 TL"]
        for i in range(lines):
            line = (f"Section {p}.{i}: designed event-driven services with Kafka, Redis and PostgreSQL; "
                    f"reduced p95 latency by {10 + (i % 50)} percent across {3 + i % 9} regions.")
            text_ops.append(f"({line}) Tj T*")
        text_ops.append("ET")
        stream = "\n".join(text_ops).encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 {font_id} 0 R >> >> "
                    f"/Contents {content_ids[p]} 0 R >>".encode())
        objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


class Memory:
    def __init__(self, path: str):
        self.path = path

    def window(self, t0: float, t1: float) -> Dict[str, float]:
        rows = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    if t0 <= r["t"] <= t1:
                        rows.append(r)
        except OSError:
            pass
        if not rows:
            return {}
        return {"rss_start": rows[0]["rss_mb"], "rss_peak": max(r["rss_mb"] for r in rows),
                "rss_end": rows[-1]["rss_mb"], "private_start": rows[0]["private_mb"],
                "private_peak": max(r["private_mb"] for r in rows), "private_end": rows[-1]["private_mb"],
                "threads_peak": max(r["threads"] for r in rows)}

    def now(self) -> Dict[str, float]:
        try:
            with open(self.path, encoding="utf-8") as f:
                last = f.readlines()[-1]
            return json.loads(last)
        except (OSError, IndexError):
            return {}


async def one_answer(client: httpx.AsyncClient, token: str, sid: str) -> Dict[str, Any]:
    t0 = time.perf_counter()
    first: Optional[float] = None
    size = 0
    try:
        async with client.stream("POST", "/api/v1/answer/stream", headers={"Authorization": f"Bearer {token}"},
                                 json={"session_id": sid, "question": QUESTION}) as r:
            status = r.status_code
            async for chunk in r.aiter_bytes():
                if chunk and first is None:
                    first = (time.perf_counter() - t0) * 1000.0
                size += len(chunk)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    total = (time.perf_counter() - t0) * 1000.0
    return {"ok": status == 200 and size > 200, "status": status, "ttfb_ms": first, "total_ms": total, "bytes": size}


async def answer_load(base: str, tokens: List[str], sessions: Dict[str, str], concurrency: int,
                      per_worker: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    limits = httpx.Limits(max_connections=concurrency + 5, max_keepalive_connections=concurrency + 5)
    async with httpx.AsyncClient(base_url=base, timeout=60.0, limits=limits) as client:
        async def worker(w: int) -> None:
            for i in range(per_worker):
                tok = tokens[(w * per_worker + i) % len(tokens)]
                results.append(await one_answer(client, tok, sessions[tok]))
        await asyncio.gather(*(worker(w) for w in range(concurrency)))
    return results


async def uploader(base: str, token: str, pdf: bytes, stop: asyncio.Event, out: List[float], errors: List[str]) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=300.0) as client:
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                r = await client.post("/api/v1/knowledge/upload", headers={"Authorization": f"Bearer {token}"},
                                      files={"file": ("load.pdf", pdf, "application/pdf")},
                                      data={"document_type": "document"})
                if r.status_code == 200:
                    out.append((time.perf_counter() - t0) * 1000.0)
                else:
                    errors.append(str(r.status_code))
            except Exception as exc:
                errors.append(type(exc).__name__)


async def ws_phase(base: str, tokens: List[str], sessions: Dict[str, str], concurrency: int,
                   seconds: float) -> Dict[str, Any]:
    """C live sessions: audio frames every 250 ms, heartbeat every 2 s; the fake Deepgram speaks a question every
    6 s and the server answers over the socket. Measures final transcript -> first answer delta at the client."""
    import websockets
    rtts: List[float] = []
    to_first_token: List[float] = []
    answers_done = [0]
    outcomes: Dict[str, int] = {}
    ws_base = base.replace("http://", "ws://")
    frame = bytes(8000)   # 250 ms of 16 kHz mono 16-bit silence

    async def one(i: int) -> None:
        tok = tokens[i % len(tokens)]
        sid = sessions[tok]
        try:
            async with httpx.AsyncClient(base_url=base, timeout=30.0) as c:
                r = await c.post(f"/api/v1/ws/ticket?session_id={sid}", headers={"Authorization": f"Bearer {tok}"})
                if r.status_code != 200:
                    outcomes[f"ticket_{r.status_code}"] = outcomes.get(f"ticket_{r.status_code}", 0) + 1
                    return
                ticket = r.json()["ticket"]
            async with websockets.connect(f"{ws_base}/ws/audio/{sid}?ticket={ticket}&encoding=linear16&sample_rate=16000",
                                          open_timeout=15, max_size=2 ** 22) as ws:
                end = time.perf_counter() + seconds
                pings: Dict[float, float] = {}
                final_at: List[Optional[float]] = [None]

                async def send_audio() -> None:
                    n = 0
                    while time.perf_counter() < end:
                        await ws.send(frame)
                        n += 1
                        if n % 8 == 0:
                            ts = time.time()
                            pings[ts] = time.perf_counter()
                            await ws.send(json.dumps({"event": "heartbeat.ping", "payload": {"timestamp": ts}}))
                        await asyncio.sleep(0.25)

                async def receive() -> None:
                    while time.perf_counter() < end + 2:
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end + 2 - time.perf_counter()))
                        except asyncio.TimeoutError:
                            return
                        if not isinstance(msg, str):
                            continue
                        try:
                            evt = json.loads(msg)
                        except ValueError:
                            continue
                        name = evt.get("event") or ""
                        if name == "heartbeat.pong" and pings:
                            t0 = pings.pop(min(pings))
                            rtts.append((time.perf_counter() - t0) * 1000.0)
                        elif name == "transcript.final":
                            final_at[0] = time.perf_counter()
                        elif evt.get("type") == "pipeline_update" and evt.get("ready_for_answer") and evt.get("prediction"):
                            # Same as the web client: ask for the answer once the question is complete.
                            await ws.send(json.dumps({"event": "answer.request", "question": evt["prediction"],
                                                      "question_id": str(time.time())}))
                        elif name == "answer.final.delta" and final_at[0] is not None:
                            to_first_token.append((time.perf_counter() - final_at[0]) * 1000.0)
                            final_at[0] = None
                        elif name == "answer.final.completed":
                            answers_done[0] += 1

                await asyncio.gather(send_audio(), receive())
            outcomes["completed"] = outcomes.get("completed", 0) + 1
        except Exception as exc:
            name = type(exc).__name__
            code = getattr(getattr(exc, "rcvd", None), "code", None)
            key = f"{name}:{code}" if code else name
            outcomes[key] = outcomes.get(key, 0) + 1

    await asyncio.gather(*(one(i) for i in range(concurrency)))
    return {"connections": concurrency, "seconds": seconds, "outcomes": outcomes, "answers_completed": answers_done[0],
            "final_transcript_to_first_token_ms": summary(to_first_token), "pong_rtt_ms": summary(rtts)}


async def prepare_sessions(base: str, tokens: List[str]) -> Dict[str, str]:
    sessions: Dict[str, str] = {}
    async with httpx.AsyncClient(base_url=base, timeout=30.0) as client:
        for tok in tokens:
            r = await client.post("/api/v1/sessions", headers={"Authorization": f"Bearer {tok}"},
                                  json={"company_name": "Acme", "role_name": "Backend Engineer"})
            r.raise_for_status()
            sessions[tok] = r.json()["id"]
    return sessions


def start_server(env: Dict[str, str]) -> subprocess.Popen:
    # LT_SERVER_PYTHON_ARGS wraps the server, e.g. "-m memray run --trace-python-allocators -o server.bin".
    wrapper = shlex.split(env.get("LT_SERVER_PYTHON_ARGS", ""))
    # To a file, not a pipe: nobody reads a pipe once the server is ready, and a full one blocks every log call,
    # which freezes the whole server and looks like a deadlock in the app.
    log_path = os.path.join(env.get("LT_WORKDIR", WORK), "server.log")
    log = open(log_path, "wb")
    proc = subprocess.Popen([sys.executable, *wrapper, os.path.join(HERE, "server.py")], env=env, stdout=log,
                            stderr=subprocess.STDOUT, cwd=os.path.dirname(os.path.dirname(HERE)))
    log.close()
    deadline = time.time() + 180
    while time.time() < deadline:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            if any(line.startswith("READY") for line in f):
                return proc
        if proc.poll() is not None:
            raise RuntimeError(f"server exited with {proc.returncode}; see {log_path}")
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("server did not become ready")


async def run(args: argparse.Namespace) -> Dict[str, Any]:
    os.makedirs(WORK, exist_ok=True)
    for f in ("loadtest.db", "memory.jsonl", "tokens.json"):
        try:
            os.remove(os.path.join(WORK, f))
        except OSError:
            pass
    port = str(args.port)
    env = dict(os.environ, LT_PORT=port, LT_WORKDIR=WORK, LT_TTFT_MS=str(args.ttft_ms), LT_USERS="60",
               DOCUMENT_PARSE_ISOLATION=args.parse,
               ENTITLEMENT_MODE="off",   # the test users have no tokens; a 402 would measure nothing
               PYTHONIOENCODING="utf-8")
    t_start = time.time()
    proc = start_server(env)
    base = f"http://127.0.0.1:{port}"
    mem = Memory(os.path.join(WORK, "memory.jsonl"))
    results: Dict[str, Any] = {"config": {"ttft_simulated_ms": args.ttft_ms, "parse_isolation": args.parse,
                                          "quick": args.quick, "platform": sys.platform}}
    try:
        tokens = json.load(open(os.path.join(WORK, "tokens.json"), encoding="utf-8"))
        sessions = await prepare_sessions(base, tokens)
        results["server_ready_memory"] = mem.now()
        await answer_load(base, tokens, sessions, 2, 3)   # warm-up

        ladder = [1, 10, 25] if args.quick else [1, 10, 25, 50]
        per_worker = 3 if args.quick else 6
        results["ladder"] = []
        for c in ladder:
            t0 = time.time()
            rs = await answer_load(base, tokens, sessions, c, per_worker)
            ok = [r for r in rs if r.get("ok")]
            results["ladder"].append({
                "concurrency": c, "requests": len(rs), "errors": len(rs) - len(ok), "error_kinds": error_kinds(rs),
                "ttfb_ms": summary([r["ttfb_ms"] for r in ok if r.get("ttfb_ms") is not None]),
                "total_ms": summary([r["total_ms"] for r in ok]),
                "memory": mem.window(t0, time.time()),
            })

        # Live answers while large PDFs upload
        pdf = make_pdf(30 if args.quick else 60)
        stop = asyncio.Event()
        up_times: List[float] = []
        up_errors: List[str] = []
        t0 = time.time()
        ups = [asyncio.create_task(uploader(base, tokens[-1 - i], pdf, stop, up_times, up_errors)) for i in range(3)]
        await asyncio.sleep(1.0)
        rs = await answer_load(base, tokens[:50], sessions, 10, per_worker * 2)
        stop.set()
        await asyncio.gather(*ups)
        ok = [r for r in rs if r.get("ok")]
        results["answers_during_uploads"] = {
            "concurrency": 10, "uploaders": 3, "pdf_kb": round(len(pdf) / 1024), "requests": len(rs),
            "errors": len(rs) - len(ok), "error_kinds": error_kinds(rs),
            "ttfb_ms": summary([r["ttfb_ms"] for r in ok if r.get("ttfb_ms") is not None]),
            "total_ms": summary([r["total_ms"] for r in ok]),
            "uploads_done": len(up_times), "upload_ms": summary(up_times), "upload_errors": up_errors[:5],
            "memory": mem.window(t0, time.time()),
        }

        # WebSocket sessions
        before = mem.now()
        t0 = time.time()
        results["websockets"] = await ws_phase(base, tokens, sessions, 10 if args.quick else 25,
                                               15 if args.quick else 30)
        await asyncio.sleep(3.0)
        after = mem.now()
        results["websockets"]["memory"] = mem.window(t0, time.time())
        results["websockets"]["private_mb_before_after"] = [before.get("private_mb"), after.get("private_mb")]
        results["whole_run_memory"] = mem.window(t_start, time.time())
    finally:
        proc.terminate()   # SIGTERM: uvicorn shuts down cleanly, so memray/tracemalloc can write their output
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            proc.kill()
    return results


def print_summary(res: Dict[str, Any]) -> None:
    print(f"\nSimulated provider first token: {res['config']['ttft_simulated_ms']} ms | parse isolation: "
          f"{res['config']['parse_isolation']}")
    print("\nConcurrency | requests | errors | first byte p50 / p95 | full answer p50 / p95 | private MB peak")
    for row in res["ladder"]:
        m = row["memory"]
        print(f"{row['concurrency']:>11} | {row['requests']:>8} | {row['errors']:>6} | "
              f"{row['ttfb_ms']['p50']:>7} / {row['ttfb_ms']['p95']:<7} | "
              f"{row['total_ms']['p50']:>7} / {row['total_ms']['p95']:<7} | {m.get('private_peak')}")
    u = res["answers_during_uploads"]
    print(f"\nDuring uploads (10 streams + 3 uploaders, {u['pdf_kb']} KB PDF, {u['uploads_done']} uploads, "
          f"upload p50 {u['upload_ms']['p50']} ms): first byte p50 {u['ttfb_ms']['p50']} / p95 {u['ttfb_ms']['p95']} ms, "
          f"errors {u['errors']}, private MB peak {u['memory'].get('private_peak')}")
    w = res["websockets"]
    print(f"\nWebSockets: {w['connections']} live sessions for {w['seconds']} s, outcomes {w['outcomes']}, "
          f"{w['answers_completed']} answers; final transcript -> first token p50 "
          f"{w['final_transcript_to_first_token_ms']['p50']} / p95 {w['final_transcript_to_first_token_ms']['p95']} ms; "
          f"pong p50 {w['pong_rtt_ms']['p50']} / p95 {w['pong_rtt_ms']['p95']} ms; private MB before/after "
          f"{w['private_mb_before_after']}")
    m = res["whole_run_memory"]
    print(f"\nWhole run: private {m.get('private_start')} -> peak {m.get('private_peak')} -> end {m.get('private_end')} MB; "
          f"RSS peak {m.get('rss_peak')} MB; threads peak {m.get('threads_peak')}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--ttft-ms", type=float, default=400.0)
    ap.add_argument("--parse", choices=("process", "thread"), default="process")
    args = ap.parse_args()
    res = asyncio.run(run(args))
    os.makedirs(WORK, exist_ok=True)
    out = os.path.join(WORK, f"results-{time.strftime('%Y%m%d-%H%M%S')}-{args.parse}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    print_summary(res)
    print(f"\nFull results: {out}")
    tm = os.path.join(WORK, "tracemalloc.txt")
    if os.environ.get("LT_TRACEMALLOC") and os.path.exists(tm):
        print(f"tracemalloc report: {tm}")


if __name__ == "__main__":
    main()
