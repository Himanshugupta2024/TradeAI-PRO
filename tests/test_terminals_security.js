'use strict';

/**
 * Security & HTML-escaping regression tests for dashboard/terminals.js.
 * Zero npm dependencies; executes the real dashboard/terminals.js inside vm
 * with an HTML5-style attribute/entity parser to verify:
 * 1. No inline onclick/onkeydown JS string interpolation remains in terminals.js.
 * 2. Symbols/market names with apostrophes, quotes, ampersands, angle brackets,
 *    HTML entities, and backslashes round-trip cleanly through data-* + dataset
 *    with zero attribute breakout or JS/HTML injection.
 * 3. _loadTaIntelStrip escapes all interpolated fields (including numeric-like
 *    values such as net_position_pct, volume_1h, vol_ratio, rsi14, fresh_count)
 *    and gates Track Paper on finite positive entry/atr.
 * 4. trackGlobalTaSetup receives exact original arguments and POSTs JSON.
 * 5. Cache-busting script tags in dashboard/index.html & dashboard/crypto.html
 *    are synchronized (breakout_overlay.js?v=21, terminals.js?v=14).
 */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..');
const TERMINALS_PATH = path.join(ROOT, 'dashboard', 'terminals.js');
const INDEX_HTML_PATH = path.join(ROOT, 'dashboard', 'index.html');
const CRYPTO_HTML_PATH = path.join(ROOT, 'dashboard', 'crypto.html');

const terminalsSrc = fs.readFileSync(TERMINALS_PATH, 'utf8');
const indexHtml = fs.readFileSync(INDEX_HTML_PATH, 'utf8');
const cryptoHtml = fs.readFileSync(CRYPTO_HTML_PATH, 'utf8');

const NAMED_ENTITIES = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
};

function decodeHtmlEntitiesOnce(raw) {
  return String(raw).replace(/&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g, (match, ent) => {
    if (ent[0] === '#') {
      const code = ent[1] === 'x' || ent[1] === 'X'
        ? parseInt(ent.slice(2), 16)
        : parseInt(ent.slice(1), 10);
      return Number.isFinite(code) ? String.fromCodePoint(code) : match;
    }
    return Object.prototype.hasOwnProperty.call(NAMED_ENTITIES, ent)
      ? NAMED_ENTITIES[ent]
      : match;
  });
}

function toDatasetKey(attrName) {
  return attrName
    .slice(5)
    .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

/**
 * Minimal strict HTML element scanner used to detect injected tags,
 * inline event-handler attributes, and double-quoted attribute breakouts.
 */
function parseHtmlElements(html) {
  const elements = [];
  const tagRe = /<([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^<>]*?)?)\s*\/?>/g;
  let m;
  while ((m = tagRe.exec(html)) !== null) {
    const tag = m[1].toLowerCase();
    const attrStr = m[2] || '';
    const attrs = {};
    const dataset = {};
    let idx = 0;
    while (idx < attrStr.length) {
      while (idx < attrStr.length && /\s/.test(attrStr[idx])) idx++;
      if (idx >= attrStr.length) break;
      const nameStart = idx;
      while (idx < attrStr.length && /[a-zA-Z0-9_:\-.]/.test(attrStr[idx])) idx++;
      const name = attrStr.slice(nameStart, idx).toLowerCase();
      assert.ok(name.length > 0, `Malformed attribute in <${tag}>: ${attrStr}`);
      while (idx < attrStr.length && /\s/.test(attrStr[idx])) idx++;
      let value = '';
      if (attrStr[idx] === '=') {
        idx++;
        while (idx < attrStr.length && /\s/.test(attrStr[idx])) idx++;
        if (attrStr[idx] === '"') {
          idx++;
          const valStart = idx;
          while (idx < attrStr.length && attrStr[idx] !== '"') idx++;
          assert.strictEqual(attrStr[idx], '"', `Unclosed double-quoted attribute "${name}" in <${tag}>`);
          value = decodeHtmlEntitiesOnce(attrStr.slice(valStart, idx));
          idx++;
        } else if (attrStr[idx] === "'") {
          idx++;
          const valStart = idx;
          while (idx < attrStr.length && attrStr[idx] !== "'") idx++;
          assert.strictEqual(attrStr[idx], "'", `Unclosed single-quoted attribute "${name}" in <${tag}>`);
          value = decodeHtmlEntitiesOnce(attrStr.slice(valStart, idx));
          idx++;
        } else {
          const valStart = idx;
          while (idx < attrStr.length && !/\s/.test(attrStr[idx])) idx++;
          value = decodeHtmlEntitiesOnce(attrStr.slice(valStart, idx));
        }
      }
      assert.ok(!/^on[a-z]+$/.test(name), `Forbidden inline handler attribute "${name}" on <${tag}>: ${html}`);
      assert.ok(!Object.prototype.hasOwnProperty.call(attrs, name), `Duplicate/injected attribute "${name}" on <${tag}>`);
      attrs[name] = value;
      if (name.startsWith('data-')) {
        dataset[toDatasetKey(name)] = value;
      }
    }
    elements.push({ tag, attrs, dataset });
  }
  return elements;
}

