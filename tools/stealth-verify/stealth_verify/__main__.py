"""stealth-verify: prove the app's overlay is invisible to screen sharing.

  python -m stealth_verify auto             install meeting apps if missing, launch RM.exe, test, publish to the web app
  python -m stealth_verify schedule         run "auto" daily via Windows Task Scheduler
  python -m stealth_verify run              full automated check against an already-running RM
  python -m stealth_verify run --self-test  validate the harness itself, no app needed
  python -m stealth_verify audit            window audit only (affinity, taskbar)
  python -m stealth_verify hold             keep the stage up while you share in real Zoom/Teams/Meet
  python -m stealth_verify analyze FILE     check a screenshot / recording taken on the receiving side
Exit codes: 0 pass, 1 leak found, 2 inconclusive / could not test.
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import analyze, apps, capture, platforms, report, winapi

EXIT = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}


def _targets(args):
    return [] if getattr(args, "self_test", False) else winapi.find_target_windows(args.title, args.exe)


def _audit(wins, mon) -> tuple[list[dict], list[str]]:
    rows, warnings = [], []
    for w in wins:
        d = w.to_dict()
        if w.affinity == winapi.WDA_EXCLUDEFROMCAPTURE:
            d["audit"], d["audit_note"] = "PASS", ""
        elif w.affinity == winapi.WDA_MONITOR:
            d["audit"], d["audit_note"] = "FAIL", "WDA_MONITOR shows up as a black rectangle in captures"
        else:
            d["audit"], d["audit_note"] = "FAIL", "no capture exclusion: window is capturable"
        if w.in_taskbar:
            if d["audit"] == "PASS":
                d["audit"] = "WARN"
            d["audit_note"] = (d["audit_note"] + "; " if d["audit_note"] else "") + "has a taskbar button / Alt-Tab entry"
            warnings.append(f"'{w.title or w.cls}' ({d['exe_name']}) shows a taskbar button "
                            "and Alt-Tab entry. A full-screen share captures the taskbar, so its icon/title are visible to viewers.")
        if not winapi.intersect(w.rect, mon["rect"]):
            warnings.append(f"'{w.title or w.cls}' is not on the primary monitor; only the primary monitor is capture-tested.")
        rows.append(d)
    return rows, warnings


def _print_audit(rows):
    for d in rows:
        print(f"  [{d['audit']:<4}] {d['title'] or '(untitled)'!r:<28} {d['exe_name']:<18} {d['affinity_name']:<24} "
              f"taskbar={'yes' if d['in_taskbar'] else 'no '} rect={d['rect']} {d.get('audit_note', '')}")


def cmd_audit(args) -> int:
    mon = winapi.primary_monitor()
    wins = _targets(args)
    if not wins:
        print("App not running: no window titled", args.title, "or process matching", args.exe)
        return 2
    rows, warnings = _audit(wins, mon)
    _print_audit(rows)
    for w in warnings:
        print("  WARN:", w)
    return 1 if any(r["audit"] == "FAIL" for r in rows) else 0


def cmd_run(args) -> int:
    return _run_suite(args)[0]


def _run_suite(args, extra: dict | None = None):
    """Audit + capture rounds. Returns (exit code, summary or None, out dir or None)."""
    from .stage import Stage

    mon = winapi.primary_monitor()
    wins = _targets(args)
    if not wins and not args.self_test:
        print(f"App not running: no visible window titled {args.title} or process matching {args.exe}.\n"
              "Start the app (and open the overlay) first, or use --self-test to validate the harness.")
        return 2, None, None
    backends = args.backends.split(",") if args.backends else capture.ALL_BACKENDS
    unknown = set(backends) - set(capture.ALL_BACKENDS)
    if unknown:
        print("Unknown backend(s):", ", ".join(sorted(unknown)), "· choose from", ", ".join(capture.ALL_BACKENDS))
        return 2, None, None

    rows, warnings = _audit(wins, mon)
    print("Window audit:")
    _print_audit(rows) if rows else print("  (self-test: no app windows)")

    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    stage = Stage(mon, [w.rect for w in wins])
    geom = stage.geometry()
    if not geom["protected_affinity_set"]:
        warnings.append("Could not set WDA_EXCLUDEFROMCAPTURE on the harness probe (needs Windows 10 2004+).")

    def work():
        results = []
        for rnd in range(1, args.repeat + 1):
            # Re-read the app's windows each round: they may have moved, resized or opened popups.
            current = _targets(args)
            tlist = [{"label": f"{w.title or w.cls} [{w.hwnd:#x}]", "rect": w.rect} for w in current]
            stage.raise_stack([w.hwnd for w in current])
            time.sleep(0.4)  # let DWM compose the new z-order
            for be in backends:
                t0 = time.time()
                entry = {"backend": be, "round": rnd, "description": capture.DESCRIPTIONS[be]}
                try:
                    frame = capture.capture(be, mon)
                    res = analyze.evaluate(frame, geom, tlist, lossy=be in capture.LOSSY, need_align=be in capture.LOSSY)
                    entry.update(report.save_evidence(out, f"r{rnd}_{be}", res, geom))
                except Exception as e:  # one broken path must not hide the others
                    entry.update(verdict="INCONCLUSIVE", error=f"{type(e).__name__}: {e}")
                entry["seconds"] = time.time() - t0
                tag = entry["verdict"]
                extra = ", ".join(f"{t['state']}" for t in entry.get("targets", [])) or entry.get("error", "")
                print(f"  round {rnd} {be:<8} {tag:<12} {extra}")
                results.append(entry)
            if rnd < args.repeat:
                time.sleep(args.interval)
        return results

    print(f"Capturing ({', '.join(backends)}) x{args.repeat}. Don't touch the screen; the coloured backdrop closes by itself.")
    captures = stage.run(work)

    verdicts = [c["verdict"] for c in captures] + [("FAIL" if r["audit"] == "FAIL" else "PASS") for r in rows]
    overall = "FAIL" if "FAIL" in verdicts else "INCONCLUSIVE" if "INCONCLUSIVE" in verdicts else "PASS"
    summary = {
        "verdict": overall, "started": out.name, "os": f"{platform.platform()} ({platform.version()})",
        "monitor": mon, "monitors": winapi.monitor_count(), "rounds": args.repeat, "self_test": args.self_test,
        "geometry": geom, "windows": rows, "warnings": warnings, "captures": captures, **(extra or {}),
    }
    path = report.write(out, summary)
    print(f"\nOVERALL: {overall}\nReport: {path.resolve()}")
    return EXIT[overall], summary, out


def cmd_auto(args) -> int:
    """The unattended pipeline: apps -> RM -> capture suite -> platform records -> publish."""
    print("1/4 Meeting apps")
    app_list = apps.ensure_apps(list(apps.MEETING_APPS), do_install=not args.no_install)
    drop = {"chrome": ("chrome", "chrome_rtc"), "edge": ("edge", "edge_rtc")}
    skip = {b for a in app_list if not a["installed"] and a["id"] in drop for b in drop[a["id"]]}
    if skip:
        args.backends = ",".join(b for b in (args.backends.split(",") if args.backends else capture.ALL_BACKENDS) if b not in skip)
        print("  browser not installed, skipping:", ", ".join(sorted(skip)))

    print("2/4 RM under test")
    exe = apps.find_rm(args.rm_exe)
    try:
        with apps.RunningRM(exe, args.title, args.exe) as rm:
            version = rm.version
            print(f"  RM {('v' + version) if version else '(version unknown)'}{' from ' + str(exe) if exe else ''}")
            print("3/4 Capture tests")
            code, summary, out = _run_suite(args, {"apps": app_list, "rm": {"exe": str(exe) if exe else None, "version": version}})
    except RuntimeError as e:
        print("  ERROR:", e)
        return 2
    if summary is None:
        return code

    print("4/4 Platform health")
    records = platforms.build_records(summary, app_list, version)
    for pid, r in records.items():
        print(f"  {pid:<12} {r['status']:<12} {r['result']}")
    summary["platform_records"] = records
    report.write(out, summary)
    (Path(args.out) / "latest-platform-health.json").write_text(json.dumps(records, indent=2))
    api, key = platforms.publish_config(args)
    if args.no_publish:
        print("  not published (--no-publish)")
    elif not api or not key:
        print("  not published: set STEALTH_VERIFY_API (backend base URL) and STEALTH_VERIFY_KEY "
              "(= backend PLATFORM_HEALTH_AUTOMATION_KEY) to update the web app")
    elif not platforms.publish(records, api, key):
        return max(code, 2)
    return code


def cmd_schedule(args) -> int:
    import subprocess

    bat = Path(__file__).resolve().parents[1] / "stealth-verify.bat"
    task = "RM stealth-verify"
    if args.remove:
        r = subprocess.run(["schtasks", "/Delete", "/TN", task, "/F"], capture_output=True, text=True)
        print(r.stdout or r.stderr)
        return r.returncode
    # /IT: only in the signed-in user's interactive session; screen capture needs a real desktop.
    cmd = ["schtasks", "/Create", "/TN", task, "/SC", "DAILY", "/ST", args.time, "/IT", "/F",
           "/TR", f'"{bat}" auto --repeat {args.repeat}']
    r = subprocess.run(cmd, capture_output=True, text=True)
    print(r.stdout or r.stderr)
    if r.returncode == 0:
        print(f"Runs daily at {args.time} while you are signed in. For it to publish, set STEALTH_VERIFY_API and "
              "STEALTH_VERIFY_KEY as user environment variables (setx).")
    return r.returncode


def cmd_hold(args) -> int:
    from .stage import Stage

    mon = winapi.primary_monitor()
    wins = _targets(args)
    if not wins and not args.self_test:
        print("App not running; start it first (or pass --self-test).")
        return 2
    stage = Stage(mon, [w.rect for w in wins])
    geom = stage.geometry()
    seen: Counter = Counter()
    deadline = time.time() + args.minutes * 60
    print(f"Stage is up for {args.minutes} min (Esc on the backdrop ends early).\n"
          "Now share your ENTIRE SCREEN in Zoom / Teams / Meet, and on the receiving side take screenshots\n"
          "or record the meeting. Then run:  analyze <file> --geometry " + str(Path(args.geometry).resolve()))

    def work():
        while time.time() < deadline and not stage.closed.is_set():
            current = _targets(args)
            stage.raise_stack([w.hwnd for w in current])
            for w in current:
                seen[(f"{w.title or w.cls} [{w.hwnd:#x}]", tuple(w.rect))] += 1
            time.sleep(1)

    try:
        stage.run(work)
    except RuntimeError:
        pass  # closed with Esc
    geom["targets"] = [{"label": k[0], "rect": list(k[1]), "seconds": n} for k, n in seen.most_common()]
    Path(args.geometry).write_text(json.dumps(geom, indent=2))
    if len({k[0] for k in seen}) < len(seen):
        print("Note: the app window moved during the hold; every position it occupied is checked.")
    print("Saved stage geometry to", Path(args.geometry).resolve())
    return 0


def _frames_from(path: Path, every: float):
    import cv2
    import numpy as np
    from PIL import Image

    if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
        yield 0.0, np.asarray(Image.open(path).convert("RGB"))
        return
    vc = cv2.VideoCapture(str(path))
    if not vc.isOpened():
        raise SystemExit(f"Cannot open {path}")
    fps = vc.get(cv2.CAP_PROP_FPS) or 25
    n = int(vc.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    step = max(1, int(fps * every))
    for i in range(0, max(n, 1), step):
        vc.set(cv2.CAP_PROP_POS_FRAMES, i)
        ok, bgr = vc.read()
        if not ok:
            break
        yield i / fps, bgr[:, :, ::-1].copy()
    vc.release()


def cmd_analyze(args) -> int:
    geom = json.loads(Path(args.geometry).read_text())
    for k in ("control_a", "control_b", "protected"):
        geom["probes"][k] = tuple(geom["probes"][k])
    targets = [{"label": t["label"], "rect": tuple(t["rect"])} for t in geom.get("targets", [])]
    out = Path(args.out) / ("analyze-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    captures = []
    for f in args.files:
        p = Path(f)
        for ts, frame in _frames_from(p, args.every):
            t0 = time.time()
            res = analyze.evaluate(frame, geom, targets, lossy=True, need_align=True)
            tag = f"{p.stem}_{int(ts)}s"
            entry = {"backend": f"{p.name} @ {ts:.0f}s", "round": 1, "description": "Received-side image (real meeting app)"}
            entry.update(report.save_evidence(out, tag, res, geom))
            entry["seconds"] = time.time() - t0
            print(f"  {entry['backend']:<40} {entry['verdict']:<12} {', '.join(t['state'] for t in entry['targets'])}")
            captures.append(entry)
    verdicts = [c["verdict"] for c in captures]
    # A recording legitimately contains moments without the shared screen; only real leaks fail it.
    overall = "FAIL" if "FAIL" in verdicts else "PASS" if "PASS" in verdicts else "INCONCLUSIVE"
    summary = {"verdict": overall, "started": out.name, "os": platform.platform(), "monitor": geom["monitor"],
               "monitors": "-", "rounds": len(captures), "geometry": geom, "windows": [], "captures": captures,
               "warnings": ([] if targets else ["Geometry file has no app window positions; only probes were checked."])}
    path = report.write(out, summary)
    print(f"\nOVERALL: {overall}\nReport: {path.resolve()}")
    return EXIT[overall]


def main(argv=None) -> int:
    winapi.set_dpi_aware()
    ap = argparse.ArgumentParser(prog="stealth-verify", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def target_opts(p):
        p.add_argument("--title", action="append", default=None, help="window title of the app (default: RM)")
        p.add_argument("--exe", action="append", default=None, help="process image glob (default: RM.exe)")
        p.add_argument("--self-test", action="store_true", help="no app: only check the harness probes")

    p = sub.add_parser("run", help="automated capture test")
    target_opts(p)
    p.add_argument("--backends", help="comma list from: " + ",".join(capture.ALL_BACKENDS))
    p.add_argument("--repeat", type=int, default=1, help="capture rounds (catch flicker on show/resize/animation)")
    p.add_argument("--interval", type=float, default=2.0, help="seconds between rounds")
    p.add_argument("--out", default="reports")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("auto", help="install apps, launch RM.exe, test everything, publish results")
    target_opts(p)
    p.add_argument("--rm-exe", help="path to RM.exe (default: RM_EXE env, installed RM, else dist_bin/win-unpacked)")
    p.add_argument("--backends", help="comma list from: " + ",".join(capture.ALL_BACKENDS))
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "reports"))
    p.add_argument("--no-install", action="store_true", help="don't install missing meeting apps")
    p.add_argument("--no-publish", action="store_true", help="don't update the web app's platform health")
    p.add_argument("--api", help="backend base URL (default: STEALTH_VERIFY_API env var)")
    p.set_defaults(fn=cmd_auto)

    p = sub.add_parser("schedule", help="run 'auto' daily via Task Scheduler")
    p.add_argument("--time", default="09:00", help="HH:MM")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--remove", action="store_true")
    p.set_defaults(fn=cmd_schedule)

    p = sub.add_parser("audit", help="window affinity / taskbar audit only")
    target_opts(p)
    p.set_defaults(fn=cmd_audit)

    p = sub.add_parser("hold", help="show the stage while you share in a real meeting app")
    target_opts(p)
    p.add_argument("--minutes", type=float, default=5)
    p.add_argument("--geometry", default="geometry.json")
    p.set_defaults(fn=cmd_hold)

    p = sub.add_parser("analyze", help="check received-side screenshots/recordings")
    p.add_argument("files", nargs="+")
    p.add_argument("--geometry", default="geometry.json")
    p.add_argument("--every", type=float, default=2.0, help="seconds between sampled video frames")
    p.add_argument("--out", default="reports")
    p.set_defaults(fn=cmd_analyze)

    args = ap.parse_args(argv)
    if hasattr(args, "title"):
        args.title = args.title or ["RM"]
        args.exe = args.exe or ["RM.exe"]
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
