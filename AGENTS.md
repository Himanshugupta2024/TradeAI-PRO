<!-- code-review-graph MCP tools -->
## MCP Tools: code-review-graph

**IMPORTANT: This project has a knowledge graph. ALWAYS use the
code-review-graph MCP tools BEFORE using Grep/Glob/Read to explore
the codebase.** The graph is faster, cheaper (fewer tokens), and gives
you structural context (callers, dependents, test coverage) that file
scanning cannot.

### When to use graph tools FIRST

- **Exploring code**: `semantic_search_nodes` or `query_graph` instead of Grep
- **Understanding impact**: `get_impact_radius` instead of manually tracing imports
- **Code review**: `detect_changes` + `get_review_context` instead of reading entire files
- **Finding relationships**: `query_graph` with callers_of/callees_of/imports_of/tests_for
- **Architecture questions**: `get_architecture_overview` + `list_communities`

Fall back to Grep/Glob/Read **only** when the graph doesn't cover what you need.

### Key Tools

| Tool | Use when |
|------|----------|
| `detect_changes` | Reviewing code changes — gives risk-scored analysis |
| `get_review_context` | Need source snippets for review — token-efficient |
| `get_impact_radius` | Understanding blast radius of a change |
| `get_affected_flows` | Finding which execution paths are impacted |
| `query_graph` | Tracing callers, callees, imports, tests, dependencies |
| `semantic_search_nodes` | Finding functions/classes by name or keyword |
| `get_architecture_overview` | Understanding high-level codebase structure |
| `refactor_tool` | Planning renames, finding dead code |

### Workflow

1. The graph auto-updates on file changes (via hooks).
2. Use `detect_changes` for code review.
3. Use `get_affected_flows` to understand impact.
4. Use `query_graph` pattern="tests_for" to check coverage.

## Learned User Preferences

