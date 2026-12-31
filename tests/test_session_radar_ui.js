/* Security & rendering smoke test for dashboard/session_radar.js */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '..', 'dashboard', 'session_radar.js'), 'utf8');

// 1. Assert zero inline event handlers in JS source
assert.strictEqual(/\bonclick\s*=|\bonerror\s*=|\bonload\s*=/i.test(src), false, 'Found unsafe inline event handler');

// 2. Load inside minimal DOM sandbox
const elements = {};
const sandbox = {
  window: { API: '', location: { href: '/', hash: '' }, switchTab: () => {} },
  document: {
    readyState: 'loading',
    addEventListener: () => {},
    getElementById: (id) => elements[id] || null,
  },
  fetch: () => Promise.reject(new Error('offline')),
  setInterval,
  clearInterval,
  console,
};
vm.runInNewContext(src, sandbox, { filename: 'session_radar.js' });

const ui = sandbox.window.SessionRadarUI;
assert.ok(ui, 'SessionRadarUI missing');

// 3. Adversarial XSS escape test
const xss = ui._renderResults({
  posture: 'ACTIONABLE',
  top_setups: [
    {
      market: 'FOREX',
      symbol: "EUR/USD'\"<img src=x onerror=alert(1)>",
      direction: 'LONG',
      timeframe: '4h',
      entry: 1.05,
      sl: 1.04,
      tp1: 1.07,
      rr: 2.0,
      score: 84,
      data_source: 'Twelve Data',
      freshness: 'CACHED',
      target_tab: 'forex',
      target_url: '/#forex',
    },
  ],
  blocked_setups: [
    {
      market: 'CRYPTO',
      symbol: '<script>evil()</script>',
      direction: 'WATCH',
      reason_codes: ["BAD'\"REASON"],
    },
  ],
  errors: { CRYPTO: '<svg onload=alert(2)>' },
});
assert.ok(!xss.includes('<img src=x'), 'Unescaped img tag leaked');
assert.ok(!xss.includes('<script>evil'), 'Unescaped script tag leaked');
assert.ok(!xss.includes('<svg onload'), 'Unescaped svg tag leaked');
assert.ok(xss.includes('&lt;script&gt;evil()&lt;/script&gt;'), 'Missing escaped symbol');

// 4. STAND DOWN state check (without blocked rows -> no WATCH ONLY cards)
const sd = ui._renderResults({ posture: 'STAND_DOWN', top_setups: [], blocked_setups: [], errors: {} });
assert.ok(sd.includes('STAND DOWN'), 'Missing STAND DOWN message');
assert.ok(!sd.includes('Closest to Watch'), 'Unexpected WATCH ONLY section on empty blocked');

// 4b. STAND DOWN with blocked rows -> top 3 WATCH ONLY prioritized (directional + R:R>=1.5 first) & XSS-safe
const sdWatch = ui._renderResults({
  posture: 'STAND_DOWN',
  top_setups: [],
  blocked_setups: [
    { market: 'FOREX', symbol: 'EUR/USD', direction: 'SHORT', timeframe: '4h', rr: 1.5, score: 65, reason_codes: ['Fill R:R 1.31x < 1.50x'], target_tab: 'forex', target_url: '/#forex' },
    { market: 'COMMODITY', symbol: 'SILVER', direction: 'WATCH', timeframe: '15m/MTF', rr: 2.0, score: 50, reason_codes: ['TIMEFRAME_15M_DISABLED'], target_tab: 'commodity', target_url: '/#commodity' },
    { market: 'FOREX', symbol: 'USD/JPY', direction: 'LONG', timeframe: '4h', rr: 1.2, score: 60, reason_codes: ["<img src=x onerror=alert(9)>"], target_tab: 'forex', target_url: '/#forex' },
    { market: 'CRYPTO', symbol: 'BTCUSDT', direction: 'SHORT', timeframe: '15m/MTF', rr: 2.0, score: 70, reason_codes: ['Net R:R 0.07x'], target_tab: 'crypto', target_url: '/crypto' },
  ],
  errors: {},
});
assert.ok(sdWatch.includes('Closest to Watch'), 'Missing Closest to Watch section');
assert.ok(sdWatch.includes('WATCH ONLY'), 'Missing WATCH ONLY badge');
assert.strictEqual((sdWatch.match(/sr-watch-card/g) || []).length, 3, 'Expected max 3 watch cards');
assert.ok(!sdWatch.includes('<img src=x'), 'Unescaped tag inside watch reason');
assert.ok(sdWatch.indexOf('BTCUSDT') < sdWatch.indexOf('USD/JPY'), 'Directional R:R>=1.5 card should rank ahead of R:R<1.5');
assert.ok(sdWatch.includes('data-sr-symbol="BTCUSDT"'), 'Watch card missing data-sr-symbol');
assert.ok(sdWatch.includes('data-sr-tf="15m"'), 'Watch card should normalize 15m/MTF to data-sr-tf=15m');
assert.strictEqual(ui._buildCryptoTargetUrl('/crypto', 'XRPUSDT', '4h'), '/crypto?symbol=XRPUSDT&tf=4h');
assert.strictEqual(ui._buildCryptoTargetUrl('/crypto', 'AVAXUSDT', '1h/MTF'), '/crypto?symbol=AVAXUSDT&tf=1h');
assert.strictEqual(ui._buildCryptoTargetUrl('/crypto', 'SOL<script>', '99z'), '/crypto?symbol=SOLSCRIPT');

