"""Comprehensive Backtest Lab V2 Test Suite (Unified Core, Scenarios, 4H Agg, DSR, Repo, Portfolio, Risk X-Ray, Security)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from agents.backtester.costs import build_cost_model_for_market
from agents.backtester.engine import Backtester, compute_trade_metrics
from agents.backtester.execution_simulator import (
    compute_funding_cost_r,
    simulate_bar_exit_path,
    simulate_order_fill,
)
from agents.backtester.portfolio import PortfolioBacktester, PortfolioTrade
from agents.backtester.repository import (
    compare_backtest_runs,
    get_backtest_run,
    list_backtest_runs,
    save_backtest_run,
)
from agents.backtester.validation_stats import (
    evaluate_wf_stability,
    purged_chronological_splits,
    resolve_trial_count,
    sample_skew_kurt,
)
from agents.data_ingestion.historical_data import (
    aggregate_ohlcv_timeframe,
    compute_bars_hash,
    fetch_historical_bars_for_backtest,
    load_basket_closes_for_risk_xray,
)


def _mk_ohlcv(n=120, start_px=100.0, step=0.2, vol=10000.0, t0=None):
    t0 = t0 or datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    return {
        "t": [t0 + timedelta(hours=i) for i in range(n)],
        "o": [start_px + i * step for i in range(n)],
        "h": [start_px + i * step + 1.5 for i in range(n)],
        "l": [start_px + i * step - 1.5 for i in range(n)],
        "c": [start_px + i * step + 0.3 for i in range(n)],
        "v": [vol] * n,
    }


# ── 1. Realistic Execution Scenarios & Cost Identity ──────────────────────────
def test_execution_scenario_monotonicity_and_accounting_identity():
    o = [100.0, 100.0, 102.0, 105.0, 108.0]
    h = [101.0, 103.0, 106.0, 109.0, 110.0]
    l = [99.0, 99.5, 101.0, 104.0, 106.0]
    c = [100.5, 102.0, 105.0, 108.0, 109.0]
    v = [50000.0] * 5

    outs = {}
    for sc in ("OPTIMISTIC", "BASE", "STRESS"):
        r = simulate_bar_exit_path(
            o, h, l, c, v=v, idx=0, direction="LONG",
            entry=100.0, sl=95.0, tp1=108.0, tp2=112.0, max_hold=4,
            scale_pct=0, symbol="BTCUSDT", market="CRYPTO",
            scenario=sc, use_realistic_fills=True, entry_timing="next_open",
        )
        assert r["filled"] is True
        # Accounting identity: gross_r - (fee_r + spread_slip_r + funding_r) == net_r
        assert r["net_r"] == pytest.approx(
            r["gross_r"] - (r["fee_r"] + r["spread_slip_r"] + r["funding_r"]), abs=1e-6
        )
        assert r["cost_r"] == pytest.approx(r["fee_r"] + r["spread_slip_r"] + r["funding_r"], abs=1e-6)
        outs[sc] = r

    assert outs["OPTIMISTIC"]["net_r"] >= outs["BASE"]["net_r"] >= outs["STRESS"]["net_r"]


def test_passive_limit_non_fill_partial_fill_and_missing_funding():
    # Exact touch without penetration fails under BASE (needs 1 tick penetration)
    no_fill = simulate_order_fill(
        "LONG", 100.00, symbol="BTCUSDT", market="CRYPTO", scenario="BASE",
        order_type="LIMIT", quantity=1.0, bar_high=102.0, bar_low=100.00, bar_volume=100.0,
    )
    assert no_fill["filled"] is False
    assert no_fill["fill_status"] == "UNFILLED_LIMIT"

    # Partial fill cap under BASE (max_bar_vol_pct = 5% -> max 5 units out of 100 bar volume)
    part = simulate_order_fill(
        "LONG", 100.00, symbol="BTCUSDT", market="CRYPTO", scenario="BASE",
        order_type="MARKET", quantity=20.0, bar_high=101.0, bar_low=99.0, bar_volume=100.0,
    )
    assert part["filled"] is True
    assert part["fill_status"] == "PARTIAL_FILL"
    assert part["filled_qty"] == pytest.approx(5.0)

    # Missing funding rate on perpetual contract stays UNAVAILABLE (never silent zero claim)
    f_cost, f_status = compute_funding_cost_r(
        direction="LONG", entry_fill=50000.0, risk=500.0, hold_hours=16.0,
        funding_interval_hours=8, funding_rate_per_interval=None,
    )
    assert f_cost == 0.0
    assert f_status == "UNAVAILABLE"


def test_gap_open_invalidation_and_backtester_pf_no_fake_cap():
    # Bar 1 opens below SL -> skip honestly rather than entering dead trade
    r = simulate_bar_exit_path(
        [100.0, 90.0, 92.0], [101.0, 93.0, 94.0], [99.0, 89.0, 91.0], [100.0, 92.0, 93.0],
        idx=0, direction="LONG", entry=100.0, sl=95.0, tp1=110.0,
        symbol="BTCUSDT", market="CRYPTO", scenario="BASE", entry_timing="next_open",
    )
    assert r["filled"] is False
    assert r["exit_reason"] == "SKIPPED_GAP_OPEN"

    # Backtester with 1 winning trade -> profit_factor_exact must be None ("NO_LOSSES"), not fabricated 2.0
    df = pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=5, freq="1D"),
        "open": [100.0, 100.0, 105.0, 110.0, 112.0],
        "high": [101.0, 106.0, 112.0, 113.0, 114.0],
        "low": [99.0, 99.5, 104.0, 109.0, 110.0],
        "close": [100.0, 105.0, 110.0, 112.0, 113.0],
        "volume": [10000.0] * 5,
        "signal": ["LONG", "HOLD", "HOLD", "HOLD", "HOLD"],
        "stop_loss": [95.0, np.nan, np.nan, np.nan, np.nan],
        "target": [108.0, np.nan, np.nan, np.nan, np.nan],
    })
    res = Backtester(
        initial_capital=100_000.0, execution_scenario="BASE", symbol="RELIANCE.NS", market="NSE_EQUITY",
    ).run(df)
    assert res.total_trades == 1
    assert res.profit_factor_exact is None
    assert res.pf_note == "NO_LOSSES"
    assert res.execution_scenario == "BASE"
    assert res.cost_assumptions.get("cost_source", "").startswith("STATUTORY_NSE")


def test_cost_model_provenance_for_override_and_crypto():
    _, prov_crypto = build_cost_model_for_market("BTCUSDT", "CRYPTO", scenario="STRESS")
    assert prov_crypto["scenario"] == "STRESS"
    assert prov_crypto["approx_warning"] is True
    _, prov_ov = build_cost_model_for_market("BTCUSDT", "CRYPTO", cost_bps_override=12.0)
    assert prov_ov["cost_source"] == "USER_OVERRIDE"
    assert prov_ov["fee_bps_rt"] == 12.0


# ── 2. Verified 1h->4h Aggregation & NSE 4h Strict Rejection ──────────────────
def test_verified_4h_aggregation_drops_incomplete_and_nse_rejects_4h():
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    # 10 hours: 00-03 (full 4h), 04-07 (full 4h), 08-09 (incomplete 2 bars -> MUST drop)
    df_1h = pd.DataFrame([
        {"timestamp": t0 + timedelta(hours=i), "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": float("nan")}
        for i in range(10)
    ])
    agg = aggregate_ohlcv_timeframe(df_1h, "4h", source_tf="1h", require_complete_buckets=True)
    assert len(agg) == 2
    assert pd.isna(agg.iloc[0]["volume"])  # zero synthetic volume

    # NSE 4h must return TIMEFRAME_UNAVAILABLE (never silently 1h)
    nse_res = fetch_historical_bars_for_backtest(
        symbol="RELIANCE.NS", market="NSE_EQUITY", requested_tf="4h", target_bars=200,
        yahoo_fetcher=lambda *a, **k: _mk_ohlcv(200),
        use_cache=False,
    )
    assert nse_res["status"] == "TIMEFRAME_UNAVAILABLE"
    assert nse_res["effective_timeframe"] is None

    # FOREX 4h aggregates verified 1h -> 4h (effective_timeframe == "4h")
    fx_res = fetch_historical_bars_for_backtest(
        symbol="EUR/USD", market="FOREX", requested_tf="4h", target_bars=100,
        yahoo_fetcher=lambda *a, **k: _mk_ohlcv(320),
        use_cache=False,
    )
    assert fx_res["status"] == "OK"
    assert fx_res["requested_timeframe"] == "4h"
    assert fx_res["effective_timeframe"] == "4h"
    assert fx_res["aggregation_applied"] is True
    assert fx_res["source"] == "YAHOO_CHART_V8_AGG_1H_TO_4H"
    assert len(fx_res["data_hash"]) == 16

    # Hash changes if close mutates
    bars_mut = {k: list(v) for k, v in fx_res["bars"].items()}
    bars_mut["c"][-1] += 1.0
    assert compute_bars_hash(bars_mut) != fx_res["data_hash"]


# ── 3. Unified DSR Trial Accounting & Purged Splits ───────────────────────────
def test_dsr_trial_consistency_skew_kurt_and_purged_splits():
    tr = resolve_trial_count(variants_in_run=5, param_combos=2, recorded_prior_trials=3)
    assert tr["n_trials"] == 10
    assert tr["trial_source"] == "RUN_VARIANTS"

    tr_db = resolve_trial_count(variants_in_run=5, param_combos=1, recorded_prior_trials=12)
    assert tr_db["n_trials"] == 12
    assert tr_db["trial_source"] == "RUN_PLUS_DB_REGISTRY"

    # Skew/kurt computed honestly
    sk = sample_skew_kurt([1.0, -0.5, 2.5, -1.0, 0.2, 4.0, -0.8, 1.2])
    assert sk["moments_basis"] == "SAMPLE_MOMENTS"
    assert sk["kurtosis"] >= 1.0

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    trades = [
        {
            "idx": i * 3,
            "entry_idx": i * 3,
            "exit_idx": i * 3 + 15 if i == 12 else i * 3 + 2,  # trade 12 (exit=51) overlaps val boundary (45)!
            "decision_ts": (t0 + timedelta(hours=i * 3)).isoformat(),
            "net_r": 0.6 if i % 2 == 0 else -0.4,
            "gross_r": 0.7 if i % 2 == 0 else -0.3,
            "cost_r": 0.1,
            "hold_bars": 2,
        }
        for i in range(25)
    ]
    sp = purged_chronological_splits(trades, n_trials=12, purge_bars=0, summarize_fn=compute_trade_metrics)
    assert sp["status"] == "SPLIT_60_20_20"
    assert sp["purge_enabled"] is True
    assert sp["purged_trades_count"] >= 1
    assert sp["is"]["n_trials"] == 12
    assert sp["val"]["n_trials"] == 12
    assert sp["oos"]["n_trials"] == 12

    wf = evaluate_wf_stability([{"trades": 10, "expectancy_r": 0.2}])
    assert wf["warning"] == "SINGLE_SPLIT_NOT_SUFFICIENT"


# ── 4. Persistent Repository Round-Trip & Reproducibility ─────────────────────
def test_repository_save_reload_compare(tmp_path, monkeypatch):
    # Ensure isolated SQLite DB via repo's SessionLocal using existing tradeai_local.db safe unique ID
    run_a = f"bt_test_a_{int(datetime.now().timestamp() * 1000)}"
    run_b = f"bt_test_b_{int(datetime.now().timestamp() * 1000)}"
    t_row = {
        "decision_ts": "2026-01-01T10:00:00+00:00",
        "direction": "LONG",
        "regime": "TRENDING",
        "entry": 100.0,
        "fill": 100.05,
        "exit_fill": 105.0,
        "sl": 97.0,
        "tp1": 105.0,
        "gross_r": 1.66,
        "cost_r": 0.12,
        "net_r": 1.54,
        "mae_r": 0.2,
        "mfe_r": 1.7,
        "hold_bars": 4,
        "exit_reason": "TP1_HIT",
    }
    sa = save_backtest_run(
        {
            "run_id": run_a, "account_id": "test_v2", "market": "CRYPTO", "symbol": "BTCUSDT",
            "requested_tf": "1h", "effective_tf": "1h", "data_hash": "abc123",
            "exec_scenario": "BASE", "n_trials": 5, "params": {"s": "BASE"},
            "metrics": {"V3_DYNAMIC_SLTP": {"trades": 1, "expectancy_r": 1.54, "total_r": 1.54, "max_dd_r": 0.0, "dsr": 0.5}},
        },
        {"V3_DYNAMIC_SLTP": [t_row]},
    )
    sb = save_backtest_run(
        {
            "run_id": run_b, "account_id": "test_v2", "market": "CRYPTO", "symbol": "BTCUSDT",
            "requested_tf": "1h", "effective_tf": "1h", "data_hash": "abc123",
            "exec_scenario": "STRESS", "n_trials": 5, "params": {"s": "STRESS"},
            "metrics": {"V3_DYNAMIC_SLTP": {"trades": 1, "expectancy_r": 1.20, "total_r": 1.20, "max_dd_r": 0.0, "dsr": 0.4}},
        },
        {"V3_DYNAMIC_SLTP": [{**t_row, "net_r": 1.20}]},
    )
    if not sa.get("persisted"):
        pytest.skip(f"DB not writable in sandbox: {sa.get('storage_error')}")
    assert sb["persisted"] is True

    listed = list_backtest_runs(account_id="test_v2", limit=10)
    assert any(r["run_id"] == run_a for r in listed)
    loaded = get_backtest_run(run_a, include_trades=True)
    assert loaded["data_hash"] == "abc123"
    assert len(loaded["trades"]) == 1
    assert loaded["trades"][0]["exit_reason"] == "TP1_HIT"

    diff = compare_backtest_runs(run_a, run_b)
    assert diff["reproducible_pair"] is True
    assert diff["config_diff"]["exec_scenario"] == {"a": "BASE", "b": "STRESS"}
    assert diff["metric_delta_b_minus_a"]["expectancy_r"] == pytest.approx(-0.34)


# ── 5. Multi-Asset INR Portfolio Backtester ───────────────────────────────────
def test_portfolio_multi_asset_fx_skip_max5_and_json_safe_pf():
    bt = PortfolioBacktester(initial_capital=200_000.0, max_positions=5, sector_cap_pct=100.0, max_position_pct=25.0)
    t_inr = PortfolioTrade("RELIANCE.NS", "LONG", pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-05"), 1000.0, 1050.0, 980.0, market="NSE_EQUITY", quote_currency="INR")
    t_usd_ok = PortfolioTrade("BTCUSDT", "LONG", pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-05"), 50000.0, 52000.0, 49000.0, market="CRYPTO", quote_currency="USDT", fx_rate_to_inr=85.0, qty_step=0.0001)
    t_usd_no_fx = PortfolioTrade("ETHUSDT", "LONG", pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-05"), 2000.0, 2100.0, 1950.0, market="CRYPTO", quote_currency="USDT", fx_rate_to_inr=None, qty_step=0.0001)
    res = bt.run([t_inr, t_usd_ok, t_usd_no_fx])
    assert res.taken_trades == 2
    assert res.skipped_missing_fx == 1
    assert res.profit_factor_exact is None  # no losses -> JSON-safe None, never inf
    assert res.pf_note == "NO_LOSSES"
    assert res.final_equity > 200_000.0
    assert "NSE_EQUITY" in res.by_market and "CRYPTO" in res.by_market


# ── 6. Risk X-Ray Independence & API Security Gates ───────────────────────────
def test_risk_xray_independent_cold_loader(monkeypatch):
    import agents.data_ingestion.historical_data as hd

    hd._RISK_XRAY_CACHE.clear()
    monkeypatch.setattr(hd, "fetch_yahoo_chart_bars", lambda *a, **k: _mk_ohlcv(60))
    # Clear forex fetcher cache path so loader MUST fetch independently
    monkeypatch.setattr("agents.data_ingestion.forex_fetcher.get_cached_forex_closes", lambda **k: {})
    out = load_basket_closes_for_risk_xray("FOREX", min_bars=20, allow_fetch=True, timeout_sec=4.0)
    assert out["freshness_status"] == "FRESH"
    assert out["sample_count"] >= 20
    assert len(out["closes_map"]) >= 2


def test_backtest_api_validation_timeframe_reject_and_headers(monkeypatch):
    from fastapi.testclient import TestClient
    from server import app
    from api.routers import backtest as bt_router

    # Reset rate buckets for deterministic test
    bt_router._RATE_BUCKETS.clear()
    client = TestClient(app)

    # Invalid symbol rejected with 422
    bad = client.post("/api/intelligence/backtest/run", json={"market": "CRYPTO", "symbol": "BAD;DROP TABLE"})
    assert bad.status_code == 422

    # NSE 4h returns explicit TIMEFRAME_UNAVAILABLE (never silent 1h)
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_yahoo_chart", lambda *a, **k: _mk_ohlcv(200))
    nse4 = client.post("/api/intelligence/backtest/run", json={"market": "NSE_EQUITY", "symbol": "RELIANCE", "timeframe": "4h", "persist": False})
    assert nse4.status_code == 200
    assert nse4.json()["status"] == "TIMEFRAME_UNAVAILABLE"
    assert "private" in nse4.headers.get("cache-control", "").lower()

    # Valid run returns BASE scenario, data_hash, n_trials consistency, and no-store
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda *a, **k: _mk_ohlcv(120))
    ok = client.post("/api/intelligence/backtest/run", json={"market": "CRYPTO", "symbol": "BTCUSDT", "timeframe": "1h", "persist": False})
    assert ok.status_code == 200
    body = ok.json()
    assert body["status"] == "OK"
    assert body["execution_scenario"] == "BASE"
    assert body["entry_timing"] == "next_open"
    assert len(body["data_hash"]) == 16
    assert body["results"]["V3_DYNAMIC_SLTP"]["n_trials"] == body["n_trials"]
    assert body["results"]["V3_DYNAMIC_SLTP"]["splits"]["n_trials"] == body["n_trials"]
    assert body["cost_provenance"]["approx_warning"] is True
