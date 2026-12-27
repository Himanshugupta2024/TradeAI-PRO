"""
Tests for TradeAI PRO 6-Layer Advanced Stock Price Prediction Engine.
====================================================================
Covers:
  - 3-class probability distribution summing to 100.0%
  - Range forecaster invariant: lower_range < reference_price < upper_range
  - Supertrend & Volume Profile calculation
  - Walk-forward backtest embargo non-leakage verification
  - Indian transaction cost calculation (STT, GST, brokerage, slippage)
  - API endpoint integration: GET /api/prediction/{symbol}, POST /api/prediction/batch, status
"""

import math
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from agents.ai_engine.prediction_engine import (
    calculate_supertrend,
    calculate_volume_profile,
    compute_3class_probabilities,
    predict_stock_price,
)
from agents.ai_engine.range_forecaster import calculate_price_range
from agents.ai_engine.backtest_validator import (
    calculate_indian_transaction_costs,
    compute_multiclass_brier_score,
    label_3class_swing,
    run_walk_forward_backtest,
)
from server import app


def test_probability_distribution_sums_to_100():
    """Verify P(UP) + P(DOWN) + P(SIDEWAYS) == 100.0% across diverse market regimes."""
    test_cases = [
        # (close, ema20, ema50, ema200, rsi, macd_hist, supertrend_dir, adx, vol_ratio, rs_20d, vix)
        (260.0, 255.0, 250.0, 230.0, 65.0, 1.5, 1, 32.0, 1.5, 4.2, 14.0),   # Strong Bullish
        (200.0, 205.0, 215.0, 240.0, 32.0, -2.0, -1, 35.0, 1.8, -5.0, 19.5), # Strong Bearish
        (150.0, 150.5, 149.8, 148.0, 50.0, 0.05, 1, 15.0, 0.9, 0.1, 11.5),  # Low Vol Compression
        (180.0, 178.0, 182.0, 175.0, 48.0, -0.2, -1, 18.0, 1.1, -1.2, 26.0), # Panic High VIX
        (300.0, 290.0, 280.0, 250.0, 85.0, 3.5, 1, 45.0, 2.5, 10.5, 15.0),  # Extreme Overbought
    ]

    for tc in test_cases:
        p_up, p_down, p_side, conf = compute_3class_probabilities(*tc)
        total = round(p_up + p_down + p_side, 1)
        assert total == 100.0, f"Probabilities do not sum to 100.0%: {p_up} + {p_down} + {p_side} = {total}"
        assert 0.0 <= p_up <= 100.0
        assert 0.0 <= p_down <= 100.0
        assert 0.0 <= p_side <= 100.0
        assert 45.0 <= conf <= 95.0


def test_range_forecaster_invariants():
    """Verify lower_range < reference_price < upper_range and target/SL logic."""
    ref = 263.88
    atr = 5.2

    # Bullish scenario
    bull_res = calculate_price_range(
        reference_price=ref,
        atr14=atr,
        prob_up=62.0,
        prob_down=23.0,
        prob_sideways=15.0,
        supports=[255.0, 250.0],
        resistances=[275.0, 285.0],
        vix_level=14.5,
    )

    assert bull_res["lower_range"] < ref < bull_res["upper_range"]
    assert bull_res["scenario"] == "BULLISH"
    assert bull_res["expected_target"] > ref
    assert bull_res["stop_loss"] < ref
    assert bull_res["range_width_pct"] > 0

    # Bearish scenario
    bear_res = calculate_price_range(
        reference_price=ref,
        atr14=atr,
        prob_up=18.0,
        prob_down=65.0,
        prob_sideways=17.0,
        supports=[250.0],
        resistances=[270.0],
        vix_level=20.0,
    )

    assert bear_res["lower_range"] < ref < bear_res["upper_range"]
    assert bear_res["scenario"] == "BEARISH"
    assert bear_res["expected_target"] < ref
    assert bear_res["stop_loss"] > ref


