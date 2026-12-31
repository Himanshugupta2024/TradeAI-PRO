"""
XGBoost Tabular Predictor for Crypto/Stock Trading.

Unlike LSTM (which needs sequences), XGBoost works on individual rows
using 45 hand-crafted tabular features (plus optional LSTM embeddings).
It learns non-linear feature interactions that rule-based systems miss.

Falls back to sklearn GradientBoostingClassifier if xgboost is not installed.
Uses Optuna for hyperparameter tuning when available.

Training target: directional P(UP) (1=UP / 0=DOWN|FLAT) by default so
predict_row, predict_batch, MetaStackingLearner, and ProbabilityCalibrator
all share aligned directional probability semantics.
1R:2R trade-quality labeling remains separated in prepare_trade_quality_data.
"""

from __future__ import annotations

import os
import pickle
import logging
from typing import Any

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

FEATURE_SET_VERSION = "scale_free_v2"
TARGET_MODE_DIRECTION = "direction_up"
TARGET_MODE_1R2R = "outcome_1r2r"
_INFER_CONTEXT_BARS = 500

try:
    import xgboost as _xgb_lib
    XGB_AVAILABLE = True
except ImportError:
    _xgb_lib = None
    XGB_AVAILABLE = False

try:
    from sklearn.ensemble import GradientBoostingClassifier as _GBC
    from sklearn.model_selection import TimeSeriesSplit
    from sklearn.calibration import CalibratedClassifierCV
    SKLEARN_AVAILABLE = True
except ImportError:
    _GBC = None
    SKLEARN_AVAILABLE = False

try:
    import optuna
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    OPTUNA_AVAILABLE = True
except ImportError:
    optuna = None
    OPTUNA_AVAILABLE = False

MODEL_AVAILABLE = XGB_AVAILABLE or SKLEARN_AVAILABLE

# ── Feature columns (45 total) ─────────────────────────────────────────────────
# Original 22 features
FEATURE_COLS_XGB_BASE = [
    # Scale-free momentum indicators
    "RSI_14",
    "MACD_pct",
    "MACD_signal_pct",
    "MACD_hist_pct",
    "ADX_14",
    "StochRSI_K",
    "StochRSI_D",
    "MFI_14",
    "OBV_ROC5",
    # Normalized price-relative features
    "ATR_14_pct",       # ATR as % of price
    "BB_pct",           # Price position within Bollinger Bands (0=lower, 1=upper)
    "ema20_pct",        # % distance of close from EMA20
    "ema50_pct",        # % distance of close from EMA50
    "ema200_pct",       # % distance of close from EMA200
    # Price returns (multi-horizon momentum)
    "ret_5",            # 5-bar return %
    "ret_10",           # 10-bar return %
    "ret_20",           # 20-bar return %
    # Volume
    "volume_ratio",     # Current volume / 20-bar average
    # Market context
    "htf_trend_enc",    # Higher timeframe trend: 1=BULL, 0=NEUTRAL, -1=BEAR
    # Candle structure
    "body_ratio",       # Body / full range
    "upper_wick_pct",   # Upper wick / full range
    "lower_wick_pct",   # Lower wick / full range
]

# New 23 advanced features
FEATURE_COLS_XGB_ADVANCED = [
    # Ichimoku Cloud (5)
    "ichimoku_cloud_pos",
    "ichimoku_tk_cross",
    "ichimoku_cloud_thick",
    "ichimoku_vs_kijun",
    "ichimoku_vs_tenkan",
    # Pivot Points (4)
    "pivot_pos",
    "pivot_r1_dist",
    "pivot_s1_dist",
    "pivot_fib_zone",
    # Volatility (4)
    "vol_ratio",
    "vol_zscore",
    "vol_regime",
    "realized_vol_20",
    # Price Action (5)
    "swing_high_dist",
    "swing_low_dist",
    "price_percentile",
    "hh_streak",
    "range_expansion",
    # Heikin-Ashi (3)
    "ha_body_ratio",
    "ha_direction",
    "ha_trend_streak",
    # Time features (2)
    "session",
    "dow_sin",
]

# Combined feature list (45 real tabular indicators; 128 LSTM slots only when explicitly requested)
FEATURE_COLS_XGB_TABULAR = FEATURE_COLS_XGB_BASE + FEATURE_COLS_XGB_ADVANCED
FEATURE_COLS_LSTM_EMBED = [f"lstm_h_{i}" for i in range(128)]
FEATURE_COLS_XGB = FEATURE_COLS_XGB_TABULAR + FEATURE_COLS_LSTM_EMBED


