"""Screen capture backends: the same OS paths that meeting apps use to share a screen.

Each backend returns an RGB uint8 array of the primary monitor (browser backends may
return a scaled frame; analysis aligns it).

  gdi        BitBlt of the desktop DC (classic Zoom/Webex/legacy capture)
  gdi_blt    BitBlt with CAPTUREBLT (includes layered windows)
  dxgi       DXGI Desktop Duplication (Zoom/Teams hardware capture, OBS "display")
  wgc        Windows.Graphics.Capture, monitor item (new Teams, Chromium, Snipping Tool)
  chrome     getDisplayMedia() in Google Chrome  (Google Meet / Teams web / Zoom web)
  edge       getDisplayMedia() in Microsoft Edge
  chrome_rtc getDisplayMedia() -> WebRTC encode -> peer connection -> decoded frame, in Chrome
  edge_rtc   the same in Edge: what a Meet / Teams-web viewer actually receives
"""
from __future__ import annotations

import base64
import io
import threading
import time

import numpy as np
from PIL import Image

ALL_BACKENDS = ["gdi", "gdi_blt", "dxgi", "wgc", "chrome", "edge", "chrome_rtc", "edge_rtc"]
LOSSY = {"chrome", "edge", "chrome_rtc", "edge_rtc"}

DESCRIPTIONS = {
    "gdi": "GDI BitBlt (Zoom/Webex classic, most screenshot tools)",
    "gdi_blt": "GDI BitBlt + CAPTUREBLT (layered-window capture)",
    "dxgi": "DXGI Desktop Duplication (Zoom/Teams desktop, OBS display capture)",
    "wgc": "Windows.Graphics.Capture (new Teams, Snipping Tool, Chromium)",
    "chrome": "Chrome getDisplayMedia (Google Meet, Teams/Zoom web)",
    "edge": "Edge getDisplayMedia (Google Meet, Teams/Zoom web)",
    "chrome_rtc": "Chrome screen share sent through WebRTC and decoded (what a Meet viewer receives)",
    "edge_rtc": "Edge / WebView2 screen share sent through WebRTC and decoded (Teams web, Meet)",
}


def capture(backend: str, monitor: dict) -> np.ndarray:
    fn = {"gdi": lambda m: _gdi(m, False), "gdi_blt": lambda m: _gdi(m, True), "dxgi": _dxgi, "wgc": _wgc,
          "chrome": lambda m: _browser(m, "chrome"), "edge": lambda m: _browser(m, "msedge"),
          "chrome_rtc": lambda m: _browser(m, "chrome", "grabRtc"), "edge_rtc": lambda m: _browser(m, "msedge", "grabRtc")}[backend]
    return fn(monitor)


def _gdi(monitor: dict, captureblt: bool) -> np.ndarray:
    import win32con
    import win32gui
    import win32ui

    l, t, r, b = monitor["rect"]
    w, h = r - l, b - t
    hdesk = win32gui.GetDesktopWindow()
    src_dc = win32gui.GetWindowDC(hdesk)
    src = win32ui.CreateDCFromHandle(src_dc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src, w, h)
    mem.SelectObject(bmp)
    rop = win32con.SRCCOPY | (0x40000000 if captureblt else 0)
    mem.BitBlt((0, 0), (w, h), src, (l, t), rop)
    raw = bmp.GetBitmapBits(True)
    img = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)[:, :, 2::-1].copy()
    mem.DeleteDC()
    src.DeleteDC()
    win32gui.ReleaseDC(hdesk, src_dc)
    win32gui.DeleteObject(bmp.GetHandle())
    return img


_DXCAM = None


def _dxgi(monitor: dict) -> np.ndarray:
    global _DXCAM
    import dxcam
    import pythoncom

    try:
        pythoncom.CoInitializeEx(0)
    except pythoncom.com_error:
        pass  # thread already initialised COM in another apartment mode; that's fine
    # One camera for the process lifetime: releasing it explicitly makes dxcam's COM
    # wrappers double-release and crash the interpreter.
    if _DXCAM is None:
        _DXCAM = dxcam.create(output_idx=0, output_color="RGB")
        time.sleep(0.2)
    frame = None
    deadline = time.time() + 3
    # Desktop Duplication only yields a frame when something changed; keep the newest
    # one from at least 0.5s in, so it reflects the stage and not an earlier screen.
    t0 = time.time()
    while time.time() < deadline:
        f = _DXCAM.grab()
        if f is not None:
            frame = f
            if time.time() - t0 > 0.5:
                break
        time.sleep(0.05)
    if frame is None:
        raise RuntimeError("DXGI returned no frame (no screen update within 3s)")
    return np.ascontiguousarray(frame[:, :, :3])


