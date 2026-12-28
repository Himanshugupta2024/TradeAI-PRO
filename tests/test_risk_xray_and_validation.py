"""Offline tests for Vibe-Trading Analytics Core, Forex honesty/gates, and Section 6A read-only routes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from agents.analytics.risk_xray import (
    compute_basket_risk_xray,
    compute_correlation_regime,
    describe_drawdown_episodes,
)
from agents.analytics.shadow_replay import build_shadow_replay_report
from agents.analytics.statistical_validation import (
    bootstrap_sharpe_ci,
    monte_carlo_permutation_test,
)
from agents.data_ingestion.forex_fetcher import _drop_incomplete_bar
from agents.market_intelligence import forex_scanner
from server import app


def test_drawdown_episodes_exactness_open_dd_and_guards():
    idx = pd.date_range("2026-01-01", periods=7, freq="D")
    eq = pd.Series([100.0, 120.0, 90.0, 120.0, 130.0, 117.0, 125.0], index=idx)
    res = describe_drawdown_episodes(eq)
    assert res["available"] is True
    assert res["total"] == 2
    assert res["items"][0]["depth_pct"] == pytest.approx(-25.0, rel=1e-4)
    assert res["items"][0]["recovered"] is True
    assert res["current"] is not None
    assert res["current"]["recovered"] is False
    assert res["current"]["depth_pct"] == pytest.approx(-10.0, rel=1e-4)

    # Non-finite and non-positive guards must fail honestly (available=False)
    assert describe_drawdown_episodes(pd.Series([1.0, float("nan"), 1.1]))["available"] is False
    assert describe_drawdown_episodes(pd.Series([1.0, 0.0, 1.1]))["available"] is False
    assert describe_drawdown_episodes(pd.Series([1.0]))["available"] is False


def test_basket_risk_xray_contributions_sum_to_vol_and_hedge_negative():
    rng = np.random.default_rng(7)
    n = 90
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    r_a = rng.normal(0.0005, 0.01, size=n)
    r_b = -0.7 * r_a + rng.normal(0.0, 0.004, size=n)  # hedge
    closes = pd.DataFrame({
        "A": 100.0 * np.cumprod(1.0 + r_a),
        "B": 100.0 * np.cumprod(1.0 + r_b),
    }, index=idx)
    rx = compute_basket_risk_xray(closes, weights={"A": 0.8, "B": 0.2}, min_history=30)
    assert rx["available"] is True
    total_rc = sum(a["risk_contribution_pct"] for a in rx["assets"])
    assert total_rc == pytest.approx(rx["ann_vol_pct"], abs=0.05)
    b_row = [a for a in rx["assets"] if a["symbol"] == "B"][0]
    assert b_row["risk_contribution_pct"] < 0.0  # Hedge reduces portfolio volatility


def test_correlation_regime_causal_and_hysteresis():
    rng = np.random.default_rng(11)
    n = 60
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    base = rng.normal(0, 0.01, size=n)
    df1 = pd.DataFrame({
        "X": base,
        "Y": base * 0.95 + rng.normal(0, 0.001, size=n),
        "Z": base * 0.92 + rng.normal(0, 0.001, size=n),
    }, index=idx)
    reg1 = compute_correlation_regime(df1, corr_window=15, smooth_window=3, enter_threshold=0.65, exit_threshold=0.45)
    assert reg1["available"] is True
    assert reg1["state"] == "FUSED"

    # Perturb future rows (tail 10): earlier series entries MUST stay identical (causal, zero lookahead)
    df2 = df1.copy()
    df2.iloc[-10:] = rng.normal(0, 0.02, size=(10, 3))
    reg2 = compute_correlation_regime(df2, corr_window=15, smooth_window=3, enter_threshold=0.65, exit_threshold=0.45)
    cutoff = df1.index[-11].strftime("%Y-%m-%d")
    s1 = {row["t"]: row["fused"] for row in reg1["series"] if row["t"] <= cutoff}
    s2 = {row["t"]: row["fused"] for row in reg2["series"] if row["t"] <= cutoff}
    assert s1 == s2

    with pytest.raises(ValueError, match="exit_threshold"):
        compute_correlation_regime(df1, enter_threshold=0.5, exit_threshold=0.6)


def test_monte_carlo_and_bootstrap_deterministic():
    pnls = [2.0, -1.0, 1.8, -1.0, 2.2, -1.0, 1.5, -1.0, 2.0, 0.5]
    mc1 = monte_carlo_permutation_test(pnls, 100.0, n_simulations=200, seed=42)
    mc2 = monte_carlo_permutation_test(pnls, 100.0, n_simulations=200, seed=42)
    assert mc1["available"] is True
    assert mc1 == mc2
    assert 0.0 < mc1["p_value_sharpe"] <= 1.0
    assert monte_carlo_permutation_test([1.0, -1.0])["available"] is False

    bci = bootstrap_sharpe_ci([x / 100.0 for x in pnls], n_bootstrap=200, seed=42)
    assert bci["available"] is True
    assert bci["ci_low"] <= bci["ci_high"]


def test_shadow_replay_filters_cost_15m_and_events():
    alerts = [
        {"status": "SL_HIT", "timeframe": "15m", "entry": 100, "original_sl": 99, "cost_be_offset": 0.1, "points_booked": -1.0, "r_multiple": -1.0},
        {"status": "SL_HIT", "timeframe": "1h", "entry": 100, "original_sl": 99.5, "cost_be_offset": 0.25, "points_booked": -0.5, "r_multiple": -1.0},
        {"status": "TP2_HIT", "timeframe": "4h", "entry": 100, "original_sl": 98, "cost_be_offset": 0.1, "points_booked": 4.0, "r_multiple": 2.0},
        {"status": "LIQUIDATED", "timeframe": "4h", "entry": 100, "original_sl": 98, "event_risk": "EVENT_RISK_SKIP", "points_booked": -2.0, "r_multiple": -1.0},
    ]
    journal = [{"net_pnl_inr": -500.0, "fees_inr": 40.0, "slippage_inr": 10.0, "mistake_tag": "FOMO", "habit_tag": "CHASING"}]
    rep = build_shadow_replay_report(journal_entries=journal, paper_alerts=alerts)
    pr = rep["paper_alerts_replay"]
    assert pr["actual_trades"] == 4
    assert pr["actual_net_r"] == pytest.approx(-1.0)
    assert pr["disciplined_trades"] == 1
    assert pr["disciplined_net_r"] == pytest.approx(2.0)
    assert pr["delta_r_saved"] == pytest.approx(3.0)
    assert pr["liquidated_count"] == 1
    assert rep["journal_habits"]["mistake_leaks"][0]["tag"] == "FOMO"


def test_forex_drop_incomplete_bar_and_ml_gated_honesty(monkeypatch):
    now = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    df = pd.DataFrame({
        "timestamp": pd.to_datetime([
            "2026-12-28T04:00:00Z",  # closes 08:00 <= 13:30 (keep)
            "2026-12-28T08:00:00Z",  # closes 12:00 <= 13:30 (keep)
            "2026-12-28T12:00:00Z",  # closes 16:00 > 13:30 (DROP)
        ], utc=True),
        "open": [1.1, 1.11, 1.12], "high": [1.12, 1.13, 1.14],
        "low": [1.09, 1.10, 1.11], "close": [1.11, 1.12, 1.13],
        "volume": [10, 10, 5],
    })
    closed = _drop_incomplete_bar(df, "4h", now_utc=now)
    assert len(closed) == 2

    # Build 120-bar trending 4H & 1D frames; force ML offline + EVENT_RISK_SKIP check
    n = 120
    t4 = pd.date_range("2026-10-01", periods=n, freq="4h", tz="UTC")
    base = np.linspace(1.08, 1.12, n)
    df4 = pd.DataFrame({"timestamp": t4, "open": base - 0.0005, "high": base + 0.001, "low": base - 0.001, "close": base, "volume": 100.0})
    td = pd.date_range("2026-08-01", periods=n, freq="1D", tz="UTC")
    dfd = pd.DataFrame({"timestamp": td, "open": base - 0.0005, "high": base + 0.001, "low": base - 0.001, "close": base, "volume": 100.0})

    monkeypatch.setattr("agents.ai_engine.ensemble.predict_advanced", lambda *a, **k: {"direction": "SKIP"})
    monkeypatch.setattr(
        "agents.market_intelligence.forex_event_gate.assess_forex_event_blackout",
        lambda sym: {"event_risk": "EVENT_RISK_SKIP", "reason": "FOMC rate decision"},
    )
    setup = forex_scanner.scan_forex_setup("EUR/USD", df4, dfd, return_skipped=True)
    assert setup is not None
    assert setup.ml_status == "ML_GATED"
    assert setup.win_probability is None  # Never fake 50.0%
    assert setup.ai_score == 0
    assert setup.status == "SKIP"
    assert "EVENT_RISK_SKIP" in setup.skip_reason or "COST_R" in setup.skip_reason or "SL" in setup.skip_reason


def test_forex_section_6a_readonly_vs_execution_and_analytics_routes(monkeypatch):
    monkeypatch.setattr("api.routers.forex.is_crypto_research_allowed", lambda: True)
    monkeypatch.setattr("api.routers.forex.is_crypto_forex_enabled", lambda: False)
    client = TestClient(app)

    # Read-only routes permitted in research mode (no 403!)
    r_sig = client.get("/api/forex/signals")
    assert r_sig.status_code == 200
    r_intel = client.get("/api/forex/intelligence")
    assert r_intel.status_code == 200
    r_ohlcv = client.get("/api/forex/ohlcv/EUR_USD?interval=1h&bars=60")
    assert r_ohlcv.status_code == 200
    assert r_ohlcv.json().get("count", 0) >= 0
    body = r_intel.json()
    assert body["read_only_mode"] is True
    assert "wf_honesty_note" in body and "0.00" in body["wf_honesty_note"]
    assert "risk_xray" in body

    # Paper execution route stays locked (401/403 without admin & trading switch)
    r_exec = client.post("/api/forex/paper-trade", json={
        "symbol": "EUR/USD", "direction": "LONG", "entry": 1.10, "stop_loss": 1.095, "target": 1.11,
    })
    assert r_exec.status_code in (401, 403)

    # Analytics Lab routes return private no-store JSON
    for path in ("/api/analytics/risk-xray?market=FOREX", "/api/analytics/shadow-replay", "/api/analytics/validation-summary"):
        r = client.get(path)
        assert r.status_code == 200
        cc = r.headers.get("cache-control", "").lower()
        assert "private" in cc and "no-store" in cc
