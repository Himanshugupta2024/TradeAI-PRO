/* TradeAI PRO — OrderBlock & Liquidity Terminal + Manual Trading Journal UI */
(function () {
  'use strict';

  const API_BASE = (window.__TRADEAI_CONFIG__ && window.__TRADEAI_CONFIG__.API_BASE_URL) || '';
  const state = {
    board: null,
    search: '',
    showChoppy: false,
    popupSymbols: [],
    popupIndex: -1,
    popupChart: null,
    journalData: null,
    editingJournalId: null,
    autoRefreshTimer: null,
    lastHoverSym: null,
  };

  function esc(val) {
    return String(val == null ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtNum(v, d = 2) {
    const n = Number(v);
    return Number.isFinite(n) ? n.toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d }) : '—';
  }

  function fmtPct(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    return `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`;
  }

  function cssVar(name, fallback) {
    try {
      const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
      return val || fallback;
    } catch (_) {
      return fallback;
    }
  }

  function rankDeltaHtml(row) {
    if (row.is_new_top10) {
      return '<span class="ob-delta-pill ob-new">NEW T10</span>';
    }
    const d = row.rank_delta;
    if (d == null || d === 0) return '<span class="ob-delta-flat">·</span>';
    if (d > 0) return `<span class="ob-delta-up">▲${d}</span>`;
    return `<span class="ob-delta-dn">▼${Math.abs(d)}</span>`;
  }

  async function apiGet(path) {
    const res = await fetch(`${API_BASE}${path}`, { headers: { Accept: 'application/json' } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function getAdminHeaders() {
    try {
      if (typeof localStorage !== 'undefined') {
        localStorage.removeItem('tradeai_admin_key');
        localStorage.removeItem('admin_api_key');
      }
    } catch (_) {}
    const key = (typeof sessionStorage !== 'undefined' && (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key'))) || '';
    const h = { 'Content-Type': 'application/json', Accept: 'application/json' };
    if (key && key.trim()) h['X-Admin-Key'] = key.trim();
    return h;
  }

  // ── Market X-Ray Dot-Matrix Strip ─────────────────────────────────────────
  function renderMarketXrayCanvas(xray) {
    const canvas = document.getElementById('obMarketXrayCanvas');
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const parentW = canvas.parentElement ? canvas.parentElement.clientWidth : 0;
    const w = Math.max(200, Math.floor(rect.width || parentW || 320));
    const h = Math.max(110, Math.floor(rect.height || 120));
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const bullCol = cssVar('--bull', '#16A34A');
    const bearCol = cssVar('--bear', '#EF4444');
    const mutedCol = cssVar('--text-3', '#6B7B93');
    const borderCol = cssVar('--border-subtle', '#263244');

    ctx.clearRect(0, 0, w, h);
    const midY = h / 2;

    // Baseline 0% axis
    ctx.strokeStyle = borderCol;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(12, midY);
    ctx.lineTo(w - 12, midY);
    ctx.stroke();

    const dots = (xray && Array.isArray(xray.dots)) ? xray.dots : [];
    if (!dots.length) {
      ctx.fillStyle = mutedCol;
      ctx.font = `${w < 400 ? 11 : 12}px Inter, sans-serif`;
      ctx.textAlign = 'center';
      if (w < 420) {
        ctx.fillText('No Market X-Ray snapshot yet.', w / 2, midY - 14);
        ctx.fillText('Click Refresh Board during session.', w / 2, midY + 18);
      } else {
        ctx.fillText('No Market X-Ray snapshot yet — click Refresh Board during/after session.', w / 2, midY - 10);
      }
      return;
    }

    const maxAbs = Math.max(3, ...dots.map(d => Math.abs(Number(d.change_pct || 0))));
    const padX = 16;
    const usableW = Math.max(40, w - padX * 2);
    const step = dots.length > 1 ? usableW / (dots.length - 1) : 0;

    dots.forEach((dot, i) => {
      const chg = Number(dot.change_pct || 0);
      const clamped = Math.max(-maxAbs, Math.min(maxAbs, chg));
      const x = padX + i * step;
      const y = midY - (clamped / maxAbs) * (h * 0.40);
      ctx.fillStyle = dot.side === 'CHOPPY' ? mutedCol : (chg >= 0 ? bullCol : bearCol);
      ctx.beginPath();
      ctx.arc(x, y, dot.side === 'CHOPPY' ? 2.4 : 3.2, 0, Math.PI * 2);
      ctx.fill();
    });

    ctx.fillStyle = mutedCol;
    ctx.font = '10px "JetBrains Mono", monospace';
    ctx.textAlign = 'left';
    ctx.fillText(`+${maxAbs.toFixed(1)}%`, 12, 12);
    ctx.fillText(`0.0%`, 12, midY - 4);
    ctx.fillText(`-${maxAbs.toFixed(1)}%`, 12, h - 6);
  }

  function renderSectorFlow(flow) {
    const el = document.getElementById('obSectorFlowList');
    if (!el) return;
    if (!Array.isArray(flow) || !flow.length) {
      el.innerHTML = '<div class="ob-empty">No sector flow data yet.</div>';
      return;
    }
    const maxAbs = Math.max(0.5, ...flow.map(s => Math.abs(Number(s.avg_strength || 0))));
    el.innerHTML = flow.slice(0, 12).map((sec) => {
      const sVal = Number(sec.avg_strength || 0);
      const pctW = Math.min(100, Math.round((Math.abs(sVal) / maxAbs) * 100));
      const isPos = sVal >= 0;
      return `
        <div class="ob-sector-row">
          <span class="ob-sector-name">${esc(sec.sector)} <small>(${sec.count})</small></span>
          <div class="ob-sector-track">
            <div class="ob-sector-fill ${isPos ? 'bull' : 'bear'}" style="width:${pctW}%"></div>
          </div>
          <span class="ob-num ${isPos ? 'ob-bull' : 'ob-bear'}">${fmtPct(sec.avg_change_pct)}</span>
        </div>
      `;
    }).join('');
  }

  function renderFeaturedPicks(featured) {
    const bullEl = document.getElementById('obFeaturedBull');
    const bearEl = document.getElementById('obFeaturedBear');
    const renderSide = (rows, side) => {
      if (!Array.isArray(rows) || !rows.length) {
        return `<div class="ob-empty">No qualifying ${side.toLowerCase()} picks yet.</div>`;
      }
      return rows.map((r) => `
        <button type="button" class="ob-pick-card ${side === 'BULLISH' ? 'bull' : 'bear'}" data-ob-sym="${esc(r.symbol)}">
          <div class="ob-pick-top">
            <span class="ob-pick-rank">#${r.rank}</span>
            <strong>${esc(r.symbol)}</strong>
            ${rankDeltaHtml(r)}
            <span class="ob-pick-pct ob-num ${Number(r.change_pct) >= 0 ? 'ob-bull' : 'ob-bear'}">${fmtPct(r.change_pct)}</span>
          </div>
          <div class="ob-pick-meta">
            <span>${esc(r.sector || 'Others')}</span>
            <span class="ob-num">LTP ₹${fmtNum(r.ltp)}</span>
            <span class="ob-num">Str ${Number(r.strength_score || 0).toFixed(2)}</span>
          </div>
        </button>
      `).join('');
    };
    if (bullEl) bullEl.innerHTML = renderSide(featured && featured.bullish, 'BULLISH');
    if (bearEl) bearEl.innerHTML = renderSide(featured && featured.bearish, 'BEARISH');
    bindSymbolClicks();
  }

  function renderBoardTable(elId, rows, side) {
    const container = document.getElementById(elId);
    if (!container) return;
    const prevScroll = container.scrollTop;
    const term = state.search.trim().toUpperCase();
    const filtered = (Array.isArray(rows) ? rows : []).filter((r) => {
      if (!term) return true;
      return String(r.symbol || '').toUpperCase().includes(term) || String(r.sector || '').toUpperCase().includes(term);
    });
    if (!filtered.length) {
      container.innerHTML = `<div class="ob-empty">No ${side.toLowerCase()} stocks match current filter.</div>`;
      return;
    }
    container.innerHTML = `
      <table class="ob-table">
        <thead>
          <tr><th>#</th><th>Stock</th><th>Δ</th><th class="r">LTP</th><th class="r">Day %</th><th class="r">Str</th><th class="r">RVOL</th></tr>
        </thead>
        <tbody>
          ${filtered.map((r) => `
            <tr class="ob-row" data-ob-sym="${esc(r.symbol)}">
              <td class="ob-num">${r.rank}</td>
              <td>
                <div class="ob-sym-cell">
                  <strong>${esc(r.symbol)}</strong>
                  <small>${esc(r.sector || '')}${r.event_risk === 'HIGH_RISK' ? ' · ⚠ Event' : ''}${r.corporate_action_flagged ? ' · CA' : ''}</small>
                </div>
              </td>
              <td>${rankDeltaHtml(r)}</td>
              <td class="r ob-num">₹${fmtNum(r.ltp)}</td>
              <td class="r ob-num ${Number(r.change_pct) >= 0 ? 'ob-bull' : 'ob-bear'}">${fmtPct(r.change_pct)}</td>
              <td class="r ob-num">${Number(r.strength_score || 0).toFixed(2)}</td>
              <td class="r ob-num">${Number(r.rvol || 1).toFixed(1)}x</td>
            </tr>
          `).join('')}
        </tbody>
      </table>
    `;
    container.scrollTop = prevScroll;
    bindSymbolClicks();
  }

  function bindSymbolClicks() {
    document.querySelectorAll('[data-ob-sym]').forEach((el) => {
      if (el._obBound) return;
      el._obBound = true;
      el.addEventListener('click', () => {
        const sym = el.getAttribute('data-ob-sym');
        if (sym) openOrderBlockPopup(sym);
      });
      if (window.matchMedia && window.matchMedia('(hover: hover)').matches && el.classList.contains('ob-pick-card')) {
        el.addEventListener('mouseenter', () => {
          const sym = el.getAttribute('data-ob-sym');
          if (sym && sym !== state.lastHoverSym) {
            state.lastHoverSym = sym;
            el.title = `Click to open ${sym} completed-5m Order Block chart & secondary levels`;
          }
        });
      }
    });
  }

  function renderOrderBlockBoard(data) {
    state.board = data;
    const sessBadge = document.getElementById('obSessionBadge');
    const oiBadge = document.getElementById('obOiModeBadge');
    const metaEl = document.getElementById('obBoardMeta');
    const countsEl = document.getElementById('obXrayCounts');
    const leadEl = document.getElementById('obLeadingSectors');
    const lagEl = document.getElementById('obLaggingSectors');

    if (sessBadge) {
      sessBadge.textContent = data.session_status || 'STANDBY';
      sessBadge.className = `ob-badge ${data.is_live ? 'bull' : 'warn'}`;
    }
    if (oiBadge) {
      const mode = data.oi_mode || 'PRICE_VOLUME_ONLY';
      oiBadge.textContent = mode === 'LIVE_OI' ? 'OI: Live Box C' : (mode === 'CACHED_OI' ? 'OI: Cached Box C' : 'OI: Unavailable (Price-Volume Mode)');
      oiBadge.className = `ob-badge ${mode === 'LIVE_OI' ? 'bull' : 'muted'}`;
    }
    if (metaEl) {
      const ts = data.updated_at ? new Date(data.updated_at).toLocaleTimeString('en-IN') : '—';
      metaEl.textContent = `${data.total_scanned || 0} scanned · Updated ${ts}`;
    }

    const xray = data.market_xray || {};
    if (countsEl) {
      countsEl.innerHTML = `<span class="ob-bull">▲ ${xray.bullish_count || 0} Up</span> · <span class="ob-bear">▼ ${xray.bearish_count || 0} Down</span> · <span>Choppy: ${xray.choppy_count || 0}</span> · <span class="ob-num">Breadth ${Number(xray.breadth_pct || 0).toFixed(1)}%</span>`;
    }
    if (leadEl) {
      leadEl.textContent = (xray.leading_sectors || []).map(s => `${s.sector} ${fmtPct(s.avg_change_pct)}`).join(' · ') || '—';
    }
    if (lagEl) {
      lagEl.textContent = (xray.lagging_sectors || []).map(s => `${s.sector} ${fmtPct(s.avg_change_pct)}`).join(' · ') || '—';
    }

    state.popupSymbols = [
      ...(data.bullish_board || []).map(r => r.symbol),
      ...(data.bearish_board || []).map(r => r.symbol),
    ].filter((v, i, a) => a.indexOf(v) === i);

    renderMarketXrayCanvas(xray);
    renderFeaturedPicks(data.featured_picks || {});
    renderSectorFlow(data.sector_flow || []);
    renderBoardTable('obBullBoard', data.bullish_board || [], 'BULLISH');
    renderBoardTable('obBearBoard', data.bearish_board || [], 'BEARISH');
  }

  window.loadOrderBlockTab = async function (autoPopulate = false) {
    try {
      const data = await apiGet(`/api/orderblock/board${autoPopulate ? '?auto_populate=true' : ''}`);
      renderOrderBlockBoard(data);
    } catch (err) {
      const metaEl = document.getElementById('obBoardMeta');
      if (metaEl) metaEl.textContent = `Board unavailable: ${err.message}`;
    }
    const searchEl = document.getElementById('obSearchInput');
    if (searchEl && !searchEl._obBound) {
      searchEl._obBound = true;
      searchEl.addEventListener('input', (e) => {
        state.search = e.target.value || '';
        if (state.board) {
          renderBoardTable('obBullBoard', state.board.bullish_board || [], 'BULLISH');
          renderBoardTable('obBearBoard', state.board.bearish_board || [], 'BEARISH');
        }
      });
    }
    if (!state.autoRefreshTimer) {
      state.autoRefreshTimer = setInterval(() => {
        const panel = document.getElementById('orderblockTab');
        if (panel && panel.classList.contains('active') && state.board && state.board.is_live) {
          window.loadOrderBlockTab(false);
        }
      }, 60_000);
    }
  };

  window.refreshOrderBlockBoard = async function () {
    const btn = document.getElementById('obRefreshBtn');
    if (btn) btn.disabled = true;
    try {
      const res = await fetch(`${API_BASE}/api/orderblock/refresh?force_scan=true`, {
        method: 'POST',
        headers: getAdminHeaders(),
      });
      if (res.status === 401 || res.status === 403) {
        await window.loadOrderBlockTab(true);
      } else if (res.ok) {
        renderOrderBlockBoard(await res.json());
      } else {
        await window.loadOrderBlockTab(false);
      }
    } catch (_) {
      await window.loadOrderBlockTab(false);
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  // ── 10-Second Popup / Mobile Sheet + Session-Replay Canvas Chart ──────────
  function renderPopupChartCanvas(d) {
    const canvas = document.getElementById('obPopupCanvas');
    if (!canvas) return;
    const candles = Array.isArray(d.candles) ? d.candles : [];
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(280, Math.floor(rect.width || 620));
    const h = Math.max(220, Math.floor(rect.height || 260));
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const bullCol = cssVar('--bull', '#16A34A');
    const bearCol = cssVar('--bear', '#EF4444');
    const accentCol = cssVar('--accent-brand', '#2962FF');
    const warnCol = cssVar('--warn', '#F59E0B');
    const mutedCol = cssVar('--text-3', '#6B7B93');

    ctx.clearRect(0, 0, w, h);
    if (!candles.length) {
      ctx.fillStyle = mutedCol;
      ctx.font = '12px Inter, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(d.reason || 'No completed 5m bars available.', w / 2, h / 2);
      return;
    }

    const prices = candles.flatMap(c => [Number(c.h), Number(c.l)]);
    if (d.active_setup) {
      prices.push(Number(d.active_setup.ob_low), Number(d.active_setup.ob_high), Number(d.active_setup.primary_target));
    }
    (d.secondary_levels || []).forEach(lv => prices.push(Number(lv.level)));
    const pMin = Math.min(...prices.filter(Number.isFinite));
    const pMax = Math.max(...prices.filter(Number.isFinite));
    const padP = Math.max((pMax - pMin) * 0.08, pMin * 0.002);
    const lo = pMin - padP;
    const hi = pMax + padP;
    const padL = 8, padR = 58, padT = 10, padB = 18;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const yOf = (p) => padT + ((hi - p) / Math.max(1e-9, hi - lo)) * plotH;
    const xOf = (idx) => padL + ((idx + 0.5) / candles.length) * plotW;
    const tsIndex = new Map(candles.map((c, i) => [c.t, i]));

    const _drawObChip = (txt, x, y, fg, align = 'left') => {
      ctx.font = 'bold 9px "JetBrains Mono", monospace';
      const tw = ctx.measureText(txt).width;
      const bx = align === 'right' ? x - tw - 6 : x;
      ctx.fillStyle = cssVar('--surface-1', '#111827');
      ctx.fillRect(bx, y - 9.5, tw + 6, 12);
      ctx.fillStyle = fg;
      ctx.textAlign = 'left';
      ctx.fillText(txt, bx + 3, y);
    };
    const rightMarginLabels = [];

    // #1 SMC Dealing Range: PREMIUM (top 50%) / DISCOUNT (bottom 50%) + EQ 50% line
    if (d.dealing_range && Number.isFinite(Number(d.dealing_range.equilibrium))) {
      const dr = d.dealing_range;
      const yHigh = yOf(Number(dr.range_high));
      const yEq = yOf(Number(dr.equilibrium));
      const yLow = yOf(Number(dr.range_low));
      ctx.fillStyle = 'rgba(244,63,94,0.065)';
      ctx.fillRect(padL, yHigh, plotW, Math.max(0, yEq - yHigh));
      ctx.fillStyle = 'rgba(16,185,129,0.065)';
      ctx.fillRect(padL, yEq, plotW, Math.max(0, yLow - yEq));
      ctx.strokeStyle = 'rgba(148,163,184,0.32)';
      ctx.setLineDash([3, 4]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, yEq);
      ctx.lineTo(w - padR, yEq);
      ctx.stroke();
      ctx.setLineDash([]);
      _drawObChip('PREMIUM', padL + 5, Math.max(padT + 11, yHigh + 12), 'rgba(244,63,94,0.88)', 'left');
      _drawObChip('DISCOUNT', padL + 5, Math.min(h - padB - 4, yLow - 4), 'rgba(16,185,129,0.88)', 'left');
      rightMarginLabels.push({ desiredY: yEq + 3, text: 'EQ 50%', col: mutedCol });
    }

    // Draw historical session OB zones over their own time segment (label active OB)
    (d.session_zones || []).forEach((z) => {
      const i0 = tsIndex.has(z.start_ts) ? tsIndex.get(z.start_ts) : 0;
      const i1 = tsIndex.has(z.end_ts) ? tsIndex.get(z.end_ts) : (candles.length - 1);
      const x0 = xOf(Math.min(i0, i1));
      const x1 = xOf(Math.max(i0, i1));
      const yTop = yOf(Number(z.ob_high));
      const yBot = yOf(Number(z.ob_low));
      ctx.fillStyle = z.direction === 'BULLISH'
        ? (z.is_active ? 'rgba(16,185,129,0.24)' : 'rgba(16,185,129,0.08)')
        : (z.is_active ? 'rgba(244,63,94,0.24)' : 'rgba(244,63,94,0.08)');
      ctx.fillRect(x0, yTop, Math.max(4, x1 - x0), Math.max(2, yBot - yTop));
      if (z.is_active) {
        ctx.strokeStyle = z.direction === 'BULLISH' ? bullCol : bearCol;
        ctx.lineWidth = 1;
        ctx.strokeRect(x0, yTop, Math.max(4, x1 - x0), Math.max(2, yBot - yTop));
        ctx.fillStyle = z.direction === 'BULLISH' ? bullCol : bearCol;
        ctx.font = 'bold 9px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        ctx.fillText(z.direction === 'BULLISH' ? 'Bullish OB' : 'Bearish OB', x0 + 3, Math.max(padT + 10, yTop - 3));
      }
    });

    // Draw unfilled / filled Fair Value Gaps (FVG) + up to 3 labels on unfilled gaps
    let fvgLabelCount = 0;
    (d.fvg_zones || []).forEach((f) => {
      const i0 = tsIndex.has(f.start_ts) ? tsIndex.get(f.start_ts) : 0;
      const i1 = tsIndex.has(f.end_ts) ? tsIndex.get(f.end_ts) : (candles.length - 1);
      const x0 = xOf(Math.min(i0, i1));
      const x1 = xOf(Math.max(i0, i1));
      const yTop = yOf(Number(f.fvg_high));
      const yBot = yOf(Number(f.fvg_low));
      ctx.fillStyle = f.direction === 'BULLISH'
        ? (f.filled ? 'rgba(56,189,248,0.04)' : 'rgba(56,189,248,0.14)')
        : (f.filled ? 'rgba(251,191,36,0.04)' : 'rgba(251,191,36,0.14)');
      ctx.fillRect(x0, yTop, Math.max(4, x1 - x0), Math.max(2, yBot - yTop));
      if (!f.filled && fvgLabelCount < 3) {
        ctx.fillStyle = f.direction === 'BULLISH' ? 'rgba(56,189,248,0.9)' : 'rgba(251,191,36,0.9)';
        ctx.font = 'bold 8.5px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        ctx.fillText('FVG', x0 + 2, (yTop + yBot) / 2 + 3);
        fvgLabelCount += 1;
      }
    });

    // Equal High / Equal Low (EQH / EQL) liquidity lines + labels
    ctx.setLineDash([2, 3]);
    ctx.lineWidth = 1;
    (d.liquidity_levels || []).forEach((lv) => {
      if (lv.kind !== 'EQUAL_HIGH_LIQ' && lv.kind !== 'EQUAL_LOW_LIQ') return;
      const yL = yOf(Number(lv.level));
      ctx.strokeStyle = lv.kind === 'EQUAL_HIGH_LIQ' ? 'rgba(56,189,248,0.65)' : 'rgba(34,211,238,0.65)';
      ctx.beginPath();
      ctx.moveTo(padL, yL);
      ctx.lineTo(w - padR, yL);
      ctx.stroke();
      ctx.fillStyle = accentCol;
      ctx.font = 'bold 9px "JetBrains Mono", monospace';
      ctx.textAlign = 'right';
      ctx.fillText(lv.kind === 'EQUAL_HIGH_LIQ' ? 'EQH' : 'EQL', w - padR - 4, yL - 3);
    });
    ctx.setLineDash([]);

    // Last 2 structural break markers (BOS / CHoCH)
    (d.structure_events || []).slice(-2).forEach((ev) => {
      const idx = tsIndex.has(ev.ts) ? tsIndex.get(ev.ts) : -1;
      if (idx < 0) return;
      const xE = xOf(idx);
      const yE = yOf(Number(ev.price));
      const isChoch = String(ev.type || '').toUpperCase() === 'CHOCH';
      const col = isChoch ? accentCol : warnCol;
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(Math.max(padL, xE - 28), yE);
      ctx.lineTo(Math.min(w - padR, xE + 10), yE);
      ctx.stroke();
      ctx.fillStyle = col;
      ctx.font = 'bold 9px "JetBrains Mono", monospace';
      ctx.textAlign = 'left';
      ctx.fillText(isChoch ? 'CHoCH' : 'BOS', Math.max(padL + 2, xE - 28), yE - 3);
    });

    // Volume Profile POC / VAH / VAL guide lines
    if (d.volume_profile && d.volume_profile.poc) {
      const vp = d.volume_profile;
      const yPoc = yOf(Number(vp.poc));
      ctx.strokeStyle = 'rgba(167,139,250,0.75)';
      ctx.setLineDash([2, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, yPoc);
      ctx.lineTo(w - padR, yPoc);
      ctx.stroke();
      ctx.setLineDash([]);
      rightMarginLabels.push({ desiredY: yPoc + 3, text: 'POC', col: 'rgba(167,139,250,0.95)' });
    }

    // Secondary levels behind active setup (up to 3 dashed lines)
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1;
    (d.secondary_levels || []).slice(0, 3).forEach((lv) => {
      const y = yOf(Number(lv.level));
      ctx.strokeStyle = mutedCol;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
    });
    ctx.setLineDash([]);

    // VWAP line
    if (d.vwap) {
      const y = yOf(Number(d.vwap));
      ctx.strokeStyle = warnCol;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      rightMarginLabels.push({ desiredY: y + 3, text: 'VWAP', col: warnCol });
    }

    // Active setup Z + Target labels
    if (d.active_setup) {
      const s = d.active_setup;
      const yZ = yOf(Number(s.z_level));
      ctx.strokeStyle = accentCol;
      ctx.beginPath();
      ctx.moveTo(padL, yZ);
      ctx.lineTo(w - padR, yZ);
      ctx.stroke();
      rightMarginLabels.push({ desiredY: yZ + 3, text: `Z ${fmtNum(s.z_level, 1)}`, col: accentCol });

      const yT = yOf(Number(s.primary_target));
      ctx.strokeStyle = bullCol;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, yT);
      ctx.lineTo(w - padR, yT);
      ctx.stroke();
      ctx.setLineDash([]);
      rightMarginLabels.push({ desiredY: yT + 3, text: `T ${fmtNum(s.primary_target, 1)}`, col: bullCol });
    }

    // Collision-free vertical stacking for right-margin labels (EQ 50%, POC, VWAP, Z, T)
    if (rightMarginLabels.length) {
      rightMarginLabels.sort((a, b) => a.desiredY - b.desiredY);
      const minGap = 12;
      const minY = padT + 10;
      const maxY = h - padB - 2;
      for (let i = 0; i < rightMarginLabels.length; i++) {
        const it = rightMarginLabels[i];
        it.y = Math.max(minY, Math.min(maxY, it.desiredY));
        if (i > 0 && it.y < rightMarginLabels[i - 1].y + minGap) {
          it.y = rightMarginLabels[i - 1].y + minGap;
        }
      }
      if (rightMarginLabels[rightMarginLabels.length - 1].y > maxY) {
        rightMarginLabels[rightMarginLabels.length - 1].y = maxY;
        for (let i = rightMarginLabels.length - 2; i >= 0; i--) {
          if (rightMarginLabels[i].y > rightMarginLabels[i + 1].y - minGap) {
            rightMarginLabels[i].y = Math.max(minY, rightMarginLabels[i + 1].y - minGap);
          }
        }
      }
      ctx.font = 'bold 9.5px "JetBrains Mono", monospace';
      ctx.textAlign = 'left';
      for (const it of rightMarginLabels) {
        ctx.fillStyle = it.col;
        ctx.fillText(it.text, w - padR + 4, it.y);
      }
    }

    // Candles
    const barW = Math.max(2, Math.min(8, (plotW / candles.length) * 0.65));
    candles.forEach((c, i) => {
      const x = xOf(i);
      const isUp = Number(c.c) >= Number(c.o);
      ctx.strokeStyle = isUp ? bullCol : bearCol;
      ctx.fillStyle = isUp ? bullCol : bearCol;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, yOf(Number(c.h)));
      ctx.lineTo(x, yOf(Number(c.l)));
      ctx.stroke();
      const yO = yOf(Number(c.o));
      const yC = yOf(Number(c.c));
      ctx.fillRect(x - barW / 2, Math.min(yO, yC), barW, Math.max(1.5, Math.abs(yC - yO)));
    });
  }

  window.openOrderBlockPopup = async function (symbol) {
    const clean = String(symbol || '').trim().toUpperCase().replace('.NS', '');
    const modal = document.getElementById('orderBlockPopup');
    if (!modal) return;
    modal.style.display = 'flex';
    const idx = state.popupSymbols.indexOf(clean);
    state.popupIndex = idx >= 0 ? idx : state.popupIndex;

    const titleEl = document.getElementById('obPopupTitle');
    const metricsEl = document.getElementById('obPopupMetrics');
    if (titleEl) titleEl.textContent = `${clean} — Loading completed-5m OB chart...`;
    if (metricsEl) metricsEl.innerHTML = '';

    try {
      const d = await apiGet(`/api/orderblock/chart/${encodeURIComponent(clean)}`);
      state.popupChart = d;
      if (titleEl) titleEl.textContent = `${d.symbol} · ${d.sector || 'NSE'} ${d.rank ? `· #${d.rank} (${d.percentile}%)` : ''}`;
      const s = d.active_setup;
      const vp = d.volume_profile;
      const openFvgs = (d.fvg_zones || []).filter(f => !f.filled).length;
      const structLabel = d.last_structure_event
        ? `${d.last_structure_event.type} · ${d.last_structure_event.direction}`
        : (d.market_structure || 'NONE');
      const items = [
        ['PICK / RULE', d.pick_rule || d.status],
        ['STRUCTURE', structLabel],
        ['OB ZONE', s ? `₹${fmtNum(s.ob_low)}–₹${fmtNum(s.ob_high)}` : 'NO SETUP'],
        ['Z LEVEL', s ? `₹${fmtNum(s.z_level)}` : '—'],
        [s ? `INVALID (${s.invalidation_label})` : 'S1/R1', s ? `₹${fmtNum(s.invalidation)}` : '—'],
        ['TARGET', s ? `₹${fmtNum(s.primary_target)}` : '—'],
        ['R:R', s ? `${Number(s.risk_reward).toFixed(2)}x` : '—'],
        ['VWAP', d.vwap ? `₹${fmtNum(d.vwap)}` : '—'],
        ['POC / VA', vp ? `₹${fmtNum(vp.poc)} (${fmtNum(vp.val, 1)}–${fmtNum(vp.vah, 1)})` : '—'],
        ['OPEN FVG', `${openFvgs} / ${(d.fvg_zones || []).length}`],
        ['OI MODE', d.oi_mode || 'PRICE_VOLUME_ONLY'],
        ['EVENT RISK', d.event_risk || 'NORMAL'],
      ];
      if (metricsEl) {
        metricsEl.innerHTML = items.map(([k, v]) => `
          <div class="ob-metric-box">
            <span>${esc(k)}</span>
            <strong class="ob-num">${esc(v)}</strong>
          </div>
        `).join('');
      }
      renderPopupChartCanvas(d);
    } catch (err) {
      if (titleEl) titleEl.textContent = `${clean} — Failed to load chart (${err.message})`;
    }
  };

  window.closeOrderBlockPopup = function () {
    const modal = document.getElementById('orderBlockPopup');
    if (modal) modal.style.display = 'none';
  };

  window.stepOrderBlockPopup = function (dir) {
    if (!state.popupSymbols.length) return;
    const len = state.popupSymbols.length;
    const nextIdx = (state.popupIndex + dir + len) % len;
    state.popupIndex = nextIdx;
    window.openOrderBlockPopup(state.popupSymbols[nextIdx]);
  };

  window.toggleObPlaybook = function (open) {
    const el = document.getElementById('obPlaybookModal');
    if (el) el.style.display = open ? 'flex' : 'none';
  };

  // ── Manual Trading Journal & P&L Calendar Heatmap ─────────────────────────
  function renderJournalHeatmap(heatmap) {
    const el = document.getElementById('journalHeatmapGrid');
    if (!el) return;
    const keys = Object.keys(heatmap || {}).sort().slice(-35);
    if (!keys.length) {
      el.innerHTML = '<div class="ob-empty">Log a trade or import closed paper trades to populate the P&L calendar heatmap.</div>';
      return;
    }
    const maxAbs = Math.max(100, ...keys.map(k => Math.abs(Number(heatmap[k].pnl_inr || 0))));
    el.innerHTML = keys.map((day) => {
      const slot = heatmap[day];
      const pnl = Number(slot.pnl_inr || 0);
      const alpha = Math.min(0.85, 0.18 + (Math.abs(pnl) / maxAbs) * 0.67).toFixed(2);
      const bg = pnl >= 0 ? `rgba(16,185,129,${alpha})` : `rgba(244,63,94,${alpha})`;
      return `<div class="ob-hm-cell" style="background:${bg}" title="${esc(day)}: ₹${fmtNum(pnl)} (${slot.trades} trades)"><small>${esc(day.slice(5))}</small><span class="ob-num">${pnl >= 0 ? '+' : ''}₹${Math.round(pnl)}</span></div>`;
    }).join('');
  }

  function renderJournalBreakdown(elId, rows, keyField) {
    const el = document.getElementById(elId);
    if (!el) return;
    if (!Array.isArray(rows) || !rows.length) {
      el.innerHTML = '<div class="ob-empty">No entries yet.</div>';
      return;
    }
    el.innerHTML = `<table class="ob-table"><thead><tr><th>Tag</th><th class="r">Trades</th><th class="r">Win %</th><th class="r">P&amp;L</th></tr></thead><tbody>` +
      rows.map((r) => `<tr><td>${esc(r[keyField])}</td><td class="r ob-num">${r.trades}</td><td class="r ob-num">${Number(r.win_rate_pct).toFixed(1)}%</td><td class="r ob-num ${Number(r.total_pnl_inr) >= 0 ? 'ob-bull' : 'ob-bear'}">₹${fmtNum(r.total_pnl_inr)}</td></tr>`).join('') +
      '</tbody></table>';
  }

  window.loadJournalTab = async function () {
    const fFrom = (document.getElementById('jFilterFrom') || {}).value || '';
    const fTo = (document.getElementById('jFilterTo') || {}).value || '';
    const fSetup = (document.getElementById('jFilterSetup') || {}).value || '';
    const fHabit = (document.getElementById('jFilterHabit') || {}).value || '';
    const fMistake = (document.getElementById('jFilterMistake') || {}).value || '';
    const qs = new URLSearchParams();
    if (fFrom) qs.set('from_date', fFrom);
    if (fTo) qs.set('to_date', fTo);
    if (fSetup) qs.set('setup_tag', fSetup);
    if (fHabit) qs.set('habit_tag', fHabit);
    if (fMistake) qs.set('mistake_tag', fMistake);

    try {
      const data = await apiGet(`/api/journal${qs.toString() ? '?' + qs.toString() : ''}`);
      state.journalData = data;
      const sum = data.summary || {};
      const sEl = document.getElementById('journalSummaryLine');
      const costNote = Number(sum.gross_only_count || 0) > 0 ? ` · ${sum.gross_only_count} gross-only` : '';
      if (sEl) sEl.textContent = `${sum.total_trades || 0} trades · Win Rate ${Number(sum.win_rate_pct || 0).toFixed(1)}% · Net ₹${fmtNum(sum.total_net_pnl_inr ?? sum.total_pnl_inr ?? 0)} (Fees ₹${fmtNum(sum.total_fees_inr || 0)} · Slip ₹${fmtNum(sum.total_slippage_inr || 0)})${costNote}`;
      renderJournalHeatmap(sum.calendar_heatmap || {});
      renderJournalBreakdown('journalSetupTable', sum.pnl_by_setup || [], 'setup_tag');
      renderJournalBreakdown('journalHabitTable', sum.pnl_by_habit || [], 'habit_tag');
      renderJournalBreakdown('journalMistakeTable', sum.pnl_by_mistake || [], 'mistake_tag');

      const tbody = document.getElementById('journalEntriesBody');
      if (tbody) {
        const rows = Array.isArray(data.entries) ? data.entries : [];
        tbody.innerHTML = rows.length ? rows.map((e) => {
          const feesTxt = e.fees_inr != null ? `₹${fmtNum(e.fees_inr)}` : '—';
          const slipTxt = e.slippage_inr != null ? `₹${fmtNum(e.slippage_inr)}` : '—';
          const costBadge = e.cost_status === 'GROSS_ONLY' ? '<br><small style="color:var(--warn,#f59e0b);">GROSS_ONLY</small>' : '';
          const symU = String(e.symbol || '').toUpperCase();
          const isInrPair = symU.endsWith('/INR') || symU.endsWith('_INR');
          const isUsdQuote = !isInrPair && (
            symU.endsWith('USDT') || symU.includes('/USDT') || symU.endsWith('/USD') || symU.endsWith('_USD')
            || ['EUR/USD', 'GBP/USD', 'USD/JPY', 'AUD/USD', 'USD/CAD', 'XAU/USD', 'XAG/USD',
                'GOLD', 'SILVER', 'CRUDEOIL', 'BRENT', 'NATURALGAS', 'COPPER'].includes(symU)
          );
          const pxSym = isUsdQuote ? '$' : '₹';
          const pxDec = isUsdQuote && Math.abs(Number(e.entry_price || 0)) > 0 && Math.abs(Number(e.entry_price || 0)) < 10 ? 4 : 2;
          return `
          <tr>
            <td><strong>${esc(e.symbol)}</strong><br><small>${esc(e.source)}</small></td>
            <td>${esc(e.direction)}</td>
            <td class="ob-num">${esc(e.entry_date)} → ${esc(e.exit_date)} <small>(${e.holding_days}d)</small></td>
            <td class="r ob-num">${e.quantity}</td>
            <td class="r ob-num">${pxSym}${fmtNum(e.entry_price, pxDec)} → ${pxSym}${fmtNum(e.exit_price, pxDec)}</td>
            <td class="r ob-num">${feesTxt} / ${slipTxt}${costBadge}</td>
            <td class="r ob-num ${Number(e.net_pnl_inr ?? e.pnl_inr) >= 0 ? 'ob-bull' : 'ob-bear'}">₹${fmtNum(e.net_pnl_inr ?? e.pnl_inr)}</td>
            <td>${esc(e.setup_tag)} / ${esc(e.habit_tag)}<br><small>${esc(e.mistake_tag || 'NONE')}</small></td>
            <td class="r"><button type="button" class="ob-mini-btn" onclick="deleteJournalEntryUi(${e.id})">✕</button></td>
          </tr>
        `;
        }).join('') : '<tr><td colspan="9" class="ob-empty">No journal entries match the selected filters.</td></tr>';
      }
    } catch (err) {
      const sEl = document.getElementById('journalSummaryLine');
      if (sEl) sEl.textContent = `Journal load error: ${err.message}`;
    }
  };

  window.submitJournalEntry = async function (evt) {
    if (evt && evt.preventDefault) evt.preventDefault();
    const statusEl = document.getElementById('jFormStatus');
    const payload = {
      symbol: (document.getElementById('jSymbol').value || '').trim().toUpperCase(),
      direction: document.getElementById('jDirection').value,
      quantity: Number(document.getElementById('jQty').value || 1),
      entry_price: Number(document.getElementById('jEntry').value || 0),
      exit_price: Number(document.getElementById('jExit').value || 0),
      entry_date: document.getElementById('jFromDate').value || undefined,
      exit_date: document.getElementById('jToDate').value || undefined,
      setup_tag: document.getElementById('jSetupTag').value || 'GENERAL',
      habit_tag: document.getElementById('jHabitTag').value || 'DISCIPLINED',
      mistake_tag: (document.getElementById('jMistakeTag') || {}).value || 'NONE',
      fees_inr: (document.getElementById('jFeesInr') || {}).value !== '' ? Number(document.getElementById('jFeesInr').value) : null,
      slippage_inr: (document.getElementById('jSlippageInr') || {}).value !== '' ? Number(document.getElementById('jSlippageInr').value) : null,
      notes: document.getElementById('jNotes').value || '',
    };
    try {
      const res = await fetch(`${API_BASE}/api/journal`, {
        method: 'POST',
        headers: getAdminHeaders(),
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        if (statusEl) statusEl.textContent = `Save blocked (${res.status}): ${body.detail || 'Admin key required'}`;
        return;
      }
      if (statusEl) statusEl.textContent = 'Entry saved.';
      evt.target.reset();
      await window.loadJournalTab();
    } catch (err) {
      if (statusEl) statusEl.textContent = `Save error: ${err.message}`;
    }
  };

  window.deleteJournalEntryUi = async function (id) {
    const res = await fetch(`${API_BASE}/api/journal/${id}`, { method: 'DELETE', headers: getAdminHeaders() });
    if (res.ok) await window.loadJournalTab();
  };

  window.importPaperTradesUi = async function () {
    const statusEl = document.getElementById('jFormStatus');
    const res = await fetch(`${API_BASE}/api/journal/import-paper`, { method: 'POST', headers: getAdminHeaders() });
    if (res.ok) {
      const data = await res.json();
      if (statusEl) statusEl.textContent = `Imported ${data.imported_count || 0} closed paper trade(s).`;
      await window.loadJournalTab();
    } else if (statusEl) {
      statusEl.textContent = `Import blocked (${res.status}): Admin key required.`;
    }
  };

  window.prefillGatekeeperFromPopup = function () {
    const d = state.popupChart;
    if (!d) return;
    const setVal = (id, v) => { const el = document.getElementById(id); if (el && v != null) el.value = v; };
    const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = Boolean(v); };
    setVal('ptgSymbol', d.symbol || '');
    setVal('ptgMarket', 'FUTURES');
    const s = d.active_setup;
    if (s) {
      setVal('ptgDirection', s.direction === 'BEARISH' ? 'SHORT' : 'LONG');
      setVal('ptgEntry', s.z_level);
      setVal('ptgSl', s.invalidation);
      setVal('ptgTarget', s.primary_target);
      setVal('ptgLtfStruct', (s.structure_event || 'BOS').toUpperCase());
    }
    setChk('ptgOb', Boolean(s));
    setChk('ptgFvg', Array.isArray(d.fvg_zones) && d.fvg_zones.some(f => !f.filled));
    setChk('ptgSweep', Array.isArray(d.liquidity_levels) && d.liquidity_levels.length > 0);
    window.closeOrderBlockPopup();
    const card = document.getElementById('pretradeGatekeeperCard');
    if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  window.evaluatePretradeChecklistUi = async function (evt) {
    if (evt && evt.preventDefault) evt.preventDefault();
    const badge = document.getElementById('ptgVerdictBadge');
    const out = document.getElementById('ptgResultBox');
    const numOrNull = (id) => {
      const el = document.getElementById(id);
      return el && el.value !== '' ? Number(el.value) : null;
    };
    const payload = {
      symbol: (document.getElementById('ptgSymbol').value || '').trim().toUpperCase(),
      market: document.getElementById('ptgMarket').value,
      direction: document.getElementById('ptgDirection').value,
      strategy_mode: document.getElementById('ptgStrategyMode').value,
      regime: document.getElementById('ptgRegime').value,
      htf_trend: document.getElementById('ptgHtfTrend').value,
      ltf_structure_event: document.getElementById('ptgLtfStruct').value,
      entry_price: numOrNull('ptgEntry'),
      stop_loss: numOrNull('ptgSl'),
      target_price: numOrNull('ptgTarget'),
      capital_inr: numOrNull('ptgCapital') || 0,
      estimated_fees_inr: numOrNull('ptgFees') || 0,
      estimated_slippage_inr: numOrNull('ptgSlip') || 0,
      setup_tag: (document.getElementById('ptgSetupTag').value || '').trim(),
      habit_tag: (document.getElementById('ptgHabitTag').value || '').trim(),
      has_ob_zone: Boolean(document.getElementById('ptgOb').checked),
      has_fvg: Boolean(document.getElementById('ptgFvg').checked),
      has_liquidity_sweep: Boolean(document.getElementById('ptgSweep').checked),
      volume_confirmed: Boolean(document.getElementById('ptgVol').checked),
      quote_fresh: Boolean(document.getElementById('ptgFresh').checked),
      oi_mode: (state.popupChart && state.popupChart.oi_mode) || 'PRICE_VOLUME_ONLY',
      auto_enrich: true,
    };
    if (out) out.textContent = 'Evaluating 7-step safety gate…';
    try {
      const res = await fetch(`${API_BASE}/api/checklist/evaluate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      const ok = data.decision === 'APPROVED_PAPER';
      if (badge) {
        badge.textContent = ok ? `APPROVED (PAPER) · ${data.score_pct}%` : `NO_TRADE · ${data.score_pct}%`;
        badge.className = `ob-badge ${ok ? 'bull' : 'bear'}`;
      }
      const rows = (data.steps || []).map((st) => {
        const cls = st.status === 'PASS' ? 'ob-bull' : (st.status === 'FAIL' ? 'ob-bear' : '');
        return `<tr><td class="ob-num">#${st.step}</td><td><strong>${esc(st.title)}</strong></td><td class="${cls}"><strong>${esc(st.status)}</strong></td><td>${esc(st.detail)}</td></tr>`;
      }).join('');
      const r = data.risk_summary || {};
      const simFill = r.simulated_entry_fill ? ` · Est. Fill ${fmtNum(r.simulated_entry_fill.fill_price)}` : '';
      const specInfo = r.contract_spec ? ` · Lot ${r.contract_spec.lot_size} / Tick ${r.contract_spec.tick_size}` : '';
      const allIn = r.all_in_cost_estimate ? ` · All-in ₹${fmtNum(r.all_in_cost_estimate.total_cost)}` : '';
      const meta = `R:R ${r.risk_reward ?? '—'}x (min ${r.min_rr_required}x) · Qty ${r.suggested_qty ?? 0} · Max Risk ₹${fmtNum(r.max_risk_inr || 0)} · Est. Costs ₹${fmtNum(r.estimated_total_cost_inr || 0)}${simFill}${allIn}${specInfo}`;

      // #5 Master Conviction Gauge (0.0 - 10.0) + Component Bars + Param Rail + Confluence Stack
      const steps = Array.isArray(data.steps) ? data.steps : [];
      const score10 = Math.max(0, Math.min(10, Number(data.score_pct || 0) / 10));
      const gaugeColor = ok ? cssVar('--bull', '#16A34A') : (score10 >= 5.5 ? cssVar('--warn', '#F59E0B') : cssVar('--bear', '#EF4444'));
      const arcLen = Math.PI * 56;
      const dashFill = ((score10 / 10) * arcLen).toFixed(1);
      const barsHtml = steps.map((st) => {
        const pct = st.status === 'PASS' ? 100 : (st.status === 'WARN' ? 50 : 12);
        const col = st.status === 'PASS' ? 'var(--bull)' : (st.status === 'WARN' ? 'var(--warn)' : 'var(--bear)');
        const pts = st.status === 'PASS' ? `+${(10 / Math.max(1, steps.length)).toFixed(2)}` : (st.status === 'WARN' ? `+${(5 / Math.max(1, steps.length)).toFixed(2)}` : '0.00');
        return `<div style="display:grid;grid-template-columns:125px 1fr 44px;gap:.45rem;align-items:center;font-size:.7rem;margin-bottom:.28rem;">
          <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text-2);">${esc(st.title)}</span>
          <div style="height:7px;background:var(--surface-2);border-radius:999px;overflow:hidden;"><div style="height:100%;width:${pct}%;background:${col};"></div></div>
          <span class="ob-num" style="text-align:right;color:${col};font-weight:700;">${pts}</span>
        </div>`;
      }).join('');
      const feedNotes = [
        ...(data.blocking_reasons || []).map(x => `<li style="color:var(--bear);">${esc(x)}</li>`),
        ...(data.warnings || []).map(x => `<li style="color:var(--warn);">${esc(x)}</li>`),
      ].join('') || '<li style="color:var(--bull);">All 7 mandatory gates aligned (paper evaluation only).</li>';
      const invLine = payload.direction === 'SHORT' ? `Close above ${payload.stop_loss}` : `Close below ${payload.stop_loss}`;
      const gaugeCard = `
        <div id="masterConvictionCard" style="display:grid;grid-template-columns:180px minmax(220px,1fr) 210px;gap:.85rem;background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:10px;padding:.85rem;margin-bottom:.65rem;align-items:center;">
          <div style="text-align:center;">
            <svg viewBox="0 0 140 86" style="width:140px;height:86px;display:block;margin:0 auto;">
              <path d="M 14 74 A 56 56 0 0 1 126 74" fill="none" stroke="rgba(148,163,184,0.22)" stroke-width="11" stroke-linecap="round"></path>
              <path d="M 14 74 A 56 56 0 0 1 126 74" fill="none" stroke="${gaugeColor}" stroke-width="11" stroke-linecap="round" stroke-dasharray="${dashFill} ${arcLen.toFixed(1)}"></path>
              <text x="70" y="64" text-anchor="middle" fill="${gaugeColor}" font-size="24" font-weight="800" font-family="JetBrains Mono, monospace">${score10.toFixed(1)}</text>
              <text x="70" y="79" text-anchor="middle" fill="#94a3b8" font-size="9" font-family="Inter, sans-serif">/ 10 CONVICTION</text>
            </svg>
            <div style="font-size:.7rem;font-weight:800;margin-top:.2rem;color:${gaugeColor};">${ok ? 'APPROVED (PAPER)' : 'NO_TRADE'}</div>
          </div>
          <div style="min-width:0;">
            <div style="font-size:.68rem;font-weight:700;letter-spacing:.04em;color:var(--text-2);margin-bottom:.4rem;">CONFLUENCE STACK (7-STEP BREAKDOWN)</div>
            ${barsHtml}
          </div>
          <div style="background:var(--surface-1);border:1px solid var(--border-subtle);border-radius:8px;padding:.6rem .7rem;font-size:.71rem;" class="ob-num">
            <div style="font-size:.65rem;font-weight:700;color:var(--text-2);margin-bottom:.35rem;font-family:Inter,sans-serif;">TRADE PARAMETERS</div>
            <div style="display:flex;justify-content:space-between;"><span>ENTRY</span><strong>${esc(payload.entry_price)}</strong></div>
            <div style="display:flex;justify-content:space-between;"><span>STOP</span><strong style="color:var(--bear);">${esc(payload.stop_loss)}</strong></div>
            <div style="display:flex;justify-content:space-between;"><span>TARGET</span><strong style="color:var(--bull);">${esc(payload.target_price)}</strong></div>
            <div style="display:flex;justify-content:space-between;"><span>R:R</span><strong>${r.risk_reward ?? '—'}x</strong></div>
            <div style="display:flex;justify-content:space-between;"><span>QTY</span><strong>${r.suggested_qty ?? 0}</strong></div>
            <div style="margin-top:.4rem;padding-top:.35rem;border-top:1px solid var(--border-subtle);font-size:.66rem;color:var(--bear);font-family:Inter,sans-serif;">INVALIDATION: ${esc(invLine)}</div>
          </div>
        </div>
        <div style="background:var(--surface-2);border:1px solid var(--border-subtle);border-radius:8px;padding:.55rem .75rem;margin-bottom:.6rem;">
          <div style="font-size:.66rem;font-weight:700;color:var(--text-2);margin-bottom:.25rem;">SIGNAL INTELLIGENCE FEED</div>
          <ul style="margin:0;padding-left:1rem;font-size:.71rem;line-height:1.45;">${feedNotes}</ul>
        </div>`;
      if (out) {
        out.innerHTML = gaugeCard +
          `<div style="margin-bottom:.45rem;" class="ob-num">${esc(meta)}</div>` +
          `<div style="overflow-x:auto;"><table class="ob-table"><thead><tr><th>Step</th><th>Gate</th><th>Status</th><th>Detail</th></tr></thead><tbody>${rows}</tbody></table></div>`;
      }
    } catch (err) {
      if (badge) { badge.textContent = 'ERROR'; badge.className = 'ob-badge warn'; }
      if (out) out.textContent = `Checklist error: ${err.message}`;
    }
  };

  let _obResizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(_obResizeTimer);
    _obResizeTimer = setTimeout(() => {
      const tab = document.getElementById('orderblockTab');
      if (tab && tab.classList.contains('active')) {
        renderMarketXrayCanvas((state.board && state.board.market_xray) || {});
      }
      const popup = document.getElementById('orderBlockPopup');
      if (popup && popup.style.display !== 'none' && state.popupChart) {
        renderPopupChartCanvas(state.popupChart);
      }
    }, 120);
  });

  document.addEventListener('keydown', (e) => {
    const popup = document.getElementById('orderBlockPopup');
    if (!popup || popup.style.display === 'none') return;
    if (e.key === 'Escape') window.closeOrderBlockPopup();
    else if (e.key === 'ArrowLeft') window.stepOrderBlockPopup(-1);
    else if (e.key === 'ArrowRight') window.stepOrderBlockPopup(1);
  });
})();
