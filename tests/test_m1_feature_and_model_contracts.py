"""M1 Regression Suite: Feature Stationarity, Train/Serve Parity, Directional Labels, and Non-Degenerate Stacking/Calibration."""

from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _make_ohlcv(n: int = 300, freq: str = "D", base_price: float = 100.0, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2025-01-01", periods=n, freq=freq)
    rets = rng.normal(0.0005, 0.012, size=n)
    close = base_price * np.exp(np.cumsum(rets))
    open_ = close * (1.0 + rng.normal(0.0, 0.002, size=n))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.006, size=n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.006, size=n)))
    vol = rng.integers(10_000, 100_000, size=n).astype(float)
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
        }
    )


def test_advanced_features_timeframe_aware_volatility_and_auto_inference():
    from agents.feature_engine.advanced_features import calculate_advanced_features

    daily_df = _make_ohlcv(120, freq="D", base_price=500.0, seed=7)
    res_1d = calculate_advanced_features(daily_df, timeframe="1d")
    res_1h = calculate_advanced_features(daily_df, timeframe="1h")
    res_auto = calculate_advanced_features(daily_df)  # 1-arg backward compat

    # Auto-inferred daily cadence matches explicit timeframe="1d"
    assert np.allclose(res_auto["realized_vol_20"].values, res_1d["realized_vol_20"].values, atol=1e-9)
    assert np.allclose(res_auto["realized_vol_5"].values, res_1d["realized_vol_5"].values, atol=1e-9)

    # 1h scales by sqrt(252*24) vs 1d sqrt(252) -> exact sqrt(24) ratio on unclipped interior bars
    valid = (res_1h["realized_vol_20"] < 199.0) & (res_1d["realized_vol_20"] > 1.0)
    assert valid.any()
    ratios = res_1h.loc[valid, "realized_vol_20"] / res_1d.loc[valid, "realized_vol_20"]
    assert np.allclose(ratios.values, np.sqrt(24.0), rtol=1e-6)
    assert float(res_1d["realized_vol_20"].iloc[-1]) < 100.0


def test_xgboost_scale_free_v2_invariance_and_fixture_compatibility():
    from agents.ai_engine.xgboost_model import (
        FEATURE_COLS_XGB,
        FEATURE_SET_VERSION,
        extract_features,
    )
    from agents.ai_engine.lightgbm_model import FEATURE_COLS_LGBM
    from agents.feature_engine.indicators import calculate_indicators

    assert FEATURE_SET_VERSION == "scale_free_v2"
    assert len(FEATURE_COLS_XGB) == 173
    assert FEATURE_COLS_LGBM == FEATURE_COLS_XGB
    for col in ("MACD_pct", "MACD_signal_pct", "MACD_hist_pct"):
        assert col in FEATURE_COLS_XGB
    for raw_col in ("MACD", "MACD_signal", "MACD_hist"):
        assert raw_col not in FEATURE_COLS_XGB

    # 1. Price-scaling invariance (50x scale)
    df_base = calculate_indicators(_make_ohlcv(260, freq="D", base_price=100.0, seed=11))
    df_scaled = df_base.copy()
    for pcol in ("open", "high", "low", "close", "EMA_20", "EMA_50", "EMA_200", "ATR_14", "BB_upper", "BB_lower", "MACD", "MACD_signal", "MACD_hist"):
        if pcol in df_scaled.columns:
            df_scaled[pcol] = df_scaled[pcol] * 50.0

    f_base = extract_features(df_base)
    f_scaled = extract_features(df_scaled)
    assert f_base.shape == (len(df_base), 173)
    assert np.allclose(f_base.values, f_scaled.values, atol=1e-6)

    # 2. Precomputed MACD*_pct only (no raw MACD*) and OHLCV-only fixtures
    df_pct_only = df_base.drop(columns=["MACD", "MACD_signal", "MACD_hist"]).copy()
    df_pct_only["MACD_pct"] = 0.25
    df_pct_only["MACD_signal_pct"] = 0.15
    df_pct_only["MACD_hist_pct"] = 0.10
    f_pct = extract_features(df_pct_only)
    assert f_pct.shape == (len(df_base), 173)
    assert np.isfinite(f_pct.values).all()
    assert np.allclose(f_pct["MACD_pct"].values, 0.25)

    df_ohlcv_only = _make_ohlcv(100, freq="D", base_price=200.0, seed=13)
    f_raw = extract_features(df_ohlcv_only)
    assert f_raw.shape == (100, 173)
    assert np.isfinite(f_raw.values).all()


