"""
Advanced Multi-Model Ensemble Predictor for Crypto/Stock Trading.

Combines four complementary model types + a sentiment layer:

  Model                    | Type       | Always Active | Base Weight
  ─────────────────────────┼────────────┼───────────────┼────────────
  Statistical (3-window)   | Rule-based | YES           | 0.25
  XGBoost                  | ML/tabular | When trained  | 0.30
  LightGBM                 | ML/tabular | When trained  | 0.25
  LSTM                     | DL/seq     | When trained  | 0.20
  ─────────────────────────┴────────────┴───────────────┴────────────
  Sentiment adjustment (Fear & Greed Index)              | ±15 pts

Why four model types?
  - Statistical catches classic momentum/divergence patterns
  - XGBoost learns non-linear feature interactions (no sequences needed)
  - LightGBM: faster, often more accurate than XGBoost on tabular data
  - LSTM captures temporal patterns (price memory across 60 candles)
  - Sentiment adds market psychology — the contrarian layer

Dynamic weight adjustment:
  Each model's weight is adjusted based on its rolling 20-prediction accuracy.
  Better-performing models get up to 1.5× their base weight.
  Worse-performing models get down to 0.5× their base weight.
  This allows the ensemble to adapt to changing market conditions.

Consensus boosting:
  All models agree → confidence ×1.20 (trust the agreement)
  Only 1/4 agrees  → confidence ×0.70 (penalise disagreement)

Usage:
    from agents.ai_engine.ensemble import predict_advanced, predict_batch_ensemble

    # Single prediction on latest bar
    result = predict_advanced(df, symbol="BTC/USDT")
    print(result["direction"], result["confidence"])

    # Batch predictions for all rows (used as ai_confidence in signal_generator)
    conf_series = predict_batch_ensemble(df, symbol="BTC/USDT")
"""

from __future__ import annotations

import collections
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Deque

import numpy as np
import pandas as pd

from config import settings
from db.ohlcv_cache import (
    connect_sqlite,
    ensure_sqlite_table,
    run_sqlite_for_table,
    sqlite_session,
)

log = logging.getLogger(__name__)

# Base model weights (renormalized if some models are unavailable)
_BASE_WEIGHTS = {
    "statistical": 0.20,
    "xgboost":     0.25,
    "lightgbm":    0.25,
    "lstm":        0.15,
    "logistic":    0.15,
}

_CRYPTO_SYMBOLS = {"BTC", "ETH", "SOL", "BNB", "XRP", "USDT", "ADA", "DOT", "AVAX", "MATIC"}

# Guardrails for dynamic ensemble weighting so one model cannot dominate instantly.
_MIN_ACTIVE_WEIGHT = 0.10
_MAX_ACTIVE_WEIGHT = 0.60
_MAX_WEIGHT_STEP = 0.20

_ENSEMBLE_PRED_CACHE: dict[str, dict] = {}
_ENSEMBLE_CACHE_LOCK = threading.Lock()
_ENSEMBLE_CACHE_MAX_ENTRIES = 200
_ML_GATE_CACHE: dict = {"decision": None, "loaded_at": 0.0}


def _get_cached_ml_gate(ttl_sec: float = 60.0) -> dict:
    """Return cached fail-closed ML promotion decision (read-only metadata check)."""
    if os.getenv("ENABLE_ML_PROMOTION_GATE", "true").strip().lower() in ("0", "false", "no"):
        return {"approved": True, "ml_weight": 1.0, "badge": "ML Gate Bypassed (env)", "reasons": [], "metrics": {}}
    now_ts = time.time()
    cached = _ML_GATE_CACHE.get("decision")
    if isinstance(cached, dict) and (now_ts - float(_ML_GATE_CACHE.get("loaded_at", 0.0))) < ttl_sec:
        return cached
    try:
        from agents.ai_engine.ml_promotion_gate import load_active_ml_gate
        decision = load_active_ml_gate()
    except Exception as exc:
        log.warning("[Ensemble] ML promotion gate load error, failing closed: %s", exc)
        decision = {"approved": False, "ml_weight": 0.0, "badge": "ML Gated (loader error)", "reasons": [str(exc)], "metrics": {}}
    _ML_GATE_CACHE["decision"] = decision
    _ML_GATE_CACHE["loaded_at"] = now_ts
    return decision

_MODEL_PERF_INIT_LOCK = threading.Lock()
_MODEL_PERF_INITIALIZED_PATHS: dict[str, tuple[int, int, int]] = {}
_MODEL_PERF_DDL = (
    """
    CREATE TABLE IF NOT EXISTS model_performance (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        model_name TEXT NOT NULL,
        predicted TEXT NOT NULL,
        actual TEXT NOT NULL,
        symbol TEXT,
        timestamp TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_model_perf_model_ts
    ON model_performance(model_name, timestamp)
    """,
)


def _db_path() -> Path:
    try:
        from db.connection import get_sqlite_path
        return Path(get_sqlite_path())
    except Exception:
        return Path("trading.db")


def _connect_sqlite(*, row_factory: object = sqlite3.Row) -> sqlite3.Connection:
    """Open a WAL/busy-timeout configured SQLite connection for model_performance."""
    return connect_sqlite(_db_path(), timeout=30.0, row_factory=row_factory)


def _ensure_model_performance_table(verify_table: bool = True) -> None:
    ensure_sqlite_table(
        _db_path(),
        "model_performance",
        _MODEL_PERF_DDL,
        initialized_paths=_MODEL_PERF_INITIALIZED_PATHS,
        lock=_MODEL_PERF_INIT_LOCK,
        verify_table=verify_table,
        connect_fn=_connect_sqlite,
    )


# ── Dynamic Weight Tracker ─────────────────────────────────────────────────────

class _ModelPerformanceTracker:
    """
    Tracks rolling prediction accuracy for each model.

    Stores the last N (direction, actual_outcome) pairs per model.
    Computes a weight multiplier: 0.5 (poor) → 1.0 (average) → 1.5 (excellent).

    This allows the ensemble to automatically up-weight models that are
    performing well in the current market regime.
    """

    def __init__(self, window: int = 20):
        self.window = window
        self._history: dict[str, Deque] = {
            "statistical": collections.deque(maxlen=window),
            "xgboost":     collections.deque(maxlen=window),
            "lightgbm":    collections.deque(maxlen=window),
            "lstm":        collections.deque(maxlen=window),
            "logistic":    collections.deque(maxlen=window),
        }
        self._restore_history_from_db()

    def _restore_history_from_db(self):
        try:
            from db.connection import SessionLocal
            from db.models import ModelPerformance
            with SessionLocal() as session:
                rows = (
                    session.query(ModelPerformance)
                    .order_by(ModelPerformance.id.desc())
                    .limit(50)
                    .all()
                )
                if rows:
                    for r in reversed(rows):
                        is_win = 1 if r.actual == r.predicted else 0
                        if r.model_name in self._history:
                            self._history[r.model_name].append(is_win)
                    return
        except Exception as e:
            log.debug("SQLAlchemy model performance history restore failed, falling back: %s", e)

        try:
            def _load_rows() -> list[sqlite3.Row]:
                with sqlite_session(_db_path(), connect_fn=_connect_sqlite) as conn:
                    return conn.execute(
                        "SELECT model_name, predicted, actual FROM model_performance ORDER BY id DESC LIMIT 200"
                    ).fetchall()

            rows = run_sqlite_for_table(
                _db_path(),
                ensure_fn=_ensure_model_performance_table,
                op_fn=_load_rows,
                initialized_paths=_MODEL_PERF_INITIALIZED_PATHS,
            )
            if rows:
                for r in reversed(rows):
                    m_name, pred, act = str(r[0]), str(r[1]), str(r[2])
                    if m_name in self._history and pred in ("UP", "DOWN") and act in ("UP", "DOWN"):
                        self._history[m_name].append(int(pred == act))
        except Exception as e:
            log.debug("Could not restore model performance history from SQLite: %s", e)

    def record(self, model_name: str, predicted_up: bool, actual_up: bool):
        """Record a prediction outcome for a model."""
        if model_name in self._history:
            correct = int(predicted_up == actual_up)
            self._history[model_name].append(correct)

    def get_weight_multiplier(self, model_name: str) -> float:
        """
        Return a weight multiplier based on recent accuracy.

        Accuracy → Multiplier:
          < 40%  → 0.50  (penalise poor model)
          40-50% → 0.75
          50-60% → 1.00  (neutral)
          60-70% → 1.25
          > 70%  → 1.50  (reward excellent model)
        """
        history = self._history.get(model_name, [])
        if len(history) < 5:
            return 1.0  # Not enough data — use base weight

        accuracy = sum(history) / len(history)

        if accuracy < 0.40:
            return 0.50
        elif accuracy < 0.50:
            return 0.75
        elif accuracy < 0.60:
            return 1.00
        elif accuracy < 0.70:
            return 1.25
        else:
            return 1.50

    def get_all_multipliers(self) -> dict[str, float]:
        return {name: self.get_weight_multiplier(name) for name in self._history}

    def get_accuracy_summary(self) -> dict[str, float]:
        result = {}
        for name, history in self._history.items():
            if len(history) >= 3:
                result[name] = round(sum(history) / len(history) * 100, 1)
            else:
                result[name] = None
        return result