def _wgc(monitor: dict) -> np.ndarray:
    from windows_capture import WindowsCapture

    holder: dict = {}
    done = threading.Event()
    cap = WindowsCapture(cursor_capture=False, draw_border=False, monitor_index=1)

    @cap.event
    def on_frame_arrived(frame, control):
        # WGC only delivers frames on change, so a static stage yields just one: take it.
        # The session starts after the stage is composed, so it is never stale.
        holder["img"] = frame.frame_buffer[:, :, 2::-1].copy()
        control.stop()

    @cap.event
    def on_closed():
        done.set()

    cap.start_free_threaded() if hasattr(cap, "start_free_threaded") else threading.Thread(target=cap.start, daemon=True).start()
    done.wait(timeout=6)
    if "img" not in holder:
        raise RuntimeError("Windows.Graphics.Capture produced no frame")
    return holder["img"]


_PAGE = """<!doctype html><html><body style="margin:0;background:#000">
<script>
async function grab(w, h) {
  const s = await navigator.mediaDevices.getDisplayMedia({
    video: { cursor: 'never', width: { ideal: w }, height: { ideal: h }, frameRate: 10 },
    audio: false, selfBrowserSurface: 'exclude', monitorTypeSurfaces: 'include'
  });
  const v = document.createElement('video');
  v.muted = true; v.srcObject = s; await v.play();
  await new Promise(r => setTimeout(r, 1500));
  const c = document.createElement('canvas');
  c.width = v.videoWidth; c.height = v.videoHeight;
  c.getContext('2d').drawImage(v, 0, 0);
  const settings = s.getVideoTracks()[0].getSettings();
  s.getTracks().forEach(t => t.stop());
  return { png: c.toDataURL('image/png'), surface: settings.displaySurface || '' };
}

// Screen share the way Meet sends it: contentHint 'detail', keep resolution, high bitrate,
// through a real RTCPeerConnection (encode -> RTP -> jitter buffer -> decode), loopback only.
async function grabRtc(w, h) {
  const s = await navigator.mediaDevices.getDisplayMedia({
    video: { cursor: 'never', width: { ideal: w }, height: { ideal: h }, frameRate: 15 },
    audio: false, selfBrowserSurface: 'exclude', monitorTypeSurfaces: 'include'
  });
  const track = s.getVideoTracks()[0];
  track.contentHint = 'detail';
  const surface = track.getSettings().displaySurface || '';
  const a = new RTCPeerConnection(), b = new RTCPeerConnection();
  a.onicecandidate = e => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = e => e.candidate && a.addIceCandidate(e.candidate);
  const got = new Promise(r => b.ontrack = e => r(e.streams[0] || new MediaStream([e.track])));
  const sender = a.addTrack(track, s);
  const p = sender.getParameters();
  p.degradationPreference = 'maintain-resolution';
  p.encodings = [{ ...(p.encodings && p.encodings[0] || {}), maxBitrate: 20000000, scaleResolutionDownBy: 1 }];
  await a.setLocalDescription(await a.createOffer());
  await b.setRemoteDescription(a.localDescription);
  await b.setLocalDescription(await b.createAnswer());
  await a.setRemoteDescription(b.localDescription);
  try { await sender.setParameters(p); } catch (e) {}
  const v = document.createElement('video');
  v.muted = true; v.srcObject = await got; await v.play();
  // Bandwidth estimation ramps up over a few seconds; wait for full resolution and a sharp frame.
  const t0 = performance.now();
  while (performance.now() - t0 < 12000 && (v.videoWidth < w * 0.95 || performance.now() - t0 < 6000)) {
    await new Promise(r => setTimeout(r, 250));
  }
  const c = document.createElement('canvas');
  c.width = v.videoWidth; c.height = v.videoHeight;
  c.getContext('2d').drawImage(v, 0, 0);
  const stats = await b.getStats();
  let codec = '';
  stats.forEach(r => { if (r.type === 'codec' && r.mimeType && r.mimeType.startsWith('video/')) codec = r.mimeType; });
  s.getTracks().forEach(t => t.stop()); a.close(); b.close();
  return { png: c.toDataURL('image/png'), surface, codec, size: [v.videoWidth, v.videoHeight] };
}
</script></body></html>"""


def _browser(monitor: dict, channel: str, fn: str = "grab") -> np.ndarray:
    from playwright.sync_api import sync_playwright

    l, t, r, b = monitor["rect"]
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=channel,
            headless=False,
            args=[
                "--auto-select-desktop-capture-source=Entire screen",
                "--use-fake-ui-for-media-stream",
                "--enable-usermedia-screen-capturing",
                "--window-position=-32000,-32000",
                "--window-size=400,300",
            ],
        )
        try:
            page = browser.new_page()
            page.route("https://stealth-verify.invalid/", lambda route: route.fulfill(status=200, content_type="text/html", body=_PAGE))
            page.goto("https://stealth-verify.invalid/")
            res = page.evaluate(f"([w, h]) => {fn}(w, h)", [r - l, b - t])
        finally:
            browser.close()
    if res.get("surface") and res["surface"] != "monitor":
        raise RuntimeError(f"browser shared a '{res['surface']}', not the entire screen")
    data = base64.b64decode(res["png"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
