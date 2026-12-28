/* Unit tests for dashboard/crypto_pro_tools.js (zero npm deps). */
const assert = require('assert');
const cpt = require('../dashboard/crypto_pro_tools.js');

// 1. makePositionBox & computePosMetrics (LONG & SHORT)
const longBox = cpt.makePositionBox('LONG', 50000, 1000, 1000 + 3600000 * 16, 400);
assert.strictEqual(longBox.type, 'longpos');
assert.ok(longBox.sl < longBox.entry && longBox.entry < longBox.tp, 'LONG geometry invalid');
const lm = cpt.computePosMetrics(longBox);
assert.strictEqual(lm.valid, true);
assert.strictEqual(lm.rr, 2.5);

const shortBox = cpt.makePositionBox('SHORT', 1600, 1000, 1000 + 3600000 * 16, 20);
assert.strictEqual(shortBox.type, 'shortpos');
assert.ok(shortBox.tp < shortBox.entry && shortBox.entry < shortBox.sl, 'SHORT geometry invalid');
const sm = cpt.computePosMetrics(shortBox);
assert.strictEqual(sm.valid, true);
assert.strictEqual(sm.rr, 2.5);

// 2. dragPosHandle strictly prevents inverting SL/TP/Entry
const badSlDrag = cpt.dragPosHandle(longBox, 'sl', 55000);
assert.ok(badSlDrag.sl < badSlDrag.entry, 'LONG SL must stay below entry');
const badTpDrag = cpt.dragPosHandle(shortBox, 'tp', 2000);
assert.ok(badTpDrag.tp < badTpDrag.entry, 'SHORT TP must stay below entry');
const wideDrag = cpt.dragPosHandle(longBox, 'right', null, longBox.t1 + 9999999);
assert.strictEqual(wideDrag.t2, longBox.t1 + 9999999);
const moved = cpt.dragPosHandle(shortBox, 'move', 1700, null, shortBox);
assert.strictEqual(moved.entry, 1700);
assert.ok(moved.sl > 1700 && moved.tp < 1700);

// 3. hitTestPosBox priority (handles > move)
const xForT = (ts) => ts === 1000 ? 100 : 260;
const priceY = (px) => 500 - (px - 1500);
const hitSl = cpt.hitTestPosBox([shortBox], 150, priceY(shortBox.sl), xForT, priceY, 7);
assert.ok(hitSl && hitSl.handle === 'sl', 'expected SL handle hit');
const hitRight = cpt.hitTestPosBox([shortBox], 260, priceY(shortBox.entry), xForT, priceY, 7);
assert.ok(hitRight && hitRight.handle === 'right', 'expected right edge handle hit');

// 4. Quick-size percentage calculator (10/25/50/75/100%)
const q25 = cpt.calcQtyFromPct({ pct: 25, capitalInr: 100000, leverage: 5, entry: 50000, usdInr: 85 });
assert.ok(Math.abs(q25 - (25000 * 5 / (50000 * 85))) < 1e-6);
assert.strictEqual(cpt.calcQtyFromPct({ pct: 10, capitalInr: 0, leverage: 1, entry: 50000, usdInr: 85 }), 0);

// 5. Quick order metrics: valid 2x vs FILL_RR_BELOW_MIN vs LIQ_BEFORE_SL vs over-margin
const okOrder = cpt.computeQuickOrderMetrics({
  side: 'LONG', entry: 50000, qty: 0.01, leverage: 5, capitalInr: 100000, usdInr: 85, sl: 49000, tp: 52000,
});
assert.strictEqual(okOrder.valid, true);
assert.strictEqual(okOrder.rrTp, 2);
assert.ok(okOrder.fillRrOk && okOrder.liqStatus === 'OK');

const slipBlocked = cpt.computeQuickOrderMetrics({
  side: 'LONG', entry: 49928.16, qty: 0.01, leverage: 1, capitalInr: 100000, usdInr: 85, sl: 49201.19, tp: 51018.62,
});
assert.strictEqual(slipBlocked.valid, false);
assert.ok(slipBlocked.errors.some((e) => e.includes('FILL_RR_BELOW_MIN')), 'expected FILL_RR_BELOW_MIN');

const liqBlocked = cpt.computeQuickOrderMetrics({
  side: 'LONG', entry: 50000, qty: 0.01, leverage: 20, capitalInr: 100000, usdInr: 85, sl: 46000, tp: 58000,
});
assert.strictEqual(liqBlocked.liqStatus, 'LIQ_BEFORE_SL');
assert.strictEqual(liqBlocked.valid, false);

