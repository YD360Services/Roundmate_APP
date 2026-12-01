"""Turn capture results into per-platform health records and publish them to the backend
(PUT /api/platform-health/{id}, read by the web app's dashboard and landing page)."""
from __future__ import annotations

import json
import os
import platform as _pf
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Which capture paths each platform's screen share goes through on Windows.
PLATFORMS = {
    "zoom": {"name": "Zoom", "app": "zoom", "paths": ["gdi", "gdi_blt", "dxgi", "wgc"]},
    "teams": {"name": "MS Teams", "app": "teams", "paths": ["wgc", "dxgi", "edge", "edge_rtc"]},
    "google-meet": {"name": "Google Meet", "app": "chrome", "paths": ["chrome", "chrome_rtc", "edge", "edge_rtc"]},
    "webex": {"name": "Cisco Webex", "app": "webex", "paths": ["gdi", "gdi_blt", "dxgi", "wgc"]},
}
PATH_LABEL = {"gdi": "GDI", "gdi_blt": "GDI+CAPTUREBLT", "dxgi": "DXGI", "wgc": "WGC", "chrome": "Chrome capture",
              "edge": "Edge capture", "chrome_rtc": "Chrome WebRTC", "edge_rtc": "Edge WebRTC"}
MAX = 1000


def _clip(s: str) -> str:
    return s if len(s) <= MAX else s[: MAX - 1] + "…"


def build_records(summary: dict, apps: list[dict], rm_version: str | None) -> dict[str, dict]:
    caps = summary["captures"]
    windows = summary["windows"]
    apps_by_id = {a["id"]: a for a in apps}
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    osname = f"Windows {_pf.release()} build {_pf.version().split('.')[-1]}"
    audit_fail = [w for w in windows if w["audit"] == "FAIL"]
    taskbar = [w for w in windows if w["in_taskbar"]]

    out = {}
    for pid, spec in PLATFORMS.items():
        mine = [c for c in caps if c["backend"] in spec["paths"]]
        if not mine:
            continue
        fails = [c for c in mine if c["verdict"] == "FAIL"]
        inconc = [c for c in mine if c["verdict"] == "INCONCLUSIVE"]
        passes = [c for c in mine if c["verdict"] == "PASS"]
        tested = sorted({c["backend"] for c in mine}, key=spec["paths"].index)
        app = apps_by_id.get(spec["app"]) or {}
        app_txt = f"{app['name']} {app['version']}" if app.get("version") else ""

        errors, fixes = [], []
        if fails or audit_fail:
            status = "failed"
            for c in fails:
                for t in c["targets"]:
                    if t["state"] in ("VISIBLE", "BLACK BOX"):
                        errors.append(f"{PATH_LABEL[c['backend']]}: {t['label'].split(' [')[0]} {t['state'].lower()}")
            for w in audit_fail:
                errors.append(f"window '{w['title'] or w['cls']}' has {w['affinity_name']}")
            if any("BLACK BOX" in e or "WDA_MONITOR" in e for e in errors):
                fixes.append("Use setContentProtection(true) on Windows 10 2004+ (WDA_EXCLUDEFROMCAPTURE), not WDA_MONITOR.")
            else:
                fixes.append("Every RM window (including popups/dialogs) needs setContentProtection(true) before it is shown.")
        elif inconc:
            status = "warning"
            errors.append(f"{len(inconc)} of {len(mine)} captures inconclusive: " +
                          "; ".join(sorted({(c.get('error') or '; '.join(c.get('problems', [])))[:120] for c in inconc})))
            fixes.append("Re-run stealth-verify with no other windows popping up; see the HTML report for details.")
        else:
            status = "operational"
        if taskbar and status == "operational":
            status = "warning"
        if taskbar:
            errors.append("RM has a taskbar button: visible to viewers when the entire screen (with taskbar) is shared")
            fixes.append("Set skipTaskbar: true on the RM BrowserWindow, or share a single window/tab instead of the entire screen.")

        result = (f"Automated stealth test: RM {('v' + rm_version) if rm_version else ''} overlay hidden in "
                  f"{len(passes)}/{len(mine)} captures via {', '.join(PATH_LABEL[b] for b in tested)}"
                  f"{' (' + app_txt + ' installed)' if app_txt else ''}. {osname}.")
        rec = {"status": status, "checkedAt": now, "result": _clip(result.replace("  ", " "))}
        if errors:
            rec["error"] = _clip("; ".join(errors))
        if fixes:
            rec["troubleshooting"] = _clip(" ".join(dict.fromkeys(fixes)))
        out[pid] = rec
    return out


def publish(records: dict[str, dict], api_base: str, key: str, log=print) -> bool:
    ok = True
    for pid, rec in records.items():
        url = f"{api_base.rstrip('/')}/api/platform-health/{pid}"
        req = urllib.request.Request(url, data=json.dumps(rec).encode(), method="PUT", headers={
            "Content-Type": "application/json", "X-Automation-Key": key, "User-Agent": "stealth-verify"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.loads(r.read() or b"{}")
            log(f"  published {pid:<12} {rec['status']:<12} (server source={body.get('source', '?')})")
        except urllib.error.HTTPError as e:
            ok = False
            log(f"  publish {pid} FAILED: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")
        except Exception as e:
            ok = False
            log(f"  publish {pid} FAILED: {e}")
    return ok


def publish_config(args) -> tuple[str | None, str | None]:
    api = getattr(args, "api", None) or os.environ.get("STEALTH_VERIFY_API")
    key = os.environ.get("STEALTH_VERIFY_KEY")
    return api, key
