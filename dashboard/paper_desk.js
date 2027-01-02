/**
 * TradeAI PRO — Unified Global-First Paper Trading Desk
 * ----------------------------------------------------
 * - Strictly paper trading only (zero live broker execution).
 * - Preserves X-Admin-Key (`sessionStorage` only) on PaperTrade & Journal writes.
 * - Native USD/USDT quote P&L primary + base INR summary (`quantize_inr` from backend).
 * - Single shared Binance Spot @miniTicker WS stream for open Crypto trades/alerts.
 * - Uses dashboard/tokens.css variables exclusively (--font-num + tabular-nums).
 */
(function () {
  'use strict';

  const API_BASE = (typeof window.API === 'string' ? window.API : '');
  const ADMIN_KEY_STORAGE = 'tradeai_pd_admin_key';
  const WS_BASE = 'wss://data-stream.binance.vision/stream?streams=';
  const POLL_MS = 60000;

  const state = {
    active: false,
    desk: null,
    subTab: 'open',      // open | alerts | history | analytics
    market: 'ALL',       // ALL | CRYPTO | FOREX | COMMODITY | NSE
    ticketOpen: false,
    preview: null,
    ws: null,
    wsKey: '',
    wsRetryMs: 2000,
    wsTimer: null,
    pollTimer: null,
    livePrices: new Map(), // lowercase binance sym -> number
    rafPending: false,
    lastTicketPreviewAt: 0,
  };

  function _esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function _adminKey() {
    try {
      const k = (
        sessionStorage.getItem(ADMIN_KEY_STORAGE)
        || sessionStorage.getItem('tradeai_admin_key')
        || sessionStorage.getItem('admin_api_key')
        || ''
      ).trim();
      if (k) return k;
      if (typeof window._adminKey === 'string' && window._adminKey) return window._adminKey;
      return sessionStorage.getItem('admin_key') || '';
    } catch { return ''; }
  }

  function _setAdminKey(val) {
    try {
      const clean = String(val || '').trim();
      if (clean) {
        sessionStorage.setItem(ADMIN_KEY_STORAGE, clean);
        sessionStorage.setItem('tradeai_admin_key', clean);
      } else {
        sessionStorage.removeItem(ADMIN_KEY_STORAGE);
        sessionStorage.removeItem('tradeai_admin_key');
        sessionStorage.removeItem('admin_api_key');
      }
    } catch {}
    _renderAdminBadge();
  }

  function _authHeaders(extra) {
    const h = Object.assign({ 'Content-Type': 'application/json' }, extra || {});
    const k = _adminKey();
    if (k) h['X-Admin-Key'] = k;
    if (typeof window._getAuthHeaders === 'function') {
      try {
        const base = window._getAuthHeaders() || {};
        Object.keys(base).forEach(bk => { if (!h[bk]) h[bk] = base[bk]; });
      } catch {}
    }
    return h;
  }

  function _fmtNum(n, dec) {
    const v = Number(n);
    if (!Number.isFinite(v)) return '—';
    return v.toLocaleString('en-US', { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }

  function _fmtPx(n, curr) {
    const v = Number(n);
    if (!Number.isFinite(v) || v === 0) return '—';
    const abs = Math.abs(v);
    const dec = curr === 'INR' ? 2 : (abs >= 1000 ? 2 : abs >= 1 ? 4 : abs >= 0.01 ? 5 : 8);
    const sym = curr === 'INR' ? '₹' : (curr === 'USD' || curr === 'USDT' ? '$' : '');
    return sym + v.toLocaleString(curr === 'INR' ? 'en-IN' : 'en-US', { minimumFractionDigits: Math.min(dec, 2), maximumFractionDigits: dec });
  }

  function _fmtSignedUsd(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return '—';
    return (v >= 0 ? '+$' : '-$') + Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function _fmtSignedInr(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return '—';
    return (v >= 0 ? '+₹' : '-₹') + Math.abs(v).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function _toast(msg, isErr) {
    const el = document.getElementById('pdToast');
    if (el) {
      el.textContent = msg;
      el.className = 'pd-toast ' + (isErr ? 'pd-toast-err' : 'pd-toast-ok');
      el.style.display = 'block';
      clearTimeout(el._t);
      el._t = setTimeout(() => { el.style.display = 'none'; }, 4200);
    } else if (typeof window.showToast === 'function') {
      window.showToast(msg, isErr ? 'error' : 'info');
    }
  }

  function _setWsBadge(label, tone) {
    const b = document.getElementById('pdStreamBadge');
    if (!b) return;
    b.textContent = label;
    b.dataset.tone = tone || 'muted';
  }

  function _renderAdminBadge() {
    const btn = document.getElementById('pdAdminBtn');
    if (!btn) return;
    const unlocked = !!_adminKey();
    btn.textContent = unlocked ? 'Unlocked' : 'Unlock Key';
    btn.dataset.unlocked = unlocked ? '1' : '0';
    btn.title = unlocked
      ? 'X-Admin-Key stored in sessionStorage only — click to change or clear'
      : 'Enter X-Admin-Key for PaperTrade, Paper Alerts & Journal writes';
  }

  function _closeWs() {
    if (state.wsTimer) { clearTimeout(state.wsTimer); state.wsTimer = null; }
    if (state.ws) {
      try { state.ws.onclose = null; state.ws.onerror = null; state.ws.onmessage = null; state.ws.close(); } catch {}
      state.ws = null;
    }
    state.wsKey = '';
  }

  function _syncWsSubscriptions() {
    if (!state.active || document.hidden || !state.desk) {
      _closeWs();
      _setWsBadge(document.hidden ? 'PAUSED' : 'POLL 60s', 'muted');
      return;
    }
    const syms = new Set();
    (state.desk.open_trades || []).forEach(r => {
      if (r.live_stream_symbol) syms.add(String(r.live_stream_symbol).toLowerCase());
    });
    ((state.desk.paper_alerts || {}).active || []).forEach(a => {
      if (a.live_stream_symbol) syms.add(String(a.live_stream_symbol).toLowerCase());
    });
    const sorted = Array.from(syms).sort();
    if (!sorted.length) {
      _closeWs();
      _setWsBadge('POLL 60s', 'muted');
      return;
    }
    const key = sorted.join(',');
    if (state.ws && state.wsKey === key && state.ws.readyState < 2) return;
    _closeWs();
    state.wsKey = key;
    const url = WS_BASE + sorted.map(s => s + '@miniTicker').join('/');
    try {
      const ws = new WebSocket(url);
      state.ws = ws;
      _setWsBadge('WS CONNECT…', 'warn');
      ws.onopen = () => {
        state.wsRetryMs = 2000;
        _setWsBadge('WS LIVE <1s', 'bull');
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          const d = msg.data || msg;
          const sym = String(d.s || '').toLowerCase();
          const px = Number(d.c);
          if (sym && Number.isFinite(px) && px > 0) {
            state.livePrices.set(sym, px);
            _scheduleLivePatch();
          }
        } catch {}
      };
      ws.onerror = () => {
        _setWsBadge('WS RETRY', 'warn');
      };
      ws.onclose = () => {
        state.ws = null;
        if (!state.active || document.hidden || !state.wsKey) return;
        _setWsBadge('WS RETRY', 'warn');
        const wait = state.wsRetryMs;
        state.wsRetryMs = Math.min(30000, Math.round(wait * 1.7));
        state.wsTimer = setTimeout(_syncWsSubscriptions, wait);
      };
    } catch {
      _setWsBadge('POLL 60s', 'muted');
    }
  }

  function _scheduleLivePatch() {
    if (state.rafPending) return;
    state.rafPending = true;
    setTimeout(() => {
      requestAnimationFrame(() => {
        state.rafPending = false;
        _patchLiveCells();
      });
    }, 250);
  }

  function _patchLiveCells() {
    if (!state.desk) return;
    const fxRate = Number((state.desk.fx || {}).usd_inr_rate || 85.0) || 85.0;
    let liveDeltaInr = 0;
    let patchedAny = false;
    let remainingUnquoted = 0;
    const totalOpen = (state.desk.open_trades || []).length;

    (state.desk.open_trades || []).forEach(r => {
      const sym = r.live_stream_symbol;
      const wasUnpriced = r.pnl_status === 'UNPRICED' || r.priced === false;
      if (!sym || !state.livePrices.has(sym)) {
        if (wasUnpriced) remainingUnquoted += 1;
        return;
      }
      const livePx = state.livePrices.get(sym);
      const entry = Number(r.native_entry || r.entry_price || 0);
      const sl = Number(r.native_sl || r.stop_loss || 0);
      const qty = Number(r.quantity || 0);
      const isLong = String(r.direction || 'LONG').toUpperCase() !== 'SHORT';
      const nativePnl = isLong ? (livePx - entry) * qty : (entry - livePx) * qty;
      const curr = r.quote_currency || 'USDT';
      const pnlInr = curr === 'INR' ? nativePnl : nativePnl * fxRate;
      const pnlUsd = curr === 'INR' ? nativePnl / fxRate : nativePnl;
      const initRisk = Math.abs(entry - sl) * qty;
      const rMult = initRisk > 0 ? nativePnl / initRisk : 0;

      const oldInr = Number(r.unrealized_pnl_inr || 0);
      liveDeltaInr += (pnlInr - oldInr);
      patchedAny = true;

      const id = String(r.id || r.trade_id || '');
      const pxEl = document.querySelector(`[data-pd-px="${CSS.escape(id)}"]`);
      const pnlEl = document.querySelector(`[data-pd-pnl="${CSS.escape(id)}"]`);
      const inrEl = document.querySelector(`[data-pd-inr="${CSS.escape(id)}"]`);
      const rEl = document.querySelector(`[data-pd-r="${CSS.escape(id)}"]`);
      const srcEl = document.querySelector(`[data-pd-src="${CSS.escape(id)}"]`);
      if (pxEl) pxEl.textContent = _fmtPx(livePx, curr);
      if (pnlEl) {
        pnlEl.textContent = curr === 'INR' ? _fmtSignedInr(pnlInr) : _fmtSignedUsd(pnlUsd);
        pnlEl.className = 'pd-num ' + (pnlUsd >= 0 ? 'pd-pos' : 'pd-neg');
      }
      if (inrEl && curr !== 'INR') inrEl.textContent = _fmtSignedInr(pnlInr);
      if (rEl) {
        rEl.textContent = (rMult >= 0 ? '+' : '') + rMult.toFixed(2) + 'R';
        rEl.className = 'pd-num ' + (rMult >= 0 ? 'pd-pos' : 'pd-neg');
      }
      if (srcEl) { srcEl.textContent = 'WS <1s'; srcEl.dataset.tone = 'bull'; }
    });

    if (patchedAny) {
      const baseUrInr = Number((state.desk.equity || {}).unrealized_pnl_inr || 0);
      const liveUrInr = baseUrInr + liveDeltaInr;
      const liveUrUsd = liveUrInr / fxRate;
      const urUsdEl = document.getElementById('pdUnrealizedUsd');
      const urLegacy = document.getElementById('portUnrealized');
      if (urUsdEl) {
        urUsdEl.textContent = _fmtSignedUsd(liveUrUsd);
        urUsdEl.className = 'pd-kpi-val pd-num ' + (liveUrUsd >= 0 ? 'pd-pos' : 'pd-neg');
      }
      if (urLegacy) {
        urLegacy.textContent = `₹${liveUrInr.toFixed(2)} unrealized`;
        urLegacy.style.color = liveUrInr >= 0 ? 'var(--bull-text)' : 'var(--bear-text)';
      }
      const openCountEl = document.getElementById('portOpenCount');
      if (openCountEl) {
        openCountEl.textContent = remainingUnquoted > 0
          ? `${totalOpen} open (${remainingUnquoted} unquoted)`
          : `${totalOpen} open`;
      }
    }

    // Patch live alert LTP readouts without rebuilding table
    ((state.desk.paper_alerts || {}).active || []).forEach(a => {
      const sym = a.live_stream_symbol;
      if (!sym || !state.livePrices.has(sym)) return;
      const px = state.livePrices.get(sym);
      const el = document.querySelector(`[data-pd-alert-ltp="${CSS.escape(String(a.id))}"]`);
      if (el) el.textContent = _fmtPx(px, a.market_bucket === 'NSE' ? 'INR' : 'USDT');
    });
  }

  function _isMarketEnabled(bucket) {
    const mf = (state.desk && state.desk.market_focus) || null;
    if (!mf) return true;
    const b = String(bucket || 'NSE').toUpperCase();
    if (b === 'NSE') return mf.nse_enabled !== false;
    if (b === 'CRYPTO') return mf.crypto_enabled !== false;
    if (b === 'FOREX') return mf.forex_enabled !== false;
    if (b === 'COMMODITY') return mf.commodity_enabled !== false;
    return true;
  }

  function _matchesMarket(bucket, kind) {
    const b = String(bucket || 'NSE').toUpperCase();
    const k = String(kind || 'TRADE').toUpperCase();
    if (state.market === 'ALERTS') return k === 'ALERT' && _isMarketEnabled(b);
    if (state.market === 'ALL') return _isMarketEnabled(b);
    return b === state.market && _isMarketEnabled(b);
  }

  function _renderSummary(d) {
    const eq = d.equity || {};
    const fx = d.fx || {};
    const rs = d.risk_state || {};
    const rm = d.risk_metrics || {};
    const dd = d.drawdown || {};

    const eqUsd = document.getElementById('pdEquityUsd');
    const eqInr = document.getElementById('pdEquityInr');
    const urUsd = document.getElementById('pdUnrealizedUsd');
    const rlUsd = document.getElementById('pdRealizedUsd');
    const fxPill = document.getElementById('pdFxBadge');
    const openPill = document.getElementById('pdOpenPill');
    const heatPill = document.getElementById('pdHeatPill');
    const lossPill = document.getElementById('pdLossPill');

    if (eqUsd) eqUsd.textContent = '$' + _fmtNum(eq.equity_usd || 0, 2);
    if (eqInr) eqInr.textContent = '₹' + _fmtNum(eq.total_equity_inr || 0, 2) + ' base';
    if (urUsd) {
      const u = Number(eq.unrealized_usd || 0);
      urUsd.textContent = _fmtSignedUsd(u);
      urUsd.className = 'pd-kpi-val pd-num ' + (u >= 0 ? 'pd-pos' : 'pd-neg');
    }
    if (rlUsd) {
      const r = Number(eq.realized_usd || 0);
      rlUsd.textContent = _fmtSignedUsd(r);
      rlUsd.className = 'pd-kpi-val pd-num ' + (r >= 0 ? 'pd-pos' : 'pd-neg');
    }
    if (fxPill) {
      fxPill.textContent = `USD/INR ${Number(fx.usd_inr_rate || 85).toFixed(2)} · ${fx.is_stale ? 'FALLBACK' : 'LIVE'}`;
      fxPill.dataset.tone = fx.is_stale ? 'warn' : 'muted';
      fxPill.title = `Source: ${fx.source || 'UNKNOWN'}`;
    }
    if (openPill) {
      const oc = Number(rs.open_positions_count || 0);
      const mp = Number(rs.max_positions || 5);
      openPill.textContent = oc > mp ? `OVER CAP ${oc}/${mp}` : `Open ${oc}/${mp}`;
      openPill.dataset.tone = oc > mp ? 'bear' : 'muted';
    }
    if (heatPill) heatPill.textContent = `Heat ${Number(rs.heat_pct || 0).toFixed(1)}%`;
    if (lossPill) {
      const cl = Number(rs.consecutive_losses_today || 0);
      lossPill.textContent = rs.circuit_breaker_active ? `HALT (${cl}/3)` : `Loss ${cl}/3`;
      lossPill.dataset.tone = (rs.circuit_breaker_active || cl >= 2) ? 'bear' : 'muted';
    }

    // Legacy IDs preserved for app.js & regression checks
    const openCountEl = document.getElementById('portOpenCount');
    if (openCountEl) {
      const miss = Number(rs.unpriced_quotes_count || 0);
      openCountEl.textContent = miss > 0
        ? `${rs.open_positions_count || 0} open (${miss} unquoted)`
        : `${rs.open_positions_count || 0} open`;
    }
    const urLegacy = document.getElementById('portUnrealized');
    if (urLegacy) {
      const urInr = Number(eq.unrealized_pnl_inr || 0);
      urLegacy.textContent = `₹${urInr.toFixed(2)} unrealized`;
      urLegacy.style.color = urInr >= 0 ? 'var(--bull-text)' : 'var(--bear-text)';
    }

    const sharpeEl = document.getElementById('portSharpeVal');
    if (sharpeEl) sharpeEl.textContent = Number(rm.sharpe_ratio || 0).toFixed(2);
    const sortinoEl = document.getElementById('portSortinoVal');
    if (sortinoEl) sortinoEl.textContent = rm.sortino_ratio != null ? Number(rm.sortino_ratio).toFixed(2) : '—';
    const pfEl = document.getElementById('portProfitFactorVal');
    if (pfEl) pfEl.textContent = rm.profit_factor != null ? Number(rm.profit_factor).toFixed(2) : '—';

    const curDd = Number(dd.current_drawdown_pct || 0);
    const maxDd = Number(dd.max_drawdown_pct || 0);
    const curDdEl = document.getElementById('portCurrentDrawdownVal');
    const maxDdEl = document.getElementById('portMaxDrawdownVal');
    const ddDurEl = document.getElementById('portDrawdownDurationVal');
    const ddBar = document.getElementById('portDrawdownBar');
    if (curDdEl) curDdEl.textContent = `${curDd.toFixed(1)}%`;
    if (maxDdEl) maxDdEl.textContent = `${maxDd.toFixed(1)}%`;
    if (ddDurEl) ddDurEl.textContent = dd.duration_label || '0d';
    if (ddBar) {
      ddBar.style.width = `${Math.min(100, curDd)}%`;
      ddBar.style.background = curDd > 10 ? 'var(--bear)' : curDd > 5 ? 'var(--warn)' : 'var(--bull)';
    }

    const warnEl = document.getElementById('portConcentrationWarn');
    if (warnEl) {
      const warns = d.concentration_warnings || [];
      if (warns.length) {
        warnEl.style.display = 'block';
        warnEl.textContent = 'Sector Concentration: ' + warns.join(' | ');
      } else {
        warnEl.style.display = 'none';
      }
    }

    const cOpen = document.getElementById('pdCntOpen');
    const cAlert = document.getElementById('pdCntAlerts');
    const cHist = document.getElementById('pdCntHistory');
    if (cOpen) cOpen.textContent = String((d.open_trades || []).filter(r => _matchesMarket(r.market_bucket, 'TRADE')).length);
    if (cAlert) cAlert.textContent = String(((d.paper_alerts || {}).active || []).filter(a => _matchesMarket(a.market_bucket, 'ALERT')).length);
    if (cHist) {
      const tn = (d.closed_history || []).filter(r => _matchesMarket(r.market_bucket, 'TRADE')).length;
      const an = ((d.paper_alerts || {}).closed || []).filter(a => _matchesMarket(a.market_bucket, 'ALERT')).length;
      const totalClosedAll = Number(d.total_closed_trades || 0);
      const nseHiddenNote = !_isMarketEnabled('NSE') ? ' · NSE off' : '';
      cHist.textContent = (state.market === 'ALL' && totalClosedAll > tn && _isMarketEnabled('NSE'))
        ? `${tn} of ${totalClosedAll} + ${an} alerts`
        : `${tn + an}${nseHiddenNote}`;
    }
    _renderAdminBadge();
  }

  function _renderOpenPositions(d) {
    const tbody = document.getElementById('positionsBody');
    if (!tbody) return;
    const rows = (d.open_trades || []).filter(r => _matchesMarket(r.market_bucket, 'TRADE'));
    window._cachedOpenPositions = d.open_trades || [];
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10" class="empty-row">No open paper positions for this filter. Use + Order Ticket or Track Paper Alert.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(p => {
      const id = String(p.id || p.trade_id || '');
      const curr = p.quote_currency || 'INR';
      const isLong = String(p.direction || 'LONG').toUpperCase() !== 'SHORT';
      const unpriced = p.pnl_status === 'UNPRICED' || p.priced === false;
      const pnlUsd = Number(p.unrealized_pnl_usd || 0);
      const pnlInr = Number(p.unrealized_pnl_inr || 0);
      const pnlCls = unpriced ? '' : (pnlUsd >= 0 ? 'pd-pos' : 'pd-neg');
      const rMult = Number(p.r_multiple || 0);
      const rCls = rMult >= 0 ? 'pd-pos' : 'pd-neg';
      const hasWs = p.live_stream_symbol && state.livePrices.has(p.live_stream_symbol);
      const srcTxt = unpriced ? 'UNQUOTED' : (hasWs ? 'WS <1s' : (p.quote_source || 'POLLED'));
      const srcTone = unpriced ? 'warn' : (hasWs ? 'bull' : 'muted');
      const curPx = hasWs ? state.livePrices.get(p.live_stream_symbol) : p.native_current;
      return `<tr>
        <td><strong>${_esc(p.symbol)}</strong><div class="pd-sub">${_esc(p.market_bucket)} · ${_esc(curr)}</div></td>
        <td><span class="${isLong ? 'badge-buy' : 'badge-sell'}">${isLong ? 'LONG' : 'SHORT'}</span></td>
        <td class="pd-num">${_fmtPx(p.native_entry, curr)}</td>
        <td class="pd-num" data-pd-px="${_esc(id)}">${unpriced ? 'UNQUOTED' : _fmtPx(curPx, curr)}</td>
        <td class="pd-num ${pnlCls}" data-pd-pnl="${_esc(id)}">${unpriced ? '—' : (curr === 'INR' ? _fmtSignedInr(pnlInr) : _fmtSignedUsd(pnlUsd))}<div class="pd-sub" data-pd-inr="${_esc(id)}">${curr !== 'INR' && !unpriced ? _fmtSignedInr(pnlInr) : ''}</div></td>
        <td class="pd-num ${rCls}" data-pd-r="${_esc(id)}">${(rMult >= 0 ? '+' : '') + rMult.toFixed(2)}R</td>
        <td class="pd-num">${Number(p.heat_contribution_pct || 0).toFixed(1)}%</td>
        <td class="pd-num">${_esc(p.time_in_trade_human || '—')}</td>
        <td class="pd-num">${Number(p.sl_distance_pct || 0).toFixed(2)}%</td>
        <td>
          <span class="pd-pill" data-pd-src="${_esc(id)}" data-tone="${srcTone}">${_esc(srcTxt)}</span>
          <button type="button" class="pd-act-btn" onclick="window.PaperDesk.closeTrade(${Number(p.id || 0)}, '${_esc(p.symbol)}')">Close</button>
        </td>
      </tr>`;
    }).join('');
  }

  function _renderAlerts(d) {
    const tbody = document.getElementById('pdAlertsBody');
    if (!tbody) return;
    const rows = ((d.paper_alerts || {}).active || []).filter(a => _matchesMarket(a.market_bucket, 'ALERT'));
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty-row">No active or pending paper alerts. Track setups from Crypto, Forex, Commodities, or the Order Ticket.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(a => {
      const curr = a.market_bucket === 'NSE' ? 'INR' : 'USDT';
      const isLong = String(a.direction || 'LONG').toUpperCase() !== 'SHORT';
      const livePx = a.live_stream_symbol && state.livePrices.has(a.live_stream_symbol)
        ? _fmtPx(state.livePrices.get(a.live_stream_symbol), curr) : '—';
      const pctLeft = a.remaining_pct != null ? `${a.remaining_pct}% left` : '';
      const syncSt = String(a.engine_sync_status || (a.paper_trade_id != null ? 'LINKED_OPEN' : 'LEGACY_UNLINKED')).toUpperCase();
      let syncLabel = 'LEGACY';
      let syncTone = 'muted';
      if (syncSt === 'SETTLED_CLOSED') {
        syncLabel = a.paper_trade_id != null ? `SETTLED #${a.paper_trade_id}` : 'SETTLED';
        syncTone = 'bull';
      } else if (syncSt === 'LINKED_OPEN' || syncSt === 'LINKED_PARTIAL') {
        syncLabel = a.paper_trade_id != null ? `${syncSt === 'LINKED_PARTIAL' ? 'PARTIAL' : 'LINKED'} #${a.paper_trade_id}` : 'LINKED';
        syncTone = 'info';
      } else if (syncSt === 'PENDING_ENTRY') {
        syncLabel = 'PENDING SYNC';
        syncTone = 'muted';
      } else if (syncSt.startsWith('BLOCKED:')) {
        syncLabel = 'BLOCKED';
        syncTone = 'bear';
      } else if (syncSt === 'DISABLED') {
        syncLabel = 'ALERT ONLY';
      }
      return `<tr>
        <td><strong>${_esc(a.symbol)}</strong><div class="pd-sub">${_esc(a.market_bucket)} · ${_esc(a.timeframe || '1h')}</div></td>
        <td><span class="${isLong ? 'badge-buy' : 'badge-sell'}">${isLong ? 'LONG' : 'SHORT'}</span></td>
        <td class="pd-num">${_fmtPx(a.entry, curr)}<div class="pd-sub">LTP <span data-pd-alert-ltp="${_esc(a.id)}">${livePx}</span></div></td>
        <td class="pd-num">${_fmtPx(a.current_sl, curr)}${a.breakeven_active ? '<div class="pd-sub pd-pos">BE active</div>' : ''}</td>
        <td class="pd-num">${_fmtPx(a.tp1, curr)}<div class="pd-sub">TP2 ${_fmtPx(a.tp2, curr)}</div></td>
        <td class="pd-num">${Number(a.rr_tp1 || 0).toFixed(2)}x</td>
        <td><span class="pd-pill" data-tone="${a.status === 'TP1_HIT' ? 'bull' : (a.status === 'ACTIVE' ? 'info' : 'muted')}">${_esc(a.status)}</span><div class="pd-sub">${_esc(pctLeft)}</div></td>
        <td><span class="pd-pill" data-tone="${syncTone}" title="${_esc(syncSt)}">${_esc(syncLabel)}</span><div class="pd-sub">${_esc(a.journal_status || 'PENDING')}</div></td>
        <td class="pd-actions-cell">
          <button type="button" class="pd-act-btn" onclick="window.PaperDesk.checkAlert('${_esc(a.id)}')">Check</button>
          <button type="button" class="pd-act-btn" onclick="window.PaperDesk.moveAlertBE('${_esc(a.id)}')">SL→BE</button>
          <button type="button" class="pd-act-btn pd-act-danger" onclick="window.PaperDesk.closeAlert('${_esc(a.id)}')">Close</button>
        </td>
      </tr>`;
    }).join('');
  }

  function _renderHistory(d) {
    const tbody = document.getElementById('historyBody');
    const cntEl = document.getElementById('historyTradeCount');
    const fxRate = Number((d.fx || {}).usd_inr_rate || 85.0) || 85.0;
    const tradeRows = (d.closed_history || [])
      .filter(t => _matchesMarket(t.market_bucket, 'TRADE'))
      .map(t => {
        const netPct = t.net_pnl_pct != null ? Number(t.net_pnl_pct) : (t.pnl_pct != null ? Number(t.pnl_pct) : null);
        const grossPct = t.gross_pnl_pct != null ? Number(t.gross_pnl_pct) : (t.pnl_pct != null ? Number(t.pnl_pct) : null);
        return {
          kind: 'TRADE',
          ts: t.exit_time || t.timestamp || '',
          symbol: t.symbol,
          bucket: t.market_bucket,
          dir: String(t.direction || 'LONG').toUpperCase(),
          qty: t.quantity,
          entry: t.entry_price,
          exit: t.exit_price,
          pnlInr: Number(t.pnl_inr != null ? t.pnl_inr : (t.net_pnl != null ? t.net_pnl : t.pnl || 0)),
          retPct: netPct,
          grossRetPct: grossPct,
          retBasis: t.return_basis || 'NET',
          curr: 'INR',
          reason: t.exit_reason || t.status || '',
          tag: t.data_quality || 'OK',
          strategyVariant: '',
        };
      });
    const alertRows = ((d.paper_alerts || {}).closed || [])
      .filter(a => _matchesMarket(a.market_bucket, 'ALERT'))
      .map(a => {
        const curr = a.market_bucket === 'NSE' ? 'INR' : 'USDT';
        const pts = Number(a.points_booked || 0);
        const entry = Number(a.entry || 0);
        const isLong = String(a.direction || 'LONG').toUpperCase() !== 'SHORT';
        const exitPx = entry > 0 ? (isLong ? entry + pts : Math.max(0.000001, entry - pts)) : 0;
        const pnlInr = curr === 'INR' ? pts : pts * fxRate;
        const retPct = entry > 0 ? (pts / entry) * 100 : null;
        return {
          kind: 'ALERT',
          ts: a.updated_at || a.created_at || '',
          symbol: a.symbol,
          bucket: a.market_bucket,
          dir: isLong ? 'LONG' : 'SHORT',
          qty: 1,
          entry,
          exit: exitPx,
          pnlInr,
          retPct,
          grossRetPct: retPct,
          retBasis: 'GROSS_PTS',
          curr,
          reason: a.status,
          tag: a.journal_status || 'UNIT_REF',
          strategyVariant: String(a.strategy_variant || '').toUpperCase(),
        };
      });
    const merged = tradeRows.concat(alertRows).sort((a, b) => String(b.ts).localeCompare(String(a.ts)));
    if (cntEl) {
      const totalClosedAll = Number(d.total_closed_trades || 0);
      const tradeLabel = (state.market === 'ALL' && totalClosedAll > tradeRows.length && _isMarketEnabled('NSE'))
        ? `${tradeRows.length} shown of ${totalClosedAll} trades`
        : `${tradeRows.length} trades`;
      const focusNote = !_isMarketEnabled('NSE') ? ' · NSE hidden (Market Focus OFF — ledger equity still includes all closed trades)' : '';
      cntEl.textContent = `${merged.length} records (${tradeLabel} · ${alertRows.length} alerts)${focusNote}`;
    }
    if (!tbody) return;
    if (!merged.length) {
      tbody.innerHTML = '<tr><td colspan="11" class="empty-row">No closed trade or alert history yet for this filter</td></tr>';
      return;
    }
    tbody.innerHTML = merged.map((r, i) => {
      const cls = r.pnlInr >= 0 ? 'pd-pos' : 'pd-neg';
      const tsShort = r.ts ? String(r.ts).replace('T', ' ').slice(0, 16) : '—';
      const retTitle = (r.grossRetPct != null && r.retPct != null && Math.abs(r.grossRetPct - r.retPct) > 0.005)
        ? `Net: ${r.retPct >= 0 ? '+' : ''}${r.retPct.toFixed(2)}% | Gross: ${r.grossRetPct >= 0 ? '+' : ''}${r.grossRetPct.toFixed(2)}%`
        : `Basis: ${r.retBasis}`;
      const radarBadge = r.strategyVariant === 'SESSION_RADAR' ? ' · <span class="pd-pill" data-tone="info">RADAR</span>' : '';
      return `<tr>
        <td class="pd-num">${i + 1}</td>
        <td class="pd-num pd-sub">${_esc(tsShort)}</td>
        <td><strong>${_esc(r.symbol)}</strong><div class="pd-sub">${_esc(r.bucket)} · <span class="pd-pill" data-tone="${r.kind === 'TRADE' ? 'info' : 'muted'}">${r.kind}</span>${radarBadge}</div></td>
        <td><span class="${r.dir === 'LONG' ? 'badge-buy' : 'badge-sell'}">${r.dir}</span></td>
        <td class="pd-num">${_fmtNum(r.qty, r.qty % 1 ? 4 : 0)}</td>
        <td class="pd-num">${_fmtPx(r.entry, r.curr)}</td>
        <td class="pd-num">${_fmtPx(r.exit, r.curr)}</td>
        <td class="pd-num ${cls}">${_fmtSignedInr(r.pnlInr)}<div class="pd-sub">${_fmtSignedUsd(r.pnlInr / fxRate)}</div></td>
        <td class="pd-num ${cls}" title="${_esc(retTitle)}">${r.retPct != null ? (r.retPct >= 0 ? '+' : '') + r.retPct.toFixed(2) + '%' : '—'}</td>
        <td class="pd-sub">${_esc(r.tag)}</td>
        <td class="pd-sub">${_esc(r.reason)}</td>
      </tr>`;
    }).join('');
  }

  function _renderAnalytics(d) {
    const attr = d.pnl_attribution || d.pnl_attribution_today || {};
    const totEl = document.getElementById('portAttribTotal');
    if (totEl) totEl.textContent = '₹' + Number(attr.today_realized_pnl || 0).toFixed(2);
    const renderBars = (elId, rows) => {
      const el = document.getElementById(elId);
      if (!el) return;
      if (!rows || !rows.length) {
        el.innerHTML = '<div class="pd-sub">No closed attribution today</div>';
        return;
      }
      const maxAbs = Math.max(1, ...rows.map(r => Math.abs(Number(r.pnl || 0))));
      el.innerHTML = rows.map(r => {
        const v = Number(r.pnl || 0);
        const w = Math.min(100, (Math.abs(v) / maxAbs) * 100);
        return `<div class="pd-bar-row"><span>${_esc(r.key)}</span><div class="pd-bar-track"><div class="pd-bar-fill" style="width:${w}%;background:${v >= 0 ? 'var(--bull)' : 'var(--bear)'}"></div></div><span class="pd-num ${v >= 0 ? 'pd-pos' : 'pd-neg'}">${_fmtSignedInr(v)}</span></div>`;
      }).join('');
    };
    renderBars('portAttribSignalBars', attr.by_signal_type);
    renderBars('portAttribRegimeBars', attr.by_regime);

    const ls = d.learning_summary || {};
    const learnEl = document.getElementById('pdLearningGrid');
    const gateEl = document.getElementById('pdMlGateBadge');
    if (gateEl) {
      const mg = ls.ml_gate || {};
      gateEl.textContent = mg.approved ? 'ML ACTIVE' : (mg.badge || 'ML Gated (fail-closed)');
      gateEl.dataset.tone = mg.approved ? 'bull' : 'warn';
    }
    if (learnEl) {
      const mkts = ls.markets || [];
      if (!mkts.length) {
        learnEl.innerHTML = '<div class="pd-sub">Learning status unavailable</div>';
      } else {
        learnEl.innerHTML = mkts.map(m => {
          const n = Number(m.paper_forward_trades || 0);
          const minT = Number(m.unlock_min_trades || 30);
          const pct = Math.min(100, Math.round((n / Math.max(1, minT)) * 100));
          return `<div class="pd-learn-card">
            <div class="pd-learn-top"><strong>${_esc(m.label || m.bucket)}</strong><span class="pd-pill" data-tone="${n >= minT ? 'bull' : 'muted'}">${_esc(m.learning_state || 'COLD_START')}</span></div>
            <div class="pd-bar-track" style="margin:6px 0;"><div class="pd-bar-fill" style="width:${pct}%;background:var(--accent-brand);"></div></div>
            <div class="pd-sub pd-num">${n}/${minT} trades · ${m.closed_alerts || 0} closed ${Number(m.closed_alerts || 0) === 1 ? 'alert' : 'alerts'} · ${m.win_rate_pct != null ? m.win_rate_pct + '% WR' : 'WR —'}</div>
          </div>`;
        }).join('');
      }
    }
  }

  function _renderAll() {
    if (state.desk && state.desk.market_focus) {
      if (state.market !== 'ALL' && state.market !== 'ALERTS' && !_isMarketEnabled(state.market)) {
        state.market = 'ALL';
      }
    }
    document.querySelectorAll('.pd-subtab-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.pdSubtab === state.subTab);
    });
    document.querySelectorAll('.pd-pane').forEach(p => {
      p.style.display = p.dataset.pdPane === state.subTab ? 'block' : 'none';
    });
    document.querySelectorAll('.pd-mkt-btn').forEach(btn => {
      const m = btn.dataset.pdMkt;
      if (m && m !== 'ALL' && m !== 'ALERTS') {
        btn.style.display = _isMarketEnabled(m) ? '' : 'none';
      }
      btn.classList.toggle('active', m === state.market);
    });
    const tk = document.getElementById('pdOrderTicket');
    if (tk) tk.style.display = state.ticketOpen ? 'block' : 'none';
    if (!state.desk) return;
    _renderSummary(state.desk);
    _renderOpenPositions(state.desk);
    _renderAlerts(state.desk);
    _renderHistory(state.desk);
    _renderAnalytics(state.desk);
  }

  async function refresh(force) {
    try {
      const res = await fetch(`${API_BASE}/api/paper/desk?limit=50`, {
        headers: _authHeaders(),
        cache: 'no-store',
      });
      if (!res.ok) {
        if ((res.status === 429 || res.status === 503) && !state.desk) {
          const eqUsd = document.getElementById('pdEquityUsd');
          const eqInr = document.getElementById('pdEquityInr');
          if (eqUsd) eqUsd.textContent = 'Loading…';
          if (eqInr) eqInr.textContent = 'Loading…';
        }
        throw new Error(`HTTP ${res.status}`);
      }
      state.desk = await res.json();
      _renderAll();
      _syncWsSubscriptions();
      if (force) _toast('Paper Desk refreshed', false);
    } catch (err) {
      _toast('Paper Desk refresh failed: ' + err.message, true);
    }
  }

  function _startPolling() {
    if (state.pollTimer) return;
    state.pollTimer = setInterval(() => {
      if (state.active && !document.hidden) refresh(false);
    }, POLL_MS);
  }

  function _stopPolling() {
    if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  }

  function setActive(isActive) {
    state.active = !!isActive;
    if (state.active) {
      _startPolling();
      _syncWsSubscriptions();
    } else {
      _stopPolling();
      _closeWs();
    }
  }

  function switchSubTab(tab) {
    state.subTab = tab;
    _renderAll();
  }

  function setMarket(mkt) {
    state.market = mkt;
    _renderAll();
  }

  function toggleTicket(forceState) {
    state.ticketOpen = typeof forceState === 'boolean' ? forceState : !state.ticketOpen;
    const tk = document.getElementById('pdOrderTicket');
    if (tk) tk.style.display = state.ticketOpen ? 'block' : 'none';
  }

  function onTicketMarketChange() {
    const mkt = (document.getElementById('pdTkMarket') || {}).value || 'CRYPTO';
    const symEl = document.getElementById('pdTkSymbol');
    const defaults = { CRYPTO: 'BTCUSDT', FOREX: 'EUR/USD', COMMODITY: 'GOLD', NSE: 'RELIANCE' };
    if (symEl) symEl.value = defaults[mkt] || 'BTCUSDT';
    state.preview = null;
    const box = document.getElementById('pdTkPreviewBox');
    if (box) box.innerHTML = '<div class="pd-sub">Click Preview SL/TP &amp; Size to fetch live bars and compute Dynamic SL/TP.</div>';
  }

  async function previewOrder() {
    const mkt = (document.getElementById('pdTkMarket') || {}).value || 'CRYPTO';
    const sym = ((document.getElementById('pdTkSymbol') || {}).value || 'BTCUSDT').trim().toUpperCase();
    const dir = (document.getElementById('pdTkDir') || {}).value || 'LONG';
    const tf = (document.getElementById('pdTkTf') || {}).value || '1h';
    const mode = (document.getElementById('pdTkSlMode') || {}).value || 'HYBRID';
    const riskPct = Number((document.getElementById('pdTkRiskPct') || {}).value || 0.5);
    const manualEntry = Number((document.getElementById('pdTkEntry') || {}).value || 0);
    const box = document.getElementById('pdTkPreviewBox');
    if (box) box.innerHTML = '<div class="pd-sub">Fetching completed bars &amp; computing Dynamic SL/TP…</div>';

    try {
      const taRes = await fetch(`${API_BASE}/api/intelligence/ta-analysis?market=${encodeURIComponent(mkt)}&symbol=${encodeURIComponent(sym)}&timeframe=${encodeURIComponent(tf)}&direction=${encodeURIComponent(dir)}`, { cache: 'no-store' });
      const taData = await taRes.json();
      const ta = taData.ta || {};
      const entry = manualEntry > 0 ? manualEntry : Number(ta.last_close || 0);
      const atr = Number(ta.atr14 || 0);
      if (!(entry > 0) || !(atr > 0)) {
        throw new Error('Live price/ATR unavailable for ' + sym + ' — enter Entry price manually or switch symbol.');
      }
      const capInr = Number(((state.desk || {}).equity || {}).total_equity_inr || 0);
      if (!(capInr > 0)) {
        throw new Error('Loading… desk equity unavailable — retry once /api/paper/desk loads.');
      }
      const dynRes = await fetch(`${API_BASE}/api/risk/dynamic-sl-tp`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          symbol: sym,
          market: mkt === 'NSE' ? 'NSE_EQUITY' : mkt,
          direction: dir,
          entry,
          atr_override: atr,
          capital_inr: capInr,
          risk_pct: riskPct,
          mode,
          timeframe: tf,
          current_price: entry,
          include_live_news: false,
        }),
      });
      const plan = await dynRes.json();
      const fxRate = Number(((state.desk || {}).fx || {}).usd_inr_rate || 85.0) || 85.0;
      const curr = mkt === 'NSE' ? 'INR' : 'USDT';
      const sizing = plan.sizing || {};
      const qty = Number(sizing.qty != null ? sizing.qty : (sizing.theoretical_qty || 0));
      const qtyUnit = sizing.qty_unit ? ' ' + sizing.qty_unit : '';
      const riskInr = Number(sizing.risk_amount_inr || 0);
      const tp1 = Number(plan.tp1 || 0);
      const tp2 = Number(plan.tp2 || 0);
      const tp3 = Number(plan.tp3 || 0);
      const sl = Number(plan.sl || 0);
      const rr = Number(plan.net_rr_tp1 != null ? plan.net_rr_tp1 : (plan.rr1 || 0));
      const verdict = String(plan.verdict || (rr >= 1.5 ? 'APPROVED_PAPER' : 'NO_TRADE'));
      const blockTxt = plan.block_reason || ((plan.blockers || [])[0]) || '';
      const qScoreRaw = plan.quality_score;
      const qScore = typeof qScoreRaw === 'number'
        ? qScoreRaw
        : (qScoreRaw && typeof qScoreRaw.score === 'number'
          ? qScoreRaw.score
          : (ta.bull_score != null && ta.bear_score != null ? Math.max(0, Math.min(100, 50 + (dir === 'LONG' ? ta.bull_score - ta.bear_score : ta.bear_score - ta.bull_score) * 6)) : null));

      state.preview = {
        market: mkt, symbol: sym, direction: dir, timeframe: tf, entry, sl, tp1, tp2, tp3, atr, rr, qty, riskInr,
        verdict,
        regime: String(plan.regime || ta.ta_bias || 'UNKNOWN').toUpperCase(),
        qualityScore: qScore,
        slBasis: String(plan.sl_basis || `${mode} · ATR ${atr.toPrecision(4)}`),
      };

      const entryEl = document.getElementById('pdTkEntry');
      if (entryEl && !manualEntry) entryEl.value = String(entry);
      const ok = verdict !== 'NO_TRADE' && rr >= 1.5 && sl > 0 && tp1 > 0;
      if (box) {
        box.innerHTML = `<div class="pd-prev-grid">
          <div><span class="pd-sub">VERDICT</span><div class="pd-pill" data-tone="${ok ? 'bull' : 'bear'}">${_esc(verdict)}</div></div>
          <div><span class="pd-sub">ENTRY</span><div class="pd-num">${_fmtPx(entry, curr)}</div></div>
          <div><span class="pd-sub">STOP LOSS</span><div class="pd-num pd-neg">${_fmtPx(sl, curr)}</div></div>
          <div><span class="pd-sub">TP1 / TP2</span><div class="pd-num pd-pos">${_fmtPx(tp1, curr)} / ${_fmtPx(tp2, curr)}</div></div>
          <div><span class="pd-sub">NET R:R</span><div class="pd-num ${rr >= 1.5 ? 'pd-pos' : 'pd-neg'}">${rr.toFixed(2)}x</div></div>
          <div><span class="pd-sub">QTY / RISK</span><div class="pd-num">${qty > 0 ? _fmtNum(qty, qty < 1 ? 5 : 2) + _esc(qtyUnit) : '—'} · $${(riskInr / fxRate).toFixed(2)} <span class="pd-sub">(₹${riskInr.toFixed(0)})</span></div></div>
        </div>
        <div class="pd-sub" style="margin-top:6px;">Basis: ${_esc(state.preview.slBasis)} · Regime: ${_esc(state.preview.regime)} · TA: ${_esc(ta.ta_bias || 'UNKNOWN')} · HTF: ${_esc(ta.htf_bias || 'UNKNOWN')}${blockTxt ? ' · Block: ' + _esc(blockTxt) : ''}</div>`;
      }
    } catch (err) {
      state.preview = null;
      if (box) box.innerHTML = `<div class="pd-neg pd-sub">Preview error: ${_esc(err.message)}</div>`;
    }
  }

  let _pendingAdminRetry = null;

  function promptAdminKey(retryFn) {
    _pendingAdminRetry = typeof retryFn === 'function' ? retryFn : null;
    const modal = document.getElementById('pdAdminModal');
    const inp = document.getElementById('pdAdminInput');
    if (modal && inp) {
      inp.value = _adminKey();
      modal.style.display = 'flex';
      setTimeout(() => inp.focus(), 40);
    }
  }

  function saveAdminKey(ev) {
    if (ev) ev.preventDefault();
    const inp = document.getElementById('pdAdminInput');
    _setAdminKey(inp ? inp.value : '');
    const modal = document.getElementById('pdAdminModal');
    if (modal) modal.style.display = 'none';
    const hasKey = Boolean(_adminKey());
    _toast(hasKey ? 'Admin key saved in sessionStorage for this tab.' : 'Admin key cleared.', false);
    const retry = _pendingAdminRetry;
    _pendingAdminRetry = null;
    if (hasKey && typeof retry === 'function') {
      void retry();
    }
  }

  async function submitPaperTrade() {
    if (!state.preview) {
      await previewOrder();
      if (!state.preview) return;
    }
    const p = state.preview;
    if (!_adminKey()) {
      promptAdminKey(() => submitPaperTrade());
      _toast('Enter Operator Admin Key to execute paper trade (sessionStorage only).', true);
      return;
    }
    const tag = ((document.getElementById('pdTkStrategy') || {}).value || 'DESK_MANUAL').trim().toUpperCase();
    try {
      const res = await fetch(`${API_BASE}/api/paper/trade`, {
        method: 'POST',
        headers: _authHeaders(),
        body: JSON.stringify({
          symbol: p.symbol,
          market: p.market,
          direction: p.direction,
          entry: p.entry,
          stop_loss: p.sl,
          target: p.tp1,
          atr: p.atr,
          strategy: tag,
          regime: p.regime,
          confidence: p.qualityScore || 0,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401 || res.status === 403) {
        if (res.status === 403) _setAdminKey('');
        promptAdminKey(() => submitPaperTrade());
        throw new Error(data.detail || data.error || 'Admin authorization required');
      }
      if (!res.ok || data.error) {
        const msg = (Array.isArray(data.reasons) && data.reasons.length) ? data.reasons.join(' | ') : (data.detail || data.error || `HTTP ${res.status}`);
        throw new Error(msg);
      }
      _toast(`Paper trade placed: ${p.symbol} ${p.direction} @ ${p.entry}`, false);
      toggleTicket(false);
      await refresh(false);
    } catch (err) {
      _toast('Paper trade blocked: ' + err.message, true);
    }
  }

  async function submitPaperAlert() {
    if (!state.preview) {
      await previewOrder();
      if (!state.preview) return;
    }
    const p = state.preview;
    if (!_adminKey()) {
      promptAdminKey(() => submitPaperAlert());
      _toast('Enter Operator Admin Key to track paper alert (sessionStorage only).', true);
      return;
    }
    const tag = ((document.getElementById('pdTkStrategy') || {}).value || 'DESK_ALERT').trim().toUpperCase();
    try {
      const res = await fetch(`${API_BASE}/api/paper-alerts/track`, {
        method: 'POST',
        headers: _authHeaders(true),
        body: JSON.stringify({
          symbol: p.symbol,
          market: p.market,
          direction: p.direction,
          timeframe: p.timeframe,
          entry: p.entry,
          sl: p.sl,
          tp1: p.tp1,
          tp2: p.tp2 || undefined,
          tp3: p.tp3 || undefined,
          atr: p.atr,
          strategy_variant: tag,
          regime_at_entry: p.regime,
          quality_score: p.qualityScore,
          sl_basis: p.slBasis,
          scaled_out_pct: 50,
          trigger_immediately: false,
        }),
      });
      if (res.status === 401 || res.status === 403) {
        if (res.status === 403) _setAdminKey('');
        promptAdminKey(() => submitPaperAlert());
        throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required');
      }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
      _toast(`Paper alert tracked: ${p.symbol} ${p.direction} (${p.rr.toFixed(2)}x R:R)`, false);
      state.subTab = 'alerts';
      toggleTicket(false);
      await refresh(false);
    } catch (err) {
      _toast('Track alert failed: ' + err.message, true);
    }
  }

  async function closeTrade(tradeId, sym) {
    if (!_adminKey()) { promptAdminKey(); _toast('Enter X-Admin-Key to close paper trade.', true); return; }
    if (!tradeId) return;
    let bodyObj = {};
    const openRow = ((state.desk || {}).open_trades || []).find(r => Number(r.id || r.trade_id || 0) === Number(tradeId));
    if (openRow && openRow.live_stream_symbol && state.livePrices.has(openRow.live_stream_symbol)) {
      bodyObj = { exit_price: state.livePrices.get(openRow.live_stream_symbol) };
    }
    try {
      const res = await fetch(`${API_BASE}/api/paper/close/${tradeId}`, {
        method: 'POST', headers: _authHeaders(), body: JSON.stringify(bodyObj),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
      _toast(`Closed ${sym} paper trade.`, false);
      await refresh(false);
    } catch (err) {
      _toast('Close failed: ' + err.message, true);
    }
  }

  async function checkAlert(id) {
    try {
      const res = await fetch(`${API_BASE}/api/paper-alerts/${encodeURIComponent(id)}/check`, { method: 'POST', headers: _authHeaders() });
      if (res.status === 401 || res.status === 403) { if (res.status === 403) _setAdminKey(''); promptAdminKey(); throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required'); }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      _toast('Alert checked against latest completed bar.', false);
      await refresh(false);
    } catch (err) { _toast('Check failed: ' + err.message, true); }
  }

  async function checkAllAlerts() {
    try {
      const res = await fetch(`${API_BASE}/api/paper-alerts/check-all`, { method: 'POST', headers: _authHeaders() });
      if (res.status === 401 || res.status === 403) { if (res.status === 403) _setAdminKey(''); promptAdminKey(); throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required'); }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      _toast(`Checked ${data.checked || 0} alerts (${data.transitioned || 0} updated).`, false);
      await refresh(false);
    } catch (err) { _toast('Check-all failed: ' + err.message, true); }
  }

  async function moveAlertBE(id) {
    try {
      const res = await fetch(`${API_BASE}/api/paper-alerts/${encodeURIComponent(id)}/breakeven`, { method: 'POST', headers: _authHeaders() });
      if (res.status === 401 || res.status === 403) { if (res.status === 403) _setAdminKey(''); promptAdminKey(); throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required'); }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      _toast(`SL moved to fee-adjusted BE (${data.status || 'OK'}).`, false);
      await refresh(false);
    } catch (err) { _toast('BE move failed: ' + err.message, true); }
  }

  async function closeAlert(id) {
    try {
      const res = await fetch(`${API_BASE}/api/paper-alerts/${encodeURIComponent(id)}/close`, {
        method: 'POST', headers: _authHeaders(), body: JSON.stringify({ reason: 'MANUAL_EXIT' }),
      });
      if (res.status === 401 || res.status === 403) { if (res.status === 403) _setAdminKey(''); promptAdminKey(); throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required'); }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      _toast('Alert closed & queued for Journal/Learning sync.', false);
      await refresh(false);
    } catch (err) { _toast('Close alert failed: ' + err.message, true); }
  }

  async function syncToJournal() {
    if (!_adminKey()) { promptAdminKey(); _toast('Enter X-Admin-Key to import closed trades & alerts to Journal.', true); return; }
    try {
      const res = await fetch(`${API_BASE}/api/journal/import-paper`, {
        method: 'POST', headers: _authHeaders(),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401 || res.status === 403) { if (res.status === 403) _setAdminKey(''); promptAdminKey(); throw new Error(res.status === 403 ? 'Invalid admin API key' : 'Admin key required'); }
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      _toast(`Synced to Journal: ${data.imported_trades || 0} trades + ${data.imported_alerts || 0} alerts.`, false);
      await refresh(false);
    } catch (err) { _toast('Journal sync failed: ' + err.message, true); }
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) _closeWs();
    else if (state.active) _syncWsSubscriptions();
  });
  window.addEventListener('pagehide', () => { _closeWs(); _stopPolling(); });

  // Honor /#portfolio deep link from /crypto header
  function _honorHashRoute() {
    try {
      const h = (window.location.hash || '').replace('#', '').toLowerCase();
      if (['portfolio', 'forex', 'commodity', 'orderblock', 'fno', 'overview'].includes(h)) {
        if (typeof window.switchTab === 'function') window.switchTab(h);
      }
    } catch {}
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => setTimeout(_honorHashRoute, 120));
  } else {
    setTimeout(_honorHashRoute, 120);
  }
  window.addEventListener('hashchange', _honorHashRoute);

  window.PaperDesk = {
    refresh,
    setActive,
    switchSubTab,
    setMarket,
    toggleTicket,
    onTicketMarketChange,
    previewOrder,
    submitPaperTrade,
    submitPaperAlert,
    closeTrade,
    checkAlert,
    checkAllAlerts,
    moveAlertBE,
    closeAlert,
    syncToJournal,
    promptAdminKey,
    saveAdminKey,
  };
})();
