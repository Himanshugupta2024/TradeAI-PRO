"""M1 Tests for agents/backtester/ensemble_validator.py (NSE + embargo + isolated full-stack retrain)."""

from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _synthetic_nse_df(n: int = 360) -> pd.DataFrame:
    rng = np.random.default_rng(101)
    ts = pd.date_range("2025-01-01", periods=n, freq="D")
    t = np.arange(n, dtype=float)
    close = 1200.0 + 40.0 * np.sin(2.0 * np.pi * t / 45.0) + np.cumsum(rng.normal(0.2, 4.0, n))
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": close - 1.5,
            "high": close + 6.0,
            "low": close - 6.0,
            "close": close,
            "volume": rng.integers(50_000, 300_000, size=n).astype(float),
        }
    )


def test_ensemble_validator_nse_offline_embargo_and_singleton_isolation():
    import agents.ai_engine.calibrator as cal_mod
    import agents.ai_engine.ensemble as ens_mod
    import agents.ai_engine.lightgbm_model as lm
    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.xgboost_model as xm
    from agents.backtester.ensemble_validator import result_to_dict, run_walk_forward_validation

    sentinel_xgb = object()
    sentinel_lgbm = object()
    sentinel_log = object()
    sentinel_meta = object()
    sentinel_cal = object()

    orig_xgb = xm._predictor
    orig_lgbm = lm._predictor
    orig_log = log_mod._LOGISTIC_PREDICTOR
    orig_meta = meta_mod._META_LEARNER
    orig_cal = cal_mod._CALIBRATOR

    xm._predictor = sentinel_xgb  # type: ignore[assignment]
    lm._predictor = sentinel_lgbm  # type: ignore[assignment]
    log_mod._LOGISTIC_PREDICTOR = sentinel_log  # type: ignore[assignment]
    meta_mod._META_LEARNER = sentinel_meta  # type: ignore[assignment]
    cal_mod._CALIBRATOR = sentinel_cal  # type: ignore[assignment]

    try:
        df = _synthetic_nse_df(360)
        res = run_walk_forward_validation(
            symbol="RELIANCE",
            timeframe="1d",
            n_folds=3,
            forward_bars=5,
            embargo_bars=10,
            asset_type="nse",
            df=df,
        )

        assert res.symbol == "RELIANCE"
        assert res.embargo_bars == 10
        assert res.embargo_verified is True
        assert res.n_folds >= 1
        assert 0.0 <= res.overall_accuracy <= 100.0
        assert 0.0 <= res.overall_brier_score <= 1.0
        for f in res.folds:
            assert 0.0 <= f.brier_score <= 1.0

        as_dict = result_to_dict(res)
        assert as_dict["embargo_verified"] is True
        assert as_dict["overall_brier_score"] == res.overall_brier_score

        # Globals must be restored cleanly in finally
        assert xm._predictor is sentinel_xgb
        assert lm._predictor is sentinel_lgbm
        assert log_mod._LOGISTIC_PREDICTOR is sentinel_log
        assert meta_mod._META_LEARNER is sentinel_meta
        assert cal_mod._CALIBRATOR is sentinel_cal
    finally:
        xm._predictor = orig_xgb
        lm._predictor = orig_lgbm
        log_mod._LOGISTIC_PREDICTOR = orig_log
        meta_mod._META_LEARNER = orig_meta
        cal_mod._CALIBRATOR = orig_cal
        with ens_mod._ENSEMBLE_CACHE_LOCK:
            ens_mod._ENSEMBLE_PRED_CACHE.clear()
