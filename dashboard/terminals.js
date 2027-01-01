/* TradeAI PRO — #4 FX Macro Terminal & #2 Symmetric Option Chain Matrix */
(function () {
  'use strict';

  const API_BASE = (window.__TRADEAI_CONFIG__ && window.__TRADEAI_CONFIG__.API_BASE_URL) || '';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function fmt(v, d = 2) {
    if (v == null || !Number.isFinite(Number(v))) return '—';
    return Number(v).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  // ── Global Live FX & Spot Metals (Twelve Data paced + Yahoo fallback) ─────
  function _fxDec(sym) {
    if (sym === 'USD/JPY') return 3;
    if (sym === 'XAU/USD' || sym === 'XAG/USD') return 2;
    return 5;
  }

  window.loadFxLiveQuotes = async function (forceRefresh = false) {
    const body = document.getElementById('fxLiveQuotesBody');
    const badge = document.getElementById('fxLiveSourceBadge');
    const quotaBadge = document.getElementById('fxLiveCreditsBadge');
    if (!body) return;
    try {
      const q = forceRefresh ? '?force=true' : '';
      const res = await fetch(`${API_BASE}/api/forex/live-quotes${q}`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (badge) { badge.textContent = res.status === 403 ? 'STANDBY: NSE FOCUS' : 'UNAVAILABLE'; badge.className = `ob-badge ${res.status === 403 ? 'muted' : 'bear'}`; }
        body.innerHTML = `<div class="ob-empty">${esc(data.error || `HTTP ${res.status}`)}</div>`;
        return;
      }

      const used = Number(data.credits_used_today || 0);
      const softCap = Number(data.live_soft_cap || 720);
      const limit = Number(data.credits_limit || 800);
      if (quotaBadge) {
        quotaBadge.textContent = data.key_configured
          ? `TD ${used}/${softCap} (${limit} cap)`
          : 'KEYLESS FALLBACK';
        quotaBadge.className = `ob-badge ${data.key_configured ? (used >= softCap ? 'warn' : 'muted') : 'warn'}`;
      }

      const src = String(data.source || 'UNAVAILABLE').toUpperCase();
      const fresh = String(data.freshness || 'UNAVAILABLE').toUpperCase();
      const closedNote = !data.fx_market_open && fresh === 'LIVE' ? ' · CLOSED LAST' : '';
      if (badge) {
        const label = src === 'TWELVE_DATA'
          ? `TWELVE DATA LIVE${closedNote}`
          : (src === 'MIXED'
            ? `TD + YAHOO${closedNote}`
            : (src === 'YAHOO_FALLBACK'
              ? (data.key_configured ? 'YAHOO DELAYED (BACKUP)' : 'YAHOO DELAYED (NO KEY)')
              : 'UNAVAILABLE'));
        badge.textContent = label;
        badge.className = `ob-badge ${fresh === 'LIVE' ? 'bull' : (fresh === 'DELAYED' ? 'warn' : 'bear')}`;
      }

      const quotes = Array.isArray(data.quotes) ? data.quotes : [];
      if (!quotes.length) {
        body.innerHTML = '<div class="ob-empty">Global FX / Spot Metals quotes unavailable right now. No synthetic prices shown.</div>';
        return;
      }

      const tiles = quotes.map((item) => {
        const dec = _fxDec(item.symbol);
        const chg = item.change_pct != null ? Number(item.change_pct) : null;
        const chgCls = chg == null ? '' : (chg >= 0 ? 'ob-bull' : 'ob-bear');
        const isMetal = item.kind === 'METAL';
        const qSrc = String(item.source || '').toUpperCase();
        const tag = qSrc === 'TWELVE_DATA' ? 'LIVE' : 'DELAYED';
        const tagCls = qSrc === 'TWELVE_DATA' ? 'bull' : 'warn';
        const tsStr = item.as_of_utc ? new Date(item.as_of_utc).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false }) : '—';
        return `<div class="ob-metric-box" role="button" tabindex="0" title="Load ${esc(item.symbol)} chart" data-fx-symbol="${esc(item.symbol)}" style="min-width:0;cursor:pointer;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;">
            <span style="font-weight:700;color:var(--text-1);">${esc(item.symbol)}</span>
            <span class="ob-badge ${tagCls}" style="font-size:0.56rem;padding:1px 5px;">${tag}</span>
          </div>
          <strong class="ob-num" style="display:block;font-size:0.96rem;margin-top:2px;">${isMetal ? '$' : ''}${fmt(item.price, dec)}</strong>
          <small class="ob-num ${chgCls}" style="display:block;font-size:0.66rem;">${chg != null ? `${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%` : '—'} · ${esc(tsStr)}</small>
          ${item.proxy_note ? `<small style="display:block;font-size:0.6rem;color:var(--text-2);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${esc(item.proxy_note)}">${esc(item.proxy_note)}</small>` : ''}
        </div>`;
      }).join('');

      const cacheNote = data.cached ? `Cached (${Math.round(Number(data.cache_age_sec || 0))}s / ${data.cache_ttl_sec || 90}s TTL)` : 'Fresh upstream batch';
      body.innerHTML = `
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:0.5rem;">${tiles}</div>
        <div style="display:flex;justify-content:space-between;gap:0.5rem;flex-wrap:wrap;font-size:0.66rem;color:var(--text-2);margin-top:0.45rem;">
          <span>Paper-only quotes · Session: ${esc(data.fx_session || '—')} (${data.fx_market_open ? 'OPEN' : 'WEEKEND / CLOSED'})</span>
          <span>${esc(cacheNote)} · Auto-refresh 180s (tab visible)</span>
        </div>`;
      body.querySelectorAll('[data-fx-symbol]').forEach((tile) => {
        const sym = tile.dataset.fxSymbol;
        tile.addEventListener('click', () => {
          if (window.loadFxChart) window.loadFxChart(sym);
        });
        tile.addEventListener('keydown', (event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            if (window.loadFxChart) window.loadFxChart(sym);
          }
        });
      });
    } catch (err) {
      if (badge) { badge.textContent = 'ERROR'; badge.className = 'ob-badge bear'; }
      body.innerHTML = `<div class="ob-empty">Global live quotes error: ${esc(err.message)}</div>`;
    }
  };

  let _fxLiveTimer = null;
  function _startFxLivePoller() {
    if (_fxLiveTimer) return;
    _fxLiveTimer = setInterval(() => {
      if (document.hidden) return;
      const tabEl = document.getElementById('forexTab');
      if (tabEl && tabEl.classList.contains('active')) {
        void window.loadFxLiveQuotes(false);
      }
    }, 180_000);
  }

  // ── Interactive Forex & Spot Metals Candlestick Chart (shared TradeAIChartEngine) ──
  const _fxChart = { symbol: 'EUR/USD', tf: '1h', candles: [], visBars: 90, panOffset: 0, yScale: 1, yOffset: 0, hoverIx: null, layout: null, bound: false, oscMode: 'none', overlays: { ema: true, tl: true, rr: true, sr: true, ob: true, bb: false, vol: true } };
  const _fxChartIds = { canvas: 'fxChartCanvas', wrap: 'fxChartWrap', hud: 'fxChartHud', meta: 'fxChartMeta' };

  function _fxChartDec(sym, v) {
    if (sym === 'USD/JPY') return 3;
    if (sym === 'XAU/USD' || sym === 'XAG/USD') return 2;
    return Math.abs(Number(v || 0)) >= 20 ? 3 : 5;
  }
  const _fxChartOpts = { decFn: _fxChartDec, activeTabId: 'forexTab', market: 'FOREX', pricePrefix: '', emptyText: 'No Forex OHLCV candles available right now.' };
  function _drawFxChart() {
    if (window.TradeAIChartEngine) window.TradeAIChartEngine.drawOhlcvChart(_fxChart, _fxChartIds, _fxChartOpts);
  }
  function _bindFxChartEvents() {
    if (window.TradeAIChartEngine) window.TradeAIChartEngine.bindOhlcvChartEvents(_fxChart, _fxChartIds, _fxChartOpts);
  }

  async function _loadTaIntelStrip(market, symbol, tf, elId, decFn, opts = {}) {
    const el = document.getElementById(elId);
    if (!el) return;
    const fmtPx = (v) => (typeof decFn === 'function' ? Number(v).toFixed(decFn(v)) : Number(v).toFixed(2));
    const srcQ = opts && opts.source ? `&source=${encodeURIComponent(String(opts.source))}` : '';
    el.textContent = `Loading ${symbol} (${tf}) TA, chart patterns & global news…`;
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/ta-analysis?market=${encodeURIComponent(market)}&symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(tf)}${srcQ}`, { cache: 'no-store' });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || !d.ta) {
        el.textContent = `TA & news intel unavailable (${res.status}).`;
        return;
      }
      const ta = d.ta || {};
      const news = d.news || {};
      const ev = news.event_risk || {};
      const va = ta.volume_analysis || {};
      const pats = (ta.patterns || []).map((p) => `${p.pattern}${p.target_measured ? `→${fmtPx(p.target_measured)}` : ''}`)
        .concat((ta.candle_patterns || []).map((p) => p.pattern))
        .concat((ta.divergences || []).map((p) => p.type));
      const biasCls = ta.ta_bias === 'BULLISH' ? 'bull' : (ta.ta_bias === 'BEARISH' ? 'bear' : 'warn');
      const sentCls = news.sentiment === 'BULLISH' ? 'bull' : (news.sentiment === 'BEARISH' ? 'bear' : 'warn');
      const htf = ta.htf_bias && ta.htf_bias !== 'UNKNOWN' ? `<span class="ob-badge ${ta.htf_bias === 'BULLISH' ? 'bull' : (ta.htf_bias === 'BEARISH' ? 'bear' : 'warn')}">HTF: ${esc(ta.htf_bias)}</span>` : '';
      const cot = d.cot_positioning && d.cot_positioning.status === 'CACHED' ? `<span>COT: ${esc(d.cot_positioning.bias)} (${esc(d.cot_positioning.net_position_pct)}%)</span>` : '';
      const gs = d.global_session ? `<span>${esc(d.global_session.label || '')}</span>` : '';
      const paxg = d.spot_gold_paxg ? `<span>PAXG Spot: $${esc(fmtPx(d.spot_gold_paxg.price))} (vol ${esc(d.spot_gold_paxg.volume_1h)})</span>` : '';
      const morePats = (ta.all_patterns_count && ta.all_patterns_count > (ta.patterns || []).length) ? ` (+${ta.all_patterns_count - (ta.patterns || []).length} older)` : '';
      const canTrack = (ta.ta_bias === 'BULLISH' || ta.ta_bias === 'BEARISH') && Number.isFinite(Number(ta.last_close)) && Number(ta.last_close) > 0 && Number.isFinite(Number(ta.atr14)) && Number(ta.atr14) > 0;
      const trackDir = ta.ta_bias === 'BULLISH' ? 'LONG' : 'SHORT';
      const taSrc = String((ta && ta.source) || (opts && opts.source) || '');
      const trackBtn = canTrack ? `<button type="button" class="terminal-ghost-btn" style="padding:2px 7px;font-size:0.65rem;" data-ta-track="1" data-market="${esc(market)}" data-symbol="${esc(symbol)}" data-tf="${esc(tf)}" data-dir="${esc(trackDir)}" data-entry="${Number(ta.last_close)}" data-atr="${Number(ta.atr14)}" data-source="${esc(taSrc)}">Track Paper</button>` : '';
      const heads = (news.top_items || []).slice(0, 2).map((h) => `<span style="opacity:.85;">• ${esc(h.source)}: ${esc(String(h.headline || '').slice(0, 95))}</span>`).join(' ');
      el.innerHTML = `<div style="display:flex;gap:.45rem;flex-wrap:wrap;align-items:center;">
          <span class="ob-badge ${biasCls}">TA: ${esc(ta.ta_bias || 'UNKNOWN')}</span>
          ${htf}
          <span>Patterns: <strong>${esc(pats.length ? pats.join(', ') : 'None')}</strong>${esc(morePats)}</span>
          <span>Vol: ${va.vol_ratio != null ? `${esc(va.vol_ratio)}× (${esc(va.confirmation || '')})` : '—'}</span>
          <span>MACD: ${esc((ta.macd && ta.macd.state) || '—')}</span>
          <span>RSI: ${esc(ta.rsi14 ?? '—')}</span>
          ${cot}${paxg}${gs}
          <span class="ob-badge ${sentCls}">News: ${esc(news.sentiment || 'UNKNOWN')} (${esc(news.fresh_count || 0)})</span>
          <span>Cal: ${esc(ev.action || 'DATA_UNAVAILABLE')} (${esc(ev.calendar_source || '—')})</span>
          ${trackBtn}
        </div>${heads ? `<div style="margin-top:.3rem;display:flex;gap:.65rem;flex-wrap:wrap;font-size:.66rem;">${heads}</div>` : ''}`;
      const trackEl = el.querySelector('[data-ta-track="1"]');
      if (trackEl) {
        trackEl.addEventListener('click', () => {
          window.trackGlobalTaSetup(
            trackEl.dataset.market,
            trackEl.dataset.symbol,
            trackEl.dataset.tf,
            trackEl.dataset.dir,
            Number(trackEl.dataset.entry),
            Number(trackEl.dataset.atr),
            trackEl.dataset.source || '',
          );
        });
      }
    } catch (err) {
      el.textContent = `TA & news intel error: ${err.message}`;
    }
  }

  window.trackGlobalTaSetup = async function (market, symbol, tf, direction, entry, atr, dataSource = '') {
    const risk = Math.max(atr * 1.8, entry * 0.0025);
    const sl = direction === 'LONG' ? entry - risk : entry + risk;
    const tp1 = direction === 'LONG' ? entry + risk * 1.7 : Math.max(0.000001, entry - risk * 1.7);
    const tp2 = direction === 'LONG' ? entry + risk * 2.5 : Math.max(0.000001, entry - risk * 2.5);
    try {
      const payload = { market, symbol, timeframe: tf, direction, entry, sl, tp1, tp2, atr, strategy_variant: 'TA_CONFLUENCE', regime_at_entry: 'UNKNOWN', auto_log_feedback: true };
      if (dataSource) payload.data_source = String(dataSource);
      const _admKey = (typeof sessionStorage !== 'undefined' && (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key'))) || '';
      const _hdrs = { 'Content-Type': 'application/json' };
      if (_admKey) _hdrs['X-Admin-Key'] = String(_admKey).trim();
      const _retryTrack = () => window.trackGlobalTaSetup(market, symbol, tf, direction, entry, atr, dataSource);
      const res = await fetch(`${API_BASE}/api/paper-alerts/track`, {
        method: 'POST',
        headers: _hdrs,
        body: JSON.stringify(payload),
      });
      if ((res.status === 401 || res.status === 403) && window.PaperDesk && typeof window.PaperDesk.promptAdminKey === 'function') {
        window.PaperDesk.promptAdminKey(_retryTrack);
        return;
      }
      const d = await res.json().catch(() => ({}));
      alert(res.ok ? `Paper alert tracked: ${symbol} ${direction} (${d.alert?.id || 'ok'})` : `Blocked: ${d.detail || res.status}`);
    } catch (e) {
      alert(`Track failed: ${e.message}`);
    }
  };

  window.loadFxChart = async function (symbolOverride, tfOverride) {
    _bindFxChartEvents();
    const sel = document.getElementById('fxChartSymbolSelect');
    const title = document.getElementById('fxChartTitle');
    const badge = document.getElementById('fxChartSourceBadge');
    if (symbolOverride) _fxChart.symbol = String(symbolOverride).trim().toUpperCase().replace('_', '/');
    else if (sel && sel.value) _fxChart.symbol = String(sel.value).trim().toUpperCase().replace('_', '/');
    if (tfOverride) _fxChart.tf = String(tfOverride).trim();
    if (sel) sel.value = _fxChart.symbol;
    if (title) title.textContent = `${_fxChart.symbol} Chart`;
    document.querySelectorAll('#fxChartTfBtns [data-fx-tf]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-fx-tf') === _fxChart.tf);
    });
    if (badge) { badge.textContent = 'LOADING…'; badge.className = 'ob-badge muted'; }
    const urlSym = _fxChart.symbol.replace('/', '_');
    try {
      const res = await fetch(`${API_BASE}/api/forex/ohlcv/${encodeURIComponent(urlSym)}?interval=${encodeURIComponent(_fxChart.tf)}&bars=160`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        _fxChart.candles = [];
        if (badge) { badge.textContent = res.status === 403 ? 'STANDBY' : 'ERROR'; badge.className = `ob-badge ${res.status === 403 ? 'muted' : 'bear'}`; }
        _drawFxChart();
        return;
      }
      _fxChart.candles = Array.isArray(data.candles) ? data.candles : [];
      _fxChart.panOffset = 0;
      _fxChart.hoverIx = null;
      const fresh = String(data.freshness || 'DELAYED').toUpperCase();
      if (badge) {
        badge.textContent = _fxChart.candles.length ? `${fresh} · ${String(data.source || 'YAHOO').replace('YAHOO_CHART_V8', 'YAHOO')}` : 'UNAVAILABLE';
        badge.className = `ob-badge ${_fxChart.candles.length ? (fresh === 'LIVE' ? 'bull' : 'warn') : 'bear'}`;
      }
      _drawFxChart();
      void _loadTaIntelStrip('FOREX', _fxChart.symbol, _fxChart.tf, 'fxTaIntelStrip', _fxChartDec);
    } catch (_) {
      _fxChart.candles = [];
      if (badge) { badge.textContent = 'OFFLINE'; badge.className = 'ob-badge bear'; }
      _drawFxChart();
    }
  };

  // ── #4 Institutional FX Macro Terminal ────────────────────────────────────
  window.loadFxMacroTerminal = async function () {
    const el = document.getElementById('fxMacroTerminalBody');
    const badge = document.getElementById('fxMacroSourceBadge');
    if (!el) return;
    try {
      const res = await fetch(`${API_BASE}/api/forex/intelligence`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (badge) { badge.textContent = 'UNAVAILABLE'; badge.className = 'ob-badge warn'; }
        el.innerHTML = `<div class="ob-empty">${esc(data.error || `HTTP ${res.status}`)}</div>`;
        return;
      }

      const ms = data.macro_snapshot || {};
      const src = String(ms.feed_source || 'FALLBACK').toUpperCase();
      if (badge) {
        badge.textContent = `${src} · ${ms.macro_regime || 'NEUTRAL'}`;
        badge.className = `ob-badge ${src === 'LIVE' ? 'bull' : 'warn'}`;
      }

      const quotes = ms.quotes || {};
      const order = ['dxy', 'us_10y', 'gold', 'wti', 'brent', 'sp500', 'nasdaq'];
      const crossHtml = order.filter(k => quotes[k]).map((k) => {
        const q = quotes[k];
        const chg = Number(q.change_pct || 0);
        const cls = chg > 0 ? 'ob-bull' : (chg < 0 ? 'ob-bear' : '');
        return `<div class="ob-metric-box">
          <span>${esc(q.name || k.toUpperCase())}</span>
          <strong class="ob-num">${fmt(q.price, q.unit === '%' ? 2 : 2)} <small style="font-weight:500;">${esc(q.unit || '')}</small></strong>
          <small class="ob-num ${cls}" style="display:block;font-size:.66rem;">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</small>
        </div>`;
      }).join('') || '<div class="ob-empty">Macro quotes unavailable.</div>';

      const ev = data.event_gate || {};
      const evCls = ev.event_risk === 'EVENT_RISK_SKIP' ? 'bear' : (ev.event_risk === 'CLEAR' ? 'bull' : 'warn');

      // Historical VaR/CVaR 95%
      const varMap = data.var_metrics || {};
      const varKeys = Object.keys(varMap);
      const varHtml = varKeys.length
        ? `<table class="ob-table"><thead><tr><th>Pair</th><th class="r">VaR 95%</th><th class="r">CVaR 95%</th><th class="r">Bars</th></tr></thead><tbody>` +
          varKeys.map(p => {
            const m = varMap[p];
            return `<tr><td><strong>${esc(p)}</strong></td><td class="r ob-num ob-bear">-${fmt(m.var_pct, 3)}%</td><td class="r ob-num ob-bear">-${fmt(m.cvar_pct, 3)}%</td><td class="r ob-num">${m.observations}</td></tr>`;
          }).join('') + `</tbody></table>`
        : '<div class="ob-empty">Warm OHLCV cache (&ge;30 bars) to compute Historical VaR / CVaR 95%.</div>';

      // Correlation matrix
      const cm = data.correlation_matrix || {};
      const pairs = Object.keys(cm).slice(0, 6);
      let corrHtml = '<div class="ob-empty">Warm &ge;2 cached pairs (&ge;15 overlapping returns) to compute live correlation matrix.</div>';
      if (pairs.length >= 2) {
        corrHtml = `<div style="overflow-x:auto;"><table class="ob-table"><thead><tr><th>Pair</th>${pairs.map(p => `<th class="r">${esc(p)}</th>`).join('')}</tr></thead><tbody>` +
          pairs.map(p1 => `<tr><td><strong>${esc(p1)}</strong></td>` +
            pairs.map(p2 => {
              const v = cm[p1] ? cm[p1][p2] : null;
              if (v == null) return '<td class="r ob-num">—</td>';
              const a = Math.min(0.45, Math.abs(Number(v)) * 0.45).toFixed(2);
              const bg = Number(v) >= 0 ? `rgba(16,185,129,${a})` : `rgba(244,63,94,${a})`;
              return `<td class="r ob-num" style="background:${bg};">${Number(v).toFixed(2)}</td>`;
            }).join('') + `</tr>`).join('') + `</tbody></table></div>`;
      }

      const rx = data.risk_xray || null;
      const rxHtml = (window.VibeLab && rx && rx.available)
        ? `<div style="margin-top:.75rem;padding-top:.65rem;border-top:1px solid var(--border-subtle);">${window.VibeLab.renderRiskXRayHtml(rx)}</div>`
        : '';
      const wfNote = data.wf_honesty_note || '10y rolling WF: FOREX 1d DSR = 0.00 — paper research only.';
      const roBadge = data.read_only_mode ? '<span class="ob-badge warn">READ-ONLY / PAPER</span>' : '';
      el.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:.5rem;flex-wrap:wrap;margin-bottom:.65rem;padding:.55rem .7rem;background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:8px;">
          <span style="font-size:.76rem;color:var(--text-1);">${esc(ms.macro_cue_summary || 'Macro narrative unavailable.')}</span>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">${roBadge}<span class="ob-badge ${evCls}">RSS EVENT: ${esc(ev.event_risk || 'UNAVAILABLE')}</span></div>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:.5rem;margin-bottom:.85rem;">${crossHtml}</div>
        <div class="ob-grid-2">
          <div><strong style="font-size:.74rem;display:block;margin-bottom:.35rem;">Historical VaR / CVaR (95%)</strong>${varHtml}</div>
          <div><strong style="font-size:.74rem;display:block;margin-bottom:.35rem;">Pair Return Correlation (${esc(data.correlation_source || 'unavailable')})</strong>${corrHtml}</div>
        </div>
        ${rxHtml}
        <div style="font-size:.68rem;color:var(--text-2);margin-top:.5rem;">${esc(wfNote)} · Source: ${esc(src)} (never fabricated).</div>`;
    } catch (err) {
      el.innerHTML = `<div class="ob-empty">FX Macro Terminal error: ${esc(err.message)}</div>`;
    }
  };

  // ── #2 Symmetric Option Chain Matrix ──────────────────────────────────────
  function _fmtOi(v) {
    const n = Number(v || 0);
    if (n >= 1e5) return `${(n / 1e5).toFixed(2)}L`;
    if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
    return String(n);
  }

  window.loadFnoOptionChain = async function (symbolOverride) {
    const body = document.getElementById('fnoOptionChainBody');
    const badge = document.getElementById('fnoChainStatusBadge');
    const meta = document.getElementById('fnoChainMeta');
    if (!body) return;
    const sel = document.getElementById('fnoUnderlyingSelect');
    const sym = String(symbolOverride || (sel && sel.value) || 'NIFTY 50').trim().toUpperCase();
    const showGreeks = Boolean((document.getElementById('fnoShowGreeksToggle') || {}).checked);
    body.innerHTML = '<div class="ob-empty">Loading option chain…</div>';

    try {
      const res = await fetch(`${API_BASE}/api/fno/chain/${encodeURIComponent(sym)}`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      const live = res.ok && data.status === 'live' && Array.isArray(data.rows) && data.rows.length > 0;
      if (badge) {
        badge.textContent = live ? 'LIVE_OI · BOX C' : 'OI UNAVAILABLE · PRICE-VOLUME ONLY';
        badge.className = `ob-badge ${live ? 'bull' : 'warn'}`;
      }
      if (meta) {
        const sp = data.spot != null ? `Spot ₹${fmt(data.spot)}` : 'Spot —';
        const fu = data.future != null ? ` · Fut ₹${fmt(data.future)}` : '';
        const bs = data.basis_pct != null ? ` · Basis ${Number(data.basis_pct).toFixed(2)}%` : '';
        meta.textContent = `${sym} · ${sp}${fu}${bs}`;
      }
      if (!live) {
        body.innerHTML = `<div class="ob-empty" style="padding:1rem;"><strong>${esc(data.source || 'PRICE_VOLUME_ONLY')}</strong> — ${esc(data.reason || 'Box C live option chain offline (Shoonya Static-IP required). No synthetic strikes rendered.')}</div>`;
        return;
      }

      const maxOi = Math.max(1, Number(data.max_oi || 1));
      const gHead = showGreeks ? '<th class="r">Δ / θ</th>' : '';
      const rowsHtml = data.rows.map((r) => {
        const ceW = Math.min(100, (Number(r.ce.oi || 0) / maxOi) * 100).toFixed(1);
        const peW = Math.min(100, (Number(r.pe.oi || 0) / maxOi) * 100).toFixed(1);
        const ceG = r.ce.greeks ? `${Number(r.ce.greeks.delta).toFixed(2)} / ${Number(r.ce.greeks.theta_daily).toFixed(1)}` : '—';
        const peG = r.pe.greeks ? `${Number(r.pe.greeks.delta).toFixed(2)} / ${Number(r.pe.greeks.theta_daily).toFixed(1)}` : '—';
        const rowBg = r.is_atm ? 'background:rgba(34,211,238,0.10);' : '';
        return `<tr style="${rowBg}">
          <td class="r ob-num" style="position:relative;"><div style="position:absolute;right:0;top:4px;bottom:4px;width:${ceW}%;background:rgba(244,63,94,0.16);z-index:0;"></div><span style="position:relative;z-index:1;">${_fmtOi(r.ce.oi)}</span></td>
          <td class="r ob-num ${Number(r.ce.oi_chg) >= 0 ? 'ob-bull' : 'ob-bear'}">${_fmtOi(r.ce.oi_chg)}</td>
          <td class="r ob-num">${r.ce.iv_pct != null ? Number(r.ce.iv_pct).toFixed(1) + '%' : '—'}</td>
          ${showGreeks ? `<td class="r ob-num" style="font-size:.66rem;">${ceG}</td>` : ''}
          <td class="r ob-num"><strong>₹${fmt(r.ce.ltp)}</strong></td>
          <td class="r ob-num" style="text-align:center;font-weight:800;color:var(--accent-brand);">${fmt(r.strike, 0)}${r.is_atm ? ' ★' : ''}</td>
          <td class="ob-num"><strong>₹${fmt(r.pe.ltp)}</strong></td>
          ${showGreeks ? `<td class="r ob-num" style="font-size:.66rem;">${peG}</td>` : ''}
          <td class="r ob-num">${r.pe.iv_pct != null ? Number(r.pe.iv_pct).toFixed(1) + '%' : '—'}</td>
          <td class="r ob-num ${Number(r.pe.oi_chg) >= 0 ? 'ob-bull' : 'ob-bear'}">${_fmtOi(r.pe.oi_chg)}</td>
          <td class="ob-num" style="position:relative;"><div style="position:absolute;left:0;top:4px;bottom:4px;width:${peW}%;background:rgba(16,185,129,0.16);z-index:0;"></div><span style="position:relative;z-index:1;">${_fmtOi(r.pe.oi)}</span></td>
        </tr>`;
      }).join('');

      body.innerHTML = `<div style="overflow-x:auto;"><table class="ob-table">
        <thead><tr>
          <th class="r">CE OI</th><th class="r">CE ΔOI</th><th class="r">CE IV</th>${gHead}<th class="r">CE LTP</th>
          <th style="text-align:center;">STRIKE</th>
          <th>PE LTP</th>${gHead}<th class="r">PE IV</th><th class="r">PE ΔOI</th><th>PE OI</th>
        </tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>`;
    } catch (err) {
      body.innerHTML = `<div class="ob-empty">Option chain error: ${esc(err.message)}</div>`;
    }
  };

  // ── Commodities Terminal (Binance USD-M Live Proxy + Yahoo 60s Fallback) ─
  function _commDec(sym, v) {
    if (sym === 'NATURALGAS' || sym === 'COPPER') return 4;
    return Math.abs(Number(v || 0)) < 1 ? 4 : 2;
  }

  const _COMM_WS_BASE = 'wss://fstream.binance.com/market/stream?streams=';
  const _COMM_WS_STALE_MS = 60000;
  const _COMM_BINANCE_SRC = 'BINANCE_USDM_PROXY';
  const _COMM_YAHOO_SRC = 'YAHOO_CHART_V8_PROXY';

  // ── Interactive Commodity Candlestick Chart (shared TradeAIChartEngine) ──
  const _commChart = { symbol: 'GOLD', tf: '1h', candles: [], dataSource: '', wsStream: '', wsLive: false, lastTickMs: 0, ws: null, wsTimer: null, wsGen: 0, wsRaf: false, visBars: 90, panOffset: 0, yScale: 1, yOffset: 0, hoverIx: null, layout: null, bound: false, oscMode: 'none', overlays: { ema: true, tl: true, rr: true, sr: true, ob: true, bb: false, vol: true } };
  let _commChartReqId = 0;
  const _commChartOpts = { decFn: _commDec, activeTabId: 'commodityTab', market: 'COMMODITY', pricePrefix: '$', emptyText: 'No commodity OHLCV candles available right now.' };
  function _drawOhlcvChart(st, ids) {
    if (window.TradeAIChartEngine) window.TradeAIChartEngine.drawOhlcvChart(st, ids, _commChartOpts);
  }

  const _commChartIds = { canvas: 'commChartCanvas', wrap: 'commChartWrap', hud: 'commChartHud', meta: 'commChartMeta' };

  function _setCommChartBadge(text, tone) {
    const badge = document.getElementById('commChartSourceBadge');
    if (badge) { badge.textContent = text; badge.className = `ob-badge ${tone}`; }
  }

  function _drawCommChartLoading(symbol, tf) {
    const cv = document.getElementById(_commChartIds.canvas);
    if (!cv || typeof cv.getContext !== 'function') return;
    const ctx = cv.getContext('2d');
    if (!ctx) return;
    const wrap = document.getElementById(_commChartIds.wrap);
    const hud = document.getElementById(_commChartIds.hud);
    const dpr = window.devicePixelRatio || 1;
    const wrapW = wrap ? (wrap.clientWidth || (typeof wrap.getBoundingClientRect === 'function' ? wrap.getBoundingClientRect().width : 0)) : 0;
    const cssW = Math.max(260, Math.floor(wrapW || cv.clientWidth || cv.width || 700));
    const cssH = Math.max(260, Math.floor((wrap && wrap.clientHeight) || cv.clientHeight || cv.height || 440));
    cv.width = Math.round(cssW * dpr);
    cv.height = Math.round(cssH * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
    ctx.font = '12px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(`Loading ${symbol} ${tf} chart…`, cssW / 2, cssH / 2);
    if (hud) hud.style.display = 'none';
  }

  function _stopCommWs() {
    _commChart.wsGen += 1;
    if (_commChart.wsTimer) {
      clearTimeout(_commChart.wsTimer);
      _commChart.wsTimer = null;
    }
    if (_commChart.ws) {
      const old = _commChart.ws;
      _commChart.ws = null;
      try { old.close(); } catch (_) {}
    }
    _commChart.wsLive = false;
    _commChart.wsStream = '';
  }

  function _scheduleCommRedraw() {
    if (_commChart.wsRaf) return;
    _commChart.wsRaf = true;
    const run = () => {
      _commChart.wsRaf = false;
      _drawOhlcvChart(_commChart, _commChartIds, _commDec, 'commodityTab');
    };
    if (typeof window.requestAnimationFrame === 'function') window.requestAnimationFrame(run);
    else setTimeout(run, 16);
  }

  function _applyCommKlineUpdate(k) {
    if (!k || typeof k !== 'object') return false;
    const openMs = Number(k.t);
    const o = Number(k.o), h = Number(k.h), l = Number(k.l), c = Number(k.c), v = Number(k.v || 0);
    if (!Number.isFinite(openMs) || !Number.isFinite(o) || !Number.isFinite(h) || !Number.isFinite(l) || !Number.isFinite(c)) {
      return false;
    }
    // Strictly never append Binance ticks onto non-Binance history.
    if (_commChart.dataSource !== _COMM_BINANCE_SRC) return false;
    const tsIso = new Date(openMs).toISOString().replace('.000Z', 'Z');
    const bar = { timestamp: tsIso, open: o, high: h, low: l, close: c, volume: Number.isFinite(v) ? v : 0 };
    const arr = _commChart.candles;
    if (!arr.length) {
      arr.push(bar);
    } else {
      const last = arr[arr.length - 1];
      const lastMs = Date.parse(String(last.timestamp || last.t || ''));
      if (Number.isFinite(lastMs) && lastMs === openMs) {
        arr[arr.length - 1] = bar;
      } else if (!Number.isFinite(lastMs) || openMs > lastMs) {
        arr.push(bar);
        if (arr.length > 200) arr.shift();
      } else {
        return false;
      }
    }
    return true;
  }

  function _triggerCommYahooFallback(gen) {
    if (gen !== _commChart.wsGen) return;
    _stopCommWs();
    _commChart.dataSource = _COMM_YAHOO_SRC;
    _commChart.candles = [];
    _setCommChartBadge('DELAYED · PROXY', 'warn');
    if (typeof window.loadCommodityTerminal === 'function') {
      void window.loadCommodityTerminal(false, { source: 'yfinance' });
    } else {
      void window.loadCommodityChart(_commChart.symbol, _commChart.tf, { source: 'yfinance', skipTerminalReload: true });
    }
  }

  function _startCommWs(wsStream, expectedSymbol, expectedTf) {
    _stopCommWs();
    const clean = String(wsStream || '').trim().toLowerCase();
    if (!/^[a-z0-9]+@kline_(15m|1h|4h|1d)$/.test(clean)) return;
    const WSImpl = window.WebSocket || (typeof WebSocket !== 'undefined' ? WebSocket : null);
    if (!WSImpl) {
      _setCommChartBadge('DELAYED · PROXY', 'warn');
      return;
    }
    const gen = _commChart.wsGen;
    _commChart.wsStream = clean;
    _commChart.wsLive = false;
    _commChart.lastTickMs = 0;
    _setCommChartBadge('CONNECTING · PROXY (Binance)', 'muted');

    const armWatchdog = () => {
      if (_commChart.wsTimer) clearTimeout(_commChart.wsTimer);
      _commChart.wsTimer = setTimeout(() => _triggerCommYahooFallback(gen), _COMM_WS_STALE_MS);
    };
    armWatchdog();

    let ws;
    try {
      ws = new WSImpl(`${_COMM_WS_BASE}${clean}`);
    } catch (_) {
      return;
    }
    _commChart.ws = ws;

    const onMsg = (evt) => {
      if (gen !== _commChart.wsGen) return;
      let msg;
      try { msg = JSON.parse(String(evt && evt.data ? evt.data : '')); } catch (_) { return; }
      const k = msg && (msg.data ? msg.data.k : msg.k);
      if (!k || String(k.i || '').toLowerCase() !== String(expectedTf || '').toLowerCase()) return;
      if (_commChart.symbol !== expectedSymbol || _commChart.dataSource !== _COMM_BINANCE_SRC) return;
      if (!_applyCommKlineUpdate(k)) return;
      _commChart.lastTickMs = Date.now();
      armWatchdog();
      if (!_commChart.wsLive) {
        _commChart.wsLive = true;
        _setCommChartBadge('LIVE · PROXY (Binance)', 'bull');
        const srcBadge = document.getElementById('commSourceBadge');
        if (srcBadge) { srcBadge.textContent = 'LIVE · PROXY (Binance)'; srcBadge.className = 'ob-badge bull'; }
      }
      _scheduleCommRedraw();
    };
    const onErr = () => {
      // Keep the 60s watchdog active; only switch after silence timeout expires.
    };
    const onClose = () => {
      if (gen !== _commChart.wsGen) return;
      _commChart.ws = null;
      _commChart.wsLive = false;
      if (_commChart.dataSource === _COMM_BINANCE_SRC) {
        _setCommChartBadge('CONNECTING · PROXY (Binance)', 'muted');
      }
    };
    if (typeof ws.addEventListener === 'function') {
      ws.addEventListener('message', onMsg);
      ws.addEventListener('error', onErr);
      ws.addEventListener('close', onClose);
    } else {
      ws['on' + 'message'] = onMsg;
      ws['on' + 'error'] = onErr;
      ws['on' + 'close'] = onClose;
    }
  }

  window.stopCommodityLiveStream = _stopCommWs;

  window.loadCommodityChart = async function (symbolOverride, tfOverride, opts = {}) {
    const reqId = ++_commChartReqId;
    const sel = document.getElementById('commChartSymbolSelect');
    const title = document.getElementById('commChartTitle');
    const reqSource = String((opts && opts.source) || 'auto').trim().toLowerCase();
    const skipTerminalReload = Boolean(opts && opts.skipTerminalReload);
    const prevSource = _commChart.dataSource;
    const prevSymbol = _commChart.symbol;
    const prevTf = _commChart.tf;

    _stopCommWs();
    if (symbolOverride) _commChart.symbol = String(symbolOverride).trim().toUpperCase();
    else if (sel && sel.value) _commChart.symbol = String(sel.value).trim().toUpperCase();
    if (tfOverride) _commChart.tf = String(tfOverride).trim();
    const reqSymbol = _commChart.symbol;
    const reqTf = _commChart.tf;
    const switchingSeries = (reqSymbol !== prevSymbol)
      || (reqTf !== prevTf)
      || (Boolean(prevSource) && reqSource !== 'auto' && prevSource !== (reqSource === 'binance' ? _COMM_BINANCE_SRC : _COMM_YAHOO_SRC));
    if (sel) sel.value = reqSymbol;
    if (title) title.textContent = `${reqSymbol} Chart`;
    document.querySelectorAll('#commChartTfBtns [data-comm-tf]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-comm-tf') === reqTf);
    });
    _setCommChartBadge('LOADING…', 'muted');
    if (switchingSeries) {
      _commChart.candles = [];
    }
    if (!_commChart.candles.length || switchingSeries) {
      _drawCommChartLoading(reqSymbol, reqTf);
    }
    try {
      const srcQ = reqSource && reqSource !== 'auto' ? `&source=${encodeURIComponent(reqSource)}` : '';
      const res = await fetch(`${API_BASE}/api/commodity/ohlcv/${encodeURIComponent(reqSymbol)}?interval=${encodeURIComponent(reqTf)}&bars=160${srcQ}`, { cache: 'no-store' });
      if (reqId !== _commChartReqId) return;
      const data = await res.json().catch(() => ({}));
      if (reqId !== _commChartReqId) return;
      const nextCandles = res.ok && Array.isArray(data.candles) ? data.candles : [];
      const nextSource = nextCandles.length ? String(data.source || _COMM_YAHOO_SRC) : 'UNAVAILABLE';
      const sourceChanged = Boolean(prevSource && nextCandles.length && prevSource !== nextSource);

      _commChart.candles = nextCandles;
      _commChart.dataSource = nextSource;
      _commChart.panOffset = 0; _commChart.hoverIx = null;

      if (!nextCandles.length) {
        _setCommChartBadge('UNAVAILABLE', 'bear');
      } else if (nextSource === _COMM_BINANCE_SRC && data.ws_stream) {
        // Never show LIVE until WS updates actually arrive.
        _startCommWs(data.ws_stream, reqSymbol, reqTf);
      } else {
        _setCommChartBadge('DELAYED · PROXY', 'warn');
      }

      _drawOhlcvChart(_commChart, _commChartIds, _commDec, 'commodityTab');
      const taSrcMode = nextSource === _COMM_BINANCE_SRC ? 'binance' : (nextSource === _COMM_YAHOO_SRC ? 'yfinance' : 'auto');
      void _loadTaIntelStrip('COMMODITY', reqSymbol, reqTf, 'commTaIntelStrip', _commDec, { source: taSrcMode });
      if (sourceChanged && !skipTerminalReload && typeof window.loadCommodityTerminal === 'function') {
        void window.loadCommodityTerminal(false, { source: taSrcMode, skipChartReload: true });
      }
    } catch (_) {
      if (reqId !== _commChartReqId) return;
      _commChart.candles = [];
      _commChart.dataSource = 'UNAVAILABLE';
      _setCommChartBadge('OFFLINE', 'bear');
      _drawOhlcvChart(_commChart, _commChartIds, _commDec, 'commodityTab');
    }
  };

  window.loadCommodityTerminal = async function (forceRefresh = false, opts = {}) {
    const spreadEl = document.getElementById('commSpreadStrip');
    const gridEl = document.getElementById('commodityGrid');
    const mtfEl = document.getElementById('commodityMtfGrid');
    const riskEl = document.getElementById('commodityRiskBody');
    const srcBadge = document.getElementById('commSourceBadge');
    const sessBadge = document.getElementById('commSessionBadge');
    const mtfBadge = document.getElementById('commMtfSummaryBadge');
    if (!gridEl) return;

    const reqSource = String((opts && opts.source) || 'auto').trim().toLowerCase();
    const skipChartReload = Boolean(opts && opts.skipChartReload);
    if (!skipChartReload && typeof window.loadCommodityChart === 'function') {
      void window.loadCommodityChart(undefined, undefined, { source: reqSource, skipTerminalReload: true });
    }
    const params = [];
    if (forceRefresh) params.push('force_refresh=true');
    if (reqSource && reqSource !== 'auto') params.push(`source=${encodeURIComponent(reqSource)}`);
    const q = params.length ? `?${params.join('&')}` : '';
    const _fetchWithTimeout = async (url, timeoutMs = 15000) => {
      const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
      try {
        const r = await fetch(url, { cache: 'no-store', signal: ctrl ? ctrl.signal : undefined });
        const data = await r.json().catch(() => ({}));
        return { ok: r.ok, status: r.status, data };
      } catch (e) {
        const msg = e && e.name === 'AbortError' ? `Request timed out (${Math.round(timeoutMs / 1000)}s)` : (e && e.message) || 'Network error';
        return { ok: false, status: 0, data: { error: msg } };
      } finally {
        if (timer) clearTimeout(timer);
      }
    };

    const renderOverview = (ov) => {
      const sessEarly = (ov.data && ov.data.session) || null;
      if (sessBadge && sessEarly) {
        sessBadge.textContent = sessEarly.label || sessEarly.status || 'MCX HOURS REF';
        sessBadge.className = `ob-badge ${sessEarly.is_open ? 'bull' : ''}`;
      }

      if (!ov.ok || ov.data.status !== 'live') {
        if (srcBadge) { srcBadge.textContent = 'UNAVAILABLE · PROXY OFFLINE'; srcBadge.className = 'ob-badge bear'; }
        if (spreadEl) spreadEl.innerHTML = `<div class="ob-card"><div class="ob-empty">${esc(ov.data.error || 'Commodity proxy feed unavailable.')}</div></div>`;
        gridEl.innerHTML = `<div class="ob-empty">${esc(ov.data.error || 'No live COMEX/NYMEX proxy bars returned.')}</div>`;
        if (riskEl) riskEl.innerHTML = '<div class="ob-empty">Historical VaR/CVaR unavailable without OHLCV.</div>';
        return;
      }
      const d = ov.data;
      const sess = d.session || {};
      const ovSrc = String(d.data_source || '');
      if (srcBadge) {
        if (ovSrc === _COMM_BINANCE_SRC) {
          srcBadge.textContent = _commChart.wsLive ? 'LIVE · PROXY (Binance)' : 'CONNECTING · PROXY (Binance)';
          srcBadge.className = `ob-badge ${_commChart.wsLive ? 'bull' : 'muted'}`;
        } else {
          srcBadge.textContent = 'DELAYED · PROXY';
          srcBadge.className = 'ob-badge warn';
        }
      }
      if (sessBadge) {
        sessBadge.textContent = sess.label || sess.status || 'MCX HOURS REF';
        sessBadge.className = `ob-badge ${sess.is_open ? 'bull' : ''}`;
      }
      const sp = d.spreads || {};
      if (spreadEl) {
        const tiles = [
          ['GOLD / SILVER RATIO', sp.gold_silver_ratio != null ? `${fmt(sp.gold_silver_ratio, 2)}x` : '—', 'GC=F ÷ SI=F'],
          ['BRENT – WTI SPREAD', sp.brent_wti_spread_usd != null ? `$${fmt(sp.brent_wti_spread_usd, 2)}` : '—', 'BZ=F − CL=F'],
          ['USD / INR PARITY', d.fx_usd_inr != null ? `₹${fmt(d.fx_usd_inr, 2)}` : '—', esc(d.fx_source || 'unavailable')],
          ['DXY REGIME', sp.dxy_last != null ? `${fmt(sp.dxy_last, 2)} (${sp.dxy_change_pct >= 0 ? '+' : ''}${fmt(sp.dxy_change_pct, 2)}%)` : '—', esc(sp.dxy_regime || 'UNAVAILABLE')],
        ];
        spreadEl.innerHTML = tiles.map(([lbl, val, sub]) => `
          <div class="ob-card" style="padding:.65rem .8rem;">
            <div style="font-size:.66rem;font-weight:700;letter-spacing:.04em;color:var(--text-2);">${lbl}</div>
            <div class="ob-num" style="font-size:1.02rem;font-weight:800;margin:.2rem 0;">${val}</div>
            <div style="font-size:.68rem;color:var(--text-2);">${sub}</div>
          </div>`).join('');
      }

      const items = Array.isArray(d.commodities) ? d.commodities : [];
      gridEl.innerHTML = items.map((c) => {
        const dec = _commDec(c.symbol, c.price_usd);
        const chg = Number(c.change_24h_pct || 0);
        const chgCls = c.change_24h_pct == null ? '' : (chg >= 0 ? 'ob-bull' : 'ob-bear');
        const dq = c.data_quality || {};
        const dqStatus = String(dq.freshness_status || 'UNKNOWN').toUpperCase();
        const dqCls = dqStatus === 'LIVE' ? 'bull' : (dqStatus === 'DELAYED' ? 'warn' : 'bear');
        const trendCls = c.trend === 'BULLISH' ? 'ob-bull' : (c.trend === 'BEARISH' ? 'ob-bear' : '');
        return `
          <article role="button" tabindex="0" title="Load ${esc(c.symbol)} chart" data-comm-symbol="${esc(c.symbol)}" style="background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:8px;padding:.75rem;cursor:pointer;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:.4rem;margin-bottom:.35rem;">
              <div>
                <strong style="font-size:.88rem;">${esc(c.symbol)}</strong>
                <span style="font-size:.66rem;color:var(--text-2);margin-left:.3rem;">${esc(c.data_source === _COMM_BINANCE_SRC && c.binance_symbol ? c.binance_symbol : c.yahoo_ticker)}</span>
              </div>
              <span class="ob-badge ${dqCls}" style="font-size:.62rem;">${esc(dqStatus)}</span>
            </div>
            <div class="ob-num" style="font-size:1.05rem;font-weight:800;">$${fmt(c.price_usd, dec)} <small style="font-size:.66rem;font-weight:500;color:var(--text-2);">${esc(c.usd_unit)}</small></div>
            <div class="ob-num" style="font-size:.74rem;color:var(--text-2);margin:.15rem 0 .35rem;">Est. MCX: <strong style="color:var(--text-1);">${c.mcx_parity_inr != null ? '₹' + fmt(c.mcx_parity_inr, 2) : '—'}</strong> ${esc(c.mcx_unit)}</div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:.2rem .45rem;font-size:.69rem;color:var(--text-2);" class="ob-num">
              <span>24h: <strong class="${chgCls}">${c.change_24h_pct != null ? (chg >= 0 ? '+' : '') + fmt(chg, 2) + '%' : '—'}</strong></span>
              <span>Trend: <strong class="${trendCls}">${esc(c.trend || 'UNKNOWN')}</strong></span>
              <span>RSI 14: <strong>${c.rsi14 != null ? fmt(c.rsi14, 1) : '—'}</strong></span>
              <span>ATR%: <strong>${c.atr_pct != null ? fmt(c.atr_pct, 2) + '%' : '—'}</strong></span>
            </div>
            <div style="font-size:.64rem;color:var(--text-2);margin-top:.38rem;border-top:1px solid var(--border-subtle);padding-top:.28rem;">Ref: ${esc(c.mcx_ref_contract || '—')} · ${esc(c.parity_mode || '')}</div>
          </article>`;
      }).join('') || '<div class="ob-empty">No commodities returned.</div>';
      gridEl.querySelectorAll('[data-comm-symbol]').forEach((card) => {
        const sym = card.dataset.commSymbol;
        card.addEventListener('click', () => {
          if (window.loadCommodityChart) window.loadCommodityChart(sym);
        });
        card.addEventListener('keydown', (event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            if (window.loadCommodityChart) window.loadCommodityChart(sym);
          }
        });
      });

      if (riskEl) {
        const rRows = items.map((c) => {
          const v = c.var_cvar_95;
          const corr = c.dxy_corr_60d;
          const corrCls = corr == null ? '' : (corr <= -0.35 ? 'ob-bear' : (corr >= 0.35 ? 'ob-bull' : ''));
          return `<tr>
            <td><strong>${esc(c.symbol)}</strong> <small style="color:var(--text-2);">${esc(c.yahoo_ticker)}</small></td>
            <td class="r ob-num">${v ? fmt(v.var_pct, 3) + '%' : '—'}</td>
            <td class="r ob-num">${v ? fmt(v.cvar_pct, 3) + '%' : '—'}</td>
            <td class="r ob-num">${v ? v.observations : '—'}</td>
            <td class="r ob-num ${corrCls}">${corr != null ? (corr >= 0 ? '+' : '') + fmt(corr, 3) : '—'}</td>
          </tr>`;
        }).join('');
        riskEl.innerHTML = rRows
          ? `<table class="ob-table"><thead><tr><th>Commodity</th><th class="r">VaR 95% (1D)</th><th class="r">CVaR 95% (1D)</th><th class="r">Obs</th><th class="r">60d Corr vs DXY</th></tr></thead><tbody>${rRows}</tbody></table>`
          : '<div class="ob-empty">No historical risk observations available.</div>';
      }
    };

    const renderMtf = (mtf) => {
      if (!mtfEl) return;
      if (!mtf.ok) {
        if (mtfBadge) { mtfBadge.textContent = 'UNAVAILABLE'; mtfBadge.className = 'ob-badge bear'; }
        mtfEl.innerHTML = `<div class="ob-empty">${esc(mtf.data.error || `HTTP ${mtf.status}`)}</div>`;
        return;
      }
      const s = mtf.data.summary || {};
      if (mtfBadge) {
        mtfBadge.textContent = `${s.scanned || 0} scanned · ${s.approved_paper || 0} APPROVED · ${s.no_trade || 0} NO_TRADE`;
        mtfBadge.className = `ob-badge ${(s.approved_paper || 0) > 0 ? 'bull' : ''}`;
      }
      const rows = Array.isArray(mtf.data.setups) ? mtf.data.setups : [];
      mtfEl.innerHTML = rows.map((x) => {
        const cl = x.checklist || {};
        const ok = x.decision === 'APPROVED_PAPER';
        const htf = x.htf || {};
        const ltf = x.ltf_15m || {};
        const act = ltf.active_setup;
        const dq = x.data_quality || {};
        const dec = _commDec(x.symbol, x.ltp_usd);
        const entrySl = act ? `$${fmt(act.z_level, dec)} / SL $${fmt(act.invalidation, dec)}` : '— (NO SETUP)';
        const exitRr = act ? `$${fmt(act.primary_target, dec)} (${fmt(act.risk_reward, 2)}x)` : 'WAIT / NO_TRADE';
        const zoneTxt = act ? `$${fmt(act.ob_low, dec)}–$${fmt(act.ob_high, dec)}` : 'NO SETUP';
        const trigTxt = ltf.last_structure_event ? `${ltf.last_structure_event.type} · ${ltf.last_structure_event.direction}` : 'NONE';
        const blockers = (cl.blocking_reasons || []).slice(0, 3);
        const warns = (cl.warnings || []).slice(0, 2);
        const notes = blockers.length ? blockers : warns;
        return `
          <article style="background:var(--surface-2);border:1px solid var(--border-subtle);border-left:3px solid ${ok ? 'var(--bull)' : 'var(--bear)'};border-radius:8px;padding:.75rem;min-width:0;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:.4rem;margin-bottom:.4rem;">
              <span style="font-weight:700;font-size:.88rem;">${esc(x.symbol)} <small class="ob-num" style="color:var(--text-2);font-weight:500;">${x.ltp_usd != null ? '$' + fmt(x.ltp_usd, dec) : '—'}</small></span>
              <span class="ob-badge ${ok ? 'bull' : 'bear'}" style="font-size:.63rem;">${ok ? 'APPROVED (PAPER)' : 'NO_TRADE'} · ${fmt(cl.score_pct || 0, 1)}%</span>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:.28rem .5rem;font-size:.7rem;color:var(--text-2);" class="ob-num">
              <div>Entry (Z) / SL<strong style="display:block;color:var(--text-1);">${esc(entrySl)}</strong></div>
              <div>Target (Exit) / R:R<strong style="display:block;color:var(--text-1);">${esc(exitRr)}</strong></div>
              <div>1D / 4H HTF<strong style="display:block;color:var(--text-1);">${esc(htf.htf_trend || 'UNKNOWN')} (${esc((htf['1d'] || {}).bias || '?')}/${esc((htf['4h'] || {}).bias || '?')})</strong></div>
              <div>15m Structure<strong style="display:block;color:var(--text-1);">${esc(trigTxt)} · ${ltf.volume_ratio != null ? fmt(ltf.volume_ratio, 2) + 'x' : '—'}</strong></div>
              <div>OB Zone<strong style="display:block;color:var(--text-1);">${esc(zoneTxt)}</strong></div>
              <div>Data Quality<strong style="display:block;color:var(--text-1);">${dq.quality_pct != null ? dq.quality_pct + '%' : '—'} (${esc(dq.freshness_status || 'UNKNOWN')})</strong></div>
            </div>
            ${notes.length ? `<details style="margin-top:.38rem;"><summary style="cursor:pointer;font-size:.68rem;color:var(--text-2);">${blockers.length ? blockers.length + ' blocking gate(s)' : warns.length + ' warning(s)'}</summary><ul style="margin:.35rem 0 0;padding-left:1rem;font-size:.68rem;color:var(--text-2);">${notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul></details>` : ''}
          </article>`;
      }).join('') || '<div class="ob-empty">No MTF setup results returned.</div>';
    };

    const ovReq = _fetchWithTimeout(`${API_BASE}/api/commodity/overview${q}`, 15000).then((res) => { renderOverview(res); return res; });
    const mtfReq = _fetchWithTimeout(`${API_BASE}/api/commodity/mtf-setups${q}`, 20000).then((res) => { renderMtf(res); return res; });
    await Promise.allSettled([ovReq, mtfReq]);
  };

  document.addEventListener('DOMContentLoaded', () => {
    const sel = document.getElementById('fnoUnderlyingSelect');
    if (sel) sel.addEventListener('change', () => window.loadFnoOptionChain(sel.value));
    const btn = document.getElementById('fnoRefreshBtn');
    if (btn) btn.addEventListener('click', () => window.loadFnoOptionChain());
    const fxSel = document.getElementById('fxChartSymbolSelect');
    if (fxSel) fxSel.addEventListener('change', () => window.loadFxChart(fxSel.value));
    const fxReset = document.getElementById('fxChartResetBtn');
    if (fxReset) fxReset.addEventListener('click', () => { _fxChart.visBars = 90; _fxChart.panOffset = 0; _fxChart.yScale = 1; _fxChart.yOffset = 0; _drawFxChart(); });
    document.querySelectorAll('#fxChartTfBtns [data-fx-tf]').forEach((b) => {
      b.addEventListener('click', () => window.loadFxChart(undefined, b.getAttribute('data-fx-tf')));
    });
    const commSel = document.getElementById('commChartSymbolSelect');
    if (commSel) commSel.addEventListener('change', () => window.loadCommodityChart(commSel.value));
    const commReset = document.getElementById('commChartResetBtn');
    if (commReset) commReset.addEventListener('click', () => { _commChart.visBars = 90; _commChart.panOffset = 0; _commChart.yScale = 1; _commChart.yOffset = 0; _drawOhlcvChart(_commChart, _commChartIds); });
    document.querySelectorAll('#commChartTfBtns [data-comm-tf]').forEach((b) => {
      b.addEventListener('click', () => window.loadCommodityChart(undefined, b.getAttribute('data-comm-tf')));
    });
    const bindOvBtns = (sel, attr, st, drawFn) => {
      document.querySelectorAll(sel).forEach((b) => {
        b.addEventListener('click', () => {
          const k = b.getAttribute(attr);
          if (k === 'rsi') {
            st.oscMode = st.oscMode === 'rsi' ? 'none' : 'rsi';
            b.classList.toggle('active', st.oscMode === 'rsi');
            const host = b.parentElement;
            if (host) {
              const macdBtn = host.querySelector('[data-ce-ov="macd"]');
              if (macdBtn) macdBtn.classList.toggle('active', st.oscMode === 'macd');
            }
          } else {
            st.overlays[k] = !st.overlays[k];
            b.classList.toggle('active', Boolean(st.overlays[k]));
          }
          drawFn();
        });
      });
    };
    bindOvBtns('#fxChartOvBtns [data-fx-ov]', 'data-fx-ov', _fxChart, _drawFxChart);
    bindOvBtns('#commChartOvBtns [data-comm-ov]', 'data-comm-ov', _commChart, () => _drawOhlcvChart(_commChart, _commChartIds));
    document.querySelectorAll('#btLabPresets [data-bt-preset]').forEach((b) => {
      b.addEventListener('click', () => {
        const parts = String(b.getAttribute('data-bt-preset') || '').split('|');
        if (parts.length !== 3) return;
        const m = document.getElementById('btLabMarket');
        const s = document.getElementById('btLabSymbol');
        const t = document.getElementById('btLabTf');
        if (m) m.value = parts[0];
        if (s) s.value = parts[1];
        if (t) t.value = parts[2];
        void window.runBacktestLab();
      });
    });
    _startFxLivePoller();
  });

  // ── Institutional Walk-Forward Backtest Lab (#backtestTab) ──────────────
  let _btLabData = null;
  let _btLabSavedAll = null;

  function _drawBtEquityCurve(canvasId, eq, dd, label, maxDd) {
    const cv = document.getElementById(canvasId);
    if (!cv) return;
    const dpr = window.devicePixelRatio || 1;
    const cssW = Math.max(260, Math.floor(cv.clientWidth || cv.width || 560));
    const cssH = 220;
    cv.width = Math.round(cssW * dpr);
    cv.height = Math.round(cssH * dpr);
    const ctx = cv.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    if (!Array.isArray(eq) || eq.length < 2) {
      ctx.fillStyle = isLight ? '#475569' : '#94a3b8';
      ctx.font = '12px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillText('No R equity curve (insufficient trades or not yet run)', 16, cssH / 2);
      return;
    }
    const minV = Math.min(0, ...eq, ...(dd || []).map((x) => -x));
    const maxV = Math.max(1, ...eq);
    const padL = 44, padR = 14, padT = 24, padB = 18;
    const plotW = cssW - padL - padR, plotH = cssH - padT - padB;
    const xAt = (i) => padL + (i / (eq.length - 1)) * plotW;
    const yAt = (v) => padT + ((maxV - v) / Math.max(0.5, maxV - minV)) * plotH;

    // Grid & zero line
    ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.14)' : 'rgba(148,163,184,0.2)';
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 3]);
    ctx.beginPath(); ctx.moveTo(padL, yAt(0)); ctx.lineTo(cssW - padR, yAt(0)); ctx.stroke();
    ctx.setLineDash([]);

    ctx.fillStyle = isLight ? '#64748b' : '#94a3b8';
    ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textAlign = 'right';
    [maxV, 0, minV].forEach((val) => ctx.fillText(`${val >= 0 ? '+' : ''}${val.toFixed(1)}R`, padL - 6, yAt(val) + 3));

    // Drawdown histogram
    ctx.fillStyle = 'rgba(239,68,68,0.24)';
    const bw = Math.max(2, plotW / eq.length);
    (dd || []).forEach((d, i) => {
      const y0 = yAt(0), y1 = yAt(-d);
      ctx.fillRect(xAt(i) - bw * 0.4, Math.min(y0, y1), bw * 0.8, Math.abs(y1 - y0));
    });

    // Equity line
    const endR = eq[eq.length - 1];
    ctx.strokeStyle = endR >= 0 ? '#16a34a' : '#ef4444';
    ctx.lineWidth = 2;
    ctx.beginPath();
    eq.forEach((v, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(v)) : ctx.lineTo(xAt(i), yAt(v))));
    ctx.stroke();

    ctx.textAlign = 'left';
    ctx.fillStyle = isLight ? '#0f172a' : '#e2e8f0';
    ctx.font = 'bold 11px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillText(`${label} · Total ${endR >= 0 ? '+' : ''}${endR.toFixed(2)}R · MaxDD ${fmt(maxDd, 2)}R`, padL, 14);
  }

  function _renderBtTable(results) {
    const tbl = document.getElementById('btLabCompareTable');
    if (!tbl) return;
    const entries = Object.entries(results || {});
    if (!entries.length) {
      tbl.innerHTML = '<div class="ob-empty">No strategy metrics returned.</div>';
      return;
    }
    const rows = entries.map(([name, s]) => {
      const exp = Number(s.expectancy_r || 0);
      const oos = s.splits && s.splits.oos;
      const oosTxt = oos ? `${oos.expectancy_r >= 0 ? '+' : ''}${oos.expectancy_r}R (${oos.trades})` : 'N/A';
      const statusPill = s.status === 'OK' ? '' : ' <span class="ob-badge muted" style="font-size:.58rem;">LOW N</span>';
      return `<tr style="border-bottom:1px solid var(--border-subtle);cursor:pointer;" data-bt-variant="${esc(name)}">
        <td style="padding:5px 4px;font-weight:600;">${esc(name)}${statusPill}</td>
        <td style="padding:5px 4px;text-align:right;">${s.trades}</td>
        <td style="padding:5px 4px;text-align:right;">${s.win_rate_pct}%</td>
        <td style="padding:5px 4px;text-align:right;color:${exp >= 0 ? 'var(--bull,#16a34a)' : 'var(--bear,#ef4444)'};font-weight:700;">${exp >= 0 ? '+' : ''}${exp.toFixed(3)}R</td>
        <td style="padding:5px 4px;text-align:right;">${s.total_r >= 0 ? '+' : ''}${Number(s.total_r || 0).toFixed(2)}R</td>
        <td style="padding:5px 4px;text-align:right;">${s.profit_factor ?? '—'}</td>
        <td style="padding:5px 4px;text-align:right;">${s.max_dd_r}R</td>
        <td style="padding:5px 4px;text-align:right;">${s.sharpe ?? '—'}</td>
        <td style="padding:5px 4px;text-align:right;">${s.dsr ?? '—'}</td>
        <td style="padding:5px 4px;text-align:right;">${esc(oosTxt)}</td>
      </tr>`;
    }).join('');
    tbl.innerHTML = `<table style="width:100%;border-collapse:collapse;">
      <thead><tr style="border-bottom:1px solid var(--border-strong);color:var(--text-2);font-size:.66rem;">
        <th style="text-align:left;padding:4px;">Variant</th><th style="text-align:right;padding:4px;">N</th>
        <th style="text-align:right;padding:4px;">WR%</th><th style="text-align:right;padding:4px;">ExpR</th>
        <th style="text-align:right;padding:4px;">TotalR</th><th style="text-align:right;padding:4px;">PF</th>
        <th style="text-align:right;padding:4px;">DD</th><th style="text-align:right;padding:4px;">Sharpe</th>
        <th style="text-align:right;padding:4px;">DSR</th><th style="text-align:right;padding:4px;">OOS</th>
      </tr></thead><tbody>${rows}</tbody></table>`;
    tbl.querySelectorAll('[data-bt-variant]').forEach((row) => {
      row.addEventListener('click', () => {
        const sel = document.getElementById('btLabVariantSel');
        if (sel) sel.value = row.dataset.btVariant;
        window.renderBacktestLabDetails();
      });
    });
  }

  window.renderBacktestLabDetails = function () {
    if (!_btLabData || !_btLabData.results) return;
    const sel = document.getElementById('btLabVariantSel');
    const varKey = (sel && _btLabData.results[sel.value]) ? sel.value : Object.keys(_btLabData.results)[0];
    if (sel && sel.value !== varKey) sel.value = varKey;
    const s = _btLabData.results[varKey];
    if (!s) return;
    _drawBtEquityCurve('btLabEquityCanvas', s.equity_curve, s.dd_curve, varKey, s.max_dd_r);

    const chips = document.getElementById('btLabDetailChips');
    if (chips) {
      chips.innerHTML = [
        `Hold: ${s.avg_hold_bars ?? '—'}b`,
        `Gross: ${s.gross_total_r != null ? (s.gross_total_r >= 0 ? '+' : '') + s.gross_total_r + 'R' : '—'}`,
        `Cost: ${s.total_cost_r != null ? '-' + Math.abs(s.total_cost_r).toFixed(2) + 'R' : '—'}`,
        `Sortino: ${s.sortino ?? '—'}`,
        `Calmar: ${s.calmar ?? '—'}`,
        `n_trials: ${s.n_trials ?? _btLabData.n_trials ?? '—'}`,
        `Skew/Kurt: ${s.skewness ?? '—'}/${s.kurtosis ?? '—'}`,
        `MaxW/L: ${s.max_consec_wins ?? 0}/${s.max_consec_losses ?? 0}`,
        `Overfit: ${s.overfit_risk || '—'}`,
      ].map((t) => `<span class="ob-badge muted">${esc(t)}</span>`).join('');
    }

    const regBox = document.getElementById('btLabRegimeExit');
    if (regBox) {
      const regRows = Object.entries(s.by_regime || {}).map(([k, v]) => `<div>${esc(k)}: <strong>${v.trades}</strong> trades · ExpR <strong style="color:${v.expectancy_r >= 0 ? 'var(--bull,#16a34a)' : 'var(--bear,#ef4444)'};">${v.expectancy_r >= 0 ? '+' : ''}${v.expectancy_r}R</strong> · SL ${v.sl_hit_pct ?? 0}%</div>`).join('') || '<div>No regime buckets.</div>';
      const exRows = Object.entries(s.exit_dist || {}).map(([k, v]) => `<span class="ob-badge muted">${esc(k)}: ${v}</span>`).join(' ') || '—';
      const maeTxt = `MAE ${s.avg_mae_r ?? 0}R · MFE ${s.avg_mfe_r ?? 0}R · SL→TP1: ${s.stopped_then_tp_count ?? 0}/${s.stopped_invalidated_count ?? 0}`;
      const sp = s.splits || {};
      const splitTxt = sp.status ? `Splits (${esc(sp.status)}, purged=${sp.purged_trades_count ?? 0}): IS=${sp.is ? sp.is.trades : 0} · Val=${sp.val ? sp.val.trades : 0} · OOS=${sp.oos ? sp.oos.trades : 0}` : '';
      regBox.innerHTML = `<div style="display:grid;gap:4px;margin-bottom:8px;">${regRows}</div><div style="font-size:.69rem;margin-bottom:6px;color:var(--text-1);">${esc(maeTxt)}</div><div style="font-size:.68rem;margin-bottom:6px;color:var(--text-2);">${splitTxt}</div><div style="display:flex;flex-wrap:wrap;gap:4px;">${exRows}</div>`;
    }

    const mGrid = document.getElementById('btLabMonthlyGrid');
    if (mGrid) {
      const entries = Object.entries(s.monthly_returns || {});
      if (!entries.length) {
        mGrid.textContent = '';
      } else {
        mGrid.innerHTML = `<div style="margin-bottom:4px;color:var(--text-1);font-weight:600;">Monthly Net R</div><div style="display:flex;flex-wrap:wrap;gap:4px;">${entries.map(([m, v]) => `<span class="ob-badge muted" style="color:${Number(v) >= 0 ? 'var(--bull,#16a34a)' : 'var(--bear,#ef4444)'};">${esc(m)}: ${Number(v) >= 0 ? '+' : ''}${Number(v).toFixed(2)}R</span>`).join('')}</div>`;
      }
    }

    const logBox = document.getElementById('btLabTradeLog');
    const trades = (_btLabData.recent_trades_by_variant && _btLabData.recent_trades_by_variant[varKey]) || null;
    if (logBox) {
      if (!trades || !trades.length) {
        logBox.textContent = _btLabData.recent_trades_by_variant ? 'No trades generated for this variant.' : 'Saved aggregate benchmark does not store per-trade logs; run an on-demand symbol backtest above.';
      } else {
        logBox.innerHTML = `<table style="width:100%;border-collapse:collapse;"><thead><tr style="border-bottom:1px solid var(--border-subtle);color:var(--text-2);"><th style="text-align:left;padding:3px;">Date</th><th style="text-align:left;padding:3px;">Dir</th><th style="text-align:left;padding:3px;">Exit</th><th style="text-align:right;padding:3px;">Gross R</th><th style="text-align:right;padding:3px;">Cost R</th><th style="text-align:right;padding:3px;">Net R</th></tr></thead><tbody>${trades.slice().reverse().map((t) => `<tr style="border-bottom:1px solid var(--border-subtle);"><td style="padding:3px;">${esc(String(t.decision_ts || '').slice(0, 16).replace('T', ' '))}</td><td style="padding:3px;">${esc(t.direction)}</td><td style="padding:3px;">${esc(t.exit_reason)}</td><td style="padding:3px;text-align:right;">${t.gross_r != null ? (Number(t.gross_r) >= 0 ? '+' : '') + Number(t.gross_r).toFixed(2) + 'R' : '—'}</td><td style="padding:3px;text-align:right;color:var(--warn,#f59e0b);">${t.cost_r != null ? '-' + Math.abs(Number(t.cost_r)).toFixed(2) + 'R' : '—'}</td><td style="padding:3px;text-align:right;color:${t.net_r >= 0 ? 'var(--bull,#16a34a)' : 'var(--bear,#ef4444)'};font-weight:700;">${t.net_r >= 0 ? '+' : ''}${Number(t.net_r).toFixed(3)}R</td></tr>`).join('')}</tbody></table>`;
      }
    }
  };

  window.renderBacktestLabSavedMarket = function (mktKey) {
    if (!_btLabSavedAll || !_btLabSavedAll.markets || !_btLabSavedAll.markets[mktKey]) return;
    const block = _btLabSavedAll.markets[mktKey];
    _btLabData = { results: block.results || {}, recent_trades_by_variant: null };
    const strip = document.getElementById('btLabStatusStrip');
    if (strip) strip.innerHTML = `<strong>SAVED LEGACY BENCHMARK</strong> (${esc(_btLabSavedAll.legacy_exec_model || 'close_flat_bps')}) · ${esc(mktKey)} · Symbols: ${esc((block.symbols || []).join(', '))} · Cost: ${block.cost_pct_rt}% RT · Storage: ${esc(_btLabSavedAll.storage || 'db')} · News cov: ${_btLabSavedAll.news_coverage_pct || 0}%`;
    _renderBtTable(_btLabData.results);
    window.renderBacktestLabDetails();
  };

  window.loadBacktestLabSaved = async function () {
    const strip = document.getElementById('btLabStatusStrip');
    const sel = document.getElementById('btLabSavedMktSel');
    if (strip) strip.textContent = 'Loading persisted multi-market benchmark...';
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/backtest-results`, { cache: 'no-store' });
      const data = await res.json();
      if (data.status !== 'OK' || !data.markets || !Object.keys(data.markets).length) {
        if (strip) {
          const st = String(data.status || 'DATA_UNAVAILABLE');
          strip.textContent = st === 'DATA_UNAVAILABLE'
            ? 'Saved benchmark: DATA_UNAVAILABLE (no persisted benchmark JSON yet). Click Run Backtest above to generate & persist a verified run.'
            : `Saved benchmark: ${st}. Click Run Backtest for any symbol above.`;
        }
        return;
      }
      _btLabSavedAll = data;
      if (sel) sel.style.display = 'inline-block';
      const firstKey = (sel && data.markets[sel.value]) ? sel.value : Object.keys(data.markets)[0];
      if (sel) sel.value = firstKey;
      window.renderBacktestLabSavedMarket(firstKey);
    } catch (err) {
      if (strip) strip.textContent = `Saved benchmark error: ${err.message}`;
    }
  };

  window.runBacktestLab = async function () {
    const btn = document.getElementById('btLabRunBtn');
    const strip = document.getElementById('btLabStatusStrip');
    const selSaved = document.getElementById('btLabSavedMktSel');
    const costRaw = document.getElementById('btLabCostBps')?.value;
    const payload = {
      market: document.getElementById('btLabMarket')?.value || 'CRYPTO',
      symbol: (document.getElementById('btLabSymbol')?.value || 'BTCUSDT').trim(),
      timeframe: document.getElementById('btLabTf')?.value || '1h',
      execution_scenario: document.getElementById('btLabScenario')?.value || 'BASE',
      entry_timing: 'next_open',
      bars: Number(document.getElementById('btLabBars')?.value || 800),
      max_hold: Number(document.getElementById('btLabMaxHold')?.value || 24),
      capital_inr: Number(document.getElementById('btLabCapital')?.value || 100000),
      risk_per_trade_pct: Number(document.getElementById('btLabRiskPct')?.value || 0.75),
      variant: 'ALL',
      cost_bps_rt: costRaw !== '' && costRaw != null ? Number(costRaw) : null,
      persist: true,
    };
    if (btn) { btn.disabled = true; btn.textContent = 'Running...'; }
    if (selSaved) selSaved.style.display = 'none';
    if (strip) strip.textContent = `Fetching real OHLCV & simulating ${payload.symbol} (${payload.timeframe}, ${payload.execution_scenario}, ${payload.bars} bars)...`;
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/backtest/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || (data.status !== 'OK' && data.status !== 'POOR_DATA_QUALITY')) {
        const msg = (data.detail && data.detail.message) || data.message || `HTTP ${res.status}`;
        const st = (data.detail && data.detail.status) || data.status || 'ERROR';
        if (strip) strip.innerHTML = `<strong style="color:var(--bear,#ef4444);">${esc(st)}</strong> · ${esc(msg)}`;
        return;
      }
      _btLabData = data;
      const dq = data.data_quality || {};
      const cp = data.cost_provenance || {};
      const tfTag = data.requested_timeframe !== data.effective_timeframe
        ? `Req ${esc(data.requested_timeframe)} → Eff ${esc(data.effective_timeframe)}`
        : `TF ${esc(data.effective_timeframe)}${data.aggregation_applied ? ' (verified 1h→4h agg)' : ''}`;
      if (strip) strip.innerHTML = `<strong>${esc(data.symbol)}</strong> · ${tfTag} · ${esc(data.execution_scenario)} · ${data.bars_loaded} bars (${esc(String(data.date_start).slice(0, 10))} → ${esc(String(data.date_end).slice(0, 10))}) · Src: ${esc(data.source)} · Cost: ${data.cost_bps_rt} bps (${esc(cp.cost_source || 'EST')}) · DQ: ${dq.quality_pct ?? '—'}% (${esc(dq.data_quality_tag || 'OK')}) · n_trials=${data.n_trials} (${esc(data.trial_source)}) · Hash: ${esc(data.data_hash || '—')} · ${data.persisted ? 'Saved' : 'Not saved'}`;
      _renderBtTable(data.results);
      window.renderBacktestLabDetails();
      void window.loadBacktestHistory();
    } catch (err) {
      if (strip) strip.textContent = `Backtest failed: ${err.message}`;
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '▶ Run Backtest'; }
    }
  };

  window.runPortfolioBacktestLab = async function () {
    const btn = document.getElementById('btPortRunBtn');
    const host = document.getElementById('btPortHost');
    if (!host) return;
    if (btn) { btn.disabled = true; btn.textContent = 'Running...'; }
    host.textContent = 'Running shared INR portfolio simulation (max 5 positions, FUSED corr guard)...';
    try {
      const payload = {
        assets: [
          { market: 'CRYPTO', symbol: 'BTCUSDT', timeframe: '1h', sector: 'CRYPTO' },
          { market: 'CRYPTO', symbol: 'ETHUSDT', timeframe: '1h', sector: 'CRYPTO' },
          { market: 'COMMODITY', symbol: 'GOLD', timeframe: '1h', sector: 'METALS' },
          { market: 'NSE_EQUITY', symbol: 'RELIANCE.NS', timeframe: '1d', sector: 'ENERGY' },
        ],
        variant: 'V3_DYNAMIC_SLTP',
        execution_scenario: document.getElementById('btLabScenario')?.value || 'BASE',
        bars: 1000,
        initial_capital_inr: Number(document.getElementById('btLabCapital')?.value || 100000),
        max_positions: 5,
        risk_per_trade_pct: Number(document.getElementById('btLabRiskPct')?.value || 0.75),
        block_on_fused_regime: true,
        persist: true,
      };
      const res = await fetch(`${API_BASE}/api/intelligence/backtest/portfolio`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.status !== 'OK') {
        host.innerHTML = `<span style="color:var(--bear,#ef4444);">${esc((d.detail && d.detail.status) || d.status || 'ERROR')}</span> · ${esc((d.detail && d.detail.message) || d.message || 'Unavailable')}`;
        return;
      }
      const m = d.metrics || {};
      const sk = m.skipped || {};
      const reg = (m.correlation_regime && m.correlation_regime.state) || 'UNAVAILABLE';
      const retCls = Number(m.total_return_pct || 0) >= 0 ? 'var(--bull,#16a34a)' : 'var(--bear,#ef4444)';
      host.innerHTML = `<div style="display:flex;flex-wrap:wrap;gap:6px 12px;margin-bottom:6px;">
        <span>Final Equity: <strong>₹${Number(m.final_equity || 0).toLocaleString('en-IN')}</strong></span>
        <span style="color:${retCls};font-weight:700;">Return: ${Number(m.total_return_pct || 0) >= 0 ? '+' : ''}${m.total_return_pct}%</span>
        <span>Max DD: <strong>${m.max_drawdown_pct}%</strong></span>
        <span>Taken/Cand: <strong>${m.taken_trades}/${m.total_candidates}</strong></span>
        <span>PF: <strong>${m.profit_factor ?? 'N/A'}</strong></span>
        <span>Sharpe: <strong>${m.sharpe}</strong></span>
        <span>Fees/Slip/Fund: <strong>₹${m.total_fees_inr}/₹${m.total_spread_slip_inr}/₹${m.total_funding_inr}</strong></span>
        <span class="ob-badge muted">REGIME: ${esc(reg)}</span>
      </div>
      <div style="font-size:.67rem;color:var(--text-2);">Skipped — MaxPos: ${sk.max_positions || 0} · SectorCap: ${sk.sector_cap || 0} · OpenRisk: ${sk.open_risk_cap || 0} · FusedCorr: ${sk.corr_regime || 0} · MissingFX: ${sk.missing_fx || 0} · CB: ${sk.circuit_breaker || 0} · Run: ${esc(d.run_id || '—')}</div>`;
      void window.loadBacktestHistory();
    } catch (err) {
      host.textContent = `Portfolio simulation error: ${err.message}`;
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '▶ Run 4-Asset Basket'; }
    }
  };

  window.loadBacktestHistory = async function () {
    const host = document.getElementById('btHistHost');
    if (!host) return;
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/backtest/runs?limit=15`, { cache: 'no-store' });
      const d = await res.json().catch(() => ({}));
      const runs = Array.isArray(d.runs) ? d.runs : [];
      if (!runs.length) {
        host.textContent = 'No persisted runs yet. Run a single-symbol or portfolio backtest above.';
        return;
      }
      const rows = runs.map((r) => {
        const hl = r.headline || {};
        return `<tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:4px;"><input type="checkbox" class="bt-hist-chk" data-run-id="${esc(r.run_id)}" /></td>
          <td style="padding:4px;">${esc(String(r.created_at || '').slice(0, 16).replace('T', ' '))}</td>
          <td style="padding:4px;font-weight:600;">${esc(r.symbol)}</td>
          <td style="padding:4px;">${esc(r.market)}</td>
          <td style="padding:4px;">${esc(r.effective_tf || r.requested_tf)}</td>
          <td style="padding:4px;">${esc(r.exec_scenario)}</td>
          <td style="padding:4px;text-align:right;">${r.trade_count ?? 0}</td>
          <td style="padding:4px;text-align:right;">${hl.expectancy_r != null ? (Number(hl.expectancy_r) >= 0 ? '+' : '') + Number(hl.expectancy_r).toFixed(3) + 'R' : '—'}</td>
          <td style="padding:4px;text-align:right;">${hl.dsr ?? '—'}</td>
          <td style="padding:4px;font-size:.65rem;color:var(--text-2);">${esc(r.data_hash || '—')}</td>
        </tr>`;
      }).join('');
      host.innerHTML = `<table style="width:100%;border-collapse:collapse;"><thead><tr style="border-bottom:1px solid var(--border-strong);color:var(--text-2);font-size:.66rem;">
        <th style="padding:4px;"></th><th style="text-align:left;padding:4px;">Time</th><th style="text-align:left;padding:4px;">Symbol</th><th style="text-align:left;padding:4px;">Mkt</th><th style="text-align:left;padding:4px;">TF</th><th style="text-align:left;padding:4px;">Scenario</th><th style="text-align:right;padding:4px;">Trades</th><th style="text-align:right;padding:4px;">ExpR</th><th style="text-align:right;padding:4px;">DSR</th><th style="text-align:left;padding:4px;">Hash</th>
      </tr></thead><tbody>${rows}</tbody></table>`;
    } catch (err) {
      host.textContent = `History error: ${err.message}`;
    }
  };

  window.compareSelectedBacktestRuns = async function () {
    const out = document.getElementById('btHistCompareOut');
    if (!out) return;
    const chks = Array.from(document.querySelectorAll('.bt-hist-chk:checked')).map((el) => el.getAttribute('data-run-id')).filter(Boolean);
    if (chks.length !== 2) {
      out.textContent = 'Select exactly 2 runs above to compare.';
      return;
    }
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/backtest/compare?a=${encodeURIComponent(chks[0])}&b=${encodeURIComponent(chks[1])}`, { cache: 'no-store' });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.status !== 'OK') {
        out.textContent = `Compare unavailable: ${d.detail?.message || d.status || res.status}`;
        return;
      }
      const md = d.metric_delta_b_minus_a || {};
      const diffs = Object.entries(d.config_diff || {}).map(([k, v]) => `${esc(k)}: ${esc(v.a)} → ${esc(v.b)}`).join(' · ') || 'Identical config';
      out.innerHTML = `<div style="padding:8px;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface-2);">
        <strong>Delta (B − A)</strong> · ExpR: <strong>${md.expectancy_r ?? '—'}</strong> · TotalR: <strong>${md.total_r ?? '—'}</strong> · MaxDD: <strong>${md.max_dd_r ?? '—'}</strong> · DSR: <strong>${md.dsr ?? '—'}</strong> · Same Data Hash: <strong>${d.reproducible_pair ? 'YES' : 'NO'}</strong>
        <div style="font-size:.66rem;color:var(--text-2);margin-top:4px;">Config Diff: ${diffs}</div>
      </div>`;
    } catch (err) {
      out.textContent = `Compare failed: ${err.message}`;
    }
  };

  window.loadLearningStatus = async function () {
    const grid = document.getElementById('learningStatusGrid');
    const pill = document.getElementById('mlGateStatusPill');
    if (!grid) return;
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/learning-status`, { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok || !Array.isArray(data.markets)) {
        grid.textContent = 'Learning status unavailable.';
        return;
      }
      const mg = data.ml_gate || {};
      if (pill) {
        pill.textContent = mg.badge || (mg.approved ? 'ML Active' : 'ML Gated');
        pill.style.color = mg.approved ? 'var(--bull,#16a34a)' : 'var(--warn,#f59e0b)';
      }
      const rowsHtml = data.markets.map((m) => {
        const stColor = m.learning_state === 'COLD_START' ? 'var(--warn,#f59e0b)' : 'var(--bull,#16a34a)';
        const wrTxt = m.win_rate_pct != null ? `${Number(m.win_rate_pct).toFixed(1)}%` : '—';
        const pnlTxt = m.avg_pnl_pct != null ? `${m.avg_pnl_pct >= 0 ? '+' : ''}${Number(m.avg_pnl_pct).toFixed(2)}%` : '—';
        return `<tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:5px 8px;font-weight:600;color:var(--text-1);">${esc(m.label)}</td>
          <td style="padding:5px 8px;text-align:right;">${m.paper_forward_trades} / ${m.unlock_min_trades}</td>
          <td style="padding:5px 8px;color:${stColor};">${esc(m.learning_state)}</td>
          <td style="padding:5px 8px;text-align:right;">${wrTxt}</td>
          <td style="padding:5px 8px;text-align:right;">${pnlTxt}</td>
          <td style="padding:5px 8px;text-align:right;">${m.active_alerts} open / ${m.closed_alerts} closed</td>
          <td style="padding:5px 8px;color:var(--bull,#16a34a);">${m.auto_feed_connected ? 'CONNECTED' : 'OFF'}</td>
          <td style="padding:5px 8px;">${esc(m.bar_feed)}</td>
        </tr>`;
      }).join('');
      const ws = data.weights_snapshot || {};
      grid.innerHTML = `<table style="width:100%;border-collapse:collapse;">
        <thead><tr style="border-bottom:1px solid var(--border-subtle);color:var(--text-2);text-align:left;font-size:0.68rem;">
          <th style="padding:4px 8px;">Market Terminal</th>
          <th style="padding:4px 8px;text-align:right;">Trades</th>
          <th style="padding:4px 8px;">State</th>
          <th style="padding:4px 8px;text-align:right;">Win Rate</th>
          <th style="padding:4px 8px;text-align:right;">Avg PnL</th>
          <th style="padding:4px 8px;text-align:right;">Paper Alerts</th>
          <th style="padding:4px 8px;">Auto-Log</th>
          <th style="padding:4px 8px;">Completed Bar Feed</th>
        </tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table>
      <div style="margin-top:6px;font-size:0.67rem;color:var(--text-2);">Paper-only · Weights snapshot: ${esc(ws.learning_state || 'COLD_START')} (${ws.total_trades || 0} saved) · Unlock needs ${data.unlock_min_trades || 30}+ genuine PAPER_FORWARD trades per market. Legacy/missing-confidence rows are quarantined (never mixed into active learning).</div>`;
    } catch (err) {
      grid.textContent = `Learning status error: ${err.message}`;
    }
  };

  window.checkAllPaperAlertsAndRefresh = async function () {
    const btn = document.getElementById('learningCheckAllBtn');
    const _admKey = (typeof sessionStorage !== 'undefined' && (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key'))) || '';
    if (!_admKey && window.PaperDesk && typeof window.PaperDesk.promptAdminKey === 'function') {
      window.PaperDesk.promptAdminKey(() => window.checkAllPaperAlertsAndRefresh());
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = 'Checking...'; }
    try {
      const _hdrs = _admKey ? { 'X-Admin-Key': String(_admKey).trim() } : {};
      const res = await fetch(`${API_BASE}/api/paper-alerts/check-all`, { method: 'POST', headers: _hdrs });
      if ((res.status === 401 || res.status === 403) && window.PaperDesk && typeof window.PaperDesk.promptAdminKey === 'function') {
        window.PaperDesk.promptAdminKey(() => window.checkAllPaperAlertsAndRefresh());
        return;
      }
    } catch (_) { /* status refresh surfaces failure */ }
    finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Check Open Alerts'; }
      void window.loadLearningStatus();
    }
  };

  window.loadBacktestLab = function () {
    if (!_btLabData) void window.loadBacktestLabSaved();
    void window.loadLearningStatus();
    void window.loadBacktestHistory();
  };

  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('btPortRunBtn')?.addEventListener('click', () => { void window.runPortfolioBacktestLab(); });
    document.getElementById('btHistRefreshBtn')?.addEventListener('click', () => { void window.loadBacktestHistory(); });
    document.getElementById('btHistCompareBtn')?.addEventListener('click', () => { void window.compareSelectedBacktestRuns(); });
    document.getElementById('themeToggle')?.addEventListener('click', () => {
      setTimeout(() => {
        if (_btLabData) window.renderBacktestLabDetails();
      }, 60);
    });
  });
})();