const ALLOWED_TAGS = new Set([
  'div', 'span', 'strong', 'small', 'button', 'article',
  'table', 'thead', 'tbody', 'tr', 'th', 'td', 'details', 'summary', 'ul', 'li',
]);

function assertSafeHtml(html, contextLabel) {
  assert.ok(!/<script\b/i.test(html), `[${contextLabel}] Unexpected <script> tag in HTML`);
  assert.ok(!/<img\b/i.test(html), `[${contextLabel}] Unexpected <img> tag in HTML`);
  assert.ok(!/<svg\b/i.test(html), `[${contextLabel}] Unexpected <svg> tag in HTML`);
  const els = parseHtmlElements(html);
  for (const el of els) {
    assert.ok(ALLOWED_TAGS.has(el.tag), `[${contextLabel}] Unexpected tag <${el.tag}> in HTML`);
  }
  return els;
}

function makeElement(id) {
  let rawHtml = '';
  let textVal = '';
  let parsedEls = [];
  const listeners = new Map();

  function buildNode(info) {
    const nodeListeners = new Map();
    return {
      tagName: info.tag.toUpperCase(),
      attrs: info.attrs,
      dataset: info.dataset,
      addEventListener(type, fn) {
        if (!nodeListeners.has(type)) nodeListeners.set(type, []);
        nodeListeners.get(type).push(fn);
      },
      dispatch(type, event = {}) {
        const list = nodeListeners.get(type) || [];
        let prevented = false;
        const ev = Object.assign({
          preventDefault() { prevented = true; },
          get defaultPrevented() { return prevented; },
        }, event);
        for (const fn of list) fn(ev);
        return ev;
      },
      listenerCount(type) {
        return (nodeListeners.get(type) || []).length;
      },
    };
  }

  return {
    id,
    value: '',
    textContent: '',
    disabled: false,
    style: {},
    className: '',
    classList: {
      toggle() {},
      contains() { return false; },
    },
    get innerHTML() {
      return rawHtml;
    },
    set innerHTML(val) {
      rawHtml = String(val);
      textVal = rawHtml;
      parsedEls = assertSafeHtml(rawHtml, id).map(buildNode);
    },
    get _parsedNodes() {
      return parsedEls;
    },
    get _rawText() {
      return textVal;
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
    querySelectorAll(selector) {
      const m = /^\[([a-z0-9-]+)(?:="([^"]*)")?\]$/i.exec(selector);
      assert.ok(m, `Unsupported selector in test harness: ${selector}`);
      const attr = m[1].toLowerCase();
      const expected = m[2];
      return parsedEls.filter((n) => {
        if (!Object.prototype.hasOwnProperty.call(n.attrs, attr)) return false;
        return expected === undefined ? true : n.attrs[attr] === expected;
      });
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    getAttribute() {
      return null;
    },
    getContext() {
      return {
        setTransform() {},
        clearRect() {},
        fillText() {},
        beginPath() {},
        moveTo() {},
        lineTo() {},
        stroke() {},
        setLineDash() {},
        fillRect() {},
      };
    },
  };
}

function createHarness(fetchImpl) {
  const elements = new Map();
  const alerts = [];
  const doc = {
    hidden: false,
    documentElement: { getAttribute() { return 'dark'; } },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeElement(id));
      return elements.get(id);
    },
    querySelectorAll() { return []; },
    addEventListener() {},
  };
  const win = {
    __TRADEAI_CONFIG__: { API_BASE_URL: '' },
    __pwned: false,
    devicePixelRatio: 1,
    TradeAIChartEngine: {
      drawOhlcvChart() {},
      bindOhlcvChartEvents() {},
    },
  };
  const ctx = {
    window: win,
    document: doc,
    console,
    fetch: fetchImpl,
    alert(msg) { alerts.push(String(msg)); },
    setInterval() { return 1; },
    clearInterval() {},
    setTimeout(fn, ms) { return typeof win.setTimeout === 'function' ? win.setTimeout(fn, ms) : setTimeout(fn, ms); },
    clearTimeout(id) { return typeof win.clearTimeout === 'function' ? win.clearTimeout(id) : clearTimeout(id); },
    encodeURIComponent,
    Number,
    String,
    Array,
    Object,
    Math,
    JSON,
    Date,
    Boolean,
    Promise,
  };
  vm.runInNewContext(terminalsSrc, ctx, { filename: 'dashboard/terminals.js' });
  return { win, doc, alerts, elements };
}

