// Installers are public downloads: a developer's .env must never be packed into one, and the code that
// collects a signed-in session from the backend must be unguessable.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.join(__dirname, '..');
const { build } = require('../package.json');

test('no .env file is packed into the installer', () => {
  const included = [...build.files, ...(build.asarUnpack || [])].filter((p) => !String(p).startsWith('!'));
  assert.deepEqual(included.filter((p) => /\.env|^\*\*?(\/\*)?$/.test(p)), []);
});

test('the sign-in relay code uses the secure random generator', () => {
  const src = fs.readFileSync(path.join(root, 'frontend', 'renderer.js'), 'utf8');
  const line = src.split('\n').find((l) => l.includes('const syncCode ='));
  assert.match(line, /crypto\.getRandomValues/);
  assert.doesNotMatch(line, /Math\.random/);
  const code = new Function('crypto', `${line}; return syncCode;`)(globalThis.crypto);
  assert.match(code, /^sync_[0-9a-f]{32}$/);
});