def test_stale_pickle_version_rejected_by_xgb_and_lgbm(tmp_path):
    from agents.ai_engine.xgboost_model import XGBoostPredictor
    from agents.ai_engine.lightgbm_model import LightGBMPredictor

    stale_xgb = tmp_path / "stale_xgb.pkl"
    with open(stale_xgb, "wb") as f:
        pickle.dump({"model": object(), "feature_cols": ["RSI_14", "MACD"], "feature_importance": {}}, f)

    stale_lgbm = tmp_path / "stale_lgbm.pkl"
    with open(stale_lgbm, "wb") as f:
        pickle.dump({"model": object(), "feature_set_version": "v1_legacy", "feature_cols": ["RSI_14"]}, f)

    assert XGBoostPredictor(model_path=str(stale_xgb)).is_fitted is False
    assert LightGBMPredictor(model_path=str(stale_lgbm)).is_fitted is False


def test_predict_row_uses_trailing_context_and_matches_predict_batch(tmp_path, monkeypatch):
    from agents.ai_engine.xgboost_model import XGBoostPredictor
    from agents.ai_engine.lightgbm_model import LightGBMPredictor
    from agents.feature_engine.indicators import calculate_indicators

    monkeypatch.setenv("ENABLE_PYTORCH_MODELS", "false")
    df = calculate_indicators(_make_ohlcv(300, freq="D", base_price=250.0, seed=21))
    df["signal"] = "LONG"

    xgb = XGBoostPredictor(model_path=str(tmp_path / "xgb.pkl"))
    lgbm = LightGBMPredictor(model_path=str(tmp_path / "lgbm.pkl"))
    xgb.train(df, use_optuna=False, embargo_bars=10)
    lgbm.train(df, use_optuna=False, embargo_bars=10)
    assert xgb.is_fitted and lgbm.is_fitted

    for pred in (xgb, lgbm):
        row_res = pred.predict_row(df)
        batch_s = pred.predict_batch(df)
        assert row_res["prob_up"] == float(batch_s.iloc[-1])
        expected_dir = "UP" if row_res["prob_up"] >= 55.0 else ("DOWN" if row_res["prob_up"] < 45.0 else "NEUTRAL")
        assert row_res["direction"] == expected_dir

        # Perturb historical bars [-25:-5] while keeping the last bar [-1] identical:
        # proves predict_row uses trailing context (>= 250 bars, never df.tail(1) alone).
        df_perturbed = df.copy()
        df_perturbed.iloc[-25:-5, df_perturbed.columns.get_loc("close")] *= 0.70
        df_perturbed.iloc[-25:-5, df_perturbed.columns.get_loc("volume")] *= 10.0
        row_perturbed = pred.predict_row(df_perturbed)
        batch_perturbed = pred.predict_batch(df_perturbed)
        assert row_perturbed["prob_up"] == float(batch_perturbed.iloc[-1])

        import agents.ai_engine.xgboost_model as xm
        import agents.ai_engine.lightgbm_model as lm
        mod = xm if isinstance(pred, XGBoostPredictor) else lm
        x_orig = mod._prepare_inference_features(df, pred.feature_cols, pred.model, tail_rows=500)
        x_pert = mod._prepare_inference_features(df_perturbed, pred.feature_cols, pred.model, tail_rows=500)
        x_tail1 = mod._prepare_inference_features(df.tail(1), pred.feature_cols, pred.model, tail_rows=500)
        assert not np.allclose(x_orig, x_pert)
        assert not np.allclose(x_orig, x_tail1)


def test_directional_target_alignment_ignores_short_1r2r_inversion(tmp_path, monkeypatch):
    from agents.ai_engine.xgboost_model import XGBoostPredictor, TARGET_MODE_DIRECTION
    from agents.ai_engine.lightgbm_model import LightGBMPredictor
    from agents.feature_engine.indicators import calculate_indicators

    monkeypatch.setenv("ENABLE_PYTORCH_MODELS", "false")
    # Build alternating trend segments with df["signal"] == "SHORT" everywhere.
    # Under the old 1R:2R bug, downtrends (SHORT wins) were labeled class 1 ("UP").
    n = 280
    t = np.arange(n, dtype=float)
    close = 200.0 + 35.0 * np.sin(2.0 * np.pi * t / 40.0)
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2025-01-01", periods=n, freq="D"),
            "open": close - 0.5,
            "high": close + 1.5,
            "low": close - 1.5,
            "close": close,
            "volume": np.full(n, 20000.0),
        }
    )
    df = calculate_indicators(df)
    df["signal"] = "SHORT"

    xgb = XGBoostPredictor(model_path=str(tmp_path / "xgb_dir.pkl"))
    lgbm = LightGBMPredictor(model_path=str(tmp_path / "lgbm_dir.pkl"))
    m_xgb = xgb.train(df, use_optuna=False, embargo_bars=10, forward_bars=5, min_return_pct=0.25)
    m_lgb = lgbm.train(df, use_optuna=False, embargo_bars=10, forward_bars=5, min_return_pct=0.25)

    assert m_xgb["target_mode"] == TARGET_MODE_DIRECTION
    assert m_lgb["target_mode"] == TARGET_MODE_DIRECTION

    # Check alignment on an actual rising vs falling point
    fwd_5 = df["close"].shift(-5) - df["close"]
    up_idx = int(np.argmax(fwd_5.iloc[60:200].values)) + 60
    dn_idx = int(np.argmin(fwd_5.iloc[60:200].values)) + 60

    for pred in (xgb, lgbm):
        p_up_when_rising = pred.predict_row(df.iloc[: up_idx + 1])["prob_up"]
        p_up_when_falling = pred.predict_row(df.iloc[: dn_idx + 1])["prob_up"]
        assert p_up_when_rising > p_up_when_falling


