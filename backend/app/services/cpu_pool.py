"""Run CPU-heavy document parsing outside the live API's Python process.

PDF/DOCX parsing (pypdf, pypdfium2, python-docx) is pure-Python CPU work. In a thread it holds the GIL, so while a
resume or knowledge document is being parsed, every live answer stream in the same process stalls. Here it runs in
one child process instead:

- Separate interpreter, so no GIL contention with the event loop serving live answers.
- Lower OS priority (nice 10 on Linux/macOS), so on Render's shared CPU the live API wins when both need it.
- Started on first use and shut down after IDLE_SHUTDOWN_S without work, so it costs no memory when idle.
- A hard timeout: a hostile or pathological file can't hang the worker; the child is killed and replaced.
- "spawn" start method: the child doesn't inherit the parent's sockets, event loop or threads.

Only picklable, top-level functions with plain-data results may be run here (document_text's are).
DOCUMENT_PARSE_ISOLATION=thread switches back to the old in-thread behaviour.
"""
import asyncio
import logging
import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Callable, Optional, TypeVar

from app.core.config import settings

logger = logging.getLogger("roundmate.cpu_pool")

T = TypeVar("T")

IDLE_SHUTDOWN_S = 120.0
PARSE_TIMEOUT_S = 180.0

_pool: Optional[ProcessPoolExecutor] = None
_lock = threading.Lock()
_in_flight = 0
_last_used = 0.0
_reaper: Optional[asyncio.Task] = None


def _lower_priority() -> None:
    """Runs in the child at start-up."""
    try:
        if hasattr(os, "nice"):
            os.nice(10)
    except OSError:
        pass


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                                        initializer=_lower_priority)
        return _pool


def _kill_pool() -> None:
    """Terminate the child (used after a timeout or a crash) so the next call starts a fresh one."""
    global _pool
    with _lock:
        pool, _pool = _pool, None
    if pool is None:
        return
    for proc in list(getattr(pool, "_processes", {}).values()):
        try:
            proc.terminate()
        except Exception:
            pass
    pool.shutdown(wait=False, cancel_futures=True)


def shutdown() -> None:
    """Called at app shutdown."""
    global _reaper
    if _reaper is not None:
        _reaper.cancel()
        _reaper = None
    _kill_pool()


async def _reap_when_idle() -> None:
    """Stop the child once it has been idle for IDLE_SHUTDOWN_S, so it holds no memory between uploads."""
    global _reaper
    try:
        while True:
            await asyncio.sleep(IDLE_SHUTDOWN_S / 4)
            if _pool is None:
                break
            if _in_flight == 0 and time.monotonic() - _last_used >= IDLE_SHUTDOWN_S:
                with _lock:
                    pool = globals()["_pool"]
                    globals()["_pool"] = None
                if pool is not None:
                    pool.shutdown(wait=False)
                    logger.info("[CpuPool] idle; parser process stopped")
                break
    finally:
        _reaper = None


def _metric(name: str, ms: Optional[float] = None) -> None:
    try:
        from app.core.telemetry import metrics_registry
        if ms is None:
            metrics_registry.incr(name)
        else:
            metrics_registry.observe(name, ms)
    except Exception:
        pass


async def run_cpu_bound(fn: Callable[..., T], *args: Any, timeout_s: float = PARSE_TIMEOUT_S) -> T:
    """Run `fn(*args)` in the parser process (or a thread if isolation is off). Raises TimeoutError if it runs
    longer than `timeout_s`; the child is killed so the next call gets a fresh one."""
    global _in_flight, _last_used, _reaper
    if (getattr(settings, "DOCUMENT_PARSE_ISOLATION", "process") or "process").lower() != "process":
        return await asyncio.to_thread(fn, *args)

    loop = asyncio.get_running_loop()
    t0 = time.perf_counter()
    _in_flight += 1
    try:
        for attempt in (1, 2):
            try:
                fut = loop.run_in_executor(_get_pool(), fn, *args)
                result = await asyncio.wait_for(fut, timeout=timeout_s)
                _metric("jobs.parse_ms", (time.perf_counter() - t0) * 1000.0)
                return result
            except asyncio.TimeoutError:
                _metric("jobs.parse_timeout")
                logger.warning("[CpuPool] document parse exceeded %.0f s; parser process killed", timeout_s)
                _kill_pool()
                raise
            except BrokenProcessPool:
                # The child died (out of memory, crash). Start a fresh one once, then give up.
                _metric("jobs.parse_pool_restarted")
                _kill_pool()
                if attempt == 2:
                    raise
        raise RuntimeError("unreachable")
    finally:
        _in_flight -= 1
        _last_used = time.monotonic()
        reaper_dead = _reaper is None or _reaper.done() or _reaper.get_loop() is not loop
        if reaper_dead and _pool is not None:
            _reaper = asyncio.create_task(_reap_when_idle())
