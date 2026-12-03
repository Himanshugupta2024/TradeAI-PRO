"""Tier 1 & Tier 2 E2E tests for Features F3 (Horizon-Scaled Range & R:R Guardrail)
and F4 (Risk Veto & High-Volatility / Insufficient Data Guard).
"""

from __future__ import annotations

import json
import math
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pandas as pd
import pytest

from tests.e2e_ai_forecast.conftest import (
    make_benchmark_and_vix,
    make_flash_crash_ohlcv,
    make_insufficient_ohlcv,
    make_sideways_ohlcv,
    make_uptrend_ohlcv,
)


# ===========================================================================
# Feature F3: Horizon-Scaled Range & R:R Guardrail
# ===========================================================================


def test_f3_t1_strict_price_envelope_ordering_all_scenarios():
    """F3-T1-01: calculate_price_range preserves strict envelope & target/SL ordering."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    bull = calculate_price_range(1000.0, 20.0, 68.0, 14.0, 18.0, vix_level=15.0)
    assert bull["scenario"] == "BULLISH"
    assert bull["lower_range"] < bull["reference_price"] < bull["upper_range"]
    assert bull["stop_loss"] < bull["reference_price"] < bull["target_1"] <= bull["target_2"]

    bear = calculate_price_range(1000.0, 20.0, 14.0, 68.0, 18.0, vix_level=15.0)
    assert bear["scenario"] == "BEARISH"
    assert bear["lower_range"] < bear["reference_price"] < bear["upper_range"]
    assert bear["target_2"] <= bear["target_1"] < bear["reference_price"] < bear["stop_loss"]

    side = calculate_price_range(1000.0, 20.0, 34.0, 32.0, 34.0, vix_level=15.0)
    assert side["scenario"] == "SIDEWAYS"
    assert side["lower_range"] < side["reference_price"] < side["upper_range"]
    assert side["risk_reward_ratio"] is None


def test_f3_t1_directional_rr_minimum_1_5_enforced():
    """F3-T1-02: Tight resistance pivot cannot leave a BULLISH setup with R:R < 1.5."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    res = calculate_price_range(
        reference_price=100.0,
        atr14=5.0,
        prob_up=65.0,
        prob_down=15.0,
        prob_sideways=20.0,
        supports=[92.0],
        resistances=[102.0],
        vix_level=15.0,
    )
    if res["scenario"] in {"BULLISH", "BEARISH"}:
        assert res["risk_reward_ratio"] is not None
        assert res["risk_reward_ratio"] >= 1.5
    else:
        assert res["scenario"] == "SIDEWAYS"
        assert res["risk_reward_ratio"] is None


def test_f3_t1_horizon_sqrt_scaling_widens_range():
    """F3-T1-03: Horizon-scaled ATR cones widen monotonically with sqrt(horizon_bars)."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    r1 = calculate_price_range(1000.0, 15.0, 60.0, 20.0, 20.0, vix_level=15.0, horizon_bars=1)
    r5 = calculate_price_range(1000.0, 15.0, 60.0, 20.0, 20.0, vix_level=15.0, horizon_bars=5)
    r10 = calculate_price_range(1000.0, 15.0, 60.0, 20.0, 20.0, vix_level=15.0, horizon_bars=10)

    assert r1["range_width_pct"] < r5["range_width_pct"] < r10["range_width_pct"]


def test_f3_t1_vix_regime_widens_envelope_monotonically():
    """F3-T1-04: Higher India VIX regimes widen range_width_pct monotonically."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    widths = [
        calculate_price_range(1000.0, 18.0, 58.0, 20.0, 22.0, vix_level=v)["range_width_pct"]
        for v in (11.0, 15.0, 22.0, 28.0)
    ]
    assert widths[0] < widths[1] < widths[2] < widths[3]


