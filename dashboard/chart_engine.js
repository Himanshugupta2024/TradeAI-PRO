/* TradeAI PRO — Shared Zero-Dependency Chart Engine Core
 * Inspired by OpenTick's lean canvas footprint (0 npm deps, 0 synthetic data).
 * Provides:
 *   1. Ruler / Measure delta math & overlay rendering
 *   2. Binance L2 Order Book (DOM) parser & depth-ladder HTML builder
 *   3. Shared TradingView-style OHLCV renderer + 2D pan / ns-resize / ew-resize controller
 */
(function (root) {
  'use strict';

  function _clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function _tfMs(tf) {
    const s = String(tf || '1h');
    const map = {
      '1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000, '30m': 1800000,
      '1h': 3600000, '2h': 7200000, '4h': 14400000, '1d': 86400000, '1day': 86400000,
      '1w': 604800000, '1M': 2592000000,
    };
    return map[s] || map[s.toLowerCase()] || 3600000;
  }

  function _fmtDur(ms) {
    if (!Number.isFinite(ms) || ms <= 0) return '0m';
    const mins = ms / 60000;
    if (mins < 60) return `${Math.max(1, Math.round(mins))}m`;
    const hrs = mins / 60;
    if (hrs < 48) return `${hrs >= 10 ? Math.round(hrs) : Number(hrs.toFixed(1))}h`;
    const days = hrs / 24;
    return `${Math.round(days)}d`;
  }

  // ── 1. Ruler / Measure Tool ───────────────────────────────────────────────
  function computeRulerDelta(p1, p2, idx1, idx2, tf) {
    const price1 = Number(p1);
    const price2 = Number(p2);
    if (!Number.isFinite(price1) || !Number.isFinite(price2) || price1 <= 0) return null;
    const priceDiff = price2 - price1;
    const pct = (priceDiff / price1) * 100;
    const bars = Math.abs(Math.round(Number(idx2 || 0) - Number(idx1 || 0)));
    return {
      priceDiff,
      pct,
      bars,
      durationLabel: _fmtDur(bars * _tfMs(tf)),
      isUp: priceDiff >= 0,
    };
  }

  function drawRulerOverlay(ctx, x1, y1, x2, y2, delta, isLight, fmtPrice) {
    if (!ctx || !delta) return;
    const left = Math.min(x1, x2);
    const top = Math.min(y1, y2);
    const w = Math.max(4, Math.abs(x2 - x1));
    const h = Math.max(4, Math.abs(y2 - y1));
    const strokeCol = delta.isUp ? '#089981' : '#F23645';
    const fillCol = delta.isUp ? 'rgba(8,153,129,0.14)' : 'rgba(242,54,69,0.14)';
    ctx.save();
    ctx.fillStyle = fillCol;
    ctx.fillRect(left, top, w, h);
    ctx.strokeStyle = strokeCol;
    ctx.lineWidth = 1.2;
    ctx.setLineDash([4, 3]);
    ctx.strokeRect(left + 0.5, top + 0.5, w, h);
    ctx.setLineDash([]);

    const sign = delta.priceDiff >= 0 ? '+' : '';
    const line1 = `${sign}${fmtPrice(delta.priceDiff)} (${sign}${delta.pct.toFixed(2)}%)`;
    const line2 = `${delta.bars} bars · ${delta.durationLabel}`;
    ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    const tw = Math.max(ctx.measureText(line1).width, ctx.measureText(line2).width) + 12;
    const bx = left + w / 2 - tw / 2;
    const by = delta.isUp ? top - 34 : top + h + 6;
    ctx.fillStyle = isLight ? 'rgba(255,255,255,0.95)' : 'rgba(11,18,32,0.92)';
    ctx.fillRect(bx, by, tw, 28);
    ctx.strokeStyle = strokeCol;
    ctx.lineWidth = 1;
    ctx.strokeRect(bx + 0.5, by + 0.5, tw - 1, 27);
    ctx.fillStyle = strokeCol;
    ctx.textAlign = 'center';
    ctx.fillText(line1, bx + tw / 2, by + 11);
    ctx.fillStyle = isLight ? '#475569' : '#CBD5E1';
    ctx.fillText(line2, bx + tw / 2, by + 23);
    ctx.restore();
  }

  // ── 2. Live L2 Order Book (DOM Ladder) ───────────────────────────────────
  function parseDepthSnapshot(msg, levels = 10) {
    if (!msg || typeof msg !== 'object') return null;
    const rawBids = Array.isArray(msg.bids) ? msg.bids : (Array.isArray(msg.b) ? msg.b : []);
    const rawAsks = Array.isArray(msg.asks) ? msg.asks : (Array.isArray(msg.a) ? msg.a : []);
    const norm = (arr) => arr.slice(0, levels).map((row) => {
      const p = parseFloat(row[0]);
      const q = parseFloat(row[1]);
      return (Number.isFinite(p) && p > 0 && Number.isFinite(q) && q >= 0) ? { p, q } : null;
    }).filter(Boolean);
    const bids = norm(rawBids);
    const asks = norm(rawAsks);
    if (!bids.length || !asks.length) return null;
    const bestBid = bids[0].p;
    const bestAsk = asks[0].p;
    const mid = (bestBid + bestAsk) / 2;
    const spread = Math.max(0, bestAsk - bestBid);
    const spreadBps = mid > 0 ? (spread / mid) * 10000 : 0;
    const bidVol = bids.reduce((s, r) => s + r.q, 0);
    const askVol = asks.reduce((s, r) => s + r.q, 0);
    const totalVol = bidVol + askVol;
    const imbalancePct = totalVol > 0 ? (bidVol / totalVol) * 100 : 50;
    const maxQty = Math.max(...bids.map((r) => r.q), ...asks.map((r) => r.q), 1e-12);
    return {
      bids,
      asks,
      bestBid,
      bestAsk,
      mid,
      spread,
      spreadBps,
      bidVol,
      askVol,
      imbalancePct,
      maxQty,
    };
  }

  function renderOrderBookHtml(snap, fmtPrice, fmtQty) {
    if (!snap) return '<div class="cockpit-empty" style="padding:12px;">Order book unavailable (no live Binance depth stream).</div>';
    const fp = fmtPrice || ((v) => Number(v).toFixed(2));
    const fq = fmtQty || ((v) => Number(v).toFixed(3));
    const asksRev = [...snap.asks].reverse();
    const rowHtml = (r, side) => {
      const w = Math.min(100, (r.q / snap.maxQty) * 100).toFixed(1);
      const bg = side === 'ask' ? 'rgba(242,54,69,0.18)' : 'rgba(8,153,129,0.18)';
      const col = side === 'ask' ? 'var(--bear,#f23645)' : 'var(--bull,#089981)';
      return `<div class="dom-row" style="position:relative;display:flex;justify-content:space-between;padding:1.5px 6px;font-family:var(--font-num,monospace);font-size:0.68rem;font-variant-numeric:tabular-nums;">
        <div style="position:absolute;right:0;top:0;bottom:0;width:${w}%;background:${bg};pointer-events:none;"></div>
        <span style="position:relative;z-index:1;color:${col};font-weight:600;">${_esc(fp(r.p))}</span>
        <span style="position:relative;z-index:1;color:var(--text-1);">${_esc(fq(r.q))}</span>
      </div>`;
    };
    const imbCol = snap.imbalancePct >= 55 ? 'var(--bull,#089981)' : (snap.imbalancePct <= 45 ? 'var(--bear,#f23645)' : 'var(--text-2)');
    return `
      <div style="display:flex;justify-content:space-between;padding:3px 6px;font-size:0.61rem;color:var(--text-2);text-transform:uppercase;letter-spacing:0.04em;border-bottom:1px solid var(--border-subtle);">
        <span>Price</span><span>Size</span>
      </div>
      <div>${asksRev.map((r) => rowHtml(r, 'ask')).join('')}</div>
      <div style="display:flex;justify-content:space-between;align-items:center;padding:4px 6px;margin:2px 0;background:var(--surface-2);border-top:1px solid var(--border-subtle);border-bottom:1px solid var(--border-subtle);font-family:var(--font-num,monospace);font-size:0.68rem;">
        <strong>${_esc(fp(snap.mid))}</strong>
        <span style="color:var(--text-2);font-size:0.62rem;">Spread ${snap.spreadBps.toFixed(1)} bps</span>
      </div>
      <div>${snap.bids.map((r) => rowHtml(r, 'bid')).join('')}</div>
      <div style="padding:5px 6px 2px;font-size:0.62rem;color:var(--text-2);">
        <div style="display:flex;justify-content:space-between;margin-bottom:2px;">
          <span>Bid/Ask Depth</span>
          <strong style="color:${imbCol};">${snap.imbalancePct.toFixed(1)}% Bid</strong>
        </div>
        <div style="height:4px;background:rgba(242,54,69,0.45);border-radius:2px;overflow:hidden;">
          <div style="height:100%;width:${snap.imbalancePct.toFixed(1)}%;background:rgba(8,153,129,0.85);"></div>
        </div>
      </div>`;
  }

  // ── 3. Shared Interactive OHLCV Chart (Forex + Commodities) ──────────────
  function drawOhlcvChart(st, ids, opts) {
    const canvas = document.getElementById(ids.canvas);
    const wrap = document.getElementById(ids.wrap);
    const hud = document.getElementById(ids.hud);
    const meta = document.getElementById(ids.meta);
    if (!canvas || !wrap) return;
    const decFn = opts.decFn || (() => 2);
    const prefix = opts.pricePrefix || '';
    const ctx = canvas.getContext('2d');
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(280, Math.floor(wrap.clientWidth || wrap.getBoundingClientRect().width || 700));
    const H = Math.max(240, Math.floor(wrap.clientHeight || 340));
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);

    const all = st.candles;
    if (!Array.isArray(all) || all.length < 2) {
      ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
      ctx.font = '12px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(opts.emptyText || 'No OHLCV candles available right now.', W / 2, H / 2);
      if (hud) hud.style.display = 'none';
      return;
    }

    if (st.yScale == null) st.yScale = 1.0;
    if (st.yOffset == null) st.yOffset = 0.0;
    const total = all.length;
    const vis = _clamp(st.visBars || 90, Math.min(20, total), total);
    st.panOffset = _clamp(st.panOffset || 0, -24, Math.max(0, total - vis));
    const endIx = total - Math.max(0, st.panOffset);
    const sliceRows = all.slice(Math.max(0, endIx - vis), endIx);
    const o = sliceRows.map((r) => Number(r.open));
    const h = sliceRows.map((r) => Number(r.high));
    const l = sliceRows.map((r) => Number(r.low));
    const c = sliceRows.map((r) => Number(r.close));
    const v = sliceRows.map((r) => Number(r.volume || 0));
    const t = sliceRows.map((r) => new Date(r.timestamp).getTime());
    const n = c.length;
    const ov = st.overlays || { ema: true, tl: true, rr: true, sr: true, ob: true, bb: false, fvg: false, bos: false, vp: false, vwap: false };
    const oscMode = st.oscMode || 'none';
    const hasOsc = oscMode !== 'none';
    const oscH = hasOsc ? Math.max(54, Math.min(82, Math.floor(H * 0.22))) : 0;
    const L = 8, R = 76, T = 14, Btm = 22, plotW = W - L - R;
    const oscBot = H - Btm;
    const oscTop = oscBot - oscH;
    const priceBot = hasOsc ? oscTop - 3 : H - Btm;
    const rightMargin = st.panOffset <= 0 ? _clamp(6 - st.panOffset, 0, 36) : 0;

    let minP = Math.min(...l), maxP = Math.max(...h);
    const baseRng = Math.max(maxP - minP, 1e-8);
    const midP = (minP + maxP) / 2 + st.yOffset * baseRng;
    const halfSpan = ((baseRng * 1.16) / 2) * _clamp(st.yScale, 0.35, 3.5);
    minP = midP - halfSpan; maxP = midP + halfSpan;
    const span = maxP - minP;
    const priceY = (p) => T + ((maxP - p) / span) * (priceBot - T);
    const slotW = plotW / Math.max(1, n + rightMargin);
    const bodyW = Math.max(1.5, Math.min(18, slotW * 0.66));
    st.layout = { W, H, L, R, T, priceBot, oscBot, plotW, slotW, n };
    const dec = decFn(st.symbol, c[n - 1]);

    ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.08)' : 'rgba(148,163,184,0.10)';
    ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
    ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.lineWidth = 1;
    for (let k = 0; k <= 4; k++) {
      const py = T + ((priceBot - T) * k) / 4;
      const pv = maxP - (span * k) / 4;
      ctx.beginPath(); ctx.moveTo(L, py + 0.5); ctx.lineTo(L + plotW, py + 0.5); ctx.stroke();
      ctx.textAlign = 'left'; ctx.fillText(pv.toFixed(dec), L + plotW + 5, py + 3);
    }
    for (let i = 0; i < n; i++) {
      const cx = L + (i + 0.5) * slotW;
      const col = c[i] >= o[i] ? '#089981' : '#F23645';
      ctx.strokeStyle = col; ctx.fillStyle = col;
      ctx.beginPath(); ctx.moveTo(cx, priceY(h[i])); ctx.lineTo(cx, priceY(l[i])); ctx.stroke();
      const yO = priceY(o[i]), yC = priceY(c[i]);
      ctx.fillRect(cx - bodyW / 2, Math.min(yO, yC), bodyW, Math.max(1.2, Math.abs(yC - yO)));
    }

    const bo = root.TradeAIBreakout;
    if (bo && typeof bo.drawBreakoutOverlays === 'function') {
      const slice = { o, h, l, c, v, t };
      const fullCloses = all.slice(0, endIx).map((r) => Number(r.close));
      const tl = bo.detectTrendlineBreakout(slice, 3, 3);
      const tfNorm = st.tf === '1day' ? '1d' : st.tf;
      const mktHint = opts.market || (opts.activeTabId === 'tab-commodity' ? 'COMMODITY' : 'FOREX');
      const livePx = c[n - 1];
      const rawTb = bo.buildTradeBoxLevels(slice, tl, null, {
        fullCloses, strictFilters: true, returnBlocked: true, includeRefLevels: true,
        tf: tfNorm, market: mktHint,
        symbol: st.symbol, currentPrice: livePx, lastCandleTs: t[n >= 2 ? n - 2 : n - 1],
      });
      const tb = (rawTb && typeof bo.validateTradePlanGeometry === 'function' && bo.validateTradePlanGeometry(rawTb, livePx, { symbol: st.symbol, tf: tfNorm }).valid)
        ? rawTb
        : null;
      bo.drawBreakoutOverlays(ctx, { W, H, L, R, T, priceBot, plotW, slotW, n, priceY }, slice, {
        fullCloses, tf: tfNorm, trendline: tl, tradeBox: tb, currentPrice: livePx,
        showRefLevels: true,
        isLight,
        showEma: ov.ema !== false,
        showTrendline: ov.tl !== false,
        showRrBox: ov.rr !== false,
        showSr: ov.sr !== false,
        showOb: ov.ob !== false,
        showBb: Boolean(ov.bb),
        showFvg: Boolean(ov.fvg),
        showBos: Boolean(ov.bos),
        showVp: Boolean(ov.vp),
        showVwap: Boolean(ov.vwap),
      });
      if (hasOsc && typeof bo.drawOscillatorPane === 'function') {
        bo.drawOscillatorPane(ctx, { W, L, R, oscTop, oscBot, plotW, slotW, n }, fullCloses, oscMode, isLight);
      }
    }

    ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
    ctx.font = '9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    [0, Math.floor((n - 1) / 2), n - 1].forEach((idx, k) => {
      if (idx < 0 || idx >= n) return;
      const d = new Date(t[idx]);
      const lbl = (st.tf === '1d' || st.tf === '1day')
        ? d.toISOString().slice(5, 10)
        : d.toLocaleString('en-IN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
      ctx.textAlign = k === 0 ? 'left' : (k === 2 ? 'right' : 'center');
      ctx.fillText(lbl, L + (idx + 0.5) * slotW, H - 6);
    });

    if (hud && st.hoverIx != null && st.hoverIx >= 0 && st.hoverIx < n) {
      const hi = st.hoverIx, cx = L + (hi + 0.5) * slotW;
      ctx.save(); ctx.setLineDash([4, 4]); ctx.strokeStyle = 'rgba(56,189,248,0.5)';
      ctx.beginPath(); ctx.moveTo(cx, T); ctx.lineTo(cx, priceBot); ctx.stroke(); ctx.restore();
      hud.style.display = 'block';
      hud.textContent = `${st.symbol} · O ${o[hi].toFixed(dec)} · H ${h[hi].toFixed(dec)} · L ${l[hi].toFixed(dec)} · C ${c[hi].toFixed(dec)}`;
    } else if (hud) hud.style.display = 'none';

    if (meta) {
      const lastP = c[n - 1], firstP = c[0], chg = firstP > 0 ? ((lastP - firstP) / firstP) * 100 : 0;
      meta.innerHTML = `<span>${n} / ${total} bars${st.panOffset > 0 ? ` (−${st.panOffset})` : ''} · 2D pan · Side Y-zoom · Bottom X-zoom</span><span>Last <strong>${prefix}${lastP.toFixed(dec)}</strong> · <strong class="${chg >= 0 ? 'ob-bull' : 'ob-bear'}">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</strong> · Paper-only</span>`;
    }
    bindOhlcvChartEvents(st, ids, opts);
  }

  function bindOhlcvChartEvents(st, ids, opts) {
    if (st.bound) return;
    const wrap = document.getElementById(ids.wrap);
    const canvas = document.getElementById(ids.canvas);
    if (!wrap || !canvas) return;
    st.bound = true;
    const redraw = () => drawOhlcvChart(st, ids, opts);
    const setCur = (cur) => { wrap.style.cursor = cur; canvas.style.cursor = cur; };
    const hitZone = (e, lay) => {
      if (!lay) return 'plot';
      const rect = canvas.getBoundingClientRect();
      const mx = (e.clientX - rect.left) * (lay.W / Math.max(rect.width, 1));
      const my = (e.clientY - rect.top) * (lay.H / Math.max(rect.height, 1));
      if (mx > lay.L + lay.plotW && my <= lay.priceBot) return 'price-axis';
      if (my > lay.priceBot) return 'time-axis';
      return 'plot';
    };
    let mode = null, sx = 0, sy = 0, sPan = 0, sYOff = 0, sYScale = 1, sBars = 90;
    wrap.addEventListener('wheel', (e) => {
      if (!st.candles.length) return;
      e.preventDefault();
      if (hitZone(e, st.layout) === 'price-axis') {
        st.yScale = _clamp((st.yScale || 1) * (e.deltaY > 0 ? 1.14 : 0.88), 0.35, 3.5);
      } else {
        st.visBars = _clamp(Math.round((st.visBars || 90) * (e.deltaY > 0 ? 1.18 : 0.84)), 20, st.candles.length);
      }
      redraw();
    }, { passive: false });
    wrap.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || !st.candles.length) return;
      mode = hitZone(e, st.layout);
      sx = e.clientX; sy = e.clientY;
      sPan = st.panOffset || 0; sYOff = st.yOffset || 0;
      sYScale = st.yScale || 1; sBars = st.visBars || 90;
      setCur(mode === 'price-axis' ? 'ns-resize' : (mode === 'time-axis' ? 'ew-resize' : 'grabbing'));
    });
    const endDrag = () => { if (!mode) return; mode = null; setCur('grab'); };
    window.addEventListener('mouseup', endDrag);
    window.addEventListener('blur', endDrag);
    wrap.addEventListener('dblclick', (e) => {
      if (hitZone(e, st.layout) === 'price-axis') { st.yScale = 1; st.yOffset = 0; }
      else { st.visBars = 90; st.panOffset = 0; st.yScale = 1; st.yOffset = 0; }
      redraw();
    });
    wrap.addEventListener('mousemove', (e) => {
      const lay = st.layout; if (!lay || !st.candles.length) return;
      if (mode === 'price-axis') { st.yScale = _clamp(sYScale * Math.exp((e.clientY - sy) / 140), 0.35, 3.5); redraw(); return; }
      if (mode === 'time-axis') { st.visBars = _clamp(Math.round(sBars * Math.exp(-(e.clientX - sx) / 180)), 20, st.candles.length); redraw(); return; }
      if (mode === 'plot') {
        const rect = canvas.getBoundingClientRect();
        const barPx = Math.max(2, lay.slotW * (rect.width / Math.max(lay.W, 1)));
        const maxPan = Math.max(0, st.candles.length - Math.min(st.visBars || 90, st.candles.length));
        st.panOffset = _clamp(sPan + Math.round((e.clientX - sx) / barPx), -24, maxPan);
        st.yOffset = _clamp(sYOff + ((e.clientY - sy) / Math.max(60, lay.priceBot - lay.T)) * (st.yScale || 1), -1.6, 1.6);
        st.hoverIx = null;
        redraw();
        return;
      }
      const z = hitZone(e, lay);
      setCur(z === 'price-axis' ? 'ns-resize' : (z === 'time-axis' ? 'ew-resize' : 'grab'));
      const rect = canvas.getBoundingClientRect();
      const idx = _clamp(Math.floor((((e.clientX - rect.left) * (lay.W / Math.max(rect.width, 1))) - lay.L) / lay.slotW), 0, lay.n - 1);
      if (idx !== st.hoverIx) { st.hoverIx = idx; redraw(); }
    });
    wrap.addEventListener('mouseleave', () => { if (st.hoverIx != null) { st.hoverIx = null; redraw(); } });
    window.addEventListener('resize', () => {
      const tab = opts.activeTabId ? document.getElementById(opts.activeTabId) : null;
      if (!tab || tab.classList.contains('active')) redraw();
    });
  }

  const api = {
    computeRulerDelta,
    drawRulerOverlay,
    parseDepthSnapshot,
    renderOrderBookHtml,
    drawOhlcvChart,
    bindOhlcvChartEvents,
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.TradeAIChartEngine = api;
})(typeof window !== 'undefined' ? window : globalThis);