// 5. ACTIONABLE state omits WATCH ONLY block and renders escaped per-market summary strip
assert.ok(!xss.includes('Closest to Watch'), 'WATCH ONLY should not show when ACTIONABLE');
const withSummary = ui._renderResults({
  posture: 'ACTIONABLE',
  market_summary: [
    { market: 'FOREX', label: 'Forex', scanned: 15, approved: 1, blocked: 14, top_blocker: '' },
    { market: 'CRYPTO', label: 'Crypto', scanned: 8, approved: 0, blocked: 8, top_blocker: 'ETHUSDT: <img src=x>' },
  ],
  top_setups: [],
  blocked_setups: [],
  errors: {},
});
assert.ok(withSummary.includes('sr-mkt-summary'), 'Missing market summary strip');
assert.ok(withSummary.includes('1/15 ok'), 'Missing Forex count');
assert.ok(withSummary.includes('0/8 ok'), 'Missing Crypto count');
assert.ok(!withSummary.includes('<img src=x'), 'Unescaped tag inside market summary');
const idleHtml = ui._renderResults({ posture: 'IDLE', market_summary: [{ market: 'FOREX', label: 'Forex', scanned: 15, approved: 1 }] });
assert.ok(!idleHtml.includes('sr-mkt-summary'), 'Summary strip should stay hidden on IDLE');

// 6. FX 5-decimal and NATURALGAS 3-decimal precision checks
assert.strictEqual(ui._fmtNum(1.27725, 'FOREX', 'GBP/USD'), '1.27725', 'Expected 5 decimals for GBP/USD');
assert.strictEqual(ui._fmtNum(173.70599, 'FOREX', 'EUR/JPY'), '173.706', 'Expected 3 decimals for EUR/JPY');
assert.strictEqual(ui._fmtNum(2.958, 'COMMODITY', 'NATURALGAS'), '2.958', 'Expected 3 decimals for NATURALGAS');

// 5. Empty markets check (e.g. admin disabled everything)
const em = ui._renderMarketCards([]);
assert.ok(em.includes('No markets enabled'), 'Missing empty markets notice');

// 6. Verify EVENT_CAUTION pill, STALE age label, context chips & XSS escaping
const evCards = ui._renderMarketCards([
  {
    market: 'FOREX',
    label: 'Forex',
    status: 'PEAK',
    session_label: 'London + NY Overlap',
    best_symbols: ['EUR/USD'],
    event_risk: { status: 'EVENT_CAUTION', impact: 'HIGH_IMPACT', title: 'CPI <script>x</script>', starts_in_min: 15 },
    target_tab: 'forex',
    target_url: '/#forex',
  },
]);
assert.ok(evCards.includes('EVENT'), 'Missing EVENT_CAUTION badge on market card');
assert.ok(!evCards.includes('<script>x'), 'Unescaped event title leaked');

const badgeHtml = ui._renderResults({
  posture: 'ACTIONABLE',
  top_setups: [
    {
      market: 'CRYPTO',
      symbol: 'SOLUSDT',
      direction: 'LONG',
      timeframe: '1h',
      entry: 58.8,
      sl: 57.5,
      tp1: 60.8,
      rr: 1.54,
      score: 68,
      cache_age_min: 42,
      badges: ['COUNTER_EMA50', 'FEE_SENSITIVE'],
      data_source: 'Binance Spot',
      freshness: 'CACHED',
      target_tab: 'crypto',
      target_url: '/crypto',
    },
  ],
  blocked_setups: [],
  errors: {},
});
assert.ok(badgeHtml.includes('COUNTER_EMA50'), 'Missing COUNTER_EMA50 chip');
assert.ok(badgeHtml.includes('FEE_SENSITIVE'), 'Missing FEE_SENSITIVE chip');
assert.ok(badgeHtml.includes('(42m)'), 'Missing cache_age_min label');

// 7. Verify src/worker.js keeps /api/session-radar strictly private
const workerSrc = fs.readFileSync(path.join(__dirname, '..', 'src', 'worker.js'), 'utf8');
assert.ok(workerSrc.includes('pathname.startsWith("/api/session-radar")'), 'Worker missing /api/session-radar private bypass');