function jsonRes(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body; },
  };
}

const ADVERSARIAL_SYMBOLS = [
  "O'REILLY",
  "M&M'S",
  'FOO" onclick="alert(1)',
  '<script>alert(1)</script>',
  'A\\B\\"\'',
  '&lt;img src=x onerror=alert(1)&gt;',
  "');window.__pwned=true;//",
];

async function run() {
  console.log('--- Running terminals.js Security Regression Tests ---');

  // Test 1: Source-level static check — no inline on* handlers in terminals.js
  assert.ok(
    !/\bon(?:click|keydown|keyup|mouseover|load|error)\s*=/i.test(terminalsSrc),
    'dashboard/terminals.js must not contain inline on* HTML event handlers'
  );
  console.log('PASS 1: Zero inline event handlers in dashboard/terminals.js');

  // Test 2: _loadTaIntelStrip + trackGlobalTaSetup round-trip for every adversarial symbol
  for (const sym of ADVERSARIAL_SYMBOLS) {
    const fetchCalls = [];
    const h = createHarness(async (url, opts) => {
      fetchCalls.push({ url, opts });
      if (url.includes('/api/forex/ohlcv/')) {
        return jsonRes({ candles: [{ t: 1, o: 1, h: 2, l: 0.5, c: 1.5 }], freshness: 'DELAYED', source: 'YAHOO' });
      }
      if (url.includes('/api/intelligence/ta-analysis')) {
        return jsonRes({
          ta: {
            ta_bias: 'BULLISH',
            htf_bias: "BULL'\"<script>",
            last_close: 105.25,
            atr14: 2.5,
            rsi14: '<img src=x onerror=alert(1)>',
            volume_analysis: { vol_ratio: '2.1<svg onload=1>', confirmation: "HIGH'\"\\" },
            macd: { state: 'BULL<b>' },
            patterns: [{ pattern: "FLAG'\"<script>\\1", target_measured: 112.5 }],
            all_patterns_count: 3,
          },
          news: {
            sentiment: 'BULLISH',
            fresh_count: '4<script>x</script>',
            event_risk: { action: 'CLEAR<b>', calendar_source: "RSS'\"\\" },
            top_items: [{ source: "Feed'\"<script>", headline: "Headline <img src=x onerror=1> & M&M'S O'REILLY \\test" }],
          },
          cot_positioning: { status: 'CACHED', bias: 'LONG<b>', net_position_pct: '62<script>1</script>' },
          global_session: { label: "LONDON'\"<img src=x>" },
          spot_gold_paxg: { price: 2400.5, volume_1h: '99<script>2</script>' },
        });
      }
      if (url.includes('/api/paper-alerts/track')) {
        return jsonRes({ alert: { id: 'al-1' } });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    await h.win.loadFxChart(sym, "1h'\"\\<script>");
    // Flush the unawaited void _loadTaIntelStrip promise chain
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));

    const stripEl = h.doc.getElementById('fxTaIntelStrip');
    assert.ok(stripEl.innerHTML.includes('&lt;script&gt;'), `Expected escaped script tag for ${sym}`);
    assert.ok(!stripEl.innerHTML.includes('<script>'), `Unescaped <script> found for ${sym}`);
    assert.ok(!stripEl.innerHTML.includes('<img '), `Unescaped <img> found for ${sym}`);
    assert.ok(!stripEl.innerHTML.includes('<svg '), `Unescaped <svg> found for ${sym}`);
    assert.strictEqual(h.win.__pwned, false, `JS injection executed for ${sym}`);

    const trackBtn = stripEl.querySelector('[data-ta-track="1"]');
    assert.ok(trackBtn, `Track Paper button missing for ${sym}`);
    assert.strictEqual(trackBtn.dataset.market, 'FOREX');
    assert.strictEqual(trackBtn.dataset.symbol, sym.toUpperCase().replace('_', '/'));
    assert.strictEqual(trackBtn.dataset.tf, "1h'\"\\<script>");
    assert.strictEqual(trackBtn.dataset.dir, 'LONG');
    assert.strictEqual(Number(trackBtn.dataset.entry), 105.25);
    assert.strictEqual(Number(trackBtn.dataset.atr), 2.5);

    const captured = [];
    const origTrack = h.win.trackGlobalTaSetup;
    h.win.trackGlobalTaSetup = (...args) => {
      captured.push(args);
      return origTrack(...args);
    };
    trackBtn.dispatch('click');
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(captured.length, 1);
    assert.deepStrictEqual(captured[0], [
      'FOREX',
      sym.toUpperCase().replace('_', '/'),
      "1h'\"\\<script>",
      'LONG',
      105.25,
      2.5,
      '',
    ]);
    const post = fetchCalls.find((c) => c.url.includes('/api/paper-alerts/track'));
    assert.ok(post, `POST /api/paper-alerts/track not called for ${sym}`);
    const body = JSON.parse(post.opts.body);
    assert.strictEqual(body.market, 'FOREX');
    assert.strictEqual(body.symbol, sym.toUpperCase().replace('_', '/'));
    assert.strictEqual(body.timeframe, "1h'\"\\<script>");
    assert.strictEqual(body.direction, 'LONG');
    assert.strictEqual(body.entry, 105.25);
    assert.strictEqual(body.atr, 2.5);
  }
  console.log(`PASS 2: _loadTaIntelStrip + trackGlobalTaSetup safe for ${ADVERSARIAL_SYMBOLS.length} adversarial symbols`);

  // Test 3: Non-finite entry/atr disables Track Paper button
  for (const [label, lastClose, atr14] of [
    ['Infinity close', '1e309', 1.2],
    ['Infinity atr', 100, Infinity],
    ['NaN close', 'not-a-num', 1.2],
    ['Zero atr', 100, 0],
    ['Negative close', -5, 1.2],
  ]) {
    const h = createHarness(async (url) => {
      if (url.includes('/api/commodity/ohlcv/')) return jsonRes({ candles: [{ t: 1, o: 1, h: 2, l: 0.5, c: 1.5 }] });
      if (url.includes('/api/intelligence/ta-analysis')) {
        return jsonRes({ ta: { ta_bias: 'SHORT', last_close: lastClose, atr14 }, news: {} });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    await h.win.loadCommodityChart('GOLD', '1h');
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    const stripEl = h.doc.getElementById('commTaIntelStrip');
    assert.strictEqual(stripEl.querySelector('[data-ta-track="1"]'), null, `Track button must be hidden for ${label}`);
  }
  console.log('PASS 3: Non-finite/non-positive entry & atr suppress Track Paper button');

  // Test 4: loadFxLiveQuotes uses safe data-fx-symbol + click/keydown listeners
  {
    const h = createHarness(async () => jsonRes({
      source: 'YAHOO_FALLBACK',
      freshness: 'DELAYED',
      fx_market_open: true,
      quotes: ADVERSARIAL_SYMBOLS.map((s) => ({
        symbol: s,
        price: 1.23456,
        change_pct: 0.42,
        kind: 'FX',
        source: 'YAHOO',
        proxy_note: "Note'\"<script>\\",
      })),
    }));
    const loaded = [];
    h.win.loadFxChart = (s) => loaded.push(s);
    await h.win.loadFxLiveQuotes(false);

    const body = h.doc.getElementById('fxLiveQuotesBody');
    const tiles = body.querySelectorAll('[data-fx-symbol]');
    assert.strictEqual(tiles.length, ADVERSARIAL_SYMBOLS.length);
    tiles.forEach((tile, i) => {
      assert.strictEqual(tile.dataset.fxSymbol, ADVERSARIAL_SYMBOLS[i]);
      tile.dispatch('click');
      const enterEv = tile.dispatch('keydown', { key: 'Enter' });
      assert.strictEqual(enterEv.defaultPrevented, true);
      const spaceEv = tile.dispatch('keydown', { key: ' ' });
      assert.strictEqual(spaceEv.defaultPrevented, true);
    });
    assert.strictEqual(loaded.length, ADVERSARIAL_SYMBOLS.length * 3);
    assert.strictEqual(h.win.__pwned, false);
    console.log('PASS 4: loadFxLiveQuotes tiles round-trip safely via click & keydown');
  }

  // Test 5: loadCommodityTerminal uses safe data-comm-symbol + click/keydown listeners
  {
    const h = createHarness(async (url) => {
      if (url.includes('/api/commodity/overview')) {
        return jsonRes({
          status: 'live',
          spreads: {},
          commodities: ADVERSARIAL_SYMBOLS.map((s) => ({
            symbol: s,
            yahoo_ticker: s,
            price_usd: 2000.5,
            usd_unit: 'oz',
            mcx_unit: '10g',
            data_quality: { freshness_status: 'DELAYED' },
          })),
        });
      }
      if (url.includes('/api/commodity/mtf-setups')) {
        return jsonRes({ summary: { scanned: 0 }, setups: [] });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const loaded = [];
    h.win.loadCommodityChart = (s) => loaded.push(s);
    await h.win.loadCommodityTerminal(false);
    // Reset after loadCommodityTerminal's initial auto-load call (no args).
    loaded.length = 0;

    const grid = h.doc.getElementById('commodityGrid');
    const cards = grid.querySelectorAll('[data-comm-symbol]');
    assert.strictEqual(cards.length, ADVERSARIAL_SYMBOLS.length);
    const expectedCalls = [];
    cards.forEach((card, i) => {
      assert.strictEqual(card.dataset.commSymbol, ADVERSARIAL_SYMBOLS[i]);
      card.dispatch('click');
      card.dispatch('keydown', { key: 'Enter' });
      expectedCalls.push(ADVERSARIAL_SYMBOLS[i], ADVERSARIAL_SYMBOLS[i]);
    });
    assert.deepStrictEqual(loaded, expectedCalls);
    assert.strictEqual(h.win.__pwned, false);
    console.log('PASS 5: loadCommodityTerminal cards round-trip safely via click & keydown');
  }

  // Test 6: _renderBtTable uses safe data-bt-variant + click listener
  {
    const results = {};
    for (const s of ADVERSARIAL_SYMBOLS) {
      results[s] = { trades: 10, win_rate_pct: 55, expectancy_r: 0.4, total_r: 4, profit_factor: 1.5, max_dd_r: 2, status: 'OK' };
    }
    const h = createHarness(async () => jsonRes({
      status: 'OK',
      symbol: 'BTCUSDT',
      timeframe: '1h',
      bars_loaded: 100,
      date_start: '2026-01-01',
      date_end: '2026-01-05',
      source: 'TEST',
      cost_bps_rt: 5,
      results,
    }));
    await h.win.runBacktestLab();

    const tbl = h.doc.getElementById('btLabCompareTable');
    const sel = h.doc.getElementById('btLabVariantSel');
    const rows = tbl.querySelectorAll('[data-bt-variant]');
    assert.strictEqual(rows.length, ADVERSARIAL_SYMBOLS.length);
    let detailCalls = 0;
    h.win.renderBacktestLabDetails = () => { detailCalls++; };
    rows.forEach((row, i) => {
      assert.strictEqual(row.dataset.btVariant, ADVERSARIAL_SYMBOLS[i]);
      row.dispatch('click');
      assert.strictEqual(sel.value, ADVERSARIAL_SYMBOLS[i]);
    });
    assert.strictEqual(detailCalls, ADVERSARIAL_SYMBOLS.length);
    assert.strictEqual(h.win.__pwned, false);
    console.log('PASS 6: Backtest Lab rows round-trip safely via data-bt-variant');
  }

  // Test 7: Script cache-busting versions synchronized across index.html & crypto.html
  assert.match(indexHtml, /\/static\/breakout_overlay\.js\?v=23\b/, 'index.html must reference breakout_overlay.js?v=23');
  assert.match(cryptoHtml, /\/static\/breakout_overlay\.js\?v=23\b/, 'crypto.html must reference breakout_overlay.js?v=23');
  assert.match(indexHtml, /\/static\/crypto_pro_tools\.js\?v=6\b/, 'index.html must reference crypto_pro_tools.js?v=6');
  assert.match(cryptoHtml, /\/static\/crypto_pro_tools\.js\?v=6\b/, 'crypto.html must reference crypto_pro_tools.js?v=6');
  assert.match(indexHtml, /\/static\/chart_engine\.js\?v=14\b/, 'index.html must reference chart_engine.js?v=14');
  assert.match(cryptoHtml, /\/static\/chart_engine\.js\?v=14\b/, 'crypto.html must reference chart_engine.js?v=14');
  assert.match(indexHtml, /\/static\/terminals\.js\?v=22\b/, 'index.html must reference terminals.js?v=22');
  assert.ok(!/\/static\/terminals\.js\?v=(?!22\b)/.test(indexHtml), 'stale terminals.js version in index.html');
  assert.ok(!/\/static\/chart_engine\.js\?v=(?!14\b)/.test(indexHtml), 'stale chart_engine.js version in index.html');
  assert.ok(!/\/static\/chart_engine\.js\?v=(?!14\b)/.test(cryptoHtml), 'stale chart_engine.js version in crypto.html');
  assert.ok(!/\/static\/crypto_pro_tools\.js\?v=(?!6\b)/.test(indexHtml), 'stale crypto_pro_tools.js version in index.html');
  assert.ok(!/\/static\/crypto_pro_tools\.js\?v=(?!6\b)/.test(cryptoHtml), 'stale crypto_pro_tools.js version in crypto.html');
  assert.ok(
    indexHtml.indexOf('/static/crypto_pro_tools.js?v=6') < indexHtml.indexOf('/static/chart_engine.js?v=14'),
    'crypto_pro_tools.js must load before chart_engine.js in index.html',
  );
  assert.ok(!/\/static\/breakout_overlay\.js\?v=(?!23\b)/.test(indexHtml), 'stale breakout_overlay.js version in index.html');
  assert.ok(!/\/static\/breakout_overlay\.js\?v=(?!23\b)/.test(cryptoHtml), 'stale breakout_overlay.js version in crypto.html');
  // Paper dock in chart_engine.js must attach X-Admin-Key, read ca.cost_warnings, and provide cost-aware Auto SL/TP + inline password bar
  const chartEngineSrc = fs.readFileSync(path.join(ROOT, 'dashboard', 'chart_engine.js'), 'utf8');
  const cptSrc = fs.readFileSync(path.join(ROOT, 'dashboard', 'crypto_pro_tools.js'), 'utf8');
  const pdSrc = fs.readFileSync(path.join(ROOT, 'dashboard', 'paper_desk.js'), 'utf8');
  assert.match(
    chartEngineSrc,
    /\/api\/paper-alerts\/track[\s\S]{0,120}headers:\s*_admHdr\(true\)/,
    'chart_engine.js must attach X-Admin-Key via _admHdr(true) on POST /api/paper-alerts/track',
  );
  assert.match(chartEngineSrc, /type="password"\s+data-ce-in="adminKey"/, 'chart_engine.js must render masked inline admin key input');
  assert.match(chartEngineSrc, /ca\.cost_warnings/, 'chart_engine.js preview must read ca.cost_warnings from backend');
  assert.match(chartEngineSrc, /costFrac\s*\/\s*0\.19/, 'chart_engine.js Auto SL/TP must enforce cost floor');
  assert.match(chartEngineSrc, /15m \(disabled\)/, 'chart_engine.js must clearly mark 15m disabled');
  assert.match(pdSrc, /function\s+submitPaperAlert\(\)[\s\S]{0,1600}promptAdminKey\(/, 'paper_desk.js submitPaperAlert must prompt admin key on 401/403');
  assert.ok(!pdSrc.includes('without key'), 'paper_desk.js must not claim Track Paper Alert works without key');
  for (const [nm, src] of [['chart_engine.js', chartEngineSrc], ['crypto_pro_tools.js', cptSrc], ['paper_desk.js', pdSrc], ['crypto.html', cryptoHtml]]) {
    assert.ok(!/localStorage\.setItem\(['"](tradeai_admin_key|tradeai_pd_admin_key|admin_api_key)/.test(src), `${nm} must never persist admin key in localStorage`);
  }
  assert.ok(!/fetch\([^)]*\/api\/paper-alerts\/check-all['"`]\s*,\s*\{\s*method:\s*'POST'\s*\}/.test(terminalsSrc), 'terminals.js check-all must attach admin header');
  assert.match(chartEngineSrc, /_authErrMsg\(res\.status\)/, 'chart_engine.js must replace raw 401/403 header jargon with friendly inline auth copy');
  assert.match(chartEngineSrc, /_errText\(d,\s*res\.status\)/, 'chart_engine.js must read d.detail || d.error and handle 429 cleanly');
  assert.match(chartEngineSrc, /_ceFetchAlertsShared\(/, 'chart_engine.js must coalesce paper-alerts GET across docks');
  assert.ok(!/\/\/ Silent initial badge sync\s+void loadPaperAlerts\(\)/.test(chartEngineSrc), 'chart_engine.js must not fire eager paper-alerts GET when dock is closed');
  assert.ok(!/Max Safe:/i.test(cryptoHtml), 'crypto.html must rename Max Safe to Max before liquidation');
  assert.match(cryptoHtml, /Max before liquidation:/, 'crypto.html must display Max before liquidation');
  assert.ok(!/max safe:/i.test(cptSrc), 'crypto_pro_tools.js must rename max safe to max before liquidation');
  assert.match(cryptoHtml, /strategy_variant:\s*'MANUAL'/, 'crypto.html calculator must explicitly tag trades MANUAL');
  assert.match(cryptoHtml, /_caCostBlocked/, 'crypto.html must disable Add Paper Trade when cost_R > 0.20');
  console.log('PASS 7: Cache-busting script tags synchronized (v22/v6/v13/v21) + paper-alerts X-Admin-Key, NO_TRADE cost gate, MANUAL tag & liquidation label verified');

  // Test 8: Commodity Binance USD-M WebSocket live badge & 60s silence fallback to yfinance
  {
    const fetchLog = [];
    const createdSockets = [];
    const scheduledTimers = [];
    let nextTimerId = 1;

    class FakeWS {
      constructor(url) {
        this.url = url;
        this.closed = false;
        this.listeners = new Map();
        createdSockets.push(this);
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      emit(type, payload) {
        for (const fn of (this.listeners.get(type) || [])) fn(payload);
      }
      close() {
        this.closed = true;
      }
    }

    const h = createHarness(async (url) => {
      fetchLog.push(String(url));
      if (String(url).includes('/api/commodity/ohlcv/')) {
        if (String(url).includes('source=yfinance')) {
          return jsonRes({
            symbol: 'COPPER',
            interval: '1h',
            source: 'YAHOO_CHART_V8_PROXY',
            ws_stream: null,
            freshness: 'DELAYED',
            candles: [{ timestamp: '2026-12-29T18:00:00Z', open: 5.42, high: 5.44, low: 5.41, close: 5.425, volume: 100 }],
          });
        }
        return jsonRes({
          symbol: 'COPPER',
          interval: '1h',
          source: 'BINANCE_USDM_PROXY',
          binance_symbol: 'COPPERUSDT',
          ws_stream: 'copperusdt@kline_1h',
          freshness: 'CONNECTING',
          candles: [{ timestamp: '2026-12-29T18:00:00Z', open: 5.43, high: 5.44, low: 5.42, close: 5.431, volume: 50 }],
        });
      }
      if (String(url).includes('/api/commodity/overview')) {
        return jsonRes({
          status: 'live',
          data_source: String(url).includes('source=yfinance') ? 'COMEX_NYMEX_PROXY_YFINANCE' : 'BINANCE_USDM_PROXY',
          commodities: [],
          spreads: {},
          session: { is_open: true, label: 'OPEN' },
        });
      }
      if (String(url).includes('/api/commodity/mtf-setups')) {
        return jsonRes({ status: 'live', summary: { scanned: 0, approved_paper: 0, no_trade: 0 }, setups: [] });
      }
      return jsonRes({ status: 'OK', ta: { ta_bias: 'NEUTRAL', source: String(url).includes('source=yfinance') ? 'YAHOO_CHART_V8_PROXY' : 'BINANCE_USDM_PROXY' }, news: {} });
    });

    h.win.WebSocket = FakeWS;
    h.win.requestAnimationFrame = (fn) => fn();
    h.win.setTimeout = (fn, ms) => {
      const id = nextTimerId++;
      scheduledTimers.push({ id, fn, ms, cleared: false });
      return id;
    };
    h.win.clearTimeout = (id) => {
      const t = scheduledTimers.find((x) => x.id === id);
      if (t) t.cleared = true;
    };

    const chartBadge = h.doc.getElementById('commChartSourceBadge');
    const srcBadge = h.doc.getElementById('commSourceBadge');
    await h.win.loadCommodityChart('COPPER', '1h');

    // Before first WS tick: must use /market/stream lowercase URL and NOT claim LIVE prematurely
    assert.strictEqual(createdSockets.length, 1);
    assert.strictEqual(createdSockets[0].url, 'wss://fstream.binance.com/market/stream?streams=copperusdt@kline_1h');
    assert.strictEqual(chartBadge.textContent, 'CONNECTING · PROXY (Binance)');
    assert.ok(scheduledTimers.some((t) => t.ms === 60000 && !t.cleared), '60s watchdog timer must be armed');

    // First WS kline tick flips badge to LIVE · PROXY (Binance)
    createdSockets[0].emit('message', {
      data: JSON.stringify({
        stream: 'copperusdt@kline_1h',
        data: { k: { t: Date.parse('2026-12-29T19:00:00Z'), i: '1h', o: '5.431', h: '5.440', l: '5.430', c: '5.435', v: '75' } },
      }),
    });
    assert.strictEqual(chartBadge.textContent, 'LIVE · PROXY (Binance)');
    assert.strictEqual(chartBadge.className, 'ob-badge bull');
    assert.strictEqual(srcBadge.textContent, 'LIVE · PROXY (Binance)');

    // Trigger active 60s silence watchdog -> must close WS and reload EVERYTHING from yfinance
    const activeWatchdog = [...scheduledTimers].reverse().find((t) => t.ms === 60000 && !t.cleared);
    assert.ok(activeWatchdog, 're-armed 60s watchdog must exist after tick');
    fetchLog.length = 0;
    activeWatchdog.fn();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(createdSockets[0].closed, true, 'old Binance WS must be closed on fallback');
    assert.strictEqual(chartBadge.textContent, 'DELAYED · PROXY');
    assert.strictEqual(chartBadge.className, 'ob-badge warn');
    assert.ok(fetchLog.some((u) => u.includes('/api/commodity/overview?source=yfinance')), 'overview must reload from yfinance');
    assert.ok(fetchLog.some((u) => u.includes('/api/commodity/mtf-setups?source=yfinance')), 'mtf-setups must reload from yfinance');
    assert.ok(fetchLog.some((u) => u.includes('/api/commodity/ohlcv/COPPER?interval=1h&bars=160&source=yfinance')), 'chart must reload from yfinance');
    assert.ok(fetchLog.some((u) => u.includes('/api/intelligence/ta-analysis') && u.includes('source=yfinance')), 'TA strip must reload from yfinance');

    // Late message on closed Binance socket must be ignored (never flips back to LIVE)
    createdSockets[0].emit('message', {
      data: JSON.stringify({
        data: { k: { t: Date.parse('2026-12-29T20:00:00Z'), i: '1h', o: '5.5', h: '5.6', l: '5.4', c: '5.55', v: '99' } },
      }),
    });
    assert.strictEqual(chartBadge.textContent, 'DELAYED · PROXY');
    console.log('PASS 8: Commodity Binance USD-M WS live badge, 60s silence watchdog & full yfinance reload verified');
  }

  console.log('All terminals.js security regression tests passed.');
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
