"""Compare a captured frame against the stage's expected backdrop."""
from __future__ import annotations

import numpy as np

from .stage import CONTROL_RGB, PROTECTED_RGB, expected_backdrop

PASS, FAIL, INCONCLUSIVE = "PASS", "FAIL", "INCONCLUSIVE"


class Tolerance:
    def __init__(self, lossy: bool):
        self.lossy = lossy
        self.pixel = 64 if lossy else 40          # per-channel difference that counts as "different"
        self.leak_frac = 0.02 if lossy else 0.005  # share of differing pixels that counts as a leak
        self.edge_guard = 5 if lossy else 0        # ignore pixels this close to colour edges (compression ringing)


def _to_local(rect, mon):
    ox, oy = mon["rect"][0], mon["rect"][1]
    return (rect[0] - ox, rect[1] - oy, rect[2] - ox, rect[3] - oy)


def _clip(rect, w, h):
    l, t, r, b = max(0, rect[0]), max(0, rect[1]), min(w, rect[2]), min(h, rect[3])
    return (l, t, r, b) if r > l and b > t else None


def _shrink(rect, n):
    return (rect[0] + n, rect[1] + n, rect[2] - n, rect[3] - n)


def _edge_mask(expected: np.ndarray, guard: int) -> np.ndarray:
    """True where a pixel is at least `guard` px away from any colour boundary."""
    if guard <= 0:
        return np.ones(expected.shape[:2], bool)
    e = expected.astype(np.int16)
    edge = np.zeros(expected.shape[:2], bool)
    edge[:, 1:] |= np.any(e[:, 1:] != e[:, :-1], axis=2)
    edge[1:, :] |= np.any(e[1:, :] != e[:-1, :], axis=2)
    grown = edge.copy()
    for _ in range(guard):
        g = grown.copy()
        g[1:, :] |= grown[:-1, :]; g[:-1, :] |= grown[1:, :]
        g[:, 1:] |= grown[:, :-1]; g[:, :-1] |= grown[:, 1:]
        grown = g
    return ~grown


def align(frame: np.ndarray, geom: dict) -> tuple[np.ndarray, str]:
    """Map a (possibly scaled / letterboxed) full-screen frame onto monitor coordinates,
    using the two magenta control probes as fiducials."""
    import cv2

    W, H = geom["width"], geom["height"]
    f = frame.astype(np.int16)
    mask = ((f[:, :, 0] > 170) & (f[:, :, 1] < 110) & (f[:, :, 2] > 170)).astype(np.uint8)
    n, _lbl, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
    blobs = sorted(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_AREA], reverse=True)[:2]
    if len(blobs) == 2 and min(stats[i, cv2.CC_STAT_AREA] for i in blobs) > 30:
        exp = {k: _to_local(geom["probes"][k], geom["monitor"]) for k in ("control_a", "control_b")}
        ea = np.array([(exp["control_a"][0] + exp["control_a"][2]) / 2, (exp["control_a"][1] + exp["control_a"][3]) / 2])
        eb = np.array([(exp["control_b"][0] + exp["control_b"][2]) / 2, (exp["control_b"][1] + exp["control_b"][3]) / 2])
        p, q = cents[blobs[0]], cents[blobs[1]]
        # Pair found blobs with expected probes by their ordering along the dominant axis.
        axis = 0 if abs(eb[0] - ea[0]) >= abs(eb[1] - ea[1]) else 1
        if (p[axis] < q[axis]) != (ea[axis] < eb[axis]):
            p, q = q, p
        s = []
        for ax in (0, 1):
            if abs(eb[ax] - ea[ax]) > 100:
                s.append((q[ax] - p[ax]) / (eb[ax] - ea[ax]))
            else:
                s.append(None)
        sx = s[0] if s[0] is not None else s[1]
        sy = s[1] if s[1] is not None else s[0]
        if sx and sy and sx > 0 and sy > 0:
            ox, oy = p[0] - sx * ea[0], p[1] - sy * ea[1]
            M = np.array([[sx, 0, ox], [0, sy, oy]], dtype=np.float64)
            out = cv2.warpAffine(frame, M, (W, H), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            return out, f"aligned on control probes (scale {sx:.3f}x{sy:.3f}, offset {ox:.0f},{oy:.0f})"
    if frame.shape[:2] == (H, W):
        return frame, "native resolution, no alignment"
    out = cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA)
    return out, f"control probes not found; plain resize from {frame.shape[1]}x{frame.shape[0]}"


def expected_image(geom: dict) -> np.ndarray:
    img = expected_backdrop(geom["width"], geom["height"])
    for k in ("control_a", "control_b"):
        l, t, r, b = _to_local(geom["probes"][k], geom["monitor"])
        img[t:b, l:r] = CONTROL_RGB
    return img


