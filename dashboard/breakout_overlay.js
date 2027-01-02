/* TradeAI PRO — Reusable TradingView-Style Breakout, EMA 50/200, VWAP, S/R & R:R Overlay
 * Strictly paper-only visual analytics; zero lookahead on confirmed pivots.
 */
(function (root) {
  'use strict';

  let _chartEdgeCfg = {
    version: '1.0.0',
    min_sample_for_veto: 30,
    buckets: {
      'CRYPTO:15m': { market: 'CRYPTO', timeframe: '15m', strategy: 'TRENDLINE_BREAKOUT', period: '2026-12-04 -> 2026-12-30', total_cost_bps_rt: 34.0, fees_bps_rt: 20.0, spread_bps_rt: 4.0, slippage_bps_rt: 10.0, n: 63, wr_pct: 46.0, expectancy_r: -0.138, total_r: -8.67, profit_factor: 0.79, max_dd_r: 18.04, sample_tier: 'LOW_CONFIDENCE', veto_no_trade: true, vol_ge_125: { n: 31, expectancy_r: -0.419, profit_factor: 0.42 } },
      'CRYPTO:1h': { market: 'CRYPTO', timeframe: '1h', strategy: 'TRENDLINE_BREAKOUT', period: '2026-09-17 -> 2026-12-30', total_cost_bps_rt: 34.0, fees_bps_rt: 20.0, spread_bps_rt: 4.0, slippage_bps_rt: 10.0, n: 41, wr_pct: 26.8, expectancy_r: -0.601, total_r: -24.65, profit_factor: 0.26, max_dd_r: 24.95, sample_tier: 'LOW_CONFIDENCE', veto_no_trade: true, vol_ge_125: { n: 21, expectancy_r: -0.511, profit_factor: 0.32 } },
      'CRYPTO:4h': { market: 'CRYPTO', timeframe: '4h', strategy: 'TRENDLINE_BREAKOUT', period: '2026-01-31 -> 2026-12-30', total_cost_bps_rt: 34.0, fees_bps_rt: 20.0, spread_bps_rt: 4.0, slippage_bps_rt: 10.0, n: 46, wr_pct: 45.7, expectancy_r: -0.107, total_r: -4.92, profit_factor: 0.78, max_dd_r: 9.03, sample_tier: 'LOW_CONFIDENCE', veto_no_trade: true, vol_ge_125: { n: 25, expectancy_r: -0.124, profit_factor: 0.7 } },
      'CRYPTO:1d': { market: 'CRYPTO', timeframe: '1d', strategy: 'TRENDLINE_BREAKOUT', period: '2023-09-17 -> 2026-12-29', total_cost_bps_rt: 34.0, fees_bps_rt: 20.0, spread_bps_rt: 4.0, slippage_bps_rt: 10.0, n: 35, wr_pct: 57.1, expectancy_r: 0.151, total_r: 5.29, profit_factor: 1.42, max_dd_r: 2.66, sample_tier: 'LOW_CONFIDENCE', veto_no_trade: false, vol_ge_125: { n: 9, expectancy_r: -0.267, profit_factor: 0.44 } },
    },
  };

  function setChartEdgeStats(cfg) {
    if (cfg && typeof cfg === 'object' && cfg.buckets && typeof cfg.buckets === 'object') {
      _chartEdgeCfg = cfg;
    }
  }

  function getChartBacktestEdge(market, tf, strategy = 'TRENDLINE_BREAKOUT') {
    const mktU = _normSlTpMarket(market || 'CRYPTO');
    const tfC = String(tf || '').trim().toLowerCase();
    const stratU = String(strategy || 'TRENDLINE_BREAKOUT').trim().toUpperCase();
    const row = _chartEdgeCfg && _chartEdgeCfg.buckets ? _chartEdgeCfg.buckets[`${mktU}:${tfC}`] : null;
    if (!row || String(row.strategy || 'TRENDLINE_BREAKOUT').toUpperCase() !== stratU) return null;
    const minN = Number((_chartEdgeCfg && _chartEdgeCfg.min_sample_for_veto) || 30);
    const nVal = Number(row.n || 0);
    const expR = row.expectancy_r != null ? Number(row.expectancy_r) : null;
    return {
      ...row,
      min_sample_for_veto: minN,
      veto_no_trade: Boolean(nVal >= minN && expR != null && expR < 0),
    };
  }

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

  function calcRsi14(closes) {
    const arr = Array.isArray(closes) ? closes : [];
    if (arr.length < 15) return null;
    let avgG = 0, avgL = 0;
    for (let i = 1; i <= 14; i++) {
      const d = Number(arr[i]) - Number(arr[i - 1]);
      if (d > 0) avgG += d;
      else avgL -= d;
    }
    avgG /= 14;
    avgL /= 14;
    for (let i = 15; i < arr.length; i++) {
      const d = Number(arr[i]) - Number(arr[i - 1]);
      avgG = (avgG * 13 + (d > 0 ? d : 0)) / 14;
      avgL = (avgL * 13 + (d < 0 ? -d : 0)) / 14;
    }
    if (avgL === 0) return 100;
    return Number((100 - 100 / (1 + avgG / avgL)).toFixed(1));
  }

  function classifyRegime(ohlc, fullCloses) {
    const c = (Array.isArray(fullCloses) && fullCloses.length >= 25) ? fullCloses : ((ohlc && ohlc.c) || []);
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    if (c.length < 20) return 'UNKNOWN';
    const last = Number(c[c.length - 1]);
    const atr = calcAtr14(h, l, (ohlc && ohlc.c) || c);
    const atrPct = last > 0 ? (atr / last) * 100 : 0;
    if (atrPct >= 3.0) return 'HIGH_VOLATILITY';
    const e20 = calcEmaSeries(c, 20);
    const e50 = calcEmaSeries(c, 50);
    const v20 = e20[e20.length - 1];
    const v50 = e50[e50.length - 1];
    if (v20 != null && v50 != null && last > 0) {
      const sepPct = Math.abs(v20 - v50) / last * 100;
      if (sepPct >= 0.65) return 'TRENDING';
      if (sepPct < 0.25 && atrPct < 1.2) return 'CHOPPY';
    }
    return 'RANGING';
  }

  function detectChartPatternsClient(ohlc) {
    const o = (ohlc && ohlc.o) || [];
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = Math.min(o.length, h.length, l.length, c.length);
    const out = { patterns: [], supDefenses: 0, resRejections: 0 };
    if (n < 20) return out;
    const end = n - 2; // last completed bar
    const atr = calcAtr14(h.slice(0, end + 1), l.slice(0, end + 1), c.slice(0, end + 1));
    if (atr <= 0) return out;
    const lastC = Number(c[end]);
    const tol = Math.max(atr * 0.65, lastC * 0.004);
    const pHi = [], pLo = [];
    for (let i = Math.max(2, end - 70); i <= end - 2; i++) {
      let isH = true, isL = true;
      for (let j = i - 2; j <= i + 2; j++) {
        if (j === i) continue;
        if (h[j] >= h[i]) isH = false;
        if (l[j] <= l[i]) isL = false;
      }
      if (isH) pHi.push({ i, p: Number(h[i]) });
      if (isL) pLo.push({ i, p: Number(l[i]) });
    }
    if (pLo.length >= 2) {
      const a = pLo[pLo.length - 2], b = pLo[pLo.length - 1];
      if (b.i - a.i >= 5 && Math.abs(a.p - b.p) <= tol) {
        out.patterns.push({ code: 'DBOT', name: 'DOUBLE_BOTTOM', bias: 'BULLISH' });
      }
    }
    if (pHi.length >= 2) {
      const a = pHi[pHi.length - 2], b = pHi[pHi.length - 1];
      if (b.i - a.i >= 5 && Math.abs(a.p - b.p) <= tol) {
        out.patterns.push({ code: 'DTOP', name: 'DOUBLE_TOP', bias: 'BEARISH' });
      }
    }
    const win = Math.min(20, end + 1);
    const rHi = Math.max(...h.slice(end + 1 - win, end + 1));
    const rLo = Math.min(...l.slice(end + 1 - win, end + 1));
    if ((rHi - rLo) <= atr * 3.2 || (lastC > 0 && ((rHi - rLo) / lastC) * 100 <= 1.25)) {
      out.patterns.push({ code: 'RANGE', name: 'CONSOLIDATION_RANGE', bias: 'NEUTRAL' });
    }
    const wStart = Math.max(0, end - 13);
    const wLo = Math.min(...l.slice(wStart, end + 1));
    const wHi = Math.max(...h.slice(wStart, end + 1));
    const buf = atr * 0.35;
    for (let k = wStart; k <= end; k++) {
      const rk = h[k] - l[k];
      if (rk <= 0) continue;
      if (l[k] <= wLo + buf && (Math.min(o[k], c[k]) - l[k]) / rk >= 0.35) out.supDefenses++;
      if (h[k] >= wHi - buf && (h[k] - Math.max(o[k], c[k])) / rk >= 0.35) out.resRejections++;
    }
    return out;
  }

  function evaluateSignalQuality(ohlc, trendline, opts = {}) {
    // Empirically tuned on 1000-bar Crypto 1H + NSE 1D ablation:
    //   HARD BLOCKERS (default): NO_CHOPPY (+0.014R -> +0.068R, MaxDD -30% on Crypto 1H; neutral on NSE 1D)
    //                            RSI 28..72 exhaustion guard.
    //   ADVISORY WARNINGS (default, hard-block only when opts.strictAll === true):
    //                            EMA200 alignment, 0.15xATR buffer, 1.25x volume
    //                            (raw pivot trendline breakouts include early reversals where hard EMA200 hurt EV).
    const c = (ohlc && ohlc.c) || [];
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const v = (ohlc && ohlc.v) || [];
    const fullCloses = (Array.isArray(opts.fullCloses) && opts.fullCloses.length >= c.length) ? opts.fullCloses : c;
    const minVolRatio = opts.minVolRatio != null ? Number(opts.minVolRatio) : 1.25;
    const minBufAtr = opts.minBufferAtr != null ? Number(opts.minBufferAtr) : 0.15;
    const strictAll = Boolean(opts.strictAll);
    const regime = classifyRegime(ohlc, fullCloses);
    const checks = [];
    const blockers = [];
    const warnings = [];

    if (!trendline || !trendline.broken) {
      return { passed: false, status: 'NO_BREAKOUT', regime, checks, blockers: ['No confirmed trendline breakout.'], warnings };
    }
    const dir = trendline.direction;
    const lastIdx = c.length - 2 >= 0 ? c.length - 2 : c.length - 1;
    const closePx = Number(c[lastIdx]);
    const atr = calcAtr14(h, l, c);

    // 1. EMA 200 trend context (advisory unless strictAll=true)
    const ema200Arr = fullCloses.length >= 200 ? calcEmaSeries(fullCloses, 200) : null;
    const ema200 = ema200Arr ? ema200Arr[ema200Arr.length - 1] : null;
    if (ema200 != null && Number.isFinite(ema200)) {
      const ok = dir === 'LONG' ? closePx >= ema200 : closePx <= ema200;
      checks.push({ key: 'ema200', label: 'EMA200', ok, advisory: !ok && !strictAll, detail: `${fmtPrice(ema200)}` });
      if (!ok) {
        const msg = `Counter-trend (${dir} vs EMA200 ${fmtPrice(ema200)})`;
        if (strictAll) blockers.push(msg); else warnings.push(msg);
      }
    } else {
      checks.push({ key: 'ema200', label: 'EMA200', ok: null, detail: '<200 bars' });
    }

    // 2. ATR close buffer past trendline (advisory unless strictAll=true)
    const tlPx = Number(trendline.lineAt(lastIdx));
    const dist = dir === 'LONG' ? (closePx - tlPx) : (tlPx - closePx);
    const bufAtr = atr > 0 ? dist / atr : 0;
    const bufOk = atr > 0 && bufAtr >= minBufAtr;
    checks.push({ key: 'buffer', label: 'Buffer', ok: bufOk, advisory: !bufOk && !strictAll, detail: `${bufAtr.toFixed(2)} ATR` });
    if (!bufOk) {
      const msg = `Tight break buffer (${bufAtr.toFixed(2)} ATR < ${minBufAtr})`;
      if (strictAll) blockers.push(msg); else warnings.push(msg);
    }

    // 3. Volume confirmation (advisory unless strictAll=true)
    const volRatio = v.length >= 6 ? calcVolumeRatio(v, 20) : null;
    if (volRatio != null) {
      const volOk = volRatio >= minVolRatio;
      checks.push({ key: 'volume', label: 'Vol', ok: volOk, advisory: !volOk && !strictAll, detail: `${volRatio.toFixed(2)}x` });
      if (!volOk) {
        const msg = `Low volume (${volRatio.toFixed(2)}x < ${minVolRatio}x)`;
        if (strictAll) blockers.push(msg); else warnings.push(msg);
      }
    } else {
      checks.push({ key: 'volume', label: 'Vol', ok: null, detail: 'n/a' });
    }

    // 4. RSI exhaustion guard (hard blocker)
    const rsi = calcRsi14(fullCloses);
    if (rsi != null) {
      const rsiOk = dir === 'LONG' ? rsi <= 72 : rsi >= 28;
      checks.push({ key: 'rsi', label: 'RSI', ok: rsiOk, detail: `${rsi.toFixed(1)}` });
      if (!rsiOk) blockers.push(dir === 'LONG' ? `Overbought exhaustion (RSI ${rsi.toFixed(1)} > 72)` : `Oversold exhaustion (RSI ${rsi.toFixed(1)} < 28)`);
    }

    // 5. Regime sanity — NO_CHOPPY (hard blocker proven by replay ablation)
    if (regime === 'CHOPPY' && opts.blockChoppy !== false) {
      checks.push({ key: 'regime', label: 'Regime', ok: false, detail: 'CHOPPY' });
      blockers.push('Market regime is CHOPPY');
    } else {
      checks.push({ key: 'regime', label: 'Regime', ok: true, detail: regime });
    }

    // 6. Stale trendline break check (advisory warning when break happened > 6 bars ago)
    const barsSinceBreak = (trendline.breakIndex >= 0 && lastIdx >= trendline.breakIndex) ? (lastIdx - trendline.breakIndex) : 0;
    if (barsSinceBreak > 6) {
      checks.push({ key: 'fresh', label: 'BreakAge', ok: false, advisory: true, detail: `${barsSinceBreak}b old` });
      warnings.push(`Stale breakout (${barsSinceBreak} bars ago — avoid chasing late)`);
    }

    // 7. Chart pattern & wick-defense conflict warnings (never widens SL or hides NO_TRADE)
    const patInfo = detectChartPatternsClient(ohlc);
    if (dir === 'SHORT' && patInfo.supDefenses >= 3) {
      checks.push({ key: 'sup_def', label: 'Wicks', ok: false, advisory: true, detail: `${patInfo.supDefenses}× sup` });
      warnings.push(`SHORT into ${patInfo.supDefenses} repeated lower-wick support defenses`);
    } else if (dir === 'LONG' && patInfo.resRejections >= 3) {
      checks.push({ key: 'res_rej', label: 'Wicks', ok: false, advisory: true, detail: `${patInfo.resRejections}× res` });
      warnings.push(`LONG into ${patInfo.resRejections} repeated upper-wick resistance rejections`);
    }
    const oppPat = patInfo.patterns.find((p) => (dir === 'SHORT' && p.bias === 'BULLISH') || (dir === 'LONG' && p.bias === 'BEARISH'));
    if (oppPat) {
      checks.push({ key: 'pattern', label: 'Pattern', ok: false, advisory: true, detail: oppPat.code });
      warnings.push(`${dir} opposes ${oppPat.name} chart pattern`);
    }
    if (patInfo.patterns.some((p) => p.code === 'RANGE')) {
      checks.push({ key: 'range', label: 'Range', ok: false, advisory: true, detail: 'CHOP BOX' });
      warnings.push('Price inside tight consolidation range (fakeout risk)');
    }

    return {
      passed: blockers.length === 0,
      status: blockers.length === 0 ? 'FILTER_PASS' : 'FILTER_BLOCKED',
      regime,
      rsi,
      volRatio,
      bufAtr: Number(bufAtr.toFixed(2)),
      barsSinceBreak,
      patterns: patInfo.patterns,
      supDefenses: patInfo.supDefenses,
      resRejections: patInfo.resRejections,
      checks,
      blockers,
      warnings,
    };
  }

  const MARKET_SL_TP_PROFILES = {
    CRYPTO: { slAtrBuf: 0.35, minSlAtr: 1.80, maxSlAtr: 3.50, maxEntryExtAtr: 1.00, fallbackSlAtr: 1.80, maxTp1Atr: 3.80, frontRunAtr: 0.15, roundNudge: true, vdaTax: 0.312, minSlCostMult: 3.0, roundtripBps: 34.0, spreadBps: 4.0, slipBps: 5.0, beBufferAtr: 0.15 },
    NSE_EQUITY: { slAtrBuf: 0.25, minSlAtr: 1.35, maxSlAtr: 3.00, maxEntryExtAtr: 1.00, fallbackSlAtr: 1.50, maxTp1Atr: 3.00, frontRunAtr: 0.12, roundNudge: false, vdaTax: 0.0, minSlCostMult: 2.5, roundtripBps: 42.38, spreadBps: 3.0, slipBps: 5.0, beBufferAtr: 0.10 },
    INDEX_FUTURES: { slAtrBuf: 0.25, minSlAtr: 1.35, maxSlAtr: 2.80, maxEntryExtAtr: 1.00, fallbackSlAtr: 1.50, maxTp1Atr: 3.00, frontRunAtr: 0.12, roundNudge: false, vdaTax: 0.0, minSlCostMult: 2.5, roundtripBps: 11.0, spreadBps: 1.5, slipBps: 2.5, beBufferAtr: 0.10 },
    FOREX: { slAtrBuf: 0.20, minSlAtr: 1.20, maxSlAtr: 2.80, maxEntryExtAtr: 1.00, fallbackSlAtr: 1.50, maxTp1Atr: 2.80, frontRunAtr: 0.10, roundNudge: false, vdaTax: 0.0, minSlCostMult: 2.5, roundtripBps: 4.5, spreadBps: 1.5, slipBps: 1.0, beBufferAtr: 0.10 },
    COMMODITY: { slAtrBuf: 0.30, minSlAtr: 1.40, maxSlAtr: 3.20, maxEntryExtAtr: 1.00, fallbackSlAtr: 1.75, maxTp1Atr: 3.20, frontRunAtr: 0.15, roundNudge: true, vdaTax: 0.0, minSlCostMult: 2.5, roundtripBps: 12.0, spreadBps: 2.0, slipBps: 3.0, beBufferAtr: 0.12 },
  };
  const RULE_SWITCHES = {
    costFilterEnabled: true,
    maxCostR: 0.2,
    disable15mSignals: true,
    nseCashNoOvernightShort: true,
    enforceFillRrGate: true,
    minFillRr: 1.5,
    disableQualityScoreGating: true,
    forceHybridStopMode: true,
  };

  function _normDir(raw) {
    const u = String(raw || '').trim().toUpperCase();
    if (u === 'LONG' || u === 'BUY' || u === 'BULLISH') return 'LONG';
    if (u === 'SHORT' || u === 'SELL' || u === 'BEARISH') return 'SHORT';
    return '';
  }

  function _fnv1aHex(str) {
    let h = 0x811c9dc5;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 0x01000193);
    }
    return (h >>> 0).toString(16).padStart(8, '0');
  }

  function computeSignalId(parts = {}) {
    const sym = String(parts.symbol || 'UNKNOWN').trim().toUpperCase();
    const tf = String(parts.tf || parts.sourceTf || parts.timeframe || '').trim().toLowerCase();
    const dir = _normDir(parts.direction) || 'UNK';
    const norm = (v) => (v != null && Number.isFinite(Number(v)) ? Number(v).toFixed(_pxDec(v)) : 'na');
    const ts = parts.candleTs != null ? String(parts.candleTs) : (parts.lastCandleTs != null ? String(parts.lastCandleTs) : 'na');
    return `sig_${_fnv1aHex(`${sym}|${tf}|${dir}|${norm(parts.entry)}|${norm(parts.sl)}|${norm(parts.tp1)}|${ts}`)}`;
  }

  function validateTradePlanGeometry(box, currentPrice, opts = {}) {
    if (!box || typeof box !== 'object') {
      return { valid: false, status: 'INVALID_TRADE_PLAN', reason: 'Missing trade plan.', signalId: null };
    }
    const dir = _normDir(box.direction);
    const entry = Number(box.entry);
    const sl = Number(box.sl != null ? box.sl : box.current_sl);
    const tp1 = Number(box.tp1);
    const hasTp2 = box.tp2 != null && box.tp2 !== '' && Number.isFinite(Number(box.tp2)) && Number(box.tp2) > 0;
    const tp2 = hasTp2 ? Number(box.tp2) : null;
    const hasTp3 = box.tp3 != null && box.tp3 !== '' && Number.isFinite(Number(box.tp3)) && Number(box.tp3) > 0;
    const tp3 = hasTp3 ? Number(box.tp3) : null;
    const signalId = box.signalId || box.signal_id || computeSignalId({
      symbol: box.symbol || opts.symbol,
      tf: box.sourceTf || box.timeframe || opts.tf,
      direction: dir || box.direction,
      entry,
      sl,
      tp1,
      candleTs: box.lastCandleTs || box.last_candle_ts || opts.lastCandleTs,
    });
    if (!box.signalId) box.signalId = signalId;

    const rawStatus = String(box.status || box.signalDecision || '').trim().toUpperCase();
    const nowMs = opts.nowMs != null ? Number(opts.nowMs) : Date.now();
    const expRaw = box.expiresAt != null ? box.expiresAt : box.expires_at;
    const expMs = expRaw != null ? (typeof expRaw === 'number' ? expRaw : Date.parse(String(expRaw))) : NaN;
    if (rawStatus === 'EXPIRED' || (Number.isFinite(expMs) && expMs > 0 && nowMs > expMs)) {
      return { valid: false, status: 'EXPIRED', reason: 'Signal has expired.', signalId };
    }

    if (dir !== 'LONG' && dir !== 'SHORT') {
      return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `Invalid direction: ${box.direction}`, signalId };
    }
    if (!Number.isFinite(entry) || !Number.isFinite(sl) || !Number.isFinite(tp1) || entry <= 0 || sl <= 0 || tp1 <= 0) {
      return { valid: false, status: 'INVALID_TRADE_PLAN', reason: 'Entry, SL, and TP1 must be positive finite numbers.', signalId };
    }
    if (dir === 'LONG') {
      if (!(sl < entry && entry < tp1)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `LONG geometry requires sl (${fmtPrice(sl)}) < entry (${fmtPrice(entry)}) < tp1 (${fmtPrice(tp1)}).`, signalId };
      }
      if (tp2 != null && !(tp1 < tp2)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `LONG geometry requires tp1 (${fmtPrice(tp1)}) < tp2 (${fmtPrice(tp2)}).`, signalId };
      }
      if (tp3 != null && !(tp2 != null ? tp2 < tp3 : tp1 < tp3)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `LONG geometry requires tp3 (${fmtPrice(tp3)}) above prior target.`, signalId };
      }
    } else {
      if (!(tp1 < entry && entry < sl)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `SHORT geometry requires tp1 (${fmtPrice(tp1)}) < entry (${fmtPrice(entry)}) < sl (${fmtPrice(sl)}).`, signalId };
      }
      if (tp2 != null && !(tp2 < tp1)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `SHORT geometry requires tp2 (${fmtPrice(tp2)}) < tp1 (${fmtPrice(tp1)}).`, signalId };
      }
      if (tp3 != null && !(tp2 != null ? tp3 < tp2 : tp3 < tp1)) {
        return { valid: false, status: 'INVALID_TRADE_PLAN', reason: `SHORT geometry requires tp3 (${fmtPrice(tp3)}) below prior target.`, signalId };
      }
    }

    const cp = currentPrice != null ? Number(currentPrice) : NaN;
    if (Number.isFinite(cp) && cp > 0) {
      if (dir === 'LONG' && cp <= sl) {
        return { valid: false, status: 'SL_HIT', reason: `Current price ${fmtPrice(cp)} <= LONG SL ${fmtPrice(sl)}.`, signalId };
      }
      if (dir === 'SHORT' && cp >= sl) {
        return { valid: false, status: 'SL_HIT', reason: `Current price ${fmtPrice(cp)} >= SHORT SL ${fmtPrice(sl)}.`, signalId };
      }
    }
    return { valid: true, status: 'OK', reason: 'OK', signalId };
  }

  function _toMs(val) {
    if (val == null || val === '') return NaN;
    if (typeof val === 'number' && Number.isFinite(val)) {
      return val > 1e12 ? val : val * 1000;
    }
    const p = Date.parse(String(val));
    return Number.isFinite(p) ? p : NaN;
  }

  function evalMissedEntry(box, livePx, ohlc) {
    if (!box || box.source === 'LOCKED_ALERT') return null;
    const dir = _normDir(box.direction);
    const entry = Number(box.entry);
    const sl = Number(box.sl);
    const tp1 = Number(box.tp1);
    const tp2 = box.tp2 != null && Number(box.tp2) > 0 ? Number(box.tp2) : null;
    const atr = Number(box.atr || 0);
    const lp = Number(livePx);
    if ((dir !== 'LONG' && dir !== 'SHORT') || !Number.isFinite(entry) || !Number.isFinite(sl) || !Number.isFinite(tp1) || !Number.isFinite(lp) || entry <= 0 || sl <= 0 || tp1 <= 0 || lp <= 0) {
      return null;
    }
    const risk = Math.abs(entry - sl);
    const tp1Dist = Math.abs(tp1 - entry);
    if (risk <= 0 || tp1Dist <= 0) return null;

    const moveToTp1 = dir === 'LONG' ? (lp - entry) : (entry - lp);
    const movePctOfTp1 = moveToTp1 / tp1Dist;
    const remRisk = dir === 'LONG' ? (lp - sl) : (sl - lp);
    const remRewardTp1 = dir === 'LONG' ? (tp1 - lp) : (lp - tp1);
    const remRrTp1 = (remRisk > 0 && remRewardTp1 > 0) ? Number((remRewardTp1 / remRisk).toFixed(2)) : 0;
    const remRewardTp2 = tp2 != null ? (dir === 'LONG' ? (tp2 - lp) : (lp - tp2)) : null;
    const remRrTp2 = (remRisk > 0 && remRewardTp2 != null && remRewardTp2 > 0) ? Number((remRewardTp2 / remRisk).toFixed(2)) : null;

    const tp1Reached = remRewardTp1 <= 0;
    let tp1Tested = false;
    const boxMs = _toMs(box.lastCandleTs != null ? box.lastCandleTs : box.last_candle_ts);
    const hArr = ohlc && (ohlc.h || ohlc.highs);
    const lArr = ohlc && (ohlc.l || ohlc.lows);
    const tArr = ohlc && (ohlc.t || ohlc.times);
    if (Array.isArray(hArr) && Array.isArray(lArr) && Array.isArray(tArr) && hArr.length === tArr.length && Number.isFinite(boxMs)) {
      for (let i = Math.max(0, tArr.length - 48); i < tArr.length; i++) {
        const bMs = _toMs(tArr[i]);
        if (!Number.isFinite(bMs) || bMs <= boxMs) continue;
        if (dir === 'LONG' && Number(hArr[i]) >= tp1) { tp1Tested = true; break; }
        if (dir === 'SHORT' && Number(lArr[i]) <= tp1) { tp1Tested = true; break; }
      }
    }

    const atrMoved = atr > 0 && moveToTp1 > atr * 1.0 && remRrTp1 < 1.5;
    const missed = tp1Reached || tp1Tested || (movePctOfTp1 >= 0.50 && remRrTp1 < 1.5) || atrMoved;
    const status = tp1Reached ? 'TP1_REACHED' : (tp1Tested ? 'TP1_TESTED' : (missed ? 'MISSED_ENTRY' : 'OK'));
    return {
      missed,
      status,
      movePctOfTp1: Math.round(movePctOfTp1 * 100),
      remRrTp1,
      remRrTp2,
      remRisk,
      remRewardTp1,
      watchDir: dir === 'LONG' ? 'BELOW' : 'ABOVE',
      watchPrice: entry,
    };
  }

  function _normSlTpMarket(market) {
    const m = String(market || 'CRYPTO').trim().toUpperCase();
    if (MARKET_SL_TP_PROFILES[m]) return m;
    if (m === 'NSE' || m === 'EQUITY' || m === 'STOCKS') return 'NSE_EQUITY';
    if (m === 'FUTURES' || m === 'FNO' || m === 'INDEX') return 'INDEX_FUTURES';
    if (m === 'FX' || m === 'CURRENCY') return 'FOREX';
    if (m === 'GOLD' || m === 'SILVER' || m === 'MCX') return 'COMMODITY';
    return 'CRYPTO';
  }

  function nudgeOffRoundNumber(sl, direction, atr, refPrice) {
    const p = Math.abs(Number(refPrice || sl || 0));
    const step = p >= 10000 ? 1000 : (p >= 1000 ? 100 : (p >= 100 ? 10 : (p >= 10 ? 1 : (p >= 1 ? 0.5 : 0))));
    if (!step) return { sl, nudged: false };
    const nearest = Math.round(sl / step) * step;
    const prox = Math.max(atr * 0.12, step * 0.05);
    if (Math.abs(sl - nearest) > prox) return { sl, nudged: false };
    const off = Math.max(atr * 0.15, step * 0.06, p * 0.0006);
    if (direction === 'LONG') {
      const n = nearest - off;
      return { sl: n < sl ? n : sl - off * 0.5, nudged: true };
    }
    const n = nearest + off;
    return { sl: n > sl ? n : sl + off * 0.5, nudged: true };
  }

  function computePositionSizeAndTax({ market = 'CRYPTO', capitalInr = 100000, riskPct = 0.5, entry = 0, sl = 0, tp1 = 0, fxToInr = null, leverage = 1, mmr = 0.005, direction = '' } = {}) {
    const mkt = _normSlTpMarket(market);
    const prof = MARKET_SL_TP_PROFILES[mkt];
    const cap = Math.max(0, Number(capitalInr) || 0);
    const rPct = Math.max(0, Math.min(2.0, Number(riskPct) || 0));
    const entryN = Number(entry) || 0;
    const slN = Number(sl) || 0;
    const riskPerUnit = Math.abs(entryN - slN);
    const riskAmt = cap * (rPct / 100);
    const needsFx = mkt === 'CRYPTO' || mkt === 'COMMODITY';
    const fx = (fxToInr != null && Number(fxToInr) > 0) ? Number(fxToInr) : null;
    const fxMissing = needsFx && !fx;
    let qty = null;
    if (!fxMissing && riskPerUnit > 0 && cap > 0 && rPct > 0) {
      const riskQuote = needsFx ? (riskAmt / fx) : riskAmt;
      const rawQty = riskQuote / riskPerUnit;
      qty = mkt === 'CRYPTO' ? Number(rawQty.toFixed(6)) : Math.floor(rawQty);
    }
    const lev = (mkt === 'CRYPTO' && Number.isFinite(Number(leverage)))
      ? Math.max(1, Math.min(20, Number(leverage)))
      : 1;
    const mmrEff = Math.max(0.001, Math.min(0.10, Number(mmr) || 0.005));
    const slPct = (entryN > 0 && riskPerUnit > 0) ? (riskPerUnit / entryN) : 0;
    const rtFrac = (prof.roundtripBps || 0) / 10000;
    const notionalQuote = (qty != null && entryN > 0) ? Number((qty * entryN).toFixed(4)) : null;
    const notionalInr = (notionalQuote != null && !fxMissing) ? Number((notionalQuote * (needsFx ? fx : 1)).toFixed(2)) : null;
    const marginQuote = notionalQuote != null ? Number((notionalQuote / lev).toFixed(4)) : null;
    const marginInr = notionalInr != null ? Number((notionalInr / lev).toFixed(2)) : null;
    const feePctOnMargin = Number((((prof.roundtripBps || 0) / 100) * lev).toFixed(2));
    const maxSafeLeverage = slPct > 0 ? Math.max(1, Math.min(20, Math.floor(1 / (slPct * 1.25 + mmrEff + rtFrac)))) : 1;
    const dirU = String(direction || (slN > 0 && entryN > 0 ? (slN < entryN ? 'LONG' : 'SHORT') : '')).toUpperCase();
    const estLiqLong = (lev > 1 && entryN > 0) ? Number(Math.max(0, entryN * (1 - (1 / lev) + mmrEff)).toFixed(_pxDec(entryN))) : null;
    const estLiqShort = (lev > 1 && entryN > 0) ? Number((entryN * (1 + (1 / lev) - mmrEff)).toFixed(_pxDec(entryN))) : null;
    const estLiqPrice = lev > 1 ? (dirU === 'SHORT' ? estLiqShort : estLiqLong) : null;
    let liqStatus = 'SPOT_NO_LIQ';
    if (lev > 1 && entryN > 0 && slN > 0 && slPct > 0) {
      const liqDistPct = (1 / lev) - mmrEff;
      const breached = (dirU === 'SHORT' && estLiqPrice <= slN) || (dirU !== 'SHORT' && estLiqPrice >= slN) || liqDistPct <= slPct;
      if (breached) liqStatus = 'LIQ_BEFORE_SL';
      else if (liqDistPct < slPct * 1.25) liqStatus = 'LIQ_BUFFER_TIGHT';
      else liqStatus = 'OK';
    }
    const rr1 = (riskPerUnit > 0 && Number(tp1) > 0) ? Math.abs(Number(tp1) - entryN) / riskPerUnit : 0;
    const bePreTax = rr1 > 0 ? Number(((1 / (1 + rr1)) * 100).toFixed(1)) : null;
    const bePostTax = (rr1 > 0 && prof.vdaTax > 0) ? Number(((1 / (1 + rr1 * (1 - prof.vdaTax))) * 100).toFixed(1)) : null;
    return {
      market: mkt, capitalInr: cap, riskPct: rPct, riskAmountInr: Number(riskAmt.toFixed(2)),
      qty, fxMissing, fxToInr: fx, bePreTaxPct: bePreTax, bePostTaxPct: bePostTax, vdaTaxPct: prof.vdaTax * 100,
      leverage: lev, marginMode: lev > 1 ? 'ISOLATED' : 'SPOT', mmr: mmrEff,
      notionalQuote, notionalInr, marginQuote, marginInr, feePctOnMargin,
      maxSafeLeverage, estLiqLong, estLiqShort, estLiqPrice, liqStatus,
    };
  }

  function buildTradeBoxLevels(ohlc, trendline, obSetup, opts = {}) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const tArr = (ohlc && ohlc.t) || [];
    if (c.length < 10) return null;
    const candleIdx = c.length >= 2 ? c.length - 2 : c.length - 1;
    // Use completed bars for volatility/regime so forming WS ticks do not distort ATR or regime.
    const evalOhlc = c.length >= 12
      ? {
          o: (ohlc.o || []).slice(0, c.length - 1),
          h: h.slice(0, c.length - 1),
          l: l.slice(0, c.length - 1),
          c: c.slice(0, c.length - 1),
          v: (ohlc.v || []).slice(0, c.length - 1),
          t: tArr.slice(0, c.length - 1),
        }
      : ohlc;
    const atr = calcAtr14(evalOhlc.h, evalOhlc.l, evalOhlc.c);
    const mkt = _normSlTpMarket(opts.market || 'CRYPTO');
    const prof = MARKET_SL_TP_PROFILES[mkt];
    const rules = { ...RULE_SWITCHES, ...(opts.rulesOverride || {}) };
    const rawMode = String(opts.slTpMode || 'HYBRID').toUpperCase();
    const mode = (rules.forceHybridStopMode && rawMode === 'STRUCTURE_ONLY') ? 'HYBRID' : rawMode;
    const trailMode = String(opts.trailMode || 'ATR').toUpperCase();
    const minRr = Math.max(1.5, Number(opts.minRr || 1.5));
    const maxSlAtr = Number(opts.maxSlAtr != null ? opts.maxSlAtr : prof.maxSlAtr);
    const maxEntryExtAtr = Number(opts.maxEntryExtAtr != null ? opts.maxEntryExtAtr : prof.maxEntryExtAtr);
    const currentPrice = (opts.currentPrice != null && Number.isFinite(Number(opts.currentPrice)) && Number(opts.currentPrice) > 0)
      ? Number(opts.currentPrice)
      : Number(c[c.length - 1]);
    const lastCandleTs = opts.lastCandleTs != null ? opts.lastCandleTs : (tArr[candleIdx] != null ? tArr[candleIdx] : null);
    const calculatedAt = new Date().toISOString();
    const sym = String(opts.symbol || (obSetup && obSetup.symbol) || '').toUpperCase();
    const tfStr = String(opts.tf || '');
    const retBlocked = Boolean(opts.returnBlocked);

    const _finalize = (box, extra = {}) => {
      const boxAtr = Number(box.atr || atr || 0);
      const entryNum = Number(box.entry);
      const riskUnit = Math.abs(entryNum - Number(box.sl));
      const slPct = entryNum > 0 ? Number(((riskUnit / entryNum) * 100).toFixed(2)) : null;
      const slAtr = boxAtr > 0 ? Number((riskUnit / boxAtr).toFixed(2)) : null;
      const atrBuf = extra.atrBuffer != null ? Number(extra.atrBuffer) : (boxAtr > 0 ? Number((boxAtr * prof.slAtrBuf).toFixed(_pxDec(entryNum))) : null);
      const rtCostFrac = prof.roundtripBps / 10000.0;
      const rtCostPerUnit = entryNum > 0 ? (entryNum * rtCostFrac) : 0;
      const costBeOffset = box.costBeOffset != null ? Number(box.costBeOffset) : Number(rtCostPerUnit.toFixed(_pxDec(entryNum)));
      const costR = riskUnit > 0 ? Number((rtCostFrac * entryNum / riskUnit).toFixed(4)) : 999;
      const feeDragR = Number(costR.toFixed(2));
      const oneWaySlipFrac = ((prof.spreadBps || 0) / 2 + (prof.slipBps || 0)) / 10000.0;
      const fillPx = box.direction === 'LONG' ? entryNum * (1 + oneWaySlipFrac) : entryNum * (1 - oneWaySlipFrac);
      const riskAtFill = box.direction === 'LONG' ? (fillPx - Number(box.sl)) : (Number(box.sl) - fillPx);
      const rewardAtFill = box.direction === 'LONG' ? (Number(box.tp1) - fillPx) : (fillPx - Number(box.tp1));
      const rrAtFill = riskAtFill > 0 ? Number((rewardAtFill / riskAtFill).toFixed(2)) : 0;
      const netRiskUnit = riskUnit + rtCostPerUnit;
      const netRewardUnit = Math.max(0, Math.abs(Number(box.tp1) - entryNum) - rtCostPerUnit);
      const netRr1 = (box.netRr1 != null && Number.isFinite(Number(box.netRr1)))
        ? Number(box.netRr1)
        : (netRiskUnit > 0 ? Number((netRewardUnit / netRiskUnit).toFixed(2)) : 0);
      const out = {
        ...box,
        symbol: box.symbol || sym,
        atr: boxAtr,
        slPct: box.slPct != null ? box.slPct : slPct,
        slAtr: box.slAtr != null ? box.slAtr : slAtr,
        atrBuffer: box.atrBuffer != null ? box.atrBuffer : atrBuf,
        costBeOffset,
        costR,
        netRr1,
        feeDragR: box.feeDragR != null ? box.feeDragR : feeDragR,
        rrAtFill,
        roundtripBps: prof.roundtripBps,
        tradeEligibility: (mkt === 'NSE_EQUITY' && box.direction === 'SHORT') ? 'futures only' : 'cash_or_futures',
        structuralRef: box.structuralRef || extra.structuralRef || box.slBasis || '',
        invalidationReason: box.invalidationReason || extra.invalidationReason || (box.direction === 'LONG' ? `Price <= SL ${fmtPrice(box.sl)} invalidates bullish structure` : `Price >= SL ${fmtPrice(box.sl)} invalidates bearish structure`),
        calculatedAt: box.calculatedAt || calculatedAt,
        lastCandleTs: box.lastCandleTs != null ? box.lastCandleTs : lastCandleTs,
        trailMode,
        signalId: box.signalId || computeSignalId({ symbol: box.symbol || sym, tf: box.sourceTf || tfStr, direction: box.direction, entry: box.entry, sl: box.sl, tp1: box.tp1, candleTs: box.lastCandleTs != null ? box.lastCandleTs : lastCandleTs }),
      };
      if (out.quality && rules.disableQualityScoreGating) {
        out.quality = { ...out.quality, validated: false, status: 'not validated', label: 'not validated' };
      }
      const edgeRow = (out.source === 'TRENDLINE_BREAKOUT' || out.source === 'REF_PLAN')
        ? getChartBacktestEdge(mkt, out.sourceTf || tfStr, 'TRENDLINE_BREAKOUT')
        : null;
      if (edgeRow) out.backtestEdge = edgeRow;
      if (edgeRow && edgeRow.veto_no_trade && out.source === 'TRENDLINE_BREAKOUT' && opts.enforceBacktestEdgeVeto !== false) {
        const edgeMsg = `NEGATIVE_BACKTEST_EDGE: ${mkt} ${String(out.sourceTf || tfStr).toUpperCase()} replay ExpR ${Number(edgeRow.expectancy_r) >= 0 ? '+' : ''}${Number(edgeRow.expectancy_r).toFixed(3)}R (N=${edgeRow.n}, PF ${edgeRow.profit_factor ?? '—'}, ${edgeRow.total_cost_bps_rt} bps RT, ${edgeRow.period}) — NO_TRADE`;
        const prevBlockers = (out.quality && Array.isArray(out.quality.blockers)) ? out.quality.blockers : [];
        if (!prevBlockers.some((b) => String(b).includes('NEGATIVE_BACKTEST_EDGE'))) {
          out.quality = { ...(out.quality || {}), passed: false, blockers: [...prevBlockers, edgeMsg] };
        }
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = out.blockReason || edgeMsg;
        if (!retBlocked) return null;
      }
      const geo = validateTradePlanGeometry(out, currentPrice, { symbol: out.symbol, tf: out.sourceTf, lastCandleTs: out.lastCandleTs });
      out.geometry = geo;
      if (!geo.valid) {
        out.valid = false;
        out.status = geo.status;
        out.signalDecision = geo.status;
        out.blockReason = geo.reason;
        return retBlocked ? out : null;
      }
      if (rules.disable15mSignals && String(out.sourceTf || tfStr).toLowerCase() === '15m' && out.source !== 'LOCKED_ALERT') {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = 'TIMEFRAME_15M_DISABLED (15m signals are turned off)';
        return retBlocked ? out : null;
      }
      if (rules.nseCashNoOvernightShort && mkt === 'NSE_EQUITY' && out.direction === 'SHORT' && out.source !== 'LOCKED_ALERT') {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = 'FUTURES_ONLY (NSE cash stocks disallow overnight SHORT)';
        return retBlocked ? out : null;
      }
      if (out.status === 'NO_TRADE' || extra.blockReason) {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = extra.blockReason || out.blockReason || 'GUARDRAIL_BLOCK';
        return retBlocked ? out : null;
      }
      if (rules.costFilterEnabled && costR > rules.maxCostR + 1e-12 && out.source !== 'LOCKED_ALERT') {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = `COST_R_EXCEEDS_MAX (cost_R=${costR.toFixed(3)} > ${rules.maxCostR.toFixed(2)}; ${prof.roundtripBps} bps RT)`;
        if (out.quality) {
          out.quality = { ...out.quality, passed: false, blockers: [...(out.quality.blockers || []), out.blockReason] };
        }
        return retBlocked ? out : null;
      }
      if (rules.enforceFillRrGate && rrAtFill + 1e-9 < rules.minFillRr && out.source !== 'LOCKED_ALERT') {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = `FILL_RR_BELOW_MIN (R:R at fill ${rrAtFill.toFixed(2)} < ${rules.minFillRr.toFixed(2)})`;
        if (out.quality) {
          out.quality = { ...out.quality, passed: false, blockers: [...(out.quality.blockers || []), out.blockReason] };
        }
        return retBlocked ? out : null;
      }
      if (maxSlAtr > 0 && slAtr != null && slAtr > maxSlAtr + 1e-6 && out.source !== 'LOCKED_ALERT') {
        out.valid = false;
        out.status = 'NO_TRADE';
        out.signalDecision = 'NO_TRADE';
        out.blockReason = `STOP_DISTANCE_TOO_LARGE (${slAtr.toFixed(2)}×ATR > ${maxSlAtr.toFixed(2)}×ATR)`;
        if (out.quality) {
          out.quality = { ...out.quality, passed: false, status: 'NO_TRADE', blockers: [...(out.quality.blockers || []), out.blockReason] };
        }
        return retBlocked ? out : null;
      }
      const extDist = out.direction === 'LONG' ? (currentPrice - out.entry) : (out.entry - currentPrice);
      const isExtended = boxAtr > 0 && maxEntryExtAtr > 0 && extDist > boxAtr * maxEntryExtAtr;
      if (opts.requireRetest && !extra.serverDecision) {
        out.valid = true;
        out.status = 'OK';
        out.signalDecision = 'WAIT_FOR_RETEST';
      } else if (isExtended && !extra.serverDecision && out.source !== 'LOCKED_ALERT') {
        out.valid = true;
        out.status = 'OK';
        out.signalDecision = 'WAIT_FOR_PULLBACK';
        out.entryExtensionAtr = Number((extDist / boxAtr).toFixed(2));
      } else if (!out.signalDecision) {
        out.valid = true;
        out.status = 'OK';
        out.signalDecision = out.direction === 'LONG' ? 'BUY_SETUP' : 'SELL_SETUP';
      } else {
        out.valid = true;
        out.status = 'OK';
      }
      return out;
    };

    // Strict timeframe match guard: never overlay a 15m OB setup onto a 1H/4H/1D chart
    const obTf = obSetup && obSetup.timeframe ? String(obSetup.timeframe).toLowerCase() : (obSetup ? '15m' : '');
    const obTfMatches = Boolean(obSetup && (!tfStr || obTf === tfStr.toLowerCase()));

    // Prefer backend Dynamic SL/TP Engine output when attached (single source of truth)
    if (obTfMatches && obSetup && obSetup.dynamic_plan && obSetup.dynamic_plan.sl && obSetup.dynamic_plan.tp1) {
      const dp = obSetup.dynamic_plan;
      const dpVerdict = String(dp.verdict || '').toUpperCase();
      const dpDec = String(dp.signal_decision || '').toUpperCase();
      const dir = _normDir(dp.direction || obSetup.trade_direction || obSetup.direction) || 'LONG';
      const entry = Number(dp.entry || obSetup.z_level);
      const sl = Number(dp.sl);
      const tp1 = Number(dp.tp1);
      const tp2 = dp.tp2 != null && Number(dp.tp2) > 0 ? Number(dp.tp2) : null;
      const tp3 = dp.tp3 != null && Number(dp.tp3) > 0 ? Number(dp.tp3) : null;
      const risk = Math.abs(entry - sl);
      if (['NO_TRADE', 'INVALID_TRADE_PLAN', 'SL_HIT', 'EXPIRED'].includes(dpVerdict) || ['NO_TRADE', 'INVALID_TRADE_PLAN', 'SL_HIT', 'EXPIRED'].includes(dpDec)) {
        if (!retBlocked) return null;
        return {
          direction: dir, entry, sl, tp1, tp2, tp3,
          rr1: dp.rr1 != null ? Number(dp.rr1) : null,
          rr2: dp.rr2 != null ? Number(dp.rr2) : null,
          rr3: dp.rr3 != null ? Number(dp.rr3) : null,
          netRr1: dp.net_rr_tp1 != null ? Number(dp.net_rr_tp1) : null,
          atr: Number(dp.atr14 || atr),
          source: 'OB_SETUP', sourceTf: obTf || tfStr || '15m', symbol: sym,
          slBasis: dp.sl_basis || 'OB + ATR',
          slPct: dp.sl_pct_distance != null ? Number(dp.sl_pct_distance) : (entry > 0 ? Number(((risk / entry) * 100).toFixed(2)) : null),
          slAtr: dp.sl_atr_distance != null ? Number(dp.sl_atr_distance) : null,
          atrBuffer: dp.atr_buffer != null ? Number(dp.atr_buffer) : null,
          structuralRef: dp.structural_ref || dp.sl_basis || '',
          invalidationReason: dp.invalidation_reason || '',
          calculatedAt: dp.calculated_at || calculatedAt,
          lastCandleTs: dp.last_candle_ts || lastCandleTs,
          signalId: dp.signal_id || obSetup.signal_id || computeSignalId({ symbol: sym, tf: obTf || tfStr || '15m', direction: dir, entry, sl, tp1, candleTs: dp.last_candle_ts || lastCandleTs }),
          valid: false,
          status: ['INVALID_TRADE_PLAN', 'SL_HIT', 'EXPIRED'].includes(dpDec || dpVerdict) ? (dpDec || dpVerdict) : 'NO_TRADE',
          signalDecision: dpDec || dpVerdict || 'NO_TRADE',
          blockReason: dp.block_reason || (Array.isArray(dp.blockers) && dp.blockers[0]) || dp.explanation || 'Server blocked setup',
          newsContext: dp.news_context || null,
          quality: { passed: false, status: dpVerdict || 'NO_TRADE', regime: dp.regime || classifyRegime(ohlc, opts.fullCloses), score: dp.quality_score && dp.quality_score.score, newsSentiment: dp.news_context && dp.news_context.sentiment, checks: [], blockers: dp.blockers || [] },
        };
      }
      if (risk > 0 && Math.abs(tp1 - entry) / risk >= 1.5 - 1e-6) {
        return _finalize({
          direction: dir, entry, sl, tp1, tp2, tp3,
          entryZoneLow: Number(obSetup.ob_low || entry - risk * 0.15),
          entryZoneHigh: Number(obSetup.ob_high || entry + risk * 0.15),
          rr1: Number(dp.rr1 || (Math.abs(tp1 - entry) / risk).toFixed(2)),
          rr2: tp2 != null ? Number(dp.rr2 || (Math.abs(tp2 - entry) / risk).toFixed(2)) : null,
          rr3: tp3 != null ? Number(dp.rr3 || (Math.abs(tp3 - entry) / risk).toFixed(2)) : null,
          netRr1: dp.net_rr_tp1 != null ? Number(dp.net_rr_tp1) : null,
          atr: Number(dp.atr14 || atr),
          source: 'OB_SETUP', sourceTf: obTf || tfStr || '15m',
          slBasis: dp.sl_basis || 'OB + ATR',
          slPct: dp.sl_pct_distance != null ? Number(dp.sl_pct_distance) : null,
          slAtr: dp.sl_atr_distance != null ? Number(dp.sl_atr_distance) : null,
          atrBuffer: dp.atr_buffer != null ? Number(dp.atr_buffer) : null,
          structuralRef: dp.structural_ref || dp.sl_basis || '',
          invalidationReason: dp.invalidation_reason || '',
          calculatedAt: dp.calculated_at || calculatedAt,
          lastCandleTs: dp.last_candle_ts || lastCandleTs,
          signalId: dp.signal_id || obSetup.signal_id || null,
          signalDecision: dpDec || null,
          noiseFloorApplied: Boolean(dp.noise_floor_applied),
          roundNudged: Boolean(dp.round_nudge_applied),
          costBeOffset: dp.scale_out_plan && dp.scale_out_plan.true_be_offset != null ? Number(dp.scale_out_plan.true_be_offset) : undefined,
          feeDragR: dp.scale_out_plan && dp.scale_out_plan.fee_drag_r != null ? Number(dp.scale_out_plan.fee_drag_r) : undefined,
          scaleOutNote: `50% @ TP1 → TRUE BE (${trailMode})`,
          newsContext: dp.news_context || null,
          quality: { passed: true, status: 'OB_MTF', regime: dp.regime || classifyRegime(ohlc, opts.fullCloses), score: dp.quality_score && dp.quality_score.score, checks: [], blockers: [] },
        }, { serverDecision: Boolean(dpDec) });
      }
    }

    if (obTfMatches && obSetup && obSetup.z_level && obSetup.invalidation && obSetup.primary_target) {
      const dir = _normDir(obSetup.trade_direction || obSetup.direction) || 'LONG';
      const entry = Number(obSetup.z_level);
      let sl = Number(obSetup.invalidation);
      let noiseFloorApplied = false;
      let slBasis = `OB ${dir === 'LONG' ? 'low' : 'high'} ${dir === 'LONG' ? '-' : '+'} ${prof.slAtrBuf.toFixed(2)}×ATR`;
      if (mode === 'HYBRID' && atr > 0 && Math.abs(entry - sl) < atr * prof.minSlAtr) {
        sl = dir === 'LONG' ? entry - atr * prof.minSlAtr : entry + atr * prof.minSlAtr;
        noiseFloorApplied = true;
        slBasis += ` → ${prof.minSlAtr.toFixed(2)}×ATR floor`;
      }
      let roundNudged = false;
      if (prof.roundNudge && atr > 0) {
        const res = nudgeOffRoundNumber(sl, dir, atr, entry);
        sl = res.sl; roundNudged = res.nudged;
        if (roundNudged) slBasis += ' + round nudge';
      }
      const risk = Math.abs(entry - sl);
      const rawTp1 = Number(obSetup.primary_target);
      const maxTp1Dist = Math.max(risk * minRr, atr * prof.maxTp1Atr);
      const tp1 = (risk > 0 && atr > 0 && Math.abs(rawTp1 - entry) > maxTp1Dist)
        ? (dir === 'LONG' ? entry + Math.min(risk * 2.0, maxTp1Dist) : Math.max(0.000001, entry - Math.min(risk * 2.0, maxTp1Dist)))
        : rawTp1;
      const reward1 = Math.abs(tp1 - entry);
      if (risk > 0 && reward1 / risk >= minRr - 1e-6) {
        const tp2 = dir === 'LONG'
          ? entry + Math.max(reward1 * 1.35, risk * 2.0)
          : Math.max(0.000001, entry - Math.max(reward1 * 1.35, risk * 2.0));
        const tp3 = dir === 'LONG'
          ? entry + Math.max(Math.abs(tp2 - entry) * 1.35, risk * 3.0)
          : Math.max(0.000001, entry - Math.max(Math.abs(tp2 - entry) * 1.35, risk * 3.0));
        return _finalize({
          direction: dir, entry, sl, tp1, tp2, tp3,
          entryZoneLow: Number(obSetup.ob_low || entry - risk * 0.15),
          entryZoneHigh: Number(obSetup.ob_high || entry + risk * 0.15),
          rr1: Number((reward1 / risk).toFixed(2)),
          rr2: Number((Math.abs(tp2 - entry) / risk).toFixed(2)),
          rr3: Number((Math.abs(tp3 - entry) / risk).toFixed(2)),
          atr, source: 'OB_SETUP', sourceTf: obTf || tfStr || '15m',
          slBasis, structuralRef: `OB ${dir === 'LONG' ? 'low' : 'high'} ${obSetup.ob_low != null ? fmtPrice(dir === 'LONG' ? obSetup.ob_low : obSetup.ob_high) : fmtPrice(obSetup.invalidation)}`,
          signalId: obSetup.signal_id || null,
          signalDecision: obSetup.signal_decision ? String(obSetup.signal_decision).toUpperCase() : null,
          noiseFloorApplied, roundNudged,
          scaleOutNote: `50% @ TP1 → BE (${trailMode})`,
          quality: { passed: true, status: 'OB_MTF', regime: classifyRegime(ohlc, opts.fullCloses), checks: [], blockers: [] },
        });
      }
    }

    if (trendline && trendline.broken && atr > 0) {
      const quality = evaluateSignalQuality(ohlc, trendline, opts);
      const dir = _normDir(trendline.direction) || 'LONG';
      // Anchor entry strictly to last completed candle close so live WS ticks never repaint levels mid-bar.
      const entryIdx = candleIdx;
      const entry = Number(c[entryIdx]);

      // Swing invalidation + ATR buffer (HYBRID / STRUCTURE_ONLY) or pure ATR (ATR_ONLY)
      let sl;
      let slBasis;
      let structuralRef = '';
      let noiseFloorApplied = false;
      const tailStart = Math.max(0, entryIdx - 18);
      if (mode === 'ATR_ONLY') {
        sl = dir === 'LONG' ? entry - atr * prof.fallbackSlAtr : entry + atr * prof.fallbackSlAtr;
        slBasis = `ATR_ONLY (${prof.fallbackSlAtr.toFixed(2)}×ATR)`;
        structuralRef = `Pure ATR (${prof.fallbackSlAtr.toFixed(2)}×ATR)`;
      } else {
        const swingCands = dir === 'LONG'
          ? l.slice(tailStart, entryIdx).filter((v) => v > 0 && v < entry)
          : h.slice(tailStart, entryIdx).filter((v) => v > entry);
        const swingAnchor = swingCands.length ? (dir === 'LONG' ? Math.min(...swingCands) : Math.max(...swingCands)) : null;
        if (swingAnchor != null) {
          sl = dir === 'LONG' ? swingAnchor - atr * prof.slAtrBuf : swingAnchor + atr * prof.slAtrBuf;
          slBasis = `Swing ${dir === 'LONG' ? 'low' : 'high'} ${dir === 'LONG' ? '-' : '+'} ${prof.slAtrBuf.toFixed(2)}×ATR`;
          structuralRef = `Swing ${dir === 'LONG' ? 'low' : 'high'} ${fmtPrice(swingAnchor)}`;
        } else {
          sl = dir === 'LONG' ? entry - atr * prof.fallbackSlAtr : entry + atr * prof.fallbackSlAtr;
          slBasis = `ATR fallback (${prof.fallbackSlAtr.toFixed(2)}×ATR)`;
          structuralRef = `ATR fallback (${prof.fallbackSlAtr.toFixed(2)}×ATR)`;
        }
        if (mode === 'HYBRID' && Math.abs(entry - sl) < atr * prof.minSlAtr) {
          sl = dir === 'LONG' ? entry - atr * prof.minSlAtr : entry + atr * prof.minSlAtr;
          noiseFloorApplied = true;
          slBasis += ` → ${prof.minSlAtr.toFixed(2)}×ATR floor`;
        }
      }
      let roundNudged = false;
      if (prof.roundNudge) {
        const nud = nudgeOffRoundNumber(sl, dir, atr, entry);
        sl = nud.sl; roundNudged = nud.nudged;
        if (roundNudged) slBasis += ' + round nudge';
      }

      const risk = Math.max(Math.abs(entry - sl), entry * 0.0025);
      sl = dir === 'LONG' ? entry - risk : entry + risk;

      // Front-run nearest opposing swing level; skip if room < minRr
      const levels = detectKeyLevels(ohlc, opts.srLookback || 4);
      const frBuf = Math.max(atr * prof.frontRunAtr, entry * 0.001);
      const oppArr = dir === 'LONG'
        ? levels.filter((x) => x.kind === 'RES').map((x) => x.price - frBuf).filter((p) => p > entry).sort((a, b) => a - b)
        : levels.filter((x) => x.kind === 'SUP').map((x) => x.price + frBuf).filter((p) => p > 0 && p < entry).sort((a, b) => b - a);
      const nearestOpp = oppArr.length ? oppArr[0] : null;
      let oppBlockedReason = null;
      if (nearestOpp != null && Math.abs(nearestOpp - entry) / risk < minRr - 1e-6) {
        quality.passed = false;
        quality.status = 'FILTER_BLOCKED';
        oppBlockedReason = `OPPOSING_LEVEL_TOO_CLOSE (${(Math.abs(nearestOpp - entry) / risk).toFixed(2)}R < ${minRr}R)`;
        quality.blockers = [...(quality.blockers || []), oppBlockedReason];
      }

      if (opts.strictFilters !== false && !quality.passed) {
        if (!retBlocked) return null;
        return _finalize({
          direction: dir, entry, sl,
          tp1: dir === 'LONG' ? entry + risk * minRr : Math.max(0.000001, entry - risk * minRr),
          tp2: dir === 'LONG' ? entry + risk * Math.max(2.0, minRr + 0.5) : Math.max(0.000001, entry - risk * Math.max(2.0, minRr + 0.5)),
          tp3: dir === 'LONG' ? entry + risk * Math.max(3.0, minRr + 1.5) : Math.max(0.000001, entry - risk * Math.max(3.0, minRr + 1.5)),
          rr1: minRr, rr2: Number(Math.max(2.0, minRr + 0.5).toFixed(2)), rr3: Number(Math.max(3.0, minRr + 1.5).toFixed(2)),
          atr, source: 'TRENDLINE_BREAKOUT', sourceTf: tfStr,
          slBasis, structuralRef, noiseFloorApplied, roundNudged,
          status: 'NO_TRADE', signalDecision: 'NO_TRADE',
          quality,
        }, { blockReason: oppBlockedReason || (quality.blockers && quality.blockers[0]) || 'FILTER_BLOCKED' });
      }

      const maxTp1Dist = Math.max(risk * minRr, atr * prof.maxTp1Atr);
      let tp1;
      if (nearestOpp != null && Math.abs(nearestOpp - entry) <= maxTp1Dist && Math.abs(nearestOpp - entry) / risk >= minRr - 1e-6) {
        tp1 = nearestOpp;
      } else {
        const d1 = Math.min(risk * Math.max(minRr, 1.5), maxTp1Dist);
        tp1 = dir === 'LONG' ? entry + d1 : Math.max(0.000001, entry - d1);
      }
      const rr1 = Number((Math.abs(tp1 - entry) / risk).toFixed(2));
      const tp2 = dir === 'LONG' ? entry + risk * Math.max(2.0, rr1 + 0.5) : Math.max(0.000001, entry - risk * Math.max(2.0, rr1 + 0.5));
      const tp3 = dir === 'LONG' ? entry + risk * Math.max(3.0, Math.abs(tp2 - entry) / risk + 1.0) : Math.max(0.000001, entry - risk * Math.max(3.0, Math.abs(tp2 - entry) / risk + 1.0));
      const band = risk * 0.14;
      return _finalize({
        direction: dir, entry, sl, tp1, tp2, tp3,
        entryZoneLow: entry - band, entryZoneHigh: entry + band,
        rr1,
        rr2: Number((Math.abs(tp2 - entry) / risk).toFixed(2)),
        rr3: Number((Math.abs(tp3 - entry) / risk).toFixed(2)),
        atr, source: 'TRENDLINE_BREAKOUT', sourceTf: tfStr,
        slBasis, structuralRef, noiseFloorApplied, roundNudged,
        scaleOutNote: `50% @ TP1 → BE (${trailMode})`,
        quality,
      });
    }

    // Optional read-only reference SL/TP plan for NO_BREAKOUT charts (never an active/trackable signal)
    if (opts.includeRefLevels && atr > 0) {
      const ema50s = calcEmaSeries(c.slice(0, candleIdx + 1), Number(opts.emaFastPeriod || 50));
      const ema200s = calcEmaSeries(c.slice(0, candleIdx + 1), Number(opts.emaSlowPeriod || 200));
      const e50 = ema50s[ema50s.length - 1];
      const e200 = ema200s[ema200s.length - 1];
      const dir = (trendline && trendline.direction)
        ? (_normDir(trendline.direction) || 'LONG')
        : ((e50 != null && e200 != null) ? (e50 >= e200 ? 'LONG' : 'SHORT') : (c[candleIdx] >= (e50 || c[0]) ? 'LONG' : 'SHORT'));
      const entry = Number(c[candleIdx]);
      const tailStart = Math.max(0, candleIdx - 18);
      const swingCands = dir === 'LONG'
        ? l.slice(tailStart, candleIdx).filter((v) => v > 0 && v < entry)
        : h.slice(tailStart, candleIdx).filter((v) => v > entry);
      const swingAnchor = swingCands.length ? (dir === 'LONG' ? Math.min(...swingCands) : Math.max(...swingCands)) : null;
      let sl;
      let slBasis;
      if (swingAnchor != null) {
        sl = dir === 'LONG' ? swingAnchor - atr * prof.slAtrBuf : swingAnchor + atr * prof.slAtrBuf;
        slBasis = `Ref swing ${dir === 'LONG' ? 'low' : 'high'} ${dir === 'LONG' ? '-' : '+'} ${prof.slAtrBuf.toFixed(2)}×ATR`;
      } else {
        sl = dir === 'LONG' ? entry - atr * prof.fallbackSlAtr : entry + atr * prof.fallbackSlAtr;
        slBasis = `Ref ATR (${prof.fallbackSlAtr.toFixed(2)}×ATR)`;
      }
      if (Math.abs(entry - sl) < atr * prof.minSlAtr) {
        sl = dir === 'LONG' ? entry - atr * prof.minSlAtr : entry + atr * prof.minSlAtr;
        slBasis += ` → ${prof.minSlAtr.toFixed(2)}×ATR floor`;
      }
      if (prof.roundNudge) {
        const nud = nudgeOffRoundNumber(sl, dir, atr, entry);
        sl = nud.sl;
        if (nud.nudged) slBasis += ' + round nudge';
      }
      const risk = Math.max(Math.abs(entry - sl), entry * 0.0025);
      sl = dir === 'LONG' ? entry - risk : entry + risk;
      // Same opposing-level front-run check used by TRENDLINE_BREAKOUT (never place TP1 past resistance/support)
      const refLevels = detectKeyLevels(evalOhlc, opts.srLookback || 4);
      const refFrBuf = Math.max(atr * prof.frontRunAtr, entry * 0.001);
      const refOppArr = dir === 'LONG'
        ? refLevels.filter((x) => x.kind === 'RES').map((x) => x.price - refFrBuf).filter((p) => p > entry).sort((a, b) => a - b)
        : refLevels.filter((x) => x.kind === 'SUP').map((x) => x.price + refFrBuf).filter((p) => p > 0 && p < entry).sort((a, b) => b - a);
      const refNearestOpp = refOppArr.length ? refOppArr[0] : null;
      const refMaxTp1Dist = Math.max(risk * minRr, atr * prof.maxTp1Atr);
      let oppBlockedReason = null;
      let tp1;
      if (refNearestOpp != null && Math.abs(refNearestOpp - entry) / risk < minRr - 1e-6) {
        oppBlockedReason = `OPPOSING_LEVEL_TOO_CLOSE (${(Math.abs(refNearestOpp - entry) / risk).toFixed(2)}R < ${minRr}R)`;
        tp1 = refNearestOpp;
      } else if (refNearestOpp != null && Math.abs(refNearestOpp - entry) <= refMaxTp1Dist) {
        tp1 = refNearestOpp;
      } else {
        tp1 = dir === 'LONG' ? entry + risk * 1.5 : Math.max(0.000001, entry - risk * 1.5);
      }
      const refRr1 = Number((Math.abs(tp1 - entry) / risk).toFixed(2));
      const tp2 = dir === 'LONG' ? entry + risk * Math.max(2.0, refRr1 + 0.5) : Math.max(0.000001, entry - risk * Math.max(2.0, refRr1 + 0.5));
      const tp3 = dir === 'LONG' ? entry + risk * Math.max(3.0, Math.abs(tp2 - entry) / risk + 1.0) : Math.max(0.000001, entry - risk * Math.max(3.0, Math.abs(tp2 - entry) / risk + 1.0));
      const refBox = {
        direction: dir, entry, sl, tp1, tp2, tp3,
        entryZoneLow: entry - risk * 0.14, entryZoneHigh: entry + risk * 0.14,
        rr1: refRr1,
        rr2: Number((Math.abs(tp2 - entry) / risk).toFixed(2)),
        rr3: Number((Math.abs(tp3 - entry) / risk).toFixed(2)),
        frontRunLevel: refNearestOpp != null ? Number((dir === 'LONG' ? refNearestOpp + refFrBuf : refNearestOpp - refFrBuf).toFixed(_pxDec(entry))) : null,
        atr, source: 'REF_PLAN', sourceTf: tfStr, symbol: sym,
        slBasis, structuralRef: slBasis,
        slPct: entry > 0 ? Number(((risk / entry) * 100).toFixed(2)) : null,
        slAtr: atr > 0 ? Number((risk / atr).toFixed(2)) : null,
        atrBuffer: Number((atr * prof.slAtrBuf).toFixed(6)),
        invalidationReason: oppBlockedReason || (dir === 'LONG' ? `Price <= SL ${fmtPrice(sl)} invalidates ref level` : `Price >= SL ${fmtPrice(sl)} invalidates ref level`),
        calculatedAt, lastCandleTs, trailMode,
        isReference: true, valid: false, status: oppBlockedReason ? 'NO_TRADE' : 'REF_ONLY', signalDecision: 'NO_TRADE',
        blockReason: oppBlockedReason || 'NO_BREAKOUT (reference levels only)',
        quality: { passed: false, status: oppBlockedReason ? 'FILTER_BLOCKED' : 'NO_BREAKOUT', regime: classifyRegime(ohlc, opts.fullCloses), checks: [], blockers: oppBlockedReason ? [oppBlockedReason] : ['No confirmed breakout yet'] },
      };
      const rGeo = validateTradePlanGeometry(refBox, currentPrice, { symbol: sym, tf: tfStr, lastCandleTs });
      refBox.geometry = rGeo;
      refBox.signalId = computeSignalId({ symbol: sym, tf: tfStr, direction: dir, entry, sl, tp1, candleTs: lastCandleTs });
      return rGeo.valid ? refBox : null;
    }

    return null;
  }

  function tfDurationMs(tf) {
    const s = String(tf || '1h');
    const map = {
      '1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000, '30m': 1800000,
      '1h': 3600000, '2h': 7200000, '4h': 14400000, '1d': 86400000, '1w': 604800000,
      '1M': 2592000000,
    };
    return map[s] || map[s.toLowerCase()] || 3600000;
  }

  function _fmtDuration(ms) {
    if (!Number.isFinite(ms) || ms <= 0) return '—';
    const mins = ms / 60000;
    if (mins < 60) return `${Math.max(1, Math.round(mins))}m`;
    const hrs = mins / 60;
    if (hrs < 48) return `${hrs >= 10 ? Math.round(hrs) : Number(hrs.toFixed(1))}h`;
    const days = hrs / 24;
    if (days < 21) return `${Math.round(days)}d`;
    return `${Math.round(days / 7)}w`;
  }

  function estimateTimeToLevel(entry, target, atr, tf) {
    // Transparent volatility-scaled estimate (NOT a guaranteed clock target).
    const dist = Math.abs(Number(target) - Number(entry));
    const a = Number(atr);
    if (!Number.isFinite(dist) || dist <= 0 || !Number.isFinite(a) || a <= 0) return null;
    const minBars = Math.max(1, Math.ceil(dist / (a * 1.1)));
    const maxBars = Math.max(minBars + 1, Math.ceil(dist / (a * 0.55)));
    const barMs = tfDurationMs(tf);
    return {
      minBars,
      maxBars,
      label: `~${_fmtDuration(minBars * barMs)}–${_fmtDuration(maxBars * barMs)}`,
      shortLabel: `~${_fmtDuration(maxBars * barMs)}`,
    };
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

  function _roundRectPath(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.lineTo(x + w - rr, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
    ctx.lineTo(x + w, y + h - rr);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
    ctx.lineTo(x + rr, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
    ctx.lineTo(x, y + rr);
    ctx.quadraticCurveTo(x, y, x + rr, y);
    ctx.closePath();
  }

  function _drawAxisPill(ctx, W, R, p) {
    const x = W - R + 3;
    const pw = Math.max(58, R - 6);
    const py = p.y - p.h / 2;
    ctx.fillStyle = p.bg;
    _roundRectPath(ctx, x, py, pw, p.h, 3);
    ctx.fill();
    ctx.fillStyle = p.fg;
    ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textAlign = 'left';
    const textY = p.subText ? py + 10.5 : py + p.h / 2 + 3.2;
    ctx.fillText(p.text, x + 4, textY);
    if (p.subText) {
      ctx.font = '8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = 'rgba(255,255,255,0.90)';
      ctx.fillText(p.subText, x + 4, py + 21);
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

  function calcSmaSeries(closes, period = 20) {
    const arr = Array.isArray(closes) ? closes : [];
    const out = new Array(arr.length).fill(null);
    if (arr.length < period || period < 1) return out;
    let sum = 0;
    for (let i = 0; i < arr.length; i++) {
      sum += Number(arr[i] || 0);
      if (i >= period) sum -= Number(arr[i - period] || 0);
      if (i >= period - 1) out[i] = sum / period;
    }
    return out;
  }

  function calcBollingerSeries(closes, period = 20, mult = 2) {
    const arr = Array.isArray(closes) ? closes : [];
    const mid = calcSmaSeries(arr, period);
    const upper = new Array(arr.length).fill(null);
    const lower = new Array(arr.length).fill(null);
    if (arr.length < period || period < 2) return { mid, upper, lower };
    for (let i = period - 1; i < arr.length; i++) {
      const m = mid[i];
      let sq = 0;
      for (let j = i - period + 1; j <= i; j++) {
        const d = Number(arr[j] || 0) - m;
        sq += d * d;
      }
      const sd = Math.sqrt(sq / period);
      upper[i] = m + mult * sd;
      lower[i] = m - mult * sd;
    }
    return { mid, upper, lower };
  }

  function calcRsiSeries(closes, period = 14) {
    const arr = Array.isArray(closes) ? closes : [];
    const out = new Array(arr.length).fill(null);
    if (arr.length <= period || period < 2) return out;
    let avgG = 0;
    let avgL = 0;
    for (let i = 1; i <= period; i++) {
      const d = Number(arr[i]) - Number(arr[i - 1]);
      if (d > 0) avgG += d; else avgL -= d;
    }
    avgG /= period;
    avgL /= period;
    out[period] = avgL === 0 ? 100 : 100 - 100 / (1 + avgG / avgL);
    for (let i = period + 1; i < arr.length; i++) {
      const d = Number(arr[i]) - Number(arr[i - 1]);
      avgG = (avgG * (period - 1) + (d > 0 ? d : 0)) / period;
      avgL = (avgL * (period - 1) + (d < 0 ? -d : 0)) / period;
      out[i] = avgL === 0 ? 100 : 100 - 100 / (1 + avgG / avgL);
    }
    return out;
  }

  function calcMacdSeries(closes, fast = 12, slow = 26, sigP = 9) {
    const arr = Array.isArray(closes) ? closes : [];
    const ef = calcEmaSeries(arr, fast);
    const es = calcEmaSeries(arr, slow);
    const macd = arr.map((_, i) => (ef[i] != null && es[i] != null ? ef[i] - es[i] : null));
    const valid = macd.filter((x) => x != null);
    const sigValid = calcEmaSeries(valid, sigP);
    const signal = new Array(arr.length).fill(null);
    const hist = new Array(arr.length).fill(null);
    let k = 0;
    for (let i = 0; i < arr.length; i++) {
      if (macd[i] != null) {
        signal[i] = sigValid[k];
        hist[i] = signal[i] != null ? macd[i] - signal[i] : null;
        k++;
      }
    }
    return { macd, signal, hist };
  }

  function detectFairValueGaps(ohlc, lookback = 60) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = c.length;
    if (n < 6) return [];
    const lastCompleted = n - 2;
    const startIdx = Math.max(2, lastCompleted - lookback);
    const atr = calcAtr14(h, l, c) || Math.abs(c[lastCompleted] * 0.002);
    const minGap = atr * 0.18;
    const fvgs = [];
    for (let i = lastCompleted; i >= startIdx; i--) {
      // Bullish FVG: bar[i].low > bar[i-2].high (unfilled by later bars)
      if (l[i] - h[i - 2] >= minGap) {
        const unfilled = !l.slice(i + 1, lastCompleted + 1).some((px) => px <= h[i - 2]);
        if (unfilled) {
          fvgs.push({ kind: 'BULL_FVG', low: h[i - 2], high: l[i], startIx: i - 2 });
        }
      }
      // Bearish FVG: bar[i-2].low > bar[i].high (unfilled by later bars)
      if (l[i - 2] - h[i] >= minGap) {
        const unfilled = !h.slice(i + 1, lastCompleted + 1).some((px) => px >= l[i - 2]);
        if (unfilled) {
          fvgs.push({ kind: 'BEAR_FVG', low: h[i], high: l[i - 2], startIx: i - 2 });
        }
      }
      if (fvgs.length >= 3) break;
    }
    return fvgs;
  }

  function detectStructureBreaks(ohlc, left = 3, right = 3) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const n = c.length;
    if (n < left + right + 8) return [];
    const lastCompleted = n - 2;
    const pH = [];
    const pL = [];
    for (let i = left; i <= lastCompleted - right; i++) {
      let isH = true;
      let isL = true;
      for (let j = i - left; j <= i + right; j++) {
        if (j === i) continue;
        if (h[j] >= h[i]) isH = false;
        if (l[j] <= l[i]) isL = false;
      }
      if (isH) pH.push({ i, p: h[i] });
      if (isL) pL.push({ i, p: l[i] });
    }
    const events = [];
    let bias = 0;
    const pivs = [...pH.map((x) => ({ ...x, t: 'H' })), ...pL.map((x) => ({ ...x, t: 'L' }))].sort((a, b) => a.i - b.i);
    let lastHi = null;
    let lastLo = null;
    let pCursor = 0;
    for (let k = left + right; k <= lastCompleted; k++) {
      while (pCursor < pivs.length && pivs[pCursor].i + right <= k) {
        const pv = pivs[pCursor++];
        if (pv.t === 'H') lastHi = pv;
        else lastLo = pv;
      }
      if (lastHi && !lastHi.broken && c[k] > lastHi.p) {
        lastHi.broken = true;
        events.push({ type: bias === -1 ? 'CHoCH' : 'BOS', direction: 'UP', i1: lastHi.i, i2: k, price: lastHi.p });
        bias = 1;
      }
      if (lastLo && !lastLo.broken && c[k] < lastLo.p) {
        lastLo.broken = true;
        events.push({ type: bias === 1 ? 'CHoCH' : 'BOS', direction: 'DN', i1: lastLo.i, i2: k, price: lastLo.p });
        bias = -1;
      }
    }
    return events.slice(-3);
  }

  function calcVolumeProfile(ohlc, bins = 24) {
    const h = (ohlc && ohlc.h) || [];
    const l = (ohlc && ohlc.l) || [];
    const c = (ohlc && ohlc.c) || [];
    const v = (ohlc && ohlc.v) || [];
    const n = Math.min(h.length, l.length, c.length, v.length);
    if (n < 5) return null;
    const minP = Math.min(...l.slice(0, n));
    const maxP = Math.max(...h.slice(0, n));
    const span = maxP - minP;
    if (!Number.isFinite(span) || span <= 0) return null;
    const bucketVol = new Array(bins).fill(0);
    let totalVol = 0;
    for (let i = 0; i < n; i++) {
      const vi = Math.max(0, Number(v[i] || 0));
      if (vi <= 0) continue;
      const typ = (Number(h[i]) + Number(l[i]) + Number(c[i])) / 3;
      const bi = Math.max(0, Math.min(bins - 1, Math.floor(((typ - minP) / span) * bins)));
      bucketVol[bi] += vi;
      totalVol += vi;
    }
    if (totalVol <= 0) return null;
    let pocIdx = 0;
    for (let i = 1; i < bins; i++) {
      if (bucketVol[i] > bucketVol[pocIdx]) pocIdx = i;
    }
    let lo = pocIdx;
    let hi = pocIdx;
    let acc = bucketVol[pocIdx];
    const target = totalVol * 0.70;
    while (acc < target && (lo > 0 || hi < bins - 1)) {
      const leftV = lo > 0 ? bucketVol[lo - 1] : -1;
      const rightV = hi < bins - 1 ? bucketVol[hi + 1] : -1;
      if (rightV >= leftV && hi < bins - 1) { hi++; acc += bucketVol[hi]; }
      else if (lo > 0) { lo--; acc += bucketVol[lo]; }
      else break;
    }
    const step = span / bins;
    return {
      minP,
      maxP,
      step,
      maxVol: Math.max(...bucketVol, 1e-12),
      buckets: bucketVol,
      poc: minP + (pocIdx + 0.5) * step,
      vah: minP + (hi + 1) * step,
      val: minP + lo * step,
    };
  }

  function drawOscillatorPane(ctx, layout, fullCloses, mode, isLight) {
    if (!ctx || !layout || !mode || mode === 'none') return;
    const { W, L, R, oscTop, oscBot, plotW, slotW, n } = layout;
    const paneH = oscBot - oscTop;
    if (paneH < 24 || !Array.isArray(fullCloses) || fullCloses.length < 16) return;
    const offset = Math.max(0, fullCloses.length - n);
    ctx.save();
    ctx.fillStyle = isLight ? '#F8FAFC' : '#090F1B';
    ctx.fillRect(L, oscTop, plotW, paneH);
    ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.14)' : 'rgba(148,163,184,0.20)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(L, oscTop + 0.5);
    ctx.lineTo(L + plotW, oscTop + 0.5);
    ctx.stroke();

    if (mode === 'rsi') {
      const rsi = calcRsiSeries(fullCloses, 14).slice(offset);
      const yFor = (val) => oscTop + 6 + ((100 - val) / 100) * (paneH - 12);
      ctx.fillStyle = isLight ? 'rgba(99,102,241,0.06)' : 'rgba(99,102,241,0.09)';
      ctx.fillRect(L, yFor(70), plotW, yFor(30) - yFor(70));
      [70, 50, 30].forEach((lv) => {
        ctx.strokeStyle = lv === 50 ? 'rgba(148,163,184,0.22)' : 'rgba(129,140,248,0.40)';
        ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(L, yFor(lv)); ctx.lineTo(L + plotW, yFor(lv)); ctx.stroke();
      });
      ctx.setLineDash([]);
      ctx.strokeStyle = '#818CF8';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      let started = false;
      let lastRsi = null;
      for (let i = 0; i < n; i++) {
        if (rsi[i] == null) continue;
        const x = L + (i + 0.5) * slotW;
        const y = yFor(rsi[i]);
        if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
        lastRsi = rsi[i];
      }
      if (started) ctx.stroke();
      ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'left';
      ctx.fillStyle = isLight ? '#4338CA' : '#A5B4FC';
      ctx.fillText(`RSI(14) ${lastRsi != null ? lastRsi.toFixed(1) : '—'}`, L + 5, oscTop + 10);
      ctx.fillStyle = isLight ? '#475569' : '#94A3B8';
      ctx.fillText('70', W - R + 6, yFor(70) + 3);
      ctx.fillText('30', W - R + 6, yFor(30) + 3);
    } else if (mode === 'macd') {
      const mObj = calcMacdSeries(fullCloses, 12, 26, 9);
      const macd = mObj.macd.slice(offset);
      const sig = mObj.signal.slice(offset);
      const hist = mObj.hist.slice(offset);
      const vals = [...macd, ...sig, ...hist].filter((x) => x != null && Number.isFinite(x));
      if (!vals.length) { ctx.restore(); return; }
      const absMax = Math.max(...vals.map(Math.abs), 1e-8);
      const yFor = (val) => oscTop + 8 + ((absMax - val) / (2 * absMax)) * (paneH - 16);
      const y0 = yFor(0);
      ctx.strokeStyle = 'rgba(148,163,184,0.28)';
      ctx.beginPath(); ctx.moveTo(L, y0); ctx.lineTo(L + plotW, y0); ctx.stroke();
      const bw = Math.max(1, Math.min(10, slotW * 0.58));
      for (let i = 0; i < n; i++) {
        if (hist[i] == null) continue;
        const yh = yFor(hist[i]);
        ctx.fillStyle = hist[i] >= 0 ? 'rgba(8,153,129,0.58)' : 'rgba(242,54,69,0.58)';
        ctx.fillRect(L + (i + 0.5) * slotW - bw / 2, Math.min(yh, y0), bw, Math.max(1, Math.abs(yh - y0)));
      }
      const _line = (arr, col) => {
        ctx.strokeStyle = col; ctx.lineWidth = 1.25; ctx.beginPath();
        let st = false;
        for (let i = 0; i < n; i++) {
          if (arr[i] == null) continue;
          const x = L + (i + 0.5) * slotW, y = yFor(arr[i]);
          if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
        }
        if (st) ctx.stroke();
      };
      _line(macd, '#38BDF8');
      _line(sig, '#F59E0B');
      const lastH = [...hist].reverse().find((x) => x != null);
      ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'left';
      ctx.fillStyle = isLight ? '#0F172A' : '#E2E8F0';
      ctx.fillText(`MACD(12,26,9) ${lastH != null ? (lastH >= 0 ? '+' : '') + lastH.toFixed(2) : '—'}`, L + 5, oscTop + 10);
    }
    ctx.restore();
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
    const showSma = Boolean(opts.showSma);
    const showBb = Boolean(opts.showBb);
    const showTrendline = opts.showTrendline !== false;
    const showRrBox = opts.showRrBox !== false;
    const showSr = Boolean(opts.showSr);
    const showOb = opts.showOb !== false;
    const showFvg = Boolean(opts.showFvg);
    const showBos = Boolean(opts.showBos);
    const showVp = Boolean(opts.showVp);
    const showVwap = Boolean(opts.showVwap);
    const emaFastP = Math.max(5, Math.min(200, Number(opts.emaFastPeriod || 50)));
    const emaSlowP = Math.max(10, Math.min(300, Number(opts.emaSlowPeriod || 200)));
    const smaP = Math.max(5, Math.min(200, Number(opts.smaPeriod || 20)));
    const rrAlpha = Math.max(0.03, Math.min(0.24, Number(opts.rrOpacity != null ? opts.rrOpacity : 0.08)));
    const rrProjBars = Math.max(8, Math.min(45, Number(opts.rrProjBars || 18)));
    const colors = opts.colors || {};
    const isLight = Boolean(opts.isLight);
    const tf = opts.tf || '15m';
    const chipBg = isLight ? 'rgba(255,255,255,0.95)' : 'rgba(11,18,32,0.90)';
    const legendTopY = T + 25;
    const minLblY = legendTopY + 8;
    const maxLblY = priceBot - 8;
    const compact = plotW < 420;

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

    // 0b. Order Block Zones (SMC) — subtle shaded zone + left-lane label (skip fully off-range zones)
    const obZones = showOb ? detectOrderBlockZones(slice) : [];
    for (const z of obZones) {
      const x1 = L + z.startIx * slotW;
      const yTop = priceY(z.high);
      const yBot = priceY(z.low);
      const zh = Math.max(4, yBot - yTop);
      if (yTop + zh < T || yTop > priceBot) continue;
      const isBull = z.kind === 'BULL_OB';
      ctx.fillStyle = isBull ? (isLight ? 'rgba(22,163,74,0.10)' : 'rgba(22,163,74,0.14)') : (isLight ? 'rgba(220,38,38,0.10)' : 'rgba(239,68,68,0.14)');
      ctx.fillRect(x1, yTop, L + plotW - x1, zh);
      ctx.strokeStyle = isBull ? 'rgba(22,163,74,0.52)' : 'rgba(239,68,68,0.52)';
      ctx.lineWidth = 1;
      ctx.strokeRect(x1 + 0.5, yTop + 0.5, Math.max(1, L + plotW - x1 - 1), Math.max(2, zh - 1));
      const visTop = Math.max(T, yTop);
      const visBot = Math.min(priceBot, yTop + zh);
      const midY = Math.max(T + 4, Math.min(priceBot - 4, (visTop + visBot) / 2 + 2));
      leftQueue.push({
        desiredY: midY,
        anchorY: midY,
        text: isBull ? (compact ? `OB+ ${fmtPrice(z.low)}` : `BULL OB ${fmtPrice(z.low)}–${fmtPrice(z.high)}`) : (compact ? `OB− ${fmtPrice(z.high)}` : `BEAR OB ${fmtPrice(z.low)}–${fmtPrice(z.high)}`),
        fg: isBull ? (isLight ? '#15803D' : '#86EFAC') : (isLight ? '#B91C1C' : '#FCA5A5'),
        border: isBull ? 'rgba(22,163,74,0.55)' : 'rgba(239,68,68,0.55)',
      });
    }

    // 0c. Fair Value Gaps (FVG) — subtle unmitigated imbalance bands (skip fully off-range bands)
    const fvgZones = showFvg ? detectFairValueGaps(slice) : [];
    for (const fg of fvgZones) {
      const x1 = L + fg.startIx * slotW;
      const yTop = priceY(fg.high);
      const yBot = priceY(fg.low);
      const zh = Math.max(3, yBot - yTop);
      if (yTop + zh < T || yTop > priceBot) continue;
      const isBull = fg.kind === 'BULL_FVG';
      ctx.fillStyle = isBull ? 'rgba(56,189,248,0.10)' : 'rgba(251,191,36,0.10)';
      ctx.fillRect(x1, yTop, L + plotW - x1, zh);
      ctx.strokeStyle = isBull ? 'rgba(56,189,248,0.40)' : 'rgba(251,191,36,0.40)';
      ctx.setLineDash([2, 2]);
      ctx.strokeRect(x1 + 0.5, yTop + 0.5, Math.max(1, L + plotW - x1 - 1), Math.max(2, zh - 1));
      ctx.setLineDash([]);
      const visTop = Math.max(T, yTop);
      const visBot = Math.min(priceBot, yTop + zh);
      const midY = Math.max(T + 4, Math.min(priceBot - 4, (visTop + visBot) / 2 + 2));
      leftQueue.push({
        desiredY: midY,
        anchorY: midY,
        text: isBull ? `FVG+ ${fmtPrice(fg.low)}` : `FVG− ${fmtPrice(fg.high)}`,
        fg: isBull ? (isLight ? '#0369A1' : '#7DD3FC') : (isLight ? '#92400E' : '#FDE68A'),
        border: isBull ? 'rgba(56,189,248,0.45)' : 'rgba(251,191,36,0.45)',
      });
    }

    // 0d. BOS / CHoCH confirmed swing structure breaks (zero lookahead)
    const bosEvents = showBos ? detectStructureBreaks(slice) : [];
    for (const ev of bosEvents) {
      const x1 = L + (ev.i1 + 0.5) * slotW;
      const x2 = L + (ev.i2 + 0.5) * slotW;
      const yEv = priceY(ev.price);
      if (yEv < T || yEv > priceBot) continue;
      const col = ev.type === 'CHoCH' ? '#F59E0B' : (ev.direction === 'UP' ? '#10B981' : '#F43F5E');
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(x1, yEv); ctx.lineTo(x2, yEv); ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = 'bold 8px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = col;
      ctx.textAlign = 'center';
      ctx.fillText(ev.type, (x1 + x2) / 2, Math.max(minLblY, yEv - 3));
    }

    // 0e. Visible-Range Volume Profile (POC / VAH / VAL) anchored along left edge
    const vp = showVp ? calcVolumeProfile(slice, 24) : null;
    if (vp) {
      const vpW = Math.min(72, plotW * 0.14);
      const binH = (priceY(vp.minP) - priceY(vp.maxP)) / vp.buckets.length;
      for (let i = 0; i < vp.buckets.length; i++) {
        const ratio = vp.buckets[i] / vp.maxVol;
        const pMid = vp.minP + (i + 0.5) * vp.step;
        const py = priceY(pMid);
        const bh = Math.max(1, binH - 1);
        if (py + bh / 2 < T || py - bh / 2 > priceBot) continue;
        const inVa = pMid >= vp.val && pMid <= vp.vah;
        ctx.fillStyle = inVa ? (isLight ? 'rgba(41,98,255,0.16)' : 'rgba(91,141,239,0.22)') : (isLight ? 'rgba(100,116,139,0.11)' : 'rgba(148,163,184,0.12)');
        ctx.fillRect(L + 1, py - Math.max(1, binH / 2), Math.max(1, ratio * vpW), bh);
      }
      const _vpLine = (px, lbl, col, dash = [3, 3]) => {
        const y = priceY(px);
        if (y < T || y > priceBot) return;
        ctx.strokeStyle = col; ctx.lineWidth = 1; ctx.setLineDash(dash);
        ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + plotW, y); ctx.stroke(); ctx.setLineDash([]);
        leftQueue.push({ desiredY: y, anchorY: y, text: `${lbl} ${fmtPrice(px)}`, fg: col, border: col });
      };
      _vpLine(vp.poc, 'POC', isLight ? '#B45309' : '#FBBF24', []);
      _vpLine(vp.vah, 'VAH', isLight ? '#1D4ED8' : '#93C5FD');
      _vpLine(vp.val, 'VAL', isLight ? '#1D4ED8' : '#93C5FD');
    }

    // 1. Position Tool R:R Overlay Box — strictly validate geometry & live SL breach before drawing
    const livePx = (opts.currentPrice != null && Number.isFinite(Number(opts.currentPrice)) && Number(opts.currentPrice) > 0)
      ? Number(opts.currentPrice)
      : Number(c[n - 1]);
    const rawBox = opts.tradeBox || null;
    const boxGeo = rawBox ? validateTradePlanGeometry(rawBox, livePx, { tf }) : null;
    const boxBlocked = Boolean(rawBox && (
      rawBox.valid === false ||
      ['NO_TRADE', 'INVALID_TRADE_PLAN', 'SL_HIT', 'EXPIRED'].includes(String(rawBox.status || '').toUpperCase()) ||
      ['NO_TRADE', 'INVALID_TRADE_PLAN', 'SL_HIT', 'EXPIRED'].includes(String(rawBox.signalDecision || '').toUpperCase()) ||
      (boxGeo && !boxGeo.valid)
    ));
    const box = (showRrBox && rawBox && !boxBlocked && boxGeo && boxGeo.valid) ? rawBox : null;
    const refBoxDraw = (
      showRrBox && opts.showRefLevels !== false && !box && rawBox && boxGeo && boxGeo.valid &&
      ['NO_TRADE', 'REF_ONLY'].includes(String(rawBox.status || '').toUpperCase()) &&
      !['SL_HIT', 'INVALID_TRADE_PLAN', 'EXPIRED'].includes(String(rawBox.signalDecision || '').toUpperCase())
    ) ? rawBox : null;
    const missedInfo = (refBoxDraw || box) ? evalMissedEntry(refBoxDraw || box, livePx, slice) : null;
    const rawDir = rawBox ? _normDir(rawBox.direction) : '';
    const tlOpposesBox = Boolean(opts.trendline && opts.trendline.broken && rawBox && rawDir && !rawBox.isReference && !boxBlocked && _normDir(opts.trendline.direction) !== rawDir);
    if (refBoxDraw) {
      const rxStart = L + Math.max(0, n - rrProjBars) * slotW;
      const rxEnd = L + plotW - 6;
      const _refLine = (px, lbl, stroke, fg, border, dash = [5, 4], pinIfOffscreen = false) => {
        if (px == null || !Number.isFinite(Number(px))) return;
        const y = priceY(Number(px));
        if (y < T || y > priceBot) {
          if (pinIfOffscreen) {
            const below = y > priceBot;
            const arrow = below ? '↓' : '↑';
            const edgeNote = compact ? '' : (below ? ' · zoom out' : ' · zoom out');
            rightQueue.push({
              desiredY: below ? (priceBot - 7) : (T + 11),
              anchorY: below ? (priceBot - 2) : (T + 2),
              text: `${arrow} ${lbl}${edgeNote}`,
              fg,
              border,
            });
          }
          return;
        }
        ctx.strokeStyle = stroke;
        ctx.lineWidth = 1.05;
        ctx.setLineDash(dash);
        ctx.beginPath(); ctx.moveTo(rxStart, y); ctx.lineTo(rxEnd, y); ctx.stroke();
        ctx.setLineDash([]);
        rightQueue.push({ desiredY: y + 2, anchorY: y, text: lbl, fg, border });
      };
      const refTf = String(refBoxDraw.sourceTf || tf || '').toUpperCase();
      const refRawWhy = String(refBoxDraw.blockReason || '').toUpperCase();
      const refIs15mOff = refRawWhy.includes('TIMEFRAME_15M_DISABLED') || (refTf === '15M' && String(refBoxDraw.status || '').toUpperCase() === 'NO_TRADE');
      const refLowRr = refBoxDraw.rr1 != null && Number.isFinite(Number(refBoxDraw.rr1)) && Number(refBoxDraw.rr1) < 1.5;
      const refEntFg = (refIs15mOff || refLowRr)
        ? (isLight ? '#92400E' : '#FCD34D')
        : (isLight ? '#475569' : '#94A3B8');
      const refEntBorder = (refIs15mOff || refLowRr) ? 'rgba(245,158,11,0.45)' : 'rgba(148,163,184,0.38)';
      const refEntStroke = (refIs15mOff || refLowRr) ? 'rgba(245,158,11,0.36)' : 'rgba(148,163,184,0.38)';
      const refEntLbl = refIs15mOff
        ? (compact ? `REF OFF ${fmtPrice(refBoxDraw.entry)}` : `REF (15M OFF · NO TRADE) ${fmtPrice(refBoxDraw.entry)}`)
        : (refLowRr
          ? (compact ? `REF <1.5R ${fmtPrice(refBoxDraw.entry)}` : `REF (R:R<1.5 · NO TRADE) ${fmtPrice(refBoxDraw.entry)}`)
          : (compact ? `REF NT ${fmtPrice(refBoxDraw.entry)}` : `REF (NO TRADE) ${fmtPrice(refBoxDraw.entry)}`));
      _refLine(refBoxDraw.tp3, compact ? `REF TP3 ${fmtPrice(refBoxDraw.tp3)}` : `REF TP3 ${fmtPrice(refBoxDraw.tp3)} (1:${refBoxDraw.rr3 || '—'})`, 'rgba(16,185,129,0.28)', isLight ? '#065F46' : '#6EE7B7', 'rgba(16,185,129,0.26)', [2, 4]);
      _refLine(refBoxDraw.tp2, compact ? `REF TP2 ${fmtPrice(refBoxDraw.tp2)}` : `REF TP2 ${fmtPrice(refBoxDraw.tp2)} (1:${refBoxDraw.rr2 || '—'})`, 'rgba(22,163,74,0.32)', isLight ? '#14532D' : '#86EFAC', 'rgba(22,163,74,0.30)', [4, 4]);
      _refLine(refBoxDraw.tp1, compact ? `REF TP1 ${fmtPrice(refBoxDraw.tp1)}` : `REF TP1 ${fmtPrice(refBoxDraw.tp1)} (1:${refBoxDraw.rr1 || '—'})`, 'rgba(74,222,128,0.34)', isLight ? '#14532D' : '#BBF7D0', 'rgba(74,222,128,0.30)', [4, 4]);
      _refLine(refBoxDraw.entry, refEntLbl, refEntStroke, refEntFg, refEntBorder, [2, 3]);
      _refLine(refBoxDraw.sl, compact ? `REF SL ${fmtPrice(refBoxDraw.sl)}` : `REF SL ${fmtPrice(refBoxDraw.sl)} (${refTf})`, 'rgba(239,68,68,0.42)', isLight ? '#991B1B' : '#FCA5A5', 'rgba(239,68,68,0.34)', [5, 3], true);
    }
    if (showRrBox && rawBox && boxGeo && boxGeo.status === 'SL_HIT' && Number.isFinite(Number(rawBox.sl))) {
      const yHit = priceY(Number(rawBox.sl));
      if (yHit >= T && yHit <= priceBot) {
        ctx.strokeStyle = 'rgba(239, 68, 68, 0.85)';
        ctx.setLineDash([4, 3]);
        ctx.lineWidth = 1.25;
        ctx.beginPath(); ctx.moveTo(L, yHit); ctx.lineTo(L + plotW, yHit); ctx.stroke();
        ctx.setLineDash([]);
        rightQueue.push({
          desiredY: yHit + 2, anchorY: yHit,
          text: `SL_HIT ${fmtPrice(rawBox.sl)}`,
          fg: isLight ? '#991B1B' : '#FCA5A5',
          border: 'rgba(239,68,68,0.65)',
        });
      }
    }
    if (box) {
      const boxTp2 = box.tp2 != null && Number(box.tp2) > 0 ? Number(box.tp2) : box.tp1;
      const anchorIx = (box.source === 'TRENDLINE_BREAKOUT' && !tlOpposesBox && opts.trendline && opts.trendline.broken && opts.trendline.breakIndex >= 0 && opts.trendline.breakIndex < n)
        ? opts.trendline.breakIndex
        : Math.max(0, n - rrProjBars);
      const startIx = Math.max(0, Math.min(n - 2, anchorIx));
      const xStart = L + startIx * slotW;
      const projRight = Math.min(L + plotW - 6, Math.max(L + (startIx + rrProjBars) * slotW, L + n * slotW));
      const boxW = Math.max(46, projRight - xStart);
      const yEntry = priceY(box.entry);
      const ySl = priceY(box.sl);
      const yTp1 = priceY(box.tp1);
      const yTp2 = priceY(boxTp2);
      const yBandTop = priceY(box.entryZoneHigh != null ? box.entryZoneHigh : box.entry);
      const yBandBot = priceY(box.entryZoneLow != null ? box.entryZoneLow : box.entry);
      const isLiveAlert = opts.trailingSl != null && Number.isFinite(Number(opts.trailingSl));

      ctx.fillStyle = `rgba(22, 163, 74, ${rrAlpha})`;
      ctx.fillRect(xStart, Math.min(yEntry, yTp2), boxW, Math.abs(yTp2 - yEntry));
      ctx.strokeStyle = 'rgba(22, 163, 74, 0.72)';
      ctx.lineWidth = 1.15;
      ctx.beginPath(); ctx.moveTo(xStart, yTp2); ctx.lineTo(xStart + boxW, yTp2); ctx.stroke();

      ctx.strokeStyle = 'rgba(74, 222, 128, 0.80)';
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(xStart, yTp1); ctx.lineTo(xStart + boxW, yTp1); ctx.stroke();
      ctx.setLineDash([]);

      if (box.tp3 != null && Number.isFinite(Number(box.tp3))) {
        const yTp3 = priceY(box.tp3);
        if (yTp3 >= T && yTp3 <= priceBot) {
          ctx.strokeStyle = 'rgba(16, 185, 129, 0.55)';
          ctx.setLineDash([2, 4]);
          ctx.beginPath(); ctx.moveTo(xStart, yTp3); ctx.lineTo(xStart + boxW, yTp3); ctx.stroke();
          ctx.setLineDash([]);
          rightQueue.push({
            desiredY: yTp3 + 2, anchorY: yTp3,
            text: compact ? `TP3 ${fmtPrice(box.tp3)}` : `TP3 ${fmtPrice(box.tp3)} (1:${box.rr3 || '—'})`,
            fg: isLight ? '#065F46' : '#34D399', border: 'rgba(16,185,129,0.42)',
          });
        }
      }

      ctx.fillStyle = `rgba(239, 68, 68, ${Math.min(0.24, rrAlpha + 0.01)})`;
      ctx.fillRect(xStart, Math.min(yEntry, ySl), boxW, Math.abs(ySl - yEntry));
      ctx.strokeStyle = 'rgba(239, 68, 68, 0.76)';
      ctx.lineWidth = 1.15;
      ctx.beginPath(); ctx.moveTo(xStart, ySl); ctx.lineTo(xStart + boxW, ySl); ctx.stroke();

      ctx.fillStyle = `rgba(41, 98, 255, ${Math.min(0.20, rrAlpha + 0.03)})`;
      ctx.fillRect(xStart, Math.min(yBandTop, yBandBot), boxW, Math.max(3, Math.abs(yBandBot - yBandTop)));
      ctx.strokeStyle = 'rgba(91, 141, 239, 0.85)';
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(xStart, yEntry); ctx.lineTo(xStart + boxW, yEntry); ctx.stroke();

      // Crisp TradingView-style entry marker arrow anchored at the entry candle
      const markerX = Math.max(L + 8, Math.min(L + plotW - 10, L + (startIx + 0.5) * slotW));
      const isLongBox = box.direction === 'LONG';
      const markerCol = isLongBox ? '#089981' : '#F23645';
      const markerHalo = isLongBox ? 'rgba(8,153,129,0.22)' : 'rgba(242,54,69,0.22)';
      if (yEntry >= T + 6 && yEntry <= priceBot - 6) {
        ctx.fillStyle = markerHalo;
        ctx.beginPath();
        ctx.arc(markerX, yEntry, 7, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = markerCol;
        ctx.strokeStyle = isLight ? '#FFFFFF' : '#0B1220';
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        if (isLongBox) {
          ctx.moveTo(markerX, yEntry + 2);
          ctx.lineTo(markerX - 5, yEntry + 11);
          ctx.lineTo(markerX + 5, yEntry + 11);
        } else {
          ctx.moveTo(markerX, yEntry - 2);
          ctx.lineTo(markerX - 5, yEntry - 11);
          ctx.lineTo(markerX + 5, yEntry - 11);
        }
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }

      if (boxW >= 100) {
        const srcTag = isLiveAlert ? 'ACTIVE' : (box.source === 'OB_SETUP' ? 'OB ENTRY' : 'TL ENTRY');
        const entryTxt = `${isLongBox ? '▲' : '▼'} ${srcTag} ${fmtPrice(box.entry)}`;
        ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
        const etw = ctx.measureText(entryTxt).width;
        const ex = xStart + 4;
        const ey = Math.max(minLblY, Math.min(maxLblY, isLongBox ? yEntry - 11 : yEntry + 11));
        ctx.fillStyle = isLight ? 'rgba(255,255,255,0.94)' : 'rgba(11,18,32,0.90)';
        _roundRectPath(ctx, ex, ey - 5, etw + 8, 12, 2);
        ctx.fill();
        ctx.strokeStyle = isLiveAlert ? 'rgba(245,158,11,0.75)' : (isLongBox ? 'rgba(8,153,129,0.72)' : 'rgba(242,54,69,0.72)');
        ctx.lineWidth = 0.8;
        ctx.stroke();
        ctx.fillStyle = isLiveAlert ? (isLight ? '#B45309' : '#FBBF24') : (isLongBox ? (isLight ? '#047857' : '#34D399') : (isLight ? '#B91C1C' : '#FCA5A5'));
        ctx.textAlign = 'left';
        ctx.fillText(entryTxt, ex + 4, ey + 3.8);
      }

      const trailVal = isLiveAlert ? Number(opts.trailingSl) : null;
      const trailMatchesSl = trailVal != null && Math.abs(trailVal - box.sl) <= Math.max(1e-9, Math.abs(box.sl) * 0.0001);
      const srcTf = String(box.sourceTf || tf || '').toUpperCase();
      const boxAtr = Number(box.atr || 0) || calcAtr14(slice.h || [], slice.l || [], c);
      const eta1 = estimateTimeToLevel(box.entry, box.tp1, boxAtr, box.sourceTf || tf);
      const eta2 = estimateTimeToLevel(box.entry, boxTp2, boxAtr, box.sourceTf || tf);
      const etaSl = estimateTimeToLevel(box.entry, box.sl, boxAtr, box.sourceTf || tf);
      const t1Extra = eta1 ? ` · ${eta1.shortLabel}` : '';
      const t2Extra = eta2 ? ` · ${eta2.shortLabel}` : '';
      const slExtra = srcTf ? ` (${srcTf}${etaSl ? ' ' + etaSl.shortLabel : ''})` : '';
      rightQueue.push(
        { desiredY: yTp2 + 2, anchorY: yTp2, text: compact ? `TP2 ${fmtPrice(boxTp2)}${t2Extra}` : `TP2 ${fmtPrice(boxTp2)} (1:${box.rr2 || '—'}${t2Extra})`, fg: isLight ? '#14532D' : '#4ADE80', border: 'rgba(22,163,74,0.55)' },
        { desiredY: yTp1 + 2, anchorY: yTp1, text: compact ? `TP1 ${fmtPrice(box.tp1)}${t1Extra}` : `TP1 ${fmtPrice(box.tp1)} (1:${box.rr1}${t1Extra})`, fg: isLight ? '#14532D' : '#86EFAC', border: 'rgba(22,163,74,0.45)' },
        { desiredY: ySl + 2, anchorY: ySl, text: `${trailMatchesSl ? 'SL/TRL' : 'SL'} ${fmtPrice(box.sl)}${compact ? '' : slExtra}`, fg: trailMatchesSl ? (isLight ? '#B45309' : '#FBBF24') : (isLight ? '#991B1B' : '#FCA5A5'), border: trailMatchesSl ? 'rgba(245,158,11,0.58)' : 'rgba(239,68,68,0.55)' },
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

    const fullCloses = (opts.fullCloses && opts.fullCloses.length >= c.length) ? opts.fullCloses : c;
    const fcOffset = fullCloses.length - c.length;

    let lastVwap = null;
    if (showVwap) lastVwap = _drawCurve(calcVwapSeries(slice), colors.vwap || '#A855F7', [3, 2]);

    let lastSma = null;
    if (showSma) lastSma = _drawCurve(calcSmaSeries(fullCloses, smaP).slice(fcOffset), colors.sma || '#F59E0B', [2, 2]);

    let lastBbU = null;
    let lastBbL = null;
    if (showBb) {
      const bb = calcBollingerSeries(fullCloses, 20, 2);
      const u = bb.upper.slice(fcOffset);
      const m = bb.mid.slice(fcOffset);
      const lo = bb.lower.slice(fcOffset);
      const bbCol = colors.bb || '#38BDF8';
      ctx.save();
      ctx.fillStyle = isLight ? 'rgba(56,189,248,0.06)' : 'rgba(56,189,248,0.08)';
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < n; i++) {
        if (u[i] == null) continue;
        const x = L + (i + 0.5) * slotW;
        if (!started) { ctx.moveTo(x, priceY(u[i])); started = true; } else ctx.lineTo(x, priceY(u[i]));
      }
      for (let i = n - 1; i >= 0; i--) {
        if (lo[i] == null) continue;
        ctx.lineTo(L + (i + 0.5) * slotW, priceY(lo[i]));
      }
      if (started) { ctx.closePath(); ctx.fill(); }
      ctx.restore();
      lastBbU = _drawCurve(u, bbCol, [2, 2]);
      _drawCurve(m, 'rgba(148,163,184,0.65)', [4, 4]);
      lastBbL = _drawCurve(lo, bbCol, [2, 2]);
    }

    let lastEma50 = null;
    let lastEma200 = null;
    if (showEma) {
      lastEma50 = _drawCurve(calcEmaSeries(fullCloses, emaFastP).slice(fcOffset), colors.ema50 || '#EF4444');
      lastEma200 = _drawCurve(calcEmaSeries(fullCloses, emaSlowP).slice(fcOffset), colors.ema200 || '#2962FF');
    }

    // 3. Auto-drawn Trendline Breakout (dimmed if it opposes an owning LOCKED_ALERT / OB_SETUP box)
    const tl = showTrendline ? opts.trendline : null;
    if (tl) {
      const endIx = Math.min(n - 1, Math.max(tl.i2 + 6, n - 1));
      const x1 = L + (tl.i1 + 0.5) * slotW;
      const y1 = priceY(tl.p1);
      const x2 = L + (endIx + 0.5) * slotW;
      const y2 = priceY(tl.lineAt(endIx));
      if (tlOpposesBox) {
        ctx.strokeStyle = isLight ? 'rgba(180,83,9,0.40)' : 'rgba(245,158,11,0.38)';
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1.1;
      } else {
        ctx.strokeStyle = tl.broken ? (isLight ? '#0F172A' : '#F8FAFC') : (isLight ? 'rgba(15,23,42,0.65)' : 'rgba(226, 232, 240, 0.72)');
        ctx.lineWidth = tl.broken ? 2.2 : 1.5;
      }
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = tlOpposesBox ? 'rgba(245,158,11,0.55)' : (isLight ? '#0F172A' : '#F8FAFC');
      ctx.beginPath(); ctx.arc(x1, y1, 2.8, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(L + (tl.i2 + 0.5) * slotW, priceY(tl.p2), 2.8, 0, Math.PI * 2); ctx.fill();
    }

    // Dashed amber Trailing SL line from active tracked paper alert (suppressed when SL_HIT / invalid / expired)
    if (!boxBlocked && opts.trailingSl != null && Number.isFinite(Number(opts.trailingSl))) {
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

    // Intelligent collision-free rendering — prioritize active trade levels on right, cap clutter on left
    const maxLeft = Math.max(2, Math.floor((maxLblY - minLblY) / 18));
    const cappedLeft = leftQueue.slice(0, maxLeft);
    const leftPlaced = layoutAnnotations(cappedLeft, minLblY, maxLblY, 15);
    for (const it of leftPlaced) {
      _drawLabelChip(ctx, it.text, L + 5, it.y, it.anchorY, it.fg, chipBg, it.border, 'left');
    }
    const rightPlaced = layoutAnnotations(rightQueue, minLblY, maxLblY, 15);
    for (const it of rightPlaced) {
      const xAnchor = it.text && /^(REF ENT|REF \(|REF OFF|REF <1\.5R|REF NT)/.test(it.text) ? L + plotW - 4 : L + plotW - 10;
      _drawLabelChip(ctx, it.text, xAnchor, it.y, it.anchorY, it.fg, chipBg, it.border, 'right');
    }

    // Live dashed horizontal LTP guide line (TradingView #089981 / #F23645)
    const lastC = c[n - 1];
    const yLtp = Math.round(priceY(lastC)) + 0.5;
    const ltpBull = c[n - 1] >= (slice.o ? slice.o[n - 1] : lastC);
    ctx.strokeStyle = ltpBull ? 'rgba(8,153,129,0.72)' : 'rgba(242,54,69,0.72)';
    ctx.setLineDash([2, 3]);
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(L, yLtp); ctx.lineTo(L + plotW, yLtp); ctx.stroke();
    ctx.setLineDash([]);

    ctx.restore();

    // Collision-free Right-Axis Callout Pills (only show indicator pills clearly inside price pane)
    const inPane = (yVal) => Number.isFinite(yVal) && yVal >= T + 4 && yVal <= priceBot - 4;
    const pillSpecs = [
      { desiredY: yLtp, text: fmtPrice(lastC), bg: ltpBull ? '#089981' : '#F23645', fg: '#FFFFFF', subText: formatCountdown(tf) },
    ];
    if (showEma && lastEma50 != null && inPane(priceY(lastEma50))) {
      pillSpecs.push({ desiredY: priceY(lastEma50), text: fmtPrice(lastEma50), bg: colors.ema50 || '#DC2626', fg: '#FFFFFF' });
    }
    if (showEma && lastEma200 != null && inPane(priceY(lastEma200))) {
      pillSpecs.push({ desiredY: priceY(lastEma200), text: fmtPrice(lastEma200), bg: colors.ema200 || '#2962FF', fg: '#FFFFFF' });
    }
    if (showVwap && lastVwap != null && inPane(priceY(lastVwap))) {
      pillSpecs.push({ desiredY: priceY(lastVwap), text: fmtPrice(lastVwap), bg: colors.vwap || '#7C3AED', fg: '#FFFFFF' });
    }
    if (showSma && lastSma != null && inPane(priceY(lastSma))) {
      pillSpecs.push({ desiredY: priceY(lastSma), text: fmtPrice(lastSma), bg: colors.sma || '#D97706', fg: '#FFFFFF' });
    }
    const placedPills = layoutAxisPills(pillSpecs, T + 2, priceBot - 2);

    // Draw right-axis ticks suppressing any label that collides with a placed pill or hugs the divider
    if (Array.isArray(opts.axisTicks) && opts.axisTicks.length) {
      ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'left';
      ctx.fillStyle = isLight ? '#475569' : '#94A3B8';
      for (const tk of opts.axisTicks) {
        if (tk.py < T + 6 || tk.py > priceBot - 8) continue;
        const collides = placedPills.some((p) => Math.abs(tk.py - p.y) < p.h / 2 + 7);
        if (collides) continue;
        ctx.fillText(tk.label, W - R + 6, tk.py + 3.2);
      }
    }

    for (const p of placedPills) {
      _drawAxisPill(ctx, W, R, p);
    }

    // Top-left compact legend with swatch dots, live values, and off-range direction hints
    const tags = [];
    const showVals = plotW >= 420;
    const rangeHint = (val) => {
      if (val == null || !Number.isFinite(val)) return '';
      const py = priceY(val);
      if (py > priceBot + 2) return ' ↓';
      if (py < T - 2) return ' ↑';
      return '';
    };
    if (showEma) {
      const ema50Col = colors.ema50 || (isLight ? '#DC2626' : '#EF4444');
      const ema200Col = colors.ema200 || (isLight ? '#2563EB' : '#5B8DEF');
      const ema50Txt = showVals && lastEma50 != null ? `EMA ${emaFastP} ${fmtPrice(lastEma50)}${rangeHint(lastEma50)}` : `EMA ${emaFastP}`;
      const ema200Txt = showVals && lastEma200 != null ? `EMA ${emaSlowP} ${fmtPrice(lastEma200)}${rangeHint(lastEma200)}` : `EMA ${emaSlowP}`;
      tags.push({ text: ema50Txt, col: ema50Col, dot: ema50Col });
      tags.push({ text: ema200Txt, col: ema200Col, dot: ema200Col });
      if (lastEma50 != null && lastEma200 != null) {
        const isBull = lastEma50 >= lastEma200;
        tags.push({
          text: isBull ? 'EMA↑' : 'EMA↓',
          col: isBull ? (isLight ? '#15803D' : '#4ADE80') : (isLight ? '#B91C1C' : '#F87171'),
          badgeBg: isBull ? (isLight ? 'rgba(22,163,74,0.12)' : 'rgba(34,197,94,0.16)') : (isLight ? 'rgba(220,38,38,0.12)' : 'rgba(239,68,68,0.16)'),
        });
      }
    }
    if (showSma && lastSma != null) {
      tags.push({ text: showVals ? `SMA ${smaP} ${fmtPrice(lastSma)}` : `SMA ${smaP}`, col: colors.sma || '#F59E0B', dot: colors.sma || '#F59E0B' });
    }
    if (showBb && lastBbU != null && lastBbL != null) {
      tags.push({ text: 'BB(20,2)', col: colors.bb || '#38BDF8', dot: colors.bb || '#38BDF8' });
    }
    if (showOb && obZones.length) tags.push({ text: `OB:${obZones.length}`, col: isLight ? '#1D4ED8' : '#93C5FD' });
    if (showFvg && fvgZones.length) tags.push({ text: `FVG:${fvgZones.length}`, col: isLight ? '#0369A1' : '#7DD3FC' });
    if (showBos && bosEvents.length) tags.push({ text: `${bosEvents[bosEvents.length - 1].type}`, col: '#F59E0B' });
    if (showVp && vp) tags.push({ text: showVals ? `POC ${fmtPrice(vp.poc)}` : 'VP', col: isLight ? '#B45309' : '#FBBF24' });
    if (showVwap && lastVwap != null) {
      tags.push({
        text: showVals ? `VWAP ${fmtPrice(lastVwap)}${rangeHint(lastVwap)}` : 'VWAP',
        col: '#A855F7',
        dot: '#A855F7',
      });
    }
    // Legend MUST NEVER contradict the active/owning tradeBox direction.
    if (rawBox) {
      const idShort = rawBox.signalId ? ` #${String(rawBox.signalId).slice(-4)}` : '';
      const rawStatusU = String((boxGeo && !boxGeo.valid) ? boxGeo.status : (rawBox.signalDecision || rawBox.status || 'OK')).toUpperCase();
      if (rawStatusU === 'SL_HIT') {
        tags.push({
          text: `SL_HIT (${rawDir || '?'}${idShort})`,
          col: isLight ? '#B91C1C' : '#F87171',
          badgeBg: isLight ? 'rgba(220,38,38,0.12)' : 'rgba(239,68,68,0.18)',
        });
      } else if (rawStatusU === 'INVALID_TRADE_PLAN') {
        tags.push({
          text: `INVALID PLAN${idShort}`,
          col: isLight ? '#B91C1C' : '#F87171',
          badgeBg: isLight ? 'rgba(220,38,38,0.12)' : 'rgba(239,68,68,0.18)',
        });
      } else if (rawStatusU === 'EXPIRED') {
        tags.push({ text: `EXPIRED${idShort}`, col: '#F59E0B' });
      } else if (refBoxDraw) {
        const shortWhy = String(refBoxDraw.blockReason || 'NO_TRADE').split('(')[0].trim().slice(0, 26);
        const missedTag = missedInfo && missedInfo.missed
          ? (missedInfo.status === 'TP1_REACHED'
            ? ' · TP1 HIT'
            : (missedInfo.status === 'TP1_TESTED' ? ' · TP1 TESTED' : ` · MISSED 1:${missedInfo.remRrTp1.toFixed(2)}`))
          : '';
        const refLowRrTag = (refBoxDraw.rr1 != null && Number.isFinite(Number(refBoxDraw.rr1)) && Number(refBoxDraw.rr1) < 1.5)
          ? ` · R:R ${Number(refBoxDraw.rr1).toFixed(2)}<1.5`
          : '';
        tags.push({
          text: `REF ${refBoxDraw.direction} · ${refBoxDraw.source === 'REF_PLAN' ? 'NO BREAK' : shortWhy}${refLowRrTag}${missedTag}`,
          col: isLight ? '#B45309' : '#FBBF24',
          badgeBg: isLight ? 'rgba(217,119,6,0.12)' : 'rgba(245,158,11,0.16)',
        });
      } else if (box) {
        const ownerLbl = box.source === 'LOCKED_ALERT' ? 'LOCKED' : (box.source === 'OB_SETUP' ? 'OB' : 'TL');
        const missedTag = missedInfo && missedInfo.missed
          ? (missedInfo.status === 'TP1_REACHED' ? ' · TP1 HIT' : ` · MISSED 1:${missedInfo.remRrTp1.toFixed(2)}`)
          : '';
        tags.push({
          text: `${ownerLbl} ${box.direction}${idShort}${missedTag}`,
          col: missedInfo && missedInfo.missed
            ? (isLight ? '#B45309' : '#FBBF24')
            : (box.direction === 'LONG' ? (isLight ? '#15803D' : '#4ADE80') : (isLight ? '#B91C1C' : '#F87171')),
        });
      }
    }
    if (tl) {
      if (tlOpposesBox) {
        tags.push({
          text: 'OPPOSING TL IGNORED',
          col: isLight ? '#B45309' : '#FBBF24',
          badgeBg: isLight ? 'rgba(217,119,6,0.12)' : 'rgba(245,158,11,0.16)',
        });
      } else if (!rawBox || !rawDir || _normDir(tl.direction) === rawDir) {
        tags.push({ text: tl.broken ? `TL BREAK (${tl.direction})` : 'TL', col: isLight ? '#0F172A' : '#E2E8F0' });
      }
    }
    const volRatio = slice.v ? calcVolumeRatio(slice.v, 20) : null;
    if (volRatio != null && volRatio >= 1.5) tags.push({ text: `VOL ${volRatio}x`, col: '#F59E0B' });
    if (tags.length) {
      ctx.font = 'bold 9px ui-monospace, SFMono-Regular, Menlo, monospace';
      let totalW = 10;
      for (const tg of tags) {
        const extra = (tg.dot ? 9 : 0) + (tg.badgeBg ? 8 : 0);
        totalW += ctx.measureText(tg.text).width + extra + 10;
      }
      const barW = Math.min(plotW - 8, totalW);
      ctx.fillStyle = isLight ? 'rgba(255,255,255,0.92)' : 'rgba(11,18,32,0.88)';
      _roundRectPath(ctx, L + 4, T + 3, barW, 18, 4);
      ctx.fill();
      ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.10)' : 'rgba(148,163,184,0.16)';
      ctx.lineWidth = 1;
      ctx.stroke();
      let lx = L + 9;
      ctx.textAlign = 'left';
      for (const tg of tags) {
        const tw = ctx.measureText(tg.text).width;
        const itemW = tw + (tg.dot ? 9 : 0) + (tg.badgeBg ? 8 : 0);
        if (lx + itemW > L + plotW - 6) break;
        if (tg.badgeBg) {
          ctx.fillStyle = tg.badgeBg;
          _roundRectPath(ctx, lx - 1, T + 6, tw + 8, 12, 3);
          ctx.fill();
          ctx.fillStyle = tg.col;
          ctx.fillText(tg.text, lx + 3, T + 15);
          lx += itemW + 8;
        } else {
          if (tg.dot) {
            ctx.fillStyle = tg.dot;
            ctx.beginPath();
            ctx.arc(lx + 2.5, T + 12, 2.5, 0, Math.PI * 2);
            ctx.fill();
            lx += 8;
          }
          ctx.fillStyle = tg.col;
          ctx.fillText(tg.text, lx, T + 15);
          lx += tw + 11;
        }
      }
    }
    return { placedPills, lastEma50, lastEma200, lastVwap };
  }

  const api = {
    fmtPrice,
    calcEmaSeries,
    calcSmaSeries,
    calcBollingerSeries,
    calcRsiSeries,
    calcMacdSeries,
    calcVwapSeries,
    calcAtr14,
    calcRsi14,
    calcVolumeRatio,
    calcVolumeProfile,
    classifyRegime,
    evaluateSignalQuality,
    detectKeyLevels,
    detectOrderBlockZones,
    detectFairValueGaps,
    detectStructureBreaks,
    detectTrendlineBreakout,
    MARKET_SL_TP_PROFILES,
    setChartEdgeStats,
    getChartBacktestEdge,
    computeSignalId,
    validateTradePlanGeometry,
    evalMissedEntry,
    nudgeOffRoundNumber,
    computePositionSizeAndTax,
    buildTradeBoxLevels,
    estimateTimeToLevel,
    formatCountdown,
    layoutAxisPills,
    layoutAnnotations,
    drawOscillatorPane,
    drawBreakoutOverlays,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  root.TradeAIBreakout = api;
})(typeof window !== 'undefined' ? window : globalThis);
