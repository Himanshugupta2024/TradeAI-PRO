# TradeAI PRO — Backtest Lab V2 (Durable Handoff Record)

- **Date:** 2026-12-28
- **Status:** Implemented & locally verified (awaiting user review for commit/push/deploy).
- **Constraints:** Paper-trading only · Zero paid APIs · Zero fabricated data/costs/OI/funding · Render Free 512MB RAM safe.

## Implemented Architecture (Zero Duplicates)

| Module | Role |
| --- | --- |
| [execution_simulator.py](file:///e:/trading/agents/backtester/execution_simulator.py) | Shared `OPTIMISTIC` / `BASE` (default) / `STRESS` scenarios, tick/step rounding via `contract_specs.py`, spread/slip/impact, passive-limit penetration check, partial fills, gap-through open fills, SL-first collision, funding honesty (`UNAVAILABLE` when rate missing). |
| [costs.py](file:///e:/trading/agents/backtester/costs.py) | `build_cost_model_for_market()` bridging `DELIVERY`/`INTRADAY` statutory NSE profiles and `ContractSpec` estimates with explicit `cost_source` provenance (zero double-counting with fill slippage). |
| [engine.py](file:///e:/trading/agents/backtester/engine.py) | Shared `compute_trade_metrics()` (real `skewness`/`kurtosis`, `n_trials` DSR, `monthly_returns`, JSON-safe `profit_factor_exact=None` on zero losses) + `Backtester(execution_scenario=...)`. |
| [validation_stats.py](file:///e:/trading/agents/backtester/validation_stats.py) | `sample_skew_kurt()`, `resolve_trial_count()` (single source for summary/splits/WF — eliminates `5 vs 7` mismatch), `purged_chronological_splits()` (overlap purging across fold boundaries), `evaluate_wf_stability()`. |
| [walk_forward.py](file:///e:/trading/agents/backtester/walk_forward.py) | Optional `embargo_days` and consistent `n_trials` propagation. |
| [historical_data.py](file:///e:/trading/agents/data_ingestion/historical_data.py) | Strict bucket-complete `aggregate_ohlcv_timeframe()`, `fetch_historical_bars_for_backtest()` (Binance paginates up to `5000`, Yahoo `1h` up to `730d` -> verified `4h` agg, NSE `4h` strict `TIMEFRAME_UNAVAILABLE`, SHA-256 `data_hash`), and independent `load_basket_closes_for_risk_xray()`. |
| [models.py](file:///e:/trading/db/models.py) + [repository.py](file:///e:/trading/agents/backtester/repository.py) | Additive `BacktestRun` + `BacktestTrade` tables (SQLite local + Postgres/Supabase safe, `max_runs=200` retention cap, graceful `persisted=False` degradation on read-only DB). |
| [portfolio.py](file:///e:/trading/agents/backtester/portfolio.py) | Multi-asset INR-base `PortfolioBacktester` (`quantize_inr` Decimal FX conversion, skips missing FX honestly, `max_positions=5` default, `max_total_open_risk_pct`, `FUSED` correlation guard, combined fees/slip/funding, `profit_factor_exact=None`). |
| [evaluate_signal_edge.py](file:///e:/trading/scripts/evaluate_signal_edge.py) | Delegates trade execution, metrics, and purged splits to shared core (`entry_timing="next_open"`, `BASE` realistic fills on API path; legacy low-level `_simulate_trade_path` compat preserved). |
| [backtest.py](file:///e:/trading/api/routers/backtest.py) | Dedicated router (`/run`, `/portfolio`, `/runs`, `/runs/{id}`, `/compare`, `/jobs/{id}`, `/jobs/{id}/cancel`, `/backtest-results` compat). Hybrid auth gate (`BACKTEST_REQUIRE_ADMIN`), rate limiter (`6/min` pub, `20/min` admin), `Semaphore(2)`, `45s/60s` timeout, Pydantic symbol regex. |
| [analytics_lab.py](file:///e:/trading/api/routers/analytics_lab.py) | `/api/analytics/risk-xray` uses independent `load_basket_closes_for_risk_xray()` with explicit `source`/`age_seconds`/`freshness_status`/`missing_symbols`. |
| [market.py](file:///e:/trading/api/routers/market.py) | Symbol Modal `GET /api/backtest/{symbol}` routed through unified `Backtester(execution_scenario=...)` with scenario-keyed cache and legacy response keys preserved. |
| [index.html](file:///e:/trading/dashboard/index.html) + [terminals.js](file:///e:/trading/dashboard/terminals.js) | Upgraded `#backtestTab` (`terminals.js?v=16`): Scenario/Capital/Risk inputs, Provenance & Cost-Drag strip, Monthly Returns grid, Multi-Asset Portfolio Backtester card, Run History & Compare drawer. |