def test_supertrend_calculation():
    """Verify Supertrend values and direction values (+1 / -1)."""
    np.random.seed(42)
    n = 60
    close = np.linspace(100, 150, n) + np.random.normal(0, 1, n)
    high = close + 1.5
    low = close - 1.5
    df = pd.DataFrame({"high": high, "low": low, "close": close})

    st, st_dir = calculate_supertrend(df, period=10, multiplier=3.0)
    assert len(st) == n
    assert len(st_dir) == n
    # Direction must be strictly +1 or -1
    valid_dirs = set(st_dir.dropna().unique())
    assert valid_dirs.issubset({-1, 1})


def test_volume_profile_calculation():
    """Verify Volume Profile POC and Value Area bounds (VAL <= POC <= VAH)."""
    np.random.seed(42)
    n = 60
    close = np.linspace(200, 210, n)
    high = close + 2.0
    low = close - 2.0
    volume = np.random.uniform(500, 5000, n)
    df = pd.DataFrame({"high": high, "low": low, "close": close, "volume": volume})

    vp = calculate_volume_profile(df, lookback=50, n_bins=20)
    assert "poc" in vp and "vah" in vp and "val" in vp
    assert vp["val"] <= vp["poc"] <= vp["vah"]


def test_walk_forward_backtest_zero_leakage():
    """Verify TimeSeriesSplitWithEmbargo guarantees zero leakage in walk-forward backtest."""
    np.random.seed(42)
    n = 150
    close = np.linspace(100, 180, n) + np.random.normal(0, 2, n)
    high = close + 2.0
    low = close - 2.0
    volume = np.full(n, 1000)
    df = pd.DataFrame({"high": high, "low": low, "close": close, "volume": volume})

    res = run_walk_forward_backtest(df, n_splits=3, embargo_bars=5, forward_bars=3)
    assert res["status"] == "VALIDATED"
    assert res["embargo_verified"] is True
    assert 0.0 <= res["brier_score"] <= 2.0
    assert 0.0 <= res["directional_accuracy"] <= 100.0


def test_indian_transaction_costs():
    """Verify authentic Indian statutory charges (brokerage, STT, GST, slippage)."""
    costs = calculate_indian_transaction_costs(entry_price=500.0, exit_price=520.0, shares=100)
    # Turnover = (500 + 520) * 100 = 102,000
    # Brokerage: min(20, 50000 * 0.0003=15) + min(20, 52000 * 0.0003=15.6) = ~30.6
    # STT: 102,000 * 0.001 = 102
    assert costs["total_cost"] > 100.0
    assert costs["stt"] == 102.0
    assert costs["brokerage"] > 0
    assert costs["gst"] > 0
    assert costs["slippage"] > 0


