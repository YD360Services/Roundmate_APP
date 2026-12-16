// Target-company suggestions on the desktop setup come from our backend's company directory
// (GET /api/v1/companies/search), not the retired Clearbit API, and names are rendered as text.
// Runs the real initCompanyAutocomplete from frontend/renderer.js against a tiny fake DOM.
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

function el(tag = 'div') {
  const node = {
    tag, children: [], style: {}, className: '', textContent: '', listeners: {},
    classList: { toggle() {} },
    set innerHTML(v) { if (v === '') node.children = []; else throw new Error('innerHTML with content'); },
    appendChild(c) { node.children.push(c); return c; },
    addEventListener(t, fn) { (node.listeners[t] ||= []).push(fn); },
    querySelectorAll() { return node.children; },
    focus() {},
  };
  return node;
}

function setup(backendUrl, respond) {
  const input = el('input'); input.value = '';
  const dropdown = el();
  const fetched = [];
  const ctx = {
    backendUrl, setTimeout, clearTimeout, AbortController, Set,
    POPULAR_GLOBAL_COMPANIES: [{ name: 'Google', domain: 'google.com' }],
    document: { createElement: (t) => el(t), activeElement: input },
    fetch: async (url) => { fetched.push(url); return respond(url); },
  };
  vm.runInNewContext(`${extract('initCompanyAutocomplete')}\ninitCompanyAutocomplete(input, dropdown, null);`,
    Object.assign(ctx, { input, dropdown }));
  const type = async (text) => {
    input.value = text;
    input.listeners.input.forEach(fn => fn());
    await new Promise(r => setTimeout(r, 250));
  };
  const rows = () => dropdown.children.map(r => r.children.map(c => c.textContent));
  return { type, rows, fetched };
}

const ok = (companies) => ({ ok: true, json: async () => ({ companies }) });

test('typing asks our backend and shows its companies', async () => {
  const t = setup('https://api.example', () => ok([
    { name: 'CRED', domain: 'cred.club', logo: null }, { name: 'Credit Karma', domain: 'creditkarma.com' },
  ]));
  await t.type('cred');
  assert.deepEqual(t.fetched, ['https://api.example/api/v1/companies/search?q=cred&limit=8']);
  assert.deepEqual(t.rows(), [['CRED', 'cred.club'], ['Credit Karma', 'creditkarma.com']]);
});

test('company names are shown as text, not HTML', async () => {
  const t = setup('https://api.example', () => ok([{ name: '<img src=x onerror=alert(1)>', domain: '' }]));
  await t.type('img');
  assert.deepEqual(t.rows(), [['<img src=x onerror=alert(1)>']]);
});

test('offline: built-in matches only, no request', async () => {
  const t = setup('', () => { throw new Error('should not fetch'); });
  await t.type('goo');
  assert.equal(t.fetched.length, 0);
  assert.deepEqual(t.rows(), [['Google', 'google.com']]);
});

test('no third-party company API remains in the renderer', () => {
  assert.doesNotMatch(src, /clearbit/i);
});
