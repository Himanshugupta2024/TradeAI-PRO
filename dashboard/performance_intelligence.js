/**
 * TradeAI PRO — Performance Intelligence & System Observability Module
 * Cleanly separates Trading Performance (financial truth) from Runtime Observability.
 * Strictly paper-trading only. Uses Obsidian Quant design tokens from tokens.css.
 */
(function () {
  'use strict';

  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtInr(v, signed) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    const abs = Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
    if (signed) return `${n < 0 ? '-' : (n > 0 ? '+' : '')}₹${abs}`;
    return `${n < 0 ? '-' : ''}₹${abs}`;
  }

  function fmtMs(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    return `${n.toFixed(1)} ms`;
  }

  function toneColor(val, inv) {
    const n = Number(val);
    if (!Number.isFinite(n) || n === 0) return 'var(--text-secondary)';
    const good = inv ? n < 0 : n > 0;
    return good ? 'var(--bull, #22c55e)' : 'var(--bear, #ef4444)';
  }

  function sampleBadge(status) {
    const s = String(status || 'INSUFFICIENT_SAMPLE').toUpperCase();
    const map = {
      INSUFFICIENT_SAMPLE: 'background:rgba(245,158,11,0.14);color:#f59e0b;border:1px solid rgba(245,158,11,0.35);',
      LOW_CONFIDENCE: 'background:rgba(59,130,246,0.14);color:#60a5fa;border:1px solid rgba(59,130,246,0.35);',
      PROVISIONAL: 'background:rgba(168,85,247,0.14);color:#c084fc;border:1px solid rgba(168,85,247,0.35);',
      BETTER_VALIDATION_SAMPLE: 'background:rgba(34,197,94,0.14);color:#22c55e;border:1px solid rgba(34,197,94,0.35);',
    };
    return `<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:0.68rem;font-weight:700;letter-spacing:0.02em;${map[s] || map.INSUFFICIENT_SAMPLE}">${esc(s)}</span>`;
  }

  function renderTradingIntelligence(perfData, reconData) {
    const host = document.getElementById('piTradingHost');
    if (!host) return;
    const data = reconData || perfData || {};
    const cost = data.cost_summary || (perfData && perfData.cost_summary) || {};
    const recon = data.reconciliation || (perfData && perfData.equity_reconciliation) || {};
    const sq = data.sample_quality || (perfData && perfData.sample_quality) || {};
    const dd = data.drawdown || (perfData && perfData.drawdown) || {};
    const strats = (perfData && perfData.strategy_breakdown) || [];
    const syms = (perfData && perfData.symbol_breakdown) || [];
    const months = (perfData && perfData.monthly_pnl) || [];
    const dist = (perfData && perfData.trade_distribution) || {};
    const outlier = sq.outlier_analysis || {};
    const discrepancies = Array.isArray(recon.discrepancies) ? recon.discrepancies : [];
    const isUnreconciled = recon.status === 'UNRECONCILED_EQUITY';

    const pfDisplay = sq.sample_status === 'INSUFFICIENT_SAMPLE'
      ? '—'
      : (sq.profit_factor != null ? Number(sq.profit_factor).toFixed(2) : '—');
    const pfNote = sq.sample_status === 'INSUFFICIENT_SAMPLE'
      ? `Sample review needed (raw: ${sq.profit_factor != null ? sq.profit_factor : '∞'})`
      : (sq.zero_loss_flag ? 'Zero losses' : 'Net basis');

    const warningsHtml = [];
    if (isUnreconciled) {
      warningsHtml.push(`
        <div style="padding:8px 10px;border-radius:6px;background:rgba(239,68,68,0.10);border:1px solid rgba(239,68,68,0.32);font-size:0.75rem;margin-bottom:8px;">
          <strong style="color:var(--bear,#ef4444);">⚠ UNRECONCILED_EQUITY</strong> —
          Persisted cash ${esc(fmtInr(recon.persisted_capital))} vs Authoritative Net Ledger ${esc(fmtInr(recon.authoritative_cash_equity))}
          (Δ ${esc(fmtInr(recon.cash_delta_inr, true))}). Raw DB rows preserved verbatim.
          <ul style="margin:6px 0 0 18px;padding:0;color:var(--text-secondary);">
            ${discrepancies.map((d) => `<li><strong>${esc(d.code)}</strong>: ${esc(d.explanation)}</li>`).join('')}
          </ul>
        </div>
      `);
    }
    if (Array.isArray(sq.warnings) && sq.warnings.length) {
      warningsHtml.push(`
        <div style="padding:7px 10px;border-radius:6px;background:rgba(245,158,11,0.08);border:1px solid rgba(245,158,11,0.28);font-size:0.73rem;color:var(--text-secondary);margin-bottom:8px;">
          ${sq.warnings.map((w) => `<div>• ${esc(w)}</div>`).join('')}
        </div>
      `);
    }

    const ciText = Array.isArray(sq.win_rate_ci_95)
      ? `${sq.win_rate_ci_95[0]}% – ${sq.win_rate_ci_95[1]}%`
      : '—';

    const stratRows = strats.length
      ? strats.map((s) => `
          <tr>
            <td style="text-align:left;">${esc(s.strategy)}</td>
            <td style="font-family:var(--font-num);">${esc(s.trades)}</td>
            <td style="font-family:var(--font-num);">${s.win_rate_pct != null ? `${esc(s.win_rate_pct)}%` : '—'}</td>
            <td style="font-family:var(--font-num);">${esc(fmtInr(s.gross_pnl, true))}</td>
            <td style="font-family:var(--font-num);color:var(--bear,#ef4444);">${esc(fmtInr(-Math.abs(s.costs || 0), true))}</td>
            <td style="font-family:var(--font-num);color:${toneColor(s.net_pnl)};font-weight:700;">${esc(fmtInr(s.net_pnl, true))}</td>
            <td>${sampleBadge(s.sample_status)}</td>
          </tr>`).join('')
      : '<tr><td colspan="7" style="text-align:center;color:var(--text-secondary);padding:10px;">No closed trades</td></tr>';

    const symRows = syms.length
      ? syms.map((s) => `
          <tr>
            <td style="text-align:left;">${esc(s.symbol)}</td>
            <td style="font-family:var(--font-num);">${esc(s.trades)}</td>
            <td style="font-family:var(--font-num);">${esc(fmtInr(s.gross_pnl, true))}</td>
            <td style="font-family:var(--font-num);">${esc(fmtInr(s.costs || 0))}</td>
            <td style="font-family:var(--font-num);color:${toneColor(s.net_pnl)};font-weight:700;">${esc(fmtInr(s.net_pnl != null ? s.net_pnl : s.pnl, true))}</td>
          </tr>`).join('')
      : '<tr><td colspan="5" style="text-align:center;color:var(--text-secondary);padding:10px;">No closed trades</td></tr>';

    const monthChips = months.length
      ? months.map((m) => `<span style="padding:4px 8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.04));border:1px solid var(--border);font-family:var(--font-num);font-size:0.74rem;">${esc(m.month)}: <strong style="color:${toneColor(m.pnl)};">${esc(fmtInr(m.pnl, true))}</strong></span>`).join(' ')
      : '<span style="color:var(--text-secondary);font-size:0.74rem;">No monthly records yet.</span>';

    host.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
        <div>
          <strong style="font-size:0.88rem;color:var(--text-primary);">Trading Performance Intelligence</strong>
          <span style="font-size:0.72rem;color:var(--text-secondary);margin-left:6px;">Basis: ${esc(data.accounting_basis || 'NET_OF_MODELED_COSTS')} · ${esc(data.calculation_version || (perfData && perfData.calculation_version) || 'pnl_v1.0')} · Cost Coverage: ${esc(cost.cost_coverage || '—')}</span>
        </div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
          ${sampleBadge(sq.sample_status)}
          <span style="font-size:0.68rem;padding:2px 8px;border-radius:999px;font-weight:700;${isUnreconciled ? 'background:rgba(239,68,68,0.14);color:#ef4444;border:1px solid rgba(239,68,68,0.35);' : 'background:rgba(34,197,94,0.14);color:#22c55e;border:1px solid rgba(34,197,94,0.35);'}">${esc(recon.status || 'UNKNOWN')}</span>
        </div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:0.72rem;">
        <select id="piFilterMarket" style="padding:3px 6px;border-radius:6px;border:1px solid var(--border);background:var(--surface-2,rgba(255,255,255,0.03));color:var(--text-primary);">
          <option value="ALL">All Markets</option><option value="CRYPTO">Crypto</option><option value="NSE">NSE</option><option value="FOREX">Forex</option><option value="COMMODITY">Commodity</option>
        </select>
        <select id="piFilterOutcome" style="padding:3px 6px;border-radius:6px;border:1px solid var(--border);background:var(--surface-2,rgba(255,255,255,0.03));color:var(--text-primary);">
          <option value="ALL">All Outcomes</option><option value="WIN">Wins</option><option value="LOSS">Losses</option><option value="BREAKEVEN">Breakeven</option>
        </select>
        <input id="piFilterFrom" type="date" style="padding:3px 6px;border-radius:6px;border:1px solid var(--border);background:var(--surface-2,rgba(255,255,255,0.03));color:var(--text-primary);" aria-label="From date">
        <input id="piFilterTo" type="date" style="padding:3px 6px;border-radius:6px;border:1px solid var(--border);background:var(--surface-2,rgba(255,255,255,0.03));color:var(--text-primary);" aria-label="To date">
        <button type="button" class="terminal-ghost-btn" onclick="window.PerformanceIntel && window.PerformanceIntel.applyFilters()">Apply Filter</button>
        <span id="piFilterSummary" style="color:var(--text-secondary);"></span>
      </div>
      ${warningsHtml.join('')}
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:8px;margin-bottom:10px;">
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Total Net P&amp;L</div>
          <div style="font-family:var(--font-num);font-size:1.08rem;font-weight:700;color:${toneColor(cost.net_realized_pnl)};">${esc(fmtInr(cost.net_realized_pnl, true))}</div>
          <div style="font-size:0.66rem;color:var(--text-secondary);">Unrealized: ${esc(fmtInr(cost.unrealized_pnl || 0, true))}</div>
        </div>
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Gross P&amp;L / Costs</div>
          <div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:${toneColor(cost.gross_pnl)};">${esc(fmtInr(cost.gross_pnl, true))}</div>
          <div style="font-size:0.66rem;color:var(--bear,#ef4444);">Costs: ${esc(fmtInr(cost.total_costs || 0))}</div>
        </div>
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Profit Factor</div>
          <div style="font-family:var(--font-num);font-size:1.08rem;font-weight:700;">${esc(pfDisplay)}</div>
          <div style="font-size:0.66rem;color:var(--text-secondary);">${esc(pfNote)}</div>
        </div>
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Max Drawdown (Ledger)</div>
          <div style="font-family:var(--font-num);font-size:1.08rem;font-weight:700;color:var(--bear,#ef4444);">${esc(fmtInr(dd.max_drawdown_inr || 0))} (${esc(Number(dd.max_drawdown_pct || 0).toFixed(2))}%)</div>
          <div style="font-size:0.66rem;color:var(--text-secondary);">Longest: ${esc(dd.longest_dd_trades || 0)} trade(s)</div>
        </div>
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Win / Loss / BE</div>
          <div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;">${esc(dist.wins || 0)} / ${esc(dist.losses || 0)} / ${esc(dist.breakevens || 0)}</div>
          <div style="font-size:0.66rem;color:var(--text-secondary);">95% CI: ${esc(ciText)}</div>
        </div>
        <div style="padding:10px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
          <div style="font-size:0.68rem;color:var(--text-secondary);">Median / Ex-Best</div>
          <div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:${toneColor(sq.median_trade_pnl_inr)};">${esc(fmtInr(sq.median_trade_pnl_inr, true))}</div>
          <div style="font-size:0.66rem;color:var(--text-secondary);">Ex-Best: ${esc(fmtInr(outlier.net_pnl_excluding_best_trade_inr, true))}</div>
        </div>
      </div>
      <div style="margin-bottom:8px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
        <span style="font-size:0.72rem;color:var(--text-secondary);font-weight:600;">Monthly Net P&amp;L:</span>
        ${monthChips}
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:10px;">
        <div style="overflow-x:auto;">
          <div style="font-size:0.74rem;font-weight:600;margin-bottom:4px;">Strategy Breakdown (Net)</div>
          <table style="width:100%;border-collapse:collapse;font-size:0.72rem;text-align:right;">
            <thead><tr style="border-bottom:1px solid var(--border);color:var(--text-secondary);"><th style="text-align:left;">Strategy</th><th>N</th><th>WR</th><th>Gross</th><th>Costs</th><th>Net</th><th>Sample</th></tr></thead>
            <tbody>${stratRows}</tbody>
          </table>
        </div>
        <div style="overflow-x:auto;">
          <div style="font-size:0.74rem;font-weight:600;margin-bottom:4px;">Symbol Breakdown (Net)</div>
          <table style="width:100%;border-collapse:collapse;font-size:0.72rem;text-align:right;">
            <thead><tr style="border-bottom:1px solid var(--border);color:var(--text-secondary);"><th style="text-align:left;">Symbol</th><th>N</th><th>Gross</th><th>Costs</th><th>Net</th></tr></thead>
            <tbody>${symRows}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  function _getAdminKey() {
    try {
      return sessionStorage.getItem('tradeai_admin_key') || '';
    } catch (_) {
      return '';
    }
  }

  async function loadSystemObservability(promptIfMissing) {
    const host = document.getElementById('piSystemHost');
    if (!host) return;
    let key = _getAdminKey();
    if (!key && promptIfMissing) {
      const entered = window.prompt('Enter X-Admin-Key for runtime observability telemetry:');
      if (!entered) return;
      key = entered.trim();
      try { sessionStorage.setItem('tradeai_admin_key', key); } catch (_) {}
    }
    if (!key) {
      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <div>
            <strong style="font-size:0.86rem;">System Performance &amp; Runtime Observability</strong>
            <div style="font-size:0.72rem;color:var(--text-secondary);">Admin-only telemetry: API P50/P95/P99, RSS, Cache Hit Rate, DB Latency, Event-Loop Lag.</div>
          </div>
          <button type="button" class="terminal-ghost-btn" onclick="window.PerformanceIntel && window.PerformanceIntel.loadSystemObservability(true)">Unlock with Admin Key</button>
        </div>
      `;
      return;
    }

    const base = (typeof API === 'string' ? API : '');
    try {
      const headers = { 'X-Admin-Key': key };
      const [sumRes, memRes] = await Promise.all([
        fetch(`${base}/api/observability/summary`, { headers }),
        fetch(`${base}/api/observability/memory`, { headers }),
      ]);
      if (sumRes.status === 401 || sumRes.status === 403) {
        host.innerHTML = `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:0.75rem;color:var(--bear,#ef4444);">
            <span>Admin authorization failed (HTTP ${sumRes.status}) for /api/observability/*.</span>
            <button type="button" class="terminal-ghost-btn" onclick="sessionStorage.removeItem('tradeai_admin_key');window.PerformanceIntel.loadSystemObservability(true)">Re-enter Key</button>
          </div>
        `;
        return;
      }
      if (!sumRes.ok) throw new Error(`HTTP ${sumRes.status}`);
      const sum = await sumRes.json();
      const memExt = memRes.ok ? await memRes.json() : {};
      const api = sum.api || {};
      const db = sum.database || {};
      const cache = sum.cache || {};
      const loop = sum.event_loop || {};
      const mem = sum.memory || {};
      const ql = sum.quote_search_latency || {};
      const cacheEntries = (memExt.caches && memExt.caches.entries) || {};
      const cacheList = Object.keys(cacheEntries).map((k) => `${k}: ${cacheEntries[k]}`).join(' · ') || '—';

      const topRoutes = Object.entries(api.routes || {}).slice(0, 8).map(([r, v]) => `
        <tr>
          <td style="text-align:left;font-family:var(--font-num);">${esc(r)}</td>
          <td style="font-family:var(--font-num);">${esc(v.count)}</td>
          <td style="font-family:var(--font-num);">${esc(fmtMs(v.p50_ms))}</td>
          <td style="font-family:var(--font-num);">${esc(fmtMs(v.p95_ms))}</td>
          <td style="font-family:var(--font-num);">${esc(fmtMs(v.p99_ms))}</td>
          <td style="font-family:var(--font-num);color:${v.errors > 0 ? 'var(--bear,#ef4444)' : 'var(--text-secondary)'};">${esc(v.errors)} (${esc(v.error_rate_pct)}%)</td>
        </tr>`).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--text-secondary);padding:8px;">No API samples yet</td></tr>';

      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <strong style="font-size:0.86rem;">System Performance &amp; Runtime Observability (Admin)</strong>
          <button type="button" class="terminal-ghost-btn" onclick="window.PerformanceIntel && window.PerformanceIntel.loadSystemObservability(false)">↻ Refresh Telemetry</button>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:8px;margin-bottom:10px;">
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">API P50 / P95 / P99</div>
            <div style="font-family:var(--font-num);font-size:0.9rem;font-weight:700;">${esc(fmtMs(api.p50_ms))} / ${esc(fmtMs(api.p95_ms))} / ${esc(fmtMs(api.p99_ms))}</div>
          </div>
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">Process RSS / Peak</div>
            <div style="font-family:var(--font-num);font-size:0.9rem;font-weight:700;color:${mem.is_safe === false ? 'var(--bear,#ef4444)' : (mem.warning ? '#f59e0b' : 'var(--bull,#22c55e)')};">${esc(mem.rss_mb)} / ${esc(mem.peak_rss_mb)} MB</div>
            <div style="font-size:0.65rem;color:var(--text-secondary);">Headroom: ${esc(mem.headroom_mb)} MB (512 cap)</div>
          </div>
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">Cache Hit Rate</div>
            <div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;">${cache.hit_rate_pct != null ? `${esc(cache.hit_rate_pct)}%` : '—'}</div>
            <div style="font-size:0.65rem;color:var(--text-secondary);">H:${esc(cache.hits || 0)} M:${esc(cache.misses || 0)}</div>
          </div>
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">Event-Loop Lag</div>
            <div style="font-family:var(--font-num);font-size:0.9rem;font-weight:700;">P95 ${esc(fmtMs(loop.p95_lag_ms))}</div>
            <div style="font-size:0.65rem;color:var(--text-secondary);">Max ${esc(fmtMs(loop.max_lag_ms))} · Stalls: ${esc(loop.stalls_over_100ms || 0)}</div>
          </div>
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">API Error Rate</div>
            <div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:${(api.total_errors || 0) > 0 ? 'var(--bear,#ef4444)' : 'var(--bull,#22c55e)'};">${esc(api.total_errors || 0)} (${esc(api.error_rate_pct || 0)}%)</div>
            <div style="font-size:0.65rem;color:var(--text-secondary);">Slow (&ge;${esc(api.slow_threshold_ms || 150)}ms): ${esc(api.slow_count || 0)}</div>
          </div>
          <div style="padding:9px;border-radius:8px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);">
            <div style="font-size:0.68rem;color:var(--text-secondary);">DB / Quote Search P95</div>
            <div style="font-family:var(--font-num);font-size:0.88rem;font-weight:700;">DB ${esc(fmtMs(db.p95_ms))} · Q ${esc(fmtMs(ql.p95_ms))}</div>
            <div style="font-size:0.65rem;color:var(--text-secondary);">CPU: ${esc(sum.cpu_pct_since_last_sample || 0)}%</div>
          </div>
        </div>
        <div style="font-size:0.68rem;color:var(--text-secondary);margin-bottom:8px;">Cache entries: ${esc(cacheList)} · RSS Δ since boot sample: ${esc(mem.growth_since_first_sample_mb || 0)} MB</div>
        <div style="overflow-x:auto;">
          <table style="width:100%;border-collapse:collapse;font-size:0.71rem;text-align:right;">
            <thead><tr style="border-bottom:1px solid var(--border);color:var(--text-secondary);"><th style="text-align:left;">Route</th><th>Req</th><th>P50</th><th>P95</th><th>P99</th><th>Errors</th></tr></thead>
            <tbody>${topRoutes}</tbody>
          </table>
        </div>
      `;
    } catch (err) {
      host.innerHTML = `<div style="font-size:0.75rem;color:var(--bear,#ef4444);">Observability load failed: ${esc(err && err.message ? err.message : err)}</div>`;
    }
  }

  async function refreshAll(perfData) {
    const base = (typeof API === 'string' ? API : '');
    let reconData = null;
    try {
      const r = await fetch(`${base}/api/performance/reconciliation`);
      if (r.ok) reconData = await r.json();
    } catch (_) {
      reconData = null;
    }
    renderTradingIntelligence(perfData, reconData);
    loadSystemObservability(false);
  }

  async function applyFilters() {
    const base = (typeof API === 'string' ? API : '');
    const mkt = (document.getElementById('piFilterMarket') || {}).value || 'ALL';
    const out = (document.getElementById('piFilterOutcome') || {}).value || 'ALL';
    const from = (document.getElementById('piFilterFrom') || {}).value || '';
    const to = (document.getElementById('piFilterTo') || {}).value || '';
    const qs = new URLSearchParams();
    if (mkt && mkt !== 'ALL') qs.set('market', mkt);
    if (out && out !== 'ALL') qs.set('outcome', out);
    if (from) qs.set('from_date', from);
    if (to) qs.set('to_date', to);
    const lbl = document.getElementById('piFilterSummary');
    try {
      const r = await fetch(`${base}/api/performance/filtered?${qs.toString()}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      const s = d.summary || {};
      const holdTxt = s.avg_holding_minutes != null ? ` · Avg Hold ${s.avg_holding_minutes}m` : '';
      if (lbl) lbl.textContent = `Filtered N=${s.total_trades || 0} · Net ${fmtInr(s.net_pnl || 0, true)} · Costs ${fmtInr(s.total_costs || 0)}${holdTxt}`;
    } catch (e) {
      if (lbl) lbl.textContent = `Filter error: ${e.message || e}`;
    }
  }

  async function loadScorecardV2() {
    const host = document.getElementById('scV2Host');
    if (!host) return;
    const base = (typeof API === 'string' ? API : '');
    try {
      const r = await fetch(`${base}/api/analytics/scorecard/v2`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      const q = d.discipline_vs_pnl_matrix || {};
      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <div>
            <strong style="font-size:0.86rem;">Pre-/Post-Trade Discipline Scorecard v2</strong>
            <span style="font-size:0.7rem;color:var(--text-secondary);margin-left:6px;">${esc(d.data_stream)} · Replay Included: ${d.historical_replay_included ? 'YES' : 'NO'} · Not a win probability</span>
          </div>
          ${sampleBadge(d.sample_status)}
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin-bottom:8px;">
          <div style="padding:8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);"><div style="font-size:0.66rem;color:var(--text-secondary);">Avg Execution Score</div><div style="font-family:var(--font-num);font-size:1rem;font-weight:700;">${d.avg_execution_score != null ? `${esc(d.avg_execution_score)}/100` : '—'}</div></div>
          <div style="padding:8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);"><div style="font-size:0.66rem;color:var(--text-secondary);">Discipline Rate</div><div style="font-family:var(--font-num);font-size:1rem;font-weight:700;">${d.discipline_rate_pct != null ? `${esc(d.discipline_rate_pct)}%` : '—'}</div></div>
          <div style="padding:8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);"><div style="font-size:0.66rem;color:var(--text-secondary);">Disc. Win / Loss</div><div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:var(--bull,#22c55e);">${esc(q.DISCIPLINED_WIN || 0)} / ${esc(q.DISCIPLINED_LOSS || 0)}</div></div>
          <div style="padding:8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);"><div style="font-size:0.66rem;color:var(--text-secondary);">Undisc. Win / Loss</div><div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:#f59e0b;">${esc(q.UNDISCIPLINED_WIN || 0)} / ${esc(q.UNDISCIPLINED_LOSS || 0)}</div></div>
          <div style="padding:8px;border-radius:6px;background:var(--surface-2,rgba(255,255,255,0.03));border:1px solid var(--border);"><div style="font-size:0.66rem;color:var(--text-secondary);">Canonical Net P&amp;L</div><div style="font-family:var(--font-num);font-size:0.95rem;font-weight:700;color:${toneColor(d.net_pnl_inr)};">${esc(fmtInr(d.net_pnl_inr, true))}</div></div>
        </div>
        <div style="font-size:0.68rem;color:var(--text-secondary);">${esc(d.note || '')}</div>
      `;
    } catch (e) {
      host.innerHTML = `<div style="font-size:0.74rem;color:var(--bear,#ef4444);">Scorecard v2 load error: ${esc(e.message || e)}</div>`;
    }
  }

  async function loadAiDrift() {
    const host = document.getElementById('aiDriftHost');
    if (!host) return;
    const base = (typeof API === 'string' ? API : '');
    try {
      const r = await fetch(`${base}/api/intelligence/drift`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      const dr = d.drift || {};
      const rows = (d.market_weight_stores || []).map((m) => {
        const nTrades = Number(m.total_trades || 0);
        const tier = nTrades >= 250 ? 'SUFFICIENT' : (nTrades >= 100 ? 'PROVISIONAL' : (nTrades >= 30 ? 'LOW_CONFIDENCE' : 'INSUFFICIENT_SAMPLE'));
        return `
        <tr>
          <td style="text-align:left;font-weight:600;">${esc(m.asset_class || '—')}</td>
          <td style="font-family:var(--font-num);">${esc(m.store_key || '—')}</td>
          <td>${sampleBadge(tier)} <span style="font-size:0.68rem;color:var(--text-secondary);">${esc(m.learning_state || '')}</span></td>
          <td style="font-family:var(--font-num);">${esc(nTrades)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="4" style="text-align:center;color:var(--text-secondary);">No stores</td></tr>';
      host.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <strong style="font-size:0.86rem;">Concept Drift &amp; Isolated Market Weight Stores</strong>
          <span style="font-size:0.7rem;color:var(--text-secondary);">Drift: <strong>${esc(dr.status || 'UNKNOWN')}</strong> (${esc(dr.sample_n || 0)}/${esc(dr.required_n || 60)}) · Auto-mutate: ${d.auto_mutates_weights ? 'ON' : 'OFF'}</span>
        </div>
        <div style="overflow-x:auto;">
          <table style="width:100%;border-collapse:collapse;font-size:0.72rem;text-align:right;">
            <thead><tr style="border-bottom:1px solid var(--border);color:var(--text-secondary);"><th style="text-align:left;">Market</th><th>Store Key</th><th>State</th><th>Trades</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        <div style="font-size:0.68rem;color:var(--text-secondary);margin-top:6px;">${esc(d.note || '')}</div>
      `;
    } catch (e) {
      host.innerHTML = `<div style="font-size:0.74rem;color:var(--bear,#ef4444);">Drift monitor load error: ${esc(e.message || e)}</div>`;
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('tabScorecard')?.addEventListener('click', () => loadScorecardV2());
    document.getElementById('tabLearning')?.addEventListener('click', () => loadAiDrift());
    setTimeout(() => { loadScorecardV2(); loadAiDrift(); }, 1800);
  });

  window.PerformanceIntel = {
    renderTradingIntelligence,
    loadSystemObservability,
    applyFilters,
    loadScorecardV2,
    loadAiDrift,
    refreshAll,
  };
})();
