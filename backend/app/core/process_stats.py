"""Process memory, threads and start time, read from the OS (no psutil dependency).

Linux (Render): /proc/self/status (VmRSS, VmHWM, Threads) and /proc/self/smaps_rollup (private pages).
Windows (local dev): GetProcessMemoryInfo / GetProcessTimes. Elsewhere: getrusage peak only.
Private memory is the number to watch on a 512 MB instance: it's what this process alone costs.
"""
import os
import sys
import threading
import time
from typing import Dict, Optional

_MB = 1024 * 1024


def _linux() -> Dict[str, float]:
    out: Dict[str, float] = {}
    with open("/proc/self/status", encoding="ascii", errors="ignore") as f:
        for line in f:
            key, _, rest = line.partition(":")
            if key in ("VmRSS", "VmHWM"):
                out[key] = int(rest.split()[0]) * 1024 / _MB
            elif key == "Threads":
                out["threads"] = float(rest.strip())
    private = 0
    try:
        with open("/proc/self/smaps_rollup", encoding="ascii", errors="ignore") as f:
            for line in f:
                if line.startswith(("Private_Clean:", "Private_Dirty:", "Private_Hugetlb:")):
                    private += int(line.split()[1]) * 1024
        out["private"] = private / _MB
    except OSError:
        pass
    return {"rss_mb": out.get("VmRSS", 0.0), "peak_rss_mb": out.get("VmHWM", 0.0),
            "private_mb": out.get("private", out.get("VmRSS", 0.0)),
            "threads": out.get("threads", float(threading.active_count()))}


def _windows() -> Dict[str, float]:
    import ctypes
    from ctypes import wintypes as w

    class PMC(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
    k32.GetCurrentProcess.restype = w.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(PMC), w.DWORD]
    m = PMC()
    m.cb = ctypes.sizeof(m)
    psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(m), m.cb)
    return {"rss_mb": m.WorkingSetSize / _MB, "peak_rss_mb": m.PeakWorkingSetSize / _MB,
            "private_mb": m.PrivateUsage / _MB, "threads": float(threading.active_count())}


def memory() -> Dict[str, float]:
    """rss_mb, peak_rss_mb, private_mb, threads. Zeros if the platform can't be read (never raises)."""
    try:
        if sys.platform.startswith("linux"):
            return _linux()
        if sys.platform == "win32":
            return _windows()
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (_MB if sys.platform == "darwin" else 1024)
        return {"rss_mb": peak, "peak_rss_mb": peak, "private_mb": peak, "threads": float(threading.active_count())}
    except Exception:
        return {"rss_mb": 0.0, "peak_rss_mb": 0.0, "private_mb": 0.0, "threads": float(threading.active_count())}


_CGROUP_V2 = "/sys/fs/cgroup"
_CGROUP_V1 = "/sys/fs/cgroup/memory"


def _read_int(path: str) -> Optional[int]:
    try:
        with open(path, encoding="ascii") as f:
            raw = f.read().strip()
        return None if raw in ("", "max") else int(raw)
    except (OSError, ValueError):
        return None


def _stat_value(path: str, key: str) -> int:
    try:
        with open(path, encoding="ascii") as f:
            for line in f:
                name, _, val = line.partition(" ")
                if name == key:
                    return int(val)
    except (OSError, ValueError):
        pass
    return 0


def container_memory(root: Optional[str] = None) -> Optional[Dict[str, float]]:
    """The container's memory, all processes together (web + CPU child), from cgroups: used_mb, limit_mb, free_mb.
    "Used" is the working set (usage minus inactive file cache, the number the OOM killer acts on, as in Docker
    and Kubernetes). None when there is no cgroup memory limit (local dev, or an unlimited container)."""
    v2 = root or _CGROUP_V2
    usage, limit = _read_int(os.path.join(v2, "memory.current")), _read_int(os.path.join(v2, "memory.max"))
    inactive = _stat_value(os.path.join(v2, "memory.stat"), "inactive_file")
    if usage is None or limit is None:
        v1 = root or _CGROUP_V1
        usage = _read_int(os.path.join(v1, "memory.usage_in_bytes"))
        limit = _read_int(os.path.join(v1, "memory.limit_in_bytes"))
        inactive = _stat_value(os.path.join(v1, "memory.stat"), "total_inactive_file")
        if limit is not None and limit >= 1 << 60:      # v1 reports "unlimited" as a huge number
            limit = None
    if usage is None or limit is None or limit <= 0:
        return None
    used = max(0, usage - inactive)
    return {"used_mb": used / _MB, "limit_mb": limit / _MB, "free_mb": (limit - used) / _MB}


def process_start_epoch() -> Optional[float]:
    """When the OS started this process (so startup time includes interpreter start and imports)."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/self/stat", encoding="ascii") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            start_ticks = int(fields[19])            # field 22 of /proc/[pid]/stat
            with open("/proc/uptime", encoding="ascii") as f:
                uptime = float(f.read().split()[0])
            return time.time() - uptime + start_ticks / os.sysconf("SC_CLK_TCK")
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes as w
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.GetCurrentProcess.restype = w.HANDLE
            k32.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
            c, e, kt, ut = w.FILETIME(), w.FILETIME(), w.FILETIME(), w.FILETIME()
            if k32.GetProcessTimes(k32.GetCurrentProcess(), ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt),
                                   ctypes.byref(ut)):
                ticks = (c.dwHighDateTime << 32) | c.dwLowDateTime     # 100 ns since 1601-01-01
                return ticks / 1e7 - 11644473600.0
    except Exception:
        return None
    return None


def record_gauges() -> Dict[str, float]:
    from app.core.telemetry import metrics_registry
    m = memory()
    metrics_registry.set_gauge("process.rss_mb", round(m["rss_mb"], 1))
    metrics_registry.set_gauge("process.peak_rss_mb", round(m["peak_rss_mb"], 1))
    metrics_registry.set_gauge("process.private_mb", round(m["private_mb"], 1))
    metrics_registry.set_gauge("process.threads", m["threads"])
    return m


def record_startup() -> Optional[float]:
    """Call once the app is ready to serve: startup time from OS process start, plus a memory sample."""
    import logging
    from app.core.telemetry import metrics_registry
    start = process_start_epoch()
    ms = (time.time() - start) * 1000.0 if start else None
    if ms is not None and ms >= 0:
        metrics_registry.set_gauge("process.startup_ms", round(ms, 1))
    m = record_gauges()
    logging.getLogger("roundmate.process").info(
        "Startup complete in %s; RSS %.0f MB, private %.0f MB, %d threads",
        f"{ms / 1000:.1f} s" if ms is not None else "unknown time", m["rss_mb"], m["private_mb"], int(m["threads"]))
    return ms


async def sample_loop(interval_s: float = 15.0) -> None:
    import asyncio
    while True:
        await asyncio.sleep(interval_s)
        try:
            record_gauges()
        except Exception:
            pass
