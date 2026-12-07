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
        close_val = max(float(row.get("close", 1.0) or 1.0), 1.0)
        adx_val = float(row.get(adx_col, 20.0) or 20.0)
        atr_val = float(row.get(atr_col, 1.0) or 1.0)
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
                atr_pct=atr_val / close_val,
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
) -> Dict[str, Any]:
    """
    Train single pooled XGBoost and LightGBM models across all prepared symbols.

    Each symbol's features are extracted on its full chronological series and
    purged/embargoed per symbol BEFORE pooling into cross-sectional train/val arrays.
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

    X_tr_list, y_tr_list, X_va_list, y_va_list = [], [], [], []
    for item in sym_splits:
        sp = item["splits"]
        tr_idx = sp["base_train"]
        va_idx = sp["base_val"]
        if len(tr_idx) == 0 or len(va_idx) == 0:
            continue
        feat_all = xm.extract_features(item["df"]).values.astype(np.float64)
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

    xm._predictor = None
    lm._predictor = None

    xgb_pred = xm.XGBoostPredictor()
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
    )
    xgb_metrics["time_sec"] = round(time.time() - t0, 1)
    xm._predictor = xgb_pred

    lgbm_pred = lm.LightGBMPredictor()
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
    )
    lgbm_metrics["time_sec"] = round(time.time() - t0, 1)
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
) -> Dict[str, Any]:
    """Fit logistic anchor, causal OOS meta-learner, Platt calibrator, and untouched OOS eval."""
    if not prepared_dfs:
        return {"skipped": "no prepared dataframes"}

    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod
    from agents.ai_engine.xgboost_model import get_xgb_predictor
    from agents.ai_engine.lightgbm_model import get_lgbm_predictor
    from agents.ai_engine.fallback_predictor import predict_batch as fallback_predict_batch
    from agents.feature_engine.regime_classifier import detect_two_axis_regime_series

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

    logit_pred = log_mod.LogisticBaselinePredictor()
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
        meta = meta_mod.MetaStackingLearner()
        meta.fit(X_meta_all[meta_cols], y_meta_all, save=save)
        meta_deg = bool(getattr(meta, "is_degenerate", lambda: False)())
        out["meta_learner_fitted"] = bool(meta.is_fitted)
        out["meta_degenerate"] = meta_deg

        if meta.is_fitted and meta._model is not None and len(X_calib_all) >= 20 and len(np.unique(y_calib_all)) >= 2:
            calib = cal_mod.ProbabilityCalibrator()
            calib.fit_calibration(meta._model, X_calib_all[meta_cols], y_calib_all, save=save)
            cal_deg = bool(getattr(calib, "is_degenerate", lambda: False)())
            out["calibrator_fitted"] = bool(calib.is_fitted)
            out["calibrator_degenerate"] = cal_deg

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

    return out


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
    parser.add_argument("--quick", action="store_true", default=True, help="Skip heavy Optuna trials (default: True)")
    parser.add_argument("--optuna", dest="quick", action="store_false", help="Enable Optuna hyperparameter search")
    parser.add_argument("--trials", type=int, default=15, help="Optuna trials if enabled (default: 15)")
    parser.add_argument("--publish", action="store_true", help="Publish bundle to Supabase runtime_state")
    parser.add_argument("--source", type=str, default="pipeline", help="Source tag for bundle metadata")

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

    pooled_res = train_pooled_models(
        prepared_dfs,
        horizon=args.horizon_bars,
        embargo_bars=args.embargo_bars,
        round_trip_cost_pct=args.cost_pct,
        use_optuna=not args.quick,
        n_trials=args.trials,
        save=True,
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
    models_dir = _REPO_ROOT / "models"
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
        "log_loss": calibration_summary.get("log_loss"),
        "expected_calibration_error": calibration_summary.get("expected_calibration_error"),
        "meta_degenerate": calibration_summary.get("meta_degenerate"),
        "calibrator_degenerate": calibration_summary.get("calibrator_degenerate"),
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
        from api.model_sync import publish_models_dir
        publish_res = publish_models_dir(
            models_dir,
            metrics={"val_accuracy": fractional_acc, "symbols": loaded_symbols, "asset_type": args.asset_type},
            source=args.source,
        )
        log.info("Successfully published bundle to Supabase: %s", json.dumps(publish_res, indent=2))
        summary["publish"] = publish_res

    print(json.dumps(summary))


if __name__ == "__main__":
    main()
