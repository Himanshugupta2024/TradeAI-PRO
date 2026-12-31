/**
 * TradeAI PRO — Admin Console Resilience & Honesty Regression Suite
 * Verifies:
 *   1. Inline script syntax validity in dashboard/admin.html
 *   2. Zero hardcoded ₹10,00,000 / 100000 equity fallbacks or dark-only hexes (#fca5a5/#60a5fa/#c084fc)
 *   3. POST /api/market-control/focus returning 200 {degraded: true} NEVER logs "Unauthorized"
 *   4. Real 403 {code: INVALID_KEY, error: ...} surfaces server text & opens re-unlock banner
 *   5. HTTP 429 triggers global backoff cooldown + Retry-After (int and HTTP-date) parsing
 *   6. Missing portfolio stats render '—' (never ₹1,00,000 / ₹10,00,000)
 *   7. Diagnostic sanitizer redacts adminKey, Bearer tokens, and headers
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const htmlPath = path.resolve(process.cwd(), 'dashboard', 'admin.html');
const html = fs.readFileSync(htmlPath, 'utf8');

// 1. Static HTML honesty & token checks
assert.ok(!html.includes('>₹10,00,000<'), 'Hardcoded ₹10,00,000 must not appear inside #valTotalCapital');
assert.ok(!html.includes('?? 100000)'), 'Hardcoded 100000 fallback must not appear in admin.html');
for (const badHex of ['#fca5a5', '#60a5fa', '#c084fc', '#fde68a']) {
  assert.ok(!html.toLowerCase().includes(badHex), `Dark-only hex ${badHex} must use tokens.css variable`);
}

// 2. Extract inline script block & verify syntax
const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>\s*<script src="\/static\/shoonya_modal\.js/);
assert.ok(scriptMatch, 'Expected inline admin <script> block');
const inlineJs = scriptMatch[1];
new vm.Script(inlineJs, { filename: 'dashboard/admin.html' });

// 3. Minimal DOM + fetch VM sandbox
const elements = new Map();
function makeEl(id) {
  if (elements.has(id)) return elements.get(id);
  const el = {
    id,
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    checked: true,
    scrollTop: 0,
    scrollHeight: 0,
    style: { display: '' },
    className: '',
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, f) { if (f === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); } else if (f) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    addEventListener() {},
    getAttribute() { return ''; },
    setAttribute() {},
    querySelectorAll() { return []; },
    focus() {},
  };
  elements.set(id, el);
  return el;
}

['authGate', 'adminKeyInput', 'authError', 'btnUnlock', 'consoleBody', 'rateLimitBanner', 'rateLimitBannerText',
 'reunlockBanner', 'reunlockBannerText', 'btnApplyMarketFocus', 'chkEnableNse', 'chkEnableCrypto',
 'chkEnableForex', 'chkEnableCommodity', 'valTotalCapital', 'badgePortfolioStatus', 'valOpenTrades',
 'valWinRate', 'valDailyPnl', 'logSearchInput'].forEach(makeEl);
makeEl('chkEnableNse').checked = false;
makeEl('chkEnableCrypto').checked = true;
makeEl('chkEnableForex').checked = true;
makeEl('chkEnableCommodity').checked = true;

let fetchHandler = async () => ({
  ok: true,
  status: 200,
  headers: new Map([['content-type', 'application/json']]),
  json: async () => ({}),
});

const sandbox = {
  console,
  window: { location: { hostname: 'tradeai-pro.tradingpro.workers.dev' }, addEventListener() {} },
  document: {
    hidden: false,
    documentElement: { setAttribute() {}, getAttribute() { return 'dark'; } },
    getElementById: (id) => makeEl(id),
    querySelectorAll: () => [],
    addEventListener() {},
  },
  sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} },
  localStorage: { getItem: () => '', setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  Date,
  Math,
  JSON,
  Map,
  Set,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Error,
  Promise,
  RegExp,
  parseInt,
  parseFloat,
  encodeURIComponent,
  fetch: (url, opts) => fetchHandler(url, opts),
};
vm.createContext(sandbox);
vm.runInContext(inlineJs, sandbox);

const run = async () => {
  vm.runInContext("adminKey = 'super-secret-op-key-999';", sandbox);

  // Test A: Degraded 200 on POST /api/market-control/focus NEVER prints "Unauthorized"
  fetchHandler = async () => ({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => ({ active_focus: 'all', degraded: true, updated_by: 'edge_fallback' }),
  });
  await vm.runInContext('saveMarketFocusControls()', sandbox);
  const logsAfterDegraded = vm.runInContext('_logEntries.map(e => e.msg).join(" | ")', sandbox);
  assert.ok(/degraded|rate-limited/i.test(logsAfterDegraded), `Expected degraded warning, got: ${logsAfterDegraded}`);
  assert.ok(!/Unauthorized/i.test(logsAfterDegraded), `Must NOT fabricate Unauthorized on degraded 200: ${logsAfterDegraded}`);

  // Test B: Real 403 INVALID_KEY surfaces real server text + shows re-unlock banner
  fetchHandler = async () => ({
    ok: false,
    status: 403,
    headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => ({ success: false, code: 'INVALID_KEY', error: 'Operator key invalid', message: 'Operator key invalid' }),
  });
  await vm.runInContext('saveMarketFocusControls()', sandbox);
  assert.strictEqual(makeEl('reunlockBanner').style.display, 'flex', 'Re-unlock banner must appear on INVALID_KEY 403');
  const logsAfter403 = vm.runInContext('_logEntries.map(e => e.msg).join(" | ")', sandbox);
  assert.ok(logsAfter403.includes('Operator key invalid'), `Expected real server message, got: ${logsAfter403}`);

  // Test C: Retry-After parser supports integer seconds and HTTP dates
  const msInt = vm.runInContext('_parseRetryAfterMs("12")', sandbox);
  assert.strictEqual(msInt, 12000);
  const futureDate = new Date(Date.now() + 18000).toUTCString();
  const msDate = vm.runInContext(`_parseRetryAfterMs(${JSON.stringify(futureDate)})`, sandbox);
  assert.ok(msDate >= 15000 && msDate <= 20000, `Unexpected HTTP-date backoff: ${msDate}`);

  // Test D: HTTP 429 triggers global backoff cooldown and skips background retries
  let calls429 = 0;
  fetchHandler = async () => {
    calls429 += 1;
    return {
      ok: false,
      status: 429,
      headers: {
        get: (k) => {
          const lk = k.toLowerCase();
          if (lk === 'content-type') return 'application/json';
          if (lk === 'retry-after') return '20';
          return null;
        },
      },
      json: async () => ({ error: 'Rate limit in effect. Retrying shortly...' }),
    };
  };
  await assert.rejects(() => vm.runInContext("apiCall('/api/admin/snapshot')", sandbox));
  assert.strictEqual(calls429, 1, '429 must NOT amplify into 3 parallel retries');
  assert.strictEqual(makeEl('rateLimitBanner').style.display, 'flex', 'Rate limit banner must show');
  await assert.rejects(() => vm.runInContext("apiCall('/api/admin/snapshot', 'GET', null, 1, { background: true })", sandbox));
  assert.strictEqual(calls429, 1, 'Background poll during cooldown must be skipped without hitting fetch');

  // Test E: Missing capital never falls back to ₹1,00,000 or ₹10,00,000
  vm.runInContext('_applyStatsCard(null, null, null)', sandbox);
  assert.strictEqual(makeEl('valTotalCapital').textContent, '—');
  vm.runInContext('_applyStatsCard({}, null, null)', sandbox);
  assert.strictEqual(makeEl('valTotalCapital').textContent, '—');

  // Test F: Diagnostic sanitizer strictly redacts adminKey and tokens
  const clean = vm.runInContext("_sanitizeDiagnosticText('key=super-secret-op-key-999 Bearer abc123 token=xyz987')", sandbox);
  assert.ok(!clean.includes('super-secret-op-key-999'), `adminKey leaked: ${clean}`);
  assert.ok(!clean.includes('abc123'), `Bearer token leaked: ${clean}`);
  assert.ok(!clean.includes('xyz987'), `token leaked: ${clean}`);

  console.log('ALL ADMIN RESILIENCE CHECKS PASSED');
};

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