def evaluate(frame: np.ndarray, geom: dict, targets: list[dict], lossy: bool, need_align: bool) -> dict:
    """targets: [{"label": str, "rect": screen Rect}]. Returns verdict + metrics + evidence arrays."""
    tol = Tolerance(lossy)
    W, H = geom["width"], geom["height"]
    note = "native resolution"
    if need_align or frame.shape[:2] != (H, W):
        frame, note = align(frame, geom)
    expected = expected_image(geom)
    diff = np.abs(frame.astype(np.int16) - expected.astype(np.int16)).max(axis=2)
    bad = diff > tol.pixel
    safe = _edge_mask(expected, tol.edge_guard)
    work = _clip(_to_local(geom["monitor"]["work"], geom["monitor"]), W, H)
    mon = geom["monitor"]

    def region_stats(rect_local, exclude=("control_a", "control_b", "protected")):
        r = _clip(rect_local, W, H)
        if work:
            r = r and _clip((max(r[0], work[0]), max(r[1], work[1]), min(r[2], work[2]), min(r[3], work[3])), W, H)
        if not r:
            return None
        l, t, rr, b = r
        m = safe[t:b, l:rr].copy()
        for k in exclude:  # probes are not part of the region under test
            pl, pt, pr, pb = _to_local(geom["probes"][k], mon)
            il, it, ir, ib = max(l, pl), max(t, pt), min(rr, pr), min(b, pb)
            if ir > il and ib > it:
                m[it - t:ib - t, il - l:ir - l] = False
        if m.sum() == 0:
            return None
        crop = frame[t:b, l:rr]
        return {
            "rect": r,
            "pixels": int(m.sum()),
            "diff_frac": float(bad[t:b, l:rr][m].mean()),
            "black_frac": float((crop.max(axis=2) < 24)[m].mean()),
        }

    def color_frac(rect_local, rgb):
        l, t, r, b = _shrink(rect_local, 10)
        c = frame[t:b, l:r].astype(np.int16)
        return float((np.abs(c - np.array(rgb, np.int16)).max(axis=2) < tol.pixel).mean()) if c.size else 0.0

    res: dict = {"alignment": note, "problems": [], "targets": []}

    controls = {k: color_frac(_to_local(geom["probes"][k], mon), CONTROL_RGB) for k in ("control_a", "control_b")}
    res["controls"] = controls
    controls_ok = all(v >= 0.9 for v in controls.values())
    if not controls_ok:
        res["problems"].append("Control probes not visible in capture: frame is stale, blank, or not this monitor.")

    prot_rect = _to_local(geom["probes"]["protected"], mon)
    prot = region_stats(_shrink(prot_rect, 6), exclude=("control_a", "control_b")) or {"diff_frac": 1.0, "black_frac": 0.0}
    prot_cyan = color_frac(prot_rect, PROTECTED_RGB)
    if prot["diff_frac"] <= tol.leak_frac:
        prot_state = "hidden"
    elif prot_cyan > 0.5:
        prot_state = "VISIBLE"
    elif prot["black_frac"] > 0.5:
        prot_state = "BLACK BOX"
    else:
        prot_state = "DISTURBED"
    res["protected_probe"] = {"state": prot_state, **{k: prot[k] for k in ("diff_frac", "black_frac")}, "cyan_frac": prot_cyan}

    # Stage integrity: everything outside probes/targets inside the work area should be backdrop.
    if work:
        l, t, r, b = work
        keep = safe.copy()
        keep[:t, :] = keep[b:, :] = False
        keep[:, :l] = keep[:, r:] = False
        for k in ("control_a", "control_b", "protected"):
            pl, pt, pr, pb = _clip(_to_local(geom["probes"][k], mon), W, H) or (0, 0, 0, 0)
            keep[pt:pb, pl:pr] = False
        for tg in targets:
            c = _clip(_to_local(tg["rect"], mon), W, H)
            if c:
                keep[c[1]:c[3], c[0]:c[2]] = False
        integrity = float(1 - bad[::3, ::3][keep[::3, ::3]].mean()) if keep.any() else 0.0
    else:
        integrity = 0.0
    res["stage_integrity"] = integrity
    if integrity < 0.9:
        res["problems"].append(f"Stage backdrop only {integrity:.0%} intact: another window covered the screen during capture.")

    leaked = False
    for tg in targets:
        st = region_stats(_to_local(tg["rect"], mon))
        entry = {"label": tg["label"], "screen_rect": tg["rect"]}
        if st is None:
            entry.update(state="OFF-SCREEN", note="window is outside the primary monitor's work area; not tested")
        else:
            entry.update(st)
            if st["black_frac"] > 0.5 and st["diff_frac"] > tol.leak_frac:
                entry["state"] = "BLACK BOX"
                entry["note"] = "Window area is captured as black (WDA_MONITOR-style): visibly reveals a protected window."
                leaked = True
            elif st["diff_frac"] > tol.leak_frac:
                entry["state"] = "VISIBLE"
                entry["note"] = f"{st['diff_frac']:.1%} of the window area differs from the backdrop."
                leaked = True
            else:
                entry["state"] = "hidden"
        res["targets"].append(entry)

    if not controls_ok or integrity < 0.9:
        verdict = INCONCLUSIVE
    elif leaked:
        verdict = FAIL
    elif prot_state != "hidden":
        verdict = INCONCLUSIVE
        res["problems"].append(f"The harness's own protected probe is {prot_state} on this path, but the app window was not: results contradict each other.")
    else:
        verdict = PASS
    res["verdict"] = verdict
    res["_frame"] = frame
    res["_expected"] = expected
    res["_bad"] = bad
    return res


def evidence_strip(res: dict, rect_local) -> np.ndarray:
    """[ captured | expected | differing pixels in red ] for one region."""
    l, t, r, b = rect_local
    cap = res["_frame"][t:b, l:r]
    exp = res["_expected"][t:b, l:r]
    over = (cap.astype(np.float32) * 0.35).astype(np.uint8)
    over[res["_bad"][t:b, l:r]] = (255, 40, 40)
    gap = np.full((b - t, 8, 3), 255, np.uint8)
    return np.concatenate([cap, gap, exp, gap, over], axis=1)