def extract_features(df: pd.DataFrame, *, include_lstm: bool = True) -> pd.DataFrame:
    """
    Extract XGBoost features from an OHLCV + indicators DataFrame.

    All features are normalized or dimensionless — the model generalises
    across different price levels and asset classes.

    Pass `include_lstm=False` when PyTorch is disabled to return strictly the
    45 real tabular indicators without 128 dead all-zero `lstm_h_*` columns.
    Default `include_lstm=True` preserves legacy 173-column contracts.
    """
    target_cols = FEATURE_COLS_XGB if include_lstm else FEATURE_COLS_XGB_TABULAR
    if df is None or df.empty:
        return pd.DataFrame(columns=target_cols, dtype=np.float64)

    feat = pd.DataFrame(index=df.index)
    close = pd.to_numeric(df["close"], errors="coerce")
    safe_close = close.replace(0, np.nan)

    # ── Original 22 features ──────────────────────────────────────────────

    # RSI
    feat["RSI_14"] = df.get("RSI_14", pd.Series(50.0, index=df.index))

    # Scale-free MACD (% of close) with backward-compatible handling
    if "MACD" in df.columns:
        macd_raw = pd.to_numeric(df["MACD"], errors="coerce")
        feat["MACD_pct"] = (macd_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)
    elif "MACD_pct" in df.columns:
        macd_raw = pd.to_numeric(df["MACD_pct"], errors="coerce") * safe_close / 100.0
        feat["MACD_pct"] = pd.to_numeric(df["MACD_pct"], errors="coerce").fillna(0.0).clip(-20.0, 20.0)
    else:
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        macd_raw = ema12 - ema26
        feat["MACD_pct"] = (macd_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)

    if "MACD_signal" in df.columns:
        sig_raw = pd.to_numeric(df["MACD_signal"], errors="coerce")
        feat["MACD_signal_pct"] = (sig_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)
    elif "MACD_signal_pct" in df.columns:
        sig_raw = pd.to_numeric(df["MACD_signal_pct"], errors="coerce") * safe_close / 100.0
        feat["MACD_signal_pct"] = pd.to_numeric(df["MACD_signal_pct"], errors="coerce").fillna(0.0).clip(-20.0, 20.0)
    else:
        sig_raw = macd_raw.ewm(span=9, adjust=False).mean()
        feat["MACD_signal_pct"] = (sig_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)

    if "MACD_hist" in df.columns:
        hist_raw = pd.to_numeric(df["MACD_hist"], errors="coerce")
        feat["MACD_hist_pct"] = (hist_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)
    elif "MACD_hist_pct" in df.columns:
        feat["MACD_hist_pct"] = pd.to_numeric(df["MACD_hist_pct"], errors="coerce").fillna(0.0).clip(-20.0, 20.0)
    else:
        hist_raw = macd_raw - sig_raw
        feat["MACD_hist_pct"] = (hist_raw / safe_close * 100.0).fillna(0.0).clip(-20.0, 20.0)

    # ADX
    feat["ADX_14"] = df.get("ADX_14", pd.Series(20.0, index=df.index))

    # Stochastic RSI
    feat["StochRSI_K"] = df.get("StochRSI_K", pd.Series(50.0, index=df.index))
    feat["StochRSI_D"] = df.get("StochRSI_D", pd.Series(50.0, index=df.index))

    # MFI
    feat["MFI_14"] = df.get("MFI_14", pd.Series(50.0, index=df.index))

    # OBV ROC
    feat["OBV_ROC5"] = df.get("OBV_ROC5", pd.Series(0.0, index=df.index))

    # ATR as % of price
    atr = df.get("ATR_14", pd.Series(np.nan, index=df.index))
    feat["ATR_14_pct"] = (atr / safe_close * 100).fillna(1.0).clip(0, 20)

    # BB position (0=lower band, 1=upper band)
    bb_upper = df.get("BB_upper", pd.Series(np.nan, index=df.index))
    bb_lower = df.get("BB_lower", pd.Series(np.nan, index=df.index))
    bb_rng = (bb_upper - bb_lower).replace(0, np.nan)
    feat["BB_pct"] = ((close - bb_lower) / bb_rng).fillna(0.5).clip(0, 1)

    # EMA distances (% from close)
    ema20  = df.get("EMA_20",  pd.Series(np.nan, index=df.index))
    ema50  = df.get("EMA_50",  pd.Series(np.nan, index=df.index))
    ema200 = df.get("EMA_200", pd.Series(np.nan, index=df.index))
    feat["ema20_pct"]  = ((close - ema20)  / safe_close * 100).fillna(0).clip(-20, 20)
    feat["ema50_pct"]  = ((close - ema50)  / safe_close * 100).fillna(0).clip(-20, 20)
    feat["ema200_pct"] = ((close - ema200) / safe_close * 100).fillna(0).clip(-20, 20)

    # Price returns
    feat["ret_5"]  = close.pct_change(5).fillna(0).clip(-0.5, 0.5) * 100
    feat["ret_10"] = close.pct_change(10).fillna(0).clip(-0.5, 0.5) * 100
    feat["ret_20"] = close.pct_change(20).fillna(0).clip(-0.5, 0.5) * 100

    # Volume ratio
    vol_avg = df["volume"].rolling(20, min_periods=5).mean().replace(0, np.nan)
    feat["volume_ratio"] = (df["volume"] / vol_avg).fillna(1.0).clip(0, 10)

    # HTF trend encoding
    if "htf_trend" in df.columns:
        from db.models import TrendDirection
        def _enc(v):
            if v == TrendDirection.BULLISH or str(v) in ("BULLISH", "1", "1.0"):
                return 1.0
            if v == TrendDirection.BEARISH or str(v) in ("BEARISH", "-1", "-1.0"):
                return -1.0
            return 0.0
        feat["htf_trend_enc"] = df["htf_trend"].apply(_enc)
    else:
        feat["htf_trend_enc"] = 0.0

    # Candle structure
    candle_range = (df["high"] - df["low"]).replace(0, np.nan)
    body = (close - df["open"]).abs()
    upper_wick = df["high"] - df[["close", "open"]].max(axis=1)
    lower_wick = df[["close", "open"]].min(axis=1) - df["low"]
    feat["body_ratio"]      = (body / candle_range).fillna(0.5).clip(0, 1)
    feat["upper_wick_pct"]  = (upper_wick / candle_range).fillna(0).clip(0, 1)
    feat["lower_wick_pct"]  = (lower_wick / candle_range).fillna(0).clip(0, 1)

    # ── New 23 advanced features ──────────────────────────────────────────

    # Ichimoku
    feat["ichimoku_cloud_pos"]   = df.get("ichimoku_cloud_pos",  pd.Series(0.0, index=df.index))
    feat["ichimoku_tk_cross"]    = df.get("ichimoku_tk_cross",   pd.Series(0.0, index=df.index))
    feat["ichimoku_cloud_thick"] = df.get("ichimoku_cloud_thick",pd.Series(0.0, index=df.index))
    feat["ichimoku_vs_kijun"]    = df.get("ichimoku_vs_kijun",   pd.Series(0.0, index=df.index))
    feat["ichimoku_vs_tenkan"]   = df.get("ichimoku_vs_tenkan",  pd.Series(0.0, index=df.index))

    # Pivot Points
    feat["pivot_pos"]      = df.get("pivot_pos",      pd.Series(0.0, index=df.index))
    feat["pivot_r1_dist"]  = df.get("pivot_r1_dist",  pd.Series(2.0, index=df.index))
    feat["pivot_s1_dist"]  = df.get("pivot_s1_dist",  pd.Series(2.0, index=df.index))
    feat["pivot_fib_zone"] = df.get("pivot_fib_zone", pd.Series(0.0, index=df.index))

    # Volatility
    feat["vol_ratio"]       = df.get("vol_ratio",       pd.Series(1.0, index=df.index))
    feat["vol_zscore"]      = df.get("vol_zscore",      pd.Series(0.0, index=df.index))
    feat["vol_regime"]      = df.get("vol_regime",      pd.Series(1.0, index=df.index))
    feat["realized_vol_20"] = df.get("realized_vol_20", pd.Series(20.0, index=df.index))

    # Price Action
    feat["swing_high_dist"]  = df.get("swing_high_dist",  pd.Series(2.0, index=df.index))
    feat["swing_low_dist"]   = df.get("swing_low_dist",   pd.Series(2.0, index=df.index))
    feat["price_percentile"] = df.get("price_percentile", pd.Series(0.5, index=df.index))
    feat["hh_streak"]        = df.get("hh_streak",        pd.Series(0.0, index=df.index))
    feat["range_expansion"]  = df.get("range_expansion",  pd.Series(1.0, index=df.index))

    # Heikin-Ashi
    feat["ha_body_ratio"]   = df.get("ha_body_ratio",   pd.Series(0.5, index=df.index))
    feat["ha_direction"]    = df.get("ha_direction",    pd.Series(0.0, index=df.index))
    feat["ha_trend_streak"] = df.get("ha_trend_streak", pd.Series(0.0, index=df.index))

    # Time features
    feat["session"] = df.get("session", pd.Series(0.0, index=df.index))
    feat["dow_sin"]  = df.get("dow_sin",  pd.Series(0.0, index=df.index))

    # Replace inf/-inf and any remaining NaN with 0.0 deterministically
    feat = feat.replace([np.inf, -np.inf], np.nan).fillna(0.0)

    if not include_lstm:
        return feat[FEATURE_COLS_XGB_TABULAR]

    # ── LSTM Embeddings ────────────────────────────────────────────────────
    # Gate PyTorch loading on ENABLE_PYTORCH_MODELS so Box B (<512MB RAM)
    # never imports torch when disabled.
    lstm_df = pd.DataFrame(0.0, index=feat.index, columns=FEATURE_COLS_LSTM_EMBED)
    pytorch_enabled = os.environ.get("ENABLE_PYTORCH_MODELS", "false").strip().lower() in (
        "1", "true", "yes", "on"
    )

    if pytorch_enabled and os.path.exists("models/best_model.pt"):
        try:
            import torch
            from agents.ai_engine.lstm_model import get_lstm_model
            from agents.ai_engine.trainer import (
                FEATURE_COLS,
                FEATURE_SET_VERSION as _LSTM_VER,
                add_scale_free_features,
                build_sequence_windows,
                load_persisted_scaler,
            )

            enriched = add_scale_free_features(df)
            available_cols = [c for c in FEATURE_COLS if c in enriched.columns]
            scaler = load_persisted_scaler("models/scaler_params.json", FEATURE_COLS)

            if available_cols != list(FEATURE_COLS):
                log.debug(
                    "LSTM embeddings skipped: frame only produced %d/%d %s features",
                    len(available_cols), len(FEATURE_COLS), _LSTM_VER,
                )
            elif scaler is None:
                log.debug(
                    "LSTM embeddings skipped: no scaler artifact matching %s",
                    _LSTM_VER,
                )
            else:
                seq_length = int(scaler.get("seq_length") or 60)
                model = get_lstm_model(
                    input_size=len(FEATURE_COLS), model_path="models/best_model.pt"
                )
                if model is not None:
                    X_seq, end_index, _ = build_sequence_windows(
                        enriched,
                        seq_length=seq_length,
                        feature_cols=FEATURE_COLS,
                        scaler_params=scaler,
                        normalize=True,
                    )
                    if len(X_seq) > 0:
                        with torch.inference_mode():
                            embeddings = model.get_embeddings(
                                torch.FloatTensor(X_seq)
                            ).numpy()
                        if embeddings.shape[1] != len(FEATURE_COLS_LSTM_EMBED):
                            log.debug(
                                "LSTM embeddings skipped: model produced %d dims, expected %d",
                                embeddings.shape[1], len(FEATURE_COLS_LSTM_EMBED),
                            )
                        else:
                            positions = df.index.get_indexer(end_index)
                            keep = positions >= 0
                            if keep.any():
                                block = np.zeros(
                                    (len(lstm_df), embeddings.shape[1]), dtype=np.float64
                                )
                                block[positions[keep]] = embeddings[keep]
                                lstm_df.iloc[:, :] = block
                            else:
                                log.debug(
                                    "LSTM embeddings skipped: window index did not "
                                    "align with the feature frame (%d windows)",
                                    len(end_index),
                                )
        except Exception as e:
            log.debug("Could not generate LSTM embeddings for XGBoost: %s", e)

    feat = pd.concat([feat, lstm_df], axis=1)
    feat = feat.replace([np.inf, -np.inf], np.nan).fillna(0.0)

    return feat[FEATURE_COLS_XGB]


