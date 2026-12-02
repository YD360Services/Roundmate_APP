"""Thin Win32 helpers: DPI, monitors, window enumeration, display affinity."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import fnmatch
import os
from dataclasses import dataclass, asdict

import win32api
import win32con
import win32gui
import win32process

user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WDA_NONE = 0x0
WDA_MONITOR = 0x1
WDA_EXCLUDEFROMCAPTURE = 0x11
WDA_NAMES = {WDA_NONE: "WDA_NONE", WDA_MONITOR: "WDA_MONITOR", WDA_EXCLUDEFROMCAPTURE: "WDA_EXCLUDEFROMCAPTURE"}

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GA_ROOT = 2
GW_OWNER = 4


def set_dpi_aware() -> None:
    """Work in physical pixels so window rects line up with captured frames."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        user32.SetProcessDPIAware()


Rect = tuple[int, int, int, int]  # left, top, right, bottom (screen coords)


def primary_monitor() -> dict:
    for hmon, _hdc, _r in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(hmon)
        if info["Flags"] & 1:
            return {"rect": tuple(info["Monitor"]), "work": tuple(info["Work"]), "device": info["Device"]}
    raise RuntimeError("No primary monitor found")


def monitor_count() -> int:
    return len(win32api.EnumDisplayMonitors())


def get_affinity(hwnd: int) -> int | None:
    val = wt.DWORD()
    if user32.GetWindowDisplayAffinity(wt.HWND(hwnd), ctypes.byref(val)):
        return val.value
    return None


def set_affinity(hwnd: int, value: int) -> bool:
    return bool(user32.SetWindowDisplayAffinity(wt.HWND(hwnd), wt.DWORD(value)))


def root_hwnd(hwnd: int) -> int:
    return user32.GetAncestor(wt.HWND(hwnd), GA_ROOT) or hwnd


def window_rect(hwnd: int) -> Rect:
    """Visible bounds (excludes the invisible DWM resize border)."""
    r = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) == 0:
        return (r.left, r.top, r.right, r.bottom)
    return tuple(win32gui.GetWindowRect(hwnd))


def is_cloaked(hwnd: int) -> bool:
    val = wt.DWORD()
    if dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val)) == 0:
        return val.value != 0
    return False


def process_image(pid: int) -> str:
    try:
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            return win32process.GetModuleFileNameEx(h, 0)
        finally:
            win32api.CloseHandle(h)
    except Exception:
        try:
            h = kernel32.OpenProcess(0x1000, False, pid)
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            kernel32.CloseHandle(h)
            return buf.value
        except Exception:
            return ""


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    cls: str
    pid: int
    exe: str
    rect: Rect
    affinity: int | None
    exstyle: int
    owner: int
    cloaked: bool
    minimized: bool

    @property
    def affinity_name(self) -> str:
        return WDA_NAMES.get(self.affinity, f"0x{self.affinity:x}" if self.affinity is not None else "unknown")

    @property
    def area(self) -> int:
        l, t, r, b = self.rect
        return max(0, r - l) * max(0, b - t)

    @property
    def in_taskbar(self) -> bool:
        """Approximates the shell's rule for showing a taskbar button / Alt-Tab entry."""
        if self.cloaked:
            return False
        if self.exstyle & win32con.WS_EX_APPWINDOW:
            return True
        if self.exstyle & win32con.WS_EX_TOOLWINDOW:
            return False
        return self.owner == 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(affinity_name=self.affinity_name, in_taskbar=self.in_taskbar, exe_name=os.path.basename(self.exe))
        return d


def enum_windows() -> list[WindowInfo]:
    out: list[WindowInfo] = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
        out.append(WindowInfo(
            hwnd=hwnd,
            title=win32gui.GetWindowText(hwnd),
            cls=win32gui.GetClassName(hwnd),
            pid=pid,
            exe=process_image(pid),
            rect=window_rect(hwnd),
            affinity=get_affinity(hwnd),
            exstyle=win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE),
            owner=win32gui.GetWindow(hwnd, GW_OWNER),
            cloaked=is_cloaked(hwnd),
            minimized=bool(win32gui.IsIconic(hwnd)),
        ))
        return True

    win32gui.EnumWindows(cb, None)
    return out


def find_target_windows(titles: list[str], exes: list[str]) -> list[WindowInfo]:
    """All visible top-level windows belonging to the app under test.

    A process is "the app" if any of its windows has a matching title or its image
    name matches one of the exe globs; every visible window of that process is then
    returned, so dialogs, popups and tooltips are checked too.
    """
    wins = enum_windows()
    pids = set()
    for w in wins:
        exe_name = os.path.basename(w.exe).lower()
        if any(w.title == t for t in titles) or any(fnmatch.fnmatch(exe_name, p.lower()) for p in exes):
            pids.add(w.pid)
    return [w for w in wins if w.pid in pids and w.area > 0 and not w.cloaked and not w.minimized]


def intersect(a: Rect, b: Rect) -> Rect | None:
    l, t, r, btm = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (l, t, r, btm) if r > l and btm > t else None
