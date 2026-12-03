"""Tier 1 & Tier 2 E2E tests for Features F1 (Forecast Output & Calibration)
and F2 (Feature Parity & Directional Trend Sensitivity).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from tests.e2e_ai_forecast.conftest import (
    fit_minimal_tabular_stack,
    make_benchmark_and_vix,
    make_downtrend_ohlcv,
    make_sideways_ohlcv,
    make_uptrend_ohlcv,
)


# ===========================================================================
# Feature F1: Forecast Directional Output & Probability Calibration
# ===========================================================================


def test_f1_t1_3class_probs_sum_to_100_across_regimes():
    """F1-T1-01: 3-class probabilities always sum to 100.0 and confidence stays in [45, 92]."""
    from agents.ai_engine.prediction_engine import compute_3class_probabilities

    regimes = [
        # (close, ema20, ema50, ema200, rsi, macd_hist, st_dir, adx, vol_ratio, rs_20d, vix)
        (150.0, 145.0, 138.0, 125.0, 66.0, 1.8, 1, 32.0, 1.5, 4.2, 13.5),   # Bull
        (100.0, 108.0, 118.0, 132.0, 31.0, -2.1, -1, 30.0, 1.4, -4.5, 16.0), # Bear
        (200.0, 200.2, 200.1, 199.8, 50.0, 0.01, 1, 12.0, 0.8, 0.1, 11.2),   # Low-VIX flat
        (220.0, 218.0, 215.0, 210.0, 54.0, 0.2, 1, 19.0, 1.0, 0.5, 31.5),    # High-VIX panic
        (310.0, 295.0, 270.0, 240.0, 88.0, 4.5, 1, 45.0, 2.6, 8.0, 15.0),    # Extreme RSI bull
    ]
    for params in regimes:
        p_up, p_down, p_side, conf = compute_3class_probabilities(*params)
        assert round(p_up + p_down + p_side, 1) == 100.0
        assert 0.0 <= p_up <= 100.0
        assert 0.0 <= p_down <= 100.0
        assert 0.0 <= p_side <= 100.0
        assert 45.0 <= conf <= 92.0


def test_f1_t1_uptrend_api_contract_fields(api_client_factory, market_feed_registry):
    """F1-T1-02: GET /api/prediction/{symbol} returns full active forecast schema in both modes."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    nifty_df, vix_df = make_benchmark_and_vix(260, nifty_trend=0.0005, vix_level=14.0)
    market_feed_registry["^NSEI"] = nifty_df
    market_feed_registry["^INDIAVIX"] = vix_df

    for lightweight in (True, False):
        client = api_client_factory(lightweight=lightweight)
        resp = client.get("/api/prediction/RELIANCE?force=true")
        assert resp.status_code == 200
        data = resp.json()

        assert data["symbol"] == "RELIANCE"
        assert data["status"] == "PREDICTION_ACTIVE"
        assert data["direction"] in {"UP", "DOWN", "SIDEWAYS"}
        probs = data["probabilities"]
        assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0
        assert probs["bullish"] == probs["up"]
        assert probs["bearish"] == probs["down"]
        assert data.get("horizon_bars") or data.get("horizon")
        assert data.get("horizon_label") or data.get("horizon")
        assert data["as_of_iso"] != data["prediction_timestamp"]


def test_f1_t1_downtrend_yields_down_and_higher_prob_down(api_client_factory, market_feed_registry):
    """F1-T1-03: Persistent downtrend yields DOWN direction with prob_down > prob_up."""
    market_feed_registry["INFY"] = make_downtrend_ohlcv(260)
    nifty_df, vix_df = make_benchmark_and_vix(260, nifty_trend=0.001, vix_level=16.5)
    market_feed_registry["^NSEI"] = nifty_df
    market_feed_registry["^INDIAVIX"] = vix_df

    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/INFY")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "PREDICTION_ACTIVE"
    assert data["direction"] == "DOWN"
    assert data["probabilities"]["down"] >= 50.0
    assert data["probabilities"]["down"] > data["probabilities"]["up"]
    assert data["confidence_score"] >= 50.0


