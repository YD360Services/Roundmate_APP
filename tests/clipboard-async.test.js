// Electron 44 made the clipboard module asynchronous. An un-awaited call still looks fine, but its failure skips the
// surrounding try/catch and becomes an unhandled rejection in the main process.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

test('every clipboard call in main.js is awaited', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
  const calls = src.match(/.*\bclipboard\.(readText|writeText|read|write|has)\(.*/g) || [];
  assert.ok(calls.length >= 2);
  for (const line of calls) assert.match(line, /await clipboard\./);
});
