"""Tier 1 & Tier 2 E2E tests for Feature F6 (Honest Walk-Forward Validation & Real Brier Provenance)."""

from __future__ import annotations

import numpy as np
import pytest

from tests.e2e_ai_forecast.conftest import (
    make_downtrend_ohlcv,
    make_insufficient_ohlcv,
    make_uptrend_ohlcv,
)


def test_f6_t1_walk_forward_backtest_enforces_strict_embargo():
    """F6-T1-01: run_walk_forward_backtest verifies zero-leakage embargo and returns OOS stats."""
    from agents.ai_engine.backtest_validator import run_walk_forward_backtest

    df = make_uptrend_ohlcv(260)
    res = run_walk_forward_backtest(df, n_splits=4, embargo_bars=5, forward_bars=3)

    assert res["status"] == "VALIDATED"
    assert res["embargo_verified"] is True
    assert res["embargo_bars"] == 5
    assert res["splits"] == 4
    assert 0.0 <= res["brier_score"] <= 2.0
    assert 0.0 <= res["directional_accuracy"] <= 100.0
    assert res["total_trades"] > 0


def test_f6_t1_real_brier_and_accuracy_reflect_data_no_0184(
    api_client_factory, market_feed_registry
):
    """F6-T1-02: Persisted/computed walk-forward OOS metrics surface real Brier (never 0.184)."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    # First run full-mode validation to compute & persist OOS summary if supported
    full_client = api_client_factory(lightweight=False)
    val_resp = full_client.get("/api/prediction/validation-metrics?symbol=RELIANCE")
    assert val_resp.status_code == 200
    val_data = val_resp.json()
    assert val_data["status"] == "VALIDATED"

    pred_resp = full_client.get("/api/prediction/RELIANCE?force=true")
    assert pred_resp.status_code == 200
    pred_data = pred_resp.json()

    assert pred_data.get("brier_score_historical") != 0.184
    vm = pred_data.get("validation_metrics")
    assert isinstance(vm, dict)
    assert "brier_score" in vm
    assert "directional_accuracy" in vm
    assert "sample_count" in vm
    assert vm.get("embargo_bars", 5) >= 1


def test_f6_t1_validation_metrics_full_mode_evaluates_real_engine(
    api_client_factory, market_feed_registry
):
    """F6-T1-03: GET /api/prediction/validation-metrics in full mode runs real engine OOS."""
    market_feed_registry["INFY"] = make_downtrend_ohlcv(260)
    client = api_client_factory(lightweight=False)

    resp = client.get("/api/prediction/validation-metrics?symbol=INFY")
    assert resp.status_code == 200
    data = resp.json()
    assert data["symbol"] == "INFY"
    assert data["status"] == "VALIDATED"
    assert data["embargo_verified"] is True
    assert 0.0 <= data["brier_score"] <= 2.0
    assert 0.0 <= data["directional_accuracy"] <= 100.0
    assert data["total_trades"] > 0


def test_f6_t1_validation_metrics_lightweight_mode_never_409_returns_persisted_or_unavailable(
    api_client_factory, market_feed_registry
):
    """F6-T1-04: In LIGHTWEIGHT_API_MODE=true, /validation-metrics returns 200 persisted/unavailable (not 409)."""
    market_feed_registry["TCS"] = make_uptrend_ohlcv(260)

    # Run full-mode validation first so OOS summary can be persisted
    full_client = api_client_factory(lightweight=False)
    full_resp = full_client.get("/api/prediction/validation-metrics?symbol=TCS")
    assert full_resp.status_code == 200

    # Now switch to lightweight mode and query /validation-metrics
    lw_client = api_client_factory(lightweight=True)
    lw_resp = lw_client.get("/api/prediction/validation-metrics?symbol=TCS")
    assert lw_resp.status_code == 200
    lw_data = lw_resp.json()
    assert lw_data.get("status") in {"VALIDATED", "PERSISTED", "UNAVAILABLE", "unavailable"}
    assert "brier_score" in lw_data


def test_f6_t1_compute_multiclass_brier_score_calibration_ordering():
    """F6-T1-05: Multi-class Brier score ranks sharp-correct < uniform < inverted."""
    from agents.ai_engine.backtest_validator import compute_multiclass_brier_score

    y = np.array([1])
    b_sharp = compute_multiclass_brier_score(np.array([[0.90, 0.05, 0.05]]), y)
    b_unif = compute_multiclass_brier_score(np.array([[1 / 3, 1 / 3, 1 / 3]]), y)
    b_inv = compute_multiclass_brier_score(np.array([[0.05, 0.90, 0.05]]), y)

    assert b_sharp < 0.05
    assert abs(b_unif - 0.6667) <= 0.01
    assert b_inv > 1.5
    assert b_sharp < b_unif < b_inv


def test_f6_t2_insufficient_120_bars_returns_insufficient_data(
    api_client_factory, market_feed_registry
):
    """F6-T2-01: < 120 bars returns INSUFFICIENT_DATA in both engine and HTTP route."""
    from agents.ai_engine.backtest_validator import run_walk_forward_backtest

    df_80 = make_insufficient_ohlcv(80)
    eng = run_walk_forward_backtest(df_80, n_splits=4, embargo_bars=5, forward_bars=3)
    assert eng["status"] == "INSUFFICIENT_DATA"
    assert eng["splits"] == 0
    assert eng["total_trades"] == 0

    market_feed_registry["SHORT80"] = df_80
    client = api_client_factory(lightweight=False)
    resp = client.get("/api/prediction/validation-metrics?symbol=SHORT80")
    assert resp.status_code == 200
    assert resp.json()["status"] == "INSUFFICIENT_DATA"


def test_f6_t2_lightweight_without_persisted_metrics_never_fabricates_0184(
    api_client_factory, market_feed_registry
):
    """F6-T2-02: Cold lightweight mode without persisted OOS summary sets brier_score_historical=None."""
    market_feed_registry["COLDLW"] = make_uptrend_ohlcv(260)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/COLDLW")
    assert resp.status_code == 200
    data = resp.json()

    assert data.get("brier_score_historical") is None
    vm = data.get("validation_metrics")
    assert isinstance(vm, dict)
    assert vm.get("sample_count") == 0
    assert vm.get("brier_score") is None


@pytest.mark.asyncio
async def test_f6_t2_forward_outcomes_do_not_resolve_before_horizon_bars(
    monkeypatch, market_feed_registry
):
    """F6-T2-03: Logged forecasts resolve ONLY after >= horizon_bars subsequent bars arrive."""
    from config import settings
    from agents.ai_engine.prediction_engine import predict_stock_price

    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true")
    monkeypatch.setattr(settings, "LIGHTWEIGHT_API_MODE", True, raising=False)

    full_df = make_uptrend_ohlcv(260)
    # 1. Generate forecast at t = 250 (10 bars prior to end)
    market_feed_registry["HORIZ_RES"] = full_df.iloc[:250].copy()
    r_t0 = await predict_stock_price("HORIZ_RES", force_refresh=True)
    assert r_t0["status"] == "PREDICTION_ACTIVE"
    horizon_bars = int(r_t0.get("horizon_bars") or 5)
    initial_samples = int((r_t0.get("validation_metrics") or {}).get("sample_count") or 0)

    # 2. Advance by 2 bars (< horizon_bars) -> outcome MUST stay unresolved
    market_feed_registry["HORIZ_RES"] = full_df.iloc[:252].copy()
    r_early = await predict_stock_price("HORIZ_RES", force_refresh=True)
    early_samples = int((r_early.get("validation_metrics") or {}).get("sample_count") or 0)
    assert early_samples == initial_samples

    # 3. Advance past horizon_bars -> logged forecast resolves and increments sample_count
    end_idx = min(len(full_df), 250 + max(horizon_bars, 5) + 1)
    market_feed_registry["HORIZ_RES"] = full_df.iloc[:end_idx].copy()
    r_mature = await predict_stock_price("HORIZ_RES", force_refresh=True)
    mature_samples = int((r_mature.get("validation_metrics") or {}).get("sample_count") or 0)
    assert mature_samples > initial_samples


def test_f6_t2_calibration_drift_rejects_confidence_only_rows():
    """F6-T2-04: check_live_calibration_drift rejects heuristic confidence-only trade rows."""
    from agents.ai_engine.calibrator import check_live_calibration_drift

    trades = [{"confidence": 85.0, "pnl": 150.0, "status": "TP_HIT"} for _ in range(25)]
    report = check_live_calibration_drift(trades, min_sample_size=20)
    assert report["status"] == "INSUFFICIENT_SAMPLE"
    assert report["sample_size"] == 0
    assert report["heuristic_only"] == 25


def test_f6_t2_time_series_split_with_embargo_rejects_undersized_dataset():
    """F6-T2-05: TimeSeriesSplitWithEmbargo raises ValueError when dataset is too small for embargo."""
    from agents.ai_engine.time_split import TimeSeriesSplitWithEmbargo

    df_small = make_insufficient_ohlcv(15)
    splitter = TimeSeriesSplitWithEmbargo(n_splits=5, embargo_bars=10)
    with pytest.raises(ValueError):
        list(splitter.split(df_small))
