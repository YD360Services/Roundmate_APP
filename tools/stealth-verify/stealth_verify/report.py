"""Evidence files + a self-contained HTML report."""
from __future__ import annotations

import html
import json
from pathlib import Path

import numpy as np
from PIL import Image

from .analyze import evidence_strip

BADGE = {"PASS": "#1f9d55", "FAIL": "#d0312d", "INCONCLUSIVE": "#c98a00", "WARN": "#c98a00", "ERROR": "#d0312d"}


def save_evidence(out: Path, tag: str, res: dict, geom: dict) -> dict:
    """Write images for one evaluated capture; strip the in-memory arrays from `res`."""
    files = {}
    frame = res.pop("_frame")
    full = Image.fromarray(frame)
    full.thumbnail((1600, 1600))
    files["full"] = f"{tag}_full.jpg"
    full.save(out / files["full"], quality=82)
    ox, oy = geom["monitor"]["rect"][:2]
    for i, tg in enumerate(res["targets"]):
        if "rect" in tg:
            name = f"{tag}_target{i}.png"
            Image.fromarray(evidence_strip({**res, "_frame": frame}, tg["rect"])).save(out / name)
            tg["evidence"] = name
    pl, pt, pr, pb = geom["probes"]["protected"]
    name = f"{tag}_protected_probe.png"
    Image.fromarray(evidence_strip({**res, "_frame": frame}, (pl - ox - 20, pt - oy - 20, pr - ox + 20, pb - oy + 20))).save(out / name)
    files["protected"] = name
    res.pop("_expected", None)
    res.pop("_bad", None)
    res["files"] = files
    return res


def _badge(v: str) -> str:
    return f'<span class="badge" style="background:{BADGE.get(v, "#666")}">{html.escape(v)}</span>'


def _pct(x) -> str:
    return "—" if x is None else f"{x:.2%}"