// 6. buildPaperBracketPayload
const payload = cpt.buildPaperBracketPayload({
  symbol: 'ethusdt', side: 'SHORT', orderType: 'LIMIT', timeframe: '4h', entry: 1650, sl: 1700, tp1: 1550, tp2: 1450, leverage: 5,
});
assert.strictEqual(payload.symbol, 'ETHUSDT');
assert.strictEqual(payload.market, 'CRYPTO');
assert.strictEqual(payload.margin_mode, 'ISOLATED');
assert.strictEqual(payload.trigger_immediately, false);
assert.throws(() => cpt.buildPaperBracketPayload({ symbol: 'BTCUSDT', side: 'LONG', entry: 50000, sl: 51000, tp1: 52000 }));

// 7. Selected drawn box right-axis price pills (bounded inside priceBot, selected only)
{
  const drawnRects = [];
  const drawnTexts = [];
  const mockCtx = {
    save() {},
    restore() {},
    fillRect(x, y, w, h) { drawnRects.push({ x, y, w, h, fill: this.fillStyle }); },
    fillText(text, x, y, maxW) { drawnTexts.push({ text, x, y, maxW, fill: this.fillStyle }); },
    font: '',
    textAlign: '',
    fillStyle: '',
  };
  const lay = { L: 8, R: 68, T: 10, plotW: 500, priceBot: 200 };
  const mapY = (px) => (px >= 51000 ? 2 : (px <= 48000 ? 210 : 100));
  // Unselected box emits zero right-axis pills
  cpt.renderSelectedBoxAxisPills(mockCtx, [longBox], lay, mapY, (v) => v.toFixed(0), false, 'other_id');
  assert.strictEqual(drawnRects.length, 0, 'unselected box must not render right-axis pills');
  // Selected box renders TP, EN, SL pills bounded within [T, priceBot] and right axis [L+plotW, L+plotW+R]
  cpt.renderSelectedBoxAxisPills(mockCtx, [longBox], lay, mapY, (v) => v.toFixed(0), false, longBox.id);
  assert.strictEqual(drawnRects.length, 3, 'expected TP, EN, SL right-axis pills');
  const keys = drawnTexts.map((t) => t.text.split(' ')[0]).sort();
  assert.deepStrictEqual(keys, ['EN', 'SL', 'TP']);
  for (const r of drawnRects) {
    assert.ok(r.x >= lay.L + lay.plotW && r.x + r.w <= lay.L + lay.plotW + lay.R, 'pill must stay inside right axis');
    assert.ok(r.y >= lay.T && r.y + r.h <= lay.priceBot, `pill y=[${r.y},${r.y + r.h}] must stay inside [${lay.T},${lay.priceBot}]`);
  }
}

// 8. Order Ticket controller tickPrice() updates live MARKET entry & respects input focus + throttle
{
  let livePx = 60123.45;
  const origDoc = global.document;
  const makeNode = (id, tag = 'DIV') => ({
    id, tagName: tag, value: '', textContent: '', disabled: false, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
  });
  const nodes = {
    '#cxOrderTicketHost': null,
    '#cxOtEntry': makeNode('cxOtEntry', 'INPUT'),
    '#cxOtQty': makeNode('cxOtQty', 'INPUT'),
    '#cxOtFunds': makeNode('cxOtFunds'),
    '#cxOtAvail': makeNode('cxOtAvail'),
    '#cxOtFees': makeNode('cxOtFees'),
    '#cxOtLiq': makeNode('cxOtLiq'),
    '#cxOtRr': makeNode('cxOtRr'),
    '#cxOtRisk': makeNode('cxOtRisk'),
    '#cxOtErr': makeNode('cxOtErr'),
    '#cxOtSubmit': makeNode('cxOtSubmit', 'BUTTON'),
  };
  const host = {
    innerHTML: '',
    contains(el) { return el === nodes['#cxOtEntry'] || el === nodes['#cxOtQty']; },
    querySelector(sel) { return nodes[sel] || null; },
    querySelectorAll() { return []; },
  };
  global.document = {
    activeElement: null,
    getElementById() { return {}; },
    head: { appendChild() {} },
    createElement() { return { id: '', textContent: '' }; },
  };
  try {
    const ctrl = cpt.createOrderTicketController({
      getSymbol: () => 'BTCUSDT',
      getPrice: () => livePx,
      getTimeframe: () => '4h',
      getCapitalInr: () => 100000,
      getUsdInr: () => 85,
      getAtr: () => 400,
    });
    ctrl.mount(host);
    ctrl.tickPrice(true);
    assert.strictEqual(nodes['#cxOtEntry'].value, '60123.45');
    // When user is actively typing in qty input, summary is not thrashed
    nodes['#cxOtFunds'].textContent = 'HOLD_TEST';
    global.document.activeElement = nodes['#cxOtQty'];
    livePx = 60250.5;
    ctrl.tickPrice(true);
    assert.strictEqual(nodes['#cxOtEntry'].value, '60250.5');
    assert.strictEqual(nodes['#cxOtFunds'].textContent, 'HOLD_TEST');
  } finally {
    global.document = origDoc;
  }
}

