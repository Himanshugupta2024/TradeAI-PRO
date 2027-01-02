/* Phase 3 regression tests (Calculator & Dashboard — Items 10, 11, 12, 15). */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const boSrc = fs.readFileSync(path.join(ROOT, 'dashboard/breakout_overlay.js'), 'utf8');
const cryptoHtml = fs.readFileSync(path.join(ROOT, 'dashboard/crypto.html'), 'utf8');
const chartEngineSrc = fs.readFileSync(path.join(ROOT, 'dashboard/chart_engine.js'), 'utf8');
const paperDeskSrc = fs.readFileSync(path.join(ROOT, 'dashboard/paper_desk.js'), 'utf8');

let failed = 0;
function test(name, fn) {
  try {
    fn();
    console.log('PASS:', name);
  } catch (err) {
    failed++;
    console.error('FAIL:', name, '->', err.message);
  }
}

function loadBreakout() {
  const ctx = { window: {}, console, Date, Math, Number, String, Array, Object, Boolean, RegExp, JSON, isNaN, isFinite };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(boSrc, ctx, { filename: 'breakout_overlay.js' });
  return ctx.window.TradeAIBreakout;
}

// Item 10: REF_PLAN must respect opposing resistance (never put ETH TP1 above 1611.15)
test('Item 10a: breakout_overlay REF_PLAN front-runs or blocks opposing resistance', () => {
  const bo = loadBreakout();
  assert.ok(bo && typeof bo.buildTradeBoxLevels === 'function');
  // Build series with clear swing high resistance near 1611.15 and current entry ~1590
  const n = 50;
  const opens = [], highs = [], lows = [], closes = [], vols = [], times = [];
  const t0 = Date.UTC(2027, 0, 1);
  for (let i = 0; i < n; i++) {
    let c = 1575 + (i % 4) * 1.5;
    let h = c + 4, l = c - 4;
    if (i === 20) { h = 1611.15; c = 1605; l = 1598; } // clear resistance pivot at 1611.15
    if (i === n - 2) { c = 1590; h = 1593; l = 1578; } // completed bar entry 1590
    if (i === n - 1) { c = 1590; h = 1592; l = 1588; } // forming bar
    opens.push(c - 1); highs.push(h); lows.push(l); closes.push(c); vols.push(1000); times.push(t0 + i * 3600000);
  }
  const box = bo.buildTradeBoxLevels(
    { o: opens, h: highs, l: lows, c: closes, v: vols, t: times },
    { broken: false, direction: 'LONG' },
    null,
    { symbol: 'ETHUSDT', tf: '1h', market: 'CRYPTO', includeRefLevels: true, returnBlocked: true },
  );
  assert.ok(box, 'REF_PLAN box should be built');
  if (box.status !== 'NO_TRADE') {
    assert.ok(box.tp1 < 1611.15, `REF_PLAN TP1 ${box.tp1} must stay below resistance 1611.15`);
  } else {
    assert.match(String(box.blockReason || ''), /OPPOSING_LEVEL_TOO_CLOSE/);
  }
});

// Item 10b: crypto.html passes sr_supports / sr_resistances to dynamic-sl-tp in both paths and does not push TP1 past front_run_level
test('Item 10b: crypto.html shares chart key levels with dynamic-sl-tp and respects front_run_level', () => {
  assert.match(cryptoHtml, /_collectChartKeyLevels\(/, 'missing _collectChartKeyLevels helper');
  const matches = cryptoHtml.match(/sr_resistances:/g) || [];
  assert.ok(matches.length >= 2, `expected sr_resistances passed in both validateSignalWithServer & autoFillCustomSlTp, found ${matches.length}`);
  assert.match(cryptoHtml, /plan\.front_run_level\s*==\s*null/, 'must not push TP1 past server front_run_level');
  assert.match(cryptoHtml, /bo\.buildTradeBoxLevels\(/, 'local autoFillCustomSlTp fallback must reuse TradeAIBreakout.buildTradeBoxLevels');
});

// Item 11: NO_TRADE, cost_R > 0.20, and STALE_PRICE disable Add Paper Trade and hide Fix TP1
test('Item 11: crypto.html blocks Add Paper Trade and hides Fix TP1 on NO_TRADE / cost_R>0.20 / STALE_PRICE', () => {
  assert.match(cryptoHtml, /_caStaleBlocked/, 'missing _caStaleBlocked flag');
  assert.match(cryptoHtml, /_caNoTradeBlocked/, 'missing _caNoTradeBlocked flag');
  const prevIdx = cryptoHtml.indexOf('const allowPreviewFix =');
  const overIdx = cryptoHtml.indexOf('const overCostLocal =');
  assert.ok(overIdx > 0 && prevIdx > overIdx, 'overCostLocal must be computed BEFORE allowPreviewFix to prevent first-render Fix TP1 flash');
  assert.match(cryptoHtml, /!_caStaleBlocked/, 'Fix TP1 must stay hidden on STALE_PRICE');
  assert.match(cryptoHtml, /!_caNoTradeBlocked/, 'Fix TP1 must stay hidden on NO_TRADE');
});

// Item 12: Default TP1 scale-out is 50% matching backtest
test('Item 12: crypto.html and chart_engine.js default TP1 scale-out to 50%', () => {
  assert.match(cryptoHtml, /<select id="caScale"[\s\S]*?<option value="50" selected>/, 'crypto.html #caScale must default to 50%');
  assert.ok(!/<select id="caScale"[\s\S]*?<option value="0" selected>/.test(cryptoHtml), 'crypto.html #caScale must not default to 0%');
  assert.match(chartEngineSrc, /<select data-ce-in="scale">[\s\S]*?<option value="50" selected>/, 'chart_engine.js scale must default to 50%');
});

// Item 15: On 429/503 show Loading instead of fallback 100000 equity figure
test('Item 15: paper_desk.js never falls back to 100000 equity and shows Loading on 429/503', () => {
  assert.ok(!/total_equity_inr\s*\|\|\s*100000/.test(paperDeskSrc), 'paper_desk.js must not fall back to 100000 equity');
  assert.match(paperDeskSrc, /Loading/, 'paper_desk.js must show Loading when desk equity unavailable on 429/503');
  assert.match(cryptoHtml, /source:\s*'LOADING'/, 'crypto.html _ensureSyncedPaperCapital must record LOADING on 429/503');
});

if (failed > 0) {
  console.error(`\n${failed} test(s) failed.`);
  process.exit(1);
}
console.log('\nAll Phase 3 regression tests passed.');
