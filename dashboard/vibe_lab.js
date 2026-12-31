/* TradeAI PRO — Vibe-Trading Research & Risk Lab UI Module (Paper-Only)
 * Inspired by MIT-licensed patterns in HKUDS/Vibe-Trading:
 *   - Trust Layer Run Card (provenance strip across AI Research tabs)
 *   - Forex Pip / Lot / INR-Risk Paper Calculator (JPY 0.01 vs 0.0001 + read-only margin preview)
 *   - Risk X-Ray (Top-5 Drawdown Episodes, Signed Vol Contributions, FUSED Correlation Regime)
 *   - Shadow Account Replay (actual vs disciplined rules delta R + habit leak breakdown)
 *   - Monte Carlo Permutation + Bootstrap 95% Sharpe CI
 *
 * Uses Obsidian Quant Terminal tokens from dashboard/tokens.css. Zero paid APIs. Zero live orders.
 */
(function () {
  'use strict';

  const API_BASE = (typeof window !== 'undefined' && window.API_BASE != null) ? window.API_BASE : '';

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _fmtNum(v, d = 2) {
    const n = Number(v);
    return Number.isFinite(n) ? n.toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d }) : '—';
  }

  function _toast(msg, kind = 'info') {
    if (typeof window.showToast === 'function') window.showToast(msg, kind);
  }

  function _fxPipSize(sym) {
    return String(sym || '').toUpperCase().includes('JPY') ? 0.01 : 0.0001;
  }

  function _fxDecimals(sym) {
    return String(sym || '').toUpperCase().includes('JPY') ? 3 : 5;
  }

  // ── 1. Unified Trust Layer Provenance Strip (AI Research tabs) ─────────────
  function buildTrustStripHtml(meta = {}) {
    const src = _esc(meta.source || 'FREE_DELAYED');
    const fresh = _esc(meta.freshness || 'DELAYED');
    const bar = _esc(meta.lastBar || 'completed bars only');
    const ml = _esc(meta.mlStatus || 'ML GATED');
    const wf = _esc(meta.wfNote || 'Unvalidated heuristic scores labeled');
    const mlCls = ml === 'VALIDATED' ? 'bull' : 'warn';
    const freshCls = fresh === 'LIVE' ? 'bull' : ((fresh === 'UNAVAILABLE' || fresh === 'STALE') ? 'bear' : 'warn');
    return `
      <div class="vl-trust-strip" data-vl-market="${_esc(meta.market || '')}" style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:6px 10px;margin:0 0 10px;border:1px solid var(--border-subtle);border-radius:7px;background:var(--surface-2);font-size:0.68rem;color:var(--text-2);">
        <span style="font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--text-1);">Trust Layer</span>
        <span class="ob-badge ${freshCls}" data-vl-freshness>${fresh}</span>
        <span>Source: <strong style="color:var(--text-1);font-family:var(--font-num);" data-vl-source>${src}</strong></span>
        <span>Bar: <strong style="color:var(--text-1);font-family:var(--font-num);">${bar}</strong></span>
        <span class="ob-badge ${mlCls}" data-vl-ml>${ml}</span>
        <span>${wf}</span>
        <span class="ob-badge muted" style="margin-left:auto;">PAPER ONLY</span>
      </div>`;
  }

  function mountAiResearchTrustStrips() {
    const specs = [
      { id: 'nsepredictionTab', source: 'RSS + NSE/YF', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'OOS Brier gate enforced · NSE Cash overnight SHORT = futures only' },
      { id: 'edge-top-setupsTab', source: 'GDELT + CFTC + OHLCV', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Composite score not validated · cost_R <= 0.20 gate' },
      { id: 'next-day-picksTab', source: 'EOD + NEWS', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Point-in-time post-close scenarios · 15m auto-signals OFF' },
      { id: 'commodityTab', source: 'COMEX/NYMEX YF PROXY', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Parity INR excludes duty/GST · zero synthetic OI' },
      { id: 'intradayTab', source: 'DELAYED OHLCV', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: '15m auto-signals disabled (noise floor) · min R:R 1.50x' },
      { id: 'swingTab', source: 'DAILY/EOD OHLCV', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Morning-buy / before-close-exit framing · cost_R <= 0.20' },
      { id: 'breakoutsTab', source: 'DAILY/EOD OHLCV', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Hybrid Structure+ATR stop · volume confirmation checked' },
      { id: 'performanceTab', market: 'PAPER_DB', source: 'PAPER DB + LIFECYCLE', freshness: 'UNVERIFIED', mlStatus: 'ML GATED', wfNote: 'All closed trades incl. SL/LIQUIDATED/MANUAL_EXIT · N<30 = noisy' },
      { id: 'scorecardTab', source: 'PAPER SIGNAL OUTCOMES', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Historical regime/grade win rates — not guaranteed future edge' },
      { id: 'learningTab', source: 'FEEDBACK LOOP + OOS GATE', freshness: 'DELAYED', mlStatus: 'ML GATED', wfNote: 'Auto-recalibration gated on Brier/LogLoss/ECE vs naive baseline' },
    ];
    for (const sp of specs) {
      const sec = document.getElementById(sp.id);
      if (!sec || sec.querySelector('.vl-trust-strip')) continue;
      const target = sec.querySelector('.ee-workspace, .ob-workspace, .ob-wrap') || sec;
      const div = document.createElement('div');
      div.innerHTML = buildTrustStripHtml(sp);
      const strip = div.firstElementChild;
      if (strip) {
        const hdr = target.querySelector(':scope > .ee-header, :scope > .ob-head, :scope > .section-header, :scope > .perf-card-header, :scope > div:first-child');
        if (sp.id === 'performanceTab') {
          target.prepend(strip);
        } else if (hdr && hdr.nextSibling) {
          target.insertBefore(strip, hdr.nextSibling);
        } else {
          target.prepend(strip);
        }
      }
    }
  }

  // ── 2. One-Click Paper Lifecycle Tracking for Forex / Commodity ───────────
  async function trackForexSetup(sym, dir, entry, sl, tp1, tp2, atr, costBeOffset, strat) {
    try {
      const payload = {
        symbol: String(sym || '').toUpperCase().replace('_', '/'),
        market: 'FOREX',
        direction: String(dir || 'LONG').toUpperCase(),
        timeframe: '4h',
        entry: Number(entry),
        sl: Number(sl),
        tp1: Number(tp1),
        tp2: tp2 != null && Number(tp2) > 0 ? Number(tp2) : null,
        atr: Number(atr || 0),
        cost_be_offset: Number(costBeOffset || 0),
        strategy_variant: strat || 'FOREX_SWING_4H',
        sl_mode: 'ATR',
        leverage: 1,
        margin_mode: 'SPOT',
      };
      const res = await fetch(`${API_BASE}/api/paper-alerts/track`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
      _toast(`Tracking ${payload.symbol} ${payload.direction} in Paper Lifecycle (no live order)`, 'success');
    } catch (err) {
      _toast(`Track failed: ${err.message}`, 'error');
    }
  }

  // ── 3. Forex Pip / Lot / INR-Risk Paper Calculator (read-only margin) ─────
  function computeFxPipCalc(opts) {
    const sym = String(opts.symbol || 'EUR/USD').toUpperCase().replace('_', '/');
    const dir = String(opts.direction || 'LONG').toUpperCase();
    const capInr = Math.max(1000, Number(opts.capitalInr) || 100000);
    const riskPct = Math.max(0.1, Math.min(2.0, Number(opts.riskPct) || 0.5));
    const entry = Number(opts.entry) || 0;
    const sl = Number(opts.sl) || 0;
    const tp1 = Number(opts.tp1) || 0;
    const lev = Math.max(1, Math.min(30, Number(opts.leverage) || 1));
    const usdInr = Number(opts.usdInr) > 0 ? Number(opts.usdInr) : null;
    const spreadBps = sym.endsWith('/INR') ? 12.0 : 4.5;
    const slipBps = sym.endsWith('/INR') ? 3.0 : 1.5;
    const rtFrac = (spreadBps + slipBps) / 10000.0;
    const pip = _fxPipSize(sym);
    const isInrQuote = sym.endsWith('/INR');
    const isUsdQuote = sym.endsWith('/USD');
    const isJpyQuote = sym.endsWith('/JPY');

    if (!(entry > 0 && sl > 0 && tp1 > 0)) {
      return { valid: false, error: 'Enter positive Entry, SL, and TP1.' };
    }
    if ((dir === 'LONG' && !(sl < entry && entry < tp1)) || (dir === 'SHORT' && !(tp1 < entry && entry < sl))) {
      return { valid: false, error: dir === 'LONG' ? 'LONG needs SL < Entry < TP1.' : 'SHORT needs TP1 < Entry < SL.' };
    }
    const riskDist = Math.abs(entry - sl);
    const slPips = riskDist / pip;
    const tpPips = Math.abs(tp1 - entry) / pip;
    const rr1 = tpPips / slPips;
    const costR = (rtFrac * entry) / riskDist;
    const riskAmtInr = capInr * (riskPct / 100.0);

    // Quote-to-INR conversion factor (1 quote unit -> INR)
    let quoteToInr = null;
    if (isInrQuote) quoteToInr = 1.0;
    else if (isUsdQuote && usdInr) quoteToInr = usdInr;
    else if (isJpyQuote && usdInr && entry > 0) quoteToInr = usdInr / entry;
    else if (usdInr && entry > 0) quoteToInr = usdInr / entry; // approx for USD/CAD, USD/CHF

    const units = quoteToInr ? Math.floor(riskAmtInr / (riskDist * quoteToInr)) : null;
    const lotsStd = units != null ? units / 100000.0 : null;
    const lotsMicro = units != null ? units / 1000.0 : null;
    const notionalQuote = units != null ? units * entry : null;
    const notionalInr = (notionalQuote != null && quoteToInr) ? notionalQuote * quoteToInr : null;
    const marginInr = notionalInr != null ? notionalInr / lev : null;
    const feePctOnMargin = ((spreadBps + slipBps) / 100.0) * lev;

    return {
      valid: true,
      sym,
      dir,
      pip,
      slPips,
      tpPips,
      rr1,
      costR,
      spreadBps,
      slipBps,
      riskAmtInr,
      units,
      lotsStd,
      lotsMicro,
      notionalInr,
      marginInr,
      lev,
      feePctOnMargin,
      usdInrMissing: !isInrQuote && !usdInr,
    };
  }

  function _readLiveUsdInr() {
    if (typeof window._lastKnownForexRates === 'object' && window._lastKnownForexRates && Number(window._lastKnownForexRates['USD/INR']) > 0) {
      return Number(window._lastKnownForexRates['USD/INR']);
    }
    return null;
  }

  function updateFxPipCalc() {
    const out = document.getElementById('vlFxCalcOut');
    if (!out) return;
    const res = computeFxPipCalc({
      symbol: document.getElementById('vlFxSym')?.value,
      direction: document.getElementById('vlFxDir')?.value,
      capitalInr: document.getElementById('vlFxCap')?.value,
      riskPct: document.getElementById('vlFxRisk')?.value,
      entry: document.getElementById('vlFxEntry')?.value,
      sl: document.getElementById('vlFxSl')?.value,
      tp1: document.getElementById('vlFxTp1')?.value,
      leverage: document.getElementById('vlFxLev')?.value,
      usdInr: _readLiveUsdInr() || Number(document.getElementById('vlFxUsdInr')?.value) || null,
    });
    if (!res.valid) {
      out.innerHTML = `<span style="color:var(--bear-text,#f87171);font-weight:600;">${_esc(res.error)}</span>`;
      return;
    }
    const costWarn = res.costR > 0.2 ? ' <span style="color:var(--bear-text,#f87171);font-weight:700;">(&gt;0.20R BLOCK)</span>' : '';
    const rrWarn = res.rr1 + 1e-4 < 1.5 ? ' <span style="color:var(--bear-text,#f87171);font-weight:700;">(&lt;1.50x BLOCK)</span>' : '';
    const levWarn = res.lev > 10 ? ` <span style="color:var(--bear-text,#f87171);font-weight:700;">⚠ High ${res.lev}×</span>` : (res.lev > 5 ? ` <span style="color:var(--warn-text,#fbbf24);font-weight:700;">⚠ ${res.lev}×</span>` : '');
    const fxNote = res.usdInrMissing ? ' <span style="color:var(--warn-text,#fbbf24);">(enter USD/INR rate for INR sizing)</span>' : '';
    out.innerHTML =
      `<div style="display:flex;flex-wrap:wrap;gap:6px 12px;font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:.7rem;">` +
        `<span><b>${_esc(res.sym)} ${res.dir}</b> · ${res.lev}×${levWarn}</span>` +
        `<span>SL: <b>${res.slPips.toFixed(1)} pips</b></span>` +
        `<span>TP1: <b>${res.tpPips.toFixed(1)} pips</b> (1:${res.rr1.toFixed(2)})${rrWarn}</span>` +
        `<span>Est Cost_R: <b>${res.costR.toFixed(2)}R</b>${costWarn}</span>` +
        `<span>Risk ₹: <b>₹${_fmtNum(res.riskAmtInr, 0)}</b></span>` +
        `<span>Units: <b>${res.units != null ? res.units.toLocaleString('en-IN') : '—'}</b> (${res.lotsMicro != null ? res.lotsMicro.toFixed(2) + ' micro' : 'FX pend'})</span>` +
        `<span>Notional: <b>${res.notionalInr != null ? '₹' + _fmtNum(res.notionalInr, 0) : '—'}</b></span>` +
        `<span>Margin: <b>${res.marginInr != null ? '₹' + _fmtNum(res.marginInr, 0) : '—'}</b></span>` +
        `<span>Fee/Mgn: <b>${res.feePctOnMargin.toFixed(2)}%</b></span>` +
      `</div>` +
      `<div style="font-size:.63rem;color:var(--text-3);margin-top:4px;">Paper calc only · Units &amp; ₹ Risk remain invariant to leverage · Zero live broker integration · India LRS/FEMA rules apply to retail FX${fxNote}</div>`;
  }

  function renderFxPipCalculator(containerId = 'vlFxPipCalcHost') {
    const host = document.getElementById(containerId);
    if (!host) return;
    host.innerHTML = `
      <div class="ob-card" style="margin-bottom:1.1rem;padding:12px 14px;">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:8px;">
          <div>
            <strong style="font-size:0.84rem;">Forex Pip / Lot / INR-Risk Paper Calculator</strong>
            <span style="display:block;font-size:0.68rem;color:var(--text-2);">Risk-invariant sizing (JPY pip 0.01 · Majors 0.0001) · Read-only margin preview</span>
          </div>
          <span class="ob-badge warn">PAPER ONLY · NO LIVE BROKER</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(108px,1fr));gap:6px;align-items:end;">
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Pair
            <select id="vlFxSym" class="ob-input" style="height:30px;font-family:var(--font-num);" onchange="window.VibeLab.updateFxPipCalc()">
              <option>EUR/USD</option><option>GBP/USD</option><option>USD/JPY</option><option>AUD/USD</option><option>USD/CAD</option><option>USD/INR</option><option>EUR/INR</option><option>GBP/INR</option><option>JPY/INR</option>
            </select>
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Side
            <select id="vlFxDir" class="ob-input" style="height:30px;" onchange="window.VibeLab.updateFxPipCalc()"><option>LONG</option><option>SHORT</option></select>
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Cap ₹
            <input id="vlFxCap" class="ob-input ob-num" type="number" value="100000" min="1000" step="1000" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Risk %
            <input id="vlFxRisk" class="ob-input ob-num" type="number" value="0.5" min="0.1" max="2" step="0.1" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Entry
            <input id="vlFxEntry" class="ob-input ob-num" type="number" step="any" value="1.1000" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">SL
            <input id="vlFxSl" class="ob-input ob-num" type="number" step="any" value="1.0950" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">TP1
            <input id="vlFxTp1" class="ob-input ob-num" type="number" step="any" value="1.1100" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">Lev (Read-Only)
            <select id="vlFxLev" class="ob-input ob-num" style="height:30px;" onchange="window.VibeLab.updateFxPipCalc()">
              <option value="1" selected>1× Unlevered</option>
              <option value="5">5× Preview</option>
              <option value="10">10× Preview</option>
              <option value="20">20× Preview</option>
              <option value="30">30× Preview</option>
            </select>
          </label>
          <label style="display:grid;gap:2px;font-size:.61rem;color:var(--text-2);font-weight:700;text-transform:uppercase;">USD/INR (opt)
            <input id="vlFxUsdInr" class="ob-input ob-num" type="number" step="any" placeholder="auto" style="height:30px;" oninput="window.VibeLab.updateFxPipCalc()" />
          </label>
        </div>
        <div id="vlFxCalcOut" style="margin-top:8px;padding:7px 9px;border-radius:6px;background:var(--surface-2);border:1px solid var(--border-subtle);"></div>
      </div>`;
    updateFxPipCalc();
  }

  // ── 4. Risk X-Ray + Drawdown Episodes + FUSED Regime Panel ────────────────
  function renderRiskXRayHtml(data) {
    if (!data || !data.available) {
      return `<div class="ob-empty">Risk X-Ray unavailable: ${_esc((data && data.reason) || 'warm market OHLCV cache first')}.</div>`;
    }
    const reg = data.correlation_regime || {};
    const regState = String(reg.state || 'UNAVAILABLE');
    const regCls = regState === 'FUSED' ? 'bear' : (regState === 'NORMAL' ? 'bull' : 'warn');
    const tr95 = (data.tail_risk && data.tail_risk['95']) || {};
    const tr99 = (data.tail_risk && data.tail_risk['99']) || {};
    const assets = Array.isArray(data.assets) ? data.assets : [];
    const dd = data.drawdowns || {};
    const ddItems = Array.isArray(dd.items) ? dd.items : [];
    const assetRows = assets.map(a => `
      <tr>
        <td><strong>${_esc(a.symbol)}</strong></td>
        <td class="r ob-num">${a.weight != null ? (Number(a.weight) * 100).toFixed(1) + '%' : '—'}</td>
        <td class="r ob-num">${a.ann_vol_pct != null ? a.ann_vol_pct.toFixed(1) + '%' : '—'}</td>
        <td class="r ob-num">${a.risk_contribution_pct != null ? a.risk_contribution_pct.toFixed(2) + '%' : '—'}</td>
        <td class="r ob-num" style="color:${Number(a.contribution_share_pct) < 0 ? 'var(--bull-text,#4ade80)' : 'var(--text-1)'};">${a.contribution_share_pct != null ? a.contribution_share_pct.toFixed(1) + '%' : '—'}</td>
      </tr>`).join('');
    const ddRows = ddItems.length
      ? ddItems.map(e => `
        <tr>
          <td class="ob-num">${_esc(e.peak || '—')}</td>
          <td class="ob-num">${_esc(e.trough || '—')}</td>
          <td class="ob-num">${e.recovered ? _esc(e.recovery || '—') : '<span class="ob-badge warn">OPEN</span>'}</td>
          <td class="r ob-num ob-bear">${e.depth_pct != null ? e.depth_pct.toFixed(2) + '%' : '—'}</td>
          <td class="r ob-num">${e.duration_bars ?? '—'}b</td>
        </tr>`).join('')
      : `<tr><td colspan="5" class="ob-empty">No drawdown episodes observed.</td></tr>`;
    return `
      <div style="display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin-bottom:8px;font-size:.7rem;">
        <span class="ob-badge ${regCls}" title="Causal trailing edge-density Schmitt-trigger hysteresis">REGIME: ${_esc(regState)}${reg.smoothed_density != null ? ` (${Number(reg.smoothed_density).toFixed(2)})` : ''}</span>
        <span class="ob-num">Ann Vol: <strong>${data.ann_vol_pct ?? '—'}%</strong></span>
        <span class="ob-num">HHI: <strong>${data.concentration_hhi ?? '—'}</strong></span>
        <span class="ob-num">VaR95/CVaR95: <strong class="ob-bear">-${tr95.var_pct ?? '—'}% / -${tr95.cvar_pct ?? '—'}%</strong></span>
        <span class="ob-num">VaR99: <strong class="ob-bear">-${tr99.var_pct ?? '—'}%</strong></span>
        <span class="ob-num" style="color:var(--text-2);">Obs: ${data.observations ?? 0}</span>
      </div>
      <div class="ob-grid-2" style="gap:10px;">
        <div style="overflow:auto;">
          <strong style="font-size:.72rem;display:block;margin-bottom:4px;">Signed Volatility Risk Contributions</strong>
          <table class="ob-table"><thead><tr><th>Symbol</th><th class="r">Wt</th><th class="r">Vol</th><th class="r">RC</th><th class="r">Share</th></tr></thead><tbody>${assetRows}</tbody></table>
        </div>
        <div style="overflow:auto;">
          <strong style="font-size:.72rem;display:block;margin-bottom:4px;">Top-5 Drawdown Episodes (constant-weight)</strong>
          <table class="ob-table"><thead><tr><th>Peak</th><th>Trough</th><th>Recovery</th><th class="r">Depth</th><th class="r">Dur</th></tr></thead><tbody>${ddRows}</tbody></table>
        </div>
      </div>`;
  }

  async function loadRiskXRayPanel(market = 'FOREX', hostId = 'vlRiskXRayHost') {
    const host = document.getElementById(hostId);
    if (!host) return;
    host.innerHTML = `<div class="ob-empty">Loading ${ _esc(market) } Risk X-Ray…</div>`;
    try {
      const res = await fetch(`${API_BASE}/api/analytics/risk-xray?market=${encodeURIComponent(market)}`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      host.innerHTML = renderRiskXRayHtml(data);
    } catch (err) {
      host.innerHTML = `<div class="ob-empty">Risk X-Ray error: ${_esc(err.message)}</div>`;
    }
  }

  // ── 5. Shadow Account Replay Panel (Journal Tab) ──────────────────────────
  async function loadShadowReplayPanel(hostId = 'vlShadowReplayHost') {
    const host = document.getElementById(hostId);
    if (!host) return;
    try {
      const res = await fetch(`${API_BASE}/api/analytics/shadow-replay`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      const pr = data.paper_alerts_replay || {};
      const rf = pr.rules_filtered || {};
      const jh = data.journal_habits || {};
      const leaks = Array.isArray(jh.mistake_leaks) ? jh.mistake_leaks : [];
      const leakHtml = leaks.length
        ? leaks.map(m => `<span class="ob-badge bear">${_esc(m.tag)}: N=${m.trades} (₹${_fmtNum(m.net_pnl_inr, 0)})</span>`).join(' ')
        : '<span style="font-size:.7rem;color:var(--text-2);">No tagged mistake leaks yet.</span>';
      const delta = Number(pr.delta_r_saved || 0);
      const dCls = delta > 0 ? 'var(--bull-text,#4ade80)' : (delta < 0 ? 'var(--bear-text,#f87171)' : 'var(--text-1)');
      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;">
          <strong style="font-size:.8rem;">Shadow Account Replay · Discipline vs Actual</strong>
          <span class="ob-badge muted">COUNTERFACTUAL · PAPER ONLY</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:6px;font-family:var(--font-num);font-size:.72rem;margin-bottom:6px;">
          <div class="ob-metric-box"><span>Actual Closed (N=${pr.actual_trades ?? 0})</span><strong>${pr.actual_net_r >= 0 ? '+' : ''}${_fmtNum(pr.actual_net_r ?? 0, 2)}R</strong></div>
          <div class="ob-metric-box"><span>Disciplined Subset (N=${pr.disciplined_trades ?? 0})</span><strong>${pr.disciplined_net_r >= 0 ? '+' : ''}${_fmtNum(pr.disciplined_net_r ?? 0, 2)}R</strong></div>
          <div class="ob-metric-box"><span>Delta R Saved</span><strong style="color:${dCls};">${delta >= 0 ? '+' : ''}${delta.toFixed(2)}R</strong></div>
          <div class="ob-metric-box"><span>Journal Costs Paid</span><strong class="ob-bear">₹${_fmtNum(jh.total_costs_inr ?? 0, 0)}</strong></div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:5px;font-size:.66rem;color:var(--text-2);margin-bottom:6px;">
          <span>Filtered Cost_R&gt;0.20: <strong>${(rf.high_cost_r && rf.high_cost_r.trades) || 0}</strong> (${(rf.high_cost_r && rf.high_cost_r.net_r) || 0}R)</span> ·
          <span>Filtered 15m: <strong>${(rf.tf_15m && rf.tf_15m.trades) || 0}</strong> (${(rf.tf_15m && rf.tf_15m.net_r) || 0}R)</span> ·
          <span>Filtered Event Risk: <strong>${(rf.event_risk_skip && rf.event_risk_skip.trades) || 0}</strong></span> ·
          <span>Liquidated: <strong>${pr.liquidated_count || 0}</strong></span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center;"><span style="font-size:.66rem;color:var(--text-2);">Mistake leaks:</span>${leakHtml}</div>`;
    } catch (err) {
      host.innerHTML = `<div class="ob-empty">Shadow replay unavailable: ${_esc(err.message)}</div>`;
    }
  }

  // ── 6. Monte Carlo Permutation + Bootstrap Sharpe CI (Backtest Lab) ───────
  async function loadValidationSummaryPanel(hostId = 'vlValidationHost') {
    const host = document.getElementById(hostId);
    if (!host) return;
    try {
      const res = await fetch(`${API_BASE}/api/analytics/validation-summary`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      const mc = data.paper_alerts_monte_carlo || {};
      const bci = data.paper_alerts_sharpe_ci || {};
      const fw = data.forex_wf_audit || null;
      const fwHtml = fw && Array.isArray(fw.variants)
        ? `<div style="overflow:auto;margin-top:8px;"><strong style="font-size:.72rem;display:block;margin-bottom:4px;">Forex 10y/Multi-Year Rolling Walk-Forward Audit (Zero Lookahead)</strong>` +
          `<table class="ob-table"><thead><tr><th>Variant</th><th class="r">Trades</th><th class="r">WR%</th><th class="r">Net R</th><th class="r">PF</th><th class="r">DD R</th><th class="r">DSR</th><th class="r">MC p(Sh)</th></tr></thead><tbody>` +
          fw.variants.map(v => `<tr><td><strong>${_esc(v.name)}</strong></td><td class="r ob-num">${v.trades}</td><td class="r ob-num">${v.win_rate_pct}%</td><td class="r ob-num" style="color:${Number(v.avg_r) > 0 ? 'var(--bull-text,#4ade80)' : 'var(--bear-text,#f87171)'};">${Number(v.avg_r) >= 0 ? '+' : ''}${v.avg_r}R</td><td class="r ob-num">${v.pf}</td><td class="r ob-num">${v.max_dd_r}R</td><td class="r ob-num">${v.dsr}</td><td class="r ob-num">${v.mc_p_sharpe ?? '—'}</td></tr>`).join('') +
          `</tbody></table><div style="font-size:.63rem;color:var(--text-3);margin-top:3px;">Source: ${_esc(fw.source || 'Yahoo keyless')} · ${_esc(fw.note || '')}</div></div>`
        : `<div style="font-size:.7rem;color:var(--text-2);margin-top:6px;">${_esc(data.wf_baseline_note || 'Run scripts/forex_wf_audit.py to populate Forex WF matrix.')}</div>`;

      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;">
          <strong style="font-size:.8rem;">Statistical Validation · Monte Carlo Permutation &amp; Bootstrap Sharpe CI</strong>
          <span class="ob-badge warn">PAPER DIAGNOSTIC</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:6px;font-family:var(--font-num);font-size:.72rem;">
          <div class="ob-metric-box"><span>Paper Trades Monte Carlo</span><strong>${mc.available ? `p(Sh)=${mc.p_value_sharpe} · p(DD)=${mc.p_value_max_dd}` : _esc(String(mc.error || 'N/A').replace(/_/g, ' '))}</strong></div>
          <div class="ob-metric-box"><span>Paper Bootstrap 95% Sharpe CI</span><strong>${bci.available ? `[${bci.ci_low}, ${bci.ci_high}]${bci.includes_zero ? ' (incl. 0)' : ''}` : _esc(String(bci.error || 'N/A').replace(/_/g, ' '))}</strong></div>
        </div>
        ${fwHtml}`;
    } catch (err) {
      host.innerHTML = `<div class="ob-empty">Validation summary error: ${_esc(err.message)}</div>`;
    }
  }

  // ── 7. AI Learning Intelligence Panel (6 Markets, Calibration, Drift, CC, Audit) ──
  function _reliabilitySvg(bins) {
    const arr = Array.isArray(bins) ? bins : [];
    if (!arr.length) {
      return '<div style="font-size:.66rem;color:var(--text-3);padding:8px 0;">Reliability bins unavailable until next retrain with diagnostics enabled.</div>';
    }
    const W = 220, H = 120, P = 18;
    const xOf = (p) => P + Math.max(0, Math.min(1, Number(p) || 0)) * (W - 2 * P);
    const yOf = (r) => (H - P) - Math.max(0, Math.min(1, Number(r) || 0)) * (H - 2 * P);
    const pts = arr.map((b) => `${xOf(b.mean_pred).toFixed(1)},${yOf(b.observed_rate).toFixed(1)}`).join(' ');
    const dots = arr.map((b) => `<circle cx="${xOf(b.mean_pred).toFixed(1)}" cy="${yOf(b.observed_rate).toFixed(1)}" r="3.2" fill="var(--accent-brand,#3b82f6)"><title>${_esc(b.bin)}: pred ${b.mean_pred}, obs ${b.observed_rate} (n=${b.count})</title></circle>`).join('');
    return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:240px;height:auto;display:block;" role="img" aria-label="Calibration reliability diagram">
      <line x1="${P}" y1="${H - P}" x2="${W - P}" y2="${P}" stroke="var(--text-3,#64748b)" stroke-dasharray="3,3" stroke-width="1"/>
      <line x1="${P}" y1="${H - P}" x2="${W - P}" y2="${H - P}" stroke="var(--border-subtle,#334155)" stroke-width="1"/>
      <line x1="${P}" y1="${P}" x2="${P}" y2="${H - P}" stroke="var(--border-subtle,#334155)" stroke-width="1"/>
      <polyline points="${pts}" fill="none" stroke="var(--accent-brand,#3b82f6)" stroke-width="1.8"/>
      ${dots}
    </svg>`;
  }

  async function loadLearningIntelligencePanel(hostId = 'vlLearningIntelHost') {
    const host = document.getElementById(hostId);
    if (!host) return;
    try {
      const res = await fetch(`${API_BASE}/api/intelligence/learning-status`, { cache: 'no-store' });
      const d = await res.json().catch(() => ({}));
      const mkts = Array.isArray(d.markets) ? d.markets : [];
      const diag = d.model_diagnostics || {};
      const drift = d.drift_report || {};
      const cc = d.champion_challenger || {};
      const exp = d.experience_store || {};
      const hist = Array.isArray(d.weight_history) ? d.weight_history : [];

      const mktRows = mkts.map((m) => `
        <tr>
          <td><strong>${_esc(m.label || m.bucket)}</strong></td>
          <td><span class="ob-badge ${m.learning_state === 'COLD_START' ? 'warn' : 'bull'}">${_esc(m.learning_state)}</span></td>
          <td class="r ob-num">${m.paper_forward_trades}/${m.unlock_min_trades}</td>
          <td class="r ob-num">${m.win_rate_pct != null ? m.win_rate_pct + '%' : '—'}</td>
          <td class="ob-num" style="font-size:.66rem;color:var(--text-2);">${_esc(m.store_key || 'learned_weights:v1')}</td>
          <td><span class="ob-badge ${m.ml_gate_approved ? 'bull' : 'warn'}">${m.ml_gate_approved ? 'ACTIVE' : 'GATED'}</span></td>
        </tr>`).join('') || '<tr><td colspan="6" class="ob-empty">No market learning rows yet.</td></tr>';

      const calCard = (label, m) => {
        if (!m) return `<div class="ob-metric-box"><span>${label} Model</span><strong>Not trained</strong></div>`;
        const bssVal = m.brier_skill_score != null ? Number(m.brier_skill_score).toFixed(4) : '—';
        const deg = (m.meta_degenerate || m.calibrator_degenerate) ? ' <span class="ob-badge bear">DEGENERATE</span>' : '';
        return `<div style="padding:8px 10px;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface-1);font-size:.7rem;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;"><strong>${_esc(label)} ML Diagnostics</strong>${deg}</div>
          <div class="ob-num" style="display:flex;flex-wrap:wrap;gap:4px 10px;color:var(--text-2);">
            <span>n=<b>${m.oos_samples ?? '—'}</b></span>
            <span>Brier=<b>${m.brier_score ?? '—'}</b></span>
            <span>BSS=<b style="color:${Number(m.brier_skill_score) > 0 ? 'var(--bull-text,#4ade80)' : 'var(--bear-text,#f87171)'}">${bssVal}</b></span>
            <span>LogLoss=<b>${m.log_loss ?? '—'}</b></span>
            <span>ECE=<b>${m.ece ?? '—'}</b></span>
          </div>
          ${_reliabilitySvg(m.reliability_bins)}
        </div>`;
      };

      const ccRows = Object.entries(cc).map(([fam, info]) => `
        <tr>
          <td><strong>${_esc(fam)}</strong></td>
          <td>${_esc(info.active || 'champion')}</td>
          <td class="r ob-num">${info.observations ?? 0}</td>
          <td><span class="ob-badge ${info.rollback_available ? 'warn' : 'muted'}">${info.rollback_available ? 'ROLLBACK READY' : 'INCUMBENT'}</span></td>
        </tr>`).join('') || '<tr><td colspan="4" class="ob-empty">No ledgers initialized.</td></tr>';

      const driftState = String(drift.action || drift.status || 'INSUFFICIENT_DATA');
      const driftCls = driftState === 'RETRAIN_RECOMMENDED' ? 'bear' : (driftState === 'WATCH' ? 'warn' : (driftState === 'HEALTHY' ? 'bull' : 'muted'));

      const tagEntries = Object.entries(exp.failure_tags || {});
      const tagsHtml = tagEntries.length
        ? tagEntries.map(([k, v]) => `<span class="ob-badge muted">${_esc(k)}: ${v}</span>`).join(' ')
        : '<span style="font-size:.68rem;color:var(--text-3);">No tagged outcomes yet.</span>';

      const histHtml = hist.length
        ? hist.slice(0, 8).map((r) => `<tr><td class="ob-num">${_esc(String(r.ts || '').slice(0, 16))}</td><td>${_esc(r.market)}</td><td>${_esc(r.regime)}</td><td>${_esc(r.signal_type)}</td><td class="r ob-num">${r.old_w} → <b>${r.new_w}</b></td><td class="r ob-num">n=${r.sample_n} (${r.win_rate}%)</td></tr>`).join('')
        : '<tr><td colspan="6" class="ob-empty">Weights remain at cold-start prior until 30 genuine PAPER_FORWARD trades close per market.</td></tr>';

      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:8px;">
          <strong style="font-size:.84rem;">Adaptive Learning Intelligence · 6-Market Hierarchy &amp; Governance</strong>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <span class="ob-badge ${driftCls}">DRIFT: ${_esc(driftState)}</span>
            <span class="ob-badge muted">ACTUAL: ${exp.actual_paper ?? 0} · SHADOW: ${exp.shadow_replay ?? 0}</span>
          </div>
        </div>
        <div style="overflow:auto;margin-bottom:10px;">
          <table class="ob-table"><thead><tr><th>Market Module</th><th>State</th><th class="r">Trades</th><th class="r">WR%</th><th>Isolated Store</th><th>ML Gate</th></tr></thead><tbody>${mktRows}</tbody></table>
        </div>
        <div class="ob-grid-2" style="gap:8px;margin-bottom:10px;">
          ${calCard('NSE', diag.nse)}
          ${calCard('Crypto', diag.crypto)}
        </div>
        <div class="ob-grid-2" style="gap:8px;margin-bottom:10px;">
          <div style="overflow:auto;">
            <strong style="font-size:.72rem;display:block;margin-bottom:4px;">Champion–Challenger Ledgers</strong>
            <table class="ob-table"><thead><tr><th>Family</th><th>Active</th><th class="r">Resolved</th><th>Rollback</th></tr></thead><tbody>${ccRows}</tbody></table>
          </div>
          <div>
            <strong style="font-size:.72rem;display:block;margin-bottom:4px;">Experience Store Failure Taxonomy</strong>
            <div style="display:flex;flex-wrap:wrap;gap:4px;">${tagsHtml}</div>
            <div style="font-size:.63rem;color:var(--text-3);margin-top:6px;">Shadow replay of rejected signals stays quarantined from PAPER_FORWARD actual trades.</div>
          </div>
        </div>
        <div style="overflow:auto;">
          <strong style="font-size:.72rem;display:block;margin-bottom:4px;">Weight-Change Audit Log</strong>
          <table class="ob-table"><thead><tr><th>Time</th><th>Market</th><th>Regime</th><th>Signal</th><th class="r">Old → New</th><th class="r">Evidence</th></tr></thead><tbody>${histHtml}</tbody></table>
        </div>`;
    } catch (err) {
      host.innerHTML = `<div class="ob-empty">Learning Intelligence unavailable: ${_esc(err.message)}</div>`;
    }
  }

  async function syncTrustStripsFromHealth() {
    try {
      const res = await fetch(`${API_BASE}/api/system/data-health`, { cache: 'no-store' });
      if (!res.ok) return;
      const d = await res.json().catch(() => null);
      if (!d || !Array.isArray(d.feed_health)) return;
      const byMkt = {};
      for (const r of d.feed_health) byMkt[String(r.market || '').toUpperCase()] = r;
      document.querySelectorAll('.vl-trust-strip[data-vl-market]').forEach((el) => {
        const mkt = String(el.getAttribute('data-vl-market') || '').toUpperCase();
        const row = byMkt[mkt];
        if (!row) return;
        const badgeEl = el.querySelector('[data-vl-freshness]');
        const srcEl = el.querySelector('[data-vl-source]');
        const b = String(row.badge || 'UNKNOWN').toUpperCase();
        if (badgeEl) {
          badgeEl.textContent = b;
          badgeEl.className = 'ob-badge ' + (b === 'LIVE' ? 'bull' : ((b === 'UNAVAILABLE' || b === 'STALE') ? 'bear' : 'warn'));
          badgeEl.title = `Provider: ${row.provider || 'UNKNOWN'} · Delay: ${row.delay_seconds != null ? Math.round(row.delay_seconds) + 's' : 'unknown'} · Quality: ${row.data_quality || 'UNKNOWN'}`;
        }
        if (srcEl && row.provider) srcEl.textContent = String(row.provider);
      });
    } catch (_) {}
  }

  window.VibeLab = {
    buildTrustStripHtml,
    mountAiResearchTrustStrips,
    syncTrustStripsFromHealth,
    trackForexSetup,
    computeFxPipCalc,
    updateFxPipCalc,
    renderFxPipCalculator,
    renderRiskXRayHtml,
    loadRiskXRayPanel,
    loadShadowReplayPanel,
    loadValidationSummaryPanel,
    loadLearningIntelligencePanel,
  };

  document.addEventListener('DOMContentLoaded', () => {
    mountAiResearchTrustStrips();
    void syncTrustStripsFromHealth();
    renderFxPipCalculator();
    // Hydrate labs softly when user clicks into respective tabs
    document.getElementById('tabForex')?.addEventListener('click', () => {
      setTimeout(() => { updateFxPipCalc(); }, 250);
    });
    document.getElementById('tabJournal')?.addEventListener('click', () => {
      setTimeout(() => { void loadShadowReplayPanel(); }, 200);
    });
    document.getElementById('tabBacktest')?.addEventListener('click', () => {
      setTimeout(() => {
        void loadRiskXRayPanel('FOREX', 'vlRiskXRayHost');
        void loadValidationSummaryPanel('vlValidationHost');
      }, 200);
    });
    document.getElementById('tabPerformance')?.addEventListener('click', () => {
      setTimeout(() => {
        void loadRiskXRayPanel('FOREX', 'vlPerfXRayHost');
        void loadValidationSummaryPanel('vlPerfValidationHost');
      }, 200);
    });
    document.getElementById('tabScorecard')?.addEventListener('click', () => {
      setTimeout(() => { void loadShadowReplayPanel('vlScoreShadowHost'); }, 200);
    });
    document.getElementById('tabLearning')?.addEventListener('click', () => {
      setTimeout(() => {
        void loadLearningIntelligencePanel('vlLearningIntelHost');
        void loadShadowReplayPanel('vlLearnShadowHost');
        void loadValidationSummaryPanel('vlLearnValidationHost');
      }, 200);
    });
  });
})();
