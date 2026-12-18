// Backend, transcript and model text must be escaped before it joins an HTML string in the desktop UI.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const src = fs.readFileSync(path.join(__dirname, '..', 'frontend', 'renderer.js'), 'utf8').replace(/\r\n/g, '\n');

test('escapeHTML is safe in text and in attributes, and accepts missing values', () => {
  const body = src.match(/function escapeHTML\(str\) \{[\s\S]*?\n\}/)[0];
  const escapeHTML = new Function(`${body}; return escapeHTML;`)();
  assert.strictEqual(escapeHTML(`<img src=x onerror="a('b')">&`),
    '&lt;img src=x onerror=&quot;a(&#39;b&#39;)&quot;&gt;&amp;');
  assert.strictEqual(escapeHTML(null), '');
  assert.strictEqual(escapeHTML(undefined), '');
  assert.strictEqual(escapeHTML(0), '0');
});

test('untrusted values are never placed in HTML unescaped', () => {
  const raw = /(?<!\/\/ )(?:title="|data-id="|<strong>|<\/strong> |">|Error: |sessions: )\$\{(?:title|description|summaryText|msg|b\.\w+|s\.\w+|e\.message|err\.message|res\.error)\b[^}]*\}/g;
  assert.deepStrictEqual(src.match(raw) || [], []);
});

test('no inline event handlers (the CSP blocks them)', () => {
  assert.doesNotMatch(src, /<[a-z]+[^>`]*\son\w+="/i);
});
