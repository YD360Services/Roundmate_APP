# stealth-verify

Automated check that the RM overlay is invisible to screen sharing in Zoom, Teams, Google Meet and similar apps.
It runs on the Windows PC where RM runs, takes the screenshots itself and decides pass/fail. It also writes an
HTML report with the evidence.

## Quick start

```bat
stealth-verify.bat auto            :: the whole pipeline, unattended (see below)
stealth-verify.bat schedule        :: run "auto" every day at 09:00 (Task Scheduler, while you're signed in)
stealth-verify.bat run --repeat 5  :: capture tests against an RM that is already running
stealth-verify.bat run --self-test :: check the harness itself, no RM needed
stealth-verify.bat audit           :: window audit only (fast, no screenshots)
```

The first run creates `.venv` and installs `requirements.txt`. It needs Python 3.11+, Windows 10 2004 or later,
and winget for app installs.
Exit code: `0` pass, `1` leak found, `2` inconclusive / could not test, so it can gate a release build.

## `auto`: install → launch RM → test → update the web app

1. **Meeting apps.** Detects Chrome, Edge, Zoom, Teams and Webex, and installs any that are missing with winget
   (per-user first, machine-wide as fallback). Their versions go into the report and the published results.
   `--no-install` skips installing.
2. **RM.** Uses `--rm-exe`, else `RM_EXE`, else the installed app (`%LOCALAPPDATA%\Programs\rm`,
   `C:\Program Files\RM`), else `dist_bin\win-unpacked\RM.exe`. If RM is already running, it tests that instance.
   Otherwise it launches RM, waits for the window to settle, and kills it afterwards.
3. **Capture tests.** All 8 paths, 3 rounds by default (`--repeat`).
4. **Platform health.** Maps the results onto the platforms the web app lists, then `PUT`s them to
   `/api/platform-health/{id}`. The dashboard, landing-page status modal and Admin › Platform Tests then show them,
   labelled **Auto-tested**.

   | Platform    | Must be hidden on                    |
   |-------------|--------------------------------------|
   | Zoom        | GDI, GDI+CAPTUREBLT, DXGI, WGC       |
   | MS Teams    | WGC, DXGI, Edge capture, Edge WebRTC |
   | Google Meet | Chrome/Edge capture, Chrome/Edge WebRTC |
   | Cisco Webex | GDI, GDI+CAPTUREBLT, DXGI, WGC       |

   Status: any leak means `failed`. An inconclusive capture or a taskbar button means `warning`. Otherwise
   `operational`. The `result`, `error` and `troubleshooting` fields say exactly what was seen and how to fix it.

### Enabling publishing

1. Generate a key: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. Backend: set the env var `PLATFORM_HEALTH_AUTOMATION_KEY=<key>` (at least 32 chars) and redeploy. With no
   key set, automated writes are refused. The key can only record checks. It cannot delete them or reach any
   other admin API.
3. Test PC: `setx STEALTH_VERIFY_API https://<backend host>` and `setx STEALTH_VERIFY_KEY <key>`.

Without both variables, `auto` still runs everything and writes `reports/latest-platform-health.json`, but
publishes nothing. `--no-publish` forces that.

### What `auto` does not do

It does not join a real Zoom/Teams/Meet meeting, because that needs signed-in test accounts on both ends. The
capture paths it tests are the APIs those apps call, and `chrome_rtc`/`edge_rtc` also put the share through a
real WebRTC encoder and decoder, as Meet does. For a true end-to-end check through a meeting, use `hold` +
`analyze` below.

## How it decides

1. **Window audit.** Every visible window of the RM process (main overlay, popups, dialogs) is checked for
   `WDA_EXCLUDEFROMCAPTURE`. Missing means FAIL. `WDA_MONITOR` also fails, because it shows up as a black box.
   Windows that have a taskbar button / Alt-Tab entry get a warning: in a full-screen share the taskbar is captured,
   so viewers see the RM icon.
2. **Stage.** A full-screen backdrop with a known color grid is drawn *behind* RM. Two magenta control probes
   (unprotected) and one cyan protected probe (`WDA_EXCLUDEFROMCAPTURE` set by the harness) are drawn on top.
   Only z-order is changed: RM is never moved, resized or focused.
3. **Capture** through each path that meeting apps use:

   | Backend   | API                              | Used by                                   |
   |-----------|----------------------------------|-------------------------------------------|
   | `gdi`     | BitBlt desktop DC                | Zoom/Webex classic, most screenshot tools |
   | `gdi_blt` | BitBlt + CAPTUREBLT              | layered-window capture                    |
   | `dxgi`    | DXGI Desktop Duplication         | Zoom/Teams desktop, OBS display capture   |
   | `wgc`     | Windows.Graphics.Capture         | new Teams, Snipping Tool, Chromium        |
   | `chrome`  | `getDisplayMedia` in Chrome      | Google Meet, Teams web, Zoom web          |
   | `edge`    | `getDisplayMedia` in Edge        | Google Meet, Teams web, Zoom web          |
   | `chrome_rtc` | Chrome capture → WebRTC encode → decode | what a Meet viewer receives        |
   | `edge_rtc`   | Edge capture → WebRTC encode → decode   | Teams web / Meet viewer            |

4. **Compare.** Inside RM's window rect, each capture must be indistinguishable from the backdrop.
   - **PASS:** RM is hidden on that path.
   - **FAIL:** RM is VISIBLE, or appears as a BLACK BOX.
   - **INCONCLUSIVE:** the control probes are missing (stale or blank frame), the backdrop was covered, or the
     harness's own protected probe leaked. In those cases the capture can't be trusted either way.

Every result has an evidence strip: *captured | expected | differing pixels in red*.

## Real Zoom / Teams / Meet (end-to-end)

The local capture paths are the APIs those apps use. To also check the full path through the meeting app's
encoder and network:

```bat
stealth-verify.bat hold --minutes 5
```

While the stage is up, share your **entire screen** in the meeting and capture it on the *receiving* side: a
screenshot from a second device/account, or the meeting's recording. Then:

```bat
stealth-verify.bat analyze received.png meeting-recording.mp4 --geometry geometry.json
```

`analyze` finds the two magenta probes in each image or video frame (every 2s by default). It uses them to undo
scaling, letterboxing and the meeting window's offset, then runs the same comparison with lossy-video tolerances.

## Proving the verifier itself

`tests/fake_app.py none|monitor|exclude` opens an overlay-like window with the given affinity:

```bat
.venv\Scripts\python tests\fake_app.py none      & stealth-verify.bat run --title FAKE-RM   :: expect FAIL  (VISIBLE)
.venv\Scripts\python tests\fake_app.py monitor   & stealth-verify.bat run --title FAKE-RM   :: expect FAIL  (BLACK BOX)
.venv\Scripts\python tests\fake_app.py exclude   & stealth-verify.bat run --title FAKE-RM   :: expect PASS
```

## Limits

- Only the primary monitor is capture-tested. Windows on other monitors are flagged in the audit.
- The app is matched by window title `RM` or process `RM.exe`. In dev (`electron .`), pass `--title RM`
  (default) or `--exe electron.exe`.
- The tray icon and taskbar are reported by the audit, not pixel-tested. The backdrop covers the taskbar while
  capturing.
