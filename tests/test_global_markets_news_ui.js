/* Security & rendering smoke test for dashboard/global_markets_news.js */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', 'dashboard', 'global_markets_news.js'), 'utf8');

// 1. Assert zero inline event handlers in JS source
assert.strictEqual(/\bonclick\s*=|\bonerror\s*=|\bonload\s*=/i.test(src), false, 'Found unsafe inline handler');

const sandbox = {
  window: { API: '', _marketFocusConfig: { active_focus: 'all', crypto_enabled: true, forex_enabled: true, nse_enabled: false } },
  document: { readyState: 'loading', addEventListener: () => {}, getElementById: () => null },
  fetch: () => Promise.reject(new Error('offline')),
  Date,
  console,
};
vm.runInNewContext(src, sandbox, { filename: 'global_markets_news.js' });
const ui = sandbox.window.GlobalMarketsNewsUI;
assert.ok(ui, 'GlobalMarketsNewsUI missing');

// 2. Dedup + newest-first merge check
const merged = ui._mergeAndDedup([
  { market: 'CRYPTO', items: [
    { headline: 'Fed holds rates steady!', published_at_utc: '2026-12-28T10:00:00Z', source: 'Fed', source_url: 'https://federalreserve.gov/a' },
    { headline: 'BTC breaks range', published_at_utc: '2026-12-28T12:00:00Z', source: 'CT', source_url: 'https://cointelegraph.com/b' },
  ] },
  { market: 'FOREX', items: [
    { headline: 'Fed holds rates steady!', published_at_utc: '2026-12-28T11:00:00Z', source: 'ECB', source_url: 'https://ecb.europa.eu/c' },
  ] },
]);
assert.strictEqual(merged.length, 2, 'Expected dedup across markets');
assert.strictEqual(merged[0].headline, 'BTC breaks range', 'Expected newest headline first');

// 2b. Balanced 2+2+2 mix on All tab even when Crypto has many newer items
const balanced = ui._mergeAndDedup([
  { market: 'CRYPTO', items: [1, 2, 3, 4, 5].map((i) => ({ headline: `Crypto ${i}`, published_at_utc: `2026-12-28T14:0${i}:00Z` })) },
  { market: 'FOREX', items: [1, 2].map((i) => ({ headline: `Forex ${i}`, published_at_utc: `2026-12-28T09:0${i}:00Z` })) },
  { market: 'COMMODITY', items: [1, 2].map((i) => ({ headline: `Commod ${i}`, published_at_utc: `2026-12-28T10:0${i}:00Z` })) },
], 6, true);
assert.strictEqual(balanced.length, 6, 'Expected 6 balanced items');
assert.strictEqual(balanced.filter((x) => x._market === 'CRYPTO').length, 2, 'Expected 2 Crypto items');
assert.strictEqual(balanced.filter((x) => x._market === 'FOREX').length, 2, 'Expected 2 Forex items');
assert.strictEqual(balanced.filter((x) => x._market === 'COMMODITY').length, 2, 'Expected 2 Commodity items');

// 3. Adversarial XSS & javascript: URL gate
const html = ui._buildNewsHtml([
  {
    _market: 'CRYPTO',
    headline: '<script>alert(1)</script> BTC',
    source: '<img src=x onerror=alert(2)>',
    sentiment: 'BULLISH',
    impact: 'HIGH',
    published_at_utc: '2026-12-28T12:00:00Z',
    source_url: 'javascript:alert(3)',
  },
  {
    _market: 'COMMODITY',
    headline: 'Gold rallies',
    source: 'Yahoo',
    sentiment: 'BEARISH',
    impact: 'LOW',
    published_at_utc: '2026-12-28T11:00:00Z',
    source_url: 'https://finance.yahoo.com/quote/GC=F',
  },
]);
assert.ok(!html.includes('<script>alert(1)'), 'Unescaped script leaked');
assert.ok(!html.includes('<img src=x'), 'Unescaped img leaked');
assert.ok(!html.includes('javascript:alert(3)'), 'Unsafe javascript: URL leaked');
assert.ok(html.includes('href="https://finance.yahoo.com/quote/GC=F"'), 'Valid https link missing');

// 4. DATA_UNAVAILABLE empty state check
const emptyHtml = ui._buildNewsHtml([], { unavailable: true });
assert.ok(emptyHtml.includes('data-gmn-retry'), 'Missing Retry button on unavailable');

// 4b. MIXED + STALE pills & sentiment reason tooltip
const staleMixedHtml = ui._buildNewsHtml([
  {
    _market: 'GLOBAL',
    headline: 'FOMC minutes released',
    source: 'Fed Press',
    sentiment: 'MIXED',
    impact: 'CRITICAL',
    is_stale: true,
    reason: 'Deterministic rule match: mixed cues.',
    published_at_utc: '2026-12-01T12:00:00Z',
    source_url: 'https://www.federalreserve.gov/test',
  },
]);
assert.ok(staleMixedHtml.includes('is-mixed'), 'Missing MIXED sentiment pill class');
assert.ok(staleMixedHtml.includes('is-stale'), 'Missing STALE pill class');
assert.ok(staleMixedHtml.includes('MACRO'), 'Missing MACRO label for GLOBAL market');
assert.ok(staleMixedHtml.includes('title="Deterministic rule match: mixed cues."'), 'Missing sentiment reason tooltip');

// 4c. High-impact empty filter state
const hiEmptyHtml = ui._buildNewsHtml([], { unavailable: false, highOnly: true });
assert.ok(hiEmptyHtml.includes('data-gmn-high'), 'Missing Show all toggle on high-impact empty state');

// 5. Verify src/worker.js includes /api/intelligence/news in public cacheable & news sets
const workerSrc = fs.readFileSync(path.join(__dirname, '..', 'src', 'worker.js'), 'utf8');
const hits = workerSrc.match(/\/api\/intelligence\/news/g) || [];
assert.ok(hits.length >= 2, 'Expected /api/intelligence/news in both PUBLIC_CACHEABLE_PATHS and NEWS_AND_EOD_PATHS');

console.log('ALL global_markets_news.js security & rendering tests PASSED!');
