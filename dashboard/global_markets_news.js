/* ============================================================================
   TradeAI PRO — Global Markets News (Crypto · Forex · Commodities, Free RSS)
   Consumes GET /api/intelligence/news?market=CRYPTO|FOREX|COMMODITY.
   Safe DOM construction (escapeHtml + strict http/https URL gate + delegation).
   ========================================================================== */
(function () {
  'use strict';

  const _API = (typeof window !== 'undefined' && typeof window.API === 'string') ? window.API : '';
  const _CACHE_TTL_MS = 60000;
  const _MAX_ITEMS = 6;
  const _MARKETS = [
    { key: 'CRYPTO', label: 'Crypto 24/7' },
    { key: 'FOREX', label: 'Forex' },
    { key: 'COMMODITY', label: 'Commodities · Global' },
  ];

  const _cache = {};
  let _activeTab = 'ALL';
  let _inFlightSeq = 0;

  function _esc(val) {
    return String(val == null ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _safeUrl(raw) {
    const u = String(raw || '').trim();
    if (/^https?:\/\//i.test(u)) return u;
    return '';
  }

  function _fmtAgeIst(iso) {
    const ms = Date.parse(String(iso || ''));
    if (!Number.isFinite(ms)) return '';
    const mins = Math.max(0, Math.floor((Date.now() - ms) / 60000));
    if (mins < 1) return 'now';
    if (mins < 60) return `${mins}m ago`;
    const h = Math.floor(mins / 60);
    if (h < 24) return `${h}h ago`;
    return new Date(ms).toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short' });
  }

  function _visibleMarketKeys() {
    const cfg = (typeof window !== 'undefined' && window._marketFocusConfig) ? window._marketFocusConfig : null;
    if (!cfg || typeof cfg !== 'object') return _MARKETS.map((m) => m.key);
    const focus = String(cfg.active_focus || 'all').toLowerCase();
    const out = [];
    if (cfg.crypto_enabled !== false && focus !== 'nse' && focus !== 'forex') out.push('CRYPTO');
    if (cfg.forex_enabled !== false && focus !== 'nse' && focus !== 'crypto') out.push('FOREX');
    if (focus === 'all') out.push('COMMODITY');
    return out.length ? out : _MARKETS.map((m) => m.key);
  }

  function _mergeAndDedup(batches, maxItems = _MAX_ITEMS, balanced = false) {
    const seen = new Set();
    const byMarket = {};
    const flat = [];
    (Array.isArray(batches) ? batches : []).forEach((b) => {
      const mkt = String((b && b.market) || '').toUpperCase();
      const items = (b && Array.isArray(b.items)) ? b.items : [];
      items.forEach((it) => {
        if (!it || typeof it !== 'object') return;
        const hl = String(it.headline || it.title || '').trim();
        if (!hl) return;
        const fp = hl.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim().slice(0, 72);
        if (seen.has(fp)) return;
        seen.add(fp);
        const row = { ...it, _market: mkt || String(it.market || '').toUpperCase() };
        flat.push(row);
        if (!byMarket[row._market]) byMarket[row._market] = [];
        byMarket[row._market].push(row);
      });
    });
    const byNewest = (a, b) =>
      (Date.parse(String(b.published_at_utc || '')) || 0) - (Date.parse(String(a.published_at_utc || '')) || 0);
    flat.sort(byNewest);
    if (!balanced) return flat.slice(0, maxItems);
    const keys = Object.keys(byMarket);
    if (keys.length <= 1) return flat.slice(0, maxItems);
    keys.forEach((k) => byMarket[k].sort(byNewest));
    const perMkt = Math.max(1, Math.floor(maxItems / keys.length));
    const picked = [];
    const usedFp = new Set();
    const pushRow = (r) => {
      const fp = String(r.headline || r.title || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim().slice(0, 72);
      if (usedFp.has(fp)) return false;
      usedFp.add(fp);
      picked.push(r);
      return true;
    };
    keys.forEach((k) => {
      let taken = 0;
      for (const r of byMarket[k]) {
        if (taken >= perMkt || picked.length >= maxItems) break;
        if (pushRow(r)) taken += 1;
      }
    });
    for (const r of flat) {
      if (picked.length >= maxItems) break;
      pushRow(r);
    }
    return picked.slice(0, maxItems);
  }

  function _renderTabs(allowedKeys) {
    const tabsEl = document.getElementById('gmnTabs');
    if (!tabsEl) return;
    if (_activeTab !== 'ALL' && !allowedKeys.includes(_activeTab)) _activeTab = 'ALL';
    const items = [{ key: 'ALL', label: 'All' }].concat(_MARKETS.filter((m) => allowedKeys.includes(m.key)));
    tabsEl.innerHTML = items.map((t) => {
      const act = t.key === _activeTab ? ' is-active' : '';
      return `<button type="button" class="gmn-tab${act}" role="tab" aria-selected="${t.key === _activeTab ? 'true' : 'false'}" data-gmn-tab="${_esc(t.key)}">${_esc(t.label)}</button>`;
    }).join('');
  }

  function _renderNewsList(items, meta) {
    const listEl = document.getElementById('gmnList');
    if (!listEl) return;
    const html = _buildNewsHtml(items, meta);
    listEl.innerHTML = html;
  }

  function _buildNewsHtml(items, meta) {
    if (!Array.isArray(items) || !items.length) {
      const note = (meta && meta.unavailable)
        ? 'Free RSS feeds temporarily unavailable. <button type="button" class="gmn-retry" data-gmn-retry="1">Retry</button>'
        : 'No verified headlines in this window.';
      return `<div class="gmn-empty">${note}</div>`;
    }
    return items.map((n) => {
      const mkt = String(n._market || n.market || '').toUpperCase();
      const mktLbl = mkt === 'COMMODITY' ? 'COMMOD' : (mkt || 'GLOBAL');
      const sent = String(n.sentiment || 'NEUTRAL').toUpperCase();
      const sentCls = sent === 'BULLISH' ? 'is-bull' : (sent === 'BEARISH' ? 'is-bear' : 'is-neut');
      const imp = String(n.impact || 'LOW_IMPACT').toUpperCase();
      const isHighImp = imp === 'HIGH' || imp === 'HIGH_IMPACT' || imp === 'CRITICAL';
      const impLbl = imp === 'CRITICAL' ? 'CRIT' : 'HIGH';
      const impCls = isHighImp ? 'is-high' : '';
      const hl = _esc(n.headline || n.title || '');
      const src = _esc(n.source || 'RSS');
      const age = _esc(_fmtAgeIst(n.published_at_utc));
      const url = _safeUrl(n.source_url || n.link);
      const body = url
        ? `<a class="gmn-link" href="${_esc(url)}" target="_blank" rel="noopener noreferrer">${hl}</a>`
        : `<span class="gmn-link is-nolink">${hl}</span>`;
      return (
        `<div class="gmn-row">` +
          `<div class="gmn-badges">` +
            `<span class="gmn-pill is-mkt">${_esc(mktLbl)}</span>` +
            `<span class="gmn-pill ${sentCls}">${_esc(sent)}</span>` +
            (isHighImp ? `<span class="gmn-pill ${impCls}">${impLbl}</span>` : '') +
          `</div>` +
          `<div class="gmn-body">${body}</div>` +
          `<div class="gmn-meta gmn-num">${src}${age ? ` · ${age}` : ''}</div>` +
        `</div>`
      );
    }).join('');
  }

  async function _fetchMarketNews(mkt, force) {
    const now = Date.now();
    const hit = _cache[mkt];
    if (!force && hit && (now - hit.ts) < _CACHE_TTL_MS) return hit.data;
    const res = await fetch(`${_API}/api/intelligence/news?market=${encodeURIComponent(mkt)}${force ? '&force=true' : ''}`, { cache: force ? 'no-store' : 'default' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    _cache[mkt] = { ts: now, data };
    return data;
  }

  function _bindDelegation() {
    const root = document.getElementById('globalMarketsNewsBox');
    if (!root || root.dataset.gmnBound === '1') return;
    root.dataset.gmnBound = '1';
    root.addEventListener('click', (ev) => {
      const tabBtn = ev.target && ev.target.closest ? ev.target.closest('[data-gmn-tab]') : null;
      if (tabBtn && root.contains(tabBtn)) {
        const next = String(tabBtn.getAttribute('data-gmn-tab') || 'ALL').toUpperCase();
        if (next !== _activeTab) {
          _activeTab = next;
          loadGlobalMarketsNews(false);
        }
        return;
      }
      const retryBtn = ev.target && ev.target.closest ? ev.target.closest('[data-gmn-retry]') : null;
      if (retryBtn && root.contains(retryBtn)) {
        loadGlobalMarketsNews(true);
      }
    });
  }

  async function loadGlobalMarketsNews(force = false) {
    const root = document.getElementById('globalMarketsNewsBox');
    if (!root) return;
    _bindDelegation();
    const allowed = _visibleMarketKeys();
    _renderTabs(allowed);
    const listEl = document.getElementById('gmnList');
    const seq = ++_inFlightSeq;
    const targetMkts = _activeTab === 'ALL' ? allowed : [_activeTab];
    if (listEl) listEl.innerHTML = '<div class="gmn-empty">Loading verified free-RSS headlines…</div>';

    const settled = await Promise.allSettled(targetMkts.map((m) => _fetchMarketNews(m, force)));
    if (seq !== _inFlightSeq) return;

    const batches = [];
    let okCount = 0;
    settled.forEach((s, idx) => {
      if (s.status === 'fulfilled' && s.value && s.value.status !== 'DATA_UNAVAILABLE') {
        okCount += 1;
        batches.push({ market: targetMkts[idx], items: s.value.items || [] });
      }
    });
    const merged = _mergeAndDedup(batches, _MAX_ITEMS, _activeTab === 'ALL');
    _renderNewsList(merged, { unavailable: okCount === 0 });
    const statusEl = document.getElementById('gmnMeta');
    if (statusEl) {
      statusEl.textContent = okCount > 0
        ? `Verified free RSS (${okCount}/${targetMkts.length} feeds) · deterministic keyword sentiment`
        : 'Free RSS temporarily unavailable';
    }
  }

  window.refreshGlobalMarketsNews = () => loadGlobalMarketsNews(false);
  window.GlobalMarketsNewsUI = {
    loadGlobalMarketsNews,
    _mergeAndDedup,
    _buildNewsHtml,
    _safeUrl,
    _esc,
  };

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => loadGlobalMarketsNews(false));
    } else {
      loadGlobalMarketsNews(false);
    }
  }
})();