# Module-level tracker (persists across calls within a process)
_tracker = _ModelPerformanceTracker(window=20)
_last_effective_weights: dict[str, float] = {}


def _guardrailed_normalize_weights(
    raw_weights: dict[str, float],
    previous_weights: dict[str, float] | None = None,
) -> dict[str, float]:
    """Normalize dynamic weights with min/max and per-update step guardrails."""
    active = {k: max(0.0, float(v)) for k, v in raw_weights.items() if float(v) > 0.0}
    if not active:
        return {k: 0.0 for k in raw_weights}

    if len(active) == 1:
        only = next(iter(active))
        out = {k: 0.0 for k in raw_weights}
        out[only] = 1.0
        return out

    total = sum(active.values()) or 1.0
    normalized = {k: v / total for k, v in active.items()}

    # Apply floor/cap per active model.
    bounded = {
        k: min(_MAX_ACTIVE_WEIGHT, max(_MIN_ACTIVE_WEIGHT, w))
        for k, w in normalized.items()
    }
    total_bounded = sum(bounded.values()) or 1.0
    bounded = {k: v / total_bounded for k, v in bounded.items()}

    # Limit abrupt shifts relative to the previous effective allocation.
    if previous_weights:
        stepped: dict[str, float] = {}
        for k, w in bounded.items():
            prev = float(previous_weights.get(k, w))
            lo = max(0.0, prev - _MAX_WEIGHT_STEP)
            hi = min(1.0, prev + _MAX_WEIGHT_STEP)
            stepped[k] = min(hi, max(lo, w))
        stepped_total = sum(stepped.values()) or 1.0
        bounded = {k: v / stepped_total for k, v in stepped.items()}

    out = {k: 0.0 for k in raw_weights}
    out.update(bounded)
    return out


def _persist_prediction_outcome(model_name: str, predicted_direction: str, actual_direction: str, symbol: str | None = None) -> None:
    try:
        from db.connection import SessionLocal
        from db.models import ModelPerformance
        with SessionLocal() as session:
            session.add(ModelPerformance(
                model_name=model_name,
                predicted=predicted_direction,
                actual=actual_direction,
                symbol=symbol,
            ))
            session.commit()
            return
    except Exception as exc:
        log.debug("[Ensemble] SQLAlchemy model_performance persist failed, falling back: %s", exc)

    try:
        def _insert() -> None:
            with sqlite_session(_db_path(), immediate=True, connect_fn=_connect_sqlite) as conn:
                conn.execute(
                    """
                    INSERT INTO model_performance(model_name, predicted, actual)
                    VALUES (?, ?, ?)
                    """,
                    (model_name, predicted_direction, actual_direction),
                )

        run_sqlite_for_table(
            _db_path(),
            ensure_fn=_ensure_model_performance_table,
            op_fn=_insert,
            initialized_paths=_MODEL_PERF_INITIALIZED_PATHS,
        )
    except Exception as exc:
        log.debug("[Ensemble] SQLite model_performance persist failed: %s", exc)


def _warm_start_tracker() -> None:
    try:
        from db.connection import SessionLocal
        from db.models import ModelPerformance
        with SessionLocal() as session:
            rows = (
                session.query(ModelPerformance)
                .order_by(ModelPerformance.id.desc())
                .limit(400)
                .all()
            )
            for row in reversed(rows):
                model_name = str(row.model_name)
                predicted = str(row.predicted)
                actual = str(row.actual)
                if model_name not in _tracker._history:
                    continue
                if predicted not in ("UP", "DOWN") or actual not in ("UP", "DOWN"):
                    continue
                _tracker.record(model_name, predicted == "UP", actual == "UP")
            return
    except Exception as exc:
        log.debug("[Ensemble] SQLAlchemy model_performance warm start failed, falling back: %s", exc)

    try:
        def _load_rows() -> list[sqlite3.Row]:
            with sqlite_session(_db_path(), connect_fn=_connect_sqlite) as conn:
                return conn.execute(
                    """
                    SELECT model_name, predicted, actual
                    FROM model_performance
                    ORDER BY id DESC
                    LIMIT 400
                    """
                ).fetchall()

        rows = run_sqlite_for_table(
            _db_path(),
            ensure_fn=_ensure_model_performance_table,
            op_fn=_load_rows,
            initialized_paths=_MODEL_PERF_INITIALIZED_PATHS,
        )

        for row in reversed(rows):
            model_name = str(row["model_name"])
            predicted = str(row["predicted"])
            actual = str(row["actual"])
            if model_name not in _tracker._history:
                continue
            if predicted not in ("UP", "DOWN") or actual not in ("UP", "DOWN"):
                continue
            _tracker.record(model_name, predicted == "UP", actual == "UP")
    except Exception as exc:
        log.debug("[Ensemble] SQLite model_performance warm start failed: %s", exc)


_warm_start_tracker()


def record_prediction_outcome(
    model_name: str,
    predicted_direction: str,
    actual_direction: str,
    symbol: str | None = None,
) -> bool:
    """
    Record a prediction outcome for dynamic weight adjustment.

    Call this after each bar closes with the actual price direction.

    Args:
        model_name:          "statistical" | "xgboost" | "lightgbm" | "lstm" | "logistic"
        predicted_direction: "UP" | "DOWN" | "NEUTRAL"
        actual_direction:    "UP" | "DOWN"
        symbol:              Optional ticker symbol for DB auditability
    """
    pred = str(predicted_direction or "").upper().strip()
    act = str(actual_direction or "").upper().strip()
    if pred not in ("UP", "DOWN") or act not in ("UP", "DOWN"):
        return False  # Don't penalise neutral or invalid predictions
    if model_name not in _tracker._history:
        return False
    predicted_up = pred == "UP"
    actual_up = act == "UP"
    _tracker.record(model_name, predicted_up, actual_up)
    _persist_prediction_outcome(model_name, pred, act, symbol=symbol)
    return True


