/* TradeAI PRO — Reusable TradingView-Style Breakout, EMA 50/200, VWAP, S/R & R:R Overlay
 * Strictly paper-only visual analytics; zero lookahead on confirmed pivots.
 */
(function (root) {
  'use strict';

  function _pxDec(v) {
    const n = Math.abs(Number(v));
    if (!Number.isFinite(n) || n === 0) return 2;
    if (n < 0.001) return 8;
    if (n < 0.1) return 5;
    if (n < 10) return 4;
    return 2;
  }

  function fmtPrice(v) {
    if (v == null || !Number.isFinite(Number(v))) return '—';
    const d = _pxDec(v);
    return Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function calcEmaSeries(closes, period) {
    const arr = Array.isArray(closes) ? closes : [];
    const out = new Array(arr.length).fill(null);
    if (arr.length < period || period < 1) return out;
    let sum = 0;
    for (let i = 0; i < period; i++) sum += Number(arr[i] || 0);
    let ema = sum / period;
    out[period - 1] = ema;
    const k = 2 / (period + 1);
    for (let i = period; i < arr.length; i++) {
      ema = Number(arr[i] || 0) * k + ema * (1 - k);
      out[i] = ema;
    }
    return out;
  }

  function calcVwapSeries(ohlc) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const v = (ohlc && ohlc.v) || [];
    const n = Math.min(h.length, l.length, c.length);
    const out = new Array(n).fill(null);
    let cumPV = 0;
    let cumV = 0;
    for (let i = 0; i < n; i++) {
      const tp = (Number(h[i]) + Number(l[i]) + Number(c[i])) / 3;
      const vi = Math.max(0, Number(v[i] || 0));
      cumPV += tp * vi;
      cumV += vi;
      out[i] = cumV > 0 ? cumPV / cumV : null;
    }
    return out;
  }

  function calcAtr14(highs, lows, closes) {
    const n = Math.min(highs.length, lows.length, closes.length);
    if (n < 5) return 0;
    const start = Math.max(1, n - 14);
    let sum = 0;
    let cnt = 0;
    for (let i = start; i < n; i++) {
      const tr = Math.max(
        highs[i] - lows[i],
        Math.abs(highs[i] - closes[i - 1]),
        Math.abs(lows[i] - closes[i - 1])
      );
      if (Number.isFinite(tr)) { sum += tr; cnt++; }
    }
    return cnt > 0 ? sum / cnt : 0;
  }

  function calcVolumeRatio(vols, lookback = 20) {
    const arr = Array.isArray(vols) ? vols : [];
    if (arr.length < 6) return null;
    const lastCompleted = arr[arr.length - 2];
    const base = arr.slice(Math.max(0, arr.length - 2 - lookback), arr.length - 2).filter(x => Number.isFinite(x) && x > 0);
    if (!base.length || !Number.isFinite(lastCompleted)) return null;
    base.sort((a, b) => a - b);
    const med = base[Math.floor(base.length / 2)];
    return med > 0 ? Number((lastCompleted / med).toFixed(2)) : null;
  }

  function detectKeyLevels(ohlc, left = 4, right = 4) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = c.length;
    if (n < left + right + 5) return [];
    const lastCompleted = n - 2;
    const lastPx = c[n - 1];
    const res = [];
    const sup = [];
    for (let i = left; i <= lastCompleted - right; i++) {
      let isH = true;
      let isL = true;
      for (let j = i - left; j <= i + right; j++) {
        if (j === i) continue;
        if (h[j] >= h[i]) isH = false;
        if (l[j] <= l[i]) isL = false;
      }
      if (isH) res.push(h[i]);
      if (isL) sup.push(l[i]);
    }
    const tol = Math.max(1e-9, lastPx * 0.0025);
    const _dedupe = (arr) => {
      const sorted = [...arr].sort((a, b) => a - b);
      const out = [];
      for (const px of sorted) {
        if (!out.length || Math.abs(px - out[out.length - 1]) > tol) out.push(px);
        else out[out.length - 1] = (out[out.length - 1] + px) / 2;
      }
      return out;
    };
    const above = _dedupe(res.filter(p => p > lastPx * 1.001)).slice(0, 2).map(p => ({ price: p, kind: 'RES' }));
    const below = _dedupe(sup.filter(p => p < lastPx * 0.999)).slice(-2).reverse().map(p => ({ price: p, kind: 'SUP' }));
    return [...above, ...below];
  }

  function detectTrendlineBreakout(ohlc, left = 3, right = 3) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = c.length;
    if (n < left + right + 6) return null;

    const lastCompleted = n - 2;
    const pHighs = [];
    const pLows = [];
    for (let i = left; i <= lastCompleted - right; i++) {
      let isH = true;
      let isL = true;
      for (let j = i - left; j <= i + right; j++) {
        if (j === i) continue;
        if (h[j] >= h[i]) isH = false;
        if (l[j] <= l[i]) isL = false;
      }
      if (isH) pHighs.push({ i, p: h[i] });
      if (isL) pLows.push({ i, p: l[i] });
    }

    function _buildLine(pivots, isRes) {
      if (pivots.length < 2) return null;
      const tail = pivots.slice(-6);
      for (let b = tail.length - 1; b >= 1; b--) {
        for (let a = b - 1; a >= 0; a--) {
          const p1 = tail[a];
          const p2 = tail[b];
          if (p2.i - p1.i < 4) continue;
          if (isRes && p2.p >= p1.p) continue;
          if (!isRes && p2.p <= p1.p) continue;
          const slope = (p2.p - p1.p) / (p2.i - p1.i);
          const lineAt = (idx) => p1.p + slope * (idx - p1.i);
          const yNow = lineAt(lastCompleted);
          const yPrev = lineAt(lastCompleted - 1);
          if (!Number.isFinite(yNow) || yNow <= 0) continue;
          let breakIndex = -1;
          for (let k = p2.i + 1; k <= lastCompleted; k++) {
            const lk = lineAt(k);
            if (isRes && c[k] > lk && (k === p2.i + 1 || c[k - 1] <= lineAt(k - 1))) breakIndex = k;
            if (!isRes && c[k] < lk && (k === p2.i + 1 || c[k - 1] >= lineAt(k - 1))) breakIndex = k;
          }
          const broken = isRes ? c[lastCompleted] > yNow : c[lastCompleted] < yNow;
          const recentlyCrossed = isRes ? (c[lastCompleted - 1] <= yPrev && c[lastCompleted] > yNow) : (c[lastCompleted - 1] >= yPrev && c[lastCompleted] < yNow);
          return {
            kind: isRes ? 'DESCENDING_RESISTANCE' : 'ASCENDING_SUPPORT',
            direction: isRes ? 'LONG' : 'SHORT',
            i1: p1.i, p1: p1.p, i2: p2.i, p2: p2.p, slope, lineAt, broken, recentlyCrossed,
            breakIndex: breakIndex >= 0 ? breakIndex : (broken ? lastCompleted : -1),
          };
        }
      }
      return null;
    }

    const res = _buildLine(pHighs, true);
    const sup = _buildLine(pLows, false);
    if (res && res.broken && (!sup || !sup.broken)) return res;
    if (sup && sup.broken && (!res || !res.broken)) return sup;
    if (res && sup) return res.i2 >= sup.i2 ? res : sup;
    return res || sup;
  }

  function buildTradeBoxLevels(ohlc, trendline, obSetup) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    if (c.length < 10) return null;
    const atr = calcAtr14(h, l, c);
    const lastC = c[c.length - 1];

    if (obSetup && obSetup.z_level && obSetup.invalidation && obSetup.primary_target) {
      const dir = String(obSetup.direction || 'BULLISH').toUpperCase() === 'BEARISH' ? 'SHORT' : 'LONG';
      const entry = Number(obSetup.z_level);
      const sl = Number(obSetup.invalidation);
      const tp1 = Number(obSetup.primary_target);
      const risk = Math.abs(entry - sl);
      const reward1 = Math.abs(tp1 - entry);
      if (risk > 0 && reward1 / risk >= 1.49) {
        const tp2 = dir === 'LONG'
          ? entry + Math.max(reward1 * 1.5, risk * 3.0)
          : Math.max(0.000001, entry - Math.max(reward1 * 1.5, risk * 3.0));
        return {
          direction: dir, entry, sl, tp1, tp2,
          entryZoneLow: Number(obSetup.ob_low || entry - risk * 0.15),
          entryZoneHigh: Number(obSetup.ob_high || entry + risk * 0.15),
          rr1: Number((reward1 / risk).toFixed(2)),
          rr2: Number((Math.abs(tp2 - entry) / risk).toFixed(2)),
          atr, source: 'OB_SETUP',
        };
      }
    }

    if (trendline && trendline.broken && atr > 0) {
      const dir = trendline.direction;
      const entry = lastC;
      const risk = Math.max(atr * 1.35, entry * 0.0025);
      const sl = dir === 'LONG' ? entry - risk : entry + risk;
      const tp1 = dir === 'LONG' ? entry + risk * 2.0 : Math.max(0.000001, entry - risk * 2.0);
      const tp2 = dir === 'LONG' ? entry + risk * 3.2 : Math.max(0.000001, entry - risk * 3.2);
      const band = risk * 0.14;
      return {
        direction: dir, entry, sl, tp1, tp2,
        entryZoneLow: entry - band, entryZoneHigh: entry + band,
        rr1: 2.0, rr2: 3.2, atr, source: 'TRENDLINE_BREAKOUT',
      };
    }

    return null;
  }

  function tfDurationMs(tf) {
    const s = String(tf || '1h');
    const map = {
      '1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000, '30m': 1800000,
      '1h': 3600000, '2h': 7200000, '4h': 14400000, '1d': 86400000, '1w': 604800000,
    };
    return map[s] || map[s.toLowerCase()] || 3600000;
  }

  function formatCountdown(tf, nowMs = Date.now()) {
    const dur = tfDurationMs(tf);
    const rem = Math.max(0, dur - (nowMs % dur));
    const totalSec = Math.floor(rem / 1000);
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const pad = (x) => String(x).padStart(2, '0');
    return hrs > 0 ? `${pad(hrs)}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
  }

  function layoutAxisPills(pills, minY, maxY) {
    // Collision-free vertical stacking for right-axis pills (never sandwiches EMA 200 behind LTP)
    const sorted = [...pills].sort((a, b) => a.desiredY - b.desiredY);
    const gap = 2;
    for (let i = 0; i < sorted.length; i++) {
      const p = sorted[i];
      p.h = p.subText ? 26 : 15;
      p.y = Math.max(minY + p.h / 2, Math.min(maxY - p.h / 2, p.desiredY));
    }
    for (let i = 1; i < sorted.length; i++) {
      const prev = sorted[i - 1];
      const cur = sorted[i];
      const minCenter = prev.y + prev.h / 2 + gap + cur.h / 2;
      if (cur.y < minCenter) cur.y = minCenter;
    }
    // Pull back from bottom edge if pushed too low
    if (sorted.length) {
      const last = sorted[sorted.length - 1];
      const overflow = (last.y + last.h / 2) - maxY;
      if (overflow > 0) {
        last.y -= overflow;
        for (let i = sorted.length - 2; i >= 0; i--) {
          const nxt = sorted[i + 1];
          const cur = sorted[i];
          const maxCenter = nxt.y - nxt.h / 2 - gap - cur.h / 2;
          if (cur.y > maxCenter) cur.y = Math.max(minY + cur.h / 2, maxCenter);
        }
      }
    }
    return sorted;
  }

  function _drawAxisPill(ctx, W, R, p) {
    const x = W - R + 2;
    const pw = Math.max(54, R - 4);
    const py = p.y - p.h / 2;
    ctx.fillStyle = p.bg;
    ctx.fillRect(x, py, pw, p.h);
    ctx.fillStyle = p.fg;
    ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textAlign = 'left';
    ctx.fillText(p.text, x + 3, py + 11);
    if (p.subText) {
      ctx.font = '8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = 'rgba(255,255,255,0.92)';
      ctx.fillText(p.subText, x + 3, py + 22);
    }
  }

  function layoutAnnotations(items, minY, maxY, minGap = 13) {
    // Intelligent vertical collision solver: spreads overlapping chart annotations
    // symmetrically while staying strictly clamped inside [minY, maxY].
    if (!Array.isArray(items) || !items.length) return [];
    const sorted = items.map((it) => ({
      ...it,
      targetY: Math.max(minY, Math.min(maxY, Number(it.desiredY))),
      y: Math.max(minY, Math.min(maxY, Number(it.desiredY))),
    })).sort((a, b) => a.targetY - b.targetY);

    for (let i = 1; i < sorted.length; i++) {
      if (sorted[i].y < sorted[i - 1].y + minGap) {
        sorted[i].y = sorted[i - 1].y + minGap;
      }
    }
    const last = sorted[sorted.length - 1];
    if (last.y > maxY) {
      last.y = maxY;
      for (let i = sorted.length - 2; i >= 0; i--) {
        if (sorted[i].y > sorted[i + 1].y - minGap) {
          sorted[i].y = sorted[i + 1].y - minGap;
        }
      }
    }
    if (sorted[0].y < minY) {
      sorted[0].y = minY;
      for (let i = 1; i < sorted.length; i++) {
        if (sorted[i].y < sorted[i - 1].y + minGap) {
          sorted[i].y = Math.min(maxY, sorted[i - 1].y + minGap);
        }
      }
    }
    return sorted;
  }

  function detectOrderBlockZones(ohlc, lookback = 55) {
    // Lightweight completed-bar SMC Order Block detector (last opposite-color candle
    // prior to a displacement break of the preceding 4-bar swing high/low; zero lookahead).
    const o = (ohlc && ohlc.o) || [];
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = c.length;
    if (n < 12) return [];
    const lastCompleted = n - 2;
    const startIdx = Math.max(4, lastCompleted - lookback);
    const atr = calcAtr14(h, l, c) || Math.abs(c[lastCompleted] * 0.005);
    const zones = [];
    for (let i = lastCompleted - 2; i >= startIdx; i--) {
      const dispMove = Math.abs(c[i + 2] - o[i + 1]);
      if (dispMove < atr * 1.15) continue;
      // Bullish OB: bearish candle followed by strong bullish break above prior 4-bar high
      if (c[i] < o[i] && c[i + 2] > Math.max(...h.slice(Math.max(0, i - 4), i))) {
        const invalidated = l.slice(i + 2, lastCompleted + 1).some((px) => px < l[i]);
        if (!invalidated) {
          zones.push({ kind: 'BULL_OB', low: l[i], high: Math.max(o[i], c[i]), startIx: i });
          if (zones.filter((z) => z.kind === 'BULL_OB').length >= 1) continue;
        }
      }
      // Bearish OB: bullish candle followed by strong bearish break below prior 4-bar low
      if (c[i] > o[i] && c[i + 2] < Math.min(...l.slice(Math.max(0, i - 4), i))) {
        const invalidated = h.slice(i + 2, lastCompleted + 1).some((px) => px > h[i]);
        if (!invalidated) {
          zones.push({ kind: 'BEAR_OB', low: Math.min(o[i], c[i]), high: h[i], startIx: i });
        }
      }
      if (zones.length >= 2) break;
    }
    return zones.slice(0, 2);
  }

  function _drawLabelChip(ctx, text, x, y, anchorY, fg, bg, borderCol, align = 'left') {
    ctx.font = 'bold 9px ui-monospace, SFMono-Regular, Menlo, monospace';
    const tw = ctx.measureText(text).width;
    const h = 12;
    const bx = align === 'right' ? x - tw - 6 : x;
    const by = y - h + 2.5;
    if (Math.abs(y - 2 - anchorY) >= 5) {
      ctx.strokeStyle = borderCol;
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      if (align === 'right') {
        ctx.moveTo(bx + tw + 6, y - 3);
        ctx.lineTo(x + 6, anchorY);
      } else {
        ctx.moveTo(bx, y - 3);
        ctx.lineTo(Math.max(0, bx - 4), anchorY);
      }
      ctx.stroke();
    }
    ctx.fillStyle = bg;
    ctx.fillRect(bx, by, tw + 6, h);
    ctx.strokeStyle = borderCol;
    ctx.lineWidth = 0.7;
    ctx.strokeRect(bx + 0.35, by + 0.35, tw + 5.3, h - 0.7);
    ctx.fillStyle = fg;
    ctx.textAlign = 'left';
    ctx.fillText(text, bx + 3, y);
  }

  function drawBreakoutOverlays(ctx, layout, slice, opts = {}) {
    if (!ctx || !layout || !slice || !slice.c || slice.c.length < 2) return;
    const { W, L, R, T, priceBot, plotW, slotW, n, priceY } = layout;
    const { c } = slice;
    const showEma = opts.showEma !== false;
    const showTrendline = opts.showTrendline !== false;
    const showRrBox = opts.showRrBox !== false;
    const showSr = Boolean(opts.showSr);
    const showOb = opts.showOb !== false;
    const showVwap = Boolean(opts.showVwap);
    const isLight = Boolean(opts.isLight);
    const tf = opts.tf || '15m';
    const chipBg = isLight ? 'rgba(255,255,255,0.95)' : 'rgba(11,18,32,0.90)';
    const legendTopY = T + 22;
    const minLblY = legendTopY + 8;
    const maxLblY = priceBot - 6;

    ctx.save();
    ctx.beginPath();
    ctx.rect(L, T, plotW, priceBot - T);
    ctx.clip();

    // Collect left-lane annotations (S/R + Order Blocks) and right-lane annotations (TP2, TP1, Entry, SL, TRAIL)
    const leftQueue = [];
    const rightQueue = [];

    // 0. Confirmed Swing S/R Horizontal Key Levels
    const srLevels = showSr ? detectKeyLevels(slice, 4, 4) : [];
    for (const lv of srLevels) {
      const yLv = priceY(lv.price);
      if (yLv < T || yLv > priceBot) continue;
      const isRes = lv.kind === 'RES';
      ctx.strokeStyle = isRes ? (isLight ? 'rgba(220,38,38,0.34)' : 'rgba(248,113,113,0.40)') : (isLight ? 'rgba(22,163,74,0.34)' : 'rgba(74,222,128,0.40)');
      ctx.setLineDash([4, 4]);
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(L, yLv); ctx.lineTo(L + plotW, yLv); ctx.stroke();
      ctx.setLineDash([]);
      leftQueue.push({
        desiredY: yLv,
        anchorY: yLv,
        text: `${lv.kind} ${fmtPrice(lv.price)}`,
        fg: isRes ? (isLight ? '#991B1B' : '#FCA5A5') : (isLight ? '#14532D' : '#86EFAC'),
        border: isRes ? 'rgba(239,68,68,0.45)' : 'rgba(22,163,74,0.45)',
      });
    }

    // 0b. Order Block Zones (SMC) — subtle shaded zone + left-lane label
    const obZones = showOb ? detectOrderBlockZones(slice) : [];
    for (const z of obZones) {
      const x1 = L + z.startIx * slotW;
      const yTop = priceY(z.high);
      const yBot = priceY(z.low);
      const zh = Math.max(4, yBot - yTop);
      const isBull = z.kind === 'BULL_OB';
      ctx.fillStyle = isBull ? (isLight ? 'rgba(22,163,74,0.10)' : 'rgba(22,163,74,0.14)') : (isLight ? 'rgba(220,38,38,0.10)' : 'rgba(239,68,68,0.14)');
      ctx.fillRect(x1, yTop, L + plotW - x1, zh);
      ctx.strokeStyle = isBull ? 'rgba(22,163,74,0.52)' : 'rgba(239,68,68,0.52)';
      ctx.lineWidth = 1;
      ctx.strokeRect(x1 + 0.5, yTop + 0.5, Math.max(1, L + plotW - x1 - 1), Math.max(2, zh - 1));
      const midY = Math.max(T + 4, Math.min(priceBot - 4, yTop + zh / 2 + 2));
      leftQueue.push({
        desiredY: midY,
        anchorY: midY,
        text: isBull ? `BULL OB ${fmtPrice(z.low)}–${fmtPrice(z.high)}` : `BEAR OB ${fmtPrice(z.low)}–${fmtPrice(z.high)}`,
        fg: isBull ? (isLight ? '#15803D' : '#86EFAC') : (isLight ? '#B91C1C' : '#FCA5A5'),
        border: isBull ? 'rgba(22,163,74,0.55)' : 'rgba(239,68,68,0.55)',
      });
    }

    // 1. Position Tool R:R Overlay Box
    const box = showRrBox ? opts.tradeBox : null;
    if (box) {
      const startIx = Math.max(Math.floor(n * 0.55), n - 26);
      const xStart = L + startIx * slotW;
      const boxW = Math.max(44, L + plotW - xStart - 2);
      const yEntry = priceY(box.entry);
      const ySl = priceY(box.sl);
      const yTp1 = priceY(box.tp1);
      const yTp2 = priceY(box.tp2);
      const yBandTop = priceY(box.entryZoneHigh);
      const yBandBot = priceY(box.entryZoneLow);

      ctx.fillStyle = 'rgba(22, 163, 74, 0.14)';
      ctx.fillRect(xStart, Math.min(yEntry, yTp2), boxW, Math.abs(yTp2 - yEntry));
      ctx.strokeStyle = 'rgba(22, 163, 74, 0.78)';
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(xStart, yTp2); ctx.lineTo(xStart + boxW, yTp2); ctx.stroke();

      ctx.strokeStyle = 'rgba(74, 222, 128, 0.85)';
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(xStart, yTp1); ctx.lineTo(xStart + boxW, yTp1); ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = 'rgba(239, 68, 68, 0.15)';
      ctx.fillRect(xStart, Math.min(yEntry, ySl), boxW, Math.abs(ySl - yEntry));
      ctx.strokeStyle = 'rgba(239, 68, 68, 0.80)';
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(xStart, ySl); ctx.lineTo(xStart + boxW, ySl); ctx.stroke();

      ctx.fillStyle = 'rgba(41, 98, 255, 0.20)';
      ctx.fillRect(L + Math.max(0, startIx - 14) * slotW, Math.min(yBandTop, yBandBot), plotW - Math.max(0, startIx - 14) * slotW, Math.max(3, Math.abs(yBandBot - yBandTop)));
      ctx.strokeStyle = 'rgba(91, 141, 239, 0.82)';
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(xStart, yEntry); ctx.lineTo(xStart + boxW, yEntry); ctx.stroke();

      const trailVal = (opts.trailingSl != null && Number.isFinite(Number(opts.trailingSl))) ? Number(opts.trailingSl) : null;
      const trailMatchesSl = trailVal != null && Math.abs(trailVal - box.sl) <= Math.max(1e-9, Math.abs(box.sl) * 0.0001);
      const compact = plotW < 340;
      rightQueue.push(
        { desiredY: yTp2 + 2, anchorY: yTp2, text: compact ? `TP2 ${fmtPrice(box.tp2)}` : `TP2 ${fmtPrice(box.tp2)} (1:${box.rr2})`, fg: isLight ? '#14532D' : '#4ADE80', border: 'rgba(22,163,74,0.55)' },
        { desiredY: yTp1 + 2, anchorY: yTp1, text: compact ? `TP1 ${fmtPrice(box.tp1)}` : `TP1 ${fmtPrice(box.tp1)} (1:${box.rr1})`, fg: isLight ? '#14532D' : '#86EFAC', border: 'rgba(22,163,74,0.45)' },
        { desiredY: ySl + 2, anchorY: ySl, text: trailMatchesSl ? `SL/TRL ${fmtPrice(box.sl)}` : `SL ${fmtPrice(box.sl)}`, fg: trailMatchesSl ? (isLight ? '#B45309' : '#FBBF24') : (isLight ? '#991B1B' : '#FCA5A5'), border: trailMatchesSl ? 'rgba(245,158,11,0.58)' : 'rgba(239,68,68,0.55)' },
      );
    }

    const _drawCurve = (series, color, dash = []) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.75;
      ctx.setLineDash(dash);
      ctx.beginPath();
      let started = false;
      let lastVal = null;
      for (let i = 0; i < n; i++) {
        const val = series[i];
        if (val == null || !Number.isFinite(val)) continue;
        const x = L + (i + 0.5) * slotW;
        const y = priceY(val);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
        lastVal = val;
      }
      if (started) ctx.stroke();
      ctx.setLineDash([]);
      return lastVal;
    };

    let lastVwap = null;
    if (showVwap) lastVwap = _drawCurve(calcVwapSeries(slice), '#A855F7', [3, 2]);

    let lastEma50 = null;
    let lastEma200 = null;
    if (showEma) {
      const fullCloses = (opts.fullCloses && opts.fullCloses.length >= c.length) ? opts.fullCloses : c;
      const offset = fullCloses.length - c.length;
      lastEma50 = _drawCurve(calcEmaSeries(fullCloses, 50).slice(offset), '#EF4444');
      lastEma200 = _drawCurve(calcEmaSeries(fullCloses, 200).slice(offset), '#2962FF');
    }

    // 3. Auto-drawn Trendline Breakout
    const tl = showTrendline ? opts.trendline : null;
    if (tl) {
      const endIx = Math.min(n - 1, Math.max(tl.i2 + 6, n - 1));
      const x1 = L + (tl.i1 + 0.5) * slotW;
      const y1 = priceY(tl.p1);
      const x2 = L + (endIx + 0.5) * slotW;
      const y2 = priceY(tl.lineAt(endIx));
      ctx.strokeStyle = tl.broken ? (isLight ? '#0F172A' : '#F8FAFC') : (isLight ? 'rgba(15,23,42,0.65)' : 'rgba(226, 232, 240, 0.72)');
      ctx.lineWidth = tl.broken ? 2.2 : 1.5;
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      ctx.fillStyle = isLight ? '#0F172A' : '#F8FAFC';
      ctx.beginPath(); ctx.arc(x1, y1, 2.8, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(L + (tl.i2 + 0.5) * slotW, priceY(tl.p2), 2.8, 0, Math.PI * 2); ctx.fill();
    }

    // Dashed amber Trailing SL line from active tracked paper alert
    if (opts.trailingSl != null && Number.isFinite(Number(opts.trailingSl))) {
      const trNum = Number(opts.trailingSl);
      const yTr = priceY(trNum);
      ctx.strokeStyle = '#F59E0B';
      ctx.setLineDash([5, 3]);
      ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.moveTo(L, yTr); ctx.lineTo(L + plotW, yTr); ctx.stroke();
      ctx.setLineDash([]);
      const dupBoxSl = box && Math.abs(trNum - box.sl) <= Math.max(1e-9, Math.abs(box.sl) * 0.0001);
      if (!dupBoxSl) {
        rightQueue.push({ desiredY: yTr + 2, anchorY: yTr, text: `TRAIL ${fmtPrice(trNum)}`, fg: isLight ? '#B45309' : '#FBBF24', border: 'rgba(245,158,11,0.58)' });
      }
    }

    // Intelligent collision-free rendering for both left-lane & right-lane labels
    const leftPlaced = layoutAnnotations(leftQueue, minLblY, maxLblY, 15);
    for (const it of leftPlaced) {
      _drawLabelChip(ctx, it.text, L + 5, it.y, it.anchorY, it.fg, chipBg, it.border, 'left');
    }
    const rightPlaced = layoutAnnotations(rightQueue, minLblY, maxLblY, 15);
    for (const it of rightPlaced) {
      _drawLabelChip(ctx, it.text, L + plotW - 10, it.y, it.anchorY, it.fg, chipBg, it.border, 'right');
    }

    // Live dashed horizontal LTP guide line
    const lastC = c[n - 1];
    const yLtp = priceY(lastC);
    const ltpBull = c[n - 1] >= (slice.o ? slice.o[n - 1] : lastC);
    ctx.strokeStyle = ltpBull ? 'rgba(22,163,74,0.52)' : 'rgba(239,68,68,0.52)';
    ctx.setLineDash([3, 3]);
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(L, yLtp); ctx.lineTo(L + plotW, yLtp); ctx.stroke();
    ctx.setLineDash([]);

    ctx.restore();

    // Collision-free Right-Axis Callout Pills
    const pillSpecs = [
      { desiredY: yLtp, text: fmtPrice(lastC), bg: ltpBull ? '#16A34A' : '#DC2626', fg: '#FFFFFF', subText: formatCountdown(tf) },
    ];
    if (showEma && lastEma50 != null) pillSpecs.push({ desiredY: priceY(lastEma50), text: fmtPrice(lastEma50), bg: '#DC2626', fg: '#FFFFFF' });
    if (showEma && lastEma200 != null) pillSpecs.push({ desiredY: priceY(lastEma200), text: fmtPrice(lastEma200), bg: '#2962FF', fg: '#FFFFFF' });
    if (showVwap && lastVwap != null) pillSpecs.push({ desiredY: priceY(lastVwap), text: fmtPrice(lastVwap), bg: '#7C3AED', fg: '#FFFFFF' });
    for (const p of layoutAxisPills(pillSpecs, T + 2, priceBot - 2)) {
      _drawAxisPill(ctx, W, R, p);
    }

    // Top-left compact legend with solid backdrop pill so candles/labels never bleed through
    const tags = [];
    if (showEma) {
      tags.push(['EMA 50', isLight ? '#DC2626' : '#EF4444']);
      tags.push(['EMA 200', isLight ? '#2563EB' : '#5B8DEF']);
      if (lastEma50 != null && lastEma200 != null) {
        tags.push([lastEma50 >= lastEma200 ? 'BULL' : 'BEAR', lastEma50 >= lastEma200 ? (isLight ? '#15803D' : '#4ADE80') : (isLight ? '#B91C1C' : '#F87171')]);
      }
    }
    if (showOb && obZones.length) tags.push([`OB:${obZones.length}`, isLight ? '#1D4ED8' : '#93C5FD']);
    if (showVwap && lastVwap != null) tags.push(['VWAP', '#A855F7']);
    if (tl) tags.push([tl.broken ? `TL BREAK (${tl.direction})` : 'TL', isLight ? '#0F172A' : '#F8FAFC']);
    const volRatio = slice.v ? calcVolumeRatio(slice.v, 20) : null;
    if (volRatio != null && volRatio >= 1.5) tags.push([`VOL ${volRatio}x`, '#F59E0B']);
    if (tags.length) {
      ctx.font = 'bold 9px Inter, sans-serif';
      let totalW = 6;
      for (const [label] of tags) totalW += ctx.measureText(label).width + 10;
      ctx.fillStyle = isLight ? 'rgba(255,255,255,0.88)' : 'rgba(11,18,32,0.82)';
      ctx.fillRect(L + 3, T + 2, Math.min(plotW - 6, totalW), 15);
      let lx = L + 7;
      ctx.textAlign = 'left';
      for (const [label, col] of tags) {
        const tw = ctx.measureText(label).width;
        if (lx + tw > L + plotW - 6) break;
        ctx.fillStyle = col;
        ctx.fillText(label, lx, T + 12.5);
        lx += tw + 10;
      }
    }
  }

  const api = {
    fmtPrice,
    calcEmaSeries,
    calcVwapSeries,
    calcAtr14,
    calcVolumeRatio,
    detectKeyLevels,
    detectOrderBlockZones,
    detectTrendlineBreakout,
    buildTradeBoxLevels,
    formatCountdown,
    layoutAxisPills,
    layoutAnnotations,
    drawBreakoutOverlays,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  root.TradeAIBreakout = api;
})(typeof window !== 'undefined' ? window : globalThis);
