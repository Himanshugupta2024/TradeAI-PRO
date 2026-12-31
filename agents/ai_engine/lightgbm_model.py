"""
LightGBM Tabular Predictor for Crypto/Stock Trading.

LightGBM is a gradient boosting framework that uses tree-based learning.
It is typically faster and more accurate than XGBoost on tabular financial data
due to its leaf-wise tree growth strategy and histogram-based algorithm.

Key advantages over XGBoost:
  - Faster training (histogram-based splits)
  - Better accuracy on high-dimensional tabular data
  - Native handling of categorical features
  - Lower memory usage

Uses the same 45-feature scale-free v2 set as XGBoostPredictor + Optuna tuning.
Training target: directional P(UP) (1=UP / 0=DOWN|FLAT) by default, aligned with
predict_row, predict_batch, MetaStackingLearner, and ProbabilityCalibrator.

Falls back to sklearn RandomForestClassifier if lightgbm is not installed.

Usage:
    from agents.ai_engine.lightgbm_model import get_lgbm_predictor

    lgbm = get_lgbm_predictor()
    if lgbm.is_fitted:
        conf_series = lgbm.predict_batch(df)
"""

from __future__ import annotations

import os
import pickle
import logging
from typing import Any

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

try:
    import lightgbm as lgb
    LGBM_AVAILABLE = True
except ImportError:
    lgb = None
    LGBM_AVAILABLE = False

try:
    from sklearn.ensemble import RandomForestClassifier as _RFC
    from sklearn.model_selection import TimeSeriesSplit
    SKLEARN_AVAILABLE = True
except ImportError:
    _RFC = None
    SKLEARN_AVAILABLE = False

try:
    import optuna
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    OPTUNA_AVAILABLE = True
except ImportError:
    optuna = None
    OPTUNA_AVAILABLE = False

MODEL_AVAILABLE = LGBM_AVAILABLE or SKLEARN_AVAILABLE

# Reuse the same scale-free v2 feature set and anti-leakage helpers as XGBoost
from agents.ai_engine.xgboost_model import (
    FEATURE_COLS_XGB,
    FEATURE_SET_VERSION,
    TARGET_MODE_DIRECTION,
    TARGET_MODE_1R2R,
    _INFER_CONTEXT_BARS,
    _prepare_inference_features,
    extract_features,
    prepare_trade_quality_data,
    prepare_training_data,
)

FEATURE_COLS_LGBM = FEATURE_COLS_XGB


# ── Optuna Hyperparameter Tuning ───────────────────────────────────────────────

def _tune_lightgbm(X: np.ndarray, y: np.ndarray, n_trials: int = 30) -> dict:
    """
    Use Optuna to find optimal LightGBM hyperparameters via time-series CV.

    Returns the best hyperparameter dict found.
    Falls back to sensible defaults if Optuna/LightGBM is unavailable.
    """
    if not OPTUNA_AVAILABLE or not LGBM_AVAILABLE:
        log.info("Optuna/LightGBM not available — using default hyperparameters")
        return {
            "n_estimators":      400,
            "max_depth":         6,
            "learning_rate":     0.05,
            "num_leaves":        63,
            "subsample":         0.8,
            "colsample_bytree":  0.8,
            "min_child_samples": 20,
            "reg_alpha":         0.1,
            "reg_lambda":        1.0,
        }

    from sklearn.metrics import roc_auc_score

    tscv = TimeSeriesSplit(n_splits=3)

    def objective(trial):
        params = {
            "n_estimators":      trial.suggest_int("n_estimators", 100, 400),
            "max_depth":         trial.suggest_int("max_depth", 3, 5),
            "learning_rate":     trial.suggest_float("learning_rate", 0.01, 0.2, log=True),
            "num_leaves":        trial.suggest_int("num_leaves", 7, 31),
            "subsample":         trial.suggest_float("subsample", 0.6, 1.0),
            "colsample_bytree":  trial.suggest_float("colsample_bytree", 0.5, 1.0),
            "min_child_samples": trial.suggest_int("min_child_samples", 5, 50),
            "reg_alpha":         trial.suggest_float("reg_alpha", 0.0, 2.0),
            "reg_lambda":        trial.suggest_float("reg_lambda", 1.0, 5.0),
            "verbose":           -1,
            "random_state":      42,
            "n_jobs":            -1,
        }

        scores = []
        for train_idx, val_idx in tscv.split(X):
            X_tr, X_val = X[train_idx], X[val_idx]
            y_tr, y_val = y[train_idx], y[val_idx]

            if len(np.unique(y_tr)) < 2 or len(np.unique(y_val)) < 2:
                continue

            model = lgb.LGBMClassifier(**params)
            model.fit(
                X_tr, y_tr,
                eval_set=[(X_val, y_val)],
                callbacks=[lgb.early_stopping(20, verbose=False),
                           lgb.log_evaluation(-1)],
            )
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
    log.info("LightGBM Optuna best params (AUC=%.4f): %s", study.best_value, best)
    return best


# ── LightGBM Predictor Class ───────────────────────────────────────────────────

