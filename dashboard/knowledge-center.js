/* TradeAI PRO — Knowledge Center Interactive Controller
 * Zero external dependencies. Uses window.TRADEAI_KC_DATA from knowledge-data.js.
 */
(function () {
  'use strict';

  var DATA = window.TRADEAI_KC_DATA;
  if (!DATA) return;

  var PROGRESS_KEY = 'kc_journey_progress_v1';
  var state = {
    query: '',
    statusFilter: 'ALL',
    guideLevel: 'ALL',
    journeyTier: 'beginner',
    activeStageIdx: 0,
    faqCat: 'ALL',
    glossaryQuery: '',
    signalPreset: 'valid',
    patCat: 'ALL',
    patBias: 'ALL',
    progress: loadProgress()
  };

  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function loadProgress() {
    try {
      var raw = localStorage.getItem(PROGRESS_KEY);
      var obj = raw ? JSON.parse(raw) : {};
      return obj && typeof obj === 'object' ? obj : {};
    } catch (e) {
      return {};
    }
  }

  function saveProgress() {
    try {
      localStorage.setItem(PROGRESS_KEY, JSON.stringify(state.progress));
    } catch (e) {}
  }

  function statusClass(st) {
    switch (st) {
      case 'AVAILABLE': return 'st-available';
      case 'PARTIALLY AVAILABLE': return 'st-partial';
      case 'BETA': return 'st-beta';
      case 'EXPERIMENTAL': return 'st-experimental';
      case 'DISABLED': return 'st-disabled';
      default: return 'st-planned';
    }
  }

  function matchesQuery(text, q) {
    if (!q) return true;
    return String(text || '').toLowerCase().indexOf(q) >= 0;
  }

  /* Theme toggle synced with main dashboard */
  function syncThemeBtn() {
    var cur = document.documentElement.getAttribute('data-theme') || 'dark';
    var btn = document.getElementById('kcThemeToggle');
    if (btn) btn.textContent = cur === 'light' ? 'Dark' : 'Light';
  }
  function initTheme() {
    var btn = document.getElementById('kcThemeToggle');
    syncThemeBtn();
    if (btn) {
      btn.addEventListener('click', function () {
        var next = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', next);
        try { localStorage.setItem('theme', next); } catch (e) {}
        syncThemeBtn();
      });
    }
  }

  /* Mobile Sidebar */
  function initSidebar() {
    var btn = document.getElementById('kcMenuBtn');
    var sb = document.getElementById('kcSidebar');
    var bd = document.getElementById('kcBackdrop');
    if (!btn || !sb || !bd) return;
    function setOpen(open) {
      sb.classList.toggle('is-open', open);
      bd.classList.toggle('is-open', open);
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    btn.addEventListener('click', function () { setOpen(!sb.classList.contains('is-open')); });
    bd.addEventListener('click', function () { setOpen(false); });
    sb.querySelectorAll('a').forEach(function (a) {
      a.addEventListener('click', function () { setOpen(false); });
    });
  }

  /* Active TOC link highlight */
  function initTocScrollSpy() {
    var links = Array.prototype.slice.call(document.querySelectorAll('.kc-sidebar .kc-nav-link[href^="#"]'));
    var sections = links
      .map(function (l) { return document.getElementById(l.getAttribute('href').slice(1)); })
      .filter(Boolean);
    if (!('IntersectionObserver' in window) || !sections.length) return;
    var obs = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        if (!en.isIntersecting) return;
        var id = en.target.id;
        links.forEach(function (l) {
          l.classList.toggle('is-active', l.getAttribute('href') === '#' + id);
        });
      });
    }, { rootMargin: '-20% 0px -68% 0px', threshold: 0 });
    sections.forEach(function (s) { obs.observe(s); });
  }

  /* Hero KPI summary from verified inventory */
  function renderSummaryKpis() {
    var box = document.getElementById('kcSummaryKpis');
    if (!box) return;
    var counts = {
      AVAILABLE: 0,
      'PARTIALLY AVAILABLE': 0,
      BETA: 0,
      EXPERIMENTAL: 0,
      DISABLED: 0,
      PLANNED: 0
    };
    DATA.featureInventory.forEach(function (f) {
      if (counts[f.status] != null) counts[f.status]++;
    });
    var items = [
      { n: counts.AVAILABLE, l: 'Available' },
      { n: counts['PARTIALLY AVAILABLE'], l: 'Partially available' },
      { n: counts.BETA + counts.EXPERIMENTAL, l: 'Beta / experimental' },
      { n: counts.DISABLED, l: 'Disabled safety gates' },
      { n: counts.PLANNED, l: 'Planned' },
      { n: DATA.glossary.length, l: 'Glossary terms' }
    ];
    box.innerHTML = items.map(function (it) {
      return '<div class="kc-kpi"><div class="kc-kpi-num">' + it.n + '</div><div class="kc-kpi-lbl">' + esc(it.l) + '</div></div>';
    }).join('');
  }

  /* 12-stage interactive workflow */
  function renderWorkflow() {
    var grid = document.getElementById('kcWorkflowGrid');
    var detail = document.getElementById('kcStageDetail');
    if (!grid || !detail) return;
    grid.innerHTML = DATA.workflowStages.map(function (st, idx) {
      var act = idx === state.activeStageIdx;
      return '<button type="button" role="tab" aria-selected="' + (act ? 'true' : 'false') + '" class="kc-stage-btn' + (act ? ' is-active' : '') + '" data-stage-idx="' + idx + '">' +
        '<div class="kc-stage-top"><span class="kc-stage-num">Stage ' + st.step + '</span><span class="kc-stage-tag">' + esc(st.engineType) + '</span></div>' +
        '<div class="kc-stage-title">' + esc(st.title) + '</div>' +
      '</button>';
    }).join('');
    grid.querySelectorAll('[data-stage-idx]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.activeStageIdx = Number(btn.getAttribute('data-stage-idx'));
        renderWorkflow();
      });
    });
    var cur = DATA.workflowStages[state.activeStageIdx] || DATA.workflowStages[0];
    var bCls = cur.engineType.indexOf('GATED') >= 0 ? 'st-disabled' : (cur.engineType === 'HEURISTIC' ? 'st-beta' : (cur.engineType === 'ANALYTICS' ? 'st-partial' : 'st-available'));
    detail.innerHTML =
      '<h3>Stage ' + cur.step + ': ' + esc(cur.title) + ' <span class="kc-badge ' + bCls + '">' + esc(cur.engineType) + '</span></h3>' +
      '<p style="margin:0;color:var(--text-2);font-size:0.9rem;">' + esc(cur.summary) + '</p>' +
      '<div class="kc-stage-cols">' +
        '<div class="kc-stage-col"><strong>Why it exists</strong><div>' + esc(cur.why) + '</div></div>' +
        '<div class="kc-stage-col"><strong>Module owner</strong><div><code>' + esc(cur.module) + '</code></div></div>' +
        '<div class="kc-stage-col"><strong>What you see</strong><div>' + esc(cur.userSees) + '</div></div>' +
        '<div class="kc-stage-col"><strong>Limit / honesty note</strong><div>' + esc(cur.caveat) + '</div></div>' +
      '</div>';
  }

  /* Feature inventory + status filter chips */
  function renderInventory() {
    var chips = document.getElementById('kcStatusChips');
    var body = document.getElementById('kcInventoryBody');
    var countEl = document.getElementById('kcInvCount');
    if (!chips || !body) return;
    var statuses = ['ALL', 'AVAILABLE', 'PARTIALLY AVAILABLE', 'BETA', 'EXPERIMENTAL', 'DISABLED', 'PLANNED'];
    chips.innerHTML = statuses.map(function (st) {
      return '<button type="button" class="kc-chip' + (state.statusFilter === st ? ' is-active' : '') + '" data-st="' + esc(st) + '">' + (st === 'ALL' ? 'All' : esc(st)) + '</button>';
    }).join('');
    chips.querySelectorAll('[data-st]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.statusFilter = btn.getAttribute('data-st');
        renderInventory();
      });
    });

    var q = state.query.toLowerCase();
    var rows = DATA.featureInventory.filter(function (f) {
      if (state.statusFilter !== 'ALL' && f.status !== state.statusFilter) return false;
      return matchesQuery(f.name + ' ' + f.category + ' ' + f.module + ' ' + f.note + ' ' + f.status + ' ' + f.apiHint, q);
    });
    if (countEl) countEl.textContent = rows.length + ' of ' + DATA.featureInventory.length + ' items';
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="6" class="kc-empty">No matching features for current filter.</td></tr>';
      return rows.length;
    }
    body.innerHTML = rows.map(function (f) {
      return '<tr>' +
        '<td><strong>' + esc(f.name) + '</strong></td>' +
        '<td><span class="kc-badge ' + statusClass(f.status) + '">' + esc(f.status) + '</span></td>' +
        '<td>' + esc(f.category) + '</td>' +
        '<td><code>' + esc(f.module) + '</code><div style="font-size:0.74rem;color:var(--text-3);margin-top:2px;">' + esc(f.apiHint) + '</div></td>' +
        '<td>' + esc(f.note) + '</td>' +
        '<td style="white-space:nowrap;"><a href="' + esc(f.route) + '">Open</a></td>' +
      '</tr>';
    }).join('');
    return rows.length;
  }

  /* Feature Guides A-I */
  function renderGuides() {
    var chips = document.getElementById('kcGuideLevelChips');
    var list = document.getElementById('kcGuideList');
    if (!chips || !list) return;
    var levels = ['ALL', 'Beginner', 'Intermediate', 'Advanced'];
    chips.innerHTML = levels.map(function (lv) {
      return '<button type="button" class="kc-chip' + (state.guideLevel === lv ? ' is-active' : '') + '" data-lvl="' + esc(lv) + '">' + (lv === 'ALL' ? 'All levels' : esc(lv)) + '</button>';
    }).join('');
    chips.querySelectorAll('[data-lvl]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.guideLevel = btn.getAttribute('data-lvl');
        renderGuides();
      });
    });

    var q = state.query.toLowerCase();
    var items = DATA.featureGuides.filter(function (g) {
      if (state.guideLevel !== 'ALL' && g.level !== state.guideLevel) return false;
      var hay = [g.title, g.what, g.problem, g.howItWorks, g.steps.join(' '), g.example, g.metrics, g.limitations].join(' ');
      return matchesQuery(hay, q);
    });
    if (!items.length) {
      list.innerHTML = '<div class="kc-empty">No guides match the current search or level filter.</div>';
      return items.length;
    }
    list.innerHTML = items.map(function (g, idx) {
      var openAttr = (q.length > 0 || idx === 0) ? ' open' : '';
      return '<details class="kc-guide" id="' + esc(g.id) + '"' + openAttr + '>' +
        '<summary>' +
          '<div class="kc-guide-sum-l">' +
            '<span class="kc-guide-code">' + esc(g.code) + '</span>' +
            '<span class="kc-guide-title">' + esc(g.title) + '</span>' +
            '<span class="kc-badge ' + statusClass(g.status) + '">' + esc(g.status) + '</span>' +
          '</div>' +
          '<span style="font-size:0.78rem;color:var(--text-3);white-space:nowrap;">' + esc(g.level) + '</span>' +
        '</summary>' +
        '<div class="kc-guide-body">' +
          '<div class="kc-guide-grid">' +
            '<div class="kc-guide-block"><h4>What it is</h4><p>' + esc(g.what) + '</p></div>' +
            '<div class="kc-guide-block"><h4>Problem it solves</h4><p>' + esc(g.problem) + '</p></div>' +
            '<div class="kc-guide-block"><h4>How it works internally</h4><p>' + esc(g.howItWorks) + '</p></div>' +
            '<div class="kc-guide-block"><h4>How to access</h4><p>' + esc(g.howToAccess) + '</p></div>' +
            '<div class="kc-guide-block"><h4>Step-by-step usage</h4><ol>' + g.steps.map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('') + '</ol></div>' +
            '<div class="kc-guide-block"><h4>Example scenario</h4><p>' + esc(g.example) + '</p></div>' +
            '<div class="kc-guide-block"><h4>Key metrics and terms</h4><p>' + esc(g.metrics) + '</p></div>' +
            '<div class="kc-guide-block"><h4>Limitations and common mistakes</h4><p>' + esc(g.limitations) + '</p></div>' +
          '</div>' +
          '<div class="kc-guide-foot">' +
            '<span style="color:var(--text-3);">Related: ' + esc(g.related.join(' · ')) + '</span>' +
            '<a class="kc-btn" style="height:28px;font-size:0.78rem;" href="' + esc(g.route) + '">' + esc(g.routeLabel) + '</a>' +
          '</div>' +
        '</div>' +
      '</details>';
    }).join('');
    return items.length;
  }

  /* User Journeys with localStorage progress */
  function renderJourneys() {
    var tabs = document.getElementById('kcJourneyTabs');
    var list = document.getElementById('kcJourneyList');
    var desc = document.getElementById('kcJourneyDesc');
    var fill = document.getElementById('kcProgressFill');
    var txt = document.getElementById('kcProgressText');
    if (!tabs || !list) return;
    var tiers = [['beginner', 'Beginner'], ['intermediate', 'Intermediate'], ['advanced', 'Advanced']];
    tabs.innerHTML = tiers.map(function (pair) {
      var act = state.journeyTier === pair[0];
      return '<button type="button" role="tab" aria-selected="' + (act ? 'true' : 'false') + '" class="kc-chip' + (act ? ' is-active' : '') + '" data-tier="' + pair[0] + '">' + pair[1] + '</button>';
    }).join('');
    tabs.querySelectorAll('[data-tier]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.journeyTier = btn.getAttribute('data-tier');
        renderJourneys();
      });
    });

    var j = DATA.journeys[state.journeyTier];
    if (desc) desc.textContent = j.subtitle;
    var done = 0;
    list.innerHTML = j.steps.map(function (s, idx) {
      var key = state.journeyTier + ':' + idx;
      var checked = Boolean(state.progress[key]);
      if (checked) done++;
      return '<div class="kc-jstep' + (checked ? ' is-done' : '') + '">' +
        '<input type="checkbox" id="kcj-' + key + '" data-jkey="' + key + '"' + (checked ? ' checked' : '') + ' aria-label="Mark step ' + (idx + 1) + ' complete">' +
        '<div>' +
          '<div class="kc-jstep-title">' + (idx + 1) + '. ' + esc(s.title) + '</div>' +
          '<div class="kc-jstep-meta">' +
            '<span><b>Objective:</b> ' + esc(s.objective) + '</span>' +
            '<span><b>Steps:</b> ' + esc(s.instructions) + '</span>' +
            '<span><b>Look for:</b> ' + esc(s.lookFor) + '</span>' +
            '<span><b>Avoid:</b> ' + esc(s.mistake) + '</span>' +
          '</div>' +
        '</div>' +
        '<a class="kc-btn" style="height:28px;font-size:0.76rem;padding:0 10px;" href="' + esc(s.route) + '">' + esc(s.routeLabel) + '</a>' +
      '</div>';
    }).join('');
    list.querySelectorAll('[data-jkey]').forEach(function (chk) {
      chk.addEventListener('change', function () {
        state.progress[chk.getAttribute('data-jkey')] = chk.checked;
        saveProgress();
        renderJourneys();
      });
    });
    if (fill) fill.style.width = Math.round((done / j.steps.length) * 100) + '%';
    if (txt) txt.textContent = done + '/' + j.steps.length;
  }

  /* Interactive Tutorial 1: Signal Decoder */
  var SIGNAL_DEMOS = {
    valid: {
      badge: 'PAPER SETUP · LONG',
      badgeCls: 'st-available',
      sym: 'BTCUSDT · 1H',
      entry: '49,500.00',
      sl: '48,700.00 (1.62%)',
      tp1: '50,900.00 (1:1.75)',
      tp2: '51,500.00 (1:2.50)',
      costR: '0.12R (PASS <= 0.20)',
      ml: 'ML GATED (rules only)',
      notes: [
        'HTF 4H aligns with 1H direction; no opposing resistance sits inside 1.50R.',
        'Est Cost_R is 0.12R (under the 0.20R cap) because the stop uses structure + ATR rather than a tiny scalp width.',
        'ML GATED means probabilities are withheld; evaluate purely on setup geometry and paper-forward tracking.'
      ]
    },
    blocked: {
      badge: 'NO_TRADE',
      badgeCls: 'st-disabled',
      sym: 'BTCUSDT · 15M',
      entry: '48,509.60',
      sl: '48,095.58 (0.85%)',
      tp1: '48,886.49 (1:0.91)',
      tp2: '49,712.70 (1:2.91)',
      costR: '0.23R (BLOCK > 0.20)',
      ml: 'TIMEFRAME_15M_DISABLED',
      notes: [
        'TP1 sits only 0.91R away — below the mandatory 1.50R minimum reward gate.',
        '15m automated signals are disabled due to noise and fee drag.',
        'NO_TRADE is a successful risk-filter result, not a broken chart.'
      ]
    },
    gated: {
      badge: 'WAIT · ML GATED',
      badgeCls: 'st-beta',
      sym: 'RELIANCE · 1D',
      entry: '1,280.00',
      sl: '1,232.00 (3.75%)',
      tp1: '1,352.00 (1:1.50)',
      tp2: '1,376.00 (1:2.00)',
      costR: '0.10R (PASS <= 0.20)',
      ml: 'Brier 0.254 >= 0.24',
      notes: [
        'NSE ML bundle failed promotion (meta_degenerate=true, Brier 0.254, LogLoss 0.7014).',
        'System sets ml_weight = 0.0 so weak predictions do not skew rule-based levels.',
        'quality_score is displayed as "not validated" and never sizes the position.'
      ]
    }
  };

  function renderSignalDemo() {
    var box = document.getElementById('kcSignalDemo');
    var btns = document.querySelectorAll('#kcSignalPresets [data-sig]');
    if (!box) return;
    btns.forEach(function (b) {
      b.classList.toggle('is-active', b.getAttribute('data-sig') === state.signalPreset);
    });
    var d = SIGNAL_DEMOS[state.signalPreset] || SIGNAL_DEMOS.valid;
    box.innerHTML =
      '<div class="kc-ticket-card">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">' +
          '<strong style="font-family:var(--font-num);">' + esc(d.sym) + '</strong>' +
          '<span class="kc-badge ' + d.badgeCls + '">' + esc(d.badge) + '</span>' +
        '</div>' +
        '<div class="kc-ticket-row"><span>Entry</span><b>' + esc(d.entry) + '</b></div>' +
        '<div class="kc-ticket-row"><span>Stop Loss</span><b>' + esc(d.sl) + '</b></div>' +
        '<div class="kc-ticket-row"><span>TP1</span><b>' + esc(d.tp1) + '</b></div>' +
        '<div class="kc-ticket-row"><span>TP2</span><b>' + esc(d.tp2) + '</b></div>' +
        '<div class="kc-ticket-row"><span>Est Cost_R</span><b>' + esc(d.costR) + '</b></div>' +
        '<div class="kc-ticket-row"><span>Gate / ML</span><b>' + esc(d.ml) + '</b></div>' +
      '</div>' +
      '<div style="font-size:0.86rem;color:var(--text-2);display:flex;flex-direction:column;justify-content:center;gap:8px;">' +
        '<strong style="color:var(--text-1);font-size:0.84rem;">How to interpret this ticket</strong>' +
        '<ul style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:5px;">' +
          d.notes.map(function (n) { return '<li>' + esc(n) + '</li>'; }).join('') +
        '</ul>' +
      '</div>';
  }

  /* Interactive Tutorial 2: Risk Calculator */
  function updateRiskCalc() {
    var out = document.getElementById('kcRiskOut');
    if (!out) return;
    var cap = Number(document.getElementById('kcCap').value || 0);
    var rPct = Number(document.getElementById('kcRiskPct').value || 0);
    var entry = Number(document.getElementById('kcEntry').value || 0);
    var sl = Number(document.getElementById('kcSl').value || 0);
    var dist = Math.abs(entry - sl);
    if (cap <= 0 || rPct <= 0 || entry <= 0 || dist <= 0) {
      out.innerHTML = '<span style="color:var(--bear-text);">Enter positive capital, risk %, entry, and a stop loss different from entry.</span>';
      return;
    }
    var maxLoss = cap * (rPct / 100);
    var qty = maxLoss / dist;
    var notional = qty * entry;
    var slPct = (dist / entry) * 100;
    var side = sl < entry ? 'LONG' : 'SHORT';
    out.innerHTML =
      '<span>Side: <b>' + side + '</b></span>' +
      '<span>Max 1R Risk: <b>INR ' + maxLoss.toLocaleString('en-IN', { maximumFractionDigits: 2 }) + '</b></span>' +
      '<span>SL Dist: <b>' + dist.toFixed(2) + ' (' + slPct.toFixed(2) + '%)</b></span>' +
      '<span>Qty: <b>' + qty.toFixed(4) + '</b></span>' +
      '<span>Notional: <b>INR ' + notional.toLocaleString('en-IN', { maximumFractionDigits: 0 }) + '</b></span>';
  }

  /* Interactive Tutorial 3: R:R & Cost_R */
  function updateRrCalc() {
    var out = document.getElementById('kcRrOut');
    if (!out) return;
    var entry = Number(document.getElementById('kcRrEntry').value || 0);
    var sl = Number(document.getElementById('kcRrSl').value || 0);
    var tp = Number(document.getElementById('kcRrTp').value || 0);
    var bps = Math.max(0, Number(document.getElementById('kcRrBps').value || 0));
    var risk = Math.abs(entry - sl);
    var isLong = sl < entry;
    var reward = isLong ? (tp - entry) : (entry - tp);
    if (entry <= 0 || risk <= 0 || reward <= 0) {
      out.innerHTML = '<span style="color:var(--bear-text);">Target must sit on the profitable side of Entry (opposite Stop Loss).</span>';
      return;
    }
    var rr = reward / risk;
    var costPts = entry * (bps / 10000);
    var costR = costPts / risk;
    var netR = rr - costR;
    var passRr = rr >= 1.5;
    var passCost = costR <= 0.2;
    var verdict = (passRr && passCost)
      ? '<span class="kc-badge st-available">PASS GATES</span>'
      : '<span class="kc-badge st-disabled">NO_TRADE: ' + (!passRr ? 'RR < 1.50' : '') + (!passRr && !passCost ? ' + ' : '') + (!passCost ? 'COST_R > 0.20' : '') + '</span>';
    out.innerHTML =
      '<span>Gross R:R: <b>1:' + rr.toFixed(2) + '</b></span>' +
      '<span>Cost_R: <b>' + costR.toFixed(3) + 'R</b></span>' +
      '<span>Net TP1 R*: <b>+' + netR.toFixed(2) + 'R</b></span>' +
      verdict;
  }

  /* Tutorials 4-10 guide cards */
  function renderTutGuides() {
    var box = document.getElementById('kcTutGuides');
    if (!box) return;
    var guides = DATA.tutorials.filter(function (t) { return t.kind === 'guide'; });
    box.innerHTML = guides.map(function (t) {
      return '<div class="kc-tut-card" id="' + esc(t.id) + '">' +
        '<h4>' + esc(t.title) + '</h4>' +
        '<ol>' + t.steps.map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('') + '</ol>' +
        '<div class="kc-tut-ex">' + esc(t.example) + '</div>' +
      '</div>';
    }).join('');
  }

  /* Minimal accurate inline SVG diagrams for bar & chart patterns (theme-token colors) */
  function patSvg(key) {
    var bull = 'var(--bull, #16A34A)';
    var bear = 'var(--bear, #EF4444)';
    var ink = 'var(--text-2, #94A3B8)';
    var mut = 'var(--border-strong, #334155)';
    var map = {
      'hammer': '<line x1="35" y1="9" x2="35" y2="46" stroke="' + bull + '" stroke-width="2"/><rect x="27" y="12" width="16" height="9" rx="1" fill="' + bull + '"/>',
      'hanging-man': '<line x1="35" y1="9" x2="35" y2="46" stroke="' + bear + '" stroke-width="2"/><rect x="27" y="12" width="16" height="9" rx="1" fill="' + bear + '"/>',
      'shooting-star': '<line x1="35" y1="6" x2="35" y2="43" stroke="' + bear + '" stroke-width="2"/><rect x="27" y="31" width="16" height="9" rx="1" fill="' + bear + '"/>',
      'doji': '<line x1="35" y1="7" x2="35" y2="45" stroke="' + ink + '" stroke-width="2"/><line x1="25" y1="26" x2="45" y2="26" stroke="' + ink + '" stroke-width="2.5"/>',
      'spinning-top': '<line x1="35" y1="7" x2="35" y2="45" stroke="' + ink + '" stroke-width="2"/><rect x="27" y="21" width="16" height="10" rx="1" fill="' + mut + '" stroke="' + ink + '" stroke-width="1"/>',
      'bull-engulf': '<line x1="24" y1="16" x2="24" y2="38" stroke="' + bear + '" stroke-width="1.6"/><rect x="18" y="21" width="12" height="12" rx="1" fill="' + bear + '"/><line x1="45" y1="8" x2="45" y2="44" stroke="' + bull + '" stroke-width="1.8"/><rect x="38" y="13" width="14" height="26" rx="1" fill="' + bull + '"/>',
      'bear-engulf': '<line x1="24" y1="16" x2="24" y2="38" stroke="' + bull + '" stroke-width="1.6"/><rect x="18" y="21" width="12" height="12" rx="1" fill="' + bull + '"/><line x1="45" y1="8" x2="45" y2="44" stroke="' + bear + '" stroke-width="1.8"/><rect x="38" y="13" width="14" height="26" rx="1" fill="' + bear + '"/>',
      'morning-star': '<rect x="10" y="10" width="12" height="24" rx="1" fill="' + bear + '"/><line x1="35" y1="30" x2="35" y2="46" stroke="' + ink + '" stroke-width="1.6"/><rect x="30" y="36" width="10" height="6" rx="1" fill="' + mut + '" stroke="' + ink + '"/><rect x="48" y="12" width="12" height="24" rx="1" fill="' + bull + '"/>',
      'evening-star': '<rect x="10" y="18" width="12" height="24" rx="1" fill="' + bull + '"/><line x1="35" y1="6" x2="35" y2="22" stroke="' + ink + '" stroke-width="1.6"/><rect x="30" y="10" width="10" height="6" rx="1" fill="' + mut + '" stroke="' + ink + '"/><rect x="48" y="16" width="12" height="24" rx="1" fill="' + bear + '"/>',
      'three-soldiers': '<rect x="10" y="30" width="12" height="15" rx="1" fill="' + bull + '"/><rect x="29" y="20" width="12" height="18" rx="1" fill="' + bull + '"/><rect x="48" y="9" width="12" height="20" rx="1" fill="' + bull + '"/>',
      'three-crows': '<rect x="10" y="7" width="12" height="15" rx="1" fill="' + bear + '"/><rect x="29" y="16" width="12" height="18" rx="1" fill="' + bear + '"/><rect x="48" y="26" width="12" height="18" rx="1" fill="' + bear + '"/>',
      'double-bottom': '<line x1="6" y1="22" x2="64" y2="22" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="8,14 21,41 35,22 49,41 62,10" fill="none" stroke="' + bull + '" stroke-width="2" stroke-linejoin="round"/>',
      'double-top': '<line x1="6" y1="30" x2="64" y2="30" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="8,38 21,11 35,30 49,11 62,42" fill="none" stroke="' + bear + '" stroke-width="2" stroke-linejoin="round"/>',
      'hs': '<line x1="6" y1="33" x2="64" y2="33" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="6,41 17,20 26,33 35,8 44,33 53,21 64,43" fill="none" stroke="' + bear + '" stroke-width="2" stroke-linejoin="round"/>',
      'inv-hs': '<line x1="6" y1="19" x2="64" y2="19" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="6,11 17,32 26,19 35,44 44,19 53,31 64,9" fill="none" stroke="' + bull + '" stroke-width="2" stroke-linejoin="round"/>',
      'triple-top': '<line x1="6" y1="32" x2="64" y2="32" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="6,42 15,12 25,32 35,12 45,32 54,12 64,43" fill="none" stroke="' + bear + '" stroke-width="2" stroke-linejoin="round"/>',
      'triple-bottom': '<line x1="6" y1="20" x2="64" y2="20" stroke="' + mut + '" stroke-dasharray="3 2"/><polyline points="6,10 15,40 25,20 35,40 45,20 54,40 64,9" fill="none" stroke="' + bull + '" stroke-width="2" stroke-linejoin="round"/>',
      'rising-wedge': '<line x1="10" y1="32" x2="54" y2="12" stroke="' + bear + '" stroke-width="1.3" stroke-dasharray="3 2"/><line x1="14" y1="44" x2="54" y2="18" stroke="' + bear + '" stroke-width="1.3" stroke-dasharray="3 2"/><polyline points="12,41 22,27 32,33 42,18 50,21 62,42" fill="none" stroke="' + bear + '" stroke-width="2"/>',
      'falling-wedge': '<line x1="10" y1="10" x2="54" y2="32" stroke="' + bull + '" stroke-width="1.3" stroke-dasharray="3 2"/><line x1="14" y1="24" x2="54" y2="38" stroke="' + bull + '" stroke-width="1.3" stroke-dasharray="3 2"/><polyline points="12,13 22,28 32,20 42,35 50,30 62,9" fill="none" stroke="' + bull + '" stroke-width="2"/>',
      'asc-tri': '<line x1="10" y1="18" x2="60" y2="18" stroke="' + ink + '" stroke-width="1.4"/><line x1="10" y1="44" x2="54" y2="20" stroke="' + bull + '" stroke-width="1.3" stroke-dasharray="3 2"/><polyline points="12,42 22,19 32,33 42,19 52,24 62,9" fill="none" stroke="' + bull + '" stroke-width="2"/>',
      'desc-tri': '<line x1="10" y1="34" x2="60" y2="34" stroke="' + ink + '" stroke-width="1.4"/><line x1="10" y1="8" x2="54" y2="32" stroke="' + bear + '" stroke-width="1.3" stroke-dasharray="3 2"/><polyline points="12,10 22,33 32,19 42,33 52,28 62,44" fill="none" stroke="' + bear + '" stroke-width="2"/>',
      'sym-tri': '<line x1="10" y1="10" x2="56" y2="24" stroke="' + ink + '" stroke-width="1.3" stroke-dasharray="3 2"/><line x1="10" y1="42" x2="56" y2="28" stroke="' + ink + '" stroke-width="1.3" stroke-dasharray="3 2"/><polyline points="12,40 22,14 33,36 44,21 54,26" fill="none" stroke="' + ink + '" stroke-width="2"/>',
      'bull-flag': '<line x1="12" y1="44" x2="26" y2="14" stroke="' + bull + '" stroke-width="2.4"/><line x1="26" y1="14" x2="48" y2="20" stroke="' + ink + '" stroke-width="1.2"/><line x1="26" y1="24" x2="48" y2="30" stroke="' + ink + '" stroke-width="1.2"/><polyline points="26,14 34,25 40,18 48,28 60,10" fill="none" stroke="' + bull + '" stroke-width="1.9"/>',
      'bear-flag': '<line x1="12" y1="8" x2="26" y2="38" stroke="' + bear + '" stroke-width="2.4"/><line x1="26" y1="28" x2="48" y2="22" stroke="' + ink + '" stroke-width="1.2"/><line x1="26" y1="38" x2="48" y2="32" stroke="' + ink + '" stroke-width="1.2"/><polyline points="26,38 34,27 40,34 48,24 60,44" fill="none" stroke="' + bear + '" stroke-width="1.9"/>',
      'bull-pennant': '<line x1="12" y1="44" x2="26" y2="12" stroke="' + bull + '" stroke-width="2.4"/><line x1="26" y1="12" x2="50" y2="21" stroke="' + ink + '" stroke-width="1.2"/><line x1="26" y1="30" x2="50" y2="21" stroke="' + ink + '" stroke-width="1.2"/><line x1="50" y1="21" x2="62" y2="9" stroke="' + bull + '" stroke-width="2"/>',
      'bear-pennant': '<line x1="12" y1="8" x2="26" y2="40" stroke="' + bear + '" stroke-width="2.4"/><line x1="26" y1="22" x2="50" y2="31" stroke="' + ink + '" stroke-width="1.2"/><line x1="26" y1="40" x2="50" y2="31" stroke="' + ink + '" stroke-width="1.2"/><line x1="50" y1="31" x2="62" y2="44" stroke="' + bear + '" stroke-width="2"/>',
      'bull-rect': '<rect x="20" y="18" width="28" height="18" fill="none" stroke="' + ink + '" stroke-dasharray="3 2"/><polyline points="8,42 20,18 28,36 36,18 44,36 52,18 62,8" fill="none" stroke="' + bull + '" stroke-width="2"/>',
      'bear-rect': '<rect x="20" y="16" width="28" height="18" fill="none" stroke="' + ink + '" stroke-dasharray="3 2"/><polyline points="8,8 20,34 28,16 36,34 44,16 52,34 62,44" fill="none" stroke="' + bear + '" stroke-width="2"/>',
      'range-box': '<rect x="12" y="16" width="46" height="20" fill="none" stroke="' + ink + '" stroke-dasharray="3 2"/><polyline points="14,34 24,18 35,34 45,18 56,33" fill="none" stroke="' + ink + '" stroke-width="1.8"/>'
    };
    return '<svg viewBox="0 0 70 52" aria-hidden="true">' + (map[key] || map.doji) + '</svg>';
  }

  function biasBadge(bias) {
    var cls = bias === 'BULLISH' ? 'st-available' : (bias === 'BEARISH' ? 'st-disabled' : 'st-planned');
    return '<span class="kc-badge ' + cls + '">' + esc(bias) + '</span>';
  }

  /* Bar & Chart Patterns Reference */
  function renderPatterns() {
    var catBox = document.getElementById('kcPatCatChips');
    var biasBox = document.getElementById('kcPatBiasChips');
    var barGrid = document.getElementById('kcBarPatGrid');
    var chartGrid = document.getElementById('kcChartPatGrid');
    var barWrap = document.getElementById('kcPatCandleWrap');
    var chartWrap = document.getElementById('kcPatChartWrap');
    var cnt = document.getElementById('kcPatCount');
    if (!barGrid || !chartGrid) return;

    var barData = DATA.barPatterns || [];
    var chartData = DATA.chartPatterns || [];

    if (catBox) {
      var cats = [['ALL', 'All (29)'], ['candle', 'Candlestick (11)'], ['reversal', 'Reversal (8)'], ['continuation', 'Continuation / range (10)']];
      catBox.innerHTML = cats.map(function (c) {
        return '<button type="button" class="kc-chip' + (state.patCat === c[0] ? ' is-active' : '') + '" data-pcat="' + c[0] + '">' + c[1] + '</button>';
      }).join('');
      catBox.querySelectorAll('[data-pcat]').forEach(function (b) {
        b.addEventListener('click', function () { state.patCat = b.getAttribute('data-pcat'); renderPatterns(); });
      });
    }
    if (biasBox) {
      var biases = [['ALL', 'All bias'], ['BULLISH', 'Bullish'], ['BEARISH', 'Bearish'], ['NEUTRAL', 'Neutral']];
      biasBox.innerHTML = biases.map(function (b) {
        return '<button type="button" class="kc-chip' + (state.patBias === b[0] ? ' is-active' : '') + '" data-pbias="' + b[0] + '">' + b[1] + '</button>';
      }).join('');
      biasBox.querySelectorAll('[data-pbias]').forEach(function (b) {
        b.addEventListener('click', function () { state.patBias = b.getAttribute('data-pbias'); renderPatterns(); });
      });
    }

    var q = state.query.toLowerCase();
    var bars = barData.filter(function (p) {
      if (state.patCat !== 'ALL' && state.patCat !== 'candle') return false;
      if (state.patBias !== 'ALL' && p.bias !== state.patBias) return false;
      return matchesQuery(p.id + ' ' + p.name + ' ' + p.bias + ' ' + p.rule + ' ' + p.meaning + ' ' + p.trap, q);
    });
    var charts = chartData.filter(function (p) {
      if (state.patCat === 'candle') return false;
      if (state.patCat !== 'ALL' && p.group !== state.patCat) return false;
      if (state.patBias !== 'ALL' && p.bias !== state.patBias) return false;
      return matchesQuery(p.id + ' ' + p.name + ' ' + p.group + ' ' + p.bias + ' ' + p.confirm + ' ' + p.note, q);
    });

    if (barWrap) barWrap.style.display = bars.length ? '' : 'none';
    if (chartWrap) chartWrap.style.display = charts.length ? '' : 'none';
    if (cnt) cnt.textContent = (bars.length + charts.length) + ' of ' + (barData.length + chartData.length) + ' patterns';

    barGrid.innerHTML = bars.map(function (p) {
      return '<article class="kc-pat-card">' +
        '<div class="kc-pat-svg-box">' + patSvg(p.svg) + '</div>' +
        '<div>' +
          '<div class="kc-pat-head"><h4>' + esc(p.name) + '</h4>' + biasBadge(p.bias) + '</div>' +
          '<div class="kc-pat-meta">' +
            '<span><b>Bars:</b> ' + p.bars + ' · <b>Meaning:</b> ' + esc(p.meaning) + '</span>' +
            '<span><b>Rule:</b> ' + esc(p.rule) + '</span>' +
            '<span><b>Confirm:</b> ' + esc(p.confirm) + '</span>' +
            '<span><b>Trap:</b> ' + esc(p.trap) + '</span>' +
          '</div>' +
          '<div class="kc-pat-code">' + esc(p.id) + '</div>' +
        '</div>' +
      '</article>';
    }).join('');

    chartGrid.innerHTML = charts.map(function (p) {
      return '<article class="kc-pat-card">' +
        '<div class="kc-pat-svg-box">' + patSvg(p.svg) + '</div>' +
        '<div>' +
          '<div class="kc-pat-head"><h4>' + esc(p.name) + '</h4>' + biasBadge(p.bias) + '</div>' +
          '<div class="kc-pat-meta">' +
            '<span><b>Type:</b> ' + esc(p.group) + ' · <b>Confirm:</b> ' + esc(p.confirm) + '</span>' +
            '<span><b>Invalidation:</b> ' + esc(p.invalidation) + '</span>' +
            '<span><b>Note:</b> ' + esc(p.note) + '</span>' +
          '</div>' +
          '<div class="kc-pat-code">' + esc(p.id) + '</div>' +
        '</div>' +
      '</article>';
    }).join('');

    if (!bars.length && !charts.length && barWrap) {
      barWrap.style.display = '';
      barGrid.innerHTML = '<div class="kc-empty" style="grid-column:1/-1;">No bar or chart patterns match the current filter.</div>';
    }
    return bars.length + charts.length;
  }

  /* Screenshots Gallery */
  function renderScreenshots() {
    var grid = document.getElementById('kcShotsGrid');
    if (!grid) return;
    grid.innerHTML = DATA.screenshots.map(function (s) {
      return '<article class="kc-shot-card" id="' + esc(s.id) + '">' +
        '<div class="kc-shot-img-wrap"><img src="' + esc(s.src) + '" alt="' + esc(s.title) + '" loading="lazy"></div>' +
        '<div class="kc-shot-meta">' +
          '<div class="kc-shot-head"><h3>' + esc(s.title) + '</h3><a href="' + esc(s.route) + '">Open module</a></div>' +
          '<p class="kc-shot-caption">' + esc(s.caption) + '</p>' +
          '<ul class="kc-ann-list">' +
            s.annotations.map(function (a) {
              return '<li><span class="kc-ann-num">' + a.num + '</span><span><strong style="color:var(--text-1);font-weight:500;">' + esc(a.title) + ':</strong> ' + esc(a.text) + '</span></li>';
            }).join('') +
          '</ul>' +
        '</div>' +
      '</article>';
    }).join('');
  }

  /* Glossary */
  function renderGlossary() {
    var grid = document.getElementById('kcGlossaryGrid');
    var cnt = document.getElementById('kcGlossaryCount');
    if (!grid) return;
    var q = (state.glossaryQuery || state.query).toLowerCase();
    var items = DATA.glossary.filter(function (g) {
      return matchesQuery(g.term + ' ' + g.def + ' ' + g.use + ' ' + g.ex, q);
    });
    if (cnt) cnt.textContent = items.length + ' of ' + DATA.glossary.length + ' terms';
    if (!items.length) {
      grid.innerHTML = '<div class="kc-empty" style="grid-column:1/-1;">No glossary terms match "' + esc(q) + '".</div>';
      return items.length;
    }
    grid.innerHTML = items.map(function (g) {
      return '<div class="kc-gterm">' +
        '<h4>' + esc(g.term) + '</h4>' +
        '<p>' + esc(g.def) + '</p>' +
        '<p style="color:var(--text-1);font-size:0.81rem;"><strong>In TradeAI PRO:</strong> ' + esc(g.use) + '</p>' +
        '<small>Example: ' + esc(g.ex) + '</small>' +
      '</div>';
    }).join('');
    return items.length;
  }

  /* FAQ */
  function renderFaqs() {
    var chips = document.getElementById('kcFaqChips');
    var list = document.getElementById('kcFaqList');
    var cnt = document.getElementById('kcFaqCount');
    if (!chips || !list) return;
    var cats = ['ALL', 'Signals', 'AI & ML', 'Paper Trading', 'Backtesting', 'Data & UI'];
    chips.innerHTML = cats.map(function (c) {
      return '<button type="button" class="kc-chip' + (state.faqCat === c ? ' is-active' : '') + '" data-fcat="' + esc(c) + '">' + (c === 'ALL' ? 'All topics' : esc(c)) + '</button>';
    }).join('');
    chips.querySelectorAll('[data-fcat]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.faqCat = btn.getAttribute('data-fcat');
        renderFaqs();
      });
    });
    var q = state.query.toLowerCase();
    var items = DATA.faqs.filter(function (f) {
      if (state.faqCat !== 'ALL' && f.cat !== state.faqCat) return false;
      return matchesQuery(f.cat + ' ' + f.q + ' ' + f.a, q);
    });
    if (cnt) cnt.textContent = items.length + ' of ' + DATA.faqs.length + ' answers';
    if (!items.length) {
      list.innerHTML = '<div class="kc-empty">No FAQ entries match the current filter.</div>';
      return items.length;
    }
    list.innerHTML = items.map(function (f) {
      return '<details class="kc-faq"' + (q ? ' open' : '') + '>' +
        '<summary><span>' + esc(f.q) + '</span><span class="kc-badge st-planned">' + esc(f.cat) + '</span></summary>' +
        '<p>' + esc(f.a) + '</p>' +
        '<a href="' + esc(f.link) + '" style="font-size:0.82rem;">' + esc(f.linkLabel) + '</a>' +
      '</details>';
    }).join('');
    return items.length;
  }

  /* Global Search Sync */
  function applyGlobalSearch(val) {
    state.query = String(val || '').trim();
    var invN = renderInventory();
    var guiN = renderGuides();
    var gloN = renderGlossary();
    var faqN = renderFaqs();
    var patN = renderPatterns();
    var banner = document.getElementById('kcSearchBanner');
    var sum = document.getElementById('kcSearchSummary');
    if (banner && sum) {
      if (state.query) {
        banner.classList.add('is-on');
        sum.textContent = 'Matches for "' + state.query + '": ' + invN + ' features · ' + guiN + ' guides · ' + patN + ' patterns · ' + gloN + ' glossary · ' + faqN + ' FAQ';
      } else {
        banner.classList.remove('is-on');
      }
    }
  }

  /* Optional read-only live status probe (on demand only -> zero console noise offline) */
  function initLiveStatusCheck() {
    var btn = document.getElementById('kcCheckLiveBtn');
    var msg = document.getElementById('kcLiveStatusMsg');
    if (!btn || !msg) return;
    btn.addEventListener('click', function () {
      btn.disabled = true;
      btn.textContent = 'Checking...';
      Promise.allSettled([
        fetch('/api/intelligence/learning-status', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; }),
        fetch('/api/market-control/status', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; })
      ]).then(function (res) {
        var learn = res[0].status === 'fulfilled' ? res[0].value : null;
        var mc = res[1].status === 'fulfilled' ? res[1].value : null;
        var parts = [];
        if (mc && typeof mc === 'object') {
          parts.push('Crypto/Forex switch: ' + (mc.crypto_forex_enabled ? 'ON' : 'OFF (read-only research permitted off-hours)'));
        }
        if (learn && typeof learn === 'object' && Array.isArray(learn.markets)) {
          parts.push('AI Learning markets tracked: ' + learn.markets.length + ' (' + (learn.drift_report ? learn.drift_report.action : 'checked') + ')');
        }
        msg.textContent = parts.length
          ? 'Live read-only check OK — ' + parts.join(' · ')
          : 'Live backend unreachable right now; displaying verified static snapshot (2026-12-28).';
      }).catch(function () {
        msg.textContent = 'Live backend unreachable right now; displaying verified static snapshot (2026-12-28).';
      }).finally(function () {
        btn.disabled = false;
        btn.textContent = 'Check live status';
      });
    });
  }

  /* Boot */
  initTheme();
  initSidebar();
  renderSummaryKpis();
  renderWorkflow();
  renderInventory();
  renderGuides();
  renderJourneys();
  renderSignalDemo();
  updateRiskCalc();
  updateRrCalc();
  renderTutGuides();
  renderPatterns();
  renderScreenshots();
  renderGlossary();
  renderFaqs();
  initLiveStatusCheck();
  initTocScrollSpy();

  /* Event Wiring */
  var gs = document.getElementById('kcGlobalSearch');
  if (gs) {
    gs.addEventListener('input', function () { applyGlobalSearch(gs.value); });
  }
  var clr = document.getElementById('kcClearSearchBtn');
  if (clr && gs) {
    clr.addEventListener('click', function () { gs.value = ''; applyGlobalSearch(''); });
  }
  var gls = document.getElementById('kcGlossarySearch');
  if (gls) {
    gls.addEventListener('input', function () { state.glossaryQuery = gls.value.trim(); renderGlossary(); });
  }
  var rst = document.getElementById('kcResetJourneyBtn');
  if (rst) {
    rst.addEventListener('click', function () {
      var prefix = state.journeyTier + ':';
      Object.keys(state.progress).forEach(function (k) {
        if (k.indexOf(prefix) === 0) delete state.progress[k];
      });
      saveProgress();
      renderJourneys();
    });
  }
  document.querySelectorAll('#kcSignalPresets [data-sig]').forEach(function (b) {
    b.addEventListener('click', function () {
      state.signalPreset = b.getAttribute('data-sig');
      renderSignalDemo();
    });
  });
  ['kcCap', 'kcRiskPct', 'kcEntry', 'kcSl'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('input', updateRiskCalc);
  });
  ['kcRrEntry', 'kcRrSl', 'kcRrTp', 'kcRrBps'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('input', updateRrCalc);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === '/' && document.activeElement !== gs && !/INPUT|TEXTAREA|SELECT/.test((document.activeElement || {}).tagName || '')) {
      e.preventDefault();
      if (gs) gs.focus();
    }
  });
})();
