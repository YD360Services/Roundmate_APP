// Inactivity sign-out for the desktop app (30 minutes). Loaded before renderer.js, which wires it up.
//
// Same rules as the web app (Sutra-AI-Frontend/src/services/idleTimeout.ts):
// - Real activity (pointer, keyboard, touch, scroll, focus) resets the timer. So does input anywhere on the
//   machine (main process powerMonitor), because the overlay itself is rarely clicked.
// - A running live session counts as activity the whole time: a candidate is never signed out mid-interview.
// - A warning shows IDLE_WARNING_MS before the sign-out, with "Stay signed in".
// - Windows of the app share the last-activity time through localStorage / BroadcastChannel.
// - While active, the backend is told at most once a minute, keeping its own idle limit in step.
// Exported for the renderer as window.RoundMateIdle and for Node tests (tests/idle-timeout.test.js).
(function (root) {
  'use strict';

  // The one place the desktop app's inactivity limit is set. Keep it equal to the backend's
  // SESSION_IDLE_TIMEOUT_MINUTES and the web app's IDLE_TIMEOUT_MS.
  var IDLE_TIMEOUT_MS = 30 * 60 * 1000;
  var IDLE_WARNING_MS = 2 * 60 * 1000;
  var IDLE_SIGNOUT_MESSAGE = 'You were signed out after 30 minutes of inactivity.';
  var LAST_ACTIVITY_KEY = 'roundmate:desktop-last-activity';
  var SIGNOUT_EVENT_KEY = 'roundmate:desktop-signout';
  var CHANNEL_NAME = 'roundmate-desktop-idle';
  var ACTIVITY_EVENTS = ['pointerdown', 'pointermove', 'keydown', 'touchstart', 'wheel', 'scroll', 'focus'];

  function createIdleTracker(opts) {
    var timeoutMs = opts.timeoutMs || IDLE_TIMEOUT_MS;
    var warningMs = Math.min(opts.warningMs || IDLE_WARNING_MS, timeoutMs);
    var now = opts.now || function () { return Date.now(); };
    var storage = opts.storage || null;
    var channel = opts.channel || null;
    var heartbeatMs = opts.heartbeatMs || 60 * 1000;
    var shareThrottleMs = opts.shareThrottleMs || 5 * 1000;

    var last = now();
    var lastShared = 0;
    var lastHeartbeat = 0;
    var warning = null;
    var stopped = false;
    var signedOut = false;

    function readShared() {
      try {
        var v = Number(storage && storage.getItem(LAST_ACTIVITY_KEY));
        return isFinite(v) && v > 0 ? v : 0;
      } catch (e) { return 0; }
    }

    function setWarning(msLeft) {
      var shown = msLeft === null ? null : Math.ceil(msLeft / 1000);
      if (shown === warning) return;
      warning = shown;
      if (opts.onWarningChange) opts.onWarningChange(msLeft === null ? null : Math.max(0, msLeft));
    }

    function share(t) {
      if (t - lastShared < shareThrottleMs) return;
      lastShared = t;
      try { if (storage) storage.setItem(LAST_ACTIVITY_KEY, String(t)); } catch (e) { /* blocked */ }
      try { if (channel) channel.postMessage({ type: 'activity', at: t }); } catch (e) { /* closed */ }
    }

    // `at` lets callers report activity that happened earlier (system-wide input N seconds ago).
    function noteActivityAt(at) {
      if (stopped || signedOut || !(at > last)) return;
      last = Math.min(at, now());
      setWarning(null);
      share(last);
      if (opts.onHeartbeat && last - lastHeartbeat >= heartbeatMs) {
        lastHeartbeat = last;
        try { opts.onHeartbeat(); } catch (e) { /* best effort */ }
      }
    }

    function recordActivity() { noteActivityAt(now()); }

    function signout(reason, fromOtherWindow) {
      if (signedOut || stopped) return;
      signedOut = true;
      setWarning(null);
      opts.onSignout(reason, fromOtherWindow);
    }

    function broadcastSignout(reason) {
      var at = now();
      try { if (storage) storage.setItem(SIGNOUT_EVENT_KEY, JSON.stringify({ reason: reason, at: at })); } catch (e) { /* ignore */ }
      try { if (channel) channel.postMessage({ type: 'signout', reason: reason, at: at }); } catch (e) { /* ignore */ }
    }

    function tick() {
      if (stopped || signedOut) return;
      if (opts.isPaused && opts.isPaused()) {
        // A running live session is activity.
        recordActivity();
        return;
      }
      last = Math.max(last, readShared());
      var idle = now() - last;
      if (idle >= timeoutMs) {
        broadcastSignout('idle');
        signout('idle', false);
      } else if (idle >= timeoutMs - warningMs) {
        setWarning(timeoutMs - idle);
      } else {
        setWarning(null);
      }
    }

    function onMessage(msg) {
      if (!msg || stopped) return;
      if (msg.type === 'activity' && typeof msg.at === 'number') {
        if (msg.at > last) { last = msg.at; setWarning(null); }
      } else if (msg.type === 'signout') {
        signout(msg.reason === 'manual' ? 'manual' : 'idle', true);
      }
    }

    if (channel) channel.onmessage = function (ev) { onMessage(ev && ev.data); };

    // Lift the "already seen" marker so the first activity counts, then start fresh: sign-in is activity.
    last = now() - 1;
    recordActivity();

    return {
      recordActivity: recordActivity,
      noteActivityAt: noteActivityAt,
      tick: tick,
      broadcastSignout: broadcastSignout,
      handleStorageEvent: function (key, newValue) {
        if (key === LAST_ACTIVITY_KEY && newValue) {
          onMessage({ type: 'activity', at: Number(newValue) });
        } else if (key === SIGNOUT_EVENT_KEY && newValue) {
          try {
            var parsed = JSON.parse(newValue);
            onMessage({ type: 'signout', reason: parsed && parsed.reason === 'manual' ? 'manual' : 'idle' });
          } catch (e) { /* malformed */ }
        }
      },
      lastActivity: function () { return last; },
      isSignedOut: function () { return signedOut; },
      stop: function () {
        stopped = true;
        if (channel) {
          channel.onmessage = null;
          try { channel.close(); } catch (e) { /* ignore */ }
        }
      },
    };
  }

  var api = {
    IDLE_TIMEOUT_MS: IDLE_TIMEOUT_MS,
    IDLE_WARNING_MS: IDLE_WARNING_MS,
    IDLE_SIGNOUT_MESSAGE: IDLE_SIGNOUT_MESSAGE,
    LAST_ACTIVITY_KEY: LAST_ACTIVITY_KEY,
    SIGNOUT_EVENT_KEY: SIGNOUT_EVENT_KEY,
    CHANNEL_NAME: CHANNEL_NAME,
    ACTIVITY_EVENTS: ACTIVITY_EVENTS,
    createIdleTracker: createIdleTracker,
  };
  if (root) root.RoundMateIdle = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : null);
