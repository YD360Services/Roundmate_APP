"""Meeting apps (detect / install with winget) and the RM app under test (find / launch / stop)."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import winapi

TOOL_DIR = Path(__file__).resolve().parents[1]
APP_REPO = TOOL_DIR.parents[1]  # Sutra-AI-APP

MEETING_APPS = {
    "chrome": {"name": "Google Chrome", "winget": "Google.Chrome",
               "paths": [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe", r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"]},
    "edge": {"name": "Microsoft Edge", "winget": "Microsoft.Edge",
             "paths": [r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe", r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"]},
    "zoom": {"name": "Zoom Workplace", "winget": "Zoom.Zoom",
             "paths": [r"%APPDATA%\Zoom\bin\Zoom.exe", r"%ProgramFiles%\Zoom\bin\Zoom.exe", r"%ProgramFiles(x86)%\Zoom\bin\Zoom.exe"]},
    "teams": {"name": "Microsoft Teams", "winget": "Microsoft.Teams", "appx": "MSTeams", "paths": []},
    "webex": {"name": "Webex", "winget": "Cisco.Webex",
              "paths": [r"%LOCALAPPDATA%\Programs\Cisco Spark\CiscoCollabHost.exe", r"%LOCALAPPDATA%\CiscoSparkLauncher\CiscoCollabHost.exe",
                        r"%ProgramFiles%\Cisco Spark\CiscoCollabHost.exe"]},
}


def _file_version(path: str) -> str | None:
    try:
        import win32api
        info = win32api.GetFileVersionInfo(path, "\\")
        ms, ls = info["FileVersionMS"], info["FileVersionLS"]
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


def _appx_version(name: str) -> str | None:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-AppxPackage -Name {name}).Version"],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return out.splitlines()[0] if out else None
    except Exception:
        return None


def detect(app_id: str) -> dict:
    spec = MEETING_APPS[app_id]
    if spec.get("appx"):
        v = _appx_version(spec["appx"])
        if v:
            return {"id": app_id, "name": spec["name"], "installed": True, "version": v, "path": f"appx:{spec['appx']}"}
    for p in spec["paths"]:
        p = os.path.expandvars(p)
        if os.path.isfile(p):
            return {"id": app_id, "name": spec["name"], "installed": True, "version": _file_version(p), "path": p}
    return {"id": app_id, "name": spec["name"], "installed": False, "version": None, "path": None}


def install(app_id: str, log=print) -> dict:
    spec = MEETING_APPS[app_id]
    base = ["winget", "install", "--id", spec["winget"], "-e", "--silent",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
    for extra in (["--scope", "user"], []):  # per-user first (no UAC prompt), machine-wide as fallback
        log(f"  installing {spec['name']} ({spec['winget']}) {' '.join(extra)}...")
        r = subprocess.run(base + extra, capture_output=True, text=True, timeout=1200)
        found = detect(app_id)
        if found["installed"]:
            return found
        tail = (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]
        log(f"    winget exit {r.returncode}: {tail[0]}")
    return {**detect(app_id), "install_error": f"winget could not install {spec['winget']}"}


def ensure_apps(app_ids: list[str], do_install: bool, log=print) -> list[dict]:
    out = []
    for a in app_ids:
        d = detect(a)
        if not d["installed"] and do_install:
            d = install(a, log)
        log(f"  {d['name']:<16} {'v' + d['version'] if d.get('version') else ('installed' if d['installed'] else 'NOT INSTALLED')}")
        out.append(d)
    return out


# ── RM under test ────────────────────────────────────────────────────────────

def rm_candidates() -> list[Path]:
    env = os.environ.get("RM_EXE")
    c = [Path(env)] if env else []
    c += [Path(os.path.expandvars(p)) for p in (r"%LOCALAPPDATA%\Programs\rm\RM.exe", r"%LOCALAPPDATA%\Programs\RM\RM.exe",
                                                  r"%ProgramFiles%\RM\RM.exe")]
    c.append(APP_REPO / "dist_bin" / "win-unpacked" / "RM.exe")
    return c


def find_rm(explicit: str | None) -> Path | None:
    for p in ([Path(explicit)] if explicit else rm_candidates()):
        if p.is_file():
            return p
    return None


class RunningRM:
    """Launches RM.exe unless it is already running; stops it again only if we started it."""

    def __init__(self, exe: Path | None, titles, exes, log=print):
        self.exe, self.titles, self.exes, self.log = exe, titles, exes, log
        self.proc: subprocess.Popen | None = None
        self.version = _file_version(str(exe)) if exe else None

    def __enter__(self):
        if winapi.find_target_windows(self.titles, self.exes):
            self.log("  RM already running; testing the running instance")
            return self
        if not self.exe:
            raise RuntimeError("RM.exe not found. Pass --rm-exe, set RM_EXE, or build dist_bin/win-unpacked.")
        self.log(f"  launching {self.exe}")
        self.proc = subprocess.Popen([str(self.exe)], cwd=str(self.exe.parent))
        self.wait_ready()
        return self

    def wait_ready(self, timeout: float = 60):
        """Wait until RM has a visible window whose position has stopped changing."""
        deadline, last, stable = time.time() + timeout, None, 0
        while time.time() < deadline:
            wins = winapi.find_target_windows(self.titles, self.exes)
            sig = sorted((w.hwnd, w.rect) for w in wins)
            stable = stable + 1 if wins and sig == last else 0
            last = sig
            if stable >= 3:
                time.sleep(1.5)  # let the renderer paint its first frame
                return
            time.sleep(0.5)
        raise RuntimeError(f"RM did not show a window within {timeout:.0f}s")

    def __exit__(self, *exc):
        if self.proc:
            self.log("  stopping the RM instance this run started")
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
        return False