class LightGBMPredictor:
    """
    LightGBM-based trade direction predictor.

    Trains on directional P(UP) labels (1=UP, 0=DOWN/FLAT) by default.
    Interface is identical to XGBoostPredictor for ensemble integration.
    """

    def __init__(self, model_path: str = "models/lgbm_model.pkl"):
        self.model_path = model_path
        self.model = None
        self.is_fitted = False
        self.feature_cols: list[str] = list(FEATURE_COLS_LGBM)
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
                        "Ignoring stale LightGBM artifact %s (feature_set_version=%r != %r)",
                        self.model_path, stored_version, FEATURE_SET_VERSION,
                    )
                    self.model = None
                    self.is_fitted = False
                    return
                self.model = saved.get("model")
                self._feature_importance = saved.get("feature_importance", {})
                self.feature_cols = list(saved.get("feature_cols") or FEATURE_COLS_LGBM)
                self.feature_set_version = stored_version
                self.target_mode = saved.get("target_mode", TARGET_MODE_DIRECTION)
                self.is_fitted = self.model is not None
                if self.is_fitted:
                    log.info("LightGBM model loaded from %s (%s)", self.model_path, stored_version)
            except Exception as e:
                log.warning("Failed to load LightGBM model: %s", e)

    def _save(self):
        """Persist the trained model to disk."""
        if not self.model_path:
            return
        os.makedirs(os.path.dirname(self.model_path) or ".", exist_ok=True)
        with open(self.model_path, "wb") as f:
            pickle.dump({
                "model": self.model,
                "feature_importance": self._feature_importance,
                "feature_cols": list(self.feature_cols or FEATURE_COLS_LGBM),
                "feature_set_version": self.feature_set_version,
                "target_mode": self.target_mode,
            }, f)
        log.info("LightGBM model saved to %s", self.model_path)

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
        """Fit LightGBM directly from pre-split train/val arrays with train-only imputation."""
        if not MODEL_AVAILABLE:
            return {"error": "No ML library available (install lightgbm or scikit-learn)"}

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

        if use_optuna and OPTUNA_AVAILABLE and LGBM_AVAILABLE and len(X_tr) >= 200:
            log.info("Running Optuna LightGBM tuning (%d trials)...", n_optuna_trials)
            best_params = _tune_lightgbm(X_tr, y_tr, n_trials=n_optuna_trials)
        else:
            best_params = {
                "n_estimators":      300,
                "max_depth":         4,
                "learning_rate":     0.05,
                "num_leaves":        15,
                "subsample":         0.8,
                "colsample_bytree":  0.8,
                "min_child_samples": 20,
                "reg_alpha":         0.1,
                "reg_lambda":        3.0,
            }

        active_cols = list(feature_cols) if feature_cols is not None else list(FEATURE_COLS_LGBM)
        if LGBM_AVAILABLE:
            model = lgb.LGBMClassifier(
                **best_params,
                verbose=-1,
                random_state=42,
                n_jobs=-1,
            )
            if has_val and len(np.unique(y_va)) >= 2:
                model.fit(
                    X_tr, y_tr,
                    eval_set=[(X_va, y_va)],
                    callbacks=[
                        lgb.early_stopping(30, verbose=False),
                        lgb.log_evaluation(-1),
                    ],
                )
            else:
                model.fit(X_tr, y_tr)
            imp = model.booster_.feature_importance(importance_type="gain")
            imp_norm = imp / (imp.sum() + 1e-10)
            self._feature_importance = {
                col: round(float(imp_norm[i]), 6)
                for i, col in enumerate(active_cols[:len(imp_norm)])
            }
        else:
            model = _RFC(
                n_estimators=best_params.get("n_estimators", 300),
                max_depth=best_params.get("max_depth", 8),
                random_state=42,
                n_jobs=-1,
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
            "LightGBM trained (%s): accuracy=%.1f%%, AUC=%.4f, train=%d, val=%d, features=%d",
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
        Train the LightGBM model on a DataFrame with purged chronological embargo.

        Defaults to directional P(UP) labels (`target_mode="direction_up"`) even
        when `df` contains a `"signal"` column.
        """
        if not MODEL_AVAILABLE:
            return {"error": "No ML library available (install lightgbm or scikit-learn)"}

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

        log.info("Training LightGBM (%s): %d samples (POS=%d, NEG=%d)",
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
            return {"error": "No ML library available (install lightgbm or scikit-learn)"}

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
                "method": "lightgbm_not_fitted",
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
                "method":     "lightgbm",
            }

        except Exception as e:
            log.warning("LightGBM prediction error: %s", e)
            return {
                "direction": "NEUTRAL", "confidence": 0,
                "prob_up": 50.0, "prob_down": 50.0,
                "method": "lightgbm_error",
            }

    def predict_batch(self, df: pd.DataFrame) -> pd.Series:
        """
        Generate directional P(UP) scores (0-100) for all rows in df.

        Returns Series with values 0-100:
          >50 = bullish lean
          <50 = bearish lean
          ~50 = no conviction
        """
        if df is None or df.empty:
            return pd.Series(dtype=float, name="lgbm_confidence")
        if not self.is_fitted or self.model is None:
            return pd.Series(50.0, index=df.index, name="lgbm_confidence")

        try:
            X = _prepare_inference_features(
                df,
                getattr(self, "feature_cols", None),
                self.model,
                tail_rows=None,
            )

            probs = self.model.predict_proba(X)
            prob_up = np.round(np.asarray(probs[:, 1], dtype=np.float64) * 100.0, 1)

            return pd.Series(prob_up, index=df.index, name="lgbm_confidence")

        except Exception as e:
            log.warning("LightGBM batch prediction error: %s", e)
            return pd.Series(50.0, index=df.index, name="lgbm_confidence")

    def get_feature_importance(self) -> dict:
        """Return feature importances sorted descending."""
        return dict(sorted(self._feature_importance.items(), key=lambda x: -x[1]))


# ── Module-level singleton ─────────────────────────────────────────────────────
_predictor: LightGBMPredictor | None = None


def get_lgbm_predictor(model_path: str = "models/lgbm_model.pkl") -> LightGBMPredictor:
    """Return the global LightGBM predictor singleton (lazy-loaded)."""
    global _predictor
    if _predictor is None:
        _predictor = LightGBMPredictor(model_path=model_path)
    return _predictor
