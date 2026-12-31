#!/usr/bin/env python3
"""
TradeAI PRO — Unified Model Training and Database Publishing Pipeline.
======================================================================
Works interchangeably across:
  - GitHub Actions (automated weekly cron / manual dispatch)
  - Kaggle Notebooks (CPU or GPU background execution)
  - Google Colab (interactive experimentation)
  - Local workstation

Supports:
  - NSE Equities (default: RELIANCE, TCS, HDFCBANK, INFY via yfinance)
  - Crypto Assets (BTC/USDT, ETH/USDT, SOL/USDT via CCXT / Binance)
  - Optuna tuning (or --quick for fast direct fit)
  - Direct packaging & publish to Supabase (via api.model_sync.publish_models_dir)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

# Ensure repository root is on sys.path
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from config import settings
from config.logger import get_logger

log = get_logger("train_and_publish")

DEFAULT_NSE_SYMBOLS = [
    "RELIANCE",
    "TCS",
    "HDFCBANK",
    "INFY",
    "ICICIBANK",
    "SBIN",
    "BHARTIARTL",
    "ITC",
    "LT",
    "AXISBANK",
]
DEFAULT_CRYPTO_SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]


def fetch_and_prepare(
    symbol: str,
    asset_type: str = "nse",
    timeframe: str = "1d",
    days: int = 730,
    df_override: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Fetch OHLCV data for NSE or Crypto and compute indicators & trend without 1R:2R signal skew."""
    from agents.feature_engine.indicators import calculate_indicators
    from agents.feature_engine.trend import classify_trend

    if df_override is not None:
        df = df_override.copy()
    else:
        log.info("Fetching %s [%s] %s (%d days)...", symbol, asset_type.upper(), timeframe, days)
        if asset_type.lower() == "crypto":
            from agents.data_ingestion.binance_fetcher import fetch_historical
            df = fetch_historical(symbol, timeframe=timeframe, since_days=days)
        else:
            from agents.data_ingestion.nse_fetcher import fetch_historical
            df = fetch_historical(symbol, timeframe=timeframe, since_days=days)

    if df is None or len(df) < 100:
        log.warning("Insufficient candles for %s: %d rows", symbol, len(df) if df is not None else 0)
        return pd.DataFrame()

    # Propagate timeframe via DataFrame attrs so calculate_advanced_features uses exact annualization
    df = df.copy()
    df.attrs["timeframe"] = timeframe
    log.info("Computing features for %d candles (%s %s)...", len(df), symbol, timeframe)
    df = calculate_indicators(df)
    df = classify_trend(df)
    df.attrs["timeframe"] = timeframe
    return df


def _binary_outcome_series(df: pd.DataFrame, round_trip_cost_pct: float = 0.0025, horizon: int = 5) -> pd.Series:
    """Compute forward-return directional binary labels (1 = UP net of costs, 0 = DOWN/FLAT).

    Matches XGBoost, LightGBM, Logistic, MetaStackingLearner, and ProbabilityCalibrator
    directional P(UP) semantics.
    """
    close = df["close"].astype(float)
    fwd = close.shift(-horizon)
    return (fwd > close * (1.0 + round_trip_cost_pct)).fillna(False).astype(int)


