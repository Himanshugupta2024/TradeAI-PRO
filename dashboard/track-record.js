/**
 * Public track-record page.
 *
 * Fetches /api/track-record and renders every closed paper trade, including
 * losers. No filtering, no "best of" — the point of the page is that it can
 * be checked.
 */
(function () {
    'use strict';

    var API = '/api/track-record';

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    }

    var inr = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 2 });

    function money(value, currency) {
        var n = Number(value || 0);
        var qc = String(currency || 'INR').toUpperCase();
        var sym = (qc === 'USDT' || qc === 'USD') ? '$' : '₹';
        return (n < 0 ? '-' : '') + sym + inr.format(Math.abs(n));
    }

    function signedMoney(value, currency) {
        var n = Number(value || 0);
        var qc = String(currency || 'INR').toUpperCase();
        var sym = (qc === 'USDT' || qc === 'USD') ? '$' : '₹';
        return (n > 0 ? '+' : (n < 0 ? '-' : '')) + sym + inr.format(Math.abs(n));
    }

    function pct(value) {
        if (value == null || Number.isNaN(Number(value))) return '—';
        return Number(value).toFixed(1) + '%';
    }

    function setText(id, text) {
        var el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function renderKpis(data) {
        setText('kpiTrades', String(data.total_trades || 0));
        setText('kpiWinRate', pct(data.win_rate_pct));
        setText('kpiPnl', signedMoney(data.pnl));
        setText('kpiPf', (data.sample_tier === 'INSUFFICIENT_SAMPLE' || data.profit_factor == null) ? '—' : Number(data.profit_factor).toFixed(2));
        setText('kpiDrawdown', pct(data.max_drawdown_pct));
        setText('kpiExpectancy', signedMoney(data.expectancy_inr != null ? data.expectancy_inr : (Number(data.pnl || 0) / Math.max(Number(data.total_trades || 1), 1))));

        var pnlEl = document.getElementById('kpiPnl');
        if (pnlEl) pnlEl.className = 'kpi-value ' + (Number(data.pnl) >= 0 ? 'pos' : 'neg');

        var sample = document.getElementById('sampleBadge');
        if (sample) {
            if (data.sample_status === 'VALID') {
                sample.textContent = 'Sample valid · ' + data.total_trades + ' trades';
                sample.className = 'badge badge-ok';
            } else {
                sample.textContent = (data.sample_tier || 'INSUFFICIENT_SAMPLE') + ' · ' + (data.total_trades || 0) + ' / ' + (data.min_sample || 100) + ' trades';
                sample.className = 'badge badge-warn';
            }
        }
        var reconBadge = document.getElementById('reconBadge');
        if (reconBadge) {
            var rs = String(data.reconciliation_status || 'NOT_CHECKED');
            reconBadge.textContent = 'PAPER_FORWARD · ' + (data.calculation_version || 'pnl_v1.0') + ' · ' + rs;
            reconBadge.className = 'badge ' + (rs === 'UNRECONCILED_EQUITY' ? 'badge-sebi' : 'badge-ok');
        }
        var heatWrap = document.getElementById('trMonthlyHeatmap');
        if (heatWrap) {
            var hm = data.monthly_heatmap || [];
            heatWrap.innerHTML = hm.length
                ? hm.map(function (m) {
                    var cls = Number(m.pnl) >= 0 ? 'badge-ok' : 'badge-sebi';
                    return '<span class="badge ' + cls + '" style="font-family:var(--mono);">' + esc(m.month) + ': ' + signedMoney(m.pnl) + '</span>';
                }).join(' ')
                : '<span style="color:var(--muted);font-size:.76rem;">No monthly records yet.</span>';
        }

        setText('asOf', data.as_of ? new Date(data.as_of).toLocaleString('en-IN', {
            day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit'
        }) : '—');

        var capital = document.getElementById('capitalLine');
        if (capital && data.initial_capital != null) {
            capital.textContent = 'Starting capital: ' + money(data.initial_capital) + ' · paper only';
        }
    }

    function renderTable(tbodyId, rows, mapper, colspan) {
        var body = document.getElementById(tbodyId);
        if (!body) return;
        if (!rows || rows.length === 0) {
            body.innerHTML = '<tr><td colspan="' + (colspan || 10) + '" class="empty">No data yet</td></tr>';
            return;
        }
        body.innerHTML = rows.map(mapper).join('');
    }

    function renderPerYear(data) {
        renderTable('yearBody', (data.per_year || []).slice().reverse(), function (row) {
            return '<tr>' +
                '<td>' + esc(row.year) + '</td>' +
                '<td>' + esc(row.total_trades) + '</td>' +
                '<td>' + pct(row.win_rate_pct) + '</td>' +
                '<td class="' + (row.pnl >= 0 ? 'pos' : 'neg') + '">' + signedMoney(row.pnl) + '</td>' +
                '<td>' + (row.profit_factor == null ? '—' : Number(row.profit_factor).toFixed(2)) + '</td>' +
                '</tr>';
        }, 5);
    }

    function renderPerStrategy(data) {
        renderTable('strategyBody', data.per_strategy || [], function (row) {
            return '<tr>' +
                '<td>' + esc(row.strategy) + '</td>' +
                '<td>' + esc(row.total_trades) + '</td>' +
                '<td>' + pct(row.win_rate_pct) + '</td>' +
                '<td class="' + (row.pnl >= 0 ? 'pos' : 'neg') + '">' + signedMoney(row.pnl) + '</td>' +
                '</tr>';
        }, 4);
    }

    function renderTrades(data) {
        var rows = (data.trades || []).slice().reverse();
        renderTable('tradeBody', rows, function (t) {
            var dir = String(t.direction || '').toUpperCase();
            var dirClass = (dir === 'LONG' || dir === 'BUY') ? 'dir-long' : 'dir-short';
            var exitTime = t.exit_time ? new Date(t.exit_time).toLocaleDateString('en-IN', {
                day: '2-digit', month: 'short', year: '2-digit'
            }) : '—';
            var costs = Number(t.estimated_costs || 0);
            var pnlTitle = costs > 0 ? ' title="Net of ~₹' + costs.toFixed(2) + ' estimated statutory costs"' : '';
            var qc = t.quote_currency || 'INR';
            return '<tr>' +
                '<td>' + esc(exitTime) + '</td>' +
                '<td><b>' + esc(t.symbol) + '</b></td>' +
                '<td><span class="' + dirClass + '">' + esc(dir || '—') + '</span></td>' +
                '<td>' + esc(t.strategy || '—') + '</td>' +
                '<td>' + Number(t.quantity || 0).toFixed(2) + '</td>' +
                '<td>' + money(t.entry_price, qc) + '</td>' +
                '<td>' + money(t.exit_price, qc) + '</td>' +
                '<td class="' + (Number(t.pnl) >= 0 ? 'pos' : 'neg') + '"' + pnlTitle + '><b>' + signedMoney(t.pnl, qc) + '</b></td>' +
                '<td class="' + (Number(t.pnl) >= 0 ? 'pos' : 'neg') + '">' + (t.return_pct == null ? '—' : pct(t.return_pct)) + '</td>' +
                '<td>' + esc(t.exit_reason || '—') + '</td>' +
                '</tr>';
        });

        var count = document.getElementById('tradeCount');
        if (count) count.textContent = rows.length + ' closed trades';
    }

    function renderQuarantine(data) {
        var unconv = data.unconverted_legacy_trades || [];
        var sec = document.getElementById('quarantineSection');
        if (!sec) return;
        if (unconv.length === 0) {
            sec.style.display = 'none';
            return;
        }
        sec.style.display = 'block';
        renderTable('quarantineBody', unconv, function (t) {
            var dir = String(t.direction || '').toUpperCase();
            var dirClass = (dir === 'LONG' || dir === 'BUY') ? 'dir-long' : 'dir-short';
            var exitTime = t.exit_time ? new Date(t.exit_time).toLocaleDateString('en-IN', {
                day: '2-digit', month: 'short', year: '2-digit'
            }) : '—';
            var qc = t.quote_currency || 'USDT';
            return '<tr>' +
                '<td>' + esc(exitTime) + '</td>' +
                '<td><b>' + esc(t.symbol) + '</b></td>' +
                '<td><span class="' + dirClass + '">' + esc(dir || '—') + '</span></td>' +
                '<td>' + esc(t.strategy || '—') + '</td>' +
                '<td>' + Number(t.quantity || 0).toFixed(2) + '</td>' +
                '<td>' + money(t.entry_price, qc) + '</td>' +
                '<td>' + money(t.exit_price, qc) + '</td>' +
                '<td class="' + (Number(t.pnl) >= 0 ? 'pos' : 'neg') + '"><b>' + signedMoney(t.pnl, qc) + '</b></td>' +
                '<td><span class="badge badge-warn">LEGACY UNCONVERTED</span></td>' +
                '</tr>';
        });
    }

    function clearLoadingTables(note) {
        var msg = esc(note || 'Unavailable');
        var yb = document.getElementById('yearBody');
        if (yb) yb.innerHTML = '<tr><td colspan="5" class="empty">' + msg + '</td></tr>';
        var sb = document.getElementById('strategyBody');
        if (sb) sb.innerHTML = '<tr><td colspan="4" class="empty">' + msg + '</td></tr>';
        var tb = document.getElementById('tradeBody');
        if (tb) tb.innerHTML = '<tr><td colspan="10" class="empty">' + msg + '</td></tr>';
        setText('tradeCount', 'Unavailable');
        var sample = document.getElementById('sampleBadge');
        if (sample && sample.textContent === 'Loading…') {
            sample.textContent = 'DB UNAVAILABLE';
            sample.className = 'badge badge-sebi';
        }
    }

    function showError(message) {
        var el = document.getElementById('errorState');
        if (el) {
            el.style.display = 'block';
            el.textContent = message;
        }
    }

    function render(data) {
        if (!data || data.status === 'unavailable') {
            showError('Track record is temporarily unavailable. The dashboard is still up; this page needs the paper-trading database.');
            clearLoadingTables('Paper-trading database unavailable');
            return;
        }
        if (!data.trades || data.trades.length === 0) {
            showError('No closed paper trades yet. This page fills in as trades close — nothing is hidden.');
        }
        renderKpis(data);
        renderPerYear(data);
        renderPerStrategy(data);
        renderTrades(data);
        renderQuarantine(data);
    }

    function applyTheme(mode) {
        var m = mode === 'light' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', m);
        try {
            localStorage.setItem('tradeai_theme', m);
            localStorage.setItem('theme', m);
        } catch (_) {}
        var btn = document.getElementById('trThemeToggle');
        if (btn) btn.textContent = m === 'light' ? 'Dark' : 'Light';
    }

    function initTheme() {
        var saved = 'dark';
        try { saved = localStorage.getItem('theme') || localStorage.getItem('tradeai_theme') || 'dark'; } catch (_) {}
        applyTheme(saved);
        var btn = document.getElementById('trThemeToggle');
        if (btn) btn.addEventListener('click', function () {
            var cur = document.documentElement.getAttribute('data-theme') || 'dark';
            applyTheme(cur === 'light' ? 'dark' : 'light');
        });
    }

    function loadValidationAndShadow() {
        var box = document.getElementById('trValidationBox');
        if (!box) return;
        Promise.all([
            fetch('/api/analytics/validation-summary', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; }),
            fetch('/api/analytics/shadow-replay', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; })
        ]).then(function (res) {
            var vs = res[0] || {};
            var sr = res[1] || {};
            var mc = vs.paper_alerts_monte_carlo || {};
            var bci = vs.paper_alerts_sharpe_ci || {};
            var pr = sr.paper_alerts_replay || {};
            var fmtErr = function (s, fallback) {
                if (!s) return fallback;
                return String(s).replace(/_/g, ' ');
            };
            var mcTxt = mc.available ? ('p(Sh)=' + mc.p_value_sharpe + ' · p(DD)=' + mc.p_value_max_dd) : fmtErr(mc.error, 'Need >=3 closed');
            var ciTxt = bci.available ? ('[' + bci.ci_low + ', ' + bci.ci_high + ']' + (bci.includes_zero ? ' (incl. 0)' : '')) : fmtErr(bci.error, 'Need >=5 closed');
            var lifeTxt = (pr.actual_trades || 0) + ' (Liq: ' + (pr.liquidated_count || 0) + ') · ' + ((pr.actual_net_r || 0) >= 0 ? '+' : '') + Number(pr.actual_net_r || 0).toFixed(2) + 'R';
            var delta = Number(pr.delta_r_saved || 0);
            var deltaTxt = (delta >= 0 ? '+' : '') + delta.toFixed(2) + 'R';
            box.innerHTML =
                '<div class="tr-val-card"><span>Paper Monte Carlo</span><strong>' + esc(mcTxt) + '</strong></div>' +
                '<div class="tr-val-card"><span>Bootstrap 95% Sharpe CI</span><strong>' + esc(ciTxt) + '</strong></div>' +
                '<div class="tr-val-card"><span>Lifecycle Closed (incl. Liq)</span><strong>' + esc(lifeTxt) + '</strong></div>' +
                '<div class="tr-val-card"><span>Shadow Delta R Saved</span><strong>' + esc(deltaTxt) + '</strong></div>';

            var fw = vs.forex_wf_audit;
            var wrap = document.getElementById('trForexWfWrap');
            var tbody = document.getElementById('trForexWfBody');
            if (fw && Array.isArray(fw.variants) && wrap && tbody) {
                wrap.style.display = 'block';
                tbody.innerHTML = fw.variants.map(function (v) {
                    var cls = Number(v.avg_r) > 0 ? 'pos' : 'neg';
                    return '<tr>' +
                        '<td><b>' + esc(v.name) + '</b></td>' +
                        '<td class="num">' + esc(v.trades) + '</td>' +
                        '<td class="num">' + esc(v.win_rate_pct) + '%</td>' +
                        '<td class="num ' + cls + '">' + (Number(v.avg_r) >= 0 ? '+' : '') + esc(v.avg_r) + 'R</td>' +
                        '<td class="num">' + esc(v.pf) + '</td>' +
                        '<td class="num">' + esc(v.max_dd_r) + 'R</td>' +
                        '<td class="num">' + esc(v.dsr) + '</td>' +
                        '<td class="num">' + esc(v.mc_p_sharpe == null ? '—' : v.mc_p_sharpe) + '</td>' +
                        '</tr>';
                }).join('');
            }
        });
    }

    function load() {
        initTheme();
        loadValidationAndShadow();
        fetch(API, { headers: { 'Accept': 'application/json' } })
            .then(function (response) {
                if (!response.ok) throw new Error('HTTP ' + response.status);
                return response.json();
            })
            .then(render)
            .catch(function (err) {
                showError('Could not load the track record: ' + err.message);
                clearLoadingTables('Could not load track record (' + err.message + ')');
            });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', load);
    } else {
        load();
    }
})();
