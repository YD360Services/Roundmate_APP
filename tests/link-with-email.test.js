// "Link With Email" on the logged-out screen must never unlock the app by itself: it only opens the
// Google sign-in (with the typed email as a hint). The app unlocks later, only with a backend-issued
// token from the sign-in relay. Runs the real handler from frontend/renderer.js with stubs.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const src = fs.readFileSync(path.join(__dirname, '..', 'frontend', 'renderer.js'), 'utf8');

function extract(name) {
  const start = src.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `${name} not found`);
  let depth = 0;
  for (let i = src.indexOf('{', start); i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`${name} not closed`);
}

function run(email) {
  const calls = { browserSync: [], unlocked: 0, fetched: 0 };
  const ctx = {
    directEmailInput: { value: email },
    syncStatusMsg: { style: {}, textContent: '' },
    triggerBrowserSync: (hint) => calls.browserSync.push(hint),
    applySyncedCredentials: () => { calls.unlocked++; },
    fetch: () => { calls.fetched++; return Promise.reject(new Error('no network in test')); },
  };
  vm.runInNewContext(`${extract('handleDirectEmailLogin')}\nhandleDirectEmailLogin();`, ctx);
  return { calls, msg: ctx.syncStatusMsg.textContent };
}

test('a valid email opens Google sign-in for that account and does not unlock', () => {
  const { calls } = run('  person@example.com ');
  assert.deepEqual(calls.browserSync, ['person@example.com']);
  assert.equal(calls.unlocked, 0);
  assert.equal(calls.fetched, 0);
});

test('an invalid email shows an error, stays logged out and opens nothing', () => {
  for (const bad of ['', 'nope', 'a@b']) {
    const { calls, msg } = run(bad);
    assert.equal(calls.browserSync.length, 0);
    assert.equal(calls.unlocked, 0);
    assert.match(msg, /valid email/);
  }
});

test('no fake or offline token unlock path remains in the renderer', () => {
  assert.doesNotMatch(src, /token:\s*'offline_'/);
  assert.doesNotMatch(extract('handleDirectEmailLogin'), /applySyncedCredentials|is_mock/);
});