def test_extract_features_skips_torch_when_pytorch_disabled(monkeypatch):
    from agents.ai_engine.xgboost_model import extract_features

    monkeypatch.setenv("ENABLE_PYTORCH_MODELS", "false")
    orig_torch = sys.modules.pop("torch", None)
    try:
        df = _make_ohlcv(80, freq="D")
        feats = extract_features(df)
        assert feats.shape == (80, 173)
        assert "torch" not in sys.modules
    finally:
        if orig_torch is not None:
            sys.modules["torch"] = orig_torch


def test_meta_learner_scaling_and_degeneracy_guards(tmp_path):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from agents.ai_engine.meta_learner import MetaStackingLearner, META_FEATURE_NAMES

    rng = np.random.default_rng(42)
    n = 80
    y = (np.arange(n) % 2).astype(int)
    # Small-variance informative signal across different feature scales
    X = pd.DataFrame(
        {
            "xgb_prob": np.where(y == 1, 0.54, 0.46) + rng.normal(0, 0.005, n),
            "lgbm_prob": np.where(y == 1, 0.53, 0.47) + rng.normal(0, 0.005, n),
            "lstm_prob": np.full(n, 0.5),
            "logit_prob": np.where(y == 1, 0.52, 0.48) + rng.normal(0, 0.005, n),
            "stat_score": np.where(y == 1, 0.55, 0.45) + rng.normal(0, 0.01, n),
            "trend_score": rng.uniform(-0.5, 0.5, n),
            "volatility_score": rng.uniform(0.2, 0.8, n),
            "adx_norm": rng.uniform(0.3, 1.0, n),
            "atr_pct": rng.uniform(0.005, 0.02, n),
        }
    )
    X["xgb_x_trend"] = X["xgb_prob"] * X["trend_score"]
    X["lstm_x_trend"] = X["lstm_prob"] * X["trend_score"]
    range_s = np.maximum(0.0, 1.0 - np.abs(X["trend_score"]))
    X["stat_x_range"] = X["stat_score"] * range_s
    X["lgbm_x_range"] = X["lgbm_prob"] * range_s
    X["stat_x_vol"] = X["stat_score"] * X["volatility_score"]
    X["model_disagreement"] = 0.05
    X = X[META_FEATURE_NAMES]

    meta_path = tmp_path / "meta.pkl"
    meta = MetaStackingLearner(model_path=str(meta_path))
    assert meta.is_degenerate() is True
    assert meta.predict_meta(X.iloc[[0]])["meta_active"] is False

    meta.fit(X, y, save=True)
    assert isinstance(meta._model, Pipeline)
    assert meta.is_degenerate() is False
    pred = meta.predict_meta(X.iloc[[0]])
    assert pred["meta_active"] is True

    # Legacy unscaled LogisticRegression pickle must be flagged degenerate
    legacy_path = tmp_path / "legacy_meta.pkl"
    legacy_clf = LogisticRegression().fit(X, y)
    with open(legacy_path, "wb") as f:
        pickle.dump(legacy_clf, f)
    legacy_meta = MetaStackingLearner(model_path=str(legacy_path))
    assert legacy_meta.is_degenerate() is True
    assert legacy_meta.predict_meta(X.iloc[[0]])["meta_active"] is False


