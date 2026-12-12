// Unit tests for the desktop inactivity sign-out (frontend/idle-timeout.js). Run: npm test
const { test } = require('node:test');
const assert = require('node:assert/strict');
const Idle = require('../frontend/idle-timeout.js');

const MIN = 60 * 1000;

function setup(over = {}) {
  const clock = { t: 1_000_000 };
  const events = [];
  const warnings = [];
  const tracker = Idle.createIdleTracker({
    now: () => clock.t,
    onWarningChange: (ms) => warnings.push(ms),
    onSignout: (reason, other) => events.push(`${reason}:${other ? 'other' : 'self'}`),
    ...over,
  });
  return { clock, events, warnings, tracker };
}

test('the limit is 30 minutes with a 2-minute warning', () => {
  assert.equal(Idle.IDLE_TIMEOUT_MS, 30 * MIN);
  assert.equal(Idle.IDLE_WARNING_MS, 2 * MIN);
});

test('warns 2 minutes before and signs out after 30 idle minutes, once', () => {
  const { clock, events, warnings, tracker } = setup();
  clock.t += 27 * MIN; tracker.tick();
  assert.deepEqual(warnings, []);
  clock.t += 1.5 * MIN; tracker.tick();
  assert.ok(warnings.at(-1) > 0);
  clock.t += 1.5 * MIN; tracker.tick(); tracker.tick();
  assert.deepEqual(events, ['idle:self']);
  assert.equal(tracker.isSignedOut(), true);
});

test('"Stay signed in" resets the timer', () => {
  const { clock, events, warnings, tracker } = setup();
  clock.t += 29 * MIN; tracker.tick();
  tracker.recordActivity();
  assert.equal(warnings.at(-1), null);
  clock.t += 29 * MIN; tracker.tick();
  assert.deepEqual(events, []);
});

test('a live session is activity, however long', () => {
  let live = true;
  const { clock, events, tracker } = setup({ isPaused: () => live });
  for (let i = 0; i < 180; i++) { clock.t += MIN; tracker.tick(); }
  assert.deepEqual(events, []);
  live = false;
  clock.t += 31 * MIN; tracker.tick();
  assert.deepEqual(events, ['idle:self']);
});

test('system-wide input (powerMonitor idle seconds) counts as activity', () => {
  const { clock, events, tracker } = setup();
  clock.t += 25 * MIN;
  tracker.noteActivityAt(clock.t - 10 * 1000); // input elsewhere on the machine 10 s ago
  clock.t += 20 * MIN; tracker.tick();
  assert.deepEqual(events, []);
  // an older system timestamp never moves the timer backwards
  tracker.noteActivityAt(clock.t - 60 * MIN);
  clock.t += 11 * MIN; tracker.tick();
  assert.deepEqual(events, ['idle:self']);
});

test('server heartbeat at most once a minute', () => {
  let beats = 0;
  const { clock, tracker } = setup({ onHeartbeat: () => { beats++; } });
  assert.equal(beats, 1);
  for (let i = 0; i < 11; i++) { clock.t += 5000; tracker.recordActivity(); }
  assert.equal(beats, 1);
  clock.t += 5000; tracker.recordActivity();
  assert.equal(beats, 2);
});

test('a sign-out announced by another window applies here', () => {
  const { events, tracker } = setup();
  tracker.handleStorageEvent(Idle.SIGNOUT_EVENT_KEY, JSON.stringify({ reason: 'idle' }));
  assert.deepEqual(events, ['idle:other']);
});