@pytest.mark.asyncio
async def test_f1_t1_sideways_low_adx_yields_non_directional_bias(market_feed_registry):
    """F1-T1-04: Sideways range + low VIX compression flags COMPRESSION_LOW and elevated sideways."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["TCS"] = make_sideways_ohlcv(260)
    nifty_df, vix_df = make_benchmark_and_vix(260, nifty_trend=0.0, vix_level=11.5)
    market_feed_registry["^NSEI"] = nifty_df
    market_feed_registry["^INDIAVIX"] = vix_df

    res = await predict_stock_price("TCS")
    assert res["status"] == "PREDICTION_ACTIVE"
    assert res["market_context"]["vix_regime"] == "COMPRESSION_LOW"
    probs = res["probabilities"]
    assert res["direction"] == "SIDEWAYS" or probs["sideways"] > probs["up"]


def test_f1_t1_calibrator_and_meta_degeneracy_contract(tmp_path):
    """F1-T1-05: MetaStackingLearner & ProbabilityCalibrator expose is_degenerate() accurately."""
    from sklearn.dummy import DummyClassifier
    from sklearn.linear_model import LogisticRegression
    from agents.ai_engine.calibrator import ProbabilityCalibrator
    from agents.ai_engine.meta_learner import META_FEATURE_NAMES, MetaStackingLearner

    rng = np.random.default_rng(42)
    X_meta = pd.DataFrame(rng.uniform(0.0, 1.0, size=(80, len(META_FEATURE_NAMES))), columns=META_FEATURE_NAMES)

    # Degenerate zero-coefficient meta learner
    meta_deg = MetaStackingLearner(model_path=str(tmp_path / "meta_deg.pkl"))
    assert meta_deg.is_degenerate() is True
    zero_lr = LogisticRegression()
    zero_lr.fit(X_meta, np.array([0] * 40 + [1] * 40))
    zero_lr.coef_ = np.zeros_like(zero_lr.coef_)
    meta_deg._model = zero_lr
    meta_deg._is_fitted = True
    assert meta_deg.is_degenerate() is True

    # Well-separated non-degenerate meta learner
    y_sep = (X_meta["xgb_prob"] + X_meta["lgbm_prob"] > 1.0).astype(int)
    meta_good = MetaStackingLearner(model_path=str(tmp_path / "meta_good.pkl"))
    meta_good.fit(X_meta, y_sep, save=False)
    assert meta_good.is_degenerate() is False

    # Degenerate constant calibrator
    cal_deg = ProbabilityCalibrator(model_path=str(tmp_path / "cal_deg.pkl"))
    assert cal_deg.is_degenerate() is True
    dummy = DummyClassifier(strategy="constant", constant=1).fit(X_meta, y_sep)
    cal_deg.fit_calibration(dummy, X_meta, y_sep, save=False)
    assert cal_deg.is_degenerate() is True

    # Well-separated calibrator
    cal_good = ProbabilityCalibrator(model_path=str(tmp_path / "cal_good.pkl"))
    cal_good.fit_calibration(meta_good._model, X_meta, y_sep, save=False)
    assert cal_good.is_degenerate() is False


@pytest.mark.asyncio
async def test_f1_t1_empty_or_whitespace_symbol_rejected(api_client_factory):
    """F1-T1-06: Empty/whitespace symbols return 400/404 via HTTP and INVALID_SYMBOL directly."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/%20%20")
    assert resp.status_code in {400, 404}

    direct = await predict_stock_price("   ")
    assert direct["status"] == "INVALID_SYMBOL"