def get_dynamic_weight_state() -> dict:
    """Return current dynamic-weight runtime snapshot for observability."""
    return {
        "effective_weights": {k: round(float(v), 4) for k, v in _last_effective_weights.items()},
        "multipliers": {k: round(float(v), 4) for k, v in _tracker.get_all_multipliers().items()},
        "accuracy": _tracker.get_accuracy_summary(),
        "guardrails": {
            "min_active_weight": _MIN_ACTIVE_WEIGHT,
            "max_active_weight": _MAX_ACTIVE_WEIGHT,
            "max_weight_step": _MAX_WEIGHT_STEP,
        },
    }


def _is_lightweight_mode() -> bool:
    """Enforce Render 512MB RAM cap: bypasses heavy ML model loading and inference in web mode."""
    return os.getenv("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes")


# ── Main Ensemble Functions ────────────────────────────────────────────────────

def predict_advanced(df: pd.DataFrame, symbol: str = "", offline: bool = False, force_refresh: bool = False) -> dict:
    """
    Run the full 4-model ensemble on the latest bar of df.

    Args:
        df:     OHLCV + indicators DataFrame (≥60 rows recommended)
        symbol: e.g. "BTC/USDT"
        offline: if True, skips live external sentiment calls
        force_refresh: if True, bypasses in-memory prediction cache
    """
    if df.empty or len(df) < 2:
        return _neutral("empty_df")

    # Fast candle-keyed cache lookup to prevent redundant multi-model inference on identical bar
    cache_key = None
    if symbol and not force_refresh and not df.empty and "close" in df.columns:
        try:
            last_ts = str(df["timestamp"].iloc[-1]) if "timestamp" in df.columns else str(df.index[-1])
            c_val = round(float(df["close"].iloc[-1]), 4)
            cache_key = f"{symbol}:{last_ts}:{c_val}:ensemble-v2"
            with _ENSEMBLE_CACHE_LOCK:
                if cache_key in _ENSEMBLE_PRED_CACHE:
                    return dict(_ENSEMBLE_PRED_CACHE[cache_key])
        except Exception:
            cache_key = None

    # ── 1. Statistical predictor ───────────────────────────────────────────
    stat_result = {"direction": "NEUTRAL", "confidence": 0.0}
    try:
        from agents.ai_engine.fallback_predictor import predict_ensemble
        stat_result = predict_ensemble(df)
    except Exception as exc:
        log.debug("[Ensemble] Statistical failed: %s", exc)

    if _is_lightweight_mode() or bool(os.environ.get("ML_SIDECAR_URL", "").strip()):
        # Check if remote ML sidecar (Box B) is configured and reachable
        ml_sidecar_url = os.environ.get("ML_SIDECAR_URL", "").strip()
        if ml_sidecar_url and os.environ.get("SERVICE_ROLE") != "ml_sidecar":
            try:
                import inspect
                from api.ml_client import infer_remote_sync
                sig = inspect.signature(infer_remote_sync)
                if "force_refresh" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    sidecar_pred = infer_remote_sync(symbol=symbol, df=df, force_refresh=force_refresh)
                else:
                    sidecar_pred = infer_remote_sync(symbol=symbol, df=df)
                if sidecar_pred and isinstance(sidecar_pred, dict) and "confidence" in sidecar_pred:
                    sidecar_pred["source"] = "ML_SIDECAR"
                    if cache_key is not None:
                        with _ENSEMBLE_CACHE_LOCK:
                            if len(_ENSEMBLE_PRED_CACHE) >= _ENSEMBLE_CACHE_MAX_ENTRIES:
                                _ENSEMBLE_PRED_CACHE.pop(next(iter(_ENSEMBLE_PRED_CACHE)))
                            _ENSEMBLE_PRED_CACHE[cache_key] = dict(sidecar_pred)
                    return sidecar_pred
            except Exception as sc_err:
                log.debug("[Ensemble] Remote ML sidecar fallback: %s", sc_err)

        # Render Free 512MB RAM cap: Bypass heavy ML model loading and inference in web mode
        direction = stat_result.get("direction", "NEUTRAL")
        conf = float(stat_result.get("confidence", 50.0))
        prob_up = float(stat_result.get("prob_up", 50.0 if direction != "DOWN" else 30.0))
        prob_down = float(stat_result.get("prob_down", 50.0 if direction != "UP" else 30.0))
        anomaly_tier = "CLEAN"
        is_vetoed = False
        try:
            from agents.ai_engine.anomaly_detector import get_anomaly_detector
            anomaly_res = get_anomaly_detector().score_row(df)
            anomaly_tier = anomaly_res.get("tier", "CLEAN")
            is_vetoed = bool(anomaly_res.get("is_vetoed", False))
            if is_vetoed:
                direction = "SKIP"
                conf = 0.0
        except Exception:
            pass
        res = {
            "direction": direction,
            "confidence": round(conf, 1),
            "raw_ensemble_score": conf,
            "calibrated_trade_win_probability": round(conf, 1),
            "calibrated_trade_win_prob": round(conf, 1),
            "prob_up": prob_up,
            "prob_down": prob_down,
            "model_contributions": {"statistical": 1.0, "xgboost": 0.0, "lightgbm": 0.0, "lstm": 0.0, "logistic": 0.0},
            "anomaly_tier": anomaly_tier,
            "is_vetoed": is_vetoed,
            "confidence_multiplier": 1.0,
            "consensus_multiplier": 1.0,
            "agreement_count": 1,
            "meta_learner_active": False,
            "meta_active": False,
            "calibration_active": False,
            "lightweight_mode": True,
            "source": "LOCAL_HEURISTIC",
            "trend_regime": "NEUTRAL",
            "volatility_regime": "NORMAL",
            "trend_score": 0.0,
            "volatility_score": 0.5,
            "model_votes": {
                "statistical": stat_result,
                "xgboost": {"direction": "NEUTRAL", "confidence": 0.0},
                "lightgbm": {"direction": "NEUTRAL", "confidence": 0.0},
                "lstm": {"direction": "NEUTRAL", "confidence": 0.0},
                "logistic": {"direction": "NEUTRAL", "confidence": 0.0},
            },
        }
        if cache_key is not None:
            with _ENSEMBLE_CACHE_LOCK:
                if len(_ENSEMBLE_PRED_CACHE) >= _ENSEMBLE_CACHE_MAX_ENTRIES:
                    _ENSEMBLE_PRED_CACHE.pop(next(iter(_ENSEMBLE_PRED_CACHE)))
                _ENSEMBLE_PRED_CACHE[cache_key] = dict(res)
        return res

    # ── 2. XGBoost predictor ───────────────────────────────────────────────
    xgb_result = {"direction": "NEUTRAL", "confidence": 0.0}
    xgb_fitted = False
    try:
        from agents.ai_engine.xgboost_model import get_xgb_predictor
        xgb = get_xgb_predictor()
        if xgb.is_fitted:
            xgb_result = xgb.predict_row(df)
            xgb_fitted = True
    except Exception as exc:
        log.debug("[Ensemble] XGBoost failed: %s", exc)

    # ── 3. LightGBM predictor ──────────────────────────────────────────────
    lgbm_result = {"direction": "NEUTRAL", "confidence": 0.0}
    lgbm_fitted = False
    try:
        from agents.ai_engine.lightgbm_model import get_lgbm_predictor
        lgbm = get_lgbm_predictor()
        if lgbm.is_fitted:
            lgbm_result = lgbm.predict_row(df)
            lgbm_fitted = True
    except Exception as exc:
        log.debug("[Ensemble] LightGBM failed: %s", exc)

    # 4. LSTM predictor
    #
    # The scaler comes from the training artifact, never from the live frame.
    # The old code z-scored the last window with `feat_mat.mean/std` computed
    # over the whole live frame, which is a second train/serve skew on top of
    # the absolute-price feature set, and it was gated on `>= 5` available
    # columns so a half-populated frame silently produced a garbage prediction.
    lstm_result = {"direction": "NEUTRAL", "confidence": 0.0, "prob_up": 50.0}
    lstm_fitted = False
    enable_torch = os.environ.get("ENABLE_PYTORCH_MODELS", "false").lower() in ("1", "true", "yes", "on")
    if enable_torch:
        try:
            import torch
            from agents.ai_engine.lstm_model import get_lstm_model
            from agents.ai_engine.trainer import (
                FEATURE_COLS,
                FEATURE_SET_VERSION,
                add_scale_free_features,
                build_sequence_windows,
                load_persisted_scaler,
            )
            model_path = "models/best_model.pt"
            if os.path.exists(model_path):
                scaler = load_persisted_scaler("models/scaler_params.json", FEATURE_COLS)
                if scaler is None:
                    log.debug(
                        "[Ensemble] LSTM skipped: no scaler artifact matching %s",
                        FEATURE_SET_VERSION,
                    )
                else:
                    seq_length = int(scaler.get("seq_length") or 60)
                    enriched = add_scale_free_features(df)
                    available_cols = [c for c in FEATURE_COLS if c in enriched.columns]
                    if available_cols != list(FEATURE_COLS):
                        log.debug(
                            "[Ensemble] LSTM skipped: frame produced %d/%d %s features",
                            len(available_cols), len(FEATURE_COLS), FEATURE_SET_VERSION,
                        )
                    elif len(enriched) >= seq_length + 1:
                        X_seq, _, _ = build_sequence_windows(
                            enriched,
                            seq_length=seq_length,
                            feature_cols=FEATURE_COLS,
                            scaler_params=scaler,
                            normalize=True,
                        )
                        if len(X_seq) > 0:
                            model = get_lstm_model(
                                input_size=len(FEATURE_COLS), model_path=model_path
                            )
                            if model is not None:
                                lstm_result = model.predict(
                                    torch.FloatTensor(X_seq[-1:])
                                )
                                lstm_fitted = True
        except Exception as exc:
            log.debug("[Ensemble] LSTM failed: %s", exc)

    # ── 4b. Logistic Regression Baseline (Linear Anchor) ───────────────────
    logit_result = {"direction": "NEUTRAL", "confidence": 0.0, "prob_up": 50.0}
    logit_fitted = False
    try:
        from agents.ai_engine.logistic_baseline import get_logistic_predictor
        logit = get_logistic_predictor()
        logit_result = logit.predict_row(df)
        logit_fitted = logit.is_fitted
    except Exception as exc:
        log.debug("[Ensemble] Logistic baseline failed: %s", exc)

    # ── 5. Two-Axis Market Regime Classification ───────────────────────────
    try:
        from agents.feature_engine.regime_classifier import detect_two_axis_regime
        regime_res = detect_two_axis_regime(df)
    except Exception as exc:
        log.debug("[Ensemble] Two-Axis Regime failed: %s", exc)
        from agents.feature_engine.regime_classifier import (
            TwoAxisRegimeResult, TrendRegime, VolatilityRegime
        )
        from agents.feature_engine.regime_detector import MarketRegime
        regime_res = TwoAxisRegimeResult(
            trend_regime=TrendRegime.RANGING,
            trend_score=0.0,
            volatility_regime=VolatilityRegime.NORMAL,
            volatility_score=0.5,
            legacy_regime=MarketRegime.RANGING,
        )

    # ── 5b. Graduated Market Anomaly Detection ─────────────────────────────
    try:
        from agents.ai_engine.anomaly_detector import get_anomaly_detector
        anom_res = get_anomaly_detector().score_row(df)
    except Exception as exc:
        log.debug("[Ensemble] Anomaly detector failed: %s", exc)
        anom_res = {
            "tier": "CLEAN",
            "anomaly_score": 0.10,
            "confidence_multiplier": 1.0,
            "is_vetoed": False,
            "reason": "fallback_clean",
            "anomaly_features": {},
        }

    # ── 5c. Sentiment adjustment ───────────────────────────────────────────
    sentiment_result = {}
    sentiment_adj = 0.0
    is_crypto = _is_crypto_symbol(symbol)
    if is_crypto and symbol and not offline:
        try:
            from agents.ai_engine.crypto_sentiment import (
                get_fear_greed_index, sentiment_to_confidence_adjustment
            )
            fg = get_fear_greed_index()
            sentiment_adj = sentiment_to_confidence_adjustment(fg)
            sentiment_result = fg if isinstance(fg, dict) else {"value": fg}
        except Exception:
            pass

    # ── 6. Compute dynamic weights (Fail-Closed ML Promotion Gate) ─────────
    multipliers = _tracker.get_all_multipliers()
    ml_gate = _get_cached_ml_gate()
    ml_mult = float(ml_gate.get("ml_weight", 0.0)) if ml_gate.get("approved") else 0.0

    raw_weights = {}
    raw_weights["statistical"] = _BASE_WEIGHTS["statistical"] * multipliers.get("statistical", 1.0)
    raw_weights["xgboost"]     = (_BASE_WEIGHTS["xgboost"]  * multipliers.get("xgboost", 1.0)  * ml_mult) if xgb_fitted  else 0.0
    raw_weights["lightgbm"]    = (_BASE_WEIGHTS["lightgbm"] * multipliers.get("lightgbm", 1.0) * ml_mult) if lgbm_fitted else 0.0
    raw_weights["lstm"]        = (_BASE_WEIGHTS["lstm"]     * multipliers.get("lstm", 1.0)     * ml_mult) if lstm_fitted else 0.0
    raw_weights["logistic"]    = (_BASE_WEIGHTS["logistic"] * multipliers.get("logistic", 1.0) * ml_mult) if logit_fitted else 0.0

    global _last_effective_weights
    weights = _guardrailed_normalize_weights(raw_weights, previous_weights=_last_effective_weights)
    if ml_mult == 0.0:
        weights = {"statistical": 1.0, "xgboost": 0.0, "lightgbm": 0.0, "lstm": 0.0, "logistic": 0.0}
    _last_effective_weights = dict(weights)

    # ── 7. Signed confidence scores ────────────────────────────────────────
    def _signed(result: dict) -> float:
        d = result.get("direction", "NEUTRAL")
        c = float(result.get("confidence", 0.0))
        if d == "UP":
            return c
        elif d == "DOWN":
            return -c
        return 0.0

    signed_scores = {
        "statistical": _signed(stat_result),
        "xgboost":     _signed(xgb_result),
        "lightgbm":    _signed(lgbm_result),
        "lstm":        _signed(lstm_result),
        "logistic":    _signed(logit_result),
    }

    # Fallback weighted score
    fallback_weighted_score = sum(signed_scores[k] * weights.get(k, 0.0) for k in weights)
    fallback_weighted_score += sentiment_adj

    # ── 8. Stacking Meta-Learner with Interaction Features ──────────────────
    meta_active = False
    calib_active = False
    meta_prob_up = 50.0
    cal_prob_up: float | None = None

    # Option B Fail-Safe: Stack whenever ML promotion gate passes AND core tabular + linear models are active
    # (LSTM stays optional because Box B sets ENABLE_PYTORCH_MODELS=false).
    if ml_mult > 0.0 and xgb_fitted and lgbm_fitted and logit_fitted:
        try:
            from agents.ai_engine.meta_learner import build_meta_feature_vector, get_meta_learner
            meta = get_meta_learner()
            if meta.is_fitted and not getattr(meta, "is_degenerate", lambda: False)():
                stat_prob_up = float(stat_result.get("prob_up", 50.0))
                xgb_p = float(xgb_result.get("prob_up", 50.0)) / 100.0
                lgb_p = float(lgbm_result.get("prob_up", 50.0)) / 100.0
                lst_p = float(lstm_result.get("prob_up", 50.0)) / 100.0 if lstm_fitted else 0.5
                log_p = float(logit_result.get("prob_up", 50.0)) / 100.0
                sta_p = stat_prob_up / 100.0

                adx_val = float(df.iloc[-1].get(f"ADX_{settings.ADX_PERIOD}", 20.0)) if f"ADX_{settings.ADX_PERIOD}" in df.columns else 20.0
                atr_val = float(df.iloc[-1].get(f"ATR_{settings.ATR_PERIOD}", 1.0)) if f"ATR_{settings.ATR_PERIOD}" in df.columns else 1.0
                close_val = max(float(df.iloc[-1]["close"]), 1.0)
                atr_pct = atr_val / close_val

                X_meta = build_meta_feature_vector(
                    xgb_prob=xgb_p,
                    lgbm_prob=lgb_p,
                    lstm_prob=lst_p,
                    logit_prob=log_p,
                    stat_score=sta_p,
                    trend_score=regime_res.trend_score,
                    volatility_score=regime_res.volatility_score,
                    adx=adx_val,
                    atr_pct=atr_pct,
                )
                pred_meta = meta.predict_meta(X_meta)
                if pred_meta.get("meta_active", False):
                    meta_prob_up = pred_meta["meta_prob_up"]
                    meta_active = True

                    # Independent Sigmoid Calibration (Phase 4) with degeneracy guard
                    try:
                        from agents.ai_engine.calibrator import get_calibrator
                        calib = get_calibrator()
                        if calib.is_fitted and not getattr(calib, "is_degenerate", lambda: False)():
                            cal_prob_up = float(calib.calibrate(X_meta)[0])
                            calib_active = True
                    except Exception:
                        pass
        except Exception as _meta_exc:
            log.debug("[Ensemble] Meta-learner error, falling back to dynamic weights: %s", _meta_exc)

    # If meta-learner was active, derive raw_weighted_score from meta_prob_up
    if meta_active:
        raw_weighted_score = (meta_prob_up - 50.0) * 2.0
    else:
        raw_weighted_score = fallback_weighted_score

    # ── 9. Consensus boosting ──────────────────────────────────────────────
    active_results = [stat_result]
    if xgb_fitted:
        active_results.append(xgb_result)
    if lgbm_fitted:
        active_results.append(lgbm_result)
    if lstm_fitted:
        active_results.append(lstm_result)
    if logit_fitted:
        active_results.append(logit_result)

    n_active = len(active_results)
    directions = [r.get("direction", "NEUTRAL") for r in active_results]
    up_votes   = directions.count("UP")
    down_votes = directions.count("DOWN")
    # Count votes aligned with the winning directional side (never opposite-side max)
    if raw_weighted_score > 5:
        agreement = up_votes
    elif raw_weighted_score < -5:
        agreement = down_votes
    else:
        agreement = directions.count("NEUTRAL")

    if n_active >= 4 and agreement == n_active:
        consensus_mult = 1.20
    elif n_active >= 3 and agreement >= n_active - 1:
        consensus_mult = 1.10
    elif agreement <= 1 and n_active >= 3:
        consensus_mult = 0.70
    else:
        consensus_mult = 1.00

    raw_ensemble_score = min(abs(raw_weighted_score) * consensus_mult, 100.0)

    # ── 10. Direction and Calibrated Trade Win Probability ──────────────────
    if raw_weighted_score > 5:
        direction = "UP"
        prob_up   = 50 + raw_ensemble_score / 2
        prob_down = 50 - raw_ensemble_score / 2
    elif raw_weighted_score < -5:
        direction = "DOWN"
        prob_down = 50 + raw_ensemble_score / 2
        prob_up   = 50 - raw_ensemble_score / 2
    else:
        direction = "NEUTRAL"
        prob_up = prob_down = 50.0
        raw_ensemble_score = 0.0

    # Align calibrated trade win probability with predicted direction (UP -> p_up, DOWN -> 1 - p_up)
    if calib_active and cal_prob_up is not None:
        if direction == "UP":
            calibrated_trade_win_prob = round(cal_prob_up * 100.0, 1)
        elif direction == "DOWN":
            calibrated_trade_win_prob = round((1.0 - cal_prob_up) * 100.0, 1)
        else:
            calibrated_trade_win_prob = 50.0
    else:
        calibrated_trade_win_prob = round(50.0 + (raw_ensemble_score / 2.0) * 0.72, 1)

    # ── 11. Anomaly Tier Application (Phase 1) ─────────────────────────────
    is_vetoed = anom_res.get("is_vetoed", False)
    anomaly_tier = anom_res.get("tier", "CLEAN")
    confidence_multiplier = anom_res.get("confidence_multiplier", 1.0)

    if is_vetoed:
        direction = "SKIP"
        final_confidence = 0.0
        calibrated_trade_win_prob = 50.0
    else:
        final_confidence = min(raw_ensemble_score * confidence_multiplier, 100.0)

    model_votes = {
        "statistical": stat_result,
        "xgboost":     xgb_result  if xgb_fitted  else None,
        "lightgbm":    lgbm_result if lgbm_fitted  else None,
        "lstm":        lstm_result if lstm_fitted  else None,
        "logistic":    logit_result if logit_fitted else None,
    }

    result = {
        "direction":                        direction,
        "confidence":                       round(final_confidence, 1),
        "raw_ensemble_score":               round(raw_ensemble_score, 1),
        "calibrated_trade_win_probability": round(calibrated_trade_win_prob, 1),
        "prob_up":                          round(max(0, min(100, prob_up)), 1),
        "prob_down":                        round(max(0, min(100, prob_down)), 1),
        "method":                           "ensemble_v2" if meta_active else "ensemble_advanced_fallback",
        "trend_regime":                     regime_res.trend_regime.value,
        "trend_score":                      round(regime_res.trend_score, 3),
        "volatility_regime":                regime_res.volatility_regime.value,
        "volatility_score":                 round(regime_res.volatility_score, 3),
        "legacy_regime":                    regime_res.legacy_regime.value,
        "anomaly_tier":                     anomaly_tier,
        "is_vetoed":                        is_vetoed,
        "meta_active":                      meta_active,
        "calibration_active":               calib_active,
        "model_votes":                      model_votes,
        "sentiment":                        sentiment_result,
        "ensemble_agreement":               agreement,
        "n_active_models":                  n_active,
        "dynamic_weights":                  {k: round(v, 3) for k, v in weights.items()},
        "signed_scores":                    {k: round(v, 1) for k, v in signed_scores.items()},
        "sentiment_adj":                    round(sentiment_adj, 1),
        "model_accuracy":                   _tracker.get_accuracy_summary(),
        "ml_gate":                          ml_gate,
        "source":                           "ML_ENSEMBLE" if ml_mult > 0.0 else "STATISTICAL_ML_GATED",
    }

    # ── 12. Shadow Mode Logging (Phase 5) ──────────────────────────────────
    if symbol and not offline:
        try:
            from agents.ai_engine.shadow_evaluator import get_shadow_evaluator
            v1_mock = {"direction": "UP" if raw_weighted_score > 5 else ("DOWN" if raw_weighted_score < -5 else "NEUTRAL"), "confidence": raw_ensemble_score}
            get_shadow_evaluator().record_shadow_signal(symbol=symbol, v1_result=v1_mock, v2_result=result)
        except Exception:
            pass

    if cache_key is not None:
        with _ENSEMBLE_CACHE_LOCK:
            if len(_ENSEMBLE_PRED_CACHE) >= _ENSEMBLE_CACHE_MAX_ENTRIES:
                _ENSEMBLE_PRED_CACHE.pop(next(iter(_ENSEMBLE_PRED_CACHE)))
            _ENSEMBLE_PRED_CACHE[cache_key] = dict(result)

    return result