def prepare_training_data(
    df: pd.DataFrame,
    forward_bars: int = 12,
    min_return_pct: float = 0.5,
    keep_flat: bool = False,
    round_trip_cost_pct: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Build forward-return feature matrix X and directional binary labels y (1=UP, 0=DOWN/FLAT).

    Extracts features on the unfiltered frame BEFORE masking rows so rolling/lagged
    features (ret_5, ret_10, ret_20, volume_ratio) never bridge across dropped bars.
    Guards short frames and zero/non-finite close prices.
    """
    if df is None or forward_bars <= 0 or len(df) <= forward_bars or "close" not in df.columns:
        return np.empty((0, len(FEATURE_COLS_XGB)), dtype=np.float64), np.empty(0, dtype=int)

    close = df["close"].values.astype(float)
    n = len(close)
    base = close[: n - forward_bars]
    future = close[forward_bars:]
    safe_base = np.where(base == 0.0, np.nan, base)
    with np.errstate(divide="ignore", invalid="ignore"):
        fwd_ret = (future - base) / safe_base * 100.0

    valid = np.isfinite(fwd_ret)
    if keep_flat:
        keep_mask = valid
        if not keep_mask.any():
            return np.empty((0, len(FEATURE_COLS_XGB)), dtype=np.float64), np.empty(0, dtype=int)
        cost_pct = float(round_trip_cost_pct) * 100.0
        y = (fwd_ret[keep_mask] > cost_pct).astype(int)
    else:
        up_mask = valid & (fwd_ret > min_return_pct)
        down_mask = valid & (fwd_ret < -min_return_pct)
        keep_mask = up_mask | down_mask
        if not keep_mask.any():
            return np.empty((0, len(FEATURE_COLS_XGB)), dtype=np.float64), np.empty(0, dtype=int)
        y = up_mask[keep_mask].astype(int)

    feat_all = extract_features(df)
    X = feat_all.iloc[: n - forward_bars].values[keep_mask].astype(np.float64)
    return X, y


def prepare_trade_quality_data(
    df: pd.DataFrame,
    round_trip_cost_pct: float = 0.0006,
    keep_timeouts: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Separated 1R:2R trade-quality dataset builder (WIN=1 / LOSS=0) for optional
    trade-quality modeling, kept strictly separate from directional P(UP) training.
    """
    if df is None or len(df) < 10 or "signal" not in df.columns:
        return np.empty((0, len(FEATURE_COLS_XGB)), dtype=np.float64), np.empty(0, dtype=int)

    from agents.feature_engine.label_generator import label_1r2r_outcome

    feat_all = extract_features(df)
    labels = label_1r2r_outcome(df, round_trip_cost_pct=round_trip_cost_pct)
    if keep_timeouts:
        keep_mask = np.ones(len(df), dtype=bool)
        y = (labels == 1).astype(int).values
    else:
        keep_mask = (labels != 0).values
        y = (labels.values[keep_mask] == 1).astype(int)

    if not keep_mask.any():
        return np.empty((0, len(FEATURE_COLS_XGB)), dtype=np.float64), np.empty(0, dtype=int)

    X = feat_all.values[keep_mask].astype(np.float64)
    return X, y


def _prepare_inference_features(
    df: pd.DataFrame,
    feature_cols: list[str] | None,
    model: Any,
    tail_rows: int | None = None,
) -> np.ndarray:
    """
    Extract and align inference features consistently across predict_row and predict_batch.

    When `tail_rows` is specified (e.g. `_INFER_CONTEXT_BARS` in `predict_row`),
    features are computed over trailing context and `.iloc[[-1]]` is sliced AFTER
    `extract_features` so rolling windows (`ret_5/10/20`, `volume_ratio`) match `predict_batch`.
    """
    df_in = df.tail(tail_rows) if (tail_rows is not None and len(df) > tail_rows) else df
    features = extract_features(df_in)

    if tail_rows is not None:
        features = features.iloc[[-1]]
        df_ref = df_in.iloc[[-1]]
    else:
        df_ref = df_in

    if feature_cols:
        # Backward compatibility if an in-memory mock fixture expects legacy raw MACD columns
        for legacy_col, pct_col in (
            ("MACD", "MACD_pct"),
            ("MACD_signal", "MACD_signal_pct"),
            ("MACD_hist", "MACD_hist_pct"),
        ):
            if legacy_col in feature_cols and legacy_col not in features.columns:
                if legacy_col in df_ref.columns:
                    features[legacy_col] = pd.to_numeric(df_ref[legacy_col], errors="coerce").fillna(0.0).values
                else:
                    close_ref = pd.to_numeric(df_ref["close"], errors="coerce").fillna(0.0).values
                    features[legacy_col] = features[pct_col].values * close_ref / 100.0
        features = features.reindex(columns=feature_cols, fill_value=0.0)
    elif model is not None and hasattr(model, "n_features_in_") and features.shape[1] > model.n_features_in_:
        features = features.iloc[:, :model.n_features_in_]

    X = features.values.astype(np.float64)
    return np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)


