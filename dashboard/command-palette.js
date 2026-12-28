/* TradeAI PRO — Zero-Dependency Command Palette (Ctrl+K)
 * Provides fast keyboard navigation across all 22 dashboard tabs, market
 * terminals, theme/sidebar toggles, and live symbol search. No fake commands.
 */
(function () {
  'use strict';

  if (window.__tradeaiCmdkInstalled) return;
  window.__tradeaiCmdkInstalled = true;

  var COMMANDS = [
    { group: 'Market Terminals', label: 'NSE Market Overview', hint: 'Tab', action: 'tab', value: 'overview' },
    { group: 'Market Terminals', label: 'OrderBlock & SMC Board', hint: 'SMC', action: 'tab', value: 'orderblock' },
    { group: 'Market Terminals', label: 'Futures & F&O Desk', hint: 'OI', action: 'tab', value: 'fno' },
    { group: 'Market Terminals', label: 'Crypto Live Terminal', hint: '/crypto', action: 'href', value: '/crypto' },
    { group: 'Market Terminals', label: 'Forex Currency Terminal', hint: 'Tab', action: 'tab', value: 'forex' },
    { group: 'Market Terminals', label: 'Commodities Terminal (MCX Proxy)', hint: 'Tab', action: 'tab', value: 'commodity' },
    { group: 'Market Terminals', label: 'Index Movers', hint: 'Tab', action: 'tab', value: 'indexmover' },
    { group: 'Command Center', label: 'Market Scanner', hint: 'Tab', action: 'tab', value: 'market' },
    { group: 'Command Center', label: 'Priority Watchlist', hint: 'Tab', action: 'tab', value: 'watchlist' },
    { group: 'AI Research', label: 'AI Price Forecast', hint: 'Tab', action: 'tab', value: 'nseprediction' },
    { group: 'AI Research', label: 'Top Setups (EdgeScore)', hint: 'Tab', action: 'tab', value: 'edge-top-setups' },
    { group: 'AI Research', label: 'Next-Day Research Picks', hint: 'Tab', action: 'tab', value: 'next-day-picks' },
    { group: 'AI Research', label: 'Intraday Scanner', hint: 'Tab', action: 'tab', value: 'intraday' },
    { group: 'AI Research', label: 'SwingSpectrum Scanner', hint: 'Tab', action: 'tab', value: 'swing' },
    { group: 'AI Research', label: 'Breakouts Scanner', hint: 'Tab', action: 'tab', value: 'breakouts' },
    { group: 'Risk & Trading', label: 'Paper Portfolio & Positions', hint: 'Tab', action: 'tab', value: 'portfolio' },
    { group: 'Risk & Trading', label: 'Trade Flow & 7-Step Gate', hint: 'Tab', action: 'tab', value: 'tradeflow' },
    { group: 'Risk & Trading', label: 'Portfolio Risk Gauge', hint: 'Tab', action: 'tab', value: 'edge-risk-gauge' },
    { group: 'Risk & Trading', label: 'Global Macro Heatmap', hint: 'Tab', action: 'tab', value: 'edge-macro-heatmap' },
    { group: 'Performance Lab', label: 'Backtest & Performance', hint: 'Tab', action: 'tab', value: 'performance' },
    { group: 'Performance Lab', label: 'Strategy Scorecard', hint: 'Tab', action: 'tab', value: 'scorecard' },
    { group: 'Performance Lab', label: 'AI Learning Outcomes', hint: 'Tab', action: 'tab', value: 'learning' },
    { group: 'Performance Lab', label: 'Trading Journal', hint: 'Tab', action: 'tab', value: 'journal' },
    { group: 'Performance Lab', label: 'Public Track Record', hint: 'Page', action: 'href', value: '/static/track-record.html' },
    { group: 'System', label: 'Knowledge Center & User Guide', hint: '/learn', action: 'href', value: '/knowledge-center' },
    { group: 'System', label: 'Admin & System Console', hint: 'Page', action: 'href', value: '/admin.html' },
    { group: 'Actions', label: 'Toggle Dark / Light Theme', hint: 'Theme', action: 'fn', value: 'theme' },
    { group: 'Actions', label: 'Toggle Sidebar Collapse', hint: 'Layout', action: 'fn', value: 'sidebar' },
    { group: 'Actions', label: 'Toggle Chart Fullscreen (Crypto)', hint: 'FS', action: 'fn', value: 'fullscreen' },
  ];

  var overlay, input, listEl;
  var activeIdx = 0;
  var filtered = [];

  function isCryptoPage() {
    return window.location.pathname.indexOf('/crypto') === 0;
  }

  function ensureDom() {
    if (overlay) return;
    overlay = document.createElement('div');
    overlay.className = 'cmdk-overlay';
    overlay.id = 'tradeaiCmdkOverlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Command palette');
    overlay.innerHTML =
      '<div class="cmdk-dialog">' +
        '<div class="cmdk-head">' +
          '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" style="color:var(--text-2);flex-shrink:0;"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>' +
          '<input id="tradeaiCmdkInput" class="cmdk-input" type="text" placeholder="Jump to terminal, tab, or action..." autocomplete="off" spellcheck="false" aria-label="Search commands">' +
          '<button type="button" class="cmdk-esc" id="tradeaiCmdkClose">ESC</button>' +
        '</div>' +
        '<div class="cmdk-list" id="tradeaiCmdkList" role="listbox"></div>' +
        '<div class="cmdk-foot"><span>↑↓ navigate · Enter open</span><span>Ctrl+K</span></div>' +
      '</div>';
    document.body.appendChild(overlay);
    input = document.getElementById('tradeaiCmdkInput');
    listEl = document.getElementById('tradeaiCmdkList');

    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closePalette();
    });
    document.getElementById('tradeaiCmdkClose').addEventListener('click', closePalette);
    input.addEventListener('input', function () {
      activeIdx = 0;
      renderList(input.value);
    });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        activeIdx = filtered.length ? (activeIdx + 1) % filtered.length : 0;
        syncHighlight();
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        activeIdx = filtered.length ? (activeIdx - 1 + filtered.length) % filtered.length : 0;
        syncHighlight();
      } else if (e.key === 'Enter' && filtered[activeIdx]) {
        e.preventDefault();
        runCommand(filtered[activeIdx]);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closePalette();
      }
    });
  }

  function renderList(query) {
    var q = String(query || '').trim().toLowerCase();
    filtered = COMMANDS.filter(function (c) {
      if (c.value === 'fullscreen' && typeof window.toggleChartFullscreen !== 'function') return false;
      if (c.value === 'sidebar' && !document.getElementById('sidebarCollapseBtn')) return false;
      if (!q) return true;
      return c.label.toLowerCase().indexOf(q) >= 0 || c.group.toLowerCase().indexOf(q) >= 0 || c.value.toLowerCase().indexOf(q) >= 0;
    });
    if (!filtered.length) {
      listEl.innerHTML = '<div class="cmdk-empty">No matching command or terminal.</div>';
      return;
    }
    var html = '';
    var lastGroup = '';
    for (var i = 0; i < filtered.length; i++) {
      var item = filtered[i];
      if (item.group !== lastGroup) {
        html += '<div class="cmdk-group-lbl">' + item.group + '</div>';
        lastGroup = item.group;
      }
      html +=
        '<button type="button" role="option" class="cmdk-item' + (i === activeIdx ? ' is-selected' : '') + '" data-cmdk-idx="' + i + '">' +
          '<span>' + item.label + '</span>' +
          '<span class="cmdk-item-meta">' + item.hint + '</span>' +
        '</button>';
    }
    listEl.innerHTML = html;
    listEl.querySelectorAll('[data-cmdk-idx]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var idx = Number(btn.getAttribute('data-cmdk-idx'));
        if (filtered[idx]) runCommand(filtered[idx]);
      });
    });
  }

  function syncHighlight() {
    var nodes = listEl.querySelectorAll('.cmdk-item');
    nodes.forEach(function (el, idx) {
      var sel = idx === activeIdx;
      el.classList.toggle('is-selected', sel);
      if (sel && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
    });
  }

  function runCommand(cmd) {
    closePalette();
    if (cmd.action === 'href') {
      window.location.href = cmd.value;
      return;
    }
    if (cmd.action === 'tab') {
      if (typeof window.switchTab === 'function' && !isCryptoPage() && document.getElementById(cmd.value + 'Tab')) {
        window.switchTab(cmd.value);
      } else {
        window.location.href = '/#' + cmd.value;
      }
      return;
    }
    if (cmd.action === 'fn') {
      if (cmd.value === 'theme') {
        var btn = document.getElementById('themeToggle');
        if (btn) btn.click();
      } else if (cmd.value === 'sidebar') {
        var sb = document.getElementById('sidebarCollapseBtn');
        if (sb) sb.click();
      } else if (cmd.value === 'fullscreen' && typeof window.toggleChartFullscreen === 'function') {
        window.toggleChartFullscreen();
      }
    }
  }

  function openPalette() {
    ensureDom();
    activeIdx = 0;
    input.value = '';
    renderList('');
    overlay.classList.add('is-open');
    setTimeout(function () { input.focus(); }, 10);
  }

  function closePalette() {
    if (overlay) overlay.classList.remove('is-open');
  }

  window.openTradeAICommandPalette = openPalette;
  window.closeTradeAICommandPalette = closePalette;

  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      if (overlay && overlay.classList.contains('is-open')) closePalette();
      else openPalette();
    } else if (e.key === 'Escape' && overlay && overlay.classList.contains('is-open')) {
      closePalette();
    }
  });

  // Sync top market switcher pill highlight when switching tabs on index.html
  if (!isCryptoPage()) {
    document.addEventListener('click', function (e) {
      var btn = e.target && e.target.closest && e.target.closest('[data-tab], [data-mkt-tab]');
      if (!btn) return;
      var t = btn.getAttribute('data-tab') || btn.getAttribute('data-mkt-tab');
      if (!t) return;
      document.querySelectorAll('#topMarketSwitcher [data-mkt-tab]').forEach(function (el) {
        el.classList.toggle('is-active', el.getAttribute('data-mkt-tab') === t);
      });
    });
  }

  // Handle /#tab deep-links cleanly on dashboard load
  if (!isCryptoPage() && window.location.hash && window.location.hash.length > 1) {
    var targetTab = window.location.hash.slice(1).replace(/[^a-z0-9-]/gi, '');
    if (targetTab) {
      window.addEventListener('load', function () {
        setTimeout(function () {
          if (typeof window.switchTab === 'function' && document.getElementById(targetTab + 'Tab')) {
            window.switchTab(targetTab);
          }
        }, 120);
      });
    }
  }
})();