def test_f3_t1_api_prediction_exposes_valid_rr_and_horizon(api_client_factory, market_feed_registry):
    """F3-T1-05: GET /api/prediction/RELIANCE enforces R:R >= 1.5 on directional setups."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/RELIANCE")
    assert resp.status_code == 200
    data = resp.json()

    pl = data["price_levels"]
    assert pl["lower_range"] < pl["reference_price"] < pl["upper_range"]
    if data["direction"] in {"UP", "DOWN"}:
        assert pl["risk_reward_ratio"] is not None
        assert pl["risk_reward_ratio"] >= 1.5
    assert data.get("horizon_bars") or data.get("horizon")


def test_f3_t2_zero_and_negative_reference_price_safe():
    """F3-T2-01: Zero or negative reference prices return safe zeroed SIDEWAYS dict without crash."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    for ref in (0.0, -10.0):
        res = calculate_price_range(ref, 5.0, 60.0, 20.0, 20.0)
        assert res["scenario"] == "SIDEWAYS"
        assert res["risk_reward_ratio"] is None
        assert res["range_width_pct"] == 0.0


def test_f3_t2_zero_or_nan_atr_uses_floor():
    """F3-T2-02: Zero or None ATR falls back to >= 0.5% price floor."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    for atr in (0.0, None):
        res = calculate_price_range(500.0, atr, 60.0, 20.0, 20.0)
        assert res["lower_range"] < 500.0 < res["upper_range"]
        assert res["range_width_pct"] >= 1.0


def test_f3_t2_bearish_tight_support_rr_guardrail():
    """F3-T2-03: BEARISH setup with tight support enforces R:R >= 1.5 or downgrades to SIDEWAYS."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    res = calculate_price_range(
        reference_price=200.0,
        atr14=6.0,
        prob_up=15.0,
        prob_down=70.0,
        prob_sideways=15.0,
        supports=[198.0],
        resistances=[212.0],
        vix_level=16.0,
    )
    if res["scenario"] == "BEARISH":
        assert res["risk_reward_ratio"] is not None
        assert res["risk_reward_ratio"] >= 1.5
    else:
        assert res["scenario"] == "SIDEWAYS"
        assert res["risk_reward_ratio"] is None


def test_f3_t2_lower_range_never_non_positive_under_panic_vix():
    """F3-T2-04: Extreme ATR + panic VIX never produces zero or negative lower_range."""
    from agents.ai_engine.range_forecaster import calculate_price_range

    res = calculate_price_range(
        reference_price=10.0,
        atr14=8.0,
        prob_up=5.0,
        prob_down=90.0,
        prob_sideways=5.0,
        vix_level=45.0,
    )
    assert res["lower_range"] >= round(10.0 * 0.01, 2) > 0.0
    assert res["lower_range"] < res["reference_price"] < res["upper_range"]