# ── Optuna Hyperparameter Tuning ───────────────────────────────────────────────

def _tune_xgboost(X: np.ndarray, y: np.ndarray, n_trials: int = 30) -> dict:
    """
    Use Optuna to find optimal XGBoost hyperparameters via time-series CV.

    Returns the best hyperparameter dict found.
    Falls back to sensible defaults if Optuna is unavailable.
    """
    if not OPTUNA_AVAILABLE or not XGB_AVAILABLE:
        log.info("Optuna/XGBoost not available — using default hyperparameters")
        return {
            "n_estimators":     300,
            "max_depth":        6,
            "learning_rate":    0.05,
            "subsample":        0.8,
            "colsample_bytree": 0.8,
            "min_child_weight": 3,
            "gamma":            0.1,
            "reg_alpha":        0.1,
            "reg_lambda":       1.0,
        }

    from sklearn.model_selection import TimeSeriesSplit
    from sklearn.metrics import roc_auc_score

    tscv = TimeSeriesSplit(n_splits=3)

    def objective(trial):
        params = {
            "n_estimators":     trial.suggest_int("n_estimators", 100, 400),
            "max_depth":        trial.suggest_int("max_depth", 3, 5),
            "learning_rate":    trial.suggest_float("learning_rate", 0.01, 0.2, log=True),
            "subsample":        trial.suggest_float("subsample", 0.6, 1.0),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
            "min_child_weight": trial.suggest_int("min_child_weight", 1, 10),
            "gamma":            trial.suggest_float("gamma", 0.0, 1.0),
            "reg_alpha":        trial.suggest_float("reg_alpha", 0.0, 2.0),
            "reg_lambda":       trial.suggest_float("reg_lambda", 1.0, 5.0),
            "use_label_encoder": False,
            "eval_metric":      "logloss",
            "random_state":     42,
            "n_jobs":           -1,
        }

        scores = []
        for train_idx, val_idx in tscv.split(X):
            X_tr, X_val = X[train_idx], X[val_idx]
            y_tr, y_val = y[train_idx], y[val_idx]

            if len(np.unique(y_tr)) < 2 or len(np.unique(y_val)) < 2:
                continue

            model = _xgb_lib.XGBClassifier(**params)
            model.fit(X_tr, y_tr, eval_set=[(X_val, y_val)], verbose=False)
            proba = model.predict_proba(X_val)[:, 1]
            try:
                scores.append(roc_auc_score(y_val, proba))
            except Exception:
                scores.append(0.5)

        return np.mean(scores) if scores else 0.5

    study = optuna.create_study(direction="maximize",
                                sampler=optuna.samplers.TPESampler(seed=42))
    study.optimize(objective, n_trials=n_trials, show_progress_bar=False)

    best = study.best_params
    best.pop("use_label_encoder", None)
    log.info("Optuna best params (AUC=%.4f): %s", study.best_value, best)
    return best