// 8. Verify operator key unlock UX (delegated, no inline handlers, localStorage fallback, prod-friendly offline copy)
const b401 = ui._buildAuthBannerHtml(401);
assert.ok(b401.includes('data-sr-action="unlock"'), '401 banner missing delegated unlock button');
assert.ok(!b401.includes('data-sr-action="clear-key"'), '401 banner should not show clear-key');
const b403 = ui._buildAuthBannerHtml(403);
assert.ok(b403.includes('data-sr-action="clear-key"'), '403 banner missing clear-key button');
assert.ok(b403.includes('HTTP 403'), '403 banner missing rejected-key status');
assert.ok(!/on(click|change|input)\s*=/i.test(src), 'session_radar.js must have zero inline handlers');
assert.ok(!/localStorage\.(get|set)Item\(['"](tradeai_admin_key|admin_api_key)/.test(src), 'session_radar.js must use sessionStorage only (never localStorage)');
assert.ok(src.includes("localStorage.removeItem('tradeai_admin_key')"), 'session_radar.js must purge legacy localStorage admin key');
assert.ok(src.includes('Backend temporarily unreachable'), 'Missing prod-friendly unreachable message');
assert.ok(!src.includes('restart local backend'), 'Stale local-only error text still present');

const indexHtml = fs.readFileSync(path.join(__dirname, '..', 'dashboard', 'index.html'), 'utf8');
assert.match(indexHtml, /\/static\/session_radar\.js\?v=10\b/, 'index.html must reference session_radar.js?v=10');

// 9. Phase 8 additive UI checks (EVENT_BLACKOUT, intel pills, Net R:R/cost_R, health strip, analytics summary, XSS)
const boCards = ui._renderMarketCards([
  {
    market: 'CRYPTO',
    label: 'Crypto',
    status: 'PEAK',
    session_label: '24/7 Live',
    best_symbols: ['BTCUSDT'],
    event_risk: { status: 'EVENT_BLACKOUT', impact: 'CRITICAL', title: 'FOMC <script>z</script>', starts_in_min: 5 },
    target_tab: 'crypto',
    target_url: '/crypto',
  },
]);
assert.ok(boCards.includes('BLACKOUT'), 'Missing EVENT_BLACKOUT badge');
assert.ok(!boCards.includes('<script>z'), 'Unescaped blackout title leaked');

const p8Html = ui._renderResults({
  posture: 'ACTIONABLE',
  scanner_health: { lock_status: 'idle', tg_retry_queue_depth: 2, last_success_age_sec: 120 },
  open_paper_trades: { total_open: 3, pending: 1, active: 1, tp1_open: 1 },
  top_setups: [
    {
      market: 'CRYPTO',
      symbol: 'ETHUSDT',
      direction: 'LONG',
      timeframe: '1h',
      strategy_version: 'sr-v2.0',
      regime: 'TRENDING',
      vwap_context: 'ABOVE_VWAP',
      rel_volume: 1.65,
      entry: 2000,
      sl: 1940,
      tp1: 2120,
      rr: 2.0,
      net_rr: 1.62,
      cost_r: 0.14,
      score: 79,
      data_quality_summary: { quote_age_seconds: 18 },
      data_source: 'Binance Spot',
      freshness: 'LIVE',
      target_tab: 'crypto',
      target_url: '/crypto',
    },
  ],
  blocked_setups: [],
  errors: {},
});
assert.ok(p8Html.includes('sr-v2.0'), 'Missing strategy_version pill');
assert.ok(p8Html.includes('TRENDING'), 'Missing regime pill');
assert.ok(p8Html.includes('ABOVE_VWAP'), 'Missing vwap_context pill');
assert.ok(p8Html.includes('Vol 1.65x'), 'Missing rel_volume pill');
assert.ok(p8Html.includes('Net R:R'), 'Missing net_rr line');
assert.ok(p8Html.includes('0.14R'), 'Missing cost_r line');
assert.ok(p8Html.includes('Ranking score only'), 'Missing honest score tooltip');
assert.ok(p8Html.includes('(18s)'), 'Missing quote_age_seconds fallback');
assert.ok(p8Html.includes('TG retry:'), 'Missing retry queue chip');
assert.ok(p8Html.includes('data-sr-action="load-analytics"'), 'Missing lazy analytics load button');

const anHtml = ui._renderAnalyticsHtml({
  overall: { sample_tier: 'INSUFFICIENT_SAMPLE', trades: 4, win_rate_pct: 50.0, profit_factor: 1.4, expectancy_r_full_net: 0.25 },
  excluded_unreliable_legacy_count: 2,
  top_blockers: [{ reason: 'COST_R_EXCEEDS_MAX', count: 5 }],
});
assert.ok(anHtml.includes('INSUFFICIENT_SAMPLE'), 'Missing sample_tier in analytics summary');
assert.ok(anHtml.includes('COST_R_EXCEEDS_MAX'), 'Missing top blocker');
assert.ok(anHtml.includes('NOT a calibrated win probability'), 'Missing honesty disclaimer');

console.log('ALL session_radar.js security & rendering tests PASSED!');
