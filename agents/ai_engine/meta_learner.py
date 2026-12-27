"""
Stacking Meta-Learner with Regime Interaction Features.

Dynamically combines base model predictions (XGBoost, LightGBM, LSTM,
Logistic Baseline, Statistical Heuristic) with Two-Axis Market Regime
and context features.

Key innovation: Explicit interaction terms allow a linear/logistic meta-estimator
to dynamically scale model trust without requiring deep non-linear stacks:
  - In strong trends (high trend_score): LSTM & XGBoost interaction terms dominate.
  - In ranging markets (low trend_score): Statistical anchor & LightGBM dominate.
  - In high volatility / disagreement: confidence is naturally dampened.

Option B Fail-Safe:
  If any critical model is absent or unfitted, the system cleanly bypasses
  the meta-learner and falls back to guardrailed dynamic weighting.
"""

from __future__ import annotations

import logging
import os
import pickle
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)

DEFAULT_META_MODEL_PATH = "models/meta_learner.pkl"

META_FEATURE_NAMES = [
    "xgb_prob",
    "lgbm_prob",
    "lstm_prob",
    "logit_prob",
    "stat_score",
    "trend_score",
    "volatility_score",
    "adx_norm",
    "atr_pct",
    # Interaction terms
    "xgb_x_trend",
    "lstm_x_trend",
    "stat_x_range",
    "lgbm_x_range",
    "stat_x_vol",
    "model_disagreement",
]


def build_meta_feature_vector(
    xgb_prob: float,
    lgbm_prob: float,
    lstm_prob: float,
    logit_prob: float,
    stat_score: float,
    trend_score: float,
    volatility_score: float,
    adx: float,
    atr_pct: float,
) -> pd.DataFrame:
    """
    Construct the meta-feature row including interaction terms.
    All probabilities are normalized to 0.0 - 1.0.
    """
    probs = [xgb_prob, lgbm_prob, lstm_prob, logit_prob, stat_score]
    disagreement = float(max(probs) - min(probs))
    range_score = float(max(0.0, 1.0 - abs(trend_score)))
    adx_norm = float(np.clip(adx / 50.0, 0.0, 2.0))

    row = {
        "xgb_prob": float(xgb_prob),
        "lgbm_prob": float(lgbm_prob),
        "lstm_prob": float(lstm_prob),
        "logit_prob": float(logit_prob),
        "stat_score": float(stat_score),
        "trend_score": float(trend_score),
        "volatility_score": float(volatility_score),
        "adx_norm": adx_norm,
        "atr_pct": float(atr_pct),
        # Interaction features
        "xgb_x_trend": float(xgb_prob * trend_score),
        "lstm_x_trend": float(lstm_prob * trend_score),
        "stat_x_range": float(stat_score * range_score),
        "lgbm_x_range": float(lgbm_prob * range_score),
        "stat_x_vol": float(stat_score * volatility_score),
        "model_disagreement": disagreement,
    }

    return pd.DataFrame([row], columns=META_FEATURE_NAMES)


