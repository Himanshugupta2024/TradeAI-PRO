# Session Radar — Time-Aware Cross-Market Scanner (Plan)

**Status:** Ready for Implementation (awaiting user approval to edit code)  
**Authoritative Path:** `docs/plans/session-radar.md`  
**Mode:** Paper-trading research only (zero live broker execution, zero paid API keys required)  
**Created:** 2026-12-28 (IST)

---

## 1. Outcome

### Triggering Problem
TradeAI PRO splits `Crypto`, `Forex`, `Commodities`, and `NSE` across separate tabs and scanners. When a user logs in at a specific IST hour (for example **19:00 IST / 7:00 PM**), there is no single view showing **which markets are open and in peak liquidity right now**, nor a single **`Scan Open Markets`** button returning the best **paper-only** setups (or an honest `STAND DOWN`).

### Intended Behavior
1. **Instant Session Clock (0 external API calls on load):**
   - Renders a compact **Session Radar** strip at the top of `overviewTab` and tiny `PEAK / LIVE` dot badges on sidebar market links (`GLOBAL MARKETS`: `Crypto`, `Forex`, `Commodities`; plus `NSE` when enabled).
   - Evaluates real DST-aware sessions (`Europe/London`, `America/New_York`, `Asia/Kolkata` via `zoneinfo`).
   - Example at **19:00 IST (Dec 28, winter)**:
     - `Forex`: `PEAK` — London + NY Overlap (`EUR/USD`, `GBP/USD`, `USD/CAD`; `INR` pairs closed after `17:00 IST`)
     - `Commodities`: `PEAK` — COMEX + London Overlap (`GOLD`, `SILVER`, `CRUDEOIL`; MCX hours ref `09:00–23:30 IST`, delayed Yahoo proxy badge)
     - `Crypto`: `LIVE` — 24/7 (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`)
     - `NSE`: `CLOSED` (reopens `09:15 IST`, EOD swing only) — **completely omitted if admin turns NSE off**.
2. **Admin-Gated Market Visibility (`remove nse when nse is off by admin`):**
   - Reads `get_market_focus_state()` (`agents/execution/market_control.py`).
   - When `nse_enabled == False` (or `active_focus in ("crypto", "forex")`), **NSE is completely excluded** from the Session Radar strip, sidebar live dots, scan execution, Top Setups ranking, and Blocked list (not shown even as `CLOSED`).
   - Same exclusion rule applies to `crypto_enabled == False` and `forex_enabled == False`.
   - `Commodities` respects `settings.COMMODITY_ENABLED` and hides when `active_focus == "nse"`.
3. **One-Tap `Scan Open Markets` Button:**
   - User clicks `Scan Open Markets` (`POST /api/session-radar/scan`, `60s` per-process cooldown, `Cache-Control: private, no-store`).
   - Runs **only eligible & currently active markets** sequentially/bounded (staying inside Render Free 512MB RAM and Twelve Data daily quota).
   - Returns:
     - **Top 3–5 Gatekeeper-approved paper setups** ranked by `session_score × setup_quality × rr_score × freshness_score`.
     - If `0` setups pass filters: explicit **`STAND DOWN — No high-conviction setup right now`** state (never forces a trade).
     - Collapsible **`Watching / Blocked`** list with explicit veto reasons (e.g., `R:R < 1.5x`, `TIMEFRAME_15M_DISABLED`, `EVENT_BLACKOUT`, `HTF_SIDEWAYS`, `STALE_OR_DELAYED`, `UNAVAILABLE_REGION_451`).
4. **Click-Through Action:**
   - Each winning setup card opens the corresponding terminal chart (`Open in Terminal` — `/crypto?sym=...&tf=4h`, `#forexTab`, `#commodityTab`, or NSE symbol view) for human review before taking any paper trade.

### Acceptance Criteria (Source & Status)
- **[Decided — user 2026-12-28]** All 4 markets supported (`Crypto`, `Forex`, `Commodities`, `NSE`), with open/peak sessions ranked first.
- **[Decided — user 2026-12-28]** When NSE is disabled by admin (`nse_enabled=False` or `active_focus` excludes NSE), NSE is completely removed from radar cards, scan execution, and rankings.
- **[Decided — user 2026-12-28]** Instant 0-cost IST session status on load; fresh scan runs only on explicit **`Scan Open Markets`** click (`60s` cooldown).
- **[Decided — user 2026-12-28]** Placed as compact strip at top of `overviewTab` + subtle `PEAK / LIVE` dots on sidebar `GLOBAL MARKETS` entries (matching user screenshot).
- **[Decided — user 2026-12-28]** Strict Top 3–5 Gatekeeper-pass setups + honest `STAND DOWN` + collapsible `Blocked / Watching` list.
- **[Decided — user 2026-12-28]** Default timeframes: `1H / 4H` for global (`Crypto`, `Forex`, `Commodities`), `Daily / Swing` for `NSE`; `15m` noisy crypto setups excluded.
- **[Decided — user 2026-12-28]** Action button jumps to target terminal chart (`Open in Terminal`), paper-only.
- **[Inferred]** Every card displays explicit data provenance (`Binance Spot/Live`, `Yahoo Delayed Proxy`, `Twelve Data Cached`), DST-safe IST time, and never emits synthetic prices or fake R:R when upstream fails.

---

## 2. Approach (Smallest Vertical Slice)

Reuses existing scanners and session helpers; adds **one thin aggregator module**, **one thin router**, **one JS/UI strip**, and **strict Worker no-store bypass**. Zero new pip/npm dependencies, zero DB schema migrations.

### Affected Files & Interfaces

1. **New:** `agents/market_intelligence/session_radar.py`
   - `get_session_matrix(dt_utc: Optional[datetime] = None) -> Dict[str, Any]`
     - Pure DST-aware clock using `zoneinfo` (`Asia/Kolkata`, `Europe/London`, `America/New_York`).
     - Reuses `get_market_focus_state()` (`agents/execution/market_control.py`), `get_mcx_session_status()` & `get_global_commodity_session_status()` (`agents/data_ingestion/commodity_fetcher.py`), `is_nse_activity_window_active()` (`agents/execution/market_control.py`).
     - Filters out disabled markets **before** building the returned `markets` list (`nse_enabled=False` → NSE key/item absent).
     - Computes per-market `status` (`PEAK` | `LIVE` | `OFF_PEAK` | `CLOSED`), `session_label`, `best_symbols`, `default_timeframes`, `next_transition_ist`, `data_provenance`, and `data_delay_note`.
   - `build_session_radar_snapshot(dt_utc: Optional[datetime] = None) -> Dict[str, Any]`
     - Zero external network calls: combines `get_session_matrix()` + last persisted radar snapshot from `runtime_state` key `session_radar:latest:v1` (if any), stripping any market that is currently disabled by admin (so cached NSE results vanish immediately after admin disables NSE!).
   - `run_session_radar_scan(force_refresh: bool = False, dt_utc: Optional[datetime] = None) -> Dict[str, Any]`
     - Thread-safe `_SCAN_LOCK` + `60s` cooldown (`cooldown_remaining_sec` returned when throttled, no error crash).
     - Sequentially scans **only markets that are enabled AND open** (plus NSE only if enabled & open — when closed, skips live NSE refresh and optionally reads cached `overview_intelligence` EOD swing count if NSE enabled):
       - **Crypto (`1h`/`4h`, `BTCUSDT,ETHUSDT,SOLUSDT`):** calls `scan_crypto_mtf_setups(...)` (`agents/market_intelligence/crypto_mtf_scanner.py`). Catches HTTP 451 / network errors cleanly and marks `status="UNAVAILABLE"` with explicit `reason`.
       - **Commodities (`GOLD,SILVER,CRUDEOIL,BRENT,NATURALGAS,COPPER`):** calls `scan_commodity_mtf_setups(...)` (`agents/market_intelligence/commodity_scanner.py`, delayed Yahoo proxy, keeps `data_delay_note`).
       - **Forex (cache-first!):** reads `latest_forex_scan:v1` / `_scan_cache`; only calls `scan_all_forex(force_refresh=False)` when cache is stale beyond `FOREX_CACHE_MINUTES` and Twelve Data budget allows — **never** `force_refresh=True` on every click.
       - **NSE (only if `nse_enabled=True`):** reads cached `svc._compute_overview_intelligence(False)` (respects `active_focus` and Render RAM).
     - Normalizes all rows into a single schema (`market`, `symbol`, `direction`, `timeframe`, `entry`, `sl`, `tp1`, `rr`, `verdict`, `score`, `reason_codes`, `data_source`, `freshness`, `target_url`).
     - Gatekeeper rule: only `APPROVED_PAPER` / `QUALIFIED` rows with `rr >= 1.5` and `timeframe != "15m"` (for crypto) enter `top_setups` (capped at 5). Everything else goes to `blocked_setups` (capped at 12, sorted by closest-to-passing).
     - If `top_setups` is empty → `posture: "STAND_DOWN"`; else `posture: "ACTIONABLE"`.
     - Persists snapshot to `runtime_state` key `session_radar:latest:v1` (non-fatal on DB write failure / read-only ACL).
   - **Per-Agent / Worker Contract (modular separation):**
     - *Session Clock Worker (`get_session_matrix`)*: Goal = DST-accurate open/peak state per enabled market; Inputs = `dt_utc`, `market_focus`, `settings`; Outputs = filtered `markets[]`; Constraints = 0 I/O, `<5ms`; Failure = falls back to safe `UNKNOWN` status without guessing live.
     - *Cross-Market Ranker (`run_session_radar_scan`)*: Goal = return Top 3–5 honest paper setups or `STAND_DOWN`; Inputs = enabled open markets + cached/bounded scanner outputs + `risk_state`; Outputs = `{ posture, markets, top_setups, blocked_setups, errors, cooldown_remaining_sec, scanned_at_ist }`; Constraints = 512MB RAM sequential, cache-first Forex, no 15m crypto, paper-only; Failure = partial market failure degrades only that market entry with explicit `reason`, never fabricates rows.

2. **New:** `api/routers/session_radar.py` (registered in `api/app.py` / router list)
   - `GET /api/session-radar` → calls `asyncio.to_thread(build_session_radar_snapshot)`. Strict `Cache-Control: private, no-store, must-revalidate`.
   - `POST /api/session-radar/scan` → calls `asyncio.to_thread(run_session_radar_scan)`. Strict `Cache-Control: private, no-store, must-revalidate`. Returns `200` with `throttled: true` and last snapshot when inside 60s cooldown.

3. **Edge Routing:** `src/worker.js`
   - Add `pathname.startsWith("/api/session-radar")` to the private `no-store` bypass block alongside `/api/crypto/mtf-setups` & `/api/commodity/mtf-setups` (`L257-258`) so admin toggles (`nse_enabled=false`) take effect immediately with zero stale edge cache.

4. **UI Integration (minimal, using `dashboard/tokens.css` variables only):**
   - `dashboard/index.html`:
     - Add compact `#sessionRadarCard` inside `#overviewTab` right under `#marketSessionBanner`, before `#statsStrip` (clean Obsidian Quant Terminal styling, `--font-num` for clocks/R:R/entry/SL/TP1, mobile `390×844` stacked wrap, Dark & Light AA contrast).
     - Add lightweight dot-badge `<span class="sr-live-dot" id="navDotCrypto|Forex|Commodity"></span>` on sidebar `GLOBAL MARKETS` links (and NSE nav item only when enabled).
   - **New small module:** `dashboard/session_radar.js` (loaded cleanly from `index.html`, safe DOM creation / `escapeHtml` + `data-*` event delegation — zero inline JS string concatenation):
     - Loads `GET /api/session-radar` on overview init and whenever `applyMarketFocusToDashboard` runs.
     - Wires **`Scan Open Markets`** button (in-flight lock, cooldown countdown label, loading skeleton, error retry, honest `STAND DOWN` empty state).
     - Renders winning cards with `Open in Terminal` click-through (for Crypto: `/crypto?sym=...&tf=...` — double-check `crypto.html` query-param deep-link handling during implementation!).
   - `dashboard/app.js`:
     - Call `window.refreshSessionRadar && window.refreshSessionRadar()` inside `applyMarketFocusToDashboard()` so toggling NSE off updates the Session Radar immediately.

5. **Optional Small Deep-Link Hook (verify first before editing):**
   - Check if `dashboard/crypto.html` reads `?sym=` / `?tf=` on load; if not, add a tiny 6-line safe parser (allowlisted symbol + timeframe) so clicking a Crypto winning card opens that exact chart and timeframe.

### Migration Order
1. `agents/market_intelligence/session_radar.py` + unit tests (`tests/test_session_radar.py`)
2. `api/routers/session_radar.py` + wire router + API smoke test in `.github/workflows/ci.yml`
3. `src/worker.js` private bypass + test in `tests/test_worker_scheduled.js`
4. `dashboard/session_radar.js` + `dashboard/index.html` + `dashboard/app.js` hook (+ `?sym`/`?tf` deep link in `crypto.html` if absent)
5. Visual verification on `http://localhost:8000` (`1440×900` & `390×844`, Dark & Light)

---

## 3. Decisions Log

| # | Question | Choice | Decided By / Date | Evidence / Rationale | What Would Flip It |
|---|----------|--------|-------------------|----------------------|-------------------|
| D1 | Market Universe | All 4 (`Crypto`, `Forex`, `Commodities`, `NSE`), **omit NSE completely when `nse_enabled=False`** (same for disabled Crypto/Forex/Commodity) | User, 2026-12-28 (`remove nse when nse is off by adimn , all yes`) | `get_market_focus_state()` already stores `nse_enabled`, `crypto_enabled`, `forex_enabled`, `active_focus` | If `commodity_enabled` is added to `market_focus` DB schema |
| D2 | Scan Trigger | Instant 0-cost IST clock + cached snapshot on load; manual `Scan Open Markets` click (`60s` cooldown) | User, 2026-12-28 (`all yes`) | Protects Render Free 512MB RAM and Twelve Data daily cap | Paid dedicated server / unlimited market-data plan |
| D3 | UI Placement | Compact top strip in `#overviewTab` + subtle sidebar `PEAK / LIVE` dots | User, 2026-12-28 (`all yes`) | Visible immediately after login without sidebar clutter | User explicitly asks for dedicated `/now` page |
| D4 | Output Strictness | Top 3–5 Gatekeeper-approved setups + honest `STAND DOWN` + collapsible `Blocked / Watching` list | User, 2026-12-28 (`all yes`) | Prevents forced/low-R:R trades (like BTC 15m SL hit) | User requests full multi-symbol screener matrix |
| D5 | Default Timeframes | `1H / 4H` for global markets, `Daily / Swing` for NSE; exclude `15m` crypto | User, 2026-12-28 (`all yes`) | Aligns with `TIMEFRAME_15M_DISABLED` policy | Validated 15m edge with OOS skill > 0 |
| D6 | Winning Card Action | `Open in Terminal` click-through (human review before paper entry) | User, 2026-12-28 (`all yes`) | Avoids blind entries; keeps paper-desk review intact | Explicit v2 request for 1-click `Track Paper` |
| D7 | DST Handling | Use `zoneinfo` (`Europe/London`, `America/New_York`, `Asia/Kolkata`) instead of hardcoded IST strings | Engineering default (unverified by user yet) | `FOREX_SESSIONS` static IST strings drift by 1h during BST/EDT | None (strictly more accurate) |
| D8 | Commodities under `active_focus="nse"` | Hide `Commodities` when `COMMODITY_ENABLED=False` or `active_focus=="nse"`; keep visible when `active_focus=="all"` even if `nse_enabled=False` | Assumption (routine default) | `market_focus` DB schema lacks `commodity_enabled` column | Adding `commodity_enabled` flag in admin panel |

### Unverified Assumptions / Known Risks
- **Render US IP Binance 451:** Live Render backend previously logged `HTTP Error 451` on Binance REST calls. Backend scan degrades Crypto honestly (`UNAVAILABLE_REGION_451`) rather than crashing or fabricating prices; client-side/Worker fallback via `data-api.binance.vision` can be added as follow-up if needed.
- **Twelve Data Free Daily Cap:** Forex relies strictly on cache-first `latest_forex_scan:v1` + `FOREX_CACHE_MINUTES`. Stale/empty Forex cache shows `CACHE_WARMING / QUOTA_SAFE` honestly.
- **Commodity Parity:** Yahoo COMEX/NYMEX futures are delayed proxies; MCX parity INR excludes import duty, GST, and local basis.
- **Existing Uncommitted Changes:** `dashboard/crypto.html`, `agents/execution/signal_lifecycle.py`, and `tests/test_signal_lifecycle.py` have uncommitted work from prior turns — keep isolated (commit/deploy separately or clearly confirm with user before editing `crypto.html` for deep links).

---

## 4. Boundaries (Out of Scope for v1)
- No live broker order placement (strictly paper-only).
- No paid market-data APIs or new third-party dependencies.
- No schema changes to `market_focus` (`POST /api/market-control/focus`).
- No direct `Track Paper` button on Session Radar cards (click-through to terminal first).
- No `Intraday vs Swing` user preference form/toggle (v2 candidate).
- No background cron auto-scanning all 4 markets (manual scan + 60s cooldown only).

---

## 5. Verification Plan

| Acceptance Criterion | Verification Method | Expected Result / Failure Behavior |
|---|---|---|
| 19:00 IST winter session matrix | Unit test `pytest tests/test_session_radar.py` with fixed `dt_utc=2026-12-28T13:30:00Z` | `Forex=PEAK` (`INR` closed), `Commodities=PEAK` (delayed proxy note), `Crypto=LIVE`, `NSE=CLOSED` (when `nse_enabled=True`) |
| Summer DST shift (July) | Unit test with `dt_utc=2026-07-15T12:30:00Z` (18:00 IST, BST+EDT) | Overlap shifts 1h earlier accurately via `zoneinfo` |
| Admin disables NSE (`nse_enabled=False`) | Unit test on `get_session_matrix`, `build_session_radar_snapshot` (even with stale cached NSE row in `runtime_state`), and `run_session_radar_scan` | `"NSE"` completely absent from `markets`, `top_setups`, `blocked_setups`, and never called |
| Single-market `active_focus="crypto"` | Unit test | Only `Crypto` present; `NSE`, `Forex`, `Commodities` excluded |
| `STAND DOWN` honesty | Unit test with all setups failing `R:R < 1.5x` or `NO_TRADE` or `15m` | `posture == "STAND_DOWN"`, `top_setups == []`, veto reasons visible in `blocked_setups` |
| Partial provider failure (Binance 451) | Unit test mocking Crypto exception + healthy Commodity setup | Does not 500; Crypto marked `UNAVAILABLE` with reason, Commodity setup still returned |
| 60s cooldown & private edge header | FastAPI route test + `node tests/test_worker_scheduled.js` | Second scan inside 60s returns `throttled=True` + cached snapshot; `Cache-Control: private, no-store` preserved by Worker |
| XSS-safe frontend rendering | Node unit test injecting adversarial symbol/reason strings | Escaped safely, zero inline `onclick` JS string interpolation |
| API import smoke | `.github/workflows/ci.yml` check including `api.routers.session_radar` | Imports cleanly (`0` errors) |
| Visual UI verification | Local Uvicorn (`0.0.0.0:8000`) + browser subagent at `1440×900` & `390×844` (Dark & Light) | Strip renders crisply with `tokens.css`, `--font-num` tabular alignment, `0` clipping/overlap, `0` console/CSP/HTTP >=400 errors; clicking `Scan Open Markets` transitions idle → loading → results/`STAND DOWN` |

---

## 6. Docs to Update in Same Change
- `AGENTS.md` (only if new Session Radar / `/api/session-radar` contract needs recording under Learned Workspace Facts — no speculative rewrites).

## 7. Recovery / Rollback
- Purely additive feature: zero DB migrations, zero destructive writes.
- Rollback = revert the Session Radar commit (or remove `api.routers.session_radar` registration + `#sessionRadarCard` include); `session_radar:latest:v1` key in `runtime_state` is harmless and ignored by all other modules.