def predict_batch_ensemble(df: pd.DataFrame, symbol: str = "", offline: bool = False) -> pd.Series:
    """
    Generate ensemble confidence scores for all rows in df.

    Returns a Series of confidence scores (0-100):
      >50 = bullish bias
      <50 = bearish bias
      ~50 = neutral / no conviction

    Used as ai_confidence in signal_generator.
    Runs XGBoost + LightGBM batch (fast O(n)) + statistical batch.
    LSTM is skipped in batch mode (too slow for large datasets).
    """
    n = len(df)
    if n == 0:
        return pd.Series(dtype=float)

    # ── Statistical batch ──────────────────────────────────────────────────
    try:
        from agents.ai_engine.fallback_predictor import predict_batch
        stat_conf = predict_batch(df).values.astype(float)
    except Exception:
        stat_conf = np.full(n, 50.0)

    if _is_lightweight_mode():
        # Render Free 512MB RAM cap: Return fast statistical batch scores, avoid loading XGB/LGBM/Torch
        return pd.Series(stat_conf, index=df.index, dtype=float)

    # ── XGBoost batch ──────────────────────────────────────────────────────
    xgb_conf   = np.full(n, 50.0)
    xgb_fitted = False
    try:
        from agents.ai_engine.xgboost_model import get_xgb_predictor
        xgb = get_xgb_predictor()
        if xgb.is_fitted:
            xgb_conf   = xgb.predict_batch(df).values.astype(float)
            xgb_fitted = True
    except Exception as exc:
        log.debug("[Ensemble batch] XGBoost failed: %s", exc)

    # ── LightGBM batch ─────────────────────────────────────────────────────
    lgbm_conf   = np.full(n, 50.0)
    lgbm_fitted = False
    try:
        from agents.ai_engine.lightgbm_model import get_lgbm_predictor
        lgbm = get_lgbm_predictor()
        if lgbm.is_fitted:
            lgbm_conf   = lgbm.predict_batch(df).values.astype(float)
            lgbm_fitted = True
    except Exception as exc:
        log.debug("[Ensemble batch] LightGBM failed: %s", exc)

    # ── Logistic Baseline batch ───────────────────────────────────────────
    logit_conf   = np.full(n, 50.0)
    logit_fitted = False
    try:
        from agents.ai_engine.logistic_baseline import get_logistic_predictor
        logit = get_logistic_predictor()
        logit_conf = logit.predict_batch(df).values.astype(float)
        logit_fitted = logit.is_fitted
    except Exception as exc:
        log.debug("[Ensemble batch] Logistic baseline failed: %s", exc)

    # ── Dynamic weights for batch (Fail-Closed ML Promotion Gate) ──────────
    multipliers = _tracker.get_all_multipliers()
    ml_gate = _get_cached_ml_gate()
    ml_mult = float(ml_gate.get("ml_weight", 0.0)) if ml_gate.get("approved") else 0.0

    stat_w  = _BASE_WEIGHTS["statistical"] * multipliers.get("statistical", 1.0)
    xgb_w   = (_BASE_WEIGHTS["xgboost"]  * multipliers.get("xgboost", 1.0)  * ml_mult) if xgb_fitted  else 0.0
    lgbm_w  = (_BASE_WEIGHTS["lightgbm"] * multipliers.get("lightgbm", 1.0) * ml_mult) if lgbm_fitted else 0.0
    logit_w = (_BASE_WEIGHTS["logistic"] * multipliers.get("logistic", 1.0) * ml_mult) if logit_fitted else 0.0

    global _last_effective_weights
    weight_map = _guardrailed_normalize_weights(
        {
            "statistical": stat_w,
            "xgboost": xgb_w,
            "lightgbm": lgbm_w,
            "lstm": 0.0,
            "logistic": logit_w,
        },
        previous_weights=_last_effective_weights,
    )
    if ml_mult == 0.0:
        weight_map = {"statistical": 1.0, "xgboost": 0.0, "lightgbm": 0.0, "lstm": 0.0, "logistic": 0.0}
    _last_effective_weights = dict(weight_map)

    # Weighted blend
    blended = (
        stat_conf * weight_map.get("statistical", 0.0) +
        xgb_conf  * weight_map.get("xgboost", 0.0) +
        lgbm_conf * weight_map.get("lightgbm", 0.0) +
        logit_conf * weight_map.get("logistic", 0.0)
    )

    # ── Sentiment flat-shift ───────────────────────────────────────────────
    is_crypto = _is_crypto_symbol(symbol)
    if is_crypto and symbol and not offline:
        try:
            from agents.ai_engine.crypto_sentiment import (
                get_fear_greed_index, sentiment_to_confidence_adjustment
            )
            fg  = get_fear_greed_index()
            adj = sentiment_to_confidence_adjustment(fg)
            blended = blended + adj
        except Exception:
            pass

    blended = np.clip(blended, 5.0, 95.0)
    return pd.Series(blended.round(1), index=df.index, name="ensemble_confidence")