@pytest.mark.asyncio
async def test_f3_t2_horizon_label_consistency_between_range_and_meta(market_feed_registry):
    """F3-T2-05: Forecast payload exposes consistent horizon_bars / horizon_label / horizon_details."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["HORIZ"] = make_uptrend_ohlcv(260)
    res = await predict_stock_price("HORIZ")
    assert res["status"] == "PREDICTION_ACTIVE"
    assert isinstance(res.get("horizon_bars"), int) and res["horizon_bars"] >= 1
    assert isinstance(res.get("horizon_label"), str) and len(res["horizon_label"]) > 0
    assert res["price_levels"]["target_1"] > res["price_levels"]["reference_price"]


# ===========================================================================
# Feature F4: Risk Veto & High-Volatility / Insufficient Data Guard
# ===========================================================================


def test_f4_t1_insufficient_bars_returns_structured_guard(api_client_factory, market_feed_registry):
    """F4-T1-01: < 60 bars returns INSUFFICIENT_DATA with null probabilities/levels and bar counts."""
    market_feed_registry["NEWIPO"] = make_insufficient_ohlcv(45)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/NEWIPO")
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] == "INSUFFICIENT_DATA"
    assert data["direction"] is None
    assert data["probabilities"] is None
    assert data["price_levels"] is None
    assert data["available_bars"] == 45
    assert data["required_bars"] == 60
    assert data["bars_remaining"] == 15


def test_f4_t1_zero_bars_or_empty_provider_graceful(api_client_factory):
    """F4-T1-02: Missing symbol (0 bars) returns HTTP 200 INSUFFICIENT_DATA cleanly."""
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/UNKNOWN_SYM")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "INSUFFICIENT_DATA"
    assert data["available_bars"] == 0
    assert data["direction"] is None


@pytest.mark.asyncio
async def test_f4_t1_flash_crash_anomaly_triggers_veto_and_skip(monkeypatch, market_feed_registry):
    """F4-T1-03: Flash-crash final bar triggers is_vetoed=True and SKIP/HOLD in both modes."""
    from config import settings
    from agents.ai_engine.prediction_engine import _PREDICTION_CACHE, predict_stock_price

    crash_df = make_flash_crash_ohlcv(260)
    market_feed_registry["CRASH"] = crash_df

    for lightweight in (True, False):
        _PREDICTION_CACHE.clear()
        monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true" if lightweight else "false")
        monkeypatch.setattr(settings, "LIGHTWEIGHT_API_MODE", lightweight, raising=False)
        res = await predict_stock_price("CRASH", force_refresh=True)
        assert res["is_vetoed"] is True
        assert res["direction"] in {"SKIP", "HOLD"}
        assert res["direction"] not in {"UP", "DOWN"}


@pytest.mark.asyncio
async def test_f4_t1_sidecar_veto_propagates_through_prediction_engine(
    monkeypatch, market_feed_registry, mount_box_b_sidecar
):
    """F4-T1-04: Box B is_vetoed=True / SKIP MUST override directional UP/DOWN in Box A."""
    from config import settings
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true")
    monkeypatch.setattr(settings, "LIGHTWEIGHT_API_MODE", True, raising=False)

    def _veto_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "source": "ML_SIDECAR",
                "direction": "SKIP",
                "is_vetoed": True,
                "anomaly_tier": "SEVERE_ANOMALY",
                "confidence": 0.0,
                "prob_up": 85.0,
                "prob_down": 15.0,
            },
        )

    mount_box_b_sidecar(handler=_veto_handler)
    res = await predict_stock_price("RELIANCE", force_refresh=True)
    assert res["is_vetoed"] is True
    assert res["direction"] in {"SKIP", "HOLD"}
    assert res["direction"] not in {"UP", "DOWN"}


@pytest.mark.asyncio
async def test_f4_t1_extreme_vix_panic_regime_suppresses_conviction(market_feed_registry):
    """F4-T1-05: Extreme India VIX (32.0) marks PANIC_DEFENSIVE and suppresses directional conviction."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["VIXTEST"] = make_uptrend_ohlcv(260, daily_drift=0.0020, noise_std=0.010, seed=55)

    nifty_norm, vix_norm = make_benchmark_and_vix(260, vix_level=14.5)
    market_feed_registry["^NSEI"] = nifty_norm
    market_feed_registry["^INDIAVIX"] = vix_norm
    normal_res = await predict_stock_price("VIXTEST", force_refresh=True)

    nifty_panic, vix_panic = make_benchmark_and_vix(260, vix_level=32.0)
    market_feed_registry["^NSEI"] = nifty_panic
    market_feed_registry["^INDIAVIX"] = vix_panic
    panic_res = await predict_stock_price("VIXTEST", force_refresh=True)

    assert panic_res["market_context"]["vix_regime"] == "PANIC_DEFENSIVE"
    assert panic_res["probabilities"]["sideways"] > normal_res["probabilities"]["sideways"]
    assert panic_res["confidence_score"] <= normal_res["confidence_score"]


@pytest.mark.asyncio
async def test_f4_t2_corrupt_outlier_tick_25pct_rejected(monkeypatch, market_feed_registry):
    """F4-T2-01: >20% outlier live ticks from Box C and TradingView are rejected."""
    import api.feed_client as feed_client
    from agents.ai_engine.prediction_engine import predict_stock_price
    from data.providers.tradingview import TradingViewProvider

    df = make_uptrend_ohlcv(260)
    yahoo_close = round(float(df["close"].iloc[-1]), 2)
    outlier_price = round(yahoo_close * 1.25, 2)
    market_feed_registry["TICKGUARD"] = df

    monkeypatch.setenv("FEED_SERVICE_URL", "http://feed.test")
    monkeypatch.setattr(
        feed_client,
        "fetch_feed_snapshot",
        AsyncMock(return_value={"source": "SHOONYA_WS", "quotes": {"TICKGUARD": {"lp": outlier_price}}}),
    )

    class _FakeTVQuote:
        price = outlier_price
        high = outlier_price
        low = outlier_price
        volume = 100000
        prev_close = yahoo_close

        def is_valid(self):
            return True

    monkeypatch.setattr(TradingViewProvider, "get_quote", AsyncMock(return_value=_FakeTVQuote()))

    res = await predict_stock_price("TICKGUARD", force_refresh=True)
    assert res["feed_source"] not in {"SHOONYA_LIVE", "TRADINGVIEW_LIVE"}
    assert abs(res["price_levels"]["reference_price"] - yahoo_close) <= 0.05


