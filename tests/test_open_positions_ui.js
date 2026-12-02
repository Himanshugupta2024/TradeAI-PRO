/**
 * Regression suite for Overview & Portfolio Open Paper Positions rendering/sync
 * in dashboard/app.js:
 * 1. loadOverviewFast() immediately renders non-empty data.positions and clears stale positions on [].
 * 2. refreshPaperPositions() bypasses GET coalesce cache (isManual: true), resets portfolio tab cache,
 *    reconciles _lastStatsData.open_trades (prevents sticky 1 -> 0 counts), and refreshes active portfolio tab.
 * 3. loadAllData() reconciles edge-cached /api/stats with fresh /api/paper/open before calling updateStatsStrip.
 */

import assert from 'node:assert';
import fs from 'node:fs';
import vm from 'node:vm';

const appSource = fs.readFileSync('dashboard/app.js', 'utf8');

function extractFunction(name) {
  const asyncIdx = appSource.indexOf(`async function ${name}(`);
  const syncIdx = appSource.indexOf(`function ${name}(`);
  const start = asyncIdx >= 0 ? asyncIdx : syncIdx;
  assert(start >= 0, `Could not find ${name} in dashboard/app.js`);

  // Advance past parameter list (which may contain destructuring `{ ... }`) before counting body braces.
  const parenOpen = appSource.indexOf('(', start);
  let pDepth = 0;
  let j = parenOpen;
  for (; j < appSource.length; j++) {
    if (appSource[j] === '(') pDepth++;
    else if (appSource[j] === ')') {
      pDepth--;
      if (pDepth === 0) break;
    }
  }
  let i = appSource.indexOf('{', j);
  let depth = 0;
  let inSingle = false;
  let inDouble = false;
  let inTemplate = false;
  let escaped = false;

  for (; i < appSource.length; i++) {
    const ch = appSource[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === '\\') {
      escaped = true;
      continue;
    }
    if (!inDouble && !inTemplate && ch === "'") {
      inSingle = !inSingle;
      continue;
    }
    if (!inSingle && !inTemplate && ch === '"') {
      inDouble = !inDouble;
      continue;
    }
    if (!inSingle && !inDouble && ch === '`') {
      inTemplate = !inTemplate;
      continue;
    }
    if (inSingle || inDouble || inTemplate) continue;
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) {
        return appSource.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Unclosed function body for ${name}`);
}

function makeFakeElement() {
  return {
    textContent: '',
    innerHTML: '',
    title: '',
    className: '',
    style: {},
    setAttribute() {},
    getAttribute() { return null; },
  };
}

function createSandbox({ fetchHandler }) {
  const elements = new Map([
    ['overviewActiveTradesCard', makeFakeElement()],
    ['overviewOpenCountBadge', makeFakeElement()],
    ['overviewOpenTradesList', makeFakeElement()],
    ['statCapital', makeFakeElement()],
    ['statCapitalSeed', makeFakeElement()],
    ['statUnrealizedPnl', makeFakeElement()],
    ['statPnl', makeFakeElement()],
    ['statWinRate', makeFakeElement()],
    ['statWinRateSub', makeFakeElement()],
    ['statTrades', makeFakeElement()],
    ['statTradesSubDetail', makeFakeElement()],
    ['statsHint', makeFakeElement()],
    ['statRegime', makeFakeElement()],
  ]);

  let portfolioReloadCount = 0;
  const fetchCalls = [];

  const sandbox = {
    API: '',
    _lastOpenTrades: [],
    _lastStatsData: null,
    _unpricedPositions: 0,
    _tabLastFetched: { portfolio: 999999999 },
    currentTab: 'overview',
    marketDataCache: {},
    Number,
    Array,
    String,
    Boolean,
    Promise,
    Math,
    isNaN,
    console,
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, makeFakeElement());
        return elements.get(id);
      },
      querySelectorAll() { return []; },
    },
    _fmtMoney(v) { return `₹${Number(v || 0).toFixed(0)}`; },
    _fmtSignedMoney(v) {
      const n = Number(v || 0);
      return `${n >= 0 ? '+' : '-'}₹${Math.abs(n).toFixed(0)}`;
    },
    _symCurr() { return '₹'; },
    _applyUnpricedMtm() {},
    _getTradeHorizonMeta() {
      return { short: '5-8 Days (Swing)', barrierShort: 'Max 10 Bars', rule: 'Triple barrier' };
    },
    formatTradeStatsSummary(s) {
      const closed = Number(s?.total_trades || 0);
      return {
        winRateDisplay: '50%',
        subText: `${closed} closed trades`,
        titleText: '',
        closedSubDetail: `${closed} closed`,
      };
    },
    loadPortfolio() {
      portfolioReloadCount += 1;
    },
    async fetchWithTimeout(url, opts) {
      fetchCalls.push({ url, opts: opts || {} });
      return fetchHandler(url, opts || {});
    },
    async parseJsonResponse(res) {
      return res._json;
    },
  };
  sandbox.window = sandbox;

  vm.createContext(sandbox);
  const code = [
    extractFunction('renderOverviewActiveTrades'),
    extractFunction('updateStatsStrip'),
    extractFunction('loadOverviewFast'),
    extractFunction('refreshPaperPositions'),
  ].join('\n\n');
  vm.runInContext(code, sandbox);

  return {
    sandbox,
    elements,
    fetchCalls,
    getPortfolioReloadCount: () => portfolioReloadCount,
  };
}

async function runTests() {
  // 1. loadOverviewFast renders open positions immediately and clears stale ones when []
  {
    let overviewPositions = [
      {
        id: 101,
        symbol: 'RELIANCE',
        direction: 'LONG',
        entry_price: 2900,
        stop_loss: 2850,
        target: 3000,
        quantity: 10,
        current_price: 2925,
        unrealized_pnl: 250,
      },
    ];
    const { sandbox, elements } = createSandbox({
      fetchHandler: async () => ({
        ok: true,
        _json: {
          status: 'ok',
          capital: 100250,
          initial_capital: 100000,
          unrealized_pnl: 250,
          total_pnl: 0,
          positions: overviewPositions,
          portfolio_summary: {
            open_positions_count: overviewPositions.length,
            total_trades: 0,
          },
        },
      }),
    });

    await sandbox.loadOverviewFast();
    assert.strictEqual(sandbox._lastOpenTrades.length, 1);
    assert.strictEqual(elements.get('overviewActiveTradesCard').style.display, 'block');
    assert(elements.get('overviewOpenTradesList').innerHTML.includes('RELIANCE'));
    assert.strictEqual(elements.get('statTrades').textContent, '1');

    // Now positions close -> empty list returned from overview
    overviewPositions = [];
    await sandbox.loadOverviewFast();
    assert.strictEqual(sandbox._lastOpenTrades.length, 0);
    assert.strictEqual(elements.get('overviewActiveTradesCard').style.display, 'none');
    assert.strictEqual(elements.get('statTrades').textContent, '0');
    console.log('✓ Test 1: loadOverviewFast renders positions immediately and clears stale state on []');
  }

  // 2. refreshPaperPositions uses isManual:true, invalidates portfolio cache, reconciles sticky stats 1->0
  {
    let currentOpen = [
      {
        id: 102,
        symbol: 'INFY',
        direction: 'LONG',
        entry_price: 1800,
        stop_loss: 1760,
        target: 1880,
        quantity: 5,
        current_price: 1810,
        unrealized_pnl: 50,
      },
    ];
    const { sandbox, elements, fetchCalls, getPortfolioReloadCount } = createSandbox({
      fetchHandler: async () => ({
        ok: true,
        _json: {
          open_trades: currentOpen,
          summary: {
            unrealized_pnl: currentOpen.length ? 50 : 0,
            total_equity: currentOpen.length ? 100050 : 100000,
            cash_capital: 100000,
            unpriced_quotes_count: 0,
          },
        },
      }),
    });
    sandbox._lastStatsData = { open_trades: 1, total_trades: 4, total_pnl: 100, initial_capital: 100000 };
    sandbox.currentTab = 'portfolio';

    await sandbox.refreshPaperPositions();
    assert.strictEqual(fetchCalls[0].opts.isManual, true);
    assert.strictEqual(sandbox._tabLastFetched.portfolio, 0);
    assert.strictEqual(getPortfolioReloadCount(), 1);
    assert.strictEqual(elements.get('overviewActiveTradesCard').style.display, 'block');

    // Close the position -> stale _lastStatsData should reconcile down to 0 instead of Math.max(1, 0)
    currentOpen = [];
    await sandbox.refreshPaperPositions();
    assert.strictEqual(sandbox._lastStatsData.open_trades, 0);
    assert.strictEqual(elements.get('statTrades').textContent, '0');
    assert.strictEqual(elements.get('overviewActiveTradesCard').style.display, 'none');
    console.log('✓ Test 2: refreshPaperPositions bypasses coalesce cache, updates portfolio, and resets 1->0');
  }

  // 3. loadAllData source code ensures openTradesResult resolves before updateStatsStrip and reconciles _lastStatsData
  {
    const loadAllSrc = extractFunction('loadAllData');
    const openIdx = loadAllSrc.indexOf('let _freshOpenVal = null;');
    const stripIdx = loadAllSrc.indexOf('updateStatsStrip(_lastStatsData);');
    assert(openIdx > 0 && stripIdx > openIdx, 'loadAllData must process openTradesResult before updateStatsStrip');
    assert(
      loadAllSrc.includes('open_trades: freshOpen.length'),
      'loadAllData must reconcile _lastStatsData.open_trades from /api/paper/open'
    );
    console.log('✓ Test 3: loadAllData reconciles edge-cached /api/stats against /api/paper/open before rendering strip');
  }

  console.log('\nALL OPEN POSITIONS UI TESTS PASSED!');
}

runTests().catch((err) => {
  console.error('❌ OPEN POSITIONS UI TEST FAILED:', err);
  process.exit(1);
});