# ── Helpers ────────────────────────────────────────────────────────────────────

def _is_crypto_symbol(symbol: str) -> bool:
    """Return True if symbol looks like a crypto trading pair."""
    upper = symbol.upper()
    return any(tok in upper for tok in _CRYPTO_SYMBOLS)


def _neutral(reason: str) -> dict:
    return {
        "direction":          "NEUTRAL",
        "confidence":         0.0,
        "prob_up":            50.0,
        "prob_down":          50.0,
        "method":             f"ensemble_advanced_{reason}",
        "model_votes":        {},
        "sentiment":          {},
        "ensemble_agreement": 0,
        "n_active_models":    0,
        "dynamic_weights":    {},
        "signed_scores":      {},
        "sentiment_adj":      0.0,
        "model_accuracy":     {},
        "lightweight_mode":   _is_lightweight_mode(),
    }


# ── Lazy import for os (used in LSTM path check) ───────────────────────────────
import os


ML_BATCH_HEARTBEAT_KEY = "ml_batch_heartbeat:v1"
_BATCH_HB_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_BATCH_HB_CACHE_TTL_SEC = 30.0


def _load_batch_ml_heartbeat() -> dict[str, Any] | None:
    """Read GitHub Actions batch ML heartbeat from runtime_state with a 30s memory cache."""
    import time as _time

    now_mono = _time.monotonic()
    if (now_mono - float(_BATCH_HB_CACHE["ts"])) < _BATCH_HB_CACHE_TTL_SEC:
        cached = _BATCH_HB_CACHE["data"]
        return dict(cached) if isinstance(cached, dict) else None
    try:
        from db.runtime_state import get_runtime_state

        hb = get_runtime_state(ML_BATCH_HEARTBEAT_KEY)
        _BATCH_HB_CACHE["ts"] = now_mono
        _BATCH_HB_CACHE["data"] = dict(hb) if isinstance(hb, dict) else None
        return dict(hb) if isinstance(hb, dict) else None
    except Exception:
        _BATCH_HB_CACHE["ts"] = now_mono
        _BATCH_HB_CACHE["data"] = None
        return None