# ── XGBoost Predictor Class ────────────────────────────────────────────────────

class XGBoostPredictor:
    """
    XGBoost-based trade direction predictor.

    Trains on directional P(UP) labels (1=UP, 0=DOWN/FLAT) by default, aligned
    with predict_row, predict_batch, MetaStackingLearner, and ProbabilityCalibrator.
    """

    def __init__(self, model_path: str = "models/xgb_model.pkl"):
        self.model_path = model_path
        self.model = None
        self.is_fitted = False
        self.feature_cols: list[str] = list(FEATURE_COLS_XGB)
        self.feature_set_version: str = FEATURE_SET_VERSION
        self.target_mode: str = TARGET_MODE_DIRECTION
        self._feature_importance: dict[str, float] = {}
        self._load()

    def _load(self):
        """Load a previously trained model from disk if feature_set_version matches."""
        if self.model_path and os.path.exists(self.model_path):
            try:
                with open(self.model_path, "rb") as f:
                    saved = pickle.load(f)
                stored_version = saved.get("feature_set_version") if isinstance(saved, dict) else None
                if stored_version != FEATURE_SET_VERSION:
                    log.warning(
                        "Ignoring stale XGBoost artifact %s (feature_set_version=%r != %r)",
                        self.model_path, stored_version, FEATURE_SET_VERSION,
                    )
                    self.model = None
                    self.is_fitted = False
                    return
                self.model = saved.get("model")
                self._feature_importance = saved.get("feature_importance", {})
                self.feature_cols = list(saved.get("feature_cols") or FEATURE_COLS_XGB)
                self.feature_set_version = stored_version
                self.target_mode = saved.get("target_mode", TARGET_MODE_DIRECTION)
                self.is_fitted = self.model is not None
                if self.is_fitted:
                    log.info("XGBoost model loaded from %s (%s)", self.model_path, stored_version)
            except Exception as e:
                log.warning("Failed to load XGBoost model: %s", e)

    def _save(self):
        """Persist the trained model to disk."""
        if not self.model_path:
            return
        os.makedirs(os.path.dirname(self.model_path) or ".", exist_ok=True)
        with open(self.model_path, "wb") as f:
            pickle.dump({
                "model": self.model,
                "feature_importance": self._feature_importance,
                "feature_cols": list(self.feature_cols or FEATURE_COLS_XGB),
                "feature_set_version": self.feature_set_version,
                "target_mode": self.target_mode,
            }, f)
        log.info("XGBoost model saved to %s", self.model_path)

    def fit_from_arrays(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_val: np.ndarray | None = None,
        y_val: np.ndarray | None = None,
        use_optuna: bool = False,
        n_optuna_trials: int = 30,
        target_mode: str = TARGET_MODE_DIRECTION,
        save: bool = True,
        n_total: int | None = None,
        feature_cols: list[str] | None = None,
    ) -> dict:
        """Fit XGBoost directly from pre-split train/val arrays with train-only imputation."""
        if not MODEL_AVAILABLE:
            return {"error": "No ML library available (install xgboost or scikit-learn)"}

        X_tr = np.asarray(X_train, dtype=np.float64).copy()
        y_tr = np.asarray(y_train, dtype=int)
        if len(X_tr) < 20:
            return {"error": f"Insufficient training samples: {len(X_tr)} (need >=20)"}
        if len(np.unique(y_tr)) < 2:
            return {"error": "Training set has only one class — need more data"}

        # Compute imputation medians strictly on X_train (zero validation leakage)
        X_tr = np.where(np.isinf(X_tr), np.nan, X_tr)
        col_medians = np.nan_to_num(np.nanmedian(X_tr, axis=0), nan=0.0)
        tr_nan = np.isnan(X_tr)
        if tr_nan.any():
            X_tr[tr_nan] = np.take(col_medians, np.where(tr_nan)[1])

        has_val = X_val is not None and y_val is not None and len(X_val) > 0
        if has_val:
            X_va = np.asarray(X_val, dtype=np.float64).copy()
            y_va = np.asarray(y_val, dtype=int)
            X_va = np.where(np.isinf(X_va), np.nan, X_va)
            va_nan = np.isnan(X_va)
            if va_nan.any():
                X_va[va_nan] = np.take(col_medians, np.where(va_nan)[1])
        else:
            X_va = np.empty((0, X_tr.shape[1]), dtype=np.float64)
            y_va = np.empty(0, dtype=int)

        if use_optuna and OPTUNA_AVAILABLE and XGB_AVAILABLE and len(X_tr) >= 200:
            log.info("Running Optuna hyperparameter tuning (%d trials)...", n_optuna_trials)
            best_params = _tune_xgboost(X_tr, y_tr, n_trials=n_optuna_trials)
        else:
            best_params = {
                "n_estimators":     300,
                "max_depth":        4,
                "learning_rate":    0.05,
                "subsample":        0.8,
                "colsample_bytree": 0.8,
                "min_child_weight": 3,
                "gamma":            0.1,
                "reg_alpha":        0.1,
                "reg_lambda":       3.0,
            }

        active_cols = list(feature_cols) if feature_cols is not None else list(FEATURE_COLS_XGB)
        if XGB_AVAILABLE:
            use_es = has_val and len(np.unique(y_va)) >= 2 and len(X_va) >= 10
            xgb_kwargs = dict(best_params)
            if use_es:
                xgb_kwargs["early_stopping_rounds"] = 30
            model = _xgb_lib.XGBClassifier(
                **xgb_kwargs,
                use_label_encoder=False,
                eval_metric="logloss",
                random_state=42,
                n_jobs=-1,
            )
            fit_kwargs: dict[str, Any] = {"verbose": False}
            if use_es or (has_val and len(np.unique(y_va)) >= 2):
                fit_kwargs["eval_set"] = [(X_va, y_va)]
            model.fit(X_tr, y_tr, **fit_kwargs)
            imp = model.feature_importances_
            self._feature_importance = {
                col: round(float(imp[i]), 6)
                for i, col in enumerate(active_cols[:len(imp)])
            }
        else:
            model = _GBC(
                n_estimators=best_params.get("n_estimators", 200),
                max_depth=best_params.get("max_depth", 5),
                learning_rate=best_params.get("learning_rate", 0.05),
                subsample=best_params.get("subsample", 0.8),
                random_state=42,
            )
            model.fit(X_tr, y_tr)
            imp = model.feature_importances_
            self._feature_importance = {
                col: round(float(imp[i]), 6)
                for i, col in enumerate(active_cols[:len(imp)])
            }

        self.model = model
        self.feature_cols = list(active_cols[:X_tr.shape[1]])
        self.feature_set_version = FEATURE_SET_VERSION
        self.target_mode = target_mode
        self.is_fitted = True

        val_accuracy = 0.0
        val_auc = 0.0
        if has_val:
            val_preds = model.predict(X_va)
            val_proba = model.predict_proba(X_va)[:, 1]
            val_accuracy = float((val_preds == y_va).mean() * 100.0)
            try:
                from sklearn.metrics import roc_auc_score
                if len(np.unique(y_va)) >= 2:
                    val_auc = float(roc_auc_score(y_va, val_proba))
            except Exception:
                val_auc = 0.0

        if save:
            self._save()

        total_samples = n_total if n_total is not None else (len(X_tr) + len(X_va))
        log.info(
            "XGBoost trained (%s): accuracy=%.1f%%, AUC=%.4f, train=%d, val=%d, features=%d",
            target_mode, val_accuracy, val_auc, len(X_tr), len(X_va), X_tr.shape[1],
        )

        return {
            "val_accuracy":        round(val_accuracy, 2),
            "val_auc":             round(val_auc, 4),
            "n_samples":           total_samples,
            "n_features":          X_tr.shape[1],
            "n_train":             len(X_tr),
            "n_val":               len(X_va),
            "target_mode":         target_mode,
            "feature_set_version": FEATURE_SET_VERSION,
            "best_params":         best_params,
            "feature_importance":  self.get_feature_importance(),
        }

    def train(
        self,
        df: pd.DataFrame,
        use_optuna: bool = True,
        n_optuna_trials: int = 30,
        test_size: float = 0.2,
        round_trip_cost_pct: float = 0.0006,
        keep_timeouts: bool = False,
        embargo_bars: int = 20,
        forward_bars: int = 5,
        min_return_pct: float | None = None,
        target_mode: str = TARGET_MODE_DIRECTION,
        save: bool = True,
    ) -> dict:
        """
        Train the XGBoost model on a DataFrame with purged chronological embargo.

        Defaults to directional P(UP) labels (`target_mode="direction_up"`) even
        if `df` contains a `"signal"` column, keeping 1R:2R quality training
        separated under `target_mode="outcome_1r2r"`.
        """
        if not MODEL_AVAILABLE:
            return {"error": "No ML library available (install xgboost or scikit-learn)"}

        if target_mode == TARGET_MODE_DIRECTION:
            if keep_timeouts:
                X, y = prepare_training_data(
                    df,
                    forward_bars=forward_bars,
                    keep_flat=True,
                    round_trip_cost_pct=round_trip_cost_pct,
                )
            else:
                thr = min_return_pct if min_return_pct is not None else max(round_trip_cost_pct * 100.0, 0.25)
                X, y = prepare_training_data(
                    df,
                    forward_bars=forward_bars,
                    min_return_pct=thr,
                    keep_flat=False,
                )
        else:
            X, y = prepare_trade_quality_data(
                df,
                round_trip_cost_pct=round_trip_cost_pct,
                keep_timeouts=keep_timeouts,
            )

        if len(X) < 50:
            return {"error": f"Insufficient labeled samples: {len(X)} (need >=50)"}

        log.info("Training XGBoost (%s): %d samples (POS=%d, NEG=%d)",
                 target_mode, len(X), int(y.sum()), int((y == 0).sum()))

        # ── Train/validation split with embargo (purged walk-forward) ─────
        split_idx = len(X) - int(len(X) * test_size)
        train_end = max(0, split_idx - embargo_bars) if embargo_bars > 0 else split_idx
        X_train, y_train = X[:train_end], y[:train_end]
        X_val, y_val = X[split_idx:], y[split_idx:]

        return self.fit_from_arrays(
            X_train,
            y_train,
            X_val,
            y_val,
            use_optuna=use_optuna,
            n_optuna_trials=n_optuna_trials,
            target_mode=target_mode,
            save=save,
            n_total=len(X),
        )

    def train_pooled(
        self,
        dfs: list[pd.DataFrame],
        use_optuna: bool = False,
        n_optuna_trials: int = 15,
        test_size: float = 0.2,
        round_trip_cost_pct: float = 0.0025,
        keep_timeouts: bool = True,
        embargo_bars: int = 20,
        forward_bars: int = 5,
        min_return_pct: float | None = None,
        target_mode: str = TARGET_MODE_DIRECTION,
        save: bool = True,
    ) -> dict:
        """
        Pool multiple symbols by splitting & embargoing each symbol chronologically
        BEFORE concatenating cross-sectional train/val matrices.
        """
        if not MODEL_AVAILABLE:
            return {"error": "No ML library available (install xgboost or scikit-learn)"}

        X_tr_list, y_tr_list, X_va_list, y_va_list = [], [], [], []
        total_samples = 0
        thr = min_return_pct if min_return_pct is not None else max(round_trip_cost_pct * 100.0, 0.25)

        for sym_df in dfs:
            if sym_df is None or len(sym_df) <= forward_bars:
                continue
            if target_mode == TARGET_MODE_DIRECTION:
                if keep_timeouts:
                    X_sym, y_sym = prepare_training_data(
                        sym_df,
                        forward_bars=forward_bars,
                        keep_flat=True,
                        round_trip_cost_pct=round_trip_cost_pct,
                    )
                else:
                    X_sym, y_sym = prepare_training_data(
                        sym_df,
                        forward_bars=forward_bars,
                        min_return_pct=thr,
                        keep_flat=False,
                    )
            else:
                X_sym, y_sym = prepare_trade_quality_data(
                    sym_df,
                    round_trip_cost_pct=round_trip_cost_pct,
                    keep_timeouts=keep_timeouts,
                )

            if len(X_sym) < max(30, embargo_bars + 20):
                continue

            split_idx = len(X_sym) - int(len(X_sym) * test_size)
            train_end = max(0, split_idx - embargo_bars) if embargo_bars > 0 else split_idx
            if train_end < 10 or (len(X_sym) - split_idx) < 5:
                continue

            X_tr_list.append(X_sym[:train_end])
            y_tr_list.append(y_sym[:train_end])
            X_va_list.append(X_sym[split_idx:])
            y_va_list.append(y_sym[split_idx:])
            total_samples += len(X_sym)

        if not X_tr_list:
            return {"error": "Insufficient pooled samples after per-symbol embargo splits"}

        return self.fit_from_arrays(
            np.vstack(X_tr_list),
            np.concatenate(y_tr_list),
            np.vstack(X_va_list),
            np.concatenate(y_va_list),
            use_optuna=use_optuna,
            n_optuna_trials=n_optuna_trials,
            target_mode=target_mode,
            save=save,
            n_total=total_samples,
        )

    def predict_row(self, df: pd.DataFrame) -> dict:
        """
        Predict direction and P(UP) for the latest bar in df using trailing context.

        Returns:
            dict with direction, confidence, prob_up, prob_down, method
        """
        if not self.is_fitted or self.model is None or df is None or df.empty:
            return {
                "direction": "NEUTRAL", "confidence": 0,
                "prob_up": 50.0, "prob_down": 50.0,
                "method": "xgboost_not_fitted",
            }

        try:
            X = _prepare_inference_features(
                df,
                getattr(self, "feature_cols", None),
                self.model,
                tail_rows=_INFER_CONTEXT_BARS,
            )

            probs = self.model.predict_proba(X)[0]
            prob_up = round(float(probs[1]) * 100.0, 1)
            prob_down = round(100.0 - prob_up, 1)
            confidence = round(abs(prob_up - 50.0) * 2.0, 1)

            if prob_up >= 55.0:
                direction = "UP"
            elif prob_up < 45.0:
                direction = "DOWN"
            else:
                direction = "NEUTRAL"

            return {
                "direction":  direction,
                "confidence": confidence,
                "prob_up":    prob_up,
                "prob_down":  prob_down,
                "method":     "xgboost",
            }

        except Exception as e:
            log.warning("XGBoost prediction error: %s", e)
            return {
                "direction": "NEUTRAL", "confidence": 0,
                "prob_up": 50.0, "prob_down": 50.0,
                "method": "xgboost_error",
            }

    def predict_batch(self, df: pd.DataFrame) -> pd.Series:
        """
        Generate directional P(UP) scores (0-100) for all rows in df.

        Returns Series with values 0-100:
          >50 = bullish lean  (e.g. 70 means 70% P(UP))
          <50 = bearish lean
          ~50 = no conviction
        """
        if df is None or df.empty:
            return pd.Series(dtype=float, name="xgb_confidence")
        if not self.is_fitted or self.model is None:
            return pd.Series(50.0, index=df.index, name="xgb_confidence")

        try:
            X = _prepare_inference_features(
                df,
                getattr(self, "feature_cols", None),
                self.model,
                tail_rows=None,
            )

            probs = self.model.predict_proba(X)
            prob_up = np.round(np.asarray(probs[:, 1], dtype=np.float64) * 100.0, 1)

            return pd.Series(prob_up, index=df.index, name="xgb_confidence")

        except Exception as e:
            log.warning("XGBoost batch prediction error: %s", e)
            return pd.Series(50.0, index=df.index, name="xgb_confidence")

    def get_feature_importance(self) -> dict:
        """Return feature importances sorted descending."""
        return dict(sorted(self._feature_importance.items(), key=lambda x: -x[1]))


# ── Module-level singleton ─────────────────────────────────────────────────────
_predictor: XGBoostPredictor | None = None


def get_xgb_predictor(model_path: str = "models/xgb_model.pkl") -> XGBoostPredictor:
    """Return the global XGBoost predictor singleton (lazy-loaded)."""
    global _predictor
    if _predictor is None:
        _predictor = XGBoostPredictor(model_path=model_path)
    return _predictor
