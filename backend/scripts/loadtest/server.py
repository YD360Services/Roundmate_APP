"""Load-test server: the real FastAPI app under uvicorn, with the LLM provider simulated.

Everything except the provider's network call is real: auth, rate limits, sessions, retrieval, prompt building,
validation, SSE/WebSocket transport, DB writes, background jobs, document parsing. The simulated provider waits
LT_TTFT_MS before its first chunk and LT_CHUNK_MS between chunks, so concurrency overlaps like a real stream.

Deepgram is replaced by a local fake (LT_DG_PORT) that sends an interim and then a final transcript of an
interview question every LT_QUESTION_S seconds, so the live WebSocket path runs end to end: transcript events,
question detection, context, generation and answer deltas back to the client.

Provider and Deepgram keys are cleared on the settings object (a local .env can't leak into a load test), and
it uses its own SQLite file. Test users' tokens are written to LT_TOKENS_FILE (local test users only).
A sampler appends this process's memory to LT_MEM_FILE every 0.5 s (JSON lines).
LT_TRACEMALLOC=1: tracemalloc runs from ready to shutdown, and the top 30 source lines by memory still held at
shutdown (compared with ready) are written to <LT_WORKDIR>/tracemalloc.txt. For Memray (Linux/macOS), run.py
can start this file under `python -m memray run` (see .github/workflows/memory-profile.yml).

Run via run.py, which starts and stops this for you.
"""
import asyncio
import json
import os
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, BACKEND)

PORT = int(os.environ.get("LT_PORT", "8765"))
WORK = os.environ.get("LT_WORKDIR", os.path.join(HERE, ".work"))
os.makedirs(WORK, exist_ok=True)
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + os.path.join(WORK, "loadtest.db").replace("\\", "/")
os.environ["ENVIRONMENT"] = "local"
os.environ["REDIS_URL"] = ""
# outage.py points these at a local fake cache and at a file whose existence means "the AI provider is down".
REDIS_URL = os.environ.get("LT_REDIS_URL", "")
AI_DOWN_FILE = os.environ.get("LT_AI_DOWN_FILE", "")
TTFT_MS = float(os.environ.get("LT_TTFT_MS", "400"))
CHUNK_MS = float(os.environ.get("LT_CHUNK_MS", "30"))
USERS = int(os.environ.get("LT_USERS", "60"))
DG_PORT = int(os.environ.get("LT_DG_PORT", str(PORT + 1)))
QUESTION_S = float(os.environ.get("LT_QUESTION_S", "6"))
TOKENS_FILE = os.environ.get("LT_TOKENS_FILE", os.path.join(WORK, "tokens.json"))
MEM_FILE = os.environ.get("LT_MEM_FILE", os.path.join(WORK, "memory.jsonl"))

from app.core.config import settings  # noqa: E402

for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY",
            "DEEPGRAM_API_KEY", "SPEECHMATICS_API_KEY"):
    setattr(settings, key, "")
settings.REDIS_URL = REDIS_URL

import logging  # noqa: E402

import uvicorn  # noqa: E402

import app.main as main_mod  # noqa: E402
from app.api import answers  # noqa: E402
from app.core import process_stats  # noqa: E402

ANSWER = ("I'd use a token bucket per user, stored in Redis.\n\n### Core idea\n- Each user gets a bucket that "
          "refills at a fixed rate\n- A request takes one token\n\n### Scaling\n- Keep buckets in Redis with a TTL\n"
          "- Use a Lua script so check-and-take is atomic\n" + "- Extra detail to reach a realistic answer size\n" * 18)
NOTES = "\n[[FOLLOWUPS]]\nHow do you handle bursts?\n- Allow a burst size equal to bucket capacity\n"


async def fake_stream(*args, **kwargs):
    if AI_DOWN_FILE and os.path.exists(AI_DOWN_FILE):
        from app.services.ai_service import LLMUnavailableError
        raise LLMUnavailableError("simulated outage")
    await asyncio.sleep(TTFT_MS / 1000.0)
    text = ANSWER + NOTES
    for i in range(0, len(text), 40):          # about 10 tokens per chunk
        yield text[i:i + 40]
        await asyncio.sleep(CHUNK_MS / 1000.0)


async def no_limit(*a, **k):
    return None


answers.stream_llm_with_failover = fake_stream
answers._enforce_daily_answer_limit = no_limit
from app.services import ai_service  # noqa: E402
from app.services.deepgram_service import DeepgramService  # noqa: E402

ai_service.stream_llm_with_failover = fake_stream          # the live WebSocket path imports it at call time
from app.services import plan_limits  # noqa: E402


async def _unlimited(*a, **k):
    return True


plan_limits.consume_answer = _unlimited                      # test users would hit the free plan's daily cap
DeepgramService.get_websocket_url = staticmethod(lambda *a, **k: f"ws://127.0.0.1:{DG_PORT}/v1/listen")