def _directional_target(
    df: pd.DataFrame,
    horizon: int = 5,
    cost_pct: float = 0.0025,
) -> tuple[np.ndarray, np.ndarray]:
    """Return valid row positions (excluding warmup + trailing horizon) and full directional labels."""
    n = len(df)
    y = _binary_outcome_series(df, round_trip_cost_pct=cost_pct, horizon=horizon).values
    if n <= horizon + 20:
        return np.empty(0, dtype=int), y
    warmup = min(52, n // 6) if n >= 180 else 0
    end = n - horizon
    if end <= warmup:
        return np.empty(0, dtype=int), y
    return np.arange(warmup, end, dtype=int), y


def _split_symbol_chronological(
    n_valid: int,
    embargo_bars: int = 20,
) -> dict[str, np.ndarray]:
    """Split a single symbol's valid positions into purged chronological partitions.

    Every adjacent slice is separated by `embargo_bars` dropped rows so
    `max(prev) + embargo_bars < min(next)` holds strictly per symbol before pooling.
    """
    empty = np.empty(0, dtype=int)
    if n_valid < 60:
        return {
            "base_train": empty,
            "base_val": empty,
            "meta_oos": empty,
            "calib_oos": empty,
            "test_oos": empty,
        }

    eb = max(0, int(embargo_bars))
    # 5-way split when enough samples exist for all 5 buckets + 4 embargo gaps
    if n_valid >= 140 and (n_valid - 4 * eb) >= 60:
        usable = n_valid - 4 * eb
        n_tr = max(20, int(usable * 0.50))
        n_va = max(10, int(usable * 0.15))
        n_me = max(10, int(usable * 0.15))
        n_ca = max(10, int(usable * 0.10))

        i0 = 0
        i1 = i0 + n_tr + eb
        i2 = i1 + n_va + eb
        i3 = i2 + n_me + eb
        i4 = i3 + n_ca + eb
        if i4 < n_valid:
            return {
                "base_train": np.arange(i0, i0 + n_tr, dtype=int),
                "base_val": np.arange(i1, i1 + n_va, dtype=int),
                "meta_oos": np.arange(i2, i2 + n_me, dtype=int),
                "calib_oos": np.arange(i3, i3 + n_ca, dtype=int),
                "test_oos": np.arange(i4, n_valid, dtype=int),
            }

    # 4-way fallback for smaller test datasets (leaves test_oos empty)
    usable = n_valid - 3 * eb
    if usable < 40:
        return {
            "base_train": empty,
            "base_val": empty,
            "meta_oos": empty,
            "calib_oos": empty,
            "test_oos": empty,
        }
    n_tr = max(15, int(usable * 0.55))
    n_va = max(8, int(usable * 0.15))
    n_me = max(8, int(usable * 0.15))
    i0 = 0
    i1 = i0 + n_tr + eb
    i2 = i1 + n_va + eb
    i3 = i2 + n_me + eb
    if i3 >= n_valid:
        return {
            "base_train": empty,
            "base_val": empty,
            "meta_oos": empty,
            "calib_oos": empty,
            "test_oos": empty,
        }
    return {
        "base_train": np.arange(i0, i0 + n_tr, dtype=int),
        "base_val": np.arange(i1, i1 + n_va, dtype=int),
        "meta_oos": np.arange(i2, i2 + n_me, dtype=int),
        "calib_oos": np.arange(i3, n_valid, dtype=int),
        "test_oos": empty,
    }


def _compute_symbol_splits(
    prepared_dfs: List[pd.DataFrame],
    horizon: int,
    embargo_bars: int,
    cost_pct: float,
) -> list[dict[str, Any]]:
    """Compute absolute purged row-index partitions per symbol."""
    splits: list[dict[str, Any]] = []
    for df in prepared_dfs:
        if df is None or df.empty:
            continue
        valid_pos, y_all = _directional_target(df, horizon=horizon, cost_pct=cost_pct)
        rel = _split_symbol_chronological(len(valid_pos), embargo_bars=embargo_bars)
        abs_split = {k: valid_pos[idx] if len(idx) > 0 else np.empty(0, dtype=int) for k, idx in rel.items()}
        splits.append({
            "df": df,
            "y_all": y_all,
            "splits": abs_split,
        })
    return splits


def _build_full_series_meta_matrix(
    df: pd.DataFrame,
    xgb_pred: Any,
    lgbm_pred: Any,
    logit_pred: Any,
    stat_series: pd.Series,
    regime_df: pd.DataFrame,
) -> pd.DataFrame:
    """Construct causal per-bar META_FEATURE_NAMES matrix over a full symbol DataFrame."""
    from agents.ai_engine.meta_learner import build_meta_feature_vector, META_FEATURE_NAMES

    n = len(df)
    xgb_p = xgb_pred.predict_batch(df).values / 100.0 if getattr(xgb_pred, "is_fitted", False) else np.full(n, 0.5)
    lgb_p = lgbm_pred.predict_batch(df).values / 100.0 if getattr(lgbm_pred, "is_fitted", False) else np.full(n, 0.5)
    log_p = logit_pred.predict_batch(df).values / 100.0 if getattr(logit_pred, "is_fitted", False) else np.full(n, 0.5)
    sta_p = (stat_series.values / 100.0) if len(stat_series) == n else np.full(n, 0.5)

    adx_col = f"ADX_{getattr(settings, 'ADX_PERIOD', 14)}"
    atr_col = f"ATR_{getattr(settings, 'ATR_PERIOD', 14)}"
    rows = []
    for i in range(n):
        row = df.iloc[i]
        reg_row = regime_df.iloc[i]
        raw_close = float(row.get("close", 1.0) or 1.0)
        close_val = raw_close if np.isfinite(raw_close) and raw_close > 0 else 1.0
        adx_val = float(row.get(adx_col, 20.0) or 20.0)
        atr_val = float(row.get(atr_col, 0.0) or 0.0)
        if not np.isfinite(adx_val):
            adx_val = 20.0
        if not np.isfinite(atr_val):
            atr_val = 0.0
        rows.append(
            build_meta_feature_vector(
                xgb_prob=float(xgb_p[i]),
                lgbm_prob=float(lgb_p[i]),
                lstm_prob=0.5,
                logit_prob=float(log_p[i]),
                stat_score=float(sta_p[i]),
                trend_score=float(reg_row.get("trend_score", 0.0)),
                volatility_score=float(reg_row.get("volatility_score", 0.5)),
                adx=adx_val,
                atr_pct=atr_val / max(close_val, 1e-8),
            ).iloc[0]
        )
    return pd.DataFrame(rows, index=df.index, columns=META_FEATURE_NAMES)


def train_pooled_models(
    prepared_dfs: List[pd.DataFrame],
    *,
    horizon: int = 5,
    embargo_bars: int = 20,
    round_trip_cost_pct: float = 0.0025,
    use_optuna: bool = False,
    n_trials: int = 15,
    save: bool = True,
    models_dir: Path | None = None,
) -> Dict[str, Any]:
    """
    Train single pooled XGBoost and LightGBM models across all prepared symbols.

    Each symbol's features are extracted on its full chronological series and
    purged/embargoed per symbol BEFORE pooling into cross-sectional train/val arrays.
    When `models_dir` is provided, artifacts are saved strictly inside `models_dir`
    without touching global `models/` or module-level predictor singletons.
    """
    import agents.ai_engine.xgboost_model as xm
    import agents.ai_engine.lightgbm_model as lm

    if not prepared_dfs:
        return {"error": "No prepared dataframes"}

    sym_splits = _compute_symbol_splits(
        prepared_dfs,
        horizon=horizon,
        embargo_bars=embargo_bars,
        cost_pct=round_trip_cost_pct,
    )

    use_lstm = os.environ.get("ENABLE_PYTORCH_MODELS", "false").strip().lower() in (
        "1", "true", "yes", "on"
    )
    active_feature_cols = xm.FEATURE_COLS_XGB if use_lstm else xm.FEATURE_COLS_XGB_TABULAR
    X_tr_list, y_tr_list, X_va_list, y_va_list = [], [], [], []
    for item in sym_splits:
        sp = item["splits"]
        tr_idx = sp["base_train"]
        va_idx = sp["base_val"]
        if len(tr_idx) == 0 or len(va_idx) == 0:
            continue
        feat_all = xm.extract_features(item["df"], include_lstm=use_lstm).values.astype(np.float64)
        y_all = item["y_all"]
        X_tr_list.append(feat_all[tr_idx])
        y_tr_list.append(y_all[tr_idx])
        X_va_list.append(feat_all[va_idx])
        y_va_list.append(y_all[va_idx])

    if not X_tr_list:
        return {"error": "Insufficient per-symbol split samples for pooled base training"}

    X_tr = np.vstack(X_tr_list)
    y_tr = np.concatenate(y_tr_list)
    X_va = np.vstack(X_va_list)
    y_va = np.concatenate(y_va_list)

    isolated = models_dir is not None
    if not isolated:
        xm._predictor = None
        lm._predictor = None

    xgb_pred = (
        xm.XGBoostPredictor(model_path=str(models_dir / "xgb_model.pkl"))
        if isolated
        else xm.XGBoostPredictor()
    )
    xgb_pred.model = None
    xgb_pred.is_fitted = False
    t0 = time.time()
    xgb_metrics = xgb_pred.fit_from_arrays(
        X_tr,
        y_tr,
        X_va,
        y_va,
        use_optuna=use_optuna,
        n_optuna_trials=n_trials,
        target_mode=xm.TARGET_MODE_DIRECTION,
        save=save,
        n_total=len(X_tr) + len(X_va),
        feature_cols=active_feature_cols,
    )
    xgb_metrics["time_sec"] = round(time.time() - t0, 1)
    if not isolated:
        xm._predictor = xgb_pred

    lgbm_pred = (
        lm.LightGBMPredictor(model_path=str(models_dir / "lgbm_model.pkl"))
        if isolated
        else lm.LightGBMPredictor()
    )
    lgbm_pred.model = None
    lgbm_pred.is_fitted = False
    t0 = time.time()
    lgbm_metrics = lgbm_pred.fit_from_arrays(
        X_tr,
        y_tr,
        X_va,
        y_va,
        use_optuna=use_optuna,
        n_optuna_trials=n_trials,
        target_mode=lm.TARGET_MODE_DIRECTION,
        save=save,
        n_total=len(X_tr) + len(X_va),
        feature_cols=active_feature_cols,
    )
    lgbm_metrics["time_sec"] = round(time.time() - t0, 1)
    if not isolated:
        lm._predictor = lgbm_pred

    return {
        "xgboost": xgb_metrics,
        "lightgbm": lgbm_metrics,
        "symbols_pooled": len(X_tr_list),
        "n_train": int(len(X_tr)),
        "n_val": int(len(X_va)),
        "per_symbol_splits": sym_splits,
        "xgb_predictor": xgb_pred,
        "lgbm_predictor": lgbm_pred,
    }


def train_stacking_and_calibrator(
    prepared_dfs: List[pd.DataFrame],
    embargo_bars: int = 20,
    round_trip_cost_pct: float = 0.0025,
    *,
    horizon: int = 5,
    pre_split_slices: list[dict[str, Any]] | None = None,
    xgb_pred: Any = None,
    lgbm_pred: Any = None,
    save: bool = True,
    models_dir: Path | None = None,
) -> Dict[str, Any]:
    """Fit logistic anchor, causal OOS meta-learner, Platt calibrator, and untouched OOS eval.

    When `models_dir` is provided, logistic/scaler/meta/calibrator artifacts are saved
    strictly inside `models_dir` and never loaded from or written to global `models/`.
    """
    if not prepared_dfs:
        return {"skipped": "no prepared dataframes"}

    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod
    from agents.ai_engine.xgboost_model import get_xgb_predictor
    from agents.ai_engine.lightgbm_model import get_lgbm_predictor
    from agents.ai_engine.fallback_predictor import predict_batch as fallback_predict_batch
    from agents.feature_engine.regime_classifier import detect_two_axis_regime_series

    isolated = models_dir is not None
    if isolated:
        models_dir.mkdir(parents=True, exist_ok=True)

    sym_splits = pre_split_slices or _compute_symbol_splits(
        prepared_dfs,
        horizon=horizon,
        embargo_bars=embargo_bars,
        cost_pct=round_trip_cost_pct,
    )
    if not sym_splits:
        return {"skipped": "no valid symbol splits"}

    train_logit_feats, train_logit_ys = [], []
    for item in sym_splits:
        tr_idx = item["splits"]["base_train"]
        if len(tr_idx) >= 15:
            y_tr = item["y_all"][tr_idx]
            # Extract rolling/pct_change features per symbol BEFORE pooling so boundaries never smear.
            sym_feats = log_mod.extract_logistic_features(item["df"]).iloc[tr_idx].copy()
            train_logit_feats.append(sym_feats)
            train_logit_ys.append(y_tr)

    if not train_logit_feats:
        return {"skipped": "insufficient multi-class training slices"}

    y_logit_cat = np.concatenate(train_logit_ys)
    if len(np.unique(y_logit_cat)) < 2:
        return {"skipped": "single class in logistic training slice"}

    logit_pred = (
        log_mod.LogisticBaselinePredictor(
            model_path=str(models_dir / "logistic_model.pkl"),
            scaler_path=str(models_dir / "logistic_scaler.pkl"),
        )
        if isolated
        else log_mod.LogisticBaselinePredictor()
    )
    # Never carry stale weights from a prior artifact into a fresh training run.
    logit_pred._model = None
    logit_pred._scaler = None
    logit_pred._is_fitted = False
    X_logit_cat = pd.concat(train_logit_feats, ignore_index=True)
    if hasattr(logit_pred, "fit_from_features"):
        logit_pred.fit_from_features(X_logit_cat, y_logit_cat, save=save)
    else:
        logit_pred.fit(pd.concat([item["df"].iloc[item["splits"]["base_train"]] for item in sym_splits if len(item["splits"]["base_train"]) >= 15], ignore_index=True), y_logit_cat, save=save)

    if xgb_pred is None:
        xgb_pred = get_xgb_predictor()
    if lgbm_pred is None:
        lgbm_pred = get_lgbm_predictor()

    meta_Xs, meta_ys = [], []
    calib_Xs, calib_ys = [], []
    test_Xs, test_ys = [], []

    for item in sym_splits:
        df_sym = item["df"]
        y_all = item["y_all"]
        sp = item["splits"]

        # Compute full-series base predictions & causal per-bar regime BEFORE slicing OOS
        try:
            stat_s = fallback_predict_batch(df_sym)
        except Exception:
            stat_s = pd.Series(50.0, index=df_sym.index)

        try:
            reg_df = detect_two_axis_regime_series(df_sym, lookback=50)
        except Exception:
            reg_df = pd.DataFrame(
                {"trend_score": np.zeros(len(df_sym)), "volatility_score": np.full(len(df_sym), 0.5)},
                index=df_sym.index,
            )

        meta_full = _build_full_series_meta_matrix(df_sym, xgb_pred, lgbm_pred, logit_pred, stat_s, reg_df)

        for key, bucket_X, bucket_y in (
            ("meta_oos", meta_Xs, meta_ys),
            ("calib_oos", calib_Xs, calib_ys),
            ("test_oos", test_Xs, test_ys),
        ):
            idx = sp[key]
            if len(idx) > 0:
                bucket_X.append(meta_full.iloc[idx].reset_index(drop=True))
                bucket_y.append(y_all[idx])

    out: Dict[str, Any] = {
        "logistic_fitted": bool(logit_pred.is_fitted),
        "meta_learner_fitted": False,
        "calibrator_fitted": False,
    }
    if not meta_Xs or not calib_Xs:
        return out

    X_meta_all = pd.concat(meta_Xs, ignore_index=True)
    y_meta_all = np.concatenate(meta_ys)
    X_calib_all = pd.concat(calib_Xs, ignore_index=True)
    y_calib_all = np.concatenate(calib_ys)

    meta_cols = meta_mod.META_FEATURE_NAMES
    if len(X_meta_all) >= 20 and len(np.unique(y_meta_all)) >= 2:
        meta = (
            meta_mod.MetaStackingLearner(model_path=str(models_dir / "meta_learner.pkl"))
            if isolated
            else meta_mod.MetaStackingLearner()
        )
        meta._model = None
        meta._is_fitted = False
        meta.fit(X_meta_all[meta_cols], y_meta_all, save=save)
        meta_deg = bool(getattr(meta, "is_degenerate", lambda: False)())
        out["meta_learner_fitted"] = bool(meta.is_fitted)
        out["meta_degenerate"] = meta_deg

        if meta.is_fitted and meta._model is not None and len(X_calib_all) >= 20 and len(np.unique(y_calib_all)) >= 2:
            calib_path = (models_dir / "calibrator.pkl") if isolated else None
            calib = (
                cal_mod.ProbabilityCalibrator(model_path=str(calib_path))
                if isolated and calib_path is not None
                else cal_mod.ProbabilityCalibrator()
            )
            calib._calibrator = None
            calib._is_fitted = False
            calib.fit_calibration(meta._model, X_calib_all[meta_cols], y_calib_all, save=save)
            cal_deg = bool(getattr(calib, "is_degenerate", lambda: False)())
            target_calib_path = Path(calib.model_path) if getattr(calib, "model_path", None) else calib_path
            if save and cal_deg and target_calib_path is not None and target_calib_path.exists():
                target_calib_path.unlink(missing_ok=True)
            out["calibrator_fitted"] = bool(calib.is_fitted)
            out["calibrator_degenerate"] = cal_deg
            out["calibrator_output_mode"] = (
                "CONSTANT_0.50_DEGENERATE_GUARD" if cal_deg else "PLATT_CALIBRATED"
            )
            platt_params = []
            for _cc in getattr(getattr(calib, "_calibrator", None), "calibrated_classifiers_", []) or []:
                for _cal in getattr(_cc, "calibrators", None) or []:
                    if hasattr(_cal, "a_"):
                        platt_params.append({
                            "a_": round(float(_cal.a_), 6),
                            "b_": round(float(getattr(_cal, "b_", 0.0)), 6),
                        })
            if platt_params:
                out["platt_params"] = platt_params

            if calib.is_fitted:
                if test_Xs:
                    X_eval = pd.concat(test_Xs, ignore_index=True)[meta_cols]
                    y_eval = np.concatenate(test_ys)
                    eval_split = "test_oos"
                else:
                    X_eval = X_calib_all[meta_cols]
                    y_eval = y_calib_all
                    eval_split = "calib_oos_fallback"

                eval_metrics = calib.evaluate_quality(X_eval, y_eval)
                eval_probs = calib.calibrate(X_eval)
                oos_acc = round(float(((eval_probs >= 0.5).astype(int) == y_eval).mean()), 4)
                out.update(eval_metrics)
                out["oos_accuracy"] = oos_acc
                out["oos_sample_count"] = int(len(y_eval))
                out["eval_split"] = eval_split

                # Per-component untouched OOS diagnostics (read-only; never alters promotion gates)
                try:
                    from sklearn.metrics import brier_score_loss, log_loss as sk_log_loss, roc_auc_score

                    base_rate = float(np.mean(y_eval))
                    base_brier = float(base_rate * (1.0 - base_rate))
                    cal_brier = float(brier_score_loss(y_eval, eval_probs))
                    out["oos_base_rate"] = round(base_rate, 4)
                    out["brier_skill_score"] = round(1.0 - (cal_brier / base_brier), 4) if base_brier > 1e-6 else None

                    comp_stats: dict[str, dict[str, float | None]] = {}
                    for col in ("xgb_prob", "lgbm_prob", "logit_prob", "stat_score"):
                        p = np.clip(X_eval[col].values.astype(np.float64), 1e-7, 1.0 - 1e-7)
                        auc = float(roc_auc_score(y_eval, p)) if len(np.unique(y_eval)) >= 2 else None
                        comp_stats[col] = {
                            "acc": round(float(((p >= 0.5).astype(int) == y_eval).mean()), 4),
                            "auc": round(auc, 4) if auc is not None else None,
                            "brier": round(float(brier_score_loss(y_eval, p)), 4),
                            "log_loss": round(float(sk_log_loss(y_eval, p, labels=[0, 1])), 4),
                        }
                    raw_meta_p = np.clip(meta._model.predict_proba(X_eval)[:, 1], 1e-7, 1.0 - 1e-7)
                    meta_auc = float(roc_auc_score(y_eval, raw_meta_p)) if len(np.unique(y_eval)) >= 2 else None
                    raw_meta_brier = float(brier_score_loss(y_eval, raw_meta_p))
                    raw_meta_ll = float(sk_log_loss(y_eval, raw_meta_p, labels=[0, 1]))
                    out["raw_meta_auc"] = round(meta_auc, 4) if meta_auc is not None else None
                    out["raw_meta_brier"] = round(raw_meta_brier, 4)
                    out["raw_meta_log_loss"] = round(raw_meta_ll, 4)
                    out["raw_meta_bss"] = round(1.0 - (raw_meta_brier / base_brier), 4) if base_brier > 1e-6 else None
                    if getattr(calib, "_calibrator", None) is not None:
                        unfilt_p = np.clip(calib._calibrator.predict_proba(X_eval)[:, 1], 1e-7, 1.0 - 1e-7)
                        unfilt_br = float(brier_score_loss(y_eval, unfilt_p))
                        out["platt_unfiltered_brier"] = round(unfilt_br, 4)
                        out["platt_unfiltered_log_loss"] = round(float(sk_log_loss(y_eval, unfilt_p, labels=[0, 1])), 4)
                        out["platt_unfiltered_bss"] = round(1.0 - (unfilt_br / base_brier), 4) if base_brier > 1e-6 else None
                    comp_stats["meta_raw"] = {
                        "acc": round(float(((raw_meta_p >= 0.5).astype(int) == y_eval).mean()), 4),
                        "auc": round(meta_auc, 4) if meta_auc is not None else None,
                        "brier": round(raw_meta_brier, 4),
                        "log_loss": round(raw_meta_ll, 4),
                    }
                    out["oos_components"] = comp_stats
                except Exception as diag_exc:
                    log.debug("OOS component diagnostics failed: %s", diag_exc)

    return out


def _publish_bundle_with_gate_handling(
    models_dir: Path,
    *,
    metrics: dict[str, Any],
    source: str,
    bundle_key: str,
) -> tuple[str, dict[str, Any]]:
    """Publish bundle unless blocked solely by the minimum validation accuracy gate.

    Structural/integrity/size validation failures still raise loudly (exit 1).
    Only an accuracy-gate rejection (`below gate`) returns ("rejected_by_gate", payload)
    so scheduled workflows record an honest warning without masking real crashes.
    """
    from api.model_sync import publish_models_dir

    try:
        publish_res = publish_models_dir(
            models_dir,
            metrics=metrics,
            source=source,
            bundle_key=bundle_key,
        )
        log.info("Successfully published bundle to Supabase: %s", json.dumps(publish_res, indent=2))
        return "completed", publish_res
    except ValueError as exc:
        err_msg = str(exc)
        if not err_msg.startswith("Model bundle failed validation:"):
            raise
        reason = err_msg.split(":", 1)[1].strip()
        if "below gate" not in reason:
            raise
        log.warning("Bundle NOT published (quality gate rejected): %s", reason)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning title=Model Bundle Rejected by Quality Gate::{reason}")
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if step_summary:
            try:
                with open(step_summary, "a", encoding="utf-8") as sf:
                    sf.write(
                        f"### Model Bundle Rejected by Quality Gate\n\n"
                        f"- **Asset:** `{metrics.get('asset_type', 'unknown')}`\n"
                        f"- **Reason:** `{reason}`\n"
                        f"- **Published to Supabase:** `false` (existing bundle kept untouched)\n\n"
                    )
            except OSError as io_exc:
                log.debug("Could not write GITHUB_STEP_SUMMARY: %s", io_exc)
        return "rejected_by_gate", {
            "ok": False,
            "rejected_by_gate": True,
            "bundle_key": bundle_key,
            "reason": reason,
            "source": source,
            "metrics": metrics,
        }


def _check_bundle_size_limits(models_dir: Path) -> dict[str, Any]:
    """Verify models/* artifacts honor <8MB/file and <12MB total limits."""
    from api.model_sync import ALLOWED_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES

    file_sizes: dict[str, int] = {}
    oversized: list[str] = []
    total = 0
    for name in sorted(ALLOWED_FILES):
        p = models_dir / name
        if p.is_file():
            sz = p.stat().st_size
            file_sizes[name] = sz
            total += sz
            if sz > MAX_FILE_BYTES:
                oversized.append(f"{name}={sz}")
    return {
        "file_sizes": file_sizes,
        "total_bytes": total,
        "within_limits": (not oversized) and total <= MAX_TOTAL_BYTES,
        "oversized": oversized,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_total_bytes": MAX_TOTAL_BYTES,
    }


def main():
    parser = argparse.ArgumentParser(description="TradeAI PRO — Train & Publish ML Models")
    parser.add_argument("--asset-type", choices=["nse", "crypto"], default="nse", help="Asset class (default: nse)")
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated symbols")
    parser.add_argument("--timeframe", type=str, default="1d", help="Candle timeframe (default: 1d for NSE EOD)")
    parser.add_argument("--days", type=int, default=1825, help="Lookback days (default: 1825 for 5 years)")
    parser.add_argument("--horizon-bars", type=int, default=5, help="Directional forward bars horizon (default: 5)")
    parser.add_argument("--embargo-bars", type=int, default=20, help="Purged embargo gap candles (default: 20)")
    parser.add_argument("--cost-pct", type=float, default=0.0025, help="Round trip fee drag hurdle (default: 0.0025 for 25 bps Indian delivery friction)")
    parser.add_argument("--out-dir", type=str, default="", help="Output directory (defaults to models/crypto for crypto, models for nse)")
    parser.add_argument("--quick", action="store_true", default=True, help="Skip heavy Optuna trials (default: True)")
    parser.add_argument("--optuna", dest="quick", action="store_false", help="Enable Optuna hyperparameter search")
    parser.add_argument("--trials", type=int, default=15, help="Optuna trials if enabled (default: 15)")
    parser.add_argument("--publish", action="store_true", help="Publish bundle to Supabase runtime_state")
    parser.add_argument("--source", type=str, default="pipeline", help="Source tag for bundle metadata")
    parser.add_argument(
        "--target-mode",
        choices=["direction_up", "barrier_tp_before_sl"],
        default="direction_up",
        help="Training target mode (default: direction_up)",
    )

    args = parser.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        symbols = DEFAULT_NSE_SYMBOLS if args.asset_type == "nse" else DEFAULT_CRYPTO_SYMBOLS

    log.info("Starting pooled model training pipeline | Asset: %s | Symbols: %s | TF: %s | Quick: %s",
             args.asset_type, symbols, args.timeframe, args.quick)

    prepared_dfs: List[pd.DataFrame] = []
    loaded_symbols: List[str] = []
    for sym in symbols:
        df_sym = fetch_and_prepare(
            symbol=sym,
            asset_type=args.asset_type,
            timeframe=args.timeframe,
            days=args.days,
        )
        if isinstance(df_sym, pd.DataFrame) and not df_sym.empty:
            prepared_dfs.append(df_sym)
            loaded_symbols.append(sym)

    if not prepared_dfs:
        summary = {"status": "failed", "error": "No symbol datasets fetched", "asset_type": args.asset_type}
        log.error("Training aborted: no symbol data fetched")
        print(json.dumps(summary))
        sys.exit(1)

    models_dir = Path(args.out_dir) if args.out_dir else (_REPO_ROOT / "models" / "crypto" if args.asset_type == "crypto" else _REPO_ROOT / "models")
    models_dir.mkdir(parents=True, exist_ok=True)
    if args.target_mode == "barrier_tp_before_sl":
        from agents.ai_engine.outcome_predictor import build_orthogonal_feature_frame, train_calibrated_barrier_model
        from agents.feature_engine.label_generator import label_1r2r_outcome
        log.info("Running outcome-based TP-before-SL barrier training across %d symbols...", len(prepared_dfs))
        x_parts, y_parts = [], []
        for sym_df in prepared_dfs:
            try:
                xf = build_orthogonal_feature_frame(sym_df)
                yf = label_1r2r_outcome(sym_df, forward_bars=args.horizon_bars, rr_target=1.5)
                x_parts.append(xf)
                y_parts.append(yf)
            except Exception as exc:
                log.warning("Barrier feature build skipped for symbol: %s", exc)
        if not x_parts:
            raise RuntimeError("No valid barrier feature frames built.")
        X_all = pd.concat(x_parts, axis=0).reset_index(drop=True)
        y_all = pd.concat(y_parts, axis=0).reset_index(drop=True)
        b_res = train_calibrated_barrier_model(X_all, y_all, embargo_bars=args.embargo_bars)
        b_meta = {
            "target_mode": "barrier_tp_before_sl",
            "asset_type": args.asset_type,
            "symbols": loaded_symbols,
            "timeframe": args.timeframe,
            "horizon_bars": args.horizon_bars,
            "embargo_bars": args.embargo_bars,
            "status": b_res.get("status"),
            "approved": bool(b_res.get("approved")),
            "samples": b_res.get("samples"),
            "metrics": b_res.get("metrics") or {},
            "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        (models_dir / "barrier_model_meta.json").write_text(json.dumps(b_meta, indent=2), encoding="utf-8")
        print(json.dumps(b_meta))
        return
    isolated_save = models_dir.resolve() != (_REPO_ROOT / "models").resolve()

    target_models_dir = models_dir if isolated_save else None
    pooled_res = train_pooled_models(
        prepared_dfs,
        horizon=args.horizon_bars,
        embargo_bars=args.embargo_bars,
        round_trip_cost_pct=args.cost_pct,
        use_optuna=not args.quick,
        n_trials=args.trials,
        save=True,
        models_dir=target_models_dir,
    )
    if "error" in pooled_res:
        summary = {"status": "failed", "error": pooled_res["error"], "asset_type": args.asset_type}
        log.error("Pooled base training failed: %s", pooled_res["error"])
        print(json.dumps(summary))
        sys.exit(1)

    calibration_summary = {}
    try:
        calibration_summary = train_stacking_and_calibrator(
            prepared_dfs,
            embargo_bars=args.embargo_bars,
            round_trip_cost_pct=args.cost_pct,
            horizon=args.horizon_bars,
            pre_split_slices=pooled_res.get("per_symbol_splits"),
            xgb_pred=pooled_res.get("xgb_predictor"),
            lgbm_pred=pooled_res.get("lgbm_predictor"),
            save=True,
            models_dir=target_models_dir,
        )
    except Exception as exc:
        log.warning("Meta-learner & calibrator fit failed: %s", exc)
        calibration_summary = {"error": str(exc)}

    # Honest accuracy reporting (no synthetic 55.0 fallback):
    # `val_accuracy` tracks pooled base validation accuracy (for bundle publish gate);
    # `oos_accuracy`, `brier_score`, `ece` strictly reflect untouched `test_oos`.
    xgb_acc = pooled_res.get("xgboost", {}).get("val_accuracy")
    lgbm_acc = pooled_res.get("lightgbm", {}).get("val_accuracy")
    base_accs = [float(a) / 100.0 if float(a) > 1.0 else float(a) for a in (xgb_acc, lgbm_acc) if isinstance(a, (int, float))]
    oos_acc = calibration_summary.get("oos_accuracy")
    if base_accs:
        fractional_acc = round(sum(base_accs) / len(base_accs), 4)
    elif isinstance(oos_acc, (int, float)):
        fractional_acc = round(float(oos_acc), 4)
    else:
        fractional_acc = None

    from agents.ai_engine.xgboost_model import FEATURE_SET_VERSION, TARGET_MODE_DIRECTION

    trained_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    models_dir.mkdir(parents=True, exist_ok=True)
    meta_payload = {
        "feature_set_version": FEATURE_SET_VERSION,
        "target_mode": TARGET_MODE_DIRECTION,
        "asset_type": args.asset_type,
        "symbols": loaded_symbols,
        "timeframe": args.timeframe,
        "horizon_bars": args.horizon_bars,
        "embargo_bars": args.embargo_bars,
        "cost_pct": args.cost_pct,
        "n_train": pooled_res.get("n_train"),
        "n_val": pooled_res.get("n_val"),
        "xgboost_val_accuracy": xgb_acc,
        "lightgbm_val_accuracy": lgbm_acc,
        "val_accuracy": fractional_acc,
        "oos_accuracy": oos_acc,
        "oos_sample_count": calibration_summary.get("oos_sample_count"),
        "eval_split": calibration_summary.get("eval_split"),
        "brier_score": calibration_summary.get("brier_score"),
        "brier_skill_score": calibration_summary.get("brier_skill_score"),
        "oos_base_rate": calibration_summary.get("oos_base_rate"),
        "log_loss": calibration_summary.get("log_loss"),
        "expected_calibration_error": calibration_summary.get("expected_calibration_error"),
        "meta_degenerate": calibration_summary.get("meta_degenerate"),
        "calibrator_degenerate": calibration_summary.get("calibrator_degenerate"),
        "oos_components": calibration_summary.get("oos_components"),
        "trained_at": trained_at,
    }
    (models_dir / "model_meta.json").write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")

    size_check = _check_bundle_size_limits(models_dir)
    if not size_check["within_limits"]:
        raise RuntimeError(f"Bundle size limits exceeded: {size_check}")

    summary = {
        "status": "completed",
        "asset_type": args.asset_type,
        "symbols_trained": len(loaded_symbols),
        "symbols": loaded_symbols,
        "feature_set_version": FEATURE_SET_VERSION,
        "val_accuracy": fractional_acc,
        "xgboost": {k: v for k, v in pooled_res["xgboost"].items() if k != "feature_importance"},
        "lightgbm": {k: v for k, v in pooled_res["lightgbm"].items() if k != "feature_importance"},
        "calibration": calibration_summary,
        "bundle_bytes": size_check["total_bytes"],
        "trained_at": trained_at,
    }
    log.info("Training complete: %s", json.dumps(summary, indent=2))

    if args.publish:
        if fractional_acc is None:
            raise RuntimeError("Cannot publish bundle without valid OOS/validation accuracy")
        try:
            from agents.ai_engine.backtest_validator import precompute_validation_summaries
            val_pre = precompute_validation_summaries(symbols=["NIFTY 50"] + list(loaded_symbols)[:10])
            log.info("Precomputed walk-forward validation summaries: %s", val_pre)
            summary["validation_precompute"] = val_pre
        except Exception as val_exc:
            log.warning("Validation summary precompute skipped: %s", val_exc)
        log.info("Publishing trained models to database (source=%s)...", args.source)
        from api.model_sync import BUNDLE_KEY, CRYPTO_BUNDLE_KEY
        target_key = CRYPTO_BUNDLE_KEY if args.asset_type == "crypto" else BUNDLE_KEY
        pub_status, publish_res = _publish_bundle_with_gate_handling(
            models_dir,
            metrics={"val_accuracy": fractional_acc, "symbols": loaded_symbols, "asset_type": args.asset_type},
            source=args.source,
            bundle_key=target_key,
        )
        summary["status"] = pub_status
        summary["publish"] = publish_res

    print(json.dumps(summary))


if __name__ == "__main__":
    main()