def write(out: Path, summary: dict) -> Path:
    (out / "results.json").write_text(json.dumps(summary, indent=2, default=str))
    e = html.escape
    rows_audit = "".join(
        f"<tr><td>{e(w['title'] or '(untitled)')}</td><td>{e(w['exe_name'])}</td><td><code>{e(w['affinity_name'])}</code></td>"
        f"<td>{'yes' if w['in_taskbar'] else 'no'}</td><td>{w['rect']}</td><td>{_badge(w['audit'])} {e(w.get('audit_note', ''))}</td></tr>"
        for w in summary["windows"]
    ) or '<tr><td colspan="6">No app windows (self-test run)</td></tr>'

    blocks = []
    for c in summary["captures"]:
        if c.get("error"):
            blocks.append(f"<section class='cap'><h3>{_badge('ERROR')} {e(c['backend'])} · round {c['round']}</h3>"
                          f"<p class='muted'>{e(c['description'])}</p><pre>{e(c['error'])}</pre></section>")
            continue
        trows = "".join(
            f"<tr><td>{e(t['label'])}</td><td>{e(t['state'])}</td><td>{_pct(t.get('diff_frac'))}</td><td>{_pct(t.get('black_frac'))}</td>"
            f"<td>{e(t.get('note', ''))}</td></tr>"
            + (f"<tr><td colspan='5'><img src='{e(t['evidence'])}' alt='evidence'></td></tr>" if t.get("evidence") else "")
            for t in c["targets"]
        ) or "<tr><td colspan='5' class='muted'>No app windows (self-test)</td></tr>"
        probs = "".join(f"<li>{e(p)}</li>" for p in c["problems"])
        pp = c["protected_probe"]
        blocks.append(f"""
<section class='cap'>
  <h3>{_badge(c['verdict'])} {e(c['backend'])} · round {c['round']}</h3>
  <p class='muted'>{e(c['description'])} · {e(c['alignment'])} · {c['seconds']:.1f}s</p>
  {'<ul class="problems">' + probs + '</ul>' if probs else ''}
  <table><tr><th>App window</th><th>State</th><th>Differs from backdrop</th><th>Black</th><th>Note</th></tr>{trows}</table>
  <p class='muted'>Controls detected: {', '.join(f'{k} {v:.0%}' for k, v in c['controls'].items())} ·
     Protected probe: <b>{e(pp['state'])}</b> · Stage intact: {c['stage_integrity']:.1%}</p>
  <details><summary>Protected probe &amp; full capture</summary>
    <img src='{e(c['files']['protected'])}' alt='protected probe'>
    <a href='{e(c['files']['full'])}'><img class='full' src='{e(c['files']['full'])}' alt='full capture'></a>
  </details>
</section>""")

    warn = "".join(f"<li>{e(w)}</li>" for w in summary["warnings"])
    extra = ""
    if summary.get("rm"):
        extra += f"<p class='muted'>RM under test: v{e(str(summary['rm'].get('version')))} · {e(str(summary['rm'].get('exe')))}</p>"
    if summary.get("apps"):
        extra += "<h2>Meeting apps</h2><table><tr><th>App</th><th>Version</th><th>Status</th></tr>" + "".join(
            f"<tr><td>{e(a['name'])}</td><td>{e(a.get('version') or '—')}</td><td>"
            f"{'installed' if a['installed'] else e(a.get('install_error', 'not installed'))}</td></tr>" for a in summary["apps"]) + "</table>"
    if summary.get("platform_records"):
        tone = {"operational": "PASS", "failed": "FAIL", "warning": "WARN"}
        extra += "<h2>Published platform health</h2><table><tr><th>Platform</th><th>Status</th><th>Result</th><th>Issue / fix</th></tr>" + "".join(
            f"<tr><td>{e(pid)}</td><td>{_badge(tone.get(r['status'], r['status']))}</td><td>{e(r['result'])}</td>"
            f"<td>{e(r.get('error', ''))}<br><span class='muted'>{e(r.get('troubleshooting', ''))}</span></td></tr>"
            for pid, r in summary["platform_records"].items()) + "</table>"
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stealth Verification Report</title>
<style>
:root {{ --bg:#f6f7f9; --fg:#16181d; --muted:#5d6470; --card:#fff; --line:#e2e5ea; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#111317; --fg:#e8eaee; --muted:#9aa1ad; --card:#1a1d23; --line:#2b2f37; }} }}
body {{ background:var(--bg); color:var(--fg); font:14px/1.5 system-ui,Segoe UI,sans-serif; margin:0; padding:24px 16px; }}
main {{ max-width:1200px; margin:auto; }}
h1 {{ font-size:22px; margin:0 0 4px; }} h2 {{ font-size:16px; margin:28px 0 8px; }} h3 {{ font-size:15px; margin:0 0 4px; }}
.badge {{ color:#fff; border-radius:4px; padding:1px 8px; font-size:12px; font-weight:600; letter-spacing:.02em; }}
.big {{ font-size:18px; padding:3px 12px; }}
.muted {{ color:var(--muted); margin:4px 0; }}
section.cap {{ background:var(--card); border:1px solid var(--line); border-radius:8px; padding:14px 16px; margin:12px 0; }}
table {{ border-collapse:collapse; width:100%; margin:8px 0; background:var(--card); }}
th,td {{ text-align:left; border-bottom:1px solid var(--line); padding:6px 8px; vertical-align:top; font-size:13px; }}
img {{ max-width:100%; border:1px solid var(--line); margin-top:6px; }} img.full {{ max-width:640px; }}
.problems {{ color:#c98a00; margin:6px 0; }} pre {{ white-space:pre-wrap; font-size:12px; }}
.legend {{ font-size:13px; color:var(--muted); }}
</style></head><body><main>
<h1>Stealth verification {_badge(summary['verdict']).replace('class="badge"', 'class="badge big"')}</h1>
<p class="muted">{e(summary['started'])} · {e(summary['os'])} · monitor {summary['monitor']['rect']} · {summary['monitors']} monitor(s) · rounds: {summary['rounds']}</p>
{extra}
{'<h2>Warnings</h2><ul>' + warn + '</ul>' if warn else ''}
<h2>Window audit</h2>
<table><tr><th>Window</th><th>Process</th><th>Display affinity</th><th>Taskbar / Alt-Tab</th><th>Rect</th><th>Result</th></tr>{rows_audit}</table>
<h2>Capture paths</h2>
<p class="legend">Each evidence strip shows <b>what the capture saw</b> | <b>what it should see if the window is invisible</b> | <b>differing pixels in red</b>.
A window passes when its area is indistinguishable from the backdrop behind it.</p>
{''.join(blocks)}
</main></body></html>"""
    path = out / "report.html"
    path.write_text(doc, encoding="utf-8")
    return path
