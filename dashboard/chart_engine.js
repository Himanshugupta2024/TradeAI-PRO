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

  // ── 3. Shared Interactive OHLCV Chart (Forex + Commodities — Crypto Parity) ──
  const CE_DRAWINGS_KEY = 'tradeai_chart_drawings_v1';
  const CE_DRAW_COLORS = ['#38BDF8', '#F59E0B', '#10B981', '#EF4444', '#94A3B8'];
  const _ceUndoStacks = Object.create(null);
  const _ceLiveMem = Object.create(null);

  function _injectTerminalChromeStyles() {
    if (typeof document === 'undefined' || document.getElementById('ceProChromeCss')) return;
    const st = document.createElement('style');
    st.id = 'ceProChromeCss';
    st.textContent = `
      .ce-workspace {
        display: grid;
        grid-template-columns: 38px minmax(0, 1fr);
        border: 1px solid var(--border-subtle);
        border-radius: 6px;
        background: var(--surface-2);
        overflow: hidden;
        position: relative;
      }
      .ce-workspace .ce-chart-wrap {
        border: none !important;
        border-radius: 0 !important;
      }
      .ce-tool-rail {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 1px;
        padding: 3px 3px;
        background: var(--surface-1);
        border-right: 1px solid var(--border-subtle);
        overflow-y: auto;
        overflow-x: hidden;
        scrollbar-width: none;
        max-height: 460px;
      }
      .ce-tool-rail::-webkit-scrollbar { display: none; width: 0; height: 0; }
      .ce-tool-btn {
        width: 28px; height: 21px; min-height: 21px; padding: 0;
        border-radius: 4px; border: 1px solid transparent;
        background: transparent; color: var(--text-2);
        display: inline-flex; align-items: center; justify-content: center;
        cursor: pointer; flex-shrink: 0;
        transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
      }
      .ce-tool-btn svg {
        width: 13px; height: 13px;
        stroke: currentColor; stroke-width: 1.75;
        stroke-linecap: round; stroke-linejoin: round; fill: none;
      }
      .ce-tool-btn:hover { background: var(--surface-2); color: var(--text-1); }
      .ce-tool-btn.active {
        background: var(--accent-brand-soft, rgba(59,130,246,0.16));
        color: var(--accent-brand-light, #60a5fa);
        border-color: var(--border-accent, rgba(59,130,246,0.45));
      }
      [data-theme="light"] .ce-tool-btn.active {
        color: var(--accent-brand-strong, #1d4ed8);
      }
      .ce-tool-sep { width: 20px; height: 1px; background: var(--border-subtle); margin: 1px 0; flex-shrink: 0; }
      .ce-draw-hint {
        display: none; position: absolute; left: 50%; top: 8px; transform: translateX(-50%);
        z-index: 12; pointer-events: none; white-space: nowrap;
        font-family: var(--font-num, monospace); font-size: 0.62rem; font-weight: 600;
        padding: 3px 8px; border-radius: 5px;
        background: var(--surface-1); color: var(--text-1);
        border: 1px solid var(--accent-brand, #3b82f6);
      }
      .ce-draw-hint.is-on { display: block; }
      .ce-pos-bar {
        position: absolute; top: 32px; left: 50%; transform: translateX(-50%);
        display: none; align-items: center; justify-content: center; gap: 4px; flex-wrap: nowrap;
        padding: 3px 6px; border-radius: 6px;
        background: var(--surface-1); border: 1px solid var(--border-subtle);
        font-family: var(--font-num, monospace); font-size: 0.62rem; color: var(--text-1);
        z-index: 14; white-space: nowrap; max-width: calc(100% - 16px); overflow-x: auto;
      }
      .ce-pos-bar.is-on { display: flex; }
      .ce-pos-bar button {
        border: 1px solid var(--border-subtle); background: var(--surface-2); color: var(--text-1);
        border-radius: 4px; padding: 2px 5px; font-size: 0.59rem; font-weight: 600; cursor: pointer;
      }
      .ce-pos-bar button:hover { border-color: var(--accent-brand, #3b82f6); color: var(--accent-brand, #3b82f6); }
      .ce-pos-bar button.is-del { color: var(--bear-text, #f87171); }
      .ce-pos-bar button.is-lock { border-color: var(--warn, #f59e0b); color: var(--warn-text, #fbbf24); }
      .ce-pos-bar .ce-swatch {
        width: 11px; height: 11px; min-width: 11px; padding: 0; border-radius: 99px;
        border: 1.5px solid transparent; cursor: pointer; display: inline-block;
      }
      .ce-pos-bar .ce-swatch.is-active { border-color: var(--text-1); transform: scale(1.12); }
      .ce-workspace.is-fullscreen,
      .ce-workspace:fullscreen,
      .ce-workspace:-webkit-full-screen {
        position: fixed !important; inset: 0 !important; z-index: 9999 !important;
        width: 100vw !important; height: 100dvh !important;
        border: none !important; border-radius: 0 !important;
        background: var(--canvas, #080a0f) !important;
      }
      .ce-workspace.is-fullscreen .ce-tool-rail,
      .ce-workspace:fullscreen .ce-tool-rail { max-height: 100dvh !important; }
      .ce-workspace.is-fullscreen .ce-chart-wrap,
      .ce-workspace:fullscreen .ce-chart-wrap { height: 100dvh !important; }
      .ce-card-expanded {
        position: fixed !important; inset: 0 !important; z-index: 100000 !important;
        margin: 0 !important; border-radius: 0 !important; border: none !important;
        width: 100vw !important; height: 100dvh !important;
        overflow-y: auto !important; overflow-x: hidden !important;
        background: var(--canvas, #080a0f) !important;
        padding: 0.75rem 0.9rem 1.25rem !important;
        box-sizing: border-box !important;
      }
      .ce-card-expanded .ce-chart-wrap {
        height: max(460px, calc(100dvh - 175px)) !important;
      }
      .ce-card-expanded .ce-tool-rail {
        max-height: max(460px, calc(100dvh - 175px)) !important;
      }
      .ce-hdr-sep {
        display: inline-block; width: 1px; height: 16px;
        background: var(--border-subtle); margin: 0 2px; flex-shrink: 0;
      }
      .ce-hdr-btn {
        font-size: 0.66rem; padding: 0.18rem 0.42rem; min-height: 22px;
        font-weight: 600; font-family: var(--font-num, monospace);
        font-variant-numeric: tabular-nums;
      }
      .ce-hdr-btn.is-paper {
        border-color: var(--border-accent, rgba(59,130,246,0.45));
        color: var(--accent-brand-light, #60a5fa);
        background: var(--accent-brand-soft, rgba(59,130,246,0.12));
      }
      [data-theme="light"] .ce-hdr-btn.is-paper {
        color: var(--accent-brand-strong, #1d4ed8);
      }
      .ce-hdr-btn.is-paper.active,
      .ce-hdr-btn.is-expand.active {
        background: var(--accent-brand, #2563eb);
        color: #ffffff !important;
        border-color: var(--accent-brand, #2563eb);
      }
      .ce-paper-dock {
        margin-top: 0.55rem; padding: 0.65rem 0.75rem;
        border: 1px solid var(--border-subtle); border-radius: 6px;
        background: var(--surface-1); color: var(--text-1);
        font-size: 0.71rem; display: none;
      }
      .ce-paper-dock.is-open { display: block; }
      .ce-pd-head {
        display: flex; justify-content: space-between; align-items: center;
        flex-wrap: wrap; gap: 0.45rem; margin-bottom: 0.45rem;
      }
      .ce-pd-stats {
        font-family: var(--font-num, monospace); font-variant-numeric: tabular-nums;
        font-size: 0.67rem; color: var(--text-2); margin-bottom: 0.5rem;
        display: flex; flex-wrap: wrap; gap: 0.35rem 0.65rem; align-items: center;
      }
      .ce-pd-stats b { color: var(--text-1); }
      .ce-pd-grid {
        display: grid; grid-template-columns: repeat(5, minmax(0, 1fr));
        gap: 0.42rem; margin: 0.45rem 0;
      }
      @media (max-width: 780px) {
        .ce-pd-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      }
      .ce-pd-field { display: flex; flex-direction: column; gap: 2px; }
      .ce-pd-field label {
        font-size: 0.59rem; text-transform: uppercase; letter-spacing: 0.04em;
        color: var(--text-2); font-weight: 600;
      }
      .ce-pd-field input, .ce-pd-field select {
        background: var(--surface-2); color: var(--text-1);
        border: 1px solid var(--border-subtle); border-radius: 4px;
        padding: 0.28rem 0.4rem; font-size: 0.71rem;
        font-family: var(--font-num, monospace); font-variant-numeric: tabular-nums;
        min-width: 0; width: 100%; box-sizing: border-box;
      }
      .ce-pd-form {
        padding: 0.55rem 0.6rem; margin-bottom: 0.55rem;
        border: 1px solid var(--border-subtle); border-radius: 6px;
        background: var(--surface-2);
      }
      .ce-pd-preview {
        margin-top: 0.35rem; font-size: 0.66rem;
        font-family: var(--font-num, monospace); font-variant-numeric: tabular-nums;
        color: var(--text-2); line-height: 1.45;
        overflow-wrap: anywhere;
      }
      .ce-pd-msg {
        margin-top: 0.35rem; font-size: 0.67rem; font-weight: 600;
        padding: 0.3rem 0.5rem; border-radius: 4px; display: none;
        overflow-wrap: anywhere;
      }
      .ce-pd-msg.is-ok { display: block; background: rgba(16,185,129,0.14); color: var(--bull-text, #4ade80); border: 1px solid rgba(16,185,129,0.35); }
      .ce-pd-msg.is-err { display: block; background: rgba(239,68,68,0.14); color: var(--bear-text, #f87171); border: 1px solid rgba(239,68,68,0.35); }
      .ce-pd-list { display: flex; flex-direction: column; gap: 0.4rem; max-height: 260px; overflow-y: auto; }
      .ce-pd-card {
        border: 1px solid var(--border-subtle); border-radius: 5px;
        background: var(--surface-2); padding: 0.45rem 0.55rem;
        font-family: var(--font-num, monospace); font-variant-numeric: tabular-nums;
        font-size: 0.67rem;
      }
      .ce-pd-card-top {
        display: flex; justify-content: space-between; align-items: center;
        gap: 0.35rem; flex-wrap: wrap; margin-bottom: 0.25rem;
      }
      .ce-pd-card-meta {
        display: flex; gap: 0.4rem 0.7rem; flex-wrap: wrap; color: var(--text-2);
      }
      .ce-pd-card-meta strong { color: var(--text-1); }
      .ce-pd-rail {
        position: relative; height: 5px; border-radius: 99px;
        background: var(--surface-3, rgba(148,163,184,0.22));
        margin: 0.35rem 0 0.2rem; overflow: visible;
      }
      .ce-pd-rail-fill {
        position: absolute; top: 0; bottom: 0; border-radius: 99px;
        background: linear-gradient(90deg, rgba(239,68,68,0.65), rgba(59,130,246,0.65), rgba(16,185,129,0.75));
      }
      .ce-pd-rail-dot {
        position: absolute; top: -2.5px; width: 3px; height: 10px;
        border-radius: 2px; transform: translateX(-50%);
      }
      .ce-pd-empty { color: var(--text-2); font-size: 0.68rem; padding: 0.45rem 0; }
      .ce-pd-primary {
        background: var(--accent-brand, #2563eb); color: #fff;
        border: 1px solid var(--accent-brand, #2563eb); border-radius: 4px;
        padding: 0.28rem 0.68rem; font-size: 0.68rem; font-weight: 700; cursor: pointer;
      }
      .ce-pd-primary:hover { filter: brightness(1.08); }
      .ce-pd-authbar {
        display: none; margin-bottom: 0.5rem; padding: 0.5rem 0.6rem;
        border: 1px solid var(--warn, #d97706); border-radius: 6px;
        background: var(--surface-2);
        align-items: center; gap: 0.45rem; flex-wrap: wrap;
      }
      .ce-pd-authbar.is-open { display: flex; }
      .ce-pd-authbar-lbl {
        font-size: 0.66rem; font-weight: 600; color: var(--warn-text, #fbbf24);
        flex: 1 1 200px;
      }
      .ce-pd-authbar input[type="password"] {
        background: var(--surface-1); color: var(--text-1);
        border: 1px solid var(--border-subtle); border-radius: 4px;
        padding: 0.28rem 0.48rem; font-size: 0.71rem;
        font-family: var(--font-num, monospace);
        min-width: 170px; flex: 1 1 180px; max-width: 280px;
        box-sizing: border-box;
      }
      .ce-hdr-btn.is-unlocked {
        border-color: rgba(16,185,129,0.5);
        color: var(--bull-text, #4ade80);
      }
      @media (max-width: 640px) {
        .ce-workspace { grid-template-columns: 32px minmax(0, 1fr); }
        .ce-tool-btn { width: 24px; height: 24px; min-height: 24px; }
        .ce-tool-rail { max-height: 300px; }
        .ce-chart-wrap { height: 300px !important; }
        .ce-card-expanded .ce-chart-wrap { height: calc(100dvh - 230px) !important; }
      }
    `;
    document.head.appendChild(st);
  }

  function _ceKey(st, opts) {
    const mkt = String((opts && opts.market) || (opts && opts.activeTabId === 'commodityTab' ? 'COMMODITY' : 'FOREX')).toUpperCase();
    return `${mkt}:${String((st && st.symbol) || 'UNKNOWN').toUpperCase()}`;
  }

  function _loadCeDrawings(key) {
    if (Array.isArray(_ceLiveMem[key])) return _ceLiveMem[key];
    try {
      const all = JSON.parse(localStorage.getItem(CE_DRAWINGS_KEY) || '{}');
      const raw = Array.isArray(all[key]) ? all[key] : [];
      const cpt = root.CryptoProTools;
      if (cpt && typeof cpt.ensureDrawingIds === 'function') {
        const res = cpt.ensureDrawingIds(raw);
        if (res.changed) {
          all[key] = res.list;
          localStorage.setItem(CE_DRAWINGS_KEY, JSON.stringify(all));
        }
        return res.list;
      }
      return raw;
    } catch (_) { return []; }
  }

  function _saveCeDrawings(key, list) {
    const trimmed = Array.isArray(list) ? list.slice(-40) : [];
    delete _ceLiveMem[key];
    try {
      const all = JSON.parse(localStorage.getItem(CE_DRAWINGS_KEY) || '{}');
      all[key] = trimmed;
      localStorage.setItem(CE_DRAWINGS_KEY, JSON.stringify(all));
    } catch (_) {}
  }

  function _pushCeUndo(key, prev) {
    const stack = _ceUndoStacks[key] || (_ceUndoStacks[key] = []);
    stack.push(JSON.stringify(Array.isArray(prev) ? prev : []));
    if (stack.length > 30) stack.shift();
  }

  function _commitCeDrawings(key, nextList, prev) {
    if (Array.isArray(prev)) _pushCeUndo(key, prev);
    _saveCeDrawings(key, nextList);
  }

  function _xForChartTime(ts, tArr, L, slotW, n, tfStr) {
    const idx = tArr.findIndex((x) => x >= ts);
    if (idx >= 0) return L + (idx + 0.5) * slotW;
    const lastT = tArr.length ? tArr[tArr.length - 1] : 0;
    const step = (tArr.length >= 2) ? Math.max(60000, tArr[tArr.length - 1] - tArr[tArr.length - 2]) : _tfMs(tfStr);
    const extraBars = lastT > 0 && ts > lastT ? Math.min(40, (ts - lastT) / Math.max(1, step)) : 0;
    return L + (n - 1 + 0.5 + extraBars) * slotW;
  }

  function _ceStepMs(tArr, tfStr) {
    if (Array.isArray(tArr) && tArr.length >= 2) return Math.max(60000, tArr[tArr.length - 1] - tArr[tArr.length - 2]);
    return _tfMs(tfStr);
  }

  function _ceFmtPx(v, dec) {
    if (!Number.isFinite(Number(v))) return '—';
    return Number(v).toFixed(dec);
  }

  function _ceVisPriceStep(st, pct) {
    const lay = st.layout;
    if (lay && typeof lay.yToPrice === 'function') {
      const span = Math.abs(lay.yToPrice(lay.T) - lay.yToPrice(lay.priceBot));
      if (Number.isFinite(span) && span > 0) return span * pct;
    }
    const last = Array.isArray(st.candles) && st.candles.length ? Number(st.candles[st.candles.length - 1].close) : 1;
    return last > 0 ? last * pct * 0.5 : 1;
  }

  function _initCeState(st) {
    if (st.drawTool == null) st.drawTool = 'pan';
    if (st.drawPending === undefined) st.drawPending = null;
    if (st.drawHoverPt === undefined) st.drawHoverPt = null;
    if (st.selectedDrawId === undefined) st.selectedDrawId = null;
    if (st.hoverDrawId === undefined) st.hoverDrawId = null;
    if (st.hoverPrice === undefined) st.hoverPrice = null;
    if (!st.overlays) st.overlays = { ema: true, tl: true, rr: true, sr: true, ob: true, bb: false };
    if (st.overlays.vol === undefined) st.overlays.vol = true;
    if (st.overlays.tl === undefined) st.overlays.tl = true;
    if (st.overlays.sma === undefined) st.overlays.sma = false;
    if (st.overlays.vwap === undefined) st.overlays.vwap = false;
    if (st.overlays.fvg === undefined) st.overlays.fvg = false;
    if (st.overlays.bos === undefined) st.overlays.bos = false;
    if (st.overlays.vp === undefined) st.overlays.vp = false;
  }

  function _setCeDrawTool(st, ids, tool) {
    st.drawTool = tool || 'pan';
    st.drawPending = null;
    st.drawHoverPt = null;
    if (st.wsEl) {
      st.wsEl.querySelectorAll('[data-ce-tool]').forEach((b) => {
        b.classList.toggle('active', b.getAttribute('data-ce-tool') === st.drawTool);
      });
    }
    const labels = {
      hline: 'Click chart to place H-Line · Esc cancels',
      vline: 'Click chart to place V-Line · Esc cancels',
      trendline: 'Click 2 points for Trendline · Esc cancels',
      rect: 'Click 2 corners for Zone · Esc cancels',
      fib: 'Click 2 swings for Fib · Esc cancels',
      text: 'Click chart to add Note · Esc cancels',
      measure: 'Click start & end bar to Measure · Esc cancels',
      longpos: 'Click entry for Long R:R box · Esc cancels',
      shortpos: 'Click entry for Short R:R box · Esc cancels',
    };
    if (st.hintEl) {
      if (labels[st.drawTool]) { st.hintEl.textContent = labels[st.drawTool]; st.hintEl.classList.add('is-on'); }
      else st.hintEl.classList.remove('is-on');
    }
    const cv = document.getElementById(ids.canvas);
    if (cv) cv.style.cursor = st.drawTool === 'pan' ? 'grab' : 'crosshair';
  }

  function _syncCeActionBar(st, ids, opts) {
    const bar = st.barEl;
    if (!bar) return;
    const cpt = root.CryptoProTools;
    const key = _ceKey(st, opts);
    const list = _loadCeDrawings(key);
    const item = st.selectedDrawId ? list.find((d) => d && d.id === st.selectedDrawId) : null;
    if (!cpt || !item) {
      bar.classList.remove('is-on');
      bar.innerHTML = '';
      return;
    }
    const decFn = opts.decFn || (() => 2);
    const dec = decFn(st.symbol, item.entry || item.p1 || 1);
    const fmtP = (x) => _ceFmtPx(x, dec);
    const isPos = item.type === 'longpos' || item.type === 'shortpos';
    const isLocked = Boolean(item.locked);
    const redraw = () => {
      _syncCeActionBar(st, ids, opts);
      drawOhlcvChart(st, ids, opts);
    };
    let lblHtml = '';
    if (isPos) {
      const m = cpt.computePosMetrics(item);
      const col = (!m.valid || m.rr < 1.5) ? 'var(--warn-text,#fbbf24)' : (m.direction === 'LONG' ? 'var(--bull-text,#4ade80)' : 'var(--bear-text,#f87171)');
      lblHtml = `<span style="color:${col};font-weight:700;">${_esc(m.direction)} ${m.valid ? '1:' + m.rr.toFixed(2) : 'INVALID'}</span><span>SL ${m.riskPct}% · TP ${m.rewardPct}%</span>`;
    } else {
      const nm = { hline: 'H-Line', vline: 'V-Line', trendline: 'Trendline', rect: 'Rect', fib: 'Fib', text: 'Note', measure: 'Ruler' }[item.type] || 'Drawing';
      const extra = item.type === 'hline' ? fmtP(item.p1) : (item.type === 'text' ? String(item.text || '').slice(0, 14) : '');
      lblHtml = `<span style="font-weight:700;color:${_esc(item.color || 'var(--text-1)')};">${_esc(nm)}${isLocked ? ' (Locked)' : ''}</span>${extra ? `<span>${_esc(extra)}</span>` : ''}`;
    }
    const nudgeHtml = (!isLocked && item.type !== 'vline')
      ? `<button type="button" data-ce-act="up" title="Move up (ArrowUp)">▲</button><button type="button" data-ce-act="down" title="Move down (ArrowDown)">▼</button>`
      : '';
    const swatchHtml = (!isPos && !isLocked)
      ? CE_DRAW_COLORS.map((c) => `<button type="button" class="ce-swatch${String(item.color || '#38BDF8').toUpperCase() === c ? ' is-active' : ''}" data-ce-col="${c}" style="background:${c};" aria-label="Color ${c}"></button>`).join('')
      : '';
    const editHtml = (!isLocked && (item.type === 'text' || item.type === 'hline'))
      ? `<button type="button" data-ce-act="edit">Edit</button>`
      : '';
    bar.innerHTML = lblHtml + nudgeHtml + swatchHtml + editHtml
      + `<button type="button" class="${isLocked ? 'is-lock' : ''}" data-ce-act="lock">${isLocked ? 'Unlock' : 'Lock'}</button>`
      + `<button type="button" data-ce-act="dup">Dup</button>`
      + `<button type="button" class="is-del" data-ce-act="del"${isLocked ? ' disabled style="opacity:.45;cursor:not-allowed;"' : ''}>Delete</button>`
      + `<button type="button" data-ce-act="close" title="Deselect (Esc)">✕</button>`;

    const editItem = () => {
      if (isLocked) return;
      const cur = _loadCeDrawings(key);
      const ix = cur.findIndex((x) => x && x.id === item.id);
      if (ix < 0) return;
      if (item.type === 'text') {
        const nxt = window.prompt('Edit annotation text (max 36 chars):', item.text || 'Key Zone');
        if (nxt != null && nxt.trim()) {
          const prev = cur.slice();
          cur[ix] = Object.assign({}, item, { text: nxt.trim().slice(0, 36) });
          _commitCeDrawings(key, cur, prev);
          redraw();
        }
      } else if (item.type === 'hline') {
        const raw = window.prompt('Set exact H-Line price:', String(item.p1));
        const pv = Number(raw);
        if (raw != null && Number.isFinite(pv) && pv > 0) {
          const prev = cur.slice();
          cur[ix] = Object.assign({}, item, { p1: pv });
          _commitCeDrawings(key, cur, prev);
          redraw();
        }
      }
    };
    bar.querySelector('[data-ce-act="up"]')?.addEventListener('click', () => {
      const cur = _loadCeDrawings(key);
      const ix = cur.findIndex((x) => x && x.id === item.id);
      if (ix < 0) return;
      const prev = cur.slice();
      cur[ix] = cpt.nudgeDrawingPrice(cur[ix], _ceVisPriceStep(st, 0.015));
      _commitCeDrawings(key, cur, prev);
      redraw();
    });
    bar.querySelector('[data-ce-act="down"]')?.addEventListener('click', () => {
      const cur = _loadCeDrawings(key);
      const ix = cur.findIndex((x) => x && x.id === item.id);
      if (ix < 0) return;
      const prev = cur.slice();
      cur[ix] = cpt.nudgeDrawingPrice(cur[ix], -_ceVisPriceStep(st, 0.015));
      _commitCeDrawings(key, cur, prev);
      redraw();
    });
    bar.querySelectorAll('[data-ce-col]').forEach((sw) => {
      sw.addEventListener('click', () => {
        const cur = _loadCeDrawings(key);
        const ix = cur.findIndex((x) => x && x.id === item.id);
        if (ix < 0) return;
        const prev = cur.slice();
        cur[ix] = Object.assign({}, cur[ix], { color: sw.getAttribute('data-ce-col') });
        _commitCeDrawings(key, cur, prev);
        redraw();
      });
    });
    bar.querySelector('[data-ce-act="edit"]')?.addEventListener('click', editItem);
    bar.querySelector('[data-ce-act="lock"]')?.addEventListener('click', () => {
      const cur = _loadCeDrawings(key);
      const ix = cur.findIndex((x) => x && x.id === item.id);
      if (ix < 0) return;
      const prev = cur.slice();
      cur[ix] = Object.assign({}, cur[ix], { locked: !cur[ix].locked });
      _commitCeDrawings(key, cur, prev);
      redraw();
    });
    bar.querySelector('[data-ce-act="dup"]')?.addEventListener('click', () => {
      const cur = _loadCeDrawings(key);
      const tArr = (st.layout && st.layout.t) || [];
      const clone = cpt.duplicateDrawing(item, _ceVisPriceStep(st, 0.025), _ceStepMs(tArr, st.tf) * 2);
      if (!clone) return;
      const prev = cur.slice();
      cur.push(clone);
      _commitCeDrawings(key, cur, prev);
      st.selectedDrawId = clone.id;
      redraw();
    });
    bar.querySelector('[data-ce-act="del"]')?.addEventListener('click', () => {
      if (isLocked) return;
      const cur = _loadCeDrawings(key);
      const prev = cur.slice();
      _commitCeDrawings(key, cur.filter((x) => x && x.id !== item.id), prev);
      st.selectedDrawId = null;
      st.hoverDrawId = null;
      redraw();
    });
    bar.querySelector('[data-ce-act="close"]')?.addEventListener('click', () => {
      st.selectedDrawId = null;
      redraw();
    });
    bar.classList.add('is-on');
  }

  function _undoCeDrawing(st, ids, opts) {
    const key = _ceKey(st, opts);
    const stack = _ceUndoStacks[key];
    if (stack && stack.length) {
      try {
        const restored = JSON.parse(stack.pop());
        _saveCeDrawings(key, Array.isArray(restored) ? restored : []);
        if (st.selectedDrawId && !(restored || []).some((d) => d && d.id === st.selectedDrawId)) st.selectedDrawId = null;
        _syncCeActionBar(st, ids, opts);
        drawOhlcvChart(st, ids, opts);
        return;
      } catch (_) {}
    }
    const list = _loadCeDrawings(key);
    if (!list.length) return;
    list.pop();
    _saveCeDrawings(key, list);
    if (st.selectedDrawId && !list.some((d) => d && d.id === st.selectedDrawId)) st.selectedDrawId = null;
    _syncCeActionBar(st, ids, opts);
    drawOhlcvChart(st, ids, opts);
  }

  function _toggleCeFullscreen(st, ids, opts, forceState) {
    const card = st.cardEl || st.wsEl;
    if (!card) return;
    const isCard = Boolean(st.cardEl);
    const cls = isCard ? 'ce-card-expanded' : 'is-fullscreen';
    const active = card.classList.contains(cls) || document.fullscreenElement === card;
    const next = typeof forceState === 'boolean' ? forceState : !active;
    if (next) {
      if (isCard && card.parentNode && card.parentNode !== document.body) {
        st._expandPh = document.createComment('ce-expand-anchor');
        card.parentNode.insertBefore(st._expandPh, card);
        document.body.appendChild(card);
      }
      card.classList.add(cls);
      document.body.style.overflow = 'hidden';
      if (!isCard && typeof card.requestFullscreen === 'function') {
        try { const p = card.requestFullscreen(); if (p && typeof p.catch === 'function') p.catch(() => {}); } catch (_) {}
      }
    } else {
      if (document.fullscreenElement === card && typeof document.exitFullscreen === 'function') {
        try { const p = document.exitFullscreen(); if (p && typeof p.catch === 'function') p.catch(() => {}); } catch (_) {}
      }
      card.classList.remove(cls);
      if (st.wsEl) st.wsEl.classList.remove('is-fullscreen');
      if (isCard && st._expandPh && st._expandPh.parentNode) {
        st._expandPh.parentNode.insertBefore(card, st._expandPh);
        st._expandPh.parentNode.removeChild(st._expandPh);
        st._expandPh = null;
      }
      document.body.style.overflow = '';
    }
    if (st.expandBtnEl) {
      st.expandBtnEl.classList.toggle('active', next);
      st.expandBtnEl.textContent = next ? '✕ Exit' : '⛶ Expand';
      st.expandBtnEl.setAttribute('aria-pressed', next ? 'true' : 'false');
    }
    setTimeout(() => drawOhlcvChart(st, ids, opts), 60);
    setTimeout(() => drawOhlcvChart(st, ids, opts), 220);
  }

  function _ceApiBase() {
    return typeof root.API_BASE === 'string' ? root.API_BASE : '';
  }

  function _ceMarketName(opts) {
    return String((opts && opts.market) || (opts && opts.activeTabId === 'commodityTab' ? 'COMMODITY' : 'FOREX')).toUpperCase();
  }

  function _ceNormTf(tf) {
    const t = String(tf || '1h').toLowerCase();
    return t === '1day' ? '1d' : (t === '15m' || t === '1h' || t === '4h' || t === '1d' ? t : '1h');
  }

  function _ceSafePf(winR, lossR, n) {
    if (n < 30) return '— (<30)';
    if (lossR <= 0) return winR > 0 ? '∞' : '—';
    return (winR / lossR).toFixed(2);
  }

  function _ceCalcAtr14(candles) {
    if (!Array.isArray(candles) || candles.length < 15) return 0;
    if (root.TradeAIBreakout && typeof root.TradeAIBreakout.calcAtr14 === 'function') {
      const atr = root.TradeAIBreakout.calcAtr14(
        candles.map((r) => Number(r.high)),
        candles.map((r) => Number(r.low)),
        candles.map((r) => Number(r.close)),
      );
      if (Number.isFinite(atr) && atr > 0) return atr;
    }
    let sum = 0;
    const start = Math.max(1, candles.length - 14);
    let cnt = 0;
    for (let i = start; i < candles.length; i++) {
      const hi = Number(candles[i].high), lo = Number(candles[i].low), pc = Number(candles[i - 1].close);
      if (!Number.isFinite(hi) || !Number.isFinite(lo) || !Number.isFinite(pc)) continue;
      sum += Math.max(hi - lo, Math.abs(hi - pc), Math.abs(lo - pc));
      cnt += 1;
    }
    return cnt > 0 ? sum / cnt : 0;
  }

  const _ceSharedAlertsCache = { ts: 0, promise: null, data: null };
  const _CE_ALERTS_CACHE_MS = 10000;
  function _ceFetchAlertsShared(force = false) {
    const now = Date.now();
    if (!force && _ceSharedAlertsCache.data && (now - _ceSharedAlertsCache.ts) < _CE_ALERTS_CACHE_MS) {
      return Promise.resolve({ ok: true, status: 200, retryAfter: '', data: _ceSharedAlertsCache.data });
    }
    if (!force && _ceSharedAlertsCache.promise) return _ceSharedAlertsCache.promise;
    const p = (async () => {
      const res = await fetch(`${_ceApiBase()}/api/paper-alerts?limit=50`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      const retryAfter = res.headers.get('retry-after') || '';
      if (res.ok) {
        _ceSharedAlertsCache.ts = Date.now();
        _ceSharedAlertsCache.data = data;
      }
      return { ok: res.ok, status: res.status, retryAfter, data };
    })().finally(() => {
      if (_ceSharedAlertsCache.promise === p) _ceSharedAlertsCache.promise = null;
    });
    _ceSharedAlertsCache.promise = p;
    return p;
  }

  function _ensurePaperDock(st, ids, opts) {
    if (st.paperDockEl || !st.cardEl) return;
    const mkt = _ceMarketName(opts);
    const metaEl = document.getElementById(ids.meta);
    const dock = document.createElement('section');
    dock.className = 'ce-paper-dock';
    dock.setAttribute('aria-label', `${mkt} paper trading lifecycle and calculator`);
    dock.innerHTML = `
      <div class="ce-pd-head">
        <div style="display:flex;align-items:center;gap:0.45rem;flex-wrap:wrap;">
          <strong>Paper Trading · ${_esc(mkt)}</strong>
          <span class="ob-badge muted" data-ce-pd="tier">Paper only</span>
          <div style="display:flex;gap:0.2rem;" data-ce-pd="filters">
            <button type="button" class="toggle-btn active ce-hdr-btn" data-ce-pd-filter="symbol">This Symbol</button>
            <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd-filter="market">All ${_esc(mkt)}</button>
            <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd-filter="open">Open</button>
            <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd-filter="closed">Closed</button>
          </div>
        </div>
        <div style="display:flex;gap:0.3rem;align-items:center;flex-wrap:wrap;">
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="authToggle" title="Unlock or clear Operator Admin Key (sessionStorage only)">Unlock Key</button>
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="toggleForm">▾ Calculator</button>
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="checkAll">Check All</button>
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="openDesk">Paper Desk ↗</button>
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="closeDock" title="Hide paper panel">✕</button>
        </div>
      </div>
      <form class="ce-pd-authbar" data-ce-pd="authBar" autocomplete="off">
        <span class="ce-pd-authbar-lbl" data-ce-pd="authLbl">Enter Operator Admin Key (session only — never saved to disk)</span>
        <input type="password" data-ce-in="adminKey" autocomplete="new-password" placeholder="X-Admin-Key" aria-label="Operator Admin Key" />
        <button type="submit" class="ce-pd-primary" data-ce-pd="authSave">Unlock &amp; Continue</button>
        <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="authClear" title="Clear saved key">Clear</button>
        <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="authCancel">Cancel</button>
      </form>
      <div class="ce-pd-stats" data-ce-pd="stats">Loading ${_esc(mkt)} paper alerts…</div>
      <div class="ce-pd-form" data-ce-pd="formWrap">
        <div style="display:flex;gap:0.35rem;flex-wrap:wrap;align-items:center;margin-bottom:0.35rem;">
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="fill">Fill from Chart</button>
          <button type="button" class="toggle-btn ce-hdr-btn" data-ce-pd="auto">Auto SL/TP (ATR)</button>
          <span style="font-size:0.62rem;color:var(--text-2);">Paper only · min R:R 1.5x · zero live orders</span>
        </div>
        <div class="ce-pd-grid">
          <div class="ce-pd-field"><label>Symbol</label><input type="text" data-ce-in="symbol" autocomplete="off" /></div>
          <div class="ce-pd-field"><label>Side</label><select data-ce-in="direction"><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select></div>
          <div class="ce-pd-field"><label>Timeframe</label><select data-ce-in="timeframe"><option value="15m">15m (disabled)</option><option value="1h" selected>1h</option><option value="4h">4h</option><option value="1d">1d</option></select></div>
          <div class="ce-pd-field"><label>Entry</label><input type="number" step="any" data-ce-in="entry" /></div>
          <div class="ce-pd-field"><label>Stop Loss</label><input type="number" step="any" data-ce-in="sl" /></div>
          <div class="ce-pd-field"><label>TP1 (1.5x+)</label><input type="number" step="any" data-ce-in="tp1" /></div>
          <div class="ce-pd-field"><label>TP2 (opt)</label><input type="number" step="any" data-ce-in="tp2" /></div>
          <div class="ce-pd-field"><label>TP1 Scale-Out</label><select data-ce-in="scale"><option value="0">0% Runner</option><option value="50" selected>50% Partial</option></select></div>
          <div class="ce-pd-field"><label>SL Trail</label><select data-ce-in="trail"><option value="ATR">ATR</option><option value="EMA">EMA</option><option value="STRUCTURE">STRUCTURE</option></select></div>
          <div class="ce-pd-field" style="justify-content:flex-end;"><button type="button" class="ce-pd-primary" data-ce-pd="submit">Add Paper Trade</button></div>
        </div>
        <div class="ce-pd-preview" data-ce-pd="preview">Enter Entry, SL, and TP1 (or click Auto SL/TP) to preview fees, spread, slippage &amp; Net R:R.</div>
        <div class="ce-pd-msg" data-ce-pd="msg"></div>
      </div>
      <div class="ce-pd-list" data-ce-pd="list"><div class="ce-pd-empty">No tracked ${_esc(mkt)} paper alerts yet.</div></div>
    `;
    if (metaEl && metaEl.parentNode === st.cardEl && metaEl.nextSibling) {
      st.cardEl.insertBefore(dock, metaEl.nextSibling);
    } else {
      st.cardEl.appendChild(dock);
    }
    st.paperDockEl = dock;
    st.paperFilter = 'symbol';
    st.paperAlerts = [];
    st.paperFormOpen = true;
    st.paperSymManual = false;

    const q = (s) => dock.querySelector(s);
    const showMsg = (txt, ok) => {
      const m = q('[data-ce-pd="msg"]');
      if (!m) return;
      m.textContent = txt;
      m.className = `ce-pd-msg ${ok ? 'is-ok' : 'is-err'}`;
    };
    const clearMsg = () => {
      const m = q('[data-ce-pd="msg"]');
      if (!m) return;
      m.textContent = '';
      m.className = 'ce-pd-msg';
    };
    const _authErrMsg = (status) => (
      status === 403
        ? 'Invalid Operator Admin Key — re-enter it above to continue.'
        : 'Operator Admin Key required — enter it above to continue.'
    );
    const _errText = (d, status) => {
      if (status === 429) return 'Rate limit in effect (429) — wait ~15s and try again.';
      return (d && (d.detail || d.error)) ? String(d.detail || d.error) : String(status);
    };
    const _getAdminKey = () => {
      try {
        return (
          sessionStorage.getItem('tradeai_admin_key')
          || sessionStorage.getItem('tradeai_pd_admin_key')
          || sessionStorage.getItem('admin_api_key')
          || ''
        ).trim();
      } catch (_) { return ''; }
    };
    const _syncAuthBtn = () => {
      const btn = q('[data-ce-pd="authToggle"]');
      if (!btn) return;
      const unlocked = Boolean(_getAdminKey());
      btn.textContent = unlocked ? 'Key Unlocked' : 'Unlock Key';
      btn.classList.toggle('is-unlocked', unlocked);
    };
    const _setAdminKey = (raw) => {
      const k = String(raw || '').trim();
      try {
        if (k) {
          sessionStorage.setItem('tradeai_admin_key', k);
        } else {
          sessionStorage.removeItem('tradeai_admin_key');
          sessionStorage.removeItem('tradeai_pd_admin_key');
          sessionStorage.removeItem('admin_api_key');
        }
        try { localStorage.removeItem('tradeai_admin_key'); } catch (_) {}
      } catch (_) {}
      _syncAuthBtn();
    };
    const _admHdr = (withJson) => {
      const h = withJson ? { 'Content-Type': 'application/json' } : {};
      const k = _getAdminKey();
      if (k) h['X-Admin-Key'] = k;
      return h;
    };
    let pendingAuthRetry = null;
    const _openAuthBar = (labelTxt, retryFn) => {
      pendingAuthRetry = typeof retryFn === 'function' ? retryFn : null;
      const bar = q('[data-ce-pd="authBar"]');
      const lbl = q('[data-ce-pd="authLbl"]');
      const inp = q('[data-ce-in="adminKey"]');
      if (lbl) lbl.textContent = labelTxt || 'Enter Operator Admin Key to continue (session only)';
      if (bar) bar.classList.add('is-open');
      if (inp) {
        inp.value = _getAdminKey();
        setTimeout(() => { inp.focus(); inp.select(); }, 20);
      }
    };
    const _closeAuthBar = () => {
      const bar = q('[data-ce-pd="authBar"]');
      if (bar) bar.classList.remove('is-open');
      const inp = q('[data-ce-in="adminKey"]');
      if (inp) inp.value = '';
    };
    const authForm = q('[data-ce-pd="authBar"]');
    if (authForm) {
      authForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const inp = q('[data-ce-in="adminKey"]');
        const k = String(inp ? inp.value : '').trim();
        if (!k) {
          showMsg('Enter your Operator Admin Key (X-Admin-Key) first.', false);
          if (inp) inp.focus();
          return;
        }
        _setAdminKey(k);
        const fn = pendingAuthRetry;
        pendingAuthRetry = null;
        _closeAuthBar();
        clearMsg();
        if (fn) await fn();
        else showMsg('Operator Admin Key saved for this browser tab.', true);
      });
    }
    _syncAuthBtn();
    const dec = () => (opts.decFn ? opts.decFn(st.symbol, (st.candles && st.candles.length ? st.candles[st.candles.length - 1].close : 1)) : 2);
    const fmt = (v) => _ceFmtPx(v, dec());

    const fillFromChart = (autoSlTp) => {
      const symIn = q('[data-ce-in="symbol"]');
      const tfIn = q('[data-ce-in="timeframe"]');
      const enIn = q('[data-ce-in="entry"]');
      const slIn = q('[data-ce-in="sl"]');
      const t1In = q('[data-ce-in="tp1"]');
      const t2In = q('[data-ce-in="tp2"]');
      const dir = (q('[data-ce-in="direction"]')?.value || 'LONG').toUpperCase();
      if (symIn) { symIn.value = st.symbol || ''; st.paperSymManual = false; }
      if (tfIn) tfIn.value = _ceNormTf(st.tf);
      if (!Array.isArray(st.candles) || !st.candles.length) {
        showMsg('Wait for chart candles to load before filling Entry/ATR.', false);
        return;
      }
      const last = Number(st.candles[st.candles.length - 1].close);
      const d = dec();
      if (enIn && Number.isFinite(last) && last > 0) enIn.value = last.toFixed(d);
      if (autoSlTp && Number.isFinite(last) && last > 0) {
        const symU = String(st.symbol || '').trim().toUpperCase();
        // Match backend contract_specs + risk_profiles RT bps (cost_r <= 0.19, net_rr >= 1.56)
        const costBpsRt = mkt === 'COMMODITY'
          ? (symU === 'GOLD' || symU === 'XAUUSD' || symU === 'XAUUSDT' || symU === 'PAXG' ? 16.0 : 19.0)
          : (mkt === 'FOREX' ? 6.5 : (mkt === 'CRYPTO' ? 34.0 : 39.0));
        const costFrac = costBpsRt / 10000.0;
        const minSlPct = Math.max(mkt === 'FOREX' ? 0.004 : (mkt === 'COMMODITY' ? 0.009 : 0.018), costFrac / 0.19);
        const atr = _ceCalcAtr14(st.candles);
        const step = Math.pow(10, -d);
        const rawRisk = Math.max(atr * 1.8, last * minSlPct);
        const risk = Math.ceil(rawRisk / step) * step;
        const costPts = last * costFrac;
        // Solve net_rr = (rew - cost) / (risk + cost) >= 1.56 -> rew >= 1.56*risk + 2.56*cost
        const tp1DistRaw = Math.max(risk * 1.65, risk * 1.56 + costPts * 2.60);
        const tp1Dist = Math.ceil(tp1DistRaw / step) * step;
        const tp2Dist = Math.ceil(Math.max(risk * 2.5, tp1Dist + risk * 0.5) / step) * step;
        const sl = dir === 'LONG' ? last - risk : last + risk;
        const tp1 = dir === 'LONG' ? last + tp1Dist : Math.max(step, last - tp1Dist);
        const tp2 = dir === 'LONG' ? last + tp2Dist : Math.max(step, last - tp2Dist);
        if (slIn) slIn.value = sl.toFixed(d);
        if (t1In) t1In.value = tp1.toFixed(d);
        if (t2In) t2In.value = tp2.toFixed(d);
      }
      schedulePreview();
    };
    st.fillPaperFromChart = fillFromChart;

    let previewTimer = null;
    let previewRetryTimer = null;
    const schedulePreview = (isRetry = false) => {
      if (previewTimer) clearTimeout(previewTimer);
      if (!isRetry && previewRetryTimer) { clearTimeout(previewRetryTimer); previewRetryTimer = null; }
      previewTimer = setTimeout(async () => {
        const pv = q('[data-ce-pd="preview"]');
        if (!pv) return;
        const sym = String(q('[data-ce-in="symbol"]')?.value || st.symbol || '').trim().toUpperCase();
        const dir = String(q('[data-ce-in="direction"]')?.value || 'LONG').toUpperCase();
        const tf = _ceNormTf(q('[data-ce-in="timeframe"]')?.value || st.tf);
        const entry = Number(q('[data-ce-in="entry"]')?.value);
        const sl = Number(q('[data-ce-in="sl"]')?.value);
        const tp1 = Number(q('[data-ce-in="tp1"]')?.value);
        const tp2Raw = q('[data-ce-in="tp2"]')?.value;
        const tp2 = tp2Raw ? Number(tp2Raw) : null;
        if (!sym || !(entry > 0) || !(sl > 0) || !(tp1 > 0)) {
          pv.textContent = 'Enter Entry, SL, and TP1 (or click Auto SL/TP) to preview fees, spread, slippage & Net R:R.';
          return;
        }
        const risk = Math.abs(entry - sl);
        const rew = Math.abs(tp1 - entry);
        const grossRr = risk > 0 ? (rew / risk) : 0;
        const slPct = entry > 0 ? (risk / entry) * 100 : 0;
        const geomOk = dir === 'LONG' ? (sl < entry && entry < tp1) : (tp1 < entry && entry < sl);
        if (!geomOk) {
          pv.innerHTML = `<span style="color:var(--bear-text,#f87171);font-weight:600;">Invalid ${dir} geometry: ${dir === 'LONG' ? 'SL < Entry < TP1' : 'TP1 < Entry < SL'}</span>`;
          return;
        }
        pv.textContent = `Checking cost model… Gross R:R 1:${grossRr.toFixed(2)} · SL Dist ${slPct.toFixed(2)}%`;
        try {
          const res = await fetch(`${_ceApiBase()}/api/paper-alerts/preview-cost`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ market: mkt, symbol: sym, timeframe: tf, direction: dir, entry, sl, tp1, tp2: (tp2 && tp2 > 0) ? tp2 : undefined }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || !data.cost_assessment) {
            if (res.status === 429) {
              const ra = Number.parseInt(res.headers.get('retry-after') || '', 10);
              const canRetry = !isRetry && (!Number.isFinite(ra) || ra <= 5);
              pv.innerHTML = `<span style="color:var(--warn-text,#fbbf24);">Preview paused briefly (rate limit 429) — ${canRetry ? 'retrying shortly…' : 'try again in a moment.'}</span>`;
              if (canRetry) {
                const waitMs = Math.min(Math.max((Number.isFinite(ra) ? ra * 1000 : 2500), 1500), 5000);
                previewRetryTimer = setTimeout(() => { previewRetryTimer = null; schedulePreview(true); }, waitMs);
              }
              return;
            }
            pv.innerHTML = `<span style="color:var(--bear-text,#f87171);">${_esc(data.detail || `Preview error (${res.status})`)}</span>`;
            return;
          }
          const ca = data.cost_assessment;
          const warnList = Array.isArray(ca.cost_warnings) && ca.cost_warnings.length
            ? ca.cost_warnings
            : (Array.isArray(ca.warnings) ? ca.warnings : []);
          const tfNote = tf === '15m' ? ' · ⚠ 15m disabled by entry_gate (switch to 1h / 4h / 1d)' : '';
          const col = tf === '15m'
            ? 'var(--bear-text,#f87171)'
            : (ca.cost_status === 'OK' ? 'var(--bull-text,#4ade80)' : (ca.cost_status === 'HIGH_COST' || ca.cost_status === 'LOW_NET_RR' ? 'var(--warn-text,#fbbf24)' : 'var(--bear-text,#f87171)'));
          const warnTxt = warnList.length ? ` · ⚠ ${warnList.map((w) => String(w)).join(' | ')}` : '';
          pv.innerHTML = `<span style="color:${col};font-weight:700;">Cost Gate: ${_esc(ca.cost_status || '—')}</span> · Gross 1:${Number(grossRr).toFixed(2)} · SL ${_esc(slPct.toFixed(2))}% · Cost RT ${_esc(ca.full_cost_bps_rt ?? '—')} bps (fee ${_esc(ca.fee_bps_rt ?? ca.fee_bps ?? '—')} + sp ${_esc(ca.spread_bps_rt ?? ca.spread_bps ?? '—')} + slip ${_esc(ca.slippage_bps_rt ?? ca.slippage_bps ?? '—')}) = ${_esc(ca.full_cost_r ?? '—')}R · Net R:R <b>1:${_esc(ca.expected_net_rr ?? '—')}</b> · Cost/Rew ${_esc(ca.cost_to_reward_pct ?? '—')}%${_esc(warnTxt)}${_esc(tfNote)}`;
        } catch (err) {
          pv.textContent = `Preview offline: ${err.message}`;
        }
      }, isRetry ? 0 : 450);
    };

    const renderPaperAlerts = () => {
      const closedSet = new Set(['TP2_HIT', 'SL_HIT', 'LIQUIDATED', 'BE_TRAIL_EXIT', 'MANUAL_EXIT', 'EXPIRED']);
      const allMkt = Array.isArray(st.paperAlerts) ? st.paperAlerts : [];
      const openAll = allMkt.filter((a) => !closedSet.has(String(a.status || '')));
      const liveCnt = openAll.filter((a) => a.status === 'ACTIVE' || a.status === 'TP1_HIT').length;
      const pendCnt = openAll.filter((a) => a.status === 'PENDING').length;
      const tp2Cnt = allMkt.filter((a) => a.status === 'TP2_HIT').length;
      const slCnt = allMkt.filter((a) => a.status === 'SL_HIT').length;
      const beCnt = allMkt.filter((a) => a.status === 'BE_TRAIL_EXIT').length;
      const closedAll = allMkt.filter((a) => closedSet.has(String(a.status || '')));
      let gSum = 0, nSum = 0, nCnt = 0, gWin = 0, gLoss = 0, gWinR = 0, gLossR = 0;
      closedAll.forEach((a) => {
        const gr = Number(a.gross_r ?? a.r_multiple);
        if (Number.isFinite(gr)) {
          gSum += gr;
          if (gr > 0) { gWin++; gWinR += gr; }
          else if (gr < 0) { gLoss++; gLossR += Math.abs(gr); }
        }
        if (a.net_r_after_cost != null && Number.isFinite(Number(a.net_r_after_cost))) {
          nSum += Number(a.net_r_after_cost); nCnt++;
        }
      });
      const nClosed = closedAll.length;
      const wr = (gWin + gLoss) > 0 ? `${((gWin / (gWin + gLoss)) * 100).toFixed(1)}%` : '—';
      const pf = _ceSafePf(gWinR, gLossR, nClosed);
      const tier = nClosed < 30 ? 'INSUFFICIENT (<30)' : (nClosed < 100 ? 'LOW_CONF' : 'PROVISIONAL');

      if (st.paperBtnEl) {
        st.paperBtnEl.textContent = openAll.length ? `Paper (${openAll.length})` : 'Paper';
      }
      const tierEl = q('[data-ce-pd="tier"]');
      if (tierEl) tierEl.textContent = tier;
      const statsEl = q('[data-ce-pd="stats"]');
      if (statsEl) {
        statsEl.innerHTML = `<span>Open: <b>${openAll.length}</b> (Live ${liveCnt} · Pend ${pendCnt})</span>`
          + `<span>TP2: <b>${tp2Cnt}</b> · SL: <b>${slCnt}</b> · BE: <b>${beCnt}</b></span>`
          + `<span>Gross R (N=${nClosed}): <b style="color:${gSum > 0 ? 'var(--bull-text,#4ade80)' : (gSum < 0 ? 'var(--bear-text,#f87171)' : 'inherit')}">${nClosed ? `${gSum >= 0 ? '+' : ''}${gSum.toFixed(2)}R` : '—'}</b></span>`
          + `<span>Net R*: <b>${nCnt ? `${nSum >= 0 ? '+' : ''}${nSum.toFixed(2)}R` : '—'}</b></span>`
          + `<span>WR: <b>${wr}</b> · PF: <b>${_esc(pf)}</b></span>`;
      }

      const normSym = (s) => String(s || '').toUpperCase().replace(/[/_]/g, '');
      const curSym = normSym(st.symbol);
      const filtered = allMkt.filter((a) => {
        const isClosed = closedSet.has(String(a.status || ''));
        if (st.paperFilter === 'symbol') return normSym(a.symbol) === curSym;
        if (st.paperFilter === 'open') return !isClosed;
        if (st.paperFilter === 'closed') return isClosed;
        return true;
      });
      const listEl = q('[data-ce-pd="list"]');
      if (!listEl) return;
      if (!filtered.length) {
        listEl.innerHTML = `<div class="ce-pd-empty">No ${_esc(mkt)} paper alerts matching "${_esc(st.paperFilter === 'symbol' ? st.symbol : st.paperFilter)}". Click <b>Auto SL/TP</b> → <b>Add Paper Trade</b> to track one.</div>`;
        return;
      }
      listEl.innerHTML = filtered.slice(0, 12).map((a) => {
        const s = String(a.status || 'PENDING');
        const isClosed = closedSet.has(s);
        const sCls = s === 'TP2_HIT' || s === 'TP1_HIT' ? 'bull' : (s === 'SL_HIT' || s === 'LIQUIDATED' ? 'bear' : (s === 'ACTIVE' ? 'warn' : 'muted'));
        const entry = Number(a.entry || 0);
        const sl = Number(a.current_sl ?? a.original_sl ?? 0);
        const tp1 = Number(a.tp1 || 0);
        const tp2 = Number(a.tp2 || tp1 || 0);
        const aDec = opts.decFn ? opts.decFn(a.symbol, entry) : 2;
        const fA = (v) => (Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v).toFixed(aDec) : '—');
        const scalePct = Math.max(0, Math.min(90, Number(a.scaled_out_pct || 0)));
        const remPct = isClosed ? 0 : (s === 'TP1_HIT' ? (100 - scalePct) : 100);
        const grTxt = a.gross_r != null ? `${Number(a.gross_r) >= 0 ? '+' : ''}${Number(a.gross_r).toFixed(2)}R` : '—';
        const nrTxt = a.net_r_after_cost != null ? `${Number(a.net_r_after_cost) >= 0 ? '+' : ''}${Number(a.net_r_after_cost).toFixed(2)}R` : '—';
        const minL = Math.min(entry, sl, tp1, tp2 || tp1);
        const maxL = Math.max(entry, sl, tp1, tp2 || tp1);
        const rng = Math.max(maxL - minL, 1e-9);
        const pct = (v) => `${_clamp(((v - minL) / rng) * 100, 0, 100).toFixed(1)}%`;
        const canBe = s === 'ACTIVE' || s === 'TP1_HIT';
        const acts = [
          !isClosed ? `<button type="button" class="toggle-btn ce-hdr-btn" data-ce-pa-act="check" data-ce-pa-id="${_esc(a.id)}">↻</button>` : '',
          canBe ? `<button type="button" class="toggle-btn ce-hdr-btn" data-ce-pa-act="be" data-ce-pa-id="${_esc(a.id)}">BE</button>` : '',
          !isClosed ? `<button type="button" class="toggle-btn ce-hdr-btn" data-ce-pa-act="close" data-ce-pa-id="${_esc(a.id)}">${s === 'PENDING' ? 'Cancel' : 'Close'}</button>` : '',
          `<button type="button" class="toggle-btn ce-hdr-btn" data-ce-pa-act="del" data-ce-pa-id="${_esc(a.id)}" title="Delete alert">✕</button>`,
        ].join('');
        return `<div class="ce-pd-card">
          <div class="ce-pd-card-top">
            <div style="display:flex;align-items:center;gap:0.35rem;flex-wrap:wrap;">
              <span class="ob-badge ${sCls}">${_esc(s)}</span>
              <strong>${_esc(a.symbol)} ${_esc(a.direction)}</strong>
              <span style="color:var(--text-2);">${_esc(String(a.timeframe || '').toUpperCase())}</span>
            </div>
            <div style="display:flex;gap:0.2rem;flex-wrap:wrap;">${acts}</div>
          </div>
          <div class="ce-pd-card-meta">
            <span>EN <strong>${fA(entry)}</strong></span>
            <span>SL <strong>${fA(sl)}</strong></span>
            <span>TP1 <strong>${fA(tp1)}</strong></span>
            <span>TP2 <strong>${fA(tp2)}</strong></span>
            <span>Rem <strong>${remPct}%</strong></span>
            <span>Gross <strong>${_esc(grTxt)}</strong></span>
            <span>Net* <strong>${_esc(nrTxt)}</strong></span>
          </div>
          <div class="ce-pd-rail" title="SL / Entry / TP1 / TP2">
            <div class="ce-pd-rail-fill" style="left:0;width:100%;opacity:0.45;"></div>
            <span class="ce-pd-rail-dot" style="left:${pct(sl)};background:var(--bear,#ef4444);" title="SL"></span>
            <span class="ce-pd-rail-dot" style="left:${pct(entry)};background:var(--text-1);" title="Entry"></span>
            <span class="ce-pd-rail-dot" style="left:${pct(tp1)};background:var(--bull,#10b981);" title="TP1"></span>
          </div>
        </div>`;
      }).join('');
    };

    let alertsRetryTimer = null;
    const loadPaperAlerts = async (isRetry = false, force = false) => {
      if (!isRetry && alertsRetryTimer) { clearTimeout(alertsRetryTimer); alertsRetryTimer = null; }
      try {
        const fetched = await _ceFetchAlertsShared(force);
        const d = fetched.data || {};
        if (!fetched.ok) {
          const se = q('[data-ce-pd="stats"]');
          if (fetched.status === 429) {
            const ra = Number.parseInt(fetched.retryAfter || '', 10);
            const canRetry = !isRetry && (!Number.isFinite(ra) || ra <= 5);
            if (Array.isArray(st.paperAlerts) && st.paperAlerts.length > 0) {
              renderPaperAlerts();
              if (se) se.innerHTML += ' · <span style="color:var(--warn-text,#fbbf24);">sync paused (429)</span>';
            } else if (se) {
              se.innerHTML = `<span style="color:var(--warn-text,#fbbf24);">Paper alerts paused briefly (rate limit 429) — ${canRetry ? 'retrying shortly…' : 'click Check All in a moment.'}</span>`;
            }
            if (canRetry) {
              const waitMs = Math.min(Math.max((Number.isFinite(ra) ? ra * 1000 : 2500), 1500), 5000);
              alertsRetryTimer = setTimeout(() => { alertsRetryTimer = null; void loadPaperAlerts(true, true); }, waitMs);
            }
            return;
          }
          if (se) se.textContent = `Paper alerts unavailable (${fetched.status}).`;
          return;
        }
        const all = Array.isArray(d.alerts) ? d.alerts : [];
        st.paperAlerts = all.filter((a) => String(a.market || '').toUpperCase() === mkt);
        renderPaperAlerts();
      } catch (err) {
        const se = q('[data-ce-pd="stats"]');
        if (se) se.textContent = `Paper alerts offline: ${err.message}`;
      }
    };
    st.loadPaperAlerts = loadPaperAlerts;
    st.renderPaperAlerts = renderPaperAlerts;

    dock.addEventListener('input', (e) => {
      const inp = e.target;
      if (inp && inp.getAttribute('data-ce-in') === 'symbol') st.paperSymManual = true;
      if (inp && inp.getAttribute('data-ce-in')) schedulePreview();
    });
    dock.addEventListener('change', (e) => {
      const inp = e.target;
      if (inp && inp.getAttribute('data-ce-in') === 'direction') fillFromChart(true);
      else if (inp && inp.getAttribute('data-ce-in')) schedulePreview();
    });
    dock.addEventListener('click', async (e) => {
      const fBtn = e.target.closest('[data-ce-pd-filter]');
      if (fBtn) {
        st.paperFilter = fBtn.getAttribute('data-ce-pd-filter') || 'symbol';
        dock.querySelectorAll('[data-ce-pd-filter]').forEach((b) => b.classList.toggle('active', b === fBtn));
        renderPaperAlerts();
        return;
      }
      const actBtn = e.target.closest('[data-ce-pa-act]');
      if (actBtn) {
        const id = actBtn.getAttribute('data-ce-pa-id');
        const act = actBtn.getAttribute('data-ce-pa-act');
        if (!id || !act) return;
        const runAct = async () => {
          if (!_getAdminKey()) {
            _openAuthBar(`Operator Admin Key required for ${act.toUpperCase()} (session only):`, runAct);
            showMsg('Enter Operator Admin Key above to run this paper action.', false);
            return;
          }
          try {
            let res;
            if (act === 'check') res = await fetch(`${_ceApiBase()}/api/paper-alerts/${encodeURIComponent(id)}/check`, { method: 'POST', headers: _admHdr(false) });
            else if (act === 'be') res = await fetch(`${_ceApiBase()}/api/paper-alerts/${encodeURIComponent(id)}/breakeven`, { method: 'POST', headers: _admHdr(false) });
            else if (act === 'close') res = await fetch(`${_ceApiBase()}/api/paper-alerts/${encodeURIComponent(id)}/close`, { method: 'POST', headers: _admHdr(true), body: JSON.stringify({ reason: 'MANUAL_EXIT' }) });
            else if (act === 'del') res = await fetch(`${_ceApiBase()}/api/paper-alerts/${encodeURIComponent(id)}`, { method: 'DELETE', headers: _admHdr(false) });
            const d = await res.json().catch(() => ({}));
            if (res.status === 401 || res.status === 403) {
              if (res.status === 403) _setAdminKey('');
              _openAuthBar(res.status === 403 ? 'Invalid Admin Key (403) — enter the correct key:' : 'Admin Key required (401) — enter key:', runAct);
              showMsg(_authErrMsg(res.status), false);
              return;
            }
            if (!res.ok) showMsg(_errText(d, res.status), false);
            else showMsg(`${act.toUpperCase()} completed (${id}).`, true);
            await loadPaperAlerts(false, true);
          } catch (err) {
            showMsg(`Action error: ${err.message}`, false);
          }
        };
        await runAct();
        return;
      }
      const cmdBtn = e.target.closest('[data-ce-pd]');
      if (!cmdBtn) return;
      const cmd = cmdBtn.getAttribute('data-ce-pd');
      if (cmd === 'authToggle') {
        const bar = q('[data-ce-pd="authBar"]');
        if (bar && bar.classList.contains('is-open')) { pendingAuthRetry = null; _closeAuthBar(); }
        else _openAuthBar(_getAdminKey() ? 'Update or clear Operator Admin Key (session only):' : 'Enter Operator Admin Key (session only):', null);
      } else if (cmd === 'authClear') {
        _setAdminKey('');
        pendingAuthRetry = null;
        _closeAuthBar();
        showMsg('Operator Admin Key cleared from this browser tab.', true);
      } else if (cmd === 'authCancel') {
        pendingAuthRetry = null;
        _closeAuthBar();
        clearMsg();
      } else if (cmd === 'fill') fillFromChart(false);
      else if (cmd === 'auto') fillFromChart(true);
      else if (cmd === 'toggleForm') {
        st.paperFormOpen = !st.paperFormOpen;
        const fw = q('[data-ce-pd="formWrap"]');
        if (fw) fw.style.display = st.paperFormOpen ? '' : 'none';
        cmdBtn.textContent = st.paperFormOpen ? '▾ Calculator' : '▸ Calculator';
      } else if (cmd === 'closeDock') {
        dock.classList.remove('is-open');
        if (st.paperBtnEl) st.paperBtnEl.classList.remove('active');
      } else if (cmd === 'openDesk') {
        if (typeof root.switchTab === 'function') root.switchTab('portfolio');
        else window.location.hash = '#portfolio';
      } else if (cmd === 'checkAll') {
        const runCheckAll = async () => {
          if (!_getAdminKey()) {
            _openAuthBar('Operator Admin Key required to Check All alerts:', runCheckAll);
            showMsg('Enter Operator Admin Key above to check open paper alerts.', false);
            return;
          }
          try {
            const res = await fetch(`${_ceApiBase()}/api/paper-alerts/check-all?limit=50`, { method: 'POST', headers: _admHdr(false) });
            const d = await res.json().catch(() => ({}));
            if (res.status === 401 || res.status === 403) {
              if (res.status === 403) _setAdminKey('');
              _openAuthBar(res.status === 403 ? 'Invalid Admin Key (403) — enter the correct key:' : 'Admin Key required (401) — enter key:', runCheckAll);
              showMsg(_authErrMsg(res.status), false);
              return;
            }
            showMsg(res.ok ? 'All open alerts checked against latest bars.' : _errText(d, res.status), res.ok);
            await loadPaperAlerts(false, true);
          } catch (err) { showMsg(`Check error: ${err.message}`, false); }
        };
        await runCheckAll();
      } else if (cmd === 'submit') {
        const sym = String(q('[data-ce-in="symbol"]')?.value || '').trim().toUpperCase();
        const dir = String(q('[data-ce-in="direction"]')?.value || 'LONG').toUpperCase();
        const tf = _ceNormTf(q('[data-ce-in="timeframe"]')?.value || st.tf);
        const entry = Number(q('[data-ce-in="entry"]')?.value);
        const sl = Number(q('[data-ce-in="sl"]')?.value);
        const tp1 = Number(q('[data-ce-in="tp1"]')?.value);
        const tp2Val = q('[data-ce-in="tp2"]')?.value;
        const tp2 = tp2Val ? Number(tp2Val) : undefined;
        const scale = Number(q('[data-ce-in="scale"]')?.value || 0);
        const trail = String(q('[data-ce-in="trail"]')?.value || 'ATR').toUpperCase();
        if (!sym || !(entry > 0) || !(sl > 0) || !(tp1 > 0)) {
          showMsg('Fill Symbol, Entry, Stop Loss, and TP1 first.', false);
          return;
        }
        const runSubmit = async () => {
          if (!_getAdminKey()) {
            _openAuthBar(`Operator Admin Key required to add ${sym} ${dir} paper trade:`, runSubmit);
            showMsg('Enter Operator Admin Key above to submit this paper trade.', false);
            return;
          }
          cmdBtn.disabled = true;
          try {
            const atr = _ceCalcAtr14(st.candles);
            const body = {
              market: mkt, symbol: sym, timeframe: tf, direction: dir,
              entry, sl, tp1, tp2: (tp2 && tp2 > 0) ? tp2 : undefined,
              atr: atr > 0 ? atr : undefined,
              scaled_out_pct: scale, trail_mode: trail,
              cost_be_offset: null,
              strategy_variant: 'MANUAL', regime_at_entry: 'UNKNOWN', auto_log_feedback: true,
            };
            const res = await fetch(`${_ceApiBase()}/api/paper-alerts/track`, {
              method: 'POST', headers: _admHdr(true), body: JSON.stringify(body),
            });
            const d = await res.json().catch(() => ({}));
            if (res.status === 401 || res.status === 403) {
              if (res.status === 403) _setAdminKey('');
              _openAuthBar(res.status === 403 ? 'Invalid Admin Key (403) — enter the correct key:' : 'Admin Key required (401) — enter key:', runSubmit);
              showMsg(_authErrMsg(res.status), false);
              return;
            }
            if (!res.ok) showMsg(`Rejected: ${_errText(d, res.status)}`, false);
            else {
              showMsg(`Paper trade tracked: ${sym} ${dir} (${d.alert?.id || 'ok'})`, true);
              await loadPaperAlerts(false, true);
            }
          } catch (err) {
            showMsg(`Submit failed: ${err.message}`, false);
          } finally {
            cmdBtn.disabled = false;
          }
        };
        await runSubmit();
      }
    });

    // Lazy-load paper alerts when the Paper dock is opened to avoid Render burst 429s
  }

  function _ensureTerminalChrome(st, ids, opts) {
    _initCeState(st);
    if (st.chromeReady) return;
    const wrap = document.getElementById(ids.wrap);
    if (!wrap || !wrap.parentNode) return;
    if (root.CryptoProTools && typeof root.CryptoProTools.injectStyles === 'function') {
      root.CryptoProTools.injectStyles();
    }
    _injectTerminalChromeStyles();
    st.chromeReady = true;

    const ws = document.createElement('div');
    ws.className = 'ce-workspace';
    wrap.parentNode.insertBefore(ws, wrap);

    const rail = document.createElement('aside');
    rail.className = 'ce-tool-rail';
    rail.setAttribute('aria-label', 'Chart drawing and view tools');
    rail.innerHTML = [
      '<button type="button" class="ce-tool-btn active" data-ce-tool="pan" title="Pointer / Pan (Esc)"><svg viewBox="0 0 24 24"><path d="M18 11V6a2 2 0 0 0-4 0v4"/><path d="M14 10V4a2 2 0 0 0-4 0v6"/><path d="M10 10.5V6a2 2 0 0 0-4 0v8l-1.5-1.5a2 2 0 0 0-2.8 2.8L7 21h9a4 4 0 0 0 4-4v-5a2 2 0 0 0-2-1z"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="hline" title="Horizontal Line"><svg viewBox="0 0 24 24"><line x1="3" y1="12" x2="21" y2="12"/><circle cx="12" cy="12" r="2"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="vline" title="Vertical Line"><svg viewBox="0 0 24 24"><line x1="12" y1="3" x2="12" y2="21"/><circle cx="12" cy="12" r="2"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="trendline" title="Trendline (2 points)"><svg viewBox="0 0 24 24"><line x1="4" y1="19" x2="20" y2="5"/><rect x="2.5" y="17.5" width="3" height="3"/><rect x="18.5" y="3.5" width="3" height="3"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="rect" title="Rectangle Zone (2 corners)"><svg viewBox="0 0 24 24"><rect x="4" y="6" width="16" height="12" rx="1"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="fib" title="Fibonacci Retracement (2 points)"><svg viewBox="0 0 24 24"><line x1="3" y1="5" x2="21" y2="5"/><line x1="3" y1="10" x2="21" y2="10" stroke-dasharray="2 2"/><line x1="3" y1="14" x2="21" y2="14" stroke-dasharray="2 2"/><line x1="3" y1="19" x2="21" y2="19"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="text" title="Text Note"><svg viewBox="0 0 24 24"><polyline points="4 7 4 4 20 4 20 7"/><line x1="12" y1="4" x2="12" y2="20"/><line x1="9" y1="20" x2="15" y2="20"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="measure" title="Ruler / Measure"><svg viewBox="0 0 24 24"><path d="M21.3 8.7l-6-6a1 1 0 0 0-1.4 0L2.7 13.9a1 1 0 0 0 0 1.4l6 6a1 1 0 0 0 1.4 0L21.3 10.1a1 1 0 0 0 0-1.4z"/><line x1="7.5" y1="10.5" x2="10" y2="13"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="longpos" title="Long Position R:R Box"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="9" fill="rgba(8,153,129,0.22)" stroke="#10B981"/><rect x="4" y="13" width="16" height="7" fill="rgba(242,54,69,0.22)" stroke="#EF4444"/><line x1="4" y1="13" x2="20" y2="13" stroke="currentColor" stroke-width="1.8"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-tool="shortpos" title="Short Position R:R Box"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="7" fill="rgba(242,54,69,0.22)" stroke="#EF4444"/><rect x="4" y="11" width="16" height="9" fill="rgba(8,153,129,0.22)" stroke="#10B981"/><line x1="4" y1="11" x2="20" y2="11" stroke="currentColor" stroke-width="1.8"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="undo" title="Undo drawing (Ctrl+Z)"><svg viewBox="0 0 24 24"><path d="M3 7v6h6"/><path d="M3 13a9 9 0 1 0 3-6.7L3 10"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="clear" title="Clear drawings for symbol"><svg viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg></button>',
      '<div class="ce-tool-sep"></div>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="fit" title="Fit all bars"><svg viewBox="0 0 24 24"><polyline points="4 14 4 20 10 20"/><polyline points="20 10 20 4 14 4"/><line x1="14" y1="10" x2="20" y2="4"/><line x1="4" y1="20" x2="10" y2="14"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="live" title="Jump to latest bar"><svg viewBox="0 0 24 24"><polyline points="13 17 18 12 13 7"/><polyline points="6 17 11 12 6 7"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="zin" title="Zoom in"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.5" y2="16.5"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="zout" title="Zoom out"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.5" y2="16.5"/><line x1="8" y1="11" x2="14" y2="11"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="reset" title="Reset view"><svg viewBox="0 0 24 24"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg></button>',
      '<div class="ce-tool-sep"></div>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="shot" title="Download chart PNG"><svg viewBox="0 0 24 24"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg></button>',
      '<button type="button" class="ce-tool-btn" data-ce-cmd="fs" title="Fullscreen chart (Esc to exit)"><svg viewBox="0 0 24 24"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg></button>',
    ].join('');
    ws.appendChild(rail);
    wrap.classList.add('ce-chart-wrap');
    ws.appendChild(wrap);

    const hint = document.createElement('div');
    hint.className = 'ce-draw-hint';
    wrap.appendChild(hint);

    const bar = document.createElement('div');
    bar.className = 'ce-pos-bar';
    bar.setAttribute('role', 'toolbar');
    bar.setAttribute('aria-label', 'Selected drawing actions');
    ['mousedown', 'touchstart', 'click', 'dblclick'].forEach((evt) => {
      bar.addEventListener(evt, (e) => e.stopPropagation());
    });
    wrap.appendChild(bar);

    st.wsEl = ws;
    st.cardEl = wrap.closest ? wrap.closest('.ob-card') : null;
    st.hintEl = hint;
    st.barEl = bar;

    rail.addEventListener('click', (e) => {
      const btn = e.target && e.target.closest ? e.target.closest('button') : null;
      if (!btn) return;
      const tool = btn.getAttribute('data-ce-tool');
      if (tool) {
        _setCeDrawTool(st, ids, tool);
        return;
      }
      const cmd = btn.getAttribute('data-ce-cmd');
      const total = Array.isArray(st.candles) ? st.candles.length : 0;
      if (cmd === 'undo') _undoCeDrawing(st, ids, opts);
      else if (cmd === 'clear') {
        const key = _ceKey(st, opts);
        const prev = _loadCeDrawings(key).slice();
        if (prev.length) _pushCeUndo(key, prev);
        _saveCeDrawings(key, []);
        st.selectedDrawId = null; st.hoverDrawId = null;
        _syncCeActionBar(st, ids, opts);
        drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'fit' && total) {
        st.visBars = total; st.panOffset = 0; st.yScale = 1; st.yOffset = 0; drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'live') {
        st.panOffset = 0; drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'zin' && total) {
        st.visBars = _clamp(Math.round((st.visBars || 90) * 0.78), 20, total); drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'zout' && total) {
        st.visBars = _clamp(Math.round((st.visBars || 90) * 1.28), 20, total); drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'reset') {
        st.visBars = 90; st.panOffset = 0; st.yScale = 1; st.yOffset = 0; drawOhlcvChart(st, ids, opts);
      } else if (cmd === 'shot') {
        const cv = document.getElementById(ids.canvas);
        if (cv && typeof cv.toDataURL === 'function') {
          const a = document.createElement('a');
          a.download = `${String(st.symbol || 'chart').replace(/[^A-Za-z0-9_-]/g, '')}_${st.tf || '1h'}.png`;
          a.href = cv.toDataURL('image/png');
          a.click();
        }
      } else if (cmd === 'fs') {
        _toggleCeFullscreen(st, ids, opts);
      }
    });

    // Inject extra indicator chips (VWAP, SMA, FVG, BOS, VP, MACD) into existing overlay strip if present
    const ovHostId = ids.wrap === 'fxChartWrap' ? 'fxChartOvBtns' : (ids.wrap === 'commChartWrap' ? 'commChartOvBtns' : null);
    const ovHost = ovHostId ? document.getElementById(ovHostId) : null;
    if (ovHost && !ovHost.dataset.ceExtrasAdded) {
      ovHost.dataset.ceExtrasAdded = '1';
      const anchor = ovHost.querySelector('.ob-badge') || ovHost.lastElementChild;
      const extras = [
        { k: 'vwap', lbl: 'VWAP' },
        { k: 'sma', lbl: 'SMA' },
        { k: 'fvg', lbl: 'FVG' },
        { k: 'bos', lbl: 'BOS' },
        { k: 'vp', lbl: 'VP' },
        { k: 'vol', lbl: 'VOL', active: true },
        { k: 'macd', lbl: 'MACD', osc: true },
      ];
      extras.forEach((ex) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = `toggle-btn${ex.active ? ' active' : ''}`;
        b.textContent = ex.lbl;
        b.style.cssText = 'font-size:0.65rem;padding:0.18rem 0.4rem;';
        b.setAttribute('data-ce-ov', ex.k);
        b.addEventListener('click', () => {
          if (ex.osc) {
            st.oscMode = st.oscMode === ex.k ? 'none' : ex.k;
            ovHost.querySelectorAll('[data-fx-ov="rsi"], [data-comm-ov="rsi"], [data-ce-ov="macd"]').forEach((x) => {
              const xk = x.getAttribute('data-fx-ov') || x.getAttribute('data-comm-ov') || x.getAttribute('data-ce-ov');
              x.classList.toggle('active', st.oscMode === xk);
            });
          } else {
            st.overlays[ex.k] = !st.overlays[ex.k];
            b.classList.toggle('active', Boolean(st.overlays[ex.k]));
          }
          drawOhlcvChart(st, ids, opts);
        });
        ovHost.insertBefore(b, anchor || null);
      });
      // Visible Zoom / Fit / Live / Expand / Paper controls right next to Reset
      const sep = document.createElement('span');
      sep.className = 'ce-hdr-sep';
      ovHost.appendChild(sep);
      const hdrDefs = [
        { k: 'zout', lbl: '−', title: 'Zoom out' },
        { k: 'zin', lbl: '+', title: 'Zoom in' },
        { k: 'fit', lbl: 'Fit', title: 'Fit all bars' },
        { k: 'live', lbl: '»', title: 'Jump to latest bar' },
        { k: 'expand', lbl: '⛶ Expand', title: 'Expand chart fullscreen (Esc to exit)', cls: 'is-expand' },
        { k: 'paper', lbl: 'Paper', title: 'Open Paper Trading lifecycle & trade calculator', cls: 'is-paper' },
      ];
      hdrDefs.forEach((hd) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = `toggle-btn ce-hdr-btn${hd.cls ? ' ' + hd.cls : ''}`;
        b.textContent = hd.lbl;
        b.title = hd.title;
        b.setAttribute('data-ce-hdr', hd.k);
        if (hd.k === 'expand') st.expandBtnEl = b;
        if (hd.k === 'paper') st.paperBtnEl = b;
        b.addEventListener('click', () => {
          const total = Array.isArray(st.candles) ? st.candles.length : 0;
          if (hd.k === 'zout' && total) {
            st.visBars = _clamp(Math.round((st.visBars || 90) * 1.28), 20, total); drawOhlcvChart(st, ids, opts);
          } else if (hd.k === 'zin' && total) {
            st.visBars = _clamp(Math.round((st.visBars || 90) * 0.78), 20, total); drawOhlcvChart(st, ids, opts);
          } else if (hd.k === 'fit' && total) {
            st.visBars = total; st.panOffset = 0; st.yScale = 1; st.yOffset = 0; drawOhlcvChart(st, ids, opts);
          } else if (hd.k === 'live') {
            st.panOffset = 0; drawOhlcvChart(st, ids, opts);
          } else if (hd.k === 'expand') {
            _toggleCeFullscreen(st, ids, opts);
          } else if (hd.k === 'paper') {
            _ensurePaperDock(st, ids, opts);
            if (!st.paperDockEl) return;
            const open = st.paperDockEl.classList.toggle('is-open');
            b.classList.toggle('active', open);
            if (open) {
              if (typeof st.fillPaperFromChart === 'function' && !st.paperDockEl.querySelector('[data-ce-in="entry"]')?.value) {
                st.fillPaperFromChart(true);
              }
              if (typeof st.loadPaperAlerts === 'function') void st.loadPaperAlerts();
              if (typeof st.paperDockEl.scrollIntoView === 'function') {
                st.paperDockEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
              }
            }
          }
        });
        ovHost.appendChild(b);
      });
    }
    _ensurePaperDock(st, ids, opts);
    document.addEventListener('fullscreenchange', () => {
      if (st.wsEl && document.fullscreenElement !== st.wsEl && st.wsEl.classList.contains('is-fullscreen')) {
        st.wsEl.classList.remove('is-fullscreen');
      }
      setTimeout(() => drawOhlcvChart(st, ids, opts), 80);
    });
    if (typeof MutationObserver !== 'undefined' && document.documentElement) {
      const themeObs = new MutationObserver(() => {
        if (Array.isArray(st.candles) && st.candles.length) {
          drawOhlcvChart(st, ids, opts);
        }
      });
      themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }
  }

  function drawOhlcvChart(st, ids, opts) {
    const canvas = document.getElementById(ids.canvas);
    const wrap = document.getElementById(ids.wrap);
    const hud = document.getElementById(ids.hud);
    const meta = document.getElementById(ids.meta);
    if (!canvas || !wrap) return;
    _ensureTerminalChrome(st, ids, opts);
    const decFn = opts.decFn || (() => 2);
    const prefix = opts.pricePrefix || '';
    const ctx = canvas.getContext('2d');
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(260, Math.floor(wrap.clientWidth || wrap.getBoundingClientRect().width || 700));
    const H = Math.max(260, Math.floor(wrap.clientHeight || 440));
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
    const ov = st.overlays || {};
    const oscMode = st.oscMode || 'none';
    const hasOsc = oscMode !== 'none';
    const oscH = hasOsc ? Math.max(58, Math.min(92, Math.floor(H * 0.22))) : 0;
    const L = 8, R = 82, T = 14, Btm = 22, plotW = W - L - R;
    const oscBot = H - Btm;
    const oscTop = oscBot - oscH;
    const priceBot = hasOsc ? oscTop - 3 : H - Btm;
    const rightMargin = st.panOffset <= 0 ? _clamp(14 - st.panOffset, 0, 60) : 0;

    let minP = Math.min(...l), maxP = Math.max(...h);
    const baseRng = Math.max(maxP - minP, 1e-8);
    const midP = (minP + maxP) / 2 + st.yOffset * baseRng;
    const halfSpan = ((baseRng * 1.16) / 2) * _clamp(st.yScale, 0.35, 3.5);
    minP = midP - halfSpan; maxP = midP + halfSpan;
    const span = maxP - minP;
    const priceY = (p) => T + ((maxP - p) / span) * (priceBot - T);
    const yToPrice = (y) => maxP - ((y - T) / Math.max(1, priceBot - T)) * span;
    const slotW = plotW / Math.max(1, n + rightMargin);
    const bodyW = Math.max(1.5, Math.min(18, slotW * 0.66));
    const dec = decFn(st.symbol, c[n - 1]);
    const fmtPx = (val) => _ceFmtPx(val, dec);
    st.layout = { W, H, L, R, T, priceBot, oscBot, plotW, slotW, n, t, priceY, yToPrice };

    // Grid + right-axis price ticks
    ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.07)' : 'rgba(148,163,184,0.09)';
    ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
    ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.lineWidth = 1;
    for (let k = 0; k <= 5; k++) {
      const py = T + ((priceBot - T) * k) / 5;
      const pv = maxP - (span * k) / 5;
      ctx.beginPath(); ctx.moveTo(L, py + 0.5); ctx.lineTo(L + plotW, py + 0.5); ctx.stroke();
      ctx.textAlign = 'left'; ctx.fillText(pv.toFixed(dec), L + plotW + 5, py + 3);
    }

    // Real volume histogram (only when source provides positive volume)
    const maxV = Math.max(...v, 0);
    if (ov.vol !== false && maxV > 0) {
      const volH = Math.min(64, Math.floor((priceBot - T) * 0.18));
      for (let i = 0; i < n; i++) {
        if (!(v[i] > 0)) continue;
        const cx = L + (i + 0.5) * slotW;
        const bh = Math.max(1, (v[i] / maxV) * volH);
        ctx.fillStyle = c[i] >= o[i] ? 'rgba(8,153,129,0.22)' : 'rgba(242,54,69,0.22)';
        ctx.fillRect(cx - bodyW / 2, priceBot - bh, bodyW, bh);
      }
    }

    // Candles
    for (let i = 0; i < n; i++) {
      const cx = L + (i + 0.5) * slotW;
      const col = c[i] >= o[i] ? '#089981' : '#F23645';
      ctx.strokeStyle = col; ctx.fillStyle = col;
      ctx.beginPath(); ctx.moveTo(cx, priceY(h[i])); ctx.lineTo(cx, priceY(l[i])); ctx.stroke();
      const yO = priceY(o[i]), yC = priceY(c[i]);
      ctx.fillRect(cx - bodyW / 2, Math.min(yO, yC), bodyW, Math.max(1.2, Math.abs(yC - yO)));
    }

    const bo = root.TradeAIBreakout;
    const tfNorm = st.tf === '1day' ? '1d' : st.tf;
    if (bo && typeof bo.drawBreakoutOverlays === 'function') {
      const slice = { o, h, l, c, v, t };
      const fullCloses = all.slice(0, endIx).map((r) => Number(r.close));
      const tl = bo.detectTrendlineBreakout(slice, 3, 3);
      const mktHint = opts.market || (opts.activeTabId === 'commodityTab' ? 'COMMODITY' : 'FOREX');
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
        showSma: Boolean(ov.sma),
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

    // Current last-price dashed line + axis pill
    const liveLast = c[n - 1];
    const yLive = priceY(liveLast);
    if (yLive >= T && yLive <= priceBot) {
      const lCol = liveLast >= o[n - 1] ? '#089981' : '#F23645';
      ctx.save();
      ctx.setLineDash([2, 3]);
      ctx.strokeStyle = lCol;
      ctx.globalAlpha = 0.65;
      ctx.beginPath(); ctx.moveTo(L, yLive); ctx.lineTo(L + plotW, yLive); ctx.stroke();
      ctx.restore();
      ctx.fillStyle = lCol;
      ctx.fillRect(L + plotW + 2, yLive - 8, R - 4, 16);
      ctx.fillStyle = '#FFFFFF';
      ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'left';
      ctx.fillText(fmtPx(liveLast), L + plotW + 5, yLive + 3.5);
    }

    // Persisted per-symbol interactive drawings (all 9 tools via CryptoProTools)
    const drawKey = _ceKey(st, opts);
    const drawings = _loadCeDrawings(drawKey);
    const xForT = (ts) => _xForChartTime(ts, t, L, slotW, n, tfNorm);
    const cpt = root.CryptoProTools;
    if (drawings.length) {
      ctx.save();
      ctx.beginPath(); ctx.rect(L, T, plotW, priceBot - T); ctx.clip();
      if (cpt && typeof cpt.renderPositionBoxes === 'function') {
        cpt.renderPositionBoxes(ctx, drawings, { L, T, plotW, priceBot, slotW, n }, xForT, priceY, fmtPx, isLight, st.selectedDrawId);
      }
      drawings.forEach((d) => {
        if (!d || d.type === 'longpos' || d.type === 'shortpos') return;
        ctx.strokeStyle = d.color || '#38BDF8';
        ctx.fillStyle = d.color || '#38BDF8';
        ctx.lineWidth = 1.4;
        if (d.type === 'hline') {
          const y = priceY(d.p1);
          ctx.setLineDash([5, 3]);
          ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + plotW, y); ctx.stroke();
          ctx.setLineDash([]);
          ctx.font = 'bold 8.5px ui-monospace, monospace'; ctx.fillText(fmtPx(d.p1), L + plotW - 64, y - 3);
        } else if (d.type === 'vline') {
          const x = xForT(d.t1);
          ctx.setLineDash([4, 4]);
          ctx.beginPath(); ctx.moveTo(x, T); ctx.lineTo(x, priceBot); ctx.stroke();
          ctx.setLineDash([]);
        } else if (d.type === 'trendline') {
          ctx.beginPath(); ctx.moveTo(xForT(d.t1), priceY(d.p1)); ctx.lineTo(xForT(d.t2), priceY(d.p2)); ctx.stroke();
        } else if (d.type === 'rect') {
          const x1 = xForT(d.t1), x2 = xForT(d.t2), y1 = priceY(d.p1), y2 = priceY(d.p2);
          ctx.save(); ctx.globalAlpha = 0.14; ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.max(2, Math.abs(x2 - x1)), Math.max(2, Math.abs(y2 - y1))); ctx.restore();
          ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.max(2, Math.abs(x2 - x1)), Math.max(2, Math.abs(y2 - y1)));
        } else if (d.type === 'fib') {
          const x1 = xForT(d.t1), x2 = Math.max(x1 + 30, xForT(d.t2));
          [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1].forEach((r) => {
            const pv = d.p1 + (d.p2 - d.p1) * r;
            const yf = priceY(pv);
            ctx.strokeStyle = r === 0.618 ? (d.color || '#F59E0B') : 'rgba(148,163,184,0.6)';
            ctx.beginPath(); ctx.moveTo(x1, yf); ctx.lineTo(x2, yf); ctx.stroke();
            ctx.font = '8px ui-monospace, monospace'; ctx.fillStyle = isLight ? '#334155' : '#E2E8F0';
            ctx.fillText(`${(r * 100).toFixed(1)}% ${fmtPx(pv)}`, x1 + 3, yf - 2);
          });
        } else if (d.type === 'text' && d.text) {
          ctx.font = 'bold 10px sans-serif';
          ctx.fillText(d.text, xForT(d.t1), priceY(d.p1));
        } else if (d.type === 'measure') {
          const i1 = Math.max(0, t.findIndex((x) => x >= d.t1));
          const i2 = Math.max(0, t.findIndex((x) => x >= d.t2));
          drawRulerOverlay(ctx, xForT(d.t1), priceY(d.p1), xForT(d.t2), priceY(d.p2), computeRulerDelta(d.p1, d.p2, i1, i2, tfNorm), isLight, fmtPx);
        }
      });
      if (cpt && typeof cpt.renderDrawingSelection === 'function') {
        const selLay = { L, T, plotW, priceBot };
        if (st.hoverDrawId && st.hoverDrawId !== st.selectedDrawId) {
          const hd = drawings.find((x) => x && x.id === st.hoverDrawId);
          if (hd) cpt.renderDrawingSelection(ctx, hd, selLay, xForT, priceY, isLight, true);
        }
        if (st.selectedDrawId) {
          const sd = drawings.find((x) => x && x.id === st.selectedDrawId);
          if (sd) cpt.renderDrawingSelection(ctx, sd, selLay, xForT, priceY, isLight, false);
        }
      }
      ctx.restore();
      if (cpt && typeof cpt.renderSelectedBoxAxisPills === 'function') {
        cpt.renderSelectedBoxAxisPills(ctx, drawings, { L, R, T, plotW, priceBot }, priceY, fmtPx, isLight, st.selectedDrawId);
      }
    }

    // Live 2-point drawing preview
    if (st.drawPending && st.drawHoverPt && st.drawTool !== 'pan') {
      const p1 = st.drawPending, p2 = st.drawHoverPt;
      const x1 = xForT(p1.t1), x2 = xForT(p2.t), y1 = priceY(p1.p1), y2 = priceY(p2.p);
      ctx.save();
      ctx.beginPath(); ctx.rect(L, T, plotW, priceBot - T); ctx.clip();
      ctx.strokeStyle = '#38BDF8'; ctx.setLineDash([4, 3]); ctx.lineWidth = 1.25;
      if (p1.type === 'trendline') { ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke(); }
      else if (p1.type === 'rect') {
        ctx.fillStyle = 'rgba(56,189,248,0.12)';
        ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
      } else if (p1.type === 'fib') {
        [0, 0.382, 0.5, 0.618, 1].forEach((r) => {
          const yf = priceY(p1.p1 + (p2.p - p1.p1) * r);
          ctx.beginPath(); ctx.moveTo(x1, yf); ctx.lineTo(Math.max(x1 + 20, x2), yf); ctx.stroke();
        });
      } else if (p1.type === 'measure') {
        const i1 = Math.max(0, t.findIndex((x) => x >= p1.t1));
        const i2 = Math.max(0, t.findIndex((x) => x >= p2.t));
        drawRulerOverlay(ctx, x1, y1, x2, y2, computeRulerDelta(p1.p1, p2.p, i1, i2, tfNorm), isLight, fmtPx);
      }
      ctx.restore();
    }

    // Time ticks (5 evenly spaced)
    ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
    ctx.font = '9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    const tickIdxs = [0, Math.floor((n - 1) * 0.25), Math.floor((n - 1) * 0.5), Math.floor((n - 1) * 0.75), n - 1];
    [...new Set(tickIdxs)].forEach((idx, k, arr) => {
      if (idx < 0 || idx >= n) return;
      const d = new Date(t[idx]);
      const lbl = (st.tf === '1d' || st.tf === '1day')
        ? d.toISOString().slice(5, 10)
        : d.toLocaleString('en-IN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
      ctx.textAlign = k === 0 ? 'left' : (k === arr.length - 1 ? 'right' : 'center');
      ctx.fillText(lbl, L + (idx + 0.5) * slotW, H - 6);
    });

    // Full TradingView-style free-roam Crosshair (works inside future whitespace too)
    if (st.hoverX != null || (st.hoverIx != null && st.hoverIx >= 0 && st.hoverIx < n)) {
      const slotIx = st.hoverSlot != null ? st.hoverSlot : st.hoverIx;
      const cx = _clamp(st.hoverX != null ? st.hoverX : (L + (slotIx + 0.5) * slotW), L, L + plotW);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.45)' : 'rgba(226,232,240,0.55)';
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(cx, T); ctx.lineTo(cx, oscBot); ctx.stroke();
      if (st.hoverPrice != null) {
        const hy = priceY(st.hoverPrice);
        if (hy >= T && hy <= priceBot) {
          ctx.beginPath(); ctx.moveTo(L, hy); ctx.lineTo(L + plotW, hy); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = isLight ? '#0F172A' : '#2a2e39';
          ctx.fillRect(L + plotW + 2, hy - 9, R - 4, 18);
          ctx.fillStyle = '#F8FAFC';
          ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
          ctx.textAlign = 'left';
          ctx.fillText(fmtPx(st.hoverPrice), L + plotW + 6, hy + 3.5);
        }
      }
      ctx.setLineDash([]);
      const barStepMs = n >= 2 ? Math.max(60000, Number(t[n - 1]) - Number(t[n - 2])) : 3600000;
      const pillMs = (slotIx != null && slotIx >= 0 && slotIx < n)
        ? t[slotIx]
        : (t[n - 1] + Math.max(0, (slotIx != null ? slotIx : n - 1) - (n - 1)) * barStepMs);
      const dtH = new Date(pillMs);
      const tLbl = (st.tf === '1d' || st.tf === '1day')
        ? dtH.toISOString().slice(0, 10)
        : dtH.toLocaleString('en-IN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
      ctx.font = 'bold 9px ui-monospace, SFMono-Regular, Menlo, monospace';
      const tw = ctx.measureText(tLbl).width + 10;
      const tx = _clamp(cx - tw / 2, L, L + plotW - tw);
      ctx.fillStyle = isLight ? '#0F172A' : '#2a2e39';
      ctx.fillRect(tx, oscBot + 2, tw, 15);
      ctx.fillStyle = '#F8FAFC';
      ctx.textAlign = 'center';
      ctx.fillText(tLbl, tx + tw / 2, oscBot + 12.5);
      ctx.restore();

      if (hud) {
        const barChg = o[hi] > 0 ? ((c[hi] - o[hi]) / o[hi]) * 100 : 0;
        const barCol = barChg >= 0 ? '#34d399' : '#f87171';
        hud.style.display = 'block';
        hud.innerHTML = `<b>${_esc(st.symbol)}</b> · O ${o[hi].toFixed(dec)} · H ${h[hi].toFixed(dec)} · L ${l[hi].toFixed(dec)} · C <b style="color:${barCol}">${c[hi].toFixed(dec)} (${barChg >= 0 ? '+' : ''}${barChg.toFixed(2)}%)</b>${v[hi] > 0 ? ` · Vol ${Math.round(v[hi]).toLocaleString('en-IN')}` : ''}`;
      }
    } else if (hud) {
      hud.style.display = 'none';
    }

    if (meta) {
      const lastP = c[n - 1], firstP = c[0], chg = firstP > 0 ? ((lastP - firstP) / firstP) * 100 : 0;
      meta.innerHTML = `<span>${n} / ${total} bars${st.panOffset > 0 ? ` (−${st.panOffset})` : ''} · Left rail tools · 2D pan · Side Y-zoom · Bottom X-zoom</span><span>Last <strong>${prefix}${lastP.toFixed(dec)}</strong> · <strong class="${chg >= 0 ? 'ob-bull' : 'ob-bear'}">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</strong> · Paper-only</span>`;
    }
    // Keep Paper dock symbol/timeframe synced when user switches pairs
    if (st.paperDockEl && st._lastPaperSym !== st.symbol) {
      st._lastPaperSym = st.symbol;
      if (!st.paperSymManual) {
        const sIn = st.paperDockEl.querySelector('[data-ce-in="symbol"]');
        if (sIn) sIn.value = st.symbol || '';
      }
      if (typeof st.renderPaperAlerts === 'function') st.renderPaperAlerts();
    }
    bindOhlcvChartEvents(st, ids, opts);
  }

  function bindOhlcvChartEvents(st, ids, opts) {
    _ensureTerminalChrome(st, ids, opts);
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
    const isActiveTab = () => {
      const tab = opts.activeTabId ? document.getElementById(opts.activeTabId) : null;
      return !tab || tab.classList.contains('active');
    };
    let mode = null, drawDrag = null, sx = 0, sy = 0, sPan = 0, sYOff = 0, sYScale = 1, sBars = 90, pinchDist = null, pinchBars = 90;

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
      const lay = st.layout;
      const rect = canvas.getBoundingClientRect();
      const mx = lay ? (e.clientX - rect.left) * (lay.W / Math.max(rect.width, 1)) : 0;
      const my = lay ? (e.clientY - rect.top) * (lay.H / Math.max(rect.height, 1)) : 0;
      const zone = hitZone(e, lay);
      const cpt = root.CryptoProTools;
      const key = _ceKey(st, opts);

      // Drawing placement mode
      if (st.drawTool !== 'pan' && lay && zone === 'plot' && mx >= lay.L && my >= lay.T && my <= lay.priceBot) {
        const ix = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
        const pt = { t: lay.t[ix], p: lay.yToPrice(my) };
        const list = _loadCeDrawings(key);
        const mkId = (tp) => (cpt && cpt.makeDrawingId ? cpt.makeDrawingId(tp) : `${tp}_${Date.now().toString(36)}`);
        if (st.drawTool === 'hline') {
          const prev = list.slice();
          const item = { id: mkId('hline'), type: 'hline', p1: pt.p, color: '#38BDF8', locked: false };
          list.push(item); _commitCeDrawings(key, list, prev);
          st.selectedDrawId = item.id; _setCeDrawTool(st, ids, 'pan'); _syncCeActionBar(st, ids, opts); redraw(); return;
        }
        if (st.drawTool === 'vline') {
          const prev = list.slice();
          const item = { id: mkId('vline'), type: 'vline', t1: pt.t, color: '#94A3B8', locked: false };
          list.push(item); _commitCeDrawings(key, list, prev);
          st.selectedDrawId = item.id; _setCeDrawTool(st, ids, 'pan'); _syncCeActionBar(st, ids, opts); redraw(); return;
        }
        if (st.drawTool === 'text') {
          const txt = window.prompt('Annotation text (max 36 chars):', 'Key Zone');
          if (txt && txt.trim()) {
            const prev = list.slice();
            const item = { id: mkId('text'), type: 'text', t1: pt.t, p1: pt.p, text: txt.trim().slice(0, 36), color: '#FBBF24', locked: false };
            list.push(item); _commitCeDrawings(key, list, prev);
            st.selectedDrawId = item.id; _syncCeActionBar(st, ids, opts);
          }
          _setCeDrawTool(st, ids, 'pan'); redraw(); return;
        }
        if ((st.drawTool === 'longpos' || st.drawTool === 'shortpos') && cpt) {
          const hi = st.candles.map((r) => Number(r.high));
          const lo = st.candles.map((r) => Number(r.low));
          const cl = st.candles.map((r) => Number(r.close));
          const atr = (root.TradeAIBreakout && cl.length >= 15) ? root.TradeAIBreakout.calcAtr14(hi, lo, cl) : 0;
          const stepMs = _ceStepMs(lay.t, st.tf);
          const box = cpt.makePositionBox(st.drawTool === 'shortpos' ? 'SHORT' : 'LONG', pt.p, pt.t, pt.t + stepMs * 16, atr);
          const prev = list.slice();
          list.push(box); _commitCeDrawings(key, list, prev);
          st.selectedDrawId = box.id; _setCeDrawTool(st, ids, 'pan'); _syncCeActionBar(st, ids, opts); redraw(); return;
        }
        if (!st.drawPending) {
          st.drawPending = { type: st.drawTool, t1: pt.t, p1: pt.p };
          if (st.hintEl) st.hintEl.textContent = 'Click second point to finish · Esc cancels';
          return;
        }
        const prev = list.slice();
        const item = { id: mkId(st.drawPending.type), type: st.drawPending.type, t1: st.drawPending.t1, p1: st.drawPending.p1, t2: pt.t, p2: pt.p, color: st.drawPending.type === 'fib' ? '#F59E0B' : '#38BDF8', locked: false };
        list.push(item); _commitCeDrawings(key, list, prev);
        st.selectedDrawId = item.id; _setCeDrawTool(st, ids, 'pan'); _syncCeActionBar(st, ids, opts); redraw(); return;
      }

      // Selection & drag for all 9 drawings in pan mode
      if (st.drawTool === 'pan' && lay && zone === 'plot' && cpt && mx >= lay.L && my >= lay.T && my <= lay.priceBot) {
        const list = _loadCeDrawings(key);
        const xForT = (ts) => _xForChartTime(ts, lay.t, lay.L, lay.slotW, lay.n, st.tf);
        const hit = cpt.hitTestDrawing(list, mx, my, xForT, lay.priceY, 7);
        if (hit) {
          st.selectedDrawId = hit.id;
          st.hoverDrawId = hit.id;
          _syncCeActionBar(st, ids, opts);
          if (!hit.locked) {
            const ixS = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
            const stepMs = _ceStepMs(lay.t, st.tf);
            const frac = ((mx - lay.L) / Math.max(1, lay.slotW)) - ixS;
            const startTime = lay.t[ixS] + (ixS === lay.n - 1 && frac > 1 ? (frac - 1) * stepMs : 0);
            _ceLiveMem[key] = list.map((x) => (x ? Object.assign({}, x) : x));
            drawDrag = {
              key, index: hit.index, handle: hit.handle,
              orig: Object.assign({}, list[hit.index]),
              preSnapshot: list.map((x) => (x ? Object.assign({}, x) : x)),
              startPrice: lay.yToPrice(my), startTime, moved: false,
            };
            setCur(cpt.getHandleCursor(hit.handle));
          }
          redraw();
          return;
        }
        if (st.selectedDrawId) {
          st.selectedDrawId = null;
          _syncCeActionBar(st, ids, opts);
          redraw();
        }
      }

      mode = zone;
      sx = e.clientX; sy = e.clientY;
      sPan = st.panOffset || 0; sYOff = st.yOffset || 0;
      sYScale = st.yScale || 1; sBars = st.visBars || 90;
      setCur(mode === 'price-axis' ? 'ns-resize' : (mode === 'time-axis' ? 'ew-resize' : 'grabbing'));
    });

    const endDrag = () => {
      if (drawDrag) {
        const { key, moved, preSnapshot } = drawDrag;
        const liveList = _ceLiveMem[key];
        drawDrag = null;
        if (moved && Array.isArray(liveList)) _commitCeDrawings(key, liveList, preSnapshot);
        else delete _ceLiveMem[key];
        setCur(st.drawTool === 'pan' ? 'grab' : 'crosshair');
        _syncCeActionBar(st, ids, opts);
        return;
      }
      if (!mode) return;
      mode = null;
      setCur(st.drawTool === 'pan' ? 'grab' : 'crosshair');
    };
    window.addEventListener('mouseup', endDrag);
    window.addEventListener('blur', endDrag);

    document.addEventListener('keydown', (e) => {
      if (!isActiveTab()) return;
      const tag = e.target && e.target.tagName ? e.target.tagName.toUpperCase() : '';
      const typing = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
      if (e.key === 'Escape') {
        if (st.drawTool !== 'pan') { _setCeDrawTool(st, ids, 'pan'); return; }
        if (st.selectedDrawId) { st.selectedDrawId = null; st.hoverDrawId = null; _syncCeActionBar(st, ids, opts); redraw(); return; }
        if ((st.cardEl && st.cardEl.classList.contains('ce-card-expanded')) || (st.wsEl && st.wsEl.classList.contains('is-fullscreen'))) {
          _toggleCeFullscreen(st, ids, opts, false); return;
        }
      }
      if (typing) return;
      const cpt = root.CryptoProTools;
      if ((e.key === 'Delete' || e.key === 'Backspace') && st.selectedDrawId) {
        const key = _ceKey(st, opts);
        const list = _loadCeDrawings(key);
        const tgt = list.find((d) => d && d.id === st.selectedDrawId);
        if (tgt && !tgt.locked) {
          e.preventDefault();
          _commitCeDrawings(key, list.filter((d) => d && d.id !== st.selectedDrawId), list.slice());
          st.selectedDrawId = null; st.hoverDrawId = null;
          _syncCeActionBar(st, ids, opts);
          redraw();
        }
      } else if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && st.selectedDrawId && cpt) {
        const key = _ceKey(st, opts);
        const list = _loadCeDrawings(key);
        const ix = list.findIndex((d) => d && d.id === st.selectedDrawId);
        if (ix >= 0 && list[ix] && !list[ix].locked && list[ix].type !== 'vline') {
          e.preventDefault();
          const prev = list.slice();
          list[ix] = cpt.nudgeDrawingPrice(list[ix], _ceVisPriceStep(st, e.shiftKey ? 0.05 : 0.01) * (e.key === 'ArrowUp' ? 1 : -1));
          _commitCeDrawings(key, list, prev);
          _syncCeActionBar(st, ids, opts);
          redraw();
        }
      } else if ((e.ctrlKey || e.metaKey) && !e.shiftKey && String(e.key).toLowerCase() === 'z') {
        e.preventDefault();
        _undoCeDrawing(st, ids, opts);
      }
    });

    wrap.addEventListener('dblclick', (e) => {
      const z = hitZone(e, st.layout);
      if (z === 'price-axis') { st.yScale = 1; st.yOffset = 0; redraw(); return; }
      const cpt = root.CryptoProTools;
      if (z === 'plot' && st.layout && cpt) {
        const rect = canvas.getBoundingClientRect();
        const mx = (e.clientX - rect.left) * (st.layout.W / Math.max(rect.width, 1));
        const my = (e.clientY - rect.top) * (st.layout.H / Math.max(rect.height, 1));
        const key = _ceKey(st, opts);
        const list = _loadCeDrawings(key);
        const hit = cpt.hitTestDrawing(list, mx, my, (ts) => _xForChartTime(ts, st.layout.t, st.layout.L, st.layout.slotW, st.layout.n, st.tf), st.layout.priceY, 8);
        if (hit && list[hit.index] && !list[hit.index].locked && (list[hit.index].type === 'text' || list[hit.index].type === 'hline')) {
          st.selectedDrawId = hit.id;
          const item = list[hit.index];
          const prev = list.slice();
          if (item.type === 'text') {
            const nxt = window.prompt('Edit annotation text (max 36 chars):', item.text || 'Key Zone');
            if (nxt != null && nxt.trim()) { list[hit.index] = Object.assign({}, item, { text: nxt.trim().slice(0, 36) }); _commitCeDrawings(key, list, prev); }
          } else {
            const pv = Number(window.prompt('Set exact H-Line price:', String(item.p1)));
            if (Number.isFinite(pv) && pv > 0) { list[hit.index] = Object.assign({}, item, { p1: pv }); _commitCeDrawings(key, list, prev); }
          }
          _syncCeActionBar(st, ids, opts);
          redraw();
          return;
        }
      }
      st.visBars = 90; st.panOffset = 0; st.yScale = 1; st.yOffset = 0; redraw();
    });

    wrap.addEventListener('mousemove', (e) => {
      const lay = st.layout; if (!lay || !st.candles.length) return;
      const rect = canvas.getBoundingClientRect();
      const mx = (e.clientX - rect.left) * (lay.W / Math.max(rect.width, 1));
      const my = (e.clientY - rect.top) * (lay.H / Math.max(rect.height, 1));
      const cpt = root.CryptoProTools;

      if (drawDrag && cpt) {
        const ixP = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
        const stepMs = _ceStepMs(lay.t, st.tf);
        const frac = ((mx - lay.L) / Math.max(1, lay.slotW)) - ixP;
        const nextT = lay.t[ixP] + (ixP === lay.n - 1 && frac > 1 ? (frac - 1) * stepMs : 0);
        const list = _ceLiveMem[drawDrag.key];
        if (list && list[drawDrag.index]) {
          list[drawDrag.index] = cpt.dragDrawingHandle(list[drawDrag.index], drawDrag.handle, lay.yToPrice(my), nextT, drawDrag.orig, { startPrice: drawDrag.startPrice, startTime: drawDrag.startTime });
          drawDrag.moved = true;
          _syncCeActionBar(st, ids, opts);
          redraw();
        }
        return;
      }
      if (mode === 'price-axis') { st.yScale = _clamp(sYScale * Math.exp((e.clientY - sy) / 140), 0.35, 3.5); redraw(); return; }
      if (mode === 'time-axis') { st.visBars = _clamp(Math.round(sBars * Math.exp(-(e.clientX - sx) / 180)), 20, st.candles.length); redraw(); return; }
      if (mode === 'plot') {
        const barPx = Math.max(2, lay.slotW * (rect.width / Math.max(lay.W, 1)));
        const maxPan = Math.max(0, st.candles.length - Math.min(st.visBars || 90, st.candles.length));
        st.panOffset = _clamp(sPan + Math.round((e.clientX - sx) / barPx), -48, maxPan);
        st.yOffset = _clamp(sYOff + ((e.clientY - sy) / Math.max(60, lay.priceBot - lay.T)) * (st.yScale || 1), -1.6, 1.6);
        st.hoverIx = null; st.hoverPrice = null; st.hoverX = null; st.hoverSlot = null;
        redraw();
        return;
      }

      const z = hitZone(e, lay);
      let nextHoverDraw = null;
      if (z === 'price-axis') setCur('ns-resize');
      else if (z === 'time-axis') setCur('ew-resize');
      else if (st.drawTool === 'pan' && cpt && mx >= lay.L && my >= lay.T && my <= lay.priceBot) {
        const list = _loadCeDrawings(_ceKey(st, opts));
        const hHit = cpt.hitTestDrawing(list, mx, my, (ts) => _xForChartTime(ts, lay.t, lay.L, lay.slotW, lay.n, st.tf), lay.priceY, 7);
        if (hHit) { nextHoverDraw = hHit.id; setCur(hHit.locked ? 'pointer' : cpt.getHandleCursor(hHit.handle)); }
        else setCur('grab');
      } else {
        setCur(st.drawTool === 'pan' ? 'grab' : 'crosshair');
      }
      st.hoverDrawId = nextHoverDraw;
      const idx = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
      if (st.drawPending && st.drawTool !== 'pan') {
        st.drawHoverPt = { t: lay.t[idx], p: lay.yToPrice(my) };
        redraw();
        return;
      }
      st.drawHoverPt = null;
      st.hoverIx = idx;
      st.hoverSlot = Math.max(0, Math.floor((mx - lay.L) / lay.slotW));
      st.hoverX = (mx >= lay.L && mx <= lay.L + lay.plotW) ? mx : null;
      st.hoverPrice = (my >= lay.T && my <= lay.priceBot) ? lay.yToPrice(my) : null;
      redraw();
    });

    wrap.addEventListener('mouseleave', () => {
      if (st.hoverIx != null || st.hoverPrice != null || st.hoverX != null || st.hoverSlot != null || st.hoverDrawId != null) {
        st.hoverIx = null; st.hoverPrice = null; st.hoverX = null; st.hoverSlot = null; st.hoverDrawId = null; redraw();
      }
    });

    wrap.addEventListener('touchstart', (e) => {
      if (!st.candles.length) return;
      if (e.touches.length === 2) {
        pinchDist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
        pinchBars = st.visBars || 90; mode = null;
        if (drawDrag) { delete _ceLiveMem[drawDrag.key]; drawDrag = null; }
      } else if (e.touches.length === 1) {
        const lay = st.layout;
        const cpt = root.CryptoProTools;
        if (st.drawTool === 'pan' && lay && cpt) {
          const rect = canvas.getBoundingClientRect();
          const mx = (e.touches[0].clientX - rect.left) * (lay.W / Math.max(rect.width, 1));
          const my = (e.touches[0].clientY - rect.top) * (lay.H / Math.max(rect.height, 1));
          const key = _ceKey(st, opts);
          const list = _loadCeDrawings(key);
          const hit = cpt.hitTestDrawing(list, mx, my, (ts) => _xForChartTime(ts, lay.t, lay.L, lay.slotW, lay.n, st.tf), lay.priceY, 12);
          if (hit && !hit.locked && hit.id === st.selectedDrawId) {
            const ixS = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
            _ceLiveMem[key] = list.map((x) => (x ? Object.assign({}, x) : x));
            drawDrag = {
              key, index: hit.index, handle: hit.handle, orig: Object.assign({}, list[hit.index]),
              preSnapshot: list.map((x) => (x ? Object.assign({}, x) : x)),
              startPrice: lay.yToPrice(my), startTime: lay.t[ixS], moved: false,
            };
            mode = null; return;
          }
        }
        mode = 'plot'; sx = e.touches[0].clientX; sy = e.touches[0].clientY; sPan = st.panOffset || 0; sYOff = st.yOffset || 0;
      }
    }, { passive: true });

    wrap.addEventListener('touchmove', (e) => {
      const lay = st.layout;
      if (!lay || !st.candles.length) return;
      if (e.touches.length === 1 && drawDrag && root.CryptoProTools) {
        e.preventDefault();
        const rect = canvas.getBoundingClientRect();
        const mx = (e.touches[0].clientX - rect.left) * (lay.W / Math.max(rect.width, 1));
        const my = (e.touches[0].clientY - rect.top) * (lay.H / Math.max(rect.height, 1));
        const ix = _clamp(Math.floor((mx - lay.L) / lay.slotW), 0, lay.n - 1);
        const list = _ceLiveMem[drawDrag.key];
        if (list && list[drawDrag.index]) {
          list[drawDrag.index] = root.CryptoProTools.dragDrawingHandle(list[drawDrag.index], drawDrag.handle, lay.yToPrice(my), lay.t[ix], drawDrag.orig, { startPrice: drawDrag.startPrice, startTime: drawDrag.startTime });
          drawDrag.moved = true; _syncCeActionBar(st, ids, opts); redraw();
        }
        return;
      }
      if (e.touches.length === 2 && pinchDist && pinchDist > 0) {
        e.preventDefault();
        const dist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
        st.visBars = _clamp(Math.round(pinchBars * (pinchDist / Math.max(dist, 1))), 20, st.candles.length);
        redraw();
      } else if (e.touches.length === 1 && mode === 'plot') {
        const barPx = Math.max(2, lay.slotW * (canvas.getBoundingClientRect().width / Math.max(lay.W, 1)));
        const maxPan = Math.max(0, st.candles.length - Math.min(st.visBars || 90, st.candles.length));
        st.panOffset = _clamp(sPan + Math.round((e.touches[0].clientX - sx) / barPx), -24, maxPan);
        redraw();
      }
    }, { passive: false });

    wrap.addEventListener('touchend', () => { endDrag(); pinchDist = null; });

    window.addEventListener('resize', () => {
      if (isActiveTab()) redraw();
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
