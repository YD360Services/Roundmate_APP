"""The test stage: a known backdrop behind the app plus control/protected probe windows.

Everything the stage draws is reproducible pixel-for-pixel by `expected_backdrop`, so a
capture can be checked against it: inside the app's window rect a capture must show only
backdrop. Two unprotected magenta probes must always appear (proves the capture is live
and gives alignment points for scaled/received images). A cyan probe carries
WDA_EXCLUDEFROMCAPTURE itself (proves this capture path honours the flag at all).
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from typing import Callable

import numpy as np

from . import winapi

CELL = 80
PALETTE = [(206, 172, 92), (92, 150, 204), (122, 190, 120), (212, 122, 110), (152, 122, 204), (226, 226, 214)]
CONTROL_RGB = (255, 0, 255)
PROTECTED_RGB = (0, 255, 255)
PROBE = 96
MARGIN = 24


def _hex(c):
    return "#%02x%02x%02x" % c


def cell_color(cx: int, cy: int):
    # Horizontal neighbours differ by 3, vertical by 5 (mod 6): adjacent cells never match.
    return PALETTE[(cx * 3 + cy * 5) % len(PALETTE)]


def expected_backdrop(width: int, height: int) -> np.ndarray:
    ys, xs = np.mgrid[0:height, 0:width]
    idx = ((xs // CELL) * 3 + (ys // CELL) * 5) % len(PALETTE)
    return np.asarray(PALETTE, dtype=np.uint8)[idx]


def _overlaps(a, b, pad=16):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def place_probes(work, avoid: list) -> dict:
    """Pick probe rects (screen coords) inside the work area, clear of the app's windows."""
    l, t, r, b = work
    corners = {
        "tl": (l + MARGIN, t + MARGIN),
        "br": (r - MARGIN - PROBE, b - MARGIN - PROBE),
        "tr": (r - MARGIN - PROBE, t + MARGIN),
        "bl": (l + MARGIN, b - MARGIN - PROBE),
    }
    # Spare spots along the edges in case the app sits in a corner.
    spares = [(l + (r - l) * f // 8, y) for f in (2, 4, 6) for y in (t + MARGIN, b - MARGIN - PROBE)]

    def ok(pt, taken):
        rect = (pt[0], pt[1], pt[0] + PROBE, pt[1] + PROBE)
        return all(not _overlaps(rect, a) for a in avoid + taken), rect

    taken: list = []
    chosen = {}
    # Controls want to be far apart (diagonal) for a good alignment fit.
    for pair in (("tl", "br"), ("tr", "bl")):
        good = [ok(corners[k], []) for k in pair]
        if all(g[0] for g in good):
            chosen["control_a"], chosen["control_b"] = good[0][1], good[1][1]
            taken = [good[0][1], good[1][1]]
            break
    else:
        cands = [ok(p, [])[1] for p in list(corners.values()) + spares if ok(p, [])[0]]
        if len(cands) < 2:
            raise RuntimeError("App windows cover too much of the screen to place control probes")
        chosen["control_a"], chosen["control_b"] = cands[0], cands[-1]
        taken = [cands[0], cands[-1]]
    for p in list(corners.values()) + spares:
        good, rect = ok(p, taken)
        if good:
            chosen["protected"] = rect
            break
    else:
        raise RuntimeError("No free spot for the protected probe")
    return chosen


class Stage:
    def __init__(self, monitor: dict, avoid_rects: list):
        self.mon = monitor
        ml, mt, mr, mb = monitor["rect"]
        self.width, self.height = mr - ml, mb - mt
        self.probes = place_probes(monitor["work"], avoid_rects)
        self.protected_affinity_ok = False

        self.root = tk.Tk()
        self.root.title("stealth-verify stage")
        self.root.overrideredirect(True)
        self.root.geometry(f"{self.width}x{self.height}+{ml}+{mt}")
        self.root.configure(bg=_hex(PALETTE[0]))
        cv = tk.Canvas(self.root, width=self.width, height=self.height, highlightthickness=0, bd=0)
        cv.place(x=0, y=0)
        for cy in range(0, self.height // CELL + 1):
            for cx in range(0, self.width // CELL + 1):
                c = _hex(cell_color(cx, cy))
                cv.create_rectangle(cx * CELL, cy * CELL, cx * CELL + CELL, cy * CELL + CELL, fill=c, outline=c, width=0)
        self.closed = threading.Event()
        self.root.bind("<Escape>", lambda _e: self.root.destroy())
        self.root.bind("<Destroy>", lambda e: self.closed.set() if e.widget is self.root else None)

        self.windows = {}
        for name, rect in self.probes.items():
            color = PROTECTED_RGB if name == "protected" else CONTROL_RGB
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.geometry(f"{PROBE}x{PROBE}+{rect[0]}+{rect[1]}")
            top.configure(bg=_hex(color))
            self.windows[name] = top

        self.root.update()
        hwnd = winapi.root_hwnd(self.windows["protected"].winfo_id())
        self.protected_affinity_ok = winapi.set_affinity(hwnd, winapi.WDA_EXCLUDEFROMCAPTURE)
        self.raise_stack([])
        self.root.update()

    def raise_stack(self, target_hwnds: list[int]) -> None:
        """Z-order: backdrop over every normal window, the app's windows over the backdrop,
        probes on top. Done with SetWindowPos because a background process can't take the
        foreground, so a plain lift() leaves e.g. a Teams window above the backdrop.
        Only z-order changes; the app's windows are never moved, resized or activated."""
        import win32con
        import win32gui

        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
        backdrop = winapi.root_hwnd(self.root.winfo_id())
        order = [backdrop] + list(target_hwnds) + [winapi.root_hwnd(w.winfo_id()) for w in self.windows.values()]
        for h in order:
            try:
                win32gui.SetWindowPos(h, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            except Exception:
                pass  # window vanished between enumeration and raise

    def expected(self) -> np.ndarray:
        img = expected_backdrop(self.width, self.height)
        ox, oy = self.mon["rect"][0], self.mon["rect"][1]
        for name in ("control_a", "control_b"):
            l, t, r, b = self.probes[name]
            img[t - oy:b - oy, l - ox:r - ox] = CONTROL_RGB
        return img  # the protected probe is expected to be invisible -> backdrop

    def geometry(self) -> dict:
        return {"monitor": self.mon, "width": self.width, "height": self.height, "probes": self.probes,
                "protected_affinity_set": self.protected_affinity_ok}

    def run(self, work: Callable[[], object], settle_ms: int = 900):
        """Show the stage, run `work` on a worker thread, close the stage when it returns."""
        result: queue.Queue = queue.Queue()

        def worker():
            try:
                result.put(("ok", work()))
            except BaseException as e:  # surfaced to caller
                result.put(("err", e))

        def poll():
            if result.empty():
                self.root.after(100, poll)
            else:
                self.root.destroy()

        def start():
            self.root.lift()
            threading.Thread(target=worker, daemon=True).start()
            poll()

        self.root.after(settle_ms, start)
        self.root.mainloop()
        kind, val = result.get() if not result.empty() else ("err", RuntimeError("stage closed before work finished"))
        if kind == "err":
            raise val
        return val
