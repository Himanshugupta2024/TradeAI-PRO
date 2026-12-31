/* ============================================================================
   TradeAI PRO — Session Radar UI (Time-Aware Cross-Market Scanner, Paper-Only)
   Renders DST-aware open/peak markets at current IST time + manual scan button.
   Safe DOM construction (escapeHtml + data-* delegation; zero inline handlers).
   ========================================================================== */
(function () {
  'use strict';

  const _API = (typeof window !== 'undefined' && typeof window.API === 'string') ? window.API : '';
  let _srInFlight = false;
  let _srCooldownTimer = null;
  let _srCooldownLeft = 0;
  let _srLastData = null;

  function _esc(val) {
    return String(val == null ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _fmtNum(val, market, symbol) {
    const n = Number(val);
    if (!Number.isFinite(n)) return '—';
    const symU = String(symbol || '').toUpperCase();
    if (market === 'FOREX') {
      if (symU.includes('JPY') || symU.endsWith('/INR')) return n >= 20 ? n.toFixed(3) : n.toFixed(4);
      return n.toFixed(5);
    }
    if (market === 'COMMODITY' && symU === 'NATURALGAS') return n.toFixed(3);
    if (n >= 1000) return n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return n >= 1 ? n.toFixed(2) : n.toFixed(4);
  }

  function _statusClass(status) {
    const s = String(status || '').toUpperCase();
    if (s === 'PEAK') return 'is-peak';
    if (s === 'LIVE') return 'is-live';
    if (s === 'OFF_PEAK') return 'is-offpeak';
    return 'is-closed';
  }

  function _statusText(status) {
    const s = String(status || '').toUpperCase();
    if (s === 'OFF_PEAK') return 'OFF-PEAK';
    return s || 'UNKNOWN';
  }

  const _VALID_CRYPTO_TFS = new Set(['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '1d', '1w']);

  function _cleanSymbol(sym) {
    const s = String(sym || '').trim().toUpperCase().replace(/[^A-Z0-9._/-]/g, '');
    return s.length >= 2 && s.length <= 24 ? s : '';
  }

  function _cleanTf(tf) {
    const raw = String(tf || '').trim().toLowerCase().split('/')[0];
    return _VALID_CRYPTO_TFS.has(raw) ? raw : '';
  }

  function _buildCryptoTargetUrl(baseUrl, symbol, tf) {
    const base = (baseUrl && String(baseUrl).startsWith('/crypto')) ? String(baseUrl).split('?')[0] : '/crypto';
    const params = [];
    const cs = _cleanSymbol(symbol);
    const ct = _cleanTf(tf);
    if (cs) params.push(`symbol=${encodeURIComponent(cs)}`);
    if (ct) params.push(`tf=${encodeURIComponent(ct)}`);
    return params.length ? `${base}?${params.join('&')}` : base;
  }

  function _safeNavigate(tab, url, symbol, tf) {
    const safeUrl = String(url || '').trim();
    const safeTab = String(tab || '').trim().toLowerCase();
    if (safeTab === 'crypto' || safeUrl.startsWith('/crypto')) {
      window.location.href = _buildCryptoTargetUrl(safeUrl, symbol, tf);
      return;
    }
    if (['forex', 'commodity', 'overview', 'screener'].includes(safeTab)) {
      if (typeof window.switchTab === 'function') {
        window.switchTab(safeTab === 'screener' ? 'screener' : safeTab);
        return;
      }
      window.location.hash = safeTab;
    }
  }

  function _updateSidebarDots(markets) {
    const map = { CRYPTO: 'navDotCrypto', FOREX: 'navDotForex', COMMODITY: 'navDotCommodity' };
    const found = {};
    (Array.isArray(markets) ? markets : []).forEach((m) => {
      if (m && m.market) found[m.market] = m;
    });
    Object.keys(map).forEach((mkey) => {
      const dot = document.getElementById(map[mkey]);
      if (!dot) return;
      const info = found[mkey];
      dot.className = 'sr-nav-dot';
      if (!info) {
        dot.style.display = 'none';
        dot.title = '';
        return;
      }
      dot.style.display = 'inline-block';
      dot.classList.add(_statusClass(info.status));
      dot.title = `${info.label}: ${_statusText(info.status)} — ${info.session_label || ''}`;
    });
  }

  function _getAdminKey() {
    try {
      if (typeof localStorage !== 'undefined') {
        localStorage.removeItem('tradeai_admin_key');
        localStorage.removeItem('admin_api_key');
      }
    } catch (_) {}
    try {
      const sKey = (typeof sessionStorage !== 'undefined' && (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key'))) || '';
      return sKey.trim();
    } catch (_) {
      return '';
    }
  }

  function _setAdminKey(key) {
    try {
      if (typeof sessionStorage !== 'undefined') sessionStorage.setItem('tradeai_admin_key', String(key || '').trim());
    } catch (_) {}
  }

  function _clearAdminKey() {
    try {
      if (typeof sessionStorage !== 'undefined') sessionStorage.removeItem('tradeai_admin_key');
      if (typeof localStorage !== 'undefined') {
        localStorage.removeItem('tradeai_admin_key');
        localStorage.removeItem('admin_api_key');
      }
    } catch (_) {}
  }

  function _buildAuthBannerHtml(statusCode) {
    const isForbidden = Number(statusCode) === 403;
    const msg = isForbidden
      ? 'Saved operator key was rejected (HTTP 403).'
      : 'Operator key required to trigger a live scan.';
    const clearBtn = isForbidden
      ? ' <button type="button" class="sr-open-btn" data-sr-action="clear-key">Clear Key</button>'
      : '';
    return `<div class="sr-standdown" role="status" data-sr-auth-banner="1"><strong>${_esc(msg)}</strong> Showing cached Session Radar data. <button type="button" class="sr-open-btn" data-sr-action="unlock">Unlock with Operator Key</button>${clearBtn}</div>`;
  }

  function _syncScanButton() {
    const btn = document.getElementById('srScanBtn');
    if (!btn) return;
    if (_srInFlight) {
      btn.disabled = true;
      btn.textContent = 'Scanning…';
      return;
    }
    if (_srCooldownLeft > 0) {
      btn.disabled = true;
      btn.textContent = `Rescan (${_srCooldownLeft}s)`;
      return;
    }
    btn.disabled = false;
    if (_srLastData && _srLastData.scan_requires_admin && !_getAdminKey()) {
      btn.textContent = 'Unlock & Scan';
      btn.title = 'Live scan requires Operator Key (X-Admin-Key)';
      return;
    }
    btn.textContent = 'Scan Open Markets';
    btn.title = 'Run bounded scan of enabled open markets';
  }

  function _startCooldown(sec) {
    if (_srCooldownTimer) {
      clearInterval(_srCooldownTimer);
      _srCooldownTimer = null;
    }
    _srCooldownLeft = Math.max(0, Math.floor(Number(sec) || 0));
    _syncScanButton();
    if (_srCooldownLeft <= 0) return;
    _srCooldownTimer = setInterval(() => {
      _srCooldownLeft -= 1;
      if (_srCooldownLeft <= 0) {
        _srCooldownLeft = 0;
        clearInterval(_srCooldownTimer);
        _srCooldownTimer = null;
      }
      _syncScanButton();
    }, 1000);
  }

  function _renderMarketCards(markets) {
    if (!Array.isArray(markets) || !markets.length) {
      return '<div class="sr-empty-line">No markets enabled in current admin Market Focus settings.</div>';
    }
    return markets.map((m) => {
      const cls = _statusClass(m.status);
      const syms = Array.isArray(m.best_symbols) && m.best_symbols.length
        ? m.best_symbols.join(' · ')
        : '—';
      const delayNote = m.data_delay_note ? _esc(m.data_delay_note) : '';
      const ev = m.event_risk || null;
      const evTitle = ev ? _esc(`${ev.impact || 'HIGH'}: ${ev.title || 'Macro event'}${ev.starts_in_min != null ? ` (${ev.starts_in_min}m)` : ''}`) : '';
      const evHtml = (ev && ev.status === 'EVENT_BLACKOUT')
        ? `<span class="sr-pill is-closed" title="${evTitle}">⛔ BLACKOUT</span>`
        : ((ev && ev.status === 'EVENT_CAUTION')
          ? `<span class="sr-pill is-offpeak" title="${evTitle}">⚠ EVENT</span>`
          : '');
      return (
        `<button type="button" class="sr-mkt-card ${cls}" data-sr-tab="${_esc(m.target_tab)}" data-sr-url="${_esc(m.target_url)}" title="${delayNote}">` +
          `<div class="sr-mkt-top">` +
            `<span class="sr-mkt-name">${_esc(m.label || m.market)}</span>` +
            `<span style="display:inline-flex;align-items:center;gap:4px;">${evHtml}<span class="sr-pill ${cls}">${_esc(_statusText(m.status))}</span></span>` +
          `</div>` +
          `<div class="sr-mkt-sess">${_esc(m.session_label || '')}</div>` +
          `<div class="sr-mkt-syms sr-num">${_esc(syms)}</div>` +
          `<div class="sr-mkt-meta">${_esc(m.sub_note || '')}${m.next_transition ? ` · ${_esc(m.next_transition)}` : ''}</div>` +
        `</button>`
      );
    }).join('');
  }

  function _renderSetupCard(r) {
    const dirCls = r.direction === 'LONG' ? 'is-bull' : (r.direction === 'SHORT' ? 'is-bear' : '');
    const rrTxt = r.rr != null ? `1:${Number(r.rr).toFixed(2)}` : '—';
    const scoreTxt = r.score != null ? Number(r.score).toFixed(0) : '—';
    const badges = Array.isArray(r.badges) ? r.badges : [];
    const intelPills = [];
    if (r.strategy_version) intelPills.push(`<span class="sr-pill is-mkt">${_esc(r.strategy_version)}</span>`);
    if (r.regime && String(r.regime).toUpperCase() !== 'UNKNOWN') intelPills.push(`<span class="sr-pill is-live">${_esc(r.regime)}</span>`);
    if (r.vwap_context) intelPills.push(`<span class="sr-pill is-offpeak">${_esc(r.vwap_context)}</span>`);
    if (r.rel_volume != null) intelPills.push(`<span class="sr-pill is-mkt sr-num">Vol ${_esc(Number(r.rel_volume).toFixed(2))}x</span>`);
    badges.forEach((b) => intelPills.push(`<span class="sr-pill is-offpeak">${_esc(b)}</span>`));
    const badgeHtml = intelPills.length
      ? `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:2px;">${intelPills.join('')}</div>`
      : '';
    const netCostTxt = (r.net_rr != null || r.cost_r != null)
      ? `<div class="sr-setup-nums sr-num">` +
          (r.net_rr != null ? `<span>Net R:R <b>1:${_esc(Number(r.net_rr).toFixed(2))}</b></span>` : '') +
          (r.cost_r != null ? `<span>Cost <b>${_esc(Number(r.cost_r).toFixed(2))}R</b></span>` : '') +
        `</div>`
      : '';
    const dqAgeSec = r.data_quality_summary && r.data_quality_summary.quote_age_seconds != null
      ? Number(r.data_quality_summary.quote_age_seconds)
      : null;
    const ageTxt = r.cache_age_min != null
      ? ` (${r.cache_age_min}m)`
      : (dqAgeSec != null ? ` (${Math.round(dqAgeSec)}s)` : '');
    return (
      `<div class="sr-setup-card">` +
        `<div class="sr-setup-head">` +
          `<div class="sr-setup-id">` +
            `<span class="sr-pill is-mkt">${_esc(r.market)}</span>` +
            `<strong class="sr-setup-sym">${_esc(r.symbol)}</strong>` +
            `<span class="sr-dir ${dirCls}">${_esc(r.direction)}</span>` +
            `<span class="sr-tf sr-num">${_esc(String(r.timeframe || '').toUpperCase())}</span>` +
          `</div>` +
          `<span class="sr-score sr-num" title="Ranking score only — not a calibrated win probability">${_esc(scoreTxt)}</span>` +
        `</div>` +
        badgeHtml +
        `<div class="sr-setup-nums sr-num">` +
          `<span>Entry <b>${_esc(_fmtNum(r.entry, r.market, r.symbol))}</b></span>` +
          `<span>SL <b>${_esc(_fmtNum(r.sl, r.market, r.symbol))}</b></span>` +
          `<span>TP1 <b>${_esc(_fmtNum(r.tp1, r.market, r.symbol))}</b></span>` +
          `<span>R:R <b>${_esc(rrTxt)}</b></span>` +
        `</div>` +
        netCostTxt +
        `<div class="sr-setup-foot">` +
          `<span class="sr-src">${_esc(r.data_source || '')} · ${_esc(r.freshness || '')}${_esc(ageTxt)}</span>` +
          `<button type="button" class="sr-open-btn" data-sr-tab="${_esc(r.target_tab)}" data-sr-url="${_esc(r.target_url)}" data-sr-symbol="${_esc(r.symbol || '')}" data-sr-tf="${_esc(_cleanTf(r.timeframe))}">Open in Terminal →</button>` +
        `</div>` +
      `</div>`
    );
  }

  function _pickWatchCandidates(blocked) {
    if (!Array.isArray(blocked) || !blocked.length) return [];
    const ranked = blocked.slice().sort((a, b) => {
      const aDir = (a && (a.direction === 'LONG' || a.direction === 'SHORT')) ? 1 : 0;
      const bDir = (b && (b.direction === 'LONG' || b.direction === 'SHORT')) ? 1 : 0;
      if (aDir !== bDir) return bDir - aDir;
      const aRrOk = (a && a.rr != null && Number(a.rr) >= 1.5) ? 1 : 0;
      const bRrOk = (b && b.rr != null && Number(b.rr) >= 1.5) ? 1 : 0;
      if (aRrOk !== bRrOk) return bRrOk - aRrOk;
      return Number((b && b.score) || 0) - Number((a && a.score) || 0);
    });
    return ranked.slice(0, 3);
  }

  function _renderWatchCard(r) {
    const dirCls = r.direction === 'LONG' ? 'is-bull' : (r.direction === 'SHORT' ? 'is-bear' : '');
    const rrTxt = r.rr != null ? `1:${Number(r.rr).toFixed(2)}` : '—';
    const whyRaw = Array.isArray(r.reason_codes) && r.reason_codes.length ? String(r.reason_codes[0]) : 'Not yet qualified';
    const whyTxt = whyRaw.length > 110 ? whyRaw.slice(0, 107) + '…' : whyRaw;
    const badges = Array.isArray(r.badges) ? r.badges : [];
    const badgeHtml = badges.length
      ? `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:2px;">${badges.map((b) => `<span class="sr-pill is-offpeak">${_esc(b)}</span>`).join('')}</div>`
      : '';
    const ageTxt = r.cache_age_min != null ? ` · ${r.cache_age_min}m` : '';
    return (
      `<div class="sr-watch-card">` +
        `<div class="sr-setup-head">` +
          `<div class="sr-setup-id">` +
            `<span class="sr-pill is-watch">WATCH ONLY</span>` +
            `<span class="sr-pill is-mkt">${_esc(r.market)}</span>` +
            `<strong class="sr-setup-sym">${_esc(r.symbol)}</strong>` +
            `<span class="sr-dir ${dirCls}">${_esc(r.direction)}</span>` +
          `</div>` +
          `<span class="sr-tf sr-num">${_esc(String(r.timeframe || '').toUpperCase())} · R:R ${_esc(rrTxt)}</span>` +
        `</div>` +
        badgeHtml +
        `<div class="sr-watch-why">${_esc(whyTxt)}</div>` +
        `<div class="sr-setup-foot">` +
          `<span class="sr-src">Not approved · ${_esc(r.data_source || '')}${_esc(ageTxt)}</span>` +
          `<button type="button" class="sr-open-btn" data-sr-tab="${_esc(r.target_tab)}" data-sr-url="${_esc(r.target_url)}" data-sr-symbol="${_esc(r.symbol || '')}" data-sr-tf="${_esc(_cleanTf(r.timeframe))}">Inspect Chart →</button>` +
        `</div>` +
      `</div>`
    );
  }

  function _renderMarketSummary(summary) {
    if (!Array.isArray(summary) || !summary.length) return '';
    const chips = summary.map((m) => {
      const ok = Number(m.approved || 0);
      const scanned = Number(m.scanned || 0);
      const cls = m.error ? 'is-err' : (ok > 0 ? 'is-ok' : 'is-zero');
      let tail = '';
      if (m.error) tail = ' · error';
      else if (ok === 0 && m.top_blocker) tail = ` · ${m.top_blocker}`;
      return `<span class="sr-ms-chip ${cls} sr-num"><b>${_esc(m.label || m.market)}:</b> ${ok}/${scanned} ok${_esc(tail)}</span>`;
    }).join('');
    return `<div class="sr-mkt-summary" aria-label="Per-market scan summary">${chips}</div>`;
  }

  function _renderHealthStrip(data) {
    const sh = data && data.scanner_health && typeof data.scanner_health === 'object' ? data.scanner_health : null;
    const op = data && data.open_paper_trades && typeof data.open_paper_trades === 'object' ? data.open_paper_trades : null;
    if (!sh && !op) return '';
    const chips = [];
    if (op) {
      chips.push(`<span class="sr-ms-chip is-zero sr-num"><b>Open:</b> ${Number(op.total_open || 0)} (P:${Number(op.pending || 0)} A:${Number(op.active || 0)} TP1:${Number(op.tp1_open || 0)})</span>`);
    }
    if (sh) {
      const lockLbl = sh.lock_status === 'busy' ? 'busy' : 'idle';
      chips.push(`<span class="sr-ms-chip ${lockLbl === 'busy' ? 'is-offpeak' : 'is-zero'} sr-num"><b>Lock:</b> ${_esc(lockLbl)}</span>`);
      const qDepth = Number(sh.tg_retry_queue_depth || 0);
      if (qDepth > 0) chips.push(`<span class="sr-ms-chip is-err sr-num"><b>TG retry:</b> ${qDepth}</span>`);
      if (sh.last_success_age_sec != null) {
        const mins = Math.max(0, Math.round(Number(sh.last_success_age_sec) / 60));
        chips.push(`<span class="sr-ms-chip is-zero sr-num"><b>Last OK:</b> ${mins}m ago</span>`);
      }
    }
    return chips.length ? `<div class="sr-mkt-summary" aria-label="Scanner health and open paper trades">${chips.join('')}</div>` : '';
  }

  function _renderAnalyticsHtml(rep) {
    if (!rep || typeof rep !== 'object') return '<div class="sr-empty-line">No analytics available.</div>';
    const ov = rep.overall || {};
    const wrTxt = ov.win_rate_pct != null ? `${Number(ov.win_rate_pct).toFixed(1)}%` : '—';
    const pfTxt = ov.profit_factor != null ? Number(ov.profit_factor).toFixed(2) : '—';
    const expTxt = ov.expectancy_r_full_net != null ? `${Number(ov.expectancy_r_full_net).toFixed(2)}R` : (ov.avg_r != null ? `${Number(ov.avg_r).toFixed(2)}R` : '—');
    const blockers = Array.isArray(rep.top_blockers) ? rep.top_blockers.slice(0, 5) : [];
    const blkHtml = blockers.length
      ? blockers.map((b) => `<span class="sr-ms-chip is-zero sr-num">${_esc(b.reason)}: ${Number(b.count || 0)}</span>`).join('')
      : '<span class="sr-src">No blockers logged yet.</span>';
    return (
      `<div class="sr-mkt-summary">` +
        `<span class="sr-ms-chip is-zero sr-num"><b>Sample:</b> ${_esc(ov.sample_tier || 'INSUFFICIENT_SAMPLE')} (${Number(ov.trades || 0)})</span>` +
        `<span class="sr-ms-chip is-zero sr-num"><b>WR:</b> ${_esc(wrTxt)}</span>` +
        `<span class="sr-ms-chip is-zero sr-num"><b>PF:</b> ${_esc(pfTxt)}</span>` +
        `<span class="sr-ms-chip is-zero sr-num"><b>Exp:</b> ${_esc(expTxt)}</span>` +
        (Number(rep.excluded_unreliable_legacy_count || 0) > 0
          ? `<span class="sr-ms-chip is-offpeak sr-num"><b>Legacy excl:</b> ${Number(rep.excluded_unreliable_legacy_count)}</span>`
          : '') +
      `</div>` +
      `<div class="sr-mkt-summary">${blkHtml}</div>` +
      `<div class="sr-src">Paper-only · Ranking score is NOT a calibrated win probability.</div>`
    );
  }

  function _renderResults(data) {
    const posture = String(data.posture || 'IDLE').toUpperCase();
    const top = Array.isArray(data.top_setups) ? data.top_setups : [];
    const blocked = Array.isArray(data.blocked_setups) ? data.blocked_setups : [];
    const errs = data.errors && typeof data.errors === 'object' ? Object.entries(data.errors) : [];

    let html = _renderHealthStrip(data);
    if (posture !== 'IDLE') {
      html += _renderMarketSummary(data.market_summary);
    }
    if (posture === 'IDLE') {
      html += `<div class="sr-idle-note">Ready — click <b>Scan Open Markets</b> to rank active sessions right now (zero API cost until clicked).</div>`;
    } else if (posture === 'STAND_DOWN' || !top.length) {
      html += `<div class="sr-standdown" role="status"><strong>STAND DOWN</strong> — No high-conviction setup passed R:R ≥ 1.5x &amp; discipline gates right now. Protect capital.</div>`;
      const watch = _pickWatchCandidates(blocked);
      if (watch.length) {
        html += `<div class="sr-watch-wrap"><div class="sr-watch-title">Closest to Watch (Not Approved — Monitor Only)</div><div class="sr-watch-grid">${watch.map(_renderWatchCard).join('')}</div></div>`;
      }
    } else {
      html += `<div class="sr-setups-grid">${top.map(_renderSetupCard).join('')}</div>`;
    }

    if (errs.length) {
      html += `<div class="sr-err-strip">${errs.map(([k, v]) => `<span><b>${_esc(k)}:</b> ${_esc(v)}</span>`).join(' · ')}</div>`;
    }

    if (blocked.length) {
      const items = blocked.map((b) => {
        const why = Array.isArray(b.reason_codes) && b.reason_codes.length ? b.reason_codes.join(' · ') : 'Filtered out';
        const rrB = b.rr != null ? ` · R:R 1:${Number(b.rr).toFixed(2)}` : '';
        return `<div class="sr-blocked-row"><b>${_esc(b.market)}</b> <span class="sr-num">${_esc(b.symbol)}</span> (${_esc(b.direction)}${_esc(rrB)}) — <span class="sr-blocked-why">${_esc(why)}</span></div>`;
      }).join('');
      html += `<details class="sr-blocked"><summary>Watching / Blocked (${blocked.length})</summary><div class="sr-blocked-list">${items}</div></details>`;
    }
    html += `<details class="sr-blocked" data-sr-analytics-details="1"><summary>Performance Lab Summary (Paper-Only)</summary><div class="sr-blocked-list" data-sr-analytics-body="1"><button type="button" class="sr-open-btn" data-sr-action="load-analytics">Load Analytics</button></div></details>`;
    return html;
  }

  function renderSessionRadar(data) {
    _srLastData = data || null;
    const card = document.getElementById('sessionRadarCard');
    if (!card || !data) return;
    _updateSidebarDots(data.markets);

    const clockEl = document.getElementById('srClock');
    if (clockEl) clockEl.textContent = data.ist_clock || data.as_of_ist || '—';

    const metaEl = document.getElementById('srScanMeta');
    if (metaEl) {
      const rg = data.risk_gate && typeof data.risk_gate === 'object' ? data.risk_gate : null;
      const autoTag = rg
        ? (rg.daily_halt_active
          ? ` · Auto-track paused (${Number(rg.consecutive_losses || 0)}/${Number(rg.max_consecutive_losses || 3)} losses, resets ${_esc(rg.resets_at_ist || '00:00 IST')})`
          : (rg.auto_track_enabled ? ' · Auto-track ON' : ' · Auto-track OFF'))
        : '';
      if (data.throttled && data.scanned_at_ist) {
        metaEl.textContent = `Cached (${data.scanned_at_ist}) · cooldown active${autoTag}`;
      } else if (data.scanned_at_ist) {
        metaEl.textContent = `Last scan: ${data.scanned_at_ist}${autoTag}`;
      } else {
        metaEl.textContent = `0-cost session clock · click Scan for setups${autoTag}`;
      }
    }

    const mktsEl = document.getElementById('srMarkets');
    if (mktsEl) mktsEl.innerHTML = _renderMarketCards(data.markets);

    const resEl = document.getElementById('srResults');
    if (resEl) resEl.innerHTML = _renderResults(data);

    if (Number(data.cooldown_remaining_sec) > 0 && !_srCooldownTimer) {
      _startCooldown(Number(data.cooldown_remaining_sec));
    } else {
      _syncScanButton();
    }
  }

  function _bindDelegation() {
    const card = document.getElementById('sessionRadarCard');
    if (!card || card.dataset.srBound === '1') return;
    card.dataset.srBound = '1';
    card.addEventListener('click', (ev) => {
      const actionEl = ev.target && ev.target.closest ? ev.target.closest('[data-sr-action]') : null;
      if (actionEl && card.contains(actionEl)) {
        const act = actionEl.getAttribute('data-sr-action');
        if (act === 'unlock') {
          const entered = typeof window.prompt === 'function'
            ? window.prompt('Enter Operator Key (X-Admin-Key) to trigger a live Session Radar scan:')
            : '';
          if (entered && entered.trim()) {
            _setAdminKey(entered.trim());
            _syncScanButton();
            runSessionRadarScanUi();
          }
        } else if (act === 'clear-key') {
          _clearAdminKey();
          _syncScanButton();
          if (_srLastData) renderSessionRadar(_srLastData);
        } else if (act === 'load-analytics') {
          const bodyEl = card.querySelector ? card.querySelector('[data-sr-analytics-body]') : null;
          if (bodyEl) {
            bodyEl.innerHTML = '<div class="sr-src">Loading Session Radar analytics…</div>';
            fetch(`${_API}/api/session-radar/analytics`, { cache: 'no-store' })
              .then((r) => {
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                return r.json();
              })
              .then((rep) => { bodyEl.innerHTML = _renderAnalyticsHtml(rep); })
              .catch((err) => { bodyEl.innerHTML = `<div class="sr-err-strip">Analytics unavailable (${_esc(err && err.message ? err.message : 'error')}).</div>`; });
          }
        }
        return;
      }
      const target = ev.target && ev.target.closest ? ev.target.closest('[data-sr-tab], [data-sr-url]') : null;
      if (target && card.contains(target)) {
        _safeNavigate(
          target.getAttribute('data-sr-tab'),
          target.getAttribute('data-sr-url'),
          target.getAttribute('data-sr-symbol'),
          target.getAttribute('data-sr-tf')
        );
        return;
      }
      if (ev.target && ev.target.id === 'srScanBtn') {
        runSessionRadarScanUi();
      }
    });
  }

  async function refreshSessionRadar() {
    const card = document.getElementById('sessionRadarCard');
    if (!card) return;
    _bindDelegation();
    try {
      const res = await fetch(`${_API}/api/session-radar`, { cache: 'no-store' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      renderSessionRadar(data);
    } catch (err) {
      const mktsEl = document.getElementById('srMarkets');
      if (mktsEl) mktsEl.innerHTML = '';
      const metaEl = document.getElementById('srScanMeta');
      if (metaEl) metaEl.textContent = 'Backend temporarily unreachable (retrying on next refresh)';
      const resEl = document.getElementById('srResults');
      if (resEl) {
        resEl.innerHTML = `<div class="sr-err-strip">Session Radar unavailable (${_esc(err && err.message ? err.message : 'network error')}). Retry with Scan Open Markets.</div>`;
      }
    }
  }

  async function runSessionRadarScanUi() {
    if (_srInFlight || _srCooldownLeft > 0) return;
    const card = document.getElementById('sessionRadarCard');
    if (!card) return;
    _bindDelegation();
    const resEl = document.getElementById('srResults');
    const cachedHtml = _srLastData ? _renderResults(_srLastData) : '';
    let key = _getAdminKey();
    if (_srLastData && _srLastData.scan_requires_admin && !key) {
      const entered = typeof window.prompt === 'function'
        ? window.prompt('Enter Operator Key (X-Admin-Key) to trigger a live Session Radar scan:')
        : '';
      if (!entered || !entered.trim()) {
        if (resEl) resEl.innerHTML = _buildAuthBannerHtml(401) + cachedHtml;
        _syncScanButton();
        return;
      }
      key = entered.trim();
      _setAdminKey(key);
    }
    _srInFlight = true;
    _syncScanButton();
    if (resEl) {
      resEl.innerHTML = '<div class="sr-skeleton">Scanning enabled open markets (cache-first Forex, bounded RAM)…</div>';
    }
    try {
      const headers = {};
      if (key) headers['X-Admin-Key'] = key;
      const res = await fetch(`${_API}/api/session-radar/scan`, {
        method: 'POST',
        headers,
        cache: 'no-store',
      });
      if (res.status === 401 || res.status === 403) {
        if (resEl) {
          resEl.innerHTML = _buildAuthBannerHtml(res.status) + cachedHtml;
        }
        return;
      }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      renderSessionRadar(data);
      if (Number(data.cooldown_remaining_sec) > 0) _startCooldown(Number(data.cooldown_remaining_sec));
    } catch (err) {
      if (resEl) {
        resEl.innerHTML = `<div class="sr-err-strip">Scan failed (${_esc(err && err.message ? err.message : 'network error')}). Please try again.</div>${cachedHtml}`;
      }
    } finally {
      _srInFlight = false;
      _syncScanButton();
    }
  }

  window.refreshSessionRadar = refreshSessionRadar;
  window.runSessionRadarScanUi = runSessionRadarScanUi;
  window.SessionRadarUI = {
    refreshSessionRadar,
    runSessionRadarScanUi,
    renderSessionRadar,
    _renderMarketCards,
    _renderResults,
    _renderHealthStrip,
    _renderAnalyticsHtml,
    _pickWatchCandidates,
    _buildAuthBannerHtml,
    _getAdminKey,
    _fmtNum,
    _esc,
    _buildCryptoTargetUrl,
    _getLastData: () => _srLastData,
  };

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', refreshSessionRadar);
    } else {
      refreshSessionRadar();
    }
  }
})();
