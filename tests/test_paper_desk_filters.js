/**
 * Unit tests for Paper Desk market-focus filtering, Radar/Alerts chip, and net return% tooltip.
 * Run with: node tests/test_paper_desk_filters.js
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');

const jsPath = path.join(__dirname, '..', 'dashboard', 'paper_desk.js');
const src = fs.readFileSync(jsPath, 'utf8');

// Extract pure helper semantics from paper_desk.js via VM with minimal DOM stubs
const vm = require('vm');
const els = new Map();
function makeEl(id, tag = 'div', attrs = {}) {
  return {
    id,
    tagName: tag.toUpperCase(),
    textContent: '',
    innerHTML: '',
    style: { display: '' },
    className: '',
    dataset: { ...attrs },
    classList: {
      _s: new Set(),
      toggle(k, force) { force ? this._s.add(k) : this._s.delete(k); },
      add(k) { this._s.add(k); },
      remove(k) { this._s.delete(k); },
      contains(k) { return this._s.has(k); },
    },
    getAttribute(k) {
      if (k === 'data-pd-mkt') return attrs.pdMkt || '';
      return attrs[k] || null;
    },
    addEventListener() {},
    querySelectorAll() { return []; },
  };
}

const mktButtons = ['ALL', 'ALERTS', 'NSE', 'CRYPTO', 'FOREX', 'COMMODITY'].map((m) =>
  makeEl(`btn_${m}`, 'button', { pdMkt: m })
);
['pdCntOpen', 'pdCntAlerts', 'pdCntHistory', 'historyTradeCount', 'positionsBody', 'pdAlertsBody', 'historyBody'].forEach((id) => {
  els.set(id, makeEl(id));
});

const sandbox = {
  window: {},
  addEventListener: () => {},
  removeEventListener: () => {},
  document: {
    readyState: 'loading',
    getElementById: (id) => els.get(id) || null,
    querySelector: () => null,
    querySelectorAll: (sel) => (sel === '.pd-mkt-btn' ? mktButtons : []),
    addEventListener: () => {},
  },
  CSS: { escape: (s) => String(s) },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  WebSocket: undefined,
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval: () => {},
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

// Inject tiny test hook before the closing IIFE so we can verify real internal helpers directly
const patchedSrc = src.replace(
  /window\.PaperDesk\s*=\s*\{/,
  `window.__pdTest = { state, _isMarketEnabled, _matchesMarket, _renderHistory, _renderAlerts, _renderSummary, _syncMarketButtons: typeof _syncMarketButtons === 'function' ? _syncMarketButtons : null };
  window.PaperDesk = {`
);
assert(patchedSrc !== src, 'Failed to attach PaperDesk test hook — check window.PaperDesk export');

vm.runInNewContext(patchedSrc, sandbox, { filename: 'paper_desk.js' });
const t = sandbox.window.__pdTest;
assert(t && typeof t._matchesMarket === 'function', 'PaperDesk internal helpers missing');

// 1. NSE disabled hides NSE trades and NSE alerts even under ALL and ALERTS
t.state.desk = {
  market_focus: { nse_enabled: false, crypto_enabled: true, forex_enabled: true, commodity_enabled: true },
  open_trades: [
    { symbol: 'RELIANCE', market_bucket: 'NSE' },
    { symbol: 'BTCUSDT', market_bucket: 'CRYPTO' },
  ],
  closed_history: [
    {
      symbol: 'HINDALCO',
      market_bucket: 'NSE',
      direction: 'LONG',
      quantity: 2,
      entry_price: 908.6,
      exit_price: 909.35,
      pnl_inr: -3.83,
      net_pnl_pct: -0.21,
      gross_pnl_pct: 0.08,
      return_basis: 'NET',
      exit_reason: 'CLOSED_EOD_SQUAREOFF',
      exit_time: '2026-12-31T10:02:00Z',
    },
    {
      symbol: 'BTCUSDT',
      market_bucket: 'CRYPTO',
      direction: 'LONG',
      quantity: 0.01,
      entry_price: 87000,
      exit_price: 88000,
      pnl_inr: 750.0,
      net_pnl_pct: 0.99,
      gross_pnl_pct: 1.15,
      return_basis: 'NET',
      exit_reason: 'TP1_HIT',
      exit_time: '2026-12-31T11:00:00Z',
    },
  ],
  paper_alerts: {
    active: [{ id: 'a1', symbol: 'GOLD', market_bucket: 'COMMODITY' }],
    closed: [
      {
        id: 'r1',
        symbol: 'GOLD',
        market_bucket: 'COMMODITY',
        direction: 'SHORT',
        entry: 3565.9,
        current_sl: 3552.0,
        points_booked: 13.9,
        status: 'BE_TRAIL_EXIT',
        strategy_variant: 'SESSION_RADAR',
        updated_at: '2026-12-31T08:30:00Z',
      },
      {
        id: 'n1',
        symbol: 'TCS',
        market_bucket: 'NSE',
        direction: 'LONG',
        entry: 4000,
        current_sl: 3980,
        points_booked: 20,
        status: 'TP1_HIT',
        updated_at: '2026-12-31T08:00:00Z',
      },
    ],
  },
  fx: { usd_inr_rate: 85 },
  total_closed_trades: 253,
};

t.state.market = 'ALL';
assert.strictEqual(t._isMarketEnabled('NSE'), false);
assert.strictEqual(t._matchesMarket('NSE', 'TRADE'), false);
assert.strictEqual(t._matchesMarket('CRYPTO', 'TRADE'), true);
t._renderHistory(t.state.desk);
const histAll = els.get('historyBody').innerHTML;
assert(!histAll.includes('HINDALCO'), 'NSE trade leaked while nse_enabled=false');
assert(histAll.includes('BTCUSDT'), 'Crypto trade missing');
assert(histAll.includes('RADAR'), 'SESSION_RADAR pill missing');
assert(histAll.includes('Net: +0.99% | Gross: +1.15%'), 'Net vs Gross tooltip missing');
assert(els.get('historyTradeCount').textContent.includes('NSE hidden'), 'NSE hidden note missing');

// 2. ALERTS chip matches ONLY enabled alerts, excludes trades
t.state.market = 'ALERTS';
assert.strictEqual(t._matchesMarket('CRYPTO', 'TRADE'), false);
assert.strictEqual(t._matchesMarket('COMMODITY', 'ALERT'), true);
assert.strictEqual(t._matchesMarket('NSE', 'ALERT'), false);
t._renderHistory(t.state.desk);
const histAlerts = els.get('historyBody').innerHTML;
assert(histAlerts.includes('GOLD'), 'Commodity radar alert missing under ALERTS chip');
assert(!histAlerts.includes('BTCUSDT'), 'Trade row leaked into ALERTS chip');
assert(!histAlerts.includes('TCS'), 'Disabled NSE alert leaked into ALERTS chip');

console.log('test_paper_desk_filters.js: ALL PASS');