def test_prediction_api_status_endpoint():
    """Verify /api/prediction/status returns ONLINE and layer health."""
    client = TestClient(app)
    resp = client.get("/api/prediction/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ONLINE"
    assert "L1_market_data" in data["layers"]
    assert "L3_probabilistic_ensemble" in data["layers"]
    assert "L5_risk_and_range" in data["layers"]


@pytest.mark.asyncio
async def test_predict_stock_price_mocked(monkeypatch):
    """End-to-end test of 6-layer prediction engine with mocked Yahoo provider data."""
    from data.providers.yahoo import YahooProvider

    n = 250
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = np.linspace(240, 270, n)
    high = close + 2.0
    low = close - 2.0
    vol = np.random.uniform(1000, 5000, n)
    mock_df = pd.DataFrame({"high": high, "low": low, "close": close, "volume": vol}, index=dates)

    nifty_close = np.linspace(24000, 25000, n)
    mock_nifty = pd.DataFrame({"close": nifty_close}, index=dates)
    mock_vix = pd.DataFrame({"close": np.full(n, 14.5)}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {
            "VEDL": mock_df,
            "^NSEI": mock_nifty,
            "^INDIAVIX": mock_vix,
        }

    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)
    from data.providers.tradingview import TradingViewProvider
    async def mock_tv_quote(self, symbol):
        return None
    monkeypatch.setattr(TradingViewProvider, "get_quote", mock_tv_quote)

    res = await predict_stock_price("VEDL", force_refresh=True)

    assert res["status"] == "PREDICTION_ACTIVE"
    assert res["symbol"] == "VEDL"
    assert res["company_name"] == "Vedanta Limited"
    # When no mock is applied, TradingView/Bhavcopy provides real-time/EOD marks (0m lag)
    assert res["data_delay_minutes"] in {0, 15}
    assert res["feed_source"] in {"TRADINGVIEW_LIVE", "NSE_BHAVCOPY_EOD", "YAHOO_NSE_DELAYED"}
    assert res["direction"] in {"UP", "DOWN", "SIDEWAYS"}
    assert "source" in res
    # Commit 38087a4 added fail-closed ML promotion gate emitting STATISTICAL_ML_GATED.
    assert res["source"] in {"LOCAL_HEURISTIC", "ML_SIDECAR", "ML_ENSEMBLE", "STATISTICAL_ML_GATED"}
    # Verify as_of is stamped from the candle bar, NOT request clock time!
    assert res["as_of_iso"] != res["prediction_timestamp"]
    assert "2025" in res["as_of_iso"]
    assert "probabilities" in res
    probs = res["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0
    assert "price_levels" in res
    pl = res["price_levels"]
    assert pl["lower_range"] < pl["reference_price"] < pl["upper_range"]
    assert "rationale" in res and len(res["rationale"]) > 20
    assert "market_context" in res
    assert res["market_context"]["vix_regime"] == "NORMAL_SWING"


@pytest.mark.asyncio
async def test_predict_stock_sidecar_source_propagation(monkeypatch):
    """Verify that when ML Sidecar responds, prediction_engine stamps source: ML_SIDECAR."""
    from data.providers.yahoo import YahooProvider

    n = 250
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    close = np.linspace(100, 150, n)
    mock_df = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": np.full(n, 1000)}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {"RELIANCE": mock_df, "^NSEI": mock_df, "^INDIAVIX": pd.DataFrame({"close": np.full(n, 14.5)}, index=dates)}

    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)

    # Mock predict_advanced returning ML_SIDECAR
    import agents.ai_engine.ensemble as ens
    def mock_predict_adv(df, symbol="", offline=True, force_refresh=False):
        return {
            "source": "ML_SIDECAR",
            "direction": "UP",
            "confidence": 88.0,
            "prob_up": 85.0,
            "prob_down": 10.0,
            "calibrated_trade_win_probability": 88.0,
        }
    monkeypatch.setattr(ens, "predict_advanced", mock_predict_adv)

    res = await predict_stock_price("RELIANCE", force_refresh=True)
    assert res["source"] == "ML_SIDECAR"
    assert res["model_version"] == "v1.2.0-ml-sidecar"
    assert res["probabilities"]["bullish"] > 60.0
    assert res["confidence_score"] == 88.0
    assert res["as_of_iso"] != res["prediction_timestamp"]


@pytest.mark.asyncio
async def test_predict_stock_insufficient_data(monkeypatch):
    """Verify rejection when < 200 bars are available."""
    from data.providers.yahoo import YahooProvider

    # Only 50 bars
    n = 50
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    mock_df = pd.DataFrame({"high": [10.0]*n, "low": [8.0]*n, "close": [9.0]*n, "volume": [100]*n}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {"TINY": mock_df}

    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)

    res = await predict_stock_price("TINY", force_refresh=True)
    assert res["status"] == "INSUFFICIENT_DATA"
    assert res["probabilities"] is None
    assert res["price_levels"] is None
    assert "Insufficient historical data" in res["rationale"]
    assert res["available_bars"] == 50
    assert res["required_bars"] == 60
    assert res["bars_remaining"] == 10
    assert res["first_trading_date"] == "2026-01-01"
    assert res["listing_range"] is not None
    assert res["listing_range"]["high"] == 10.0
    assert res["listing_range"]["low"] == 8.0


@pytest.mark.asyncio
async def test_predict_stock_shoonya_live_calibration(monkeypatch):
    """Verify Shoonya live tick calibration elevates feed_source to SHOONYA_LIVE with 0m delay."""
    from data.providers.yahoo import YahooProvider
    import api.feed_client

    n = 250
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = np.linspace(240, 270, n)
    high = close + 2.0
    low = close - 2.0
    vol = np.random.uniform(1000, 5000, n)
    mock_df = pd.DataFrame({"high": high, "low": low, "close": close, "volume": vol}, index=dates)

    nifty_close = np.linspace(24000, 25000, n)
    mock_nifty = pd.DataFrame({"close": nifty_close}, index=dates)
    mock_vix = pd.DataFrame({"close": np.full(n, 14.5)}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {
            "RELIANCE": mock_df,
            "^NSEI": mock_nifty,
            "^INDIAVIX": mock_vix,
        }

    async def mock_fetch_feed_snapshot(symbols, timeout=2.0):
        return {
            "quotes": {
                "RELIANCE": {"lp": 285.50, "open": 280.0, "high": 288.0, "low": 279.0}
            }
        }

    monkeypatch.setenv("FEED_SERVICE_URL", "http://mock-feed:8000")
    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)
    monkeypatch.setattr(api.feed_client, "fetch_feed_snapshot", mock_fetch_feed_snapshot)

    res = await predict_stock_price("RELIANCE", force_refresh=True)
    assert res["status"] == "PREDICTION_ACTIVE"
    assert res["feed_source"] == "SHOONYA_LIVE"
    assert res["data_delay_minutes"] == 0
    # Last close in price_levels should reflect calibrated live tick (285.50)
    assert res["price_levels"]["reference_price"] == 285.50


@pytest.mark.asyncio
async def test_predict_stock_tradingview_calibration(monkeypatch):
    """Verify that when Box C does not have symbol, TradingView calibrates live tick (Option C)."""
    from data.providers.yahoo import YahooProvider
    from data.providers.tradingview import TradingViewProvider
    from data.providers.base import MarketQuote

    n = 250
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = np.linspace(200, 240, n)
    mock_df = pd.DataFrame({"high": close + 2.0, "low": close - 2.0, "close": close, "volume": np.full(n, 1000)}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {"VEDL": mock_df, "^NSEI": pd.DataFrame({"close": np.full(n, 25000)}, index=dates), "^INDIAVIX": pd.DataFrame({"close": np.full(n, 15.0)}, index=dates)}

    async def mock_tv_get_quote(self, symbol):
        return MarketQuote(
            symbol="VEDL",
            price=245.50,
            open=240.0,
            high=248.0,
            low=239.0,
            close=245.50,
            prev_close=240.0,
            change_pct=2.29,
            volume=500000.0,
            source="TRADINGVIEW_LIVE",
            data_age_seconds=1.5,
            quality_score=1.0,
        )

    # Box C not configured
    monkeypatch.delenv("FEED_SERVICE_URL", raising=False)
    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)
    monkeypatch.setattr(TradingViewProvider, "get_quote", mock_tv_get_quote)

    res = await predict_stock_price("VEDL", force_refresh=True)
    assert res["status"] == "PREDICTION_ACTIVE"
    assert res["feed_source"] == "TRADINGVIEW_LIVE"
    assert res["data_delay_minutes"] == 0
    assert res["price_levels"]["reference_price"] == 245.50


@pytest.mark.asyncio
async def test_predict_stock_yahoo_delayed_fallback(monkeypatch):
    """Verify that when both Box C and TradingView fail during market hours, falls back to Yahoo 15m delay."""
    from data.providers.yahoo import YahooProvider
    from data.providers.tradingview import TradingViewProvider
    import agents.data_ingestion.nse_live_quote as nse_lq

    n = 250
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = np.linspace(200, 240, n)
    mock_df = pd.DataFrame({"high": close + 2.0, "low": close - 2.0, "close": close, "volume": np.full(n, 1000)}, index=dates)

    async def mock_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        return {"VEDL": mock_df, "^NSEI": pd.DataFrame({"close": np.full(n, 25000)}, index=dates), "^INDIAVIX": pd.DataFrame({"close": np.full(n, 15.0)}, index=dates)}

    async def mock_tv_fail(self, symbol):
        return None

    monkeypatch.delenv("FEED_SERVICE_URL", raising=False)
    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", mock_get_batch_ohlcv)
    monkeypatch.setattr(TradingViewProvider, "get_quote", mock_tv_fail)
    monkeypatch.setattr(nse_lq, "is_nse_market_open", lambda: True)

    res = await predict_stock_price("VEDL", force_refresh=True)
    assert res["status"] == "PREDICTION_ACTIVE"
    assert res["feed_source"] == "YAHOO_NSE_DELAYED"
    assert res["data_delay_minutes"] == 15



def test_prediction_engine_rejects_simulated_and_outlier_tick(monkeypatch):
    """predict_stock_price must never let Box C SIMULATED or >20% outlier ticks corrupt LTP."""
    import asyncio
    from unittest.mock import AsyncMock, patch
    import numpy as np
    import pandas as pd
    from agents.ai_engine.prediction_engine import predict_stock_price
    from data.providers.base import MarketQuote

    n = 80
    dates = pd.date_range("2026-08-01", periods=n, freq="B")
    closes = np.linspace(840.0, 862.0, n)
    df = pd.DataFrame({
        "timestamp": dates,
        "open": closes - 2.0,
        "high": closes + 5.0,
        "low": closes - 5.0,
        "close": closes,
        "volume": np.full(n, 1_500_000.0),
    })
    idx_df = pd.DataFrame({
        "timestamp": dates,
        "open": np.full(n, 25000.0),
        "high": np.full(n, 25100.0),
        "low": np.full(n, 24900.0),
        "close": np.full(n, 25050.0),
        "volume": np.full(n, 1_000_000.0),
    })
    vix_df = pd.DataFrame({
        "timestamp": dates,
        "open": np.full(n, 14.5),
        "high": np.full(n, 15.0),
        "low": np.full(n, 14.0),
        "close": np.full(n, 14.8),
        "volume": np.full(n, 100_000.0),
    })
    ohlcv_map = {"HDFCBANK": df.copy(), "^NSEI": idx_df, "^INDIAVIX": vix_df}

    monkeypatch.setenv("FEED_SERVICE_URL", "http://mock-box-c.local")
    corrupt_snap = {
        "source": "SHOONYA_SIMULATED",
        "quotes": {"HDFCBANK": {"lp": 1734.39, "prev_close": 862.0}},
    }
    bad_tv = MarketQuote(
        symbol="HDFCBANK",
        price=1734.39,
        open=862.0,
        high=1735.0,
        low=860.0,
        close=1734.39,
        volume=1_000_000.0,
        source="TRADINGVIEW_LIVE",
        quality_score=1.0,
    )

    with patch("data.providers.yahoo.YahooProvider.get_batch_ohlcv", new=AsyncMock(return_value=ohlcv_map)), \
         patch("api.feed_client.fetch_feed_snapshot", new=AsyncMock(return_value=corrupt_snap)), \
         patch("data.providers.tradingview.TradingViewProvider.get_quote", new=AsyncMock(return_value=bad_tv)):
        res = asyncio.run(predict_stock_price("HDFCBANK", force_refresh=True))
        ref_p = res["price_levels"]["reference_price"]
        assert ref_p < 900.0
        assert res["feed_source"] != "SHOONYA_LIVE"
        assert res["feed_source"] != "TRADINGVIEW_LIVE"


def test_heuristic_probabilities_calibrated_and_index_volume_clamped(monkeypatch):
    """Heuristic probabilities remain realistically damped (<=78 conf) and index tick volume is clamped."""
    import asyncio
    from unittest.mock import AsyncMock, patch
    from data.providers.base import MarketQuote
    from agents.ai_engine.prediction_engine import compute_3class_probabilities, predict_stock_price

    p_up, p_down, p_side, conf = compute_3class_probabilities(
        300.0, 290.0, 280.0, 250.0, 85.0, 3.5, 1, 45.0, 2.5, 10.5, 15.0
    )
    assert round(p_up + p_down + p_side, 1) == 100.0
    assert p_up < 75.0
    assert 45.0 <= conf <= 78.0

    n = 250
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    closes = np.linspace(24000.0, 25900.0, n)
    idx_df = pd.DataFrame({
        "timestamp": dates,
        "open": closes - 20.0,
        "high": closes + 50.0,
        "low": closes - 50.0,
        "close": closes,
        "volume": np.zeros(n, dtype=float),
    })
    vix_df = pd.DataFrame({"timestamp": dates, "close": np.full(n, 15.0)})
    tv_idx = MarketQuote(
        symbol="NIFTY 50",
        price=25920.0,
        open=25880.0,
        high=25950.0,
        low=25850.0,
        close=25920.0,
        volume=250_000_000.0,
        source="TRADINGVIEW_LIVE",
        quality_score=1.0,
    )

    import agents.ai_engine.ensemble as ens
    monkeypatch.setattr(
        ens,
        "predict_advanced",
        lambda df, symbol="", offline=True, force_refresh=False: {
            "source": "LOCAL_HEURISTIC",
            "direction": "UP",
            "confidence": 34.0,
            "prob_up": 67.0,
            "prob_down": 33.0,
            "calibrated_trade_win_probability": 34.0,
            "model_votes": {"statistical": {"direction": "UP", "confidence": 34.0}},
        },
    )

    with patch("data.providers.yahoo.YahooProvider.get_batch_ohlcv", new=AsyncMock(return_value={"NIFTY 50": idx_df, "^INDIAVIX": vix_df})), \
         patch("data.providers.tradingview.TradingViewProvider.get_quote", new=AsyncMock(return_value=tv_idx)):
        res = asyncio.run(predict_stock_price("NIFTY 50", force_refresh=True))
        assert res["indicators"]["volume_ratio_20"] == 1.0
        assert res["confidence_score"] <= 78.0
        assert res["calibrated_trade_win_probability"] == res["confidence_score"]


def test_ml_sidecar_calibrated_win_prob_and_diagnostics(monkeypatch):
    """Sidecar prefers calibrated_trade_win_probability over raw margin confidence, and client tracks 403 error."""
    import asyncio
    from unittest.mock import MagicMock, AsyncMock, patch
    import api.ml_client as mlc
    from agents.ai_engine.prediction_engine import predict_stock_price

    mlc.reset_ml_sidecar_state()
    monkeypatch.delenv("SERVICE_ROLE", raising=False)
    monkeypatch.setenv("ML_SIDECAR_URL", "http://mock-box-b.local")

    fake_resp = MagicMock()
    fake_resp.status_code = 403
    fake_resp.text = "Invalid internal authorization token"
    fake_client = MagicMock()
    fake_client.post = MagicMock(return_value=fake_resp)
    monkeypatch.setattr(mlc, "_get_sync_client", lambda to: fake_client)

    n = 80
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    closes = np.linspace(1200.0, 1340.0, n)
    df = pd.DataFrame({
        "timestamp": dates,
        "open": closes - 2.0,
        "high": closes + 5.0,
        "low": closes - 5.0,
        "close": closes,
        "volume": np.full(n, 1_000_000.0),
    })
    assert mlc.infer_remote_sync("RELIANCE", df) is None
    diag = mlc.get_ml_sidecar_diagnostics()
    assert "HTTP 403" in (diag["last_error"] or "")

    import agents.ai_engine.ensemble as ens
    monkeypatch.setattr(
        ens,
        "predict_advanced",
        lambda d, symbol="", offline=True, force_refresh=False: {
            "source": "ML_SIDECAR",
            "direction": "DOWN",
            "confidence": 14.0,
            "prob_up": 43.0,
            "prob_down": 57.0,
            "calibrated_trade_win_probability": 59.4,
        },
    )
    vix_df = pd.DataFrame({"timestamp": dates, "close": np.full(n, 15.0)})
    with patch("data.providers.yahoo.YahooProvider.get_batch_ohlcv", new=AsyncMock(return_value={"RELIANCE": df, "^NSEI": df, "^INDIAVIX": vix_df})), \
         patch("data.providers.tradingview.TradingViewProvider.get_quote", new=AsyncMock(return_value=None)):
        res = asyncio.run(predict_stock_price("RELIANCE", force_refresh=True))
        assert res["source"] == "ML_SIDECAR"
        assert res["confidence_score"] == 59.4


def test_walk_forward_barrier_sl_and_precompute_persistence(tmp_path, monkeypatch):
    """Walk-forward catches intrabar stop loss before close recovery, and precompute persists per-symbol metrics."""
    from agents.ai_engine.backtest_validator import (
        _simulate_barrier_exit,
        load_validation_summary,
        precompute_validation_summaries,
    )

    # Bar 1 dips below SL=95.0 even though Bar 3 recovers to 112.0 -> must exit on STOP_LOSS!
    df_bars = pd.DataFrame({
        "open": [100.0, 99.0, 102.0, 110.0],
        "high": [101.0, 100.0, 105.0, 113.0],
        "low": [99.0, 93.0, 101.0, 109.0],
        "close": [100.0, 98.0, 104.0, 112.0],
    })
    exit_px, reason = _simulate_barrier_exit(df_bars, 0, 3, 1, 95.0, 110.0)
    assert reason == "STOP_LOSS"
    assert exit_px == 95.0

    # Precompute persists into JSON/DB cleanly when runtime_state fails or saves
    monkeypatch.setenv("MODELS_DIR", str(tmp_path))
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: None)
    saved_store = {}
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: saved_store.setdefault(k, v))

    n = 150
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = np.linspace(100.0, 160.0, n) + np.sin(np.arange(n) * 0.2) * 3.0
    mock_sym_df = pd.DataFrame({
        "open": close - 1.0,
        "high": close + 2.0,
        "low": close - 2.0,
        "close": close,
        "volume": np.full(n, 500_000.0),
    }, index=dates)
    mock_idx_df = pd.DataFrame({
        "open": close * 100.0,
        "high": close * 100.0 + 50.0,
        "low": close * 100.0 - 50.0,
        "close": close * 100.0,
        "volume": np.zeros(n),
    }, index=dates)
    mock_vix_df = pd.DataFrame({"close": np.full(n, 14.8)}, index=dates)

    res = precompute_validation_summaries(
        symbols=["RELIANCE"],
        fetch_batch_fn=lambda syms: {
            "RELIANCE": mock_sym_df,
            "^NSEI": mock_idx_df,
            "^INDIAVIX": mock_vix_df,
        },
    )
    assert res["ok"] is True
    assert res["updated"] == 1
    assert "RELIANCE" in res["symbols"]
    loaded = load_validation_summary("RELIANCE")
    assert loaded is not None and loaded["status"] == "VALIDATED"