- Prefers trading-bot and platform explanations in Hinglish (Roman script, professional tone) when the conversation is in that style.
- Expects explicit clarity on which metrics are live or exchange-sourced versus synthetic or placeholder, especially when discussing real capital.
- Prefers free or keyless data paths first for news and market context (RSS, public HTTP); treats paid API keys as optional add-ons; for the context layer specifically, paid MarketAux/RapidAPI paths stay off unless `CONTEXT_USE_PAID_APIS` is enabled with keys.
- For high-volatility crypto (including meme-style names), prefers product framing as market data plus risk education rather than buy recommendations.
- For SwingSpectrum, expects a daily auto-suggested shortlist framed as "morning-buy / before-close-exit" candidates (positional-intraday framing on daily/EOD bars), not a raw scanner dump.
- For the Forex module, treats "paper trading only, NO live broker integration ever, zero-cost free APIs only" as a hard non-negotiable product rule, not just a default.
- Ships on Render and expects deployment notes to call out free-tier limits (no persistent disk on `plan: free` web services, idle sleep, and small-RAM/OOM risk during heavy ML stack imports).
- Expects agents to run shell commands locally and verify outcomes rather than only suggesting steps.
- Adheres strictly to the 'unslop' contract (from https://github.com/theclaymethod/unslop, installed in user skills): avoids robotic AI tells, throat-clearing, generic filler, inflated buzzwords ("tapestry", "delve", "testament to", "game-changer"), sycophancy, and moralizing codas; preserves concrete facts, technical definitions, exact numbers, and direct human-like engineering tone.

## Learned Workspace Facts

- Session focus centers on NSE equities and crypto (e.g. Binance/CCXT); a Twelve Data–backed forex path (`agents/data_ingestion/forex_fetcher.py`, `agents/market_intelligence/forex_scanner.py`) supports the dashboard Forex tab alongside those assets (paper-only execution framing).
- FastAPI app is imported as `server:app`; HTTP/WebSocket routes and shared service state live under the `api/` package with a thin `server.py` bootstrap.
- Two `nse_fetcher.py` files are intentional: `agents.market_intelligence` for dashboard/API usage and `agents.data_ingestion` for batch ingestion; see `docs/nse_fetcher_modules.md`.
- Default automated test runs skip live-API integration tests: `pytest -m "not integration"`.
- Trading flow vocabulary uses `LONG`/`SHORT`/`SKIP`/`HOLD` aligned across signal generation, runners, backtester, and paper execution (avoid relying only on legacy `BUY`/`SELL`).
- GitHub Actions CI runs Python tests and a `tradvix-app` job (install, lint, build).
- Options/PCR dashboard UI and related FastAPI routes (`/api/pcr`, `/api/broker/status`) plus broker-only option-chain code were removed per user direction; trustworthy OI still needs a broker or NSE-capable feed if that surface returns.
- Market context for signals is built in `agents/data_ingestion/context_fetcher.py` (`ContextFetcher`): blends 24h and 7d news-style sentiment into `context_score` (tunable via `CONTEXT_NEWS_WEIGHT_24HR` / `CONTEXT_NEWS_WEIGHT_7D`); default NSE path is Google News RSS, crypto uses public endpoints plus RSS buckets; MarketAux and RapidAPI calendar extras only when `CONTEXT_USE_PAID_APIS=true` with keys; sentiment is heuristic, not guaranteed edge.
- Swing setups come from `agents/market_intelligence/swing_scanner.py` (SwingSpectrum: confluence, dedupe, daily/EOD-style bars—not intraday LTP); per-symbol lookup uses `/api/swing/symbol/{symbol}` with OHLCV fallback via `fetch_arbitrary_symbol`, including a `{SYM}.NS` yFinance bypass when mapped `fetch_ohlcv` fails (index-style names skip the `.NS` suffix); when OHLCV resolves but nothing qualifies, the dashboard may still show the generic `No swing setups passed filters (R:R, regime gate, bar age, pattern rules) for {SYMBOL}` string, while the JSON response can carry a more specific `message` plus `swing_scan` stage counters (`raw_pattern_count`, `after_rr_count`, `after_regime_count`, `blocked`, etc.) so empty results distinguish “no pattern matched” from R:R or regime gating.
- Render Blueprint (`render.yaml`): web service `trading-api` runs `uvicorn server:app` with `healthCheckPath: /api/health`; free-tier web cannot attach persistent disks (ephemeral SQLite in Blueprint unless Postgres is wired); Blueprint sets `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `MKL_NUM_THREADS` / `NUMEXPR_NUM_THREADS` to `1`; `requirements.txt` pins `xgboost>=2.0.0,<2.1.0` on Linux to avoid pip pulling `nvidia-nccl-cu12`; `api/app.py` lifespan runs `init_db()` via `await asyncio.to_thread(init_db)`.
- Dashboard static delivery: `FileResponse` + `_DASH_HTML_HEADERS` (`Cache-Control: no-store, must-revalidate`) for `/`, `/landing`, `/crypto` in `api/routes.py`; `dashboard/crypto.html` bar charts use `measureCanvasLayoutWidth` plus `ResizeObserver` on `#coinDetailChartWrap`; `/ws/prices` sends a lightweight server JSON ping about every 20 seconds; `dashboard/app.js` reconnects WebSockets with exponential backoff and jitter (`_wsReconnectBackoffMs`, `readyState < 2`); `/favicon.ico` is served from `STATIC_DIR` for the API host; optional `SELF_PING_ENABLED` HTTP self-ping in `api/app.py` uses `httpx` (see `requirements.txt`).
- Forex (Twelve Data, paper-only framing) config lives in `config/settings.py`: `FOREX_SYMBOLS` = INR pairs (`USD/INR`, `EUR/INR`, `GBP/INR`, `JPY/INR`) + majors (`EUR/USD`, `GBP/USD`, `USD/JPY`, `AUD/USD`, `USD/CAD`); `FOREX_TIMEFRAMES = ["1h", "4h", "1day"]` with swing primary `4h`+`1day`; `FOREX_SESSIONS` maps IST windows for `ASIAN`/`LONDON`/`NEWYORK`/`NSE_INR` (09:00–17:00 IST) with per-session best-pair hints; INR pairs follow NSE hours so show inactive outside IST cash hours; Twelve Data free tier has a daily cap + tight per-minute credit budget, so keep blocking work off the FastAPI event loop (`asyncio.to_thread`) and pace/batch calls; Twelve Data HTTP uses underscore symbol form (`EUR/USD` → `EUR_USD`), convert at the fetcher boundary.
- Windows Local Server Binding: When running Uvicorn locally on Windows 11, bind host to `0.0.0.0` (not `127.0.0.1`) so that browser traffic resolving `localhost` to IPv6 `[::1]:8000` does not trigger connection refused (`WSAECONNREFUSED`).
- Cloudflare Pages Python Pin: Build runner uses `asdf` which defaults to Python 3.14+ if unset, breaking binary wheels (`numba`, `pandas`). Keep `.python-version` pinned to `3.12.7` alongside `runtime.txt`.
- Model Bundle & Cloud Limits Contract:
  - Models are trained externally (GitHub Actions cron, Kaggle GPU, Google Colab) using `scripts/train_and_publish.py` and published directly to Supabase `runtime_state` key `model_bundle:v1` via `api.model_sync.publish_bundle_to_db`.
  - Bundle gates strictly enforce: whitelisted model filenames only, max 8 MB per file, max 12 MB total decoded gzip size.
  - Render Web Service (`plan: free`) remains on `LIGHTWEIGHT_API_MODE=true` to honor the 512MB RAM cap; live scoring uses statistical fallbacks, while full pickle sync is gated behind admin `POST /api/models/sync`.
- External Model Training Workflow:
  - Notebook: `notebooks/TradeAI_Model_Trainer.ipynb` reads `DATABASE_URL` via `kaggle_secrets.UserSecretsClient` or `google.colab.userdata.get('DATABASE_URL')`.
  - Automation: `.github/workflows/model_train_scheduled.yml` executes weekly (Sunday 00:00 UTC) with repo secret `DATABASE_URL`.
- ML Batch Feature Slicing Contract:
  - `extract_features(df)` extracts 173 total indicators (22 base + 23 advanced + 128 LSTM embeddings).
  - Current `scale_free_v2` model bundles (`models/xgb_model.pkl`, `models/lgbm_model.pkl`, `2026-12-03`) use 173 columns (`self.feature_cols`: 45 base+advanced + 128 zero-padded `lstm_h_*` columns, 0/128 nonzero importance in XGB/LGBM); legacy 45-column bundles remain supported.
  - Both `predict_row` and `predict_batch` in `xgboost_model.py` and `lightgbm_model.py` must strictly align columns via `_prepare_inference_features` (`features.reindex(columns=feature_cols, fill_value=0.0)`) and sanitize NaN/Inf via `np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)` so mismatched feature counts never fall back silently to flat `50.0%` conviction.
- Admin & Telemetry API Contract:
  - `/api/health` returns `database.connected` (boolean) and `uptime_seconds` (float).
  - `/api/stats` returns `capital` (base equity) and `total_equity`.
  - `/api/risk/state` returns `circuit_breaker_active` (boolean), `drawdown_pct`, and `daily_loss_pct`.
  - `/api/autonomous/status` returns `status.enabled`, `status.recent_decisions_count`, `worker.signals_generated`, and `watchdog.status` / `watchdog.is_nse_market_open`.
  - Operator key authentication must probe authenticated endpoints (`/api/admin/runtime-controls` with `X-Admin-Key`) to enforce fail-closed gate behavior.
- Local Autonomous Dispatch Contract:
  - `/api/autonomous/run-cycle` requires `allow_local=True` (or header `X-Allow-Local-Autonomous: true`, or env `ALLOW_LOCAL_AUTONOMOUS_CYCLE=true`) when triggering on-demand cycles on single-process/render instances without Celery/Redis queue workers (`CYCLE_DISPATCH_UNAVAILABLE`).
- Multi-Account Render Microservice Contract:
  - Box A (FastAPI Gateway / Core): `https://trading-api-n1wt.onrender.com` on primary Render account (`srv-d7bsr8juibrs739ujdj0`).
  - Box B (Dedicated ML Inference Sidecar): `https://trading-ml-8umr.onrender.com` on a dedicated secondary Render account to keep each service on its own 750 free-hour monthly allowance.
  - Secret token `ML_INTERNAL_TOKEN` is `tradeai-secret-ml-2026`.
  - Box A connects to Box B via env var `ML_SIDECAR_URL=https://trading-ml-8umr.onrender.com`.
- Shoonya Feed / Box C Contracts (`feed_server.py`, `feed/shoonya_client.py`):
  - `api.shoonya.com` is IPv4-only (no `AAAA` record) and enforces SEBI static IP whitelisting on REST auth (`QuickAuth`/`GenAcsTok`) and REST data (`GetQuotes`/`GetOptionChain`); Render Free shared outbound ranges (`74.220.48.0/24`, `74.220.56.0/24`) trigger `INVALID_IP`.
  - OAuth-migrated Shoonya accounts reject `/QuickAuth` (`Invalid Vendor code`); `POST /GenAcsTok` requires `Content-Type: text/plain` with raw body `jData=<json>` and payload key `"checksum"` (`SHA256(client_id + api_key + auth_code)`), not URL-encoded form or `"appkey"`.
  - `NorenRestApiPy==0.0.22` sends legacy `{"t":"c","susertoken":...}` WS auth and `jKey=`, whereas Shoonya OAuth tokens require `{"t":"a","accesstoken":...}` (`t:"ak"`) + `Authorization: Bearer` headers (`NorenRestApiOAuth`).
  - For headless NSE data without static IP, Upstox Market Data Feed V3 + 1-year read-only Analytics Token exempts market-data WS/quotes/option-chain from Static IP (Year 2+ non-BSDA Demat AMC applies if user holds another Demat).
- Free-Tier Cloud Constraints for Static IP (India):
  - GCP `e2-micro` Always Free (`us-west1`/`us-central1`/`us-east1` only, `pd-standard` <= 30GB) often enforces an RBI ~₹1,000 prepayment before activating Compute Engine API in India.
  - AWS Free Plan (post-July 2025) is credit-capped for 6 months only ($100 signup + $100 tasks, RBI e-mandate on Visa/MC); Azure Basic dynamic IP retired Sep 30, 2025 (Standard IP billed after Day 30).
- Crypto Cockpit & Worker Contracts (`api/routers/crypto.py`, `dashboard/crypto.html`, `src/worker.js`):
  - Keep read-only crypto telemetry endpoints aligned on `is_crypto_research_allowed()` (off-hours ≥18:00 IST & weekends permitted) while keeping paper/automated execution gated on `is_crypto_forex_enabled()`.
  - Transient `"warming_up"` JSON responses (e.g. cold `/api/crypto/meme`) must set `Cache-Control: no-store` so `src/worker.js` does not cache empty `0/0/0/0` responses at the edge.
  - Compute crypto market breadth/mood over the full filtered USDT universe before slicing top-7 mover display lists (`7 vs 7` slices artificially pin breadth to `0%` and mood to `NEUTRAL`).
- AI Forecast (`M1–M4`) & Calibration Contracts (`agents/ai_engine/`, `agents/data_ingestion/nse_fetcher.py`, `scripts/train_and_publish.py`):
  - Daily NSE fetch (`nse_fetcher.py`) must allow multi-year history (`max(HISTORICAL_DAYS, 3650)`) and bypass truncated cached daily windows (`< int(since_days * 0.45)`) via direct `yfinance`, otherwise pooled 5y training (`DEFAULT_NSE_SYMBOLS`, `--days 1825`) silently trains on tiny slices.
  - Chronological splits in `xgboost_model.py` / `lightgbm_model.py` (`train` & `train_pooled`) must use `split_idx = len(X) - int(len(X) * test_size)` with `np.float64` `probs[:, 1]` outputs; `logistic_baseline.py` must extract per-symbol features via `fit_from_features` (`C=0.1`) before pooling, `MetaStackingLearner` uses `C=0.05`, and `CalibratedClassifierCV(FrozenEstimator(...))` uses `ensemble=False`.
  - `range_forecaster.py` scales ATR envelopes by `sqrt(horizon_bars)` (`horizon_bars >= 3` on `1d`) and enforces `risk_reward_ratio >= 1.5` on directional setups (`SIDEWAYS` keeps `risk_reward_ratio: null`); `backtest_validator.py` returns `None` for missing symbols rather than falling back to `store["latest"]`.
  - `prediction_engine.py` & `api/routers/prediction.py` must never emit hardcoded `0.184` Brier scores: in `LIGHTWEIGHT_API_MODE=true` without persisted symbol validation, return `validation_metrics.source = "unavailable"` (`brier_score: null`), `brier_score_historical: null`, and emit `Cache-Control: no-store` on degraded/insufficient/vetoed responses.
- Cloudflare Worker Edge & CSP Contracts (`src/worker.js`, `dashboard/app.js`):
  - `/api/prediction/*` requests with `?force=true` must bypass edge cache (`CF-Cache-Status: BYPASS`), and responses marked `no-store` / degraded / insufficient / vetoed must retain `Cache-Control: no-store`.
  - `CONTENT_SECURITY_POLICY` `connect-src` in `src/worker.js` must allow `wss://data-stream.binance.vision` so live Binance mini-ticker WebSockets in `dashboard/crypto.html` connect without CSP blocks.