// 9. ensureDrawingIds assigns unique stable IDs to legacy drawings
{
  const legacy = [{ type: 'hline', p1: 50000 }, { type: 'hline', p1: 51000 }, { id: 'keep_1', type: 'vline', t1: 1000 }, { id: 'keep_1', type: 'vline', t1: 2000 }];
  const res = cpt.ensureDrawingIds(legacy);
  assert.strictEqual(res.changed, true);
  assert.strictEqual(res.list[2].id, 'keep_1');
  const ids = new Set(res.list.map((d) => d.id));
  assert.strictEqual(ids.size, 4, 'all drawings must have unique IDs');
  const res2 = cpt.ensureDrawingIds(res.list);
  assert.strictEqual(res2.changed, false, 'second pass must be idempotent');
}

// 10. hitTestDrawing covers all 9 drawing types + handles + locked flag
{
  const xFor = (ts) => (ts - 1000) / 10 + 100;
  const pY = (px) => 500 - (px - 1000);
  const all = [
    { id: 'h1', type: 'hline', p1: 1200, color: '#38BDF8', locked: false },
    { id: 'v1', type: 'vline', t1: 2000, color: '#94A3B8', locked: false },
    { id: 'tl1', type: 'trendline', t1: 1500, p1: 1100, t2: 2500, p2: 1300 },
    { id: 'r1', type: 'rect', t1: 1200, p1: 1250, t2: 2200, p2: 1150 },
    { id: 'f1', type: 'fib', t1: 3000, p1: 1000, t2: 4000, p2: 1200 },
    { id: 'tx1', type: 'text', t1: 3500, p1: 1350, text: 'Key Zone', locked: true },
    { id: 'm1', type: 'measure', t1: 4200, p1: 1100, t2: 4800, p2: 1250 },
    { id: 'lp1', type: 'longpos', direction: 'LONG', t1: 5000, t2: 6000, entry: 1200, sl: 1100, tp: 1400 },
  ];
  // r1 (rect) sits above h1/tl1 in z-order; xFor(2200) = 220 hits r1 east edge ('e')
  assert.strictEqual(cpt.hitTestDrawing(all, 220, pY(1200), xFor, pY, 7)?.id, 'r1');
  assert.strictEqual(cpt.hitTestDrawing(all, 220, pY(1200), xFor, pY, 7)?.handle, 'e');
  // Test isolated hits
  assert.strictEqual(cpt.hitTestDrawing([all[0]], 300, pY(1200) + 3, xFor, pY, 7)?.handle, 'hline');
  assert.strictEqual(cpt.hitTestDrawing([all[1]], xFor(2000) - 2, 300, xFor, pY, 7)?.handle, 'vline');
  assert.strictEqual(cpt.hitTestDrawing([all[2]], xFor(1500), pY(1100), xFor, pY, 7)?.handle, 'p1');
  assert.strictEqual(cpt.hitTestDrawing([all[2]], xFor(2500), pY(1300), xFor, pY, 7)?.handle, 'p2');
  assert.strictEqual(cpt.hitTestDrawing([all[2]], xFor(2000), pY(1200), xFor, pY, 7)?.handle, 'move');
  assert.strictEqual(cpt.hitTestDrawing([all[3]], xFor(1200), pY(1250), xFor, pY, 7)?.handle, 'nw');
  assert.strictEqual(cpt.hitTestDrawing([all[3]], xFor(2200), pY(1150), xFor, pY, 7)?.handle, 'se');
  assert.strictEqual(cpt.hitTestDrawing([all[3]], xFor(1700), pY(1250), xFor, pY, 7)?.handle, 'n');
  assert.strictEqual(cpt.hitTestDrawing([all[3]], xFor(1700), pY(1200), xFor, pY, 7)?.handle, 'move');
  assert.strictEqual(cpt.hitTestDrawing([all[4]], xFor(3000), pY(1000), xFor, pY, 7)?.handle, 'p1');
  assert.strictEqual(cpt.hitTestDrawing([all[4]], xFor(3500), pY(1100), xFor, pY, 7)?.handle, 'move'); // 50% fib
  const txHit = cpt.hitTestDrawing([all[5]], xFor(3500) + 12, pY(1350) - 4, xFor, pY, 7);
  assert.strictEqual(txHit?.id, 'tx1');
  assert.strictEqual(txHit?.locked, true);
  assert.strictEqual(cpt.hitTestDrawing([all[6]], xFor(4800), pY(1250), xFor, pY, 7)?.handle, 'p2');
  assert.strictEqual(cpt.hitTestDrawing([all[7]], xFor(5000), pY(1200), xFor, pY, 7)?.handle, 'left');
  assert.strictEqual(cpt.hitTestDrawing([all[7]], xFor(6000), pY(1200), xFor, pY, 7)?.handle, 'right');
}