def _evaluate_batch_ml_status(now_ts_iso: str) -> dict[str, Any]:
    """Summarize freshness and model counts of the GitHub Actions batch ML worker."""
    import time as _time

    hb = _load_batch_ml_heartbeat()
    if not isinstance(hb, dict):
        return {"active": False, "status": "MISSING", "age_minutes": None, "heartbeat": None}
    updated_ts = float(hb.get("updated_ts") or 0.0)
    ttl_sec = max(300.0, min(float(hb.get("freshness_ttl_sec") or 14400.0), 86400.0))
    age_sec = max(0.0, _time.time() - updated_ts) if updated_ts > 0 else float("inf")
    is_fresh = hb.get("status") in ("OK", "SKIPPED") and age_sec <= ttl_sec
    return {
        "active": bool(is_fresh),
        "status": str(hb.get("status") or "UNKNOWN"),
        "age_minutes": round(age_sec / 60.0, 1) if updated_ts > 0 else None,
        "heartbeat": hb,
        "checked_at": now_ts_iso,
    }


def get_model_status() -> dict:
    """Return status of all models in the ensemble, distinguishing lightweight baseline from full execution."""
    from datetime import datetime, timezone
    now_ts = datetime.now(timezone.utc).isoformat()

    sidecar_meta: dict[str, Any] = {
        "sidecar_active": False,
        "sidecar_configured": False,
        "sidecar_reachable": False,
        "sidecar_models_ready": False,
        "sidecar_error": None,
        "sidecar_last_checked": None,
    }
    ml_sidecar_url = os.environ.get("ML_SIDECAR_URL", "").strip()
    if ml_sidecar_url and os.environ.get("SERVICE_ROLE") != "ml_sidecar":
        sidecar_meta["sidecar_configured"] = True
        last_infer_at = None
        try:
            from api.ml_client import get_ml_sidecar_diagnostics, probe_sidecar_health_sync
            probe = probe_sidecar_health_sync()
            diag = get_ml_sidecar_diagnostics()
            last_infer_at = diag.get("last_inference_at")
            reachable = bool(probe.get("reachable", False))
            models_ready = bool(probe.get("models_ready", False))
            probe_err = probe.get("probe_error")
            sidecar_meta.update({
                "sidecar_reachable": reachable,
                "sidecar_models_ready": models_ready,
                "sidecar_last_checked": probe.get("checked_at"),
                "sidecar_error": probe_err or ("models_warming" if reachable and not models_ready else None),
            })
            if reachable and models_ready:
                remote_models = probe.get("models") if isinstance(probe.get("models"), dict) else {}
                xgb_ok = bool(remote_models.get("xgboost", False))
                lgbm_ok = bool(remote_models.get("lightgbm", False))
                lstm_ok = bool(remote_models.get("lstm", False))
                logit_ok = bool(remote_models.get("logistic", False))
                meta_ok = bool(remote_models.get("meta_learner", False))
                calib_ok = bool(remote_models.get("calibrator", False))
                fitted_count = sum([xgb_ok, lgbm_ok, lstm_ok, logit_ok])
                active_names = [
                    nm for nm, ok in (
                        ("XGBoost", xgb_ok),
                        ("LightGBM", lgbm_ok),
                        ("LSTM", lstm_ok),
                        ("Logistic", logit_ok),
                    ) if ok
                ]
                if meta_ok:
                    active_names.append("Meta-Learner")
                label = ", ".join(active_names) if active_names else "no ML models fitted"
                return {
                    "mode": f"ML Sidecar Ensemble ({' + '.join(active_names)})" if active_names else "ML Sidecar (No ML models active)",
                    "active_inference_mode": "ML_SIDECAR_ENSEMBLE",
                    "fitted_count": fitted_count,
                    "executing_in_memory": fitted_count > 0,
                    "total_ml_models": 4,
                    "statistical_heuristic": fitted_count == 0,
                    "xgboost_fitted": xgb_ok,
                    "lightgbm_fitted": lgbm_ok,
                    "lstm_fitted": lstm_ok,
                    "logistic_fitted": logit_ok,
                    "meta_learner_fitted": meta_ok,
                    "calibrator_fitted": calib_ok,
                    "calibration_status": {
                        "calibrated": calib_ok,
                        "method": "Sigmoid Scaling (Platt)" if calib_ok else "None",
                    },
                    "model_availability": {
                        "xgboost": xgb_ok,
                        "lightgbm": lgbm_ok,
                        "lstm": lstm_ok,
                        "logistic": logit_ok,
                        "meta_learner": meta_ok,
                        "calibrator": calib_ok,
                    },
                    "models_executing": {
                        "xgboost": xgb_ok,
                        "lightgbm": lgbm_ok,
                        "lstm": lstm_ok,
                        "logistic": logit_ok,
                        "meta_learner": meta_ok,
                        "calibrator": calib_ok,
                    },
                    "badge_text": f"AI Engine: Dedicated Sidecar ({label}, {fitted_count}/4 ML Active)",
                    "badge_short": f"🧠 AI: Hybrid ({fitted_count}/4 ML)",
                    "lightweight_mode": _is_lightweight_mode(),
                    "sidecar_active": True,
                    "sidecar_configured": True,
                    "sidecar_reachable": True,
                    "sidecar_models_ready": True,
                    "sidecar_error": None,
                    "sidecar_last_checked": probe.get("checked_at"),
                    "last_inference": last_infer_at,
                }
        except Exception as sc_err:
            sidecar_meta["sidecar_error"] = f"{type(sc_err).__name__}: {sc_err}"[:120]

    nse_enabled = True
    try:
        from agents.execution.market_control import is_market_enabled
        nse_enabled = is_market_enabled("NSE")
    except Exception:
        nse_enabled = True

    if _is_lightweight_mode() or not nse_enabled:
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        models_dir = os.path.join(base_dir, "models")

        def _has_model(fname: str) -> bool:
            return os.path.exists(os.path.join("models", fname)) or os.path.exists(os.path.join(models_dir, fname))

        xgb_disk = _has_model("xgb_model.pkl")
        lgbm_disk = _has_model("lgbm_model.pkl")
        lstm_disk = _has_model("best_model.pt")
        logit_disk = _has_model("logistic_model.pkl")
        meta_disk = _has_model("meta_learner.pkl")
        calib_disk = _has_model("calibrator.pkl")

        is_lw = _is_lightweight_mode()
        batch_ml = _evaluate_batch_ml_status(now_ts)
        batch_hb = batch_ml.get("heartbeat") or {}
        batch_fitted = sum(1 for v in (batch_hb.get("models_fitted") or {}).values() if v) if isinstance(batch_hb.get("models_fitted"), dict) else 0
        if not is_lw and not nse_enabled:
            mode = "NSE Paused (ML Standby — RAM Saved)"
            active_inf_mode = "NSE_PAUSED_STANDBY"
            badge_short = "⏸ NSE Off • ML Standby"
            badge_text = "AI Engine: NSE Disabled in Admin (ML Standby to save RAM)"
            last_inf_val = None
            calib_exec = False
        elif batch_ml["active"]:
            age_min = batch_ml.get("age_minutes")
            age_lbl = f"{int(round(age_min))}m ago" if age_min is not None else "fresh"
            if batch_ml["status"] == "OK" and int(batch_hb.get("scored_count") or 0) > 0:
                mode = f"GitHub Actions Batch ML ({batch_fitted} models, {age_lbl})"
                active_inf_mode = "GITHUB_ACTIONS_BATCH_ML"
                badge_short = f"🧠 GA ML • {int(round(age_min))}m" if age_min is not None else "🧠 GA Batch ML"
                badge_text = f"AI Engine: GitHub Actions Batch ML (updated {age_lbl}, {batch_fitted} models)"
            else:
                mode = f"GitHub Actions Batch ML (standby, {age_lbl})"
                active_inf_mode = "GITHUB_ACTIONS_BATCH_ML"
                badge_short = "🧠 GA ML Standby"
                badge_text = f"AI Engine: GitHub Actions Batch ML ready (last check {age_lbl})"
            last_inf_val = batch_hb.get("updated_at") or now_ts
            calib_exec = calib_disk
        else:
            mode = "Lightweight Mode (Statistical Heuristic + Calibrator)" if calib_disk else "Lightweight Mode (Statistical Heuristic)"
            active_inf_mode = "LIGHTWEIGHT_BASELINE"
            badge_short = "⚡ Lightweight • Calibrated" if calib_disk else "⚡ Lightweight Mode"
            badge_text = f"AI Engine: {mode}"
            if sidecar_meta["sidecar_configured"]:
                sc_err = sidecar_meta["sidecar_error"] or "unreachable"
                badge_text = f"AI Engine: Lightweight Baseline (Sidecar offline: {sc_err})"
                badge_short = "⚡ Sidecar Offline"
            last_inf_val = now_ts
            calib_exec = calib_disk

        return {
            "mode": mode,
            "active_inference_mode": active_inf_mode,
            "fitted_count": max(sum([xgb_disk, lgbm_disk, lstm_disk, logit_disk]), batch_fitted if batch_ml["active"] else 0),
            "executing_in_memory": False,
            "batch_ml_active": bool(batch_ml["active"]),
            "batch_ml": {
                "active": bool(batch_ml["active"]),
                "status": batch_ml["status"],
                "age_minutes": batch_ml.get("age_minutes"),
                "updated_at": batch_hb.get("updated_at"),
                "bundle_version": batch_hb.get("bundle_version"),
                "scored_count": int(batch_hb.get("scored_count") or 0),
                "source": batch_hb.get("source") or "github_actions_ml",
            },
            "total_ml_models": 4,
            "statistical_heuristic": True,
            "xgboost_fitted": xgb_disk,
            "lightgbm_fitted": lgbm_disk,
            "lstm_fitted": lstm_disk,
            "logistic_fitted": logit_disk,
            "meta_learner_fitted": meta_disk,
            "calibrator_fitted": calib_disk,
            "calibration_status": {
                "calibrated": calib_disk,
                "method": "Sigmoid Scaling" if calib_disk else "None",
            },
            "model_availability": {
                "xgboost": xgb_disk,
                "lightgbm": lgbm_disk,
                "lstm": lstm_disk,
                "logistic": logit_disk,
                "meta_learner": meta_disk,
                "calibrator": calib_disk,
            },
            "models_executing": {
                "xgboost": False,
                "lightgbm": False,
                "lstm": False,
                "logistic": False,
                "meta_learner": False,
                "calibrator": calib_exec,
            },
            "badge_text": badge_text,
            "badge_short": badge_short,
            "lightweight_mode": is_lw,
            "nse_paused": not nse_enabled,
            **sidecar_meta,
            "last_inference": last_inf_val,
        }

    xgb_fitted = False
    try:
        from agents.ai_engine.xgboost_model import get_xgb_predictor
        xgb = get_xgb_predictor()
        xgb_fitted = bool(getattr(xgb, "is_fitted", False))
    except Exception:
        pass

    lgbm_fitted = False
    try:
        from agents.ai_engine.lightgbm_model import get_lgbm_predictor
        lgbm = get_lgbm_predictor()
        lgbm_fitted = bool(getattr(lgbm, "is_fitted", False))
    except Exception:
        pass

    lstm_fitted = False
    try:
        from agents.ai_engine.lstm_model import is_lstm_available
        lstm_fitted = is_lstm_available(model_path="models/best_model.pt", input_size=13)
    except Exception:
        pass

    logit_fitted = False
    try:
        from agents.ai_engine.logistic_baseline import get_logistic_predictor
        logit = get_logistic_predictor()
        logit_fitted = bool(getattr(logit, "is_fitted", False))
    except Exception:
        pass

    meta_fitted = False
    try:
        from agents.ai_engine.meta_learner import get_meta_learner
        meta = get_meta_learner()
        meta_fitted = bool(getattr(meta, "is_fitted", False))
    except Exception:
        pass

    calib_fitted = False
    try:
        from agents.ai_engine.calibrator import get_calibrator
        calib = get_calibrator()
        calib_fitted = bool(getattr(calib, "is_fitted", False))
    except Exception:
        pass

    fitted_count = sum([xgb_fitted, lgbm_fitted, lstm_fitted, logit_fitted])
    total_ml = 4

    if fitted_count == total_ml and calib_fitted:
        mode = "Ensemble V2 (4/4 ML + Calibrated)"
        badge_short = "🧠 Ensemble 4/4 • Calibrated"
    elif fitted_count == total_ml:
        mode = "Ensemble V2 (4/4 ML Fitted)"
        badge_short = "🧠 Ensemble (4/4 ML)"
    elif fitted_count > 0:
        mode = f"Hybrid Ensemble ({fitted_count}/{total_ml} ML fitted)"
        badge_short = f"🧠 AI: Hybrid ({fitted_count}/{total_ml} ML)"
    else:
        mode = "Statistical Heuristic (0/4 models fitted)"
        badge_short = "🧠 AI: Heuristic (0/4 ML)"

    from datetime import datetime, timezone
    now_ts = datetime.now(timezone.utc).isoformat()
    return {
        "mode": mode,
        "active_inference_mode": "FULL_ENSEMBLE",
        "fitted_count": fitted_count,
        "executing_in_memory": True,
        "total_ml_models": total_ml,
        "statistical_heuristic": True,
        "xgboost_fitted": xgb_fitted,
        "lightgbm_fitted": lgbm_fitted,
        "lstm_fitted": lstm_fitted,
        "logistic_fitted": logit_fitted,
        "meta_learner_fitted": meta_fitted,
        "calibrator_fitted": calib_fitted,
        "calibration_status": {
            "calibrated": calib_fitted,
            "method": "Sigmoid Scaling" if calib_fitted else "None",
        },
        "model_availability": {
            "xgboost": xgb_fitted,
            "lightgbm": lgbm_fitted,
            "lstm": lstm_fitted,
            "logistic": logit_fitted,
            "meta_learner": meta_fitted,
            "calibrator": calib_fitted,
        },
        "models_executing": {
            "xgboost": xgb_fitted,
            "lightgbm": lgbm_fitted,
            "lstm": lstm_fitted,
            "logistic": logit_fitted,
            "meta_learner": meta_fitted,
            "calibrator": calib_fitted,
        },
        "badge_text": f"AI Engine: {mode}",
        "badge_short": badge_short,
        "lightweight_mode": False,
        "last_inference": now_ts,
    }
