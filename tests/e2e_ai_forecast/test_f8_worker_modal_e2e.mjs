/**
 * Opaque-Box E2E Suite for Feature F8 (Frontend Modal & Cloudflare Worker Edge Contract)
 * plus JS-Boundary Tier 3 (T3-07, T3-08, T3-09) & Tier 4 (T4-06) tests.
 *
 * Run: node tests/e2e_ai_forecast/test_f8_worker_modal_e2e.mjs
 */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import vm from 'node:vm';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..', '..');

const workerModule = await import(pathToFileURL(path.join(REPO_ROOT, 'src', 'worker.js')).href);
const worker = workerModule.default;
const { getNormalizedCacheKey } = workerModule;

class MockCache {
  constructor() {
    this.store = new Map();
    this.putCalls = [];
  }

  async match(key) {
    const urlStr = typeof key === 'string' ? key : key.url;
    const entry = this.store.get(urlStr);
    return entry ? entry.clone() : null;
  }

  async put(key, response) {
    const urlStr = typeof key === 'string' ? key : key.url;
    this.putCalls.push({
      key: urlStr,
      status: response.status,
      headers: new Headers(response.headers),
      bodyText: await response.clone().text(),
    });
    this.store.set(urlStr, response.clone());
  }

  reset() {
    this.store.clear();
    this.putCalls = [];
  }
}