class MetaStackingLearner:
    """
    Stacking classifier that learns dynamic model weighting across regimes.
    Aligned with directional P(UP) labels (1 = UP, 0 = DOWN/FLAT).
    """

    def __init__(self, model_path: str = DEFAULT_META_MODEL_PATH):
        self.model_path = model_path
        self._model: Pipeline | LogisticRegression | None = None
        self._is_fitted: bool = False
        self._load_if_available()

    @property
    def is_fitted(self) -> bool:
        return self._is_fitted

    def _load_if_available(self) -> None:
        if self.model_path and os.path.exists(self.model_path):
            try:
                with open(self.model_path, "rb") as f:
                    self._model = pickle.load(f)
                    self._is_fitted = self._model is not None
                    log.info("[MetaLearner] Loaded meta-model from %s", self.model_path)
            except Exception as exc:
                log.warning("[MetaLearner] Failed to load %s: %s", self.model_path, exc)

    def is_degenerate(self) -> bool:
        """Return True if the meta-model is unfitted, unscaled, or collapsed near zero weights."""
        if not self._is_fitted or self._model is None:
            return True
        if hasattr(self._model, "named_steps"):
            scaler = self._model.named_steps.get("scaler")
            clf = self._model.named_steps.get("clf")
        else:
            # Legacy unscaled LogisticRegression artifact
            scaler = None
            clf = self._model
        if scaler is None or not hasattr(scaler, "scale_"):
            return True
        coef = getattr(clf, "coef_", None)
        if coef is None:
            return True
        coef_arr = np.asarray(coef, dtype=np.float64)
        if coef_arr.size == 0 or not np.all(np.isfinite(coef_arr)):
            return True
        if float(np.max(np.abs(coef_arr))) < 1e-3:
            return True
        flat = coef_arr.ravel()
        if flat.size == len(META_FEATURE_NAMES):
            prob_idx = [
                META_FEATURE_NAMES.index(col)
                for col in ("xgb_prob", "lgbm_prob", "lstm_prob", "logit_prob", "stat_score")
            ]
            other_idx = [i for i in range(flat.size) if i not in prob_idx]
            prob_sum = float(np.sum(flat[prob_idx]))
            max_other = float(np.max(np.abs(flat[other_idx]))) if other_idx else 0.0
            # Reject meta-learners whose base probability votes are net-inverted
            # or drowned out by context/regime nuisance terms.
            if prob_sum <= 0.0 or (max_other > 0.0 and prob_sum < 0.25 * max_other):
                return True
        return False

    def fit(
        self,
        X_meta: pd.DataFrame,
        y: pd.Series | np.ndarray,
        save: bool = True,
    ) -> MetaStackingLearner:
        """
        Fit scaled meta logistic regression Pipeline on Out-of-Fold base predictions.
        """
        if len(X_meta) < 20:
            log.warning("[MetaLearner] Insufficient data to fit (%d rows)", len(X_meta))
            return self

        y_arr = np.asarray(y, dtype=int)
        if len(np.unique(y_arr)) < 2:
            log.warning("[MetaLearner] Single class in y — skipping fit")
            return self

        feats = X_meta[META_FEATURE_NAMES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        self._model = Pipeline([
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(
                C=0.05,
                solver="lbfgs",
                max_iter=500,
                random_state=42,
            )),
        ])
        self._model.fit(feats, y_arr)
        self._is_fitted = True

        if save and self.model_path:
            try:
                Path(self.model_path).parent.mkdir(parents=True, exist_ok=True)
                with open(self.model_path, "wb") as f:
                    pickle.dump(self._model, f)
                log.info("[MetaLearner] Saved meta-model to %s", self.model_path)
            except Exception as exc:
                log.warning("[MetaLearner] Save failed: %s", exc)

        return self

    def predict_meta(
        self,
        X_meta: pd.DataFrame,
    ) -> dict[str, Any]:
        """
        Predict directional P(UP) using the meta-model.
        Returns:
            {
                "meta_active": bool,
                "meta_prob_up": float (0-100),
                "model_disagreement": float,
            }
        """
        if self.is_degenerate():
            return {
                "meta_active": False,
                "meta_prob_up": 50.0,
                "model_disagreement": 0.0,
            }

        try:
            feats = X_meta[META_FEATURE_NAMES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            prob_up = float(self._model.predict_proba(feats)[0, 1]) * 100.0
            disagreement = float(feats["model_disagreement"].iloc[0])
            return {
                "meta_active": True,
                "meta_prob_up": round(prob_up, 2),
                "model_disagreement": round(disagreement, 3),
            }
        except Exception as exc:
            log.debug("[MetaLearner] Prediction failed: %s", exc)
            return {
                "meta_active": False,
                "meta_prob_up": 50.0,
                "model_disagreement": 0.0,
            }


_META_LEARNER: MetaStackingLearner | None = None


def get_meta_learner() -> MetaStackingLearner:
    global _META_LEARNER
    if _META_LEARNER is None:
        _META_LEARNER = MetaStackingLearner()
    return _META_LEARNER