def test_calibrator_degeneracy_directional_and_series_indexing(tmp_path):
    from sklearn.dummy import DummyClassifier
    from sklearn.linear_model import LogisticRegression
    from agents.ai_engine.calibrator import ProbabilityCalibrator

    X_cal = pd.DataFrame({"f1": np.linspace(-2.0, 2.0, 40), "f2": np.linspace(0.1, 0.9, 40)})
    y_cal = pd.Series((X_cal["f1"] > 0).astype(int).values, index=np.arange(100, 140))

    # 1. Constant DummyClassifier produces a_=0 -> is_degenerate() == True
    dummy = DummyClassifier(strategy="prior").fit(X_cal, y_cal)
    cal_deg = ProbabilityCalibrator(model_path=str(tmp_path / "deg_cal.pkl"))
    assert cal_deg.is_degenerate() is True
    cal_deg.fit_calibration(dummy, X_cal, y_cal, save=True)
    assert cal_deg.is_degenerate() is True
    assert not (tmp_path / "deg_cal.pkl").exists()
    assert np.allclose(cal_deg.calibrate(X_cal), 0.50)

    # 2. Valid LogisticRegression produces non-degenerate calibrator
    base = LogisticRegression().fit(X_cal, y_cal)
    cal_ok = ProbabilityCalibrator(model_path=str(tmp_path / "ok_cal.pkl"))
    cal_ok.fit_calibration(base, X_cal, y_cal, save=True)
    assert cal_ok.is_degenerate() is False
    assert (tmp_path / "ok_cal.pkl").exists()

    p_up = cal_ok.calibrate_directional(X_cal, direction="UP")
    p_dn = cal_ok.calibrate_directional(X_cal, direction="DOWN")
    p_neu = cal_ok.calibrate_directional(X_cal, direction="NEUTRAL")
    assert np.allclose(p_up + p_dn, 1.0)
    assert np.allclose(p_neu, 0.50)

    # Non-0-based pd.Series must not fail in evaluate_quality
    metrics = cal_ok.evaluate_quality(X_cal, y_cal)
    assert 0.0 <= metrics["brier_score"] <= 1.0
    assert 0.0 <= metrics["expected_calibration_error"] <= 1.0


def test_calibrator_rejects_inverted_platt_slope(tmp_path):
    from sklearn.linear_model import LogisticRegression
    from agents.ai_engine.calibrator import ProbabilityCalibrator

    X_cal = pd.DataFrame({"f1": np.linspace(-2.0, 2.0, 40), "f2": np.linspace(0.1, 0.9, 40)})
    y_up = np.asarray((X_cal["f1"] > 0).astype(int))
    y_inv = 1 - y_up

    # Base model fitted on true labels, calibrated on inverted labels -> a_ > 0
    base = LogisticRegression().fit(X_cal, y_up)
    cal_path = tmp_path / "inv_cal.pkl"
    cal_inv = ProbabilityCalibrator(model_path=str(cal_path))
    cal_inv.fit_calibration(base, X_cal, y_inv, save=True)
    assert cal_inv.is_degenerate() is True
    assert not cal_path.exists()
    assert np.allclose(cal_inv.calibrate(X_cal), 0.50)


def test_meta_learner_rejects_dominated_or_inverted_weights(tmp_path):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    from agents.ai_engine.meta_learner import META_FEATURE_NAMES, MetaStackingLearner

    rng = np.random.default_rng(7)
    n = 80
    # Construct target driven purely by adx_norm (nuisance), opposing base probability votes
    X = pd.DataFrame(rng.uniform(0.2, 0.8, size=(n, len(META_FEATURE_NAMES))), columns=META_FEATURE_NAMES)
    y = (X["adx_norm"] < 0.5).astype(int).values
    for col in ("xgb_prob", "lgbm_prob", "logit_prob", "stat_score"):
        X[col] = np.where(y == 1, 0.35, 0.65) + rng.normal(0, 0.02, n)

    pipe = Pipeline([("scaler", StandardScaler()), ("clf", LogisticRegression(C=0.5, random_state=42))])
    pipe.fit(X, y)
    bad_path = tmp_path / "bad_meta.pkl"
    with open(bad_path, "wb") as f:
        pickle.dump(pipe, f)

    meta = MetaStackingLearner(model_path=str(bad_path))
    assert meta.is_degenerate() is True
    assert meta.predict_meta(X.iloc[[0]])["meta_active"] is False


def test_anomaly_detector_exposes_is_fitted_property(tmp_path):
    from agents.ai_engine.anomaly_detector import MarketAnomalyDetector

    det = MarketAnomalyDetector(model_path=str(tmp_path / "missing_anom.pkl"))
    assert hasattr(det, "is_fitted")
    assert det.is_fitted is False
    det._is_fitted = True
    assert det.is_fitted is True
