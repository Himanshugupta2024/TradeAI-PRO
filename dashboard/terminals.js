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

      el.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:.5rem;flex-wrap:wrap;margin-bottom:.65rem;padding:.55rem .7rem;background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:8px;">
          <span style="font-size:.76rem;color:var(--text-1);">${esc(ms.macro_cue_summary || 'Macro narrative unavailable.')}</span>
          <span class="ob-badge ${evCls}">RSS EVENT: ${esc(ev.event_risk || 'UNAVAILABLE')}</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:.5rem;margin-bottom:.85rem;">${crossHtml}</div>
        <div class="ob-grid-2">
          <div><strong style="font-size:.74rem;display:block;margin-bottom:.35rem;">Historical VaR / CVaR (95%)</strong>${varHtml}</div>
          <div><strong style="font-size:.74rem;display:block;margin-bottom:.35rem;">Pair Return Correlation (${esc(data.correlation_source || 'unavailable')})</strong>${corrHtml}</div>
        </div>
        <div style="font-size:.68rem;color:var(--text-2);margin-top:.45rem;">Paper-only research view · Source: ${esc(src)} (never fabricated).</div>`;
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

  // ── Commodities Terminal (Paper-Only COMEX/NYMEX Proxies) ─────────────────
  function _commDec(sym, v) {
    if (sym === 'NATURALGAS' || sym === 'COPPER') return 4;
    return Math.abs(Number(v || 0)) < 1 ? 4 : 2;
  }

  window.loadCommodityTerminal = async function (forceRefresh = false) {
    const spreadEl = document.getElementById('commSpreadStrip');
    const gridEl = document.getElementById('commodityGrid');
    const mtfEl = document.getElementById('commodityMtfGrid');
    const riskEl = document.getElementById('commodityRiskBody');
    const srcBadge = document.getElementById('commSourceBadge');
    const sessBadge = document.getElementById('commSessionBadge');
    const mtfBadge = document.getElementById('commMtfSummaryBadge');
    if (!gridEl) return;

    const q = forceRefresh ? '?force_refresh=true' : '';
    const ovReq = fetch(`${API_BASE}/api/commodity/overview${q}`, { cache: 'no-store' })
      .then(async (r) => ({ ok: r.ok, status: r.status, data: await r.json().catch(() => ({})) }))
      .catch((e) => ({ ok: false, status: 0, data: { error: e.message } }));
    const mtfReq = fetch(`${API_BASE}/api/commodity/mtf-setups${q}`, { cache: 'no-store' })
      .then(async (r) => ({ ok: r.ok, status: r.status, data: await r.json().catch(() => ({})) }))
      .catch((e) => ({ ok: false, status: 0, data: { error: e.message } }));

    const [ov, mtf] = await Promise.all([ovReq, mtfReq]);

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
    } else {
      const d = ov.data;
      const sess = d.session || {};
      if (srcBadge) { srcBadge.textContent = `COMEX/NYMEX PROXY · PAPER ONLY`; srcBadge.className = 'ob-badge warn'; }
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
          <article style="background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:8px;padding:.75rem;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:.4rem;margin-bottom:.35rem;">
              <div>
                <strong style="font-size:.88rem;">${esc(c.symbol)}</strong>
                <span style="font-size:.66rem;color:var(--text-2);margin-left:.3rem;">${esc(c.yahoo_ticker)}</span>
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
    }

    if (mtfEl) {
      if (!mtf.ok) {
        if (mtfBadge) { mtfBadge.textContent = 'UNAVAILABLE'; mtfBadge.className = 'ob-badge bear'; }
        mtfEl.innerHTML = `<div class="ob-empty">${esc(mtf.data.error || `HTTP ${mtf.status}`)}</div>`;
      } else {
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
      }
    }
  };

  document.addEventListener('DOMContentLoaded', () => {
    const sel = document.getElementById('fnoUnderlyingSelect');
    if (sel) sel.addEventListener('change', () => window.loadFnoOptionChain(sel.value));
    const btn = document.getElementById('fnoRefreshBtn');
    if (btn) btn.addEventListener('click', () => window.loadFnoOptionChain());
  });
})();