function extractBraceFunction(source, signaturePrefix) {
  const start = source.indexOf(signaturePrefix);
  assert.ok(start !== -1, `Could not find ${signaturePrefix} in dashboard/app.js`);
  const braceStart = source.indexOf('{', start);
  assert.ok(braceStart !== -1, `Missing opening brace for ${signaturePrefix}`);
  let depth = 0;
  let inSingle = false;
  let inDouble = false;
  let inTemplate = false;
  let escaped = false;
  for (let i = braceStart; i < source.length; i++) {
    const ch = source[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === '\\') {
      escaped = true;
      continue;
    }
    if (inSingle) {
      if (ch === "'") inSingle = false;
      continue;
    }
    if (inDouble) {
      if (ch === '"') inDouble = false;
      continue;
    }
    if (inTemplate) {
      if (ch === '`') inTemplate = false;
      continue;
    }
    if (ch === "'") {
      inSingle = true;
      continue;
    }
    if (ch === '"') {
      inDouble = true;
      continue;
    }
    if (ch === '`') {
      inTemplate = true;
      continue;
    }
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) {
        return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Unclosed function body for ${signaturePrefix}`);
}

function loadModalHarness({ apiBase = 'https://api.example.test', fetchImpl }) {
  const appSource = fs.readFileSync(path.join(REPO_ROOT, 'dashboard', 'app.js'), 'utf8');
  const fnCode = extractBraceFunction(appSource, 'async function openAiPredictionModal(sym)');

  const elements = new Map();
  for (const id of [
    'aiPredictionModalBackdrop',
    'aiPredSym',
    'aiPredName',
    'aiPredDirBadge',
    'aiPredDelayBadge',
    'aiPredContent',
  ]) {
    elements.set(id, { id, style: {}, textContent: '', innerHTML: '' });
  }

  const sandbox = {
    API: apiBase,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Math,
    JSON,
    Date,
    Error,
    _currentFeedStatus: null,
    _isNseMarketOpen: () => false,
    _escHtml: (s) =>
      String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;'),
    _predictionErrorText: (status) => `HTTP ${status} prediction error`,
    fetchWithTimeout: fetchImpl,
    document: {
      getElementById: (id) => elements.get(id) || null,
    },
  };

  vm.createContext(sandbox);
  vm.runInContext(fnCode, sandbox);
  return { sandbox, elements };
}

function makeSampleActiveForecast(overrides = {}) {
  return {
    symbol: 'RELIANCE',
    company_name: 'Reliance Industries Ltd.',
    status: 'PREDICTION_ACTIVE',
    direction: 'UP',
    source: 'ML_SIDECAR',
    model_version: 'v2.1.0-ml-sidecar',
    horizon: '5D Swing',
    horizon_bars: 5,
    horizon_label: '5D Swing',
    confidence_score: 76.4,
    calibrated_trade_win_probability: 74.2,
    brier_score_historical: 0.162,
    validation_metrics: {
      brier_score: 0.162,
      directional_accuracy: 64.5,
      sample_count: 48,
      embargo_bars: 5,
      source: 'walk_forward_oos',
    },
    model_votes: {
      xgboost: { direction: 'UP', confidence: 74.0 },
      lightgbm: { direction: 'UP', confidence: 78.0 },
      logistic: { direction: 'UP', confidence: 66.0 },
    },
    probabilities: { up: 64.5, down: 15.5, sideways: 20.0, bullish: 64.5, bearish: 15.5 },
    price_levels: {
      reference_price: 2500.0,
      lower_range: 2430.0,
      upper_range: 2610.0,
      expected_target: 2590.0,
      target_1: 2590.0,
      target_2: 2640.0,
      stop_loss: 2458.0,
      risk_reward_ratio: 2.14,
      range_width_pct: 7.2,
    },
    market_context: {
      nifty_rs_20d: 3.1,
      vix_level: 14.2,
      vix_regime: 'NORMAL_SWING',
      supertrend_direction: 'BULLISH',
      supertrend_level: 2465.0,
      volume_profile: { poc: 2492.0 },
    },
    indicators: { rsi_14: 61.5, atr_14: 32.5 },
    rationale: 'Bullish bias backed by RS +3.1% vs NIFTY.',
    as_of: '2026-01-30 03:30:00 PM IST',
    feed_source: 'NSE_BHAVCOPY_EOD',
    data_delay_minutes: 0,
    ...overrides,
  };
}

const tests = [];
function addTest(id, tier, fn) {
  tests.push({ id, tier, fn });
}

// ===========================================================================
// Feature F8 — Tier 1 (5 Tests)
// ===========================================================================

addTest('F8-T1-01 Worker routes /api/prediction/{symbol} under HEAVY_ANALYTICS_CACHE_POLICY', 'Tier 1', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;
  let originCalls = 0;

  try {
    globalThis.fetch = async () => {
      originCalls++;
      return new Response(JSON.stringify(makeSampleActiveForecast()), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const waitUntil = [];
    const ctx = { waitUntil: (p) => waitUntil.push(p) };
    const req = new Request('https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE');

    const res1 = await worker.fetch(req, {}, ctx);
    await Promise.all(waitUntil);
    assert.equal(res1.status, 200);
    assert.equal(res1.headers.get('CF-Cache-Status'), 'MISS');
    assert.equal(res1.headers.get('X-Edge-Cache-Tier'), 'heavy-analytics');
    assert.equal(
      res1.headers.get('Cache-Control'),
      'public, max-age=15, s-maxage=60, stale-while-revalidate=180'
    );
    assert.equal(originCalls, 1);

    const res2 = await worker.fetch(req, {}, ctx);
    assert.equal(res2.status, 200);
    assert.equal(res2.headers.get('CF-Cache-Status'), 'HIT');
    assert.equal(originCalls, 1);
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('F8-T1-02 Worker SWR window (90s) and NSE 15:30 IST session boundary invalidation', 'Tier 1', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;
  let originCalls = 0;

  try {
    globalThis.fetch = async () => {
      originCalls++;
      return new Response(JSON.stringify(makeSampleActiveForecast({ call_seq: originCalls })), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const url = 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/INFY';
    // Seed cache entry 90s ago during same afternoon session (17:00 IST -> 11:30 UTC)
    const nowMs = Date.now();
    await mockCache.put(
      url,
      new Response(JSON.stringify(makeSampleActiveForecast({ stale_marker: true })), {
        status: 200,
        headers: {
          'Content-Type': 'application/json',
          'X-SWR-Cached-At': String(nowMs - 90_000),
          'Cache-Control': 'public, max-age=900, s-maxage=900',
        },
      })
    );

    const waitUntil = [];
    const resStale = await worker.fetch(new Request(url), {}, { waitUntil: (p) => waitUntil.push(p) });
    assert.equal(resStale.headers.get('CF-Cache-Status'), 'STALE');
    await Promise.all(waitUntil);
    assert.equal(originCalls, 1, 'SWR must trigger 1 background revalidation');

    // Now test crossing 15:30 IST boundary: 15:25 IST -> 15:35 IST on same day
    // Using mocked Date.now at 10:05 UTC (15:35 IST) with cachedAt at 09:55 UTC (15:25 IST)
    const origNow = Date.now;
    try {
      const fakeNow = Date.UTC(2026, 0, 30, 10, 5, 0); // 15:35 IST
      const preClose = Date.UTC(2026, 0, 30, 9, 55, 0); // 15:25 IST
      Date.now = () => fakeNow;
      await mockCache.put(
        url,
        new Response(JSON.stringify(makeSampleActiveForecast({ pre_close: true })), {
          status: 200,
          headers: {
            'Content-Type': 'application/json',
            'X-SWR-Cached-At': String(preClose),
            'Cache-Control': 'public, max-age=900, s-maxage=900',
          },
        })
      );
      const resBoundary = await worker.fetch(new Request(url), {}, { waitUntil: () => {} });
      assert.equal(resBoundary.headers.get('CF-Cache-Status'), 'MISS');
      assert.equal(originCalls, 2);
    } finally {
      Date.now = origNow;
    }
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('F8-T1-03 openAiPredictionModal uses ${API} prefix and renders real provenance metadata', 'Tier 1', async () => {
  const fetchedUrls = [];
  const payload = makeSampleActiveForecast();
  const { sandbox, elements } = loadModalHarness({
    apiBase: 'https://api.example.test',
    fetchImpl: async (url) => {
      fetchedUrls.push(url);
      return { ok: true, status: 200, text: async () => JSON.stringify(payload) };
    },
  });

  await sandbox.openAiPredictionModal('RELIANCE.NS');
  assert.equal(fetchedUrls.length, 1);
  assert.equal(fetchedUrls[0], 'https://api.example.test/api/prediction/RELIANCE');
  assert.equal(elements.get('aiPredSym').textContent, 'RELIANCE');
  assert.equal(elements.get('aiPredDirBadge').textContent, 'UP');

  const html = elements.get('aiPredContent').innerHTML;
  assert.ok(html.includes('ML_SIDECAR'), 'Modal must render real forecast source (ML_SIDECAR)');
  assert.ok(html.includes('v2.1.0-ml-sidecar'), 'Modal must render real model_version');
  assert.ok(html.includes('5D Swing'), 'Modal must render horizon_label');
  assert.ok(html.includes('0.162'), 'Modal must render real brier_score_historical');
  assert.ok(html.includes('64.5'), 'Modal must render directional_accuracy');
  assert.ok(html.includes('48'), 'Modal must render sample_count');
  assert.ok(/xgboost/i.test(html) && /lightgbm/i.test(html), 'Modal must render model_votes breakdown');
});

addTest('F8-T1-04 openAiPredictionModal renders -- for null Brier/accuracy (never 0.184)', 'Tier 1', async () => {
  const payload = makeSampleActiveForecast({
    brier_score_historical: null,
    validation_metrics: {
      brier_score: null,
      directional_accuracy: null,
      sample_count: 0,
      embargo_bars: 5,
      source: 'unavailable',
    },
  });
  const { sandbox, elements } = loadModalHarness({
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => JSON.stringify(payload) }),
  });

  await sandbox.openAiPredictionModal('RELIANCE');
  const html = elements.get('aiPredContent').innerHTML;
  assert.ok(!html.includes('0.184'), 'Modal must NEVER display hardcoded 0.184 magic Brier');
  assert.ok(html.includes('--'), 'Modal must render -- placeholder for null Brier/accuracy');
});

addTest('F8-T1-05 Obsidian Quant Terminal tokens.css & --font-num compliance', 'Tier 1', async () => {
  const tokens = fs.readFileSync(path.join(REPO_ROOT, 'dashboard', 'tokens.css'), 'utf8');
  const html = fs.readFileSync(path.join(REPO_ROOT, 'dashboard', 'index.html'), 'utf8');
  const appSource = fs.readFileSync(path.join(REPO_ROOT, 'dashboard', 'app.js'), 'utf8');
  const modalCode = extractBraceFunction(appSource, 'async function openAiPredictionModal(sym)');

  for (const requiredToken of [
    '--canvas: #080a0f',
    '--font-num:',
    '--bull: #10b981',
    '--bear: #f43f5e',
    '--warn: #f59e0b',
    '--accent-brand: #22d3ee',
    '[data-theme="light"]',
  ]) {
    assert.ok(tokens.includes(requiredToken), `Missing token ${requiredToken} in tokens.css`);
  }
  assert.ok(html.includes('id="aiPredictionModal"'), 'index.html must contain #aiPredictionModal');
  assert.ok(
    modalCode.includes('var(--font-num)') || modalCode.includes('var(--font-mono)'),
    'Modal numeric readouts must use --font-num / --font-mono'
  );
});

// ===========================================================================
// Feature F8 — Tier 2 (5 Tests)
// ===========================================================================

addTest('F8-T2-01 Worker ?force=true bypasses fresh edge cache and hits origin on every call', 'Tier 2', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;
  let originCalls = 0;

  try {
    const baseUrl = 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE';
    await mockCache.put(
      baseUrl,
      new Response(JSON.stringify(makeSampleActiveForecast({ cached_stale: true })), {
        status: 200,
        headers: {
          'Content-Type': 'application/json',
          'X-SWR-Cached-At': String(Date.now()),
          'Cache-Control': 'public, max-age=900, s-maxage=900',
        },
      })
    );

    globalThis.fetch = async (req) => {
      originCalls++;
      return new Response(
        JSON.stringify(makeSampleActiveForecast({ cached_stale: false, call_seq: originCalls, fresh_url: req.url })),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    };

    const waitUntil = [];
    const ctx = { waitUntil: (p) => waitUntil.push(p) };

    const res1 = await worker.fetch(new Request(`${baseUrl}?force=true`), {}, ctx);
    await Promise.all(waitUntil);
    assert.equal(res1.status, 200);
    assert.equal(originCalls, 1, 'First ?force=true must bypass edge cache read and call origin');
    assert.equal(res1.headers.get('CF-Cache-Status'), 'BYPASS');

    // Second ?force=true within TTL must STILL bypass edge cache and hit origin (never HIT)
    const res2 = await worker.fetch(new Request(`${baseUrl}?force=true`), {}, ctx);
    await Promise.all(waitUntil);
    assert.equal(res2.status, 200);
    assert.equal(originCalls, 2, 'Repeated ?force=true must bypass edge cache and call origin again');
    assert.equal(res2.headers.get('CF-Cache-Status'), 'BYPASS');
    const body2 = await res2.json();
    assert.equal(body2.call_seq, 2);
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('F8-T2-02 Worker enforces no-store and never caches degraded/insufficient /api/prediction/*', 'Tier 2', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;

  try {
    // Case A: Origin returns 200 with degraded / INSUFFICIENT_DATA payload
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          symbol: 'NEWIPO',
          status: 'INSUFFICIENT_DATA',
          degraded: true,
          available_bars: 24,
          required_bars: 60,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } }
      );

    const resDegraded = await worker.fetch(
      new Request('https://tradeai-pro.tradingpro.workers.dev/api/prediction/NEWIPO'),
      {},
      { waitUntil: (p) => p }
    );
    assert.equal(resDegraded.status, 200);
    const cc1 = (resDegraded.headers.get('Cache-Control') || '').toLowerCase();
    assert.ok(cc1.includes('no-store'), `Expected no-store on degraded/IPO 200, got: ${cc1}`);
    assert.equal(mockCache.putCalls.length, 0, 'Degraded/INSUFFICIENT_DATA must never be cached');

    // Case B: Origin returns 503 with empty cache
    globalThis.fetch = async () => new Response(JSON.stringify({ error: 'down' }), { status: 503 });
    const res503 = await worker.fetch(
      new Request('https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE'),
      {},
      { waitUntil: () => {} }
    );
    const cc2 = (res503.headers.get('Cache-Control') || '').toLowerCase();
    assert.ok(cc2.includes('no-store'), `Expected no-store on 503 fallback, got: ${cc2}`);
    assert.equal(mockCache.putCalls.length, 0);
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('F8-T2-03 Worker strips cf-*/x-forwarded-* headers and normalizes cache key query params', 'Tier 2', async () => {
  const norm = getNormalizedCacheKey(
    'https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE?_ts=999&_=1&t=2&cb=3&timestamp=4'
  );
  assert.equal(norm, 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE');

  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;
  let capturedHeaders = null;

  try {
    globalThis.fetch = async (req) => {
      capturedHeaders = req.headers;
      return new Response(JSON.stringify(makeSampleActiveForecast()), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const req = new Request('https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE?_ts=123', {
      headers: {
        'CF-Connecting-IP': '1.2.3.4',
        'X-Forwarded-For': '1.2.3.4',
        'X-Custom-Client': 'keep-me',
      },
    });
    await worker.fetch(req, {}, { waitUntil: () => {} });
    assert.equal(capturedHeaders.get('cf-connecting-ip'), null);
    assert.equal(capturedHeaders.get('x-forwarded-for'), null);
    assert.equal(capturedHeaders.get('x-custom-client'), 'keep-me');
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('F8-T2-04 openAiPredictionModal renders INSUFFICIENT_DATA IPO state cleanly without NaN', 'Tier 2', async () => {
  const ipoPayload = {
    symbol: 'NEWIPO',
    company_name: 'New IPO Ltd.',
    status: 'INSUFFICIENT_DATA',
    available_bars: 24,
    required_bars: 60,
    bars_remaining: 36,
    first_trading_date: '2025-12-15',
    listing_range: { listing_open: 410.0, high: 465.5, low: 398.0, current: 442.25 },
  };
  const { sandbox, elements } = loadModalHarness({
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => JSON.stringify(ipoPayload) }),
  });

  await sandbox.openAiPredictionModal('NEWIPO');
  const html = elements.get('aiPredContent').innerHTML;
  assert.ok(html.includes('24 / 60 Sessions (40%)'));
  assert.ok(html.includes('36 more sessions'));
  assert.ok(!html.includes('NaN') && !html.includes('undefined'));
});

addTest('F8-T2-05 openAiPredictionModal handles HTTP 429/503 and malformed JSON gracefully', 'Tier 2', async () => {
  for (const mockResp of [
    { ok: false, status: 429, text: async () => '' },
    { ok: false, status: 503, text: async () => '' },
    { ok: true, status: 200, text: async () => '{broken-json' },
  ]) {
    const { sandbox, elements } = loadModalHarness({
      fetchImpl: async () => mockResp,
    });
    await sandbox.openAiPredictionModal('RELIANCE');
    const html = elements.get('aiPredContent').innerHTML;
    assert.ok(html.includes('Retry Prediction'));
    assert.ok(html.includes("openAiPredictionModal('RELIANCE')"));
  }
});

// ===========================================================================
// Tier 3 (JS-Boundary Pairwise: T3-07, T3-08, T3-09) & Tier 4 (T4-06)
// ===========================================================================

addTest('T3-07 (F7 x F8) ?force=true bypasses Worker edge cache AND forwards force=true to origin', 'Tier 3', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;
  const originUrls = [];

  try {
    globalThis.fetch = async (req) => {
      originUrls.push(req.url);
      return new Response(JSON.stringify(makeSampleActiveForecast({ ts: originUrls.length })), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const waitUntil = [];
    const ctx = { waitUntil: (p) => waitUntil.push(p) };
    const base = 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE';

    await worker.fetch(new Request(base), {}, ctx);
    await Promise.all(waitUntil);
    assert.equal(originUrls.length, 1);

    const resForce = await worker.fetch(new Request(`${base}?force=true`), {}, ctx);
    assert.equal(resForce.status, 200);
    assert.equal(originUrls.length, 2);
    assert.ok(originUrls[1].includes('force=true'), `Origin must receive force=true, got ${originUrls[1]}`);
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('T3-08 (F4 x F8) INSUFFICIENT_DATA through Worker (no-store) -> Modal IPO guardrail', 'Tier 3', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;

  try {
    const ipoPayload = {
      symbol: 'YOUNG28',
      company_name: 'Young IPO Corp',
      status: 'INSUFFICIENT_DATA',
      available_bars: 28,
      required_bars: 60,
      bars_remaining: 32,
      listing_range: { listing_open: 100.0, high: 120.0, low: 95.0, current: 112.0 },
    };
    globalThis.fetch = async () =>
      new Response(JSON.stringify(ipoPayload), {
        status: 200,
        headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
      });

    const edgeRes = await worker.fetch(
      new Request('https://tradeai-pro.tradingpro.workers.dev/api/prediction/YOUNG28'),
      {},
      { waitUntil: () => {} }
    );
    assert.ok((edgeRes.headers.get('Cache-Control') || '').includes('no-store'));
    assert.equal(mockCache.putCalls.length, 0);

    const bodyText = await edgeRes.text();
    const { sandbox, elements } = loadModalHarness({
      fetchImpl: async () => ({ ok: true, status: 200, text: async () => bodyText }),
    });
    await sandbox.openAiPredictionModal('YOUNG28');
    assert.ok(elements.get('aiPredContent').innerHTML.includes('28 / 60 Sessions (47%)'));
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

addTest('T3-09 (F3 x F8) Horizon & R:R >= 1.5 metadata rendered accurately in Modal', 'Tier 3', async () => {
  const payload = makeSampleActiveForecast({
    horizon_label: '5D Swing',
    horizon: '5D Swing',
    price_levels: {
      reference_price: 1000.0,
      lower_range: 960.0,
      upper_range: 1065.0,
      expected_target: 1043.0,
      target_1: 1043.0,
      target_2: 1080.0,
      stop_loss: 980.0,
      risk_reward_ratio: 2.15,
      range_width_pct: 10.5,
    },
  });
  const { sandbox, elements } = loadModalHarness({
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => JSON.stringify(payload) }),
  });

  await sandbox.openAiPredictionModal('RELIANCE');
  const html = elements.get('aiPredContent').innerHTML;
  assert.ok(html.includes('2.15R'));
  assert.ok(html.includes('5D Swing'));
  assert.ok(html.includes('1043.00') && html.includes('980.00'));
});

addTest('T4-06 Edge 502 HTML gateway resilience: warm stale fallback vs cold JSON retry in Modal', 'Tier 4', async () => {
  const mockCache = new MockCache();
  globalThis.caches = { default: mockCache };
  const origFetch = globalThis.fetch;

  try {
    const warmUrl = 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/RELIANCE';
    await mockCache.put(
      warmUrl,
      new Response(JSON.stringify(makeSampleActiveForecast()), {
        status: 200,
        headers: {
          'Content-Type': 'application/json',
          'X-SWR-Cached-At': String(Date.now() - 120_000),
          'Cache-Control': 'public, max-age=900, s-maxage=900',
        },
      })
    );

    // Origin returns 502 HTML gateway page
    globalThis.fetch = async () =>
      new Response('<html><body>502 Bad Gateway</body></html>', {
        status: 502,
        headers: { 'Content-Type': 'text/html' },
      });

    // Warm path: serves cached JSON (STALE or STALE-FALLBACK-503)
    const warmRes = await worker.fetch(new Request(warmUrl), {}, { waitUntil: () => {} });
    assert.equal(warmRes.status, 200);
    const warmData = await warmRes.json();
    assert.equal(warmData.status, 'PREDICTION_ACTIVE');

    // Cold path: returns JSON 502 with no-store (never raw HTML) and Modal renders retry UI
    const coldUrl = 'https://tradeai-pro.tradingpro.workers.dev/api/prediction/COLD502';
    const coldRes = await worker.fetch(new Request(coldUrl), {}, { waitUntil: () => {} });
    assert.equal(coldRes.status, 502);
    assert.ok((coldRes.headers.get('Content-Type') || '').includes('application/json'));
    assert.ok((coldRes.headers.get('Cache-Control') || '').toLowerCase().includes('no-store'));

    const coldText = await coldRes.text();
    const { sandbox, elements } = loadModalHarness({
      fetchImpl: async () => ({ ok: false, status: 502, text: async () => coldText }),
    });
    await sandbox.openAiPredictionModal('COLD502');
    assert.ok(elements.get('aiPredContent').innerHTML.includes('Retry Prediction'));
  } finally {
    globalThis.fetch = origFetch;
    delete globalThis.caches;
  }
});

// ===========================================================================
// Runner
// ===========================================================================

let passed = 0;
let failed = 0;
for (const t of tests) {
  try {
    await t.fn();
    passed++;
    console.log(`PASS [${t.tier}] ${t.id}`);
  } catch (err) {
    failed++;
    console.error(`FAIL [${t.tier}] ${t.id}: ${err && err.stack ? err.stack : err}`);
  }
}

console.log(`\nSUMMARY: total=${tests.length} passed=${passed} failed=${failed}`);
if (failed > 0) {
  process.exitCode = 1;
}