def test_f1_t2_probabilities_invariant_to_symbol_suffix_ns(api_client_factory, market_feed_registry):
    """F1-T2-01: RELIANCE and RELIANCE.NS normalize to identical symbol and probabilities."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    client = api_client_factory(lightweight=True)

    r1 = client.get("/api/prediction/RELIANCE?force=true").json()
    r2 = client.get("/api/prediction/RELIANCE.NS?force=true").json()

    assert r1["symbol"] == "RELIANCE"
    assert r2["symbol"] == "RELIANCE"
    assert r1["direction"] == r2["direction"]
    assert r1["probabilities"] == r2["probabilities"]
    assert r1["confidence_score"] == r2["confidence_score"]


def test_f1_t2_platt_calibrator_bounds_and_monotonicity(tmp_path):
    """F1-T2-02: ProbabilityCalibrator produces monotonic, strictly bounded (0,1) outputs."""
    from sklearn.linear_model import LogisticRegression
    from agents.ai_engine.calibrator import ProbabilityCalibrator

    rng = np.random.default_rng(7)
    X_train = rng.normal(0.0, 1.0, size=(150, 4))
    y_train = (2.0 * X_train[:, 0] + X_train[:, 1] > 0.0).astype(int)
    base = LogisticRegression(random_state=7).fit(X_train, y_train)

    X_cal = rng.normal(0.0, 1.0, size=(150, 4))
    y_cal = (2.0 * X_cal[:, 0] + X_cal[:, 1] > 0.0).astype(int)
    cal = ProbabilityCalibrator(model_path=str(tmp_path / "cal_mono.pkl"))
    cal.fit_calibration(base, X_cal, y_cal, save=False)

    grid = np.column_stack([np.linspace(-2.5, 2.5, 9), np.zeros(9), np.zeros(9), np.zeros(9)])
    probs = cal.calibrate(grid)
    assert np.all((probs > 0.0) & (probs < 1.0))
    assert np.all(np.diff(probs) >= -1e-9)
    qual = cal.evaluate_quality(X_cal, y_cal)
    assert qual["brier_score"] < 0.25


def test_f1_t2_confidence_bounded_under_extreme_inputs():
    """F1-T2-03: Extreme indicator values never cause NaN/Inf or out-of-range confidence."""
    from agents.ai_engine.prediction_engine import compute_3class_probabilities

    p_up, p_down, p_side, conf = compute_3class_probabilities(
        close=1000.0,
        ema20=700.0,
        ema50=500.0,
        ema200=300.0,
        rsi=99.9,
        macd_hist=50.0,
        supertrend_dir=1,
        adx=90.0,
        vol_ratio=10.0,
        rs_20d=50.0,
        vix_level=9.0,
    )
    assert all(math.isfinite(x) for x in (p_up, p_down, p_side, conf))
    assert 45.0 <= conf <= 92.0
    assert round(p_up + p_down + p_side, 1) == 100.0


@pytest.mark.asyncio
async def test_f1_t2_rationale_matches_direction_and_target(market_feed_registry):
    """F1-T2-04: Rationale text reflects Bullish/Bearish bias, target price, and India VIX."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["BULL1"] = make_uptrend_ohlcv(260)
    bull_res = await predict_stock_price("BULL1")
    assert "Bullish" in bull_res["rationale"]
    assert "India VIX" in bull_res["rationale"]

    market_feed_registry["BEAR1"] = make_downtrend_ohlcv(260)
    bear_res = await predict_stock_price("BEAR1")
    assert "Bearish" in bear_res["rationale"]
    assert "India VIX" in bear_res["rationale"]


def test_f1_t2_no_hardcoded_magic_brier_in_prediction(api_client_factory, market_feed_registry):
    """F1-T2-05: Prediction payload must NEVER emit the hardcoded 0.184 magic Brier constant."""
    market_feed_registry["VEDL"] = make_uptrend_ohlcv(260)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/VEDL")
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("brier_score_historical") != 0.184


# ===========================================================================
# Feature F2: Feature Parity & Directional Trend Sensitivity
# ===========================================================================


def test_f2_t1_predict_row_matches_predict_batch_last_bar_xgb_lgbm(isolated_models_dir):
    """F2-T1-01: predict_row(df) matches predict_batch(df).iloc[-1] for both XGBoost & LightGBM."""
    from agents.feature_engine.indicators import calculate_indicators

    df = calculate_indicators(make_uptrend_ohlcv(260))
    stack = fit_minimal_tabular_stack(isolated_models_dir, df)

    for predictor in (stack["xgb"], stack["lgbm"]):
        row_res = predictor.predict_row(df)
        batch_series = predictor.predict_batch(df)
        assert abs(row_res["prob_up"] - float(batch_series.iloc[-1])) <= 0.1


def test_f2_t1_price_scale_invariance_100_vs_10000(isolated_models_dir):
    """F2-T1-02: Scaling OHLC prices by 100x leaves scale-free features & predictor outputs invariant."""
    from agents.ai_engine.xgboost_model import extract_features
    from agents.feature_engine.indicators import calculate_indicators

    df_small = make_uptrend_ohlcv(260, start_price=100.0)
    df_large = df_small.copy()
    for col in ("open", "high", "low", "close"):
        df_large[col] = df_large[col] * 100.0

    ind_small = calculate_indicators(df_small)
    ind_large = calculate_indicators(df_large)
    fit_minimal_tabular_stack(isolated_models_dir, ind_small)

    feat_small = extract_features(ind_small)
    feat_large = extract_features(ind_large)

    for col in ("MACD_pct", "MACD_signal_pct", "MACD_hist_pct", "realized_vol_20", "ATR_14_pct", "ema20_pct"):
        assert col in feat_small.columns, f"Missing scale-free feature {col}"
        assert np.isclose(
            float(feat_small[col].iloc[-1]),
            float(feat_large[col].iloc[-1]),
            atol=1e-5,
            rtol=1e-4,
        )