QUESTIONS = ["How would you design a rate limiter for a public API?",
             "Can you explain how you would scale a WebSocket service to a million users?",
             "Tell me about a time you debugged a production memory leak."]


def _dg_result(text: str, final: bool, start: float) -> str:
    words = [{"word": w.strip("?.,").lower(), "punctuated_word": w, "start": start + i * 0.3,
              "end": start + i * 0.3 + 0.25, "confidence": 0.97, "speaker": 0} for i, w in enumerate(text.split())]
    return json.dumps({"type": "Results", "is_final": final, "speech_final": final, "start": start,
                       "duration": len(words) * 0.3, "metadata": {"request_id": uuid.uuid4().hex},
                       "channel": {"alternatives": [{"transcript": text, "confidence": 0.97, "words": words}]}})


DG_OPEN = [0]   # upstream "Deepgram" sockets the server currently holds open (should follow live client sessions)


async def fake_deepgram(ws) -> None:
    """Accepts audio, ignores it, and speaks a question every QUESTION_S seconds (interim, then final)."""
    DG_OPEN[0] += 1
    async def speak() -> None:
        t, i = 0.0, 0
        while True:
            await asyncio.sleep(QUESTION_S)
            q = QUESTIONS[i % len(QUESTIONS)]
            i += 1
            await ws.send(_dg_result(" ".join(q.split()[:4]), False, t))
            await asyncio.sleep(0.3)
            await ws.send(_dg_result(q, True, t))
            await ws.send(json.dumps({"type": "UtteranceEnd", "last_word_end": t + 3}))
            t += QUESTION_S
    task = asyncio.create_task(speak())
    try:
        async for _ in ws:
            pass
    except Exception:
        pass
    finally:
        task.cancel()
        DG_OPEN[0] -= 1


_LOOP = []


def _task_count() -> int:
    try:
        return len(asyncio.all_tasks(_LOOP[0])) if _LOOP else 0
    except RuntimeError:
        return -1


def _task_census() -> dict:
    """Live asyncio tasks by coroutine name (function names only, no arguments or content)."""
    from collections import Counter
    try:
        tasks = asyncio.all_tasks(_LOOP[0]) if _LOOP else set()
    except RuntimeError:
        return {}
    return dict(Counter(getattr(t.get_coro(), "__qualname__", "?") for t in tasks).most_common(12))


def sampler(stop: threading.Event) -> None:
    with open(MEM_FILE, "w", encoding="utf-8") as f:
        while not stop.is_set():
            m = process_stats.memory()
            f.write(json.dumps({"t": time.time(), "dg_open": DG_OPEN[0], "tasks": _task_count(), "task_names": _task_census(),
                                **{k: round(v, 1) for k, v in m.items()}}) + "\n")
            f.flush()
            stop.wait(0.5)


async def make_users() -> None:
    from app.core.security import create_access_token
    from app.db import database
    from app.db.models import User
    tokens = []
    async with database.SessionLocal() as db:
        for _ in range(USERS):
            u = User(email=f"lt-{uuid.uuid4().hex[:10]}@example.test", name="Load Test", password_hash="x")
            db.add(u)
            await db.flush()
            tokens.append(create_access_token(str(u.id)))
        await db.commit()
    with open(TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(tokens, f)


async def main() -> None:
    logging.disable(logging.INFO)
    _LOOP.append(asyncio.get_running_loop())
    stop = threading.Event()
    threading.Thread(target=sampler, args=(stop,), daemon=True).start()
    server = uvicorn.Server(uvicorn.Config(main_mod.app, host="127.0.0.1", port=PORT, log_level="warning",
                                           ws="websockets", lifespan="on"))
    from websockets.asyncio.server import serve as ws_serve
    dg_server = await ws_serve(fake_deepgram, "127.0.0.1", DG_PORT)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.1)
    await make_users()
    import tracemalloc
    baseline = None
    if os.environ.get("LT_TRACEMALLOC"):
        tracemalloc.start(1)
        baseline = tracemalloc.take_snapshot()
    print(f"READY {PORT}", flush=True)
    try:
        await task
    finally:
        stop.set()
        dg_server.close()
        if baseline is not None:
            write_tracemalloc_report(baseline)


def write_tracemalloc_report(baseline) -> None:
    import tracemalloc
    snap = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(False, tracemalloc.__file__)])
    stats = snap.compare_to(baseline, "lineno")
    cur, peak = tracemalloc.get_traced_memory()
    lines = [f"tracemalloc: traced now {cur / 1e6:.1f} MB, peak {peak / 1e6:.1f} MB (since ready)",
             "Top 30 source lines by memory held at shutdown minus at ready (bounded caches filling shows here too):",
             ""]
    for st in stats[:30]:
        frame = st.traceback[0]
        lines.append(f"{st.size_diff / 1024:+10.1f} KB  {st.count_diff:+7d} objs  {frame.filename}:{frame.lineno}")
    with open(os.path.join(WORK, "tracemalloc.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