@pytest.mark.asyncio
async def test_f4_t2_boundary_59_vs_60_bars(market_feed_registry):
    """F4-T2-02: Exact 59 vs 60 bar boundary switches INSUFFICIENT_DATA -> PREDICTION_ACTIVE."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["B59"] = make_insufficient_ohlcv(59)
    res_59 = await predict_stock_price("B59")
    assert res_59["status"] == "INSUFFICIENT_DATA"
    assert res_59["bars_remaining"] == 1

    market_feed_registry["B60"] = make_uptrend_ohlcv(60)
    res_60 = await predict_stock_price("B60")
    assert res_60["status"] == "PREDICTION_ACTIVE"


def test_f4_t2_mild_anomaly_penalizes_confidence_without_hard_veto(isolated_models_dir):
    """F4-T2-03: Single mild gap shock returns MILD_ANOMALY with 0.75x multiplier and is_vetoed=False."""
    from agents.ai_engine.anomaly_detector import MarketAnomalyDetector

    # Construct 60 bars with ~2.5% normal swings so a +4.5% gap triggers ONLY overnight_gap_pct penalty (-0.15 -> -0.03)
    rng = np.random.default_rng(99)
    dates = pd.bdate_range(end="2026-01-30", periods=60)
    rets = rng.normal(0.0, 0.025, size=60)
    close = 200.0 * np.exp(np.cumsum(rets))
    open_p = np.roll(close, 1)
    open_p[0] = 200.0
    high = np.maximum(open_p, close) * 1.02
    low = np.minimum(open_p, close) * 0.98
    vol = rng.integers(900_000, 1_100_000, size=60).astype(float)
    df = pd.DataFrame({"open": open_p, "high": high, "low": low, "close": close, "volume": vol}, index=dates)

    prev_c = float(df["close"].iloc[-2])
    df.iloc[-1, df.columns.get_loc("open")] = prev_c * 1.046
    df.iloc[-1, df.columns.get_loc("close")] = prev_c * 1.01
    df.iloc[-1, df.columns.get_loc("high")] = prev_c * 1.05
    df.iloc[-1, df.columns.get_loc("low")] = prev_c * 1.005
    df.iloc[-1, df.columns.get_loc("volume")] = float(vol[:-1].mean())

    detector = MarketAnomalyDetector(model_path=str(isolated_models_dir / "nonexistent_anom.pkl"))
    scored = detector.score_row(df)
    assert scored["tier"] == "MILD_ANOMALY"
    assert scored["confidence_multiplier"] == 0.75
    assert scored["is_vetoed"] is False


@pytest.mark.asyncio
async def test_f4_t2_nan_and_zero_volume_bars_do_not_crash_engine(market_feed_registry):
    """F4-T2-04: Zero-volume index-like OHLCV and intermittent NaN high/low return finite active output."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    df = make_uptrend_ohlcv(260)
    df["volume"] = 0.0
    df.iloc[10, df.columns.get_loc("high")] = np.nan
    df.iloc[10, df.columns.get_loc("low")] = np.nan
    market_feed_registry["ZEROVOL"] = df

    res = await predict_stock_price("ZEROVOL")
    assert res["status"] == "PREDICTION_ACTIVE"
    assert all(math.isfinite(v) for v in res["probabilities"].values())
    assert math.isfinite(res["confidence_score"])


def test_f4_t2_batch_mixed_valid_and_insufficient_symbols(api_client_factory, market_feed_registry):
    """F4-T2-05: POST /api/prediction/batch isolates INSUFFICIENT_DATA symbol without failing batch."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    market_feed_registry["TINY45"] = make_insufficient_ohlcv(45)
    client = api_client_factory(lightweight=True)

    resp = client.post("/api/prediction/batch", json={"symbols": ["RELIANCE", "TINY45", "  "]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["predictions"]["RELIANCE"]["status"] == "PREDICTION_ACTIVE"
    assert body["predictions"]["TINY45"]["status"] == "INSUFFICIENT_DATA"