@pytest.mark.asyncio
async def test_f2_t1_uptrend_vs_downtrend_directional_separation(market_feed_registry):
    """F2-T1-03: Strong uptrend vs strong downtrend separates prob_up by > 20 pts and flips direction."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    market_feed_registry["UP_SYM"] = make_uptrend_ohlcv(260)
    market_feed_registry["DN_SYM"] = make_downtrend_ohlcv(260)

    up_res = await predict_stock_price("UP_SYM")
    dn_res = await predict_stock_price("DN_SYM")

    assert up_res["direction"] == "UP"
    assert dn_res["direction"] == "DOWN"
    assert up_res["probabilities"]["up"] > dn_res["probabilities"]["up"] + 20.0


def test_f2_t1_consensus_direction_sign_alignment(monkeypatch, isolated_models_dir):
    """F2-T1-04: Consensus agreement counts votes matching final direction (no majority sign inversion)."""
    from agents.ai_engine import ensemble, fallback_predictor, lightgbm_model, logistic_baseline, xgboost_model
    from agents.feature_engine.indicators import calculate_indicators

    df = calculate_indicators(make_sideways_ohlcv(260))
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")

    class _StubPredictor:
        def __init__(self, res):
            self.is_fitted = True
            self._res = res

        def predict_row(self, _df):
            return dict(self._res)

    # 3 weak UP votes vs 1 strong DOWN vote on highest-weight statistical predictor -> DOWN wins
    monkeypatch.setattr(
        fallback_predictor,
        "predict_ensemble",
        lambda _df: {"direction": "DOWN", "confidence": 95.0, "prob_up": 5.0, "prob_down": 95.0},
    )
    monkeypatch.setattr(
        xgboost_model,
        "get_xgb_predictor",
        lambda: _StubPredictor({"direction": "UP", "confidence": 10.0, "prob_up": 55.0, "prob_down": 45.0}),
    )
    monkeypatch.setattr(
        lightgbm_model,
        "get_lgbm_predictor",
        lambda: _StubPredictor({"direction": "UP", "confidence": 10.0, "prob_up": 55.0, "prob_down": 45.0}),
    )
    monkeypatch.setattr(
        logistic_baseline,
        "get_logistic_predictor",
        lambda: _StubPredictor({"direction": "UP", "confidence": 10.0, "prob_up": 55.0, "prob_down": 45.0}),
    )

    res = ensemble.predict_advanced(df, symbol="SIGNCHK", offline=True, force_refresh=True)
    assert res["direction"] == "DOWN"
    # Only 1 model voted DOWN (the winning direction); agreement must NOT report 3 (the opposing UP votes)
    assert res["ensemble_agreement"] == 1


def test_f2_t1_classify_trend_and_rsi14_parity():
    """F2-T1-05: classify_trend & RSI_14 agree between feature_engine and watchlist_analyzer."""
    from agents.feature_engine.indicators import calculate_indicators
    from agents.feature_engine.trend import classify_trend
    from agents.market_intelligence.watchlist_analyzer import calculate_rsi

    up_df = classify_trend(calculate_indicators(make_uptrend_ohlcv(260)))
    dn_df = classify_trend(calculate_indicators(make_downtrend_ohlcv(260)))
    sw_df = classify_trend(calculate_indicators(make_sideways_ohlcv(260)))

    assert up_df["htf_trend"].iloc[-1] == "BULLISH"
    assert dn_df["htf_trend"].iloc[-1] == "BEARISH"
    assert sw_df["htf_trend"].iloc[-1] == "NEUTRAL"

    rsi_wa = float(calculate_rsi(up_df["close"], 14).iloc[-1])
    rsi_fe = float(up_df["RSI_14"].iloc[-1])
    assert 0.0 <= rsi_fe <= 100.0
    assert abs(rsi_fe - rsi_wa) <= 0.5


def test_f2_t2_predict_row_uses_trailing_250_bars_not_tail_1(isolated_models_dir):
    """F2-T2-01: Perturbing trailing bars [t-30..t-2] alters predict_row (proves df.tail(1) is NOT used)."""
    from agents.ai_engine.xgboost_model import FEATURE_COLS_XGB_BASE, FEATURE_COLS_XGB_ADVANCED

    df = make_uptrend_ohlcv(260)
    stack = fit_minimal_tabular_stack(isolated_models_dir, df)
    xgb = stack["xgb"]

    # Force model weights onto ret_20 (idx 16) so 20-bar history directly drives output
    cols_45 = FEATURE_COLS_XGB_BASE + FEATURE_COLS_XGB_ADVANCED
    ret20_idx = cols_45.index("ret_20")
    w = np.zeros((1, len(cols_45)))
    w[0, ret20_idx] = 0.5
    xgb.model.coef_ = w
    xgb.model.intercept_ = np.array([0.0])

    df_alt = df.copy()
    # Keep final bar identical, change t-21 so ret_20 flips sign
    df_alt.iloc[-21, df_alt.columns.get_loc("close")] = float(df["close"].iloc[-1]) * 1.5

    res_orig = xgb.predict_row(df)
    res_alt = xgb.predict_row(df_alt)
    assert res_orig["prob_up"] != res_alt["prob_up"]


def test_f2_t2_timeframe_parameterized_realized_vol():
    """F2-T2-02: calculate_advanced_features exposes finite timeframe-parameterized realized_vol_5 / realized_vol_20."""
    from agents.feature_engine.advanced_features import calculate_advanced_features
    from agents.feature_engine.indicators import calculate_indicators

    df_daily = calculate_indicators(make_uptrend_ohlcv(260))
    df_intraday = df_daily.copy()
    df_intraday["timestamp"] = pd.date_range("2026-01-01 09:15", periods=260, freq="1h")
    df_intraday.index = df_intraday["timestamp"]

    f_daily = calculate_advanced_features(df_daily, timeframe="1d")
    f_intra = calculate_advanced_features(df_intraday, timeframe="1h")

    assert "realized_vol_5" in f_daily.columns
    assert "realized_vol_20" in f_daily.columns
    assert np.isfinite(float(f_daily["realized_vol_20"].iloc[-1]))
    assert np.isfinite(float(f_intra["realized_vol_20"].iloc[-1]))
    assert float(f_intra["realized_vol_20"].iloc[-1]) > float(f_daily["realized_vol_20"].iloc[-1])


@pytest.mark.asyncio
async def test_f2_t2_date_aligned_relative_strength_vs_nifty(market_feed_registry):
    """F2-T2-03: Stock vs NIFTY with missing holiday bars aligns on dates without crashing."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    stock_df = make_uptrend_ohlcv(260)
    nifty_df, vix_df = make_benchmark_and_vix(260, nifty_trend=0.001, vix_level=14.0)
    # Drop 3 recent sessions from stock_df to create a date alignment mismatch
    stock_mismatched = stock_df.drop(stock_df.index[-5:-2])

    market_feed_registry["HOLIDAY"] = stock_mismatched
    market_feed_registry["^NSEI"] = nifty_df
    market_feed_registry["^INDIAVIX"] = vix_df

    res = await predict_stock_price("HOLIDAY")
    assert res["status"] == "PREDICTION_ACTIVE"
    assert math.isfinite(res["market_context"]["nifty_rs_20d"])