// 11. dragDrawingHandle supports up/down, left/right, 2D anchored move, rect resize, locked guard
{
  const h = { id: 'h1', type: 'hline', p1: 50000, locked: false };
  assert.strictEqual(cpt.dragDrawingHandle(h, 'hline', 51234.56, null, h).p1, 51234.56);
  const hLocked = { id: 'h2', type: 'hline', p1: 50000, locked: true };
  assert.strictEqual(cpt.dragDrawingHandle(hLocked, 'hline', 55000, null, hLocked).p1, 50000);

  const v = { id: 'v1', type: 'vline', t1: 100000 };
  assert.strictEqual(cpt.dragDrawingHandle(v, 'vline', null, 136000, v).t1, 136000);

  const tl = { id: 'tl1', type: 'trendline', t1: 1000, p1: 100, t2: 2000, p2: 120 };
  const tlMoved = cpt.dragDrawingHandle(tl, 'move', 130, 2500, tl, { startPrice: 110, startTime: 1500 });
  assert.strictEqual(tlMoved.p1, 120);
  assert.strictEqual(tlMoved.p2, 140);
  assert.strictEqual(tlMoved.t1, 2000);
  assert.strictEqual(tlMoved.t2, 3000);

  const rc = { id: 'r1', type: 'rect', t1: 1000, p1: 200, t2: 2000, p2: 150 };
  const rcResized = cpt.dragDrawingHandle(rc, 'se', 140, 2400, rc);
  assert.strictEqual(rcResized.p1, 200);
  assert.strictEqual(rcResized.p2, 140);
  assert.strictEqual(rcResized.t2, 2400);

  const lb = cpt.makePositionBox('LONG', 50000, 10000, 20000, 400);
  const lbMoved2d = cpt.dragDrawingHandle(lb, 'move', 51500, 15000, lb, { startPrice: 50500, startTime: 12000 });
  assert.strictEqual(lbMoved2d.entry, 51000);
  assert.strictEqual(lbMoved2d.t1, 13000);
  assert.strictEqual(lbMoved2d.t2, 23000);
  assert.ok(lbMoved2d.sl < lbMoved2d.entry && lbMoved2d.entry < lbMoved2d.tp);
  const lbLeft = cpt.dragDrawingHandle(lb, 'left', null, 8000, lb);
  assert.strictEqual(lbLeft.t1, 8000);
}

// 12. nudgeDrawingPrice, duplicateDrawing, getHandleCursor, renderDrawingSelection
{
  const h = { id: 'h1', type: 'hline', p1: 100 };
  assert.strictEqual(cpt.nudgeDrawingPrice(h, 5).p1, 105);
  assert.strictEqual(cpt.nudgeDrawingPrice({ id: 'h2', type: 'hline', p1: 100, locked: true }, 5).p1, 100);
  const v = { id: 'v1', type: 'vline', t1: 1000 };
  assert.strictEqual(cpt.nudgeDrawingPrice(v, 5).t1, 1000);
  const dup = cpt.duplicateDrawing({ id: 'h1', type: 'hline', p1: 100, locked: true }, 2, 1000);
  assert.notStrictEqual(dup.id, 'h1');
  assert.strictEqual(dup.locked, false);
  assert.strictEqual(dup.p1, 102);
  assert.strictEqual(cpt.getHandleCursor('hline'), 'ns-resize');
  assert.strictEqual(cpt.getHandleCursor('vline'), 'ew-resize');
  assert.strictEqual(cpt.getHandleCursor('nw'), 'nwse-resize');
  assert.strictEqual(cpt.getHandleCursor('move'), 'move');

  let strokes = 0;
  const mockCtx = {
    save() {}, restore() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {},
    stroke() { strokes++; }, strokeRect() { strokes++; }, measureText() { return { width: 42 }; },
  };
  cpt.renderDrawingSelection(mockCtx, { id: 'h1', type: 'hline', p1: 100 }, { L: 0, T: 0, plotW: 400, priceBot: 200 }, () => 50, () => 100, false, false);
  assert.ok(strokes >= 3, 'selected hline must render line + handles');
}

console.log('ALL crypto_pro_tools.js unit tests PASSED!');