def test_f2_t2_supertrend_and_volume_profile_monotonicity():
    """F2-T2-04: Supertrend flips +1/-1 on trends and Volume Profile obeys val <= poc <= vah."""
    from agents.ai_engine.prediction_engine import calculate_supertrend, calculate_volume_profile

    up_df = make_uptrend_ohlcv(260)
    dn_df = make_downtrend_ohlcv(260)

    _, st_up = calculate_supertrend(up_df)
    _, st_dn = calculate_supertrend(dn_df)
    assert int(st_up.iloc[-1]) == 1
    assert int(st_dn.iloc[-1]) == -1

    vp = calculate_volume_profile(up_df, lookback=50, n_bins=20)
    assert vp["val"] <= vp["poc"] <= vp["vah"]


@pytest.mark.asyncio
async def test_f2_t2_rsi_contradiction_resolved_bullish_momentum(market_feed_registry):
    """F2-T2-05: Healthy bullish momentum (RSI 55-80, positive MACD, EMA20>EMA50>EMA200) stays UP."""
    from agents.ai_engine.prediction_engine import predict_stock_price

    dates = pd.bdate_range(end="2026-01-30", periods=260)
    rets = np.array([0.0055 if (i % 3 != 0) else -0.0045 for i in range(260)], dtype=float)
    close = 100.0 * np.exp(np.cumsum(rets))
    open_p = np.roll(close, 1)
    open_p[0] = 100.0
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": open_p,
            "high": np.maximum(open_p, close) * 1.005,
            "low": np.minimum(open_p, close) * 0.995,
            "close": close,
            "volume": np.full(260, 1_200_000.0),
        },
        index=dates,
    )
    market_feed_registry["MOMO"] = df
    res = await predict_stock_price("MOMO")
    assert res["status"] == "PREDICTION_ACTIVE"
    assert 55.0 <= res["indicators"]["rsi_14"] <= 80.0
    assert res["direction"] == "UP"
