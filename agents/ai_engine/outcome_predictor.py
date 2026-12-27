"""
Outcome-Based Multi-Barrier Predictor & Probability Calibration Engine (Paper-Only).

Predicts actual trade outcomes instead of raw next-bar price direction:
  - P(TP1 before SL)
  - P(TP2 before SL)
  - P(TP3 before SL)
  - P(SL first)
  - Expected Net R (after estimated round-trip costs)

Design safeguards:
  - Orthogonal 5-family feature design (`trend`, `momentum`, `volatility`, `flow`, `context`)
    so correlated indicators never masquerade as 5 independent votes.
  - Missing flow / cross-market features stay `NaN` with explicit `has_flow` /
    `has_cross_market` availability masks (never coerced to 0.0).
  - Strictly chronological `TimeSeriesSplit(gap=embargo_bars)` validation.
  - `CalibratedClassifierCV(FrozenEstimator(...), method="sigmoid", ensemble=False)`
    fit on an independent chronological holdout slice.
  - Hard Brier Skill Score gate (`1 - brier / base_rate_brier > 0`): fails closed
    to `ML_GATED_UNVALIDATED` (`None` probabilities) whenever a model cannot beat
    constant base-rate climatology out of sample.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)

ORTHOGONAL_FEATURE_FAMILIES: Dict[str, List[str]] = {
    "trend": ["ema20_50_spread", "ema50_200_spread", "adx_norm"],
    "momentum": ["rsi_norm", "macd_hist_pct", "ret5_z"],
    "volatility": ["atr_pct", "bb_width_pct", "wick_ratio"],
    "flow": ["vol_z", "cvd_delta_norm", "funding_rate_bps", "has_flow"],
    "context": ["regime_trend_flag", "htf_aligned", "cross_mkt_corr", "has_cross_market"],
}

OUTCOME_FEATURE_COLS: List[str] = [
    col for cols in ORTHOGONAL_FEATURE_FAMILIES.values() for col in cols
]


def build_orthogonal_feature_frame(
    df: pd.DataFrame,
    *,
    flow_series: Optional[pd.DataFrame] = None,
    context_series: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    Build scale-free orthogonal feature matrix aligned to `df.index`.
    Missing flow/context series are left `NaN` with explicit `has_*` flags.
    """
    close = pd.to_numeric(df["close"], errors="coerce").astype("float64")
    high = pd.to_numeric(df["high"], errors="coerce").astype("float64")
    low = pd.to_numeric(df["low"], errors="coerce").astype("float64")
    open_ = pd.to_numeric(df["open"], errors="coerce").astype("float64") if "open" in df.columns else close
    vol = pd.to_numeric(df["volume"], errors="coerce").astype("float64") if "volume" in df.columns else pd.Series(np.nan, index=df.index)

    e20 = close.ewm(span=20, adjust=False).mean()
    e50 = close.ewm(span=50, adjust=False).mean()
    e200 = close.ewm(span=200, adjust=False).mean()

    prev_c = close.shift(1)
    tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.rolling(14).mean()
    atr_pct = (atr14 / close.replace(0, np.nan)) * 100.0

    delta = close.diff()
    avg_g = delta.clip(lower=0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    avg_l = (-delta.clip(upper=0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi14 = 100.0 - (100.0 / (1.0 + (avg_g / avg_l.replace(0, np.nan))))

    e12 = close.ewm(span=12, adjust=False).mean()
    e26 = close.ewm(span=26, adjust=False).mean()
    macd = e12 - e26
    macd_sig = macd.ewm(span=9, adjust=False).mean()
    macd_hist_pct = ((macd - macd_sig) / close.replace(0, np.nan)) * 100.0

    ret5 = close.pct_change(5)
    ret5_std = ret5.rolling(40).std().replace(0, np.nan)
    ret5_z = (ret5 - ret5.rolling(40).mean()) / ret5_std

    mid20 = close.rolling(20).mean()
    sd20 = close.rolling(20).std()
    bb_width_pct = ((4.0 * sd20) / mid20.replace(0, np.nan)) * 100.0

    candle_rng = (high - low).replace(0, np.nan)
    body = (close - open_).abs()
    wick_ratio = ((candle_rng - body) / candle_rng).clip(0.0, 1.0)

    vol_pos = vol.where(vol > 0, np.nan)
    vol_mean = vol_pos.rolling(20).mean()
    vol_std = vol_pos.rolling(20).std().replace(0, np.nan)
    vol_z = ((vol_pos - vol_mean) / vol_std).clip(-5.0, 5.0)

    adx_col = "ADX_14" if "ADX_14" in df.columns else None
    adx_norm = (pd.to_numeric(df[adx_col], errors="coerce") / 50.0).clip(0.0, 2.0) if adx_col else (
        ((e20 - e50).abs() / close.replace(0, np.nan)) * 100.0
    ).clip(0.0, 2.0)

    ema20_50 = (e20 / e50.replace(0, np.nan) - 1.0) * 100.0
    ema50_200 = (e50 / e200.replace(0, np.nan) - 1.0) * 100.0

    cvd = pd.Series(np.nan, index=df.index, dtype="float64")
    fund = pd.Series(np.nan, index=df.index, dtype="float64")
    has_flow = pd.Series(0.0, index=df.index, dtype="float64")
    if flow_series is not None and not flow_series.empty:
        al = flow_series.reindex(df.index)
        if "cvd_delta_norm" in al.columns:
            cvd = pd.to_numeric(al["cvd_delta_norm"], errors="coerce")
        if "funding_rate_bps" in al.columns:
            fund = pd.to_numeric(al["funding_rate_bps"], errors="coerce")
        has_flow = (cvd.notna() | fund.notna()).astype("float64")
    else:
        has_flow = vol_z.notna().astype("float64")

    regime_trend = (ema20_50.abs() >= 0.65).astype("float64")
    htf_aligned = pd.Series(np.nan, index=df.index, dtype="float64")
    cross_corr = pd.Series(np.nan, index=df.index, dtype="float64")
    has_ctx = pd.Series(0.0, index=df.index, dtype="float64")
    if context_series is not None and not context_series.empty:
        ac = context_series.reindex(df.index)
        if "htf_aligned" in ac.columns:
            htf_aligned = pd.to_numeric(ac["htf_aligned"], errors="coerce")
        if "cross_mkt_corr" in ac.columns:
            cross_corr = pd.to_numeric(ac["cross_mkt_corr"], errors="coerce")
        has_ctx = (htf_aligned.notna() | cross_corr.notna()).astype("float64")

    out = pd.DataFrame(
        {
            "ema20_50_spread": ema20_50,
            "ema50_200_spread": ema50_200,
            "adx_norm": adx_norm,
            "rsi_norm": (rsi14 - 50.0) / 50.0,
            "macd_hist_pct": macd_hist_pct,
            "ret5_z": ret5_z.clip(-5.0, 5.0),
            "atr_pct": atr_pct,
            "bb_width_pct": bb_width_pct,
            "wick_ratio": wick_ratio,
            "vol_z": vol_z,
            "cvd_delta_norm": cvd,
            "funding_rate_bps": fund,
            "has_flow": has_flow,
            "regime_trend_flag": regime_trend,
            "htf_aligned": htf_aligned,
            "cross_mkt_corr": cross_corr,
            "has_cross_market": has_ctx,
        },
        index=df.index,
    )
    return out.replace([np.inf, -np.inf], np.nan)


def _reliability_bins(probs: np.ndarray, y_true: np.ndarray, n_bins: int = 5) -> Tuple[float, List[Dict[str, Any]]]:
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    idx = np.clip(np.digitize(probs, bins) - 1, 0, n_bins - 1)
    ece = 0.0
    n = len(probs)
    rows: List[Dict[str, Any]] = []
    for b in range(n_bins):
        mask = idx == b
        cnt = int(np.sum(mask))
        if cnt == 0:
            continue
        mp = float(np.mean(probs[mask]))
        mt = float(np.mean(y_true[mask]))
        ece += (cnt / n) * abs(mp - mt)
        rows.append({
            "bin": f"{bins[b]:.1f}-{bins[b + 1]:.1f}",
            "count": cnt,
            "mean_pred": round(mp, 4),
            "observed_rate": round(mt, 4),
        })
    return float(ece), rows


def _is_calibrator_valid(cal_model: CalibratedClassifierCV, n_features: int) -> bool:
    cc_list = getattr(cal_model, "calibrated_classifiers_", None)
    if not cc_list:
        return False
    for cc in cc_list:
        for cal in (getattr(cc, "calibrators", None) or []):
            if hasattr(cal, "a_"):
                a_val = float(cal.a_)
                b_val = float(getattr(cal, "b_", 0.0))
                if not (np.isfinite(a_val) and np.isfinite(b_val)) or a_val >= -1e-6:
                    return False
    try:
        rng = np.random.RandomState(0)
        probe = rng.normal(0.0, 1.0, size=(12, n_features))
        probs = np.asarray(cal_model.predict_proba(probe)[:, 1], dtype=np.float64)
        return bool(np.all(np.isfinite(probs)) and float(np.var(probs)) >= 1e-6)
    except Exception:
        return False


def _make_base_pipeline() -> Pipeline:
    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("scaler", StandardScaler()),
        ("clf", LogisticRegression(C=0.20, solver="lbfgs", max_iter=500, random_state=42)),
    ])


def train_calibrated_barrier_model(
    X: pd.DataFrame,
    y: pd.Series,
    *,
    embargo_bars: int = 20,
    min_samples: int = 120,
    n_splits: int = 5,
) -> Dict[str, Any]:
    """
    Train one binary barrier classifier (`TPk before SL`) with strictly
    chronological `TimeSeriesSplit(gap=embargo_bars)` and `FrozenEstimator`
    sigmoid calibration on an untouched chronological holdout slice.
    """
    feats = X[OUTCOME_FEATURE_COLS].copy().replace([np.inf, -np.inf], np.nan)
    target = pd.to_numeric(y, errors="coerce")
    valid_mask = target.isin([0.0, 1.0])
    Xv = feats.loc[valid_mask].reset_index(drop=True)
    yv = target.loc[valid_mask].astype(int).to_numpy()
    n = len(yv)
    if n < min_samples or len(np.unique(yv)) < 2:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "approved": False,
            "samples": n,
            "model": None,
            "metrics": {},
        }

    # Chronological split: 60% train / 20% calibration / 20% final untouched OOS test
    gap = max(0, min(int(embargo_bars), n // 20))
    tr_end = int(n * 0.60)
    cal_start = tr_end + gap
    cal_end = int(n * 0.80)
    test_start = cal_end + gap
    if cal_start >= cal_end - 15 or test_start >= n - 15:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "approved": False,
            "samples": n,
            "model": None,
            "metrics": {},
        }

    X_tr, y_tr = Xv.iloc[:tr_end].to_numpy(dtype=float), yv[:tr_end]
    X_cal, y_cal = Xv.iloc[cal_start:cal_end].to_numpy(dtype=float), yv[cal_start:cal_end]
    X_te, y_te = Xv.iloc[test_start:].to_numpy(dtype=float), yv[test_start:]

    if len(np.unique(y_tr)) < 2 or len(np.unique(y_cal)) < 2 or len(np.unique(y_te)) < 2:
        return {
            "status": "SINGLE_CLASS_SPLIT",
            "approved": False,
            "samples": n,
            "model": None,
            "metrics": {},
        }

    # TimeSeriesSplit CV Brier diagnostic inside train window (zero leakage)
    cv_briers: List[float] = []
    if len(X_tr) >= max(60, n_splits * 15):
        tscv = TimeSeriesSplit(n_splits=min(n_splits, 5), gap=gap)
        for ti, vi in tscv.split(X_tr):
            if len(np.unique(y_tr[ti])) < 2 or len(np.unique(y_tr[vi])) < 2:
                continue
            cv_pipe = _make_base_pipeline()
            cv_pipe.fit(X_tr[ti], y_tr[ti])
            p_val = np.asarray(cv_pipe.predict_proba(X_tr[vi])[:, 1], dtype=np.float64)
            cv_briers.append(float(brier_score_loss(y_tr[vi], p_val)))

    # Final fit on train, FrozenEstimator sigmoid calibration on holdout cal slice
    base_pipe = _make_base_pipeline()
    base_pipe.fit(X_tr, y_tr)
    cal_clf = CalibratedClassifierCV(FrozenEstimator(base_pipe), method="sigmoid", ensemble=False)
    cal_clf.fit(X_cal, y_cal)

    cal_ok = _is_calibrator_valid(cal_clf, len(OUTCOME_FEATURE_COLS))
    active_model: Any = cal_clf if cal_ok else base_pipe
    probs = np.clip(np.asarray(active_model.predict_proba(X_te)[:, 1], dtype=np.float64), 1e-6, 1.0 - 1e-6)

    brier = float(brier_score_loss(y_te, probs))
    base_rate = float(np.mean(y_tr))
    base_brier = float(brier_score_loss(y_te, np.full_like(probs, base_rate)))
    bss = (1.0 - brier / base_brier) if base_brier > 1e-9 else 0.0
    ll = float(log_loss(y_te, probs, labels=[0, 1]))
    ece, rel_bins = _reliability_bins(probs, y_te, n_bins=5)

    approved = bool(
        cal_ok
        and len(y_te) >= 30
        and bss > 0.0
        and brier < 0.24
        and ll < 0.68
        and ece < 0.08
    )

    return {
        "status": "VALIDATED" if approved else "ML_GATED_UNVALIDATED",
        "approved": approved,
        "calibrator_valid": cal_ok,
        "model": active_model,
        "samples": n,
        "metrics": {
            "oos_sample_count": int(len(y_te)),
            "train_base_rate": round(base_rate, 4),
            "test_observed_rate": round(float(np.mean(y_te)), 4),
            "cv_brier_mean": round(float(np.mean(cv_briers)), 4) if cv_briers else None,
            "brier_score": round(brier, 4),
            "base_rate_brier": round(base_brier, 4),
            "brier_skill_score": round(bss, 4),
            "log_loss": round(ll, 4),
            "expected_calibration_error": round(ece, 4),
            "reliability_bins": rel_bins,
        },
    }


def train_multi_barrier_bundle(
    df: pd.DataFrame,
    labels: pd.DataFrame,
    *,
    flow_series: Optional[pd.DataFrame] = None,
    context_series: Optional[pd.DataFrame] = None,
    embargo_bars: int = 20,
    cost_r_estimate: float = 0.06,
) -> Dict[str, Any]:
    """Train separate calibrated models for TP1, TP2, TP3, and SL-first targets."""
    X = build_orthogonal_feature_frame(df, flow_series=flow_series, context_series=context_series)
    targets = {
        "tp1": "y_tp1_before_sl",
        "tp2": "y_tp2_before_sl",
        "tp3": "y_tp3_before_sl",
        "sl_first": "y_sl_first",
    }
    models: Dict[str, Dict[str, Any]] = {}
    for key, col in targets.items():
        if col not in labels.columns:
            models[key] = {"status": "MISSING_TARGET", "approved": False, "model": None, "metrics": {}}
            continue
        models[key] = train_calibrated_barrier_model(X, labels[col], embargo_bars=embargo_bars)

    # Empirical win/loss R magnitudes from realized_net_r (for honest expected_net_r)
    net_r_vals = pd.to_numeric(labels.get("realized_net_r"), errors="coerce").dropna()
    avg_win_r = float(net_r_vals[net_r_vals > 0].mean()) if (net_r_vals > 0).any() else 1.5
    avg_loss_r = float(abs(net_r_vals[net_r_vals < 0].mean())) if (net_r_vals < 0).any() else 1.0

    return {
        "feature_cols": list(OUTCOME_FEATURE_COLS),
        "families": dict(ORTHOGONAL_FEATURE_FAMILIES),
        "models": models,
        "avg_win_r": round(avg_win_r, 4),
        "avg_loss_r": round(avg_loss_r, 4),
        "cost_r_estimate": float(cost_r_estimate),
        "any_approved": any(m.get("approved") for m in models.values()),
    }


def predict_multi_barrier_outcome(
    bundle: Optional[Dict[str, Any]],
    feature_row: pd.DataFrame,
    *,
    cost_r_override: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Score a single setup honestly: returns `None` probabilities and
    `ML_GATED_UNVALIDATED` whenever a barrier model failed its OOS skill gate.
    """
    if not bundle or not isinstance(bundle, dict) or feature_row is None or feature_row.empty:
        return {
            "p_tp1_before_sl": None,
            "p_tp2_before_sl": None,
            "p_tp3_before_sl": None,
            "p_sl_first": None,
            "expected_net_r": None,
            "calibration_status": "ML_GATED_UNVALIDATED",
            "brier_score": None,
            "brier_skill_score": None,
        }

    X_row = feature_row[OUTCOME_FEATURE_COLS].iloc[-1:].replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
    models = bundle.get("models") or {}

    def _score_key(k: str) -> Optional[float]:
        entry = models.get(k) or {}
        if not entry.get("approved") or entry.get("model") is None:
            return None
        try:
            p = float(entry["model"].predict_proba(X_row)[0, 1])
            return round(max(0.0, min(1.0, p)), 4) if np.isfinite(p) else None
        except Exception:
            return None

    p_tp1 = _score_key("tp1")
    p_tp2 = _score_key("tp2")
    p_tp3 = _score_key("tp3")
    p_sl = _score_key("sl_first")

    exp_net_r: Optional[float] = None
    if p_tp1 is not None:
        avg_w = float(bundle.get("avg_win_r", 1.5))
        avg_l = float(bundle.get("avg_loss_r", 1.0))
        c_r = float(cost_r_override if cost_r_override is not None else bundle.get("cost_r_estimate", 0.06))
        exp_net_r = round(p_tp1 * avg_w - (1.0 - p_tp1) * avg_l - c_r, 4)

    tp1_metrics = (models.get("tp1") or {}).get("metrics") or {}
    return {
        "p_tp1_before_sl": p_tp1,
        "p_tp2_before_sl": p_tp2,
        "p_tp3_before_sl": p_tp3,
        "p_sl_first": p_sl,
        "expected_net_r": exp_net_r,
        "calibration_status": "VALIDATED" if p_tp1 is not None else "ML_GATED_UNVALIDATED",
        "brier_score": tp1_metrics.get("brier_score"),
        "brier_skill_score": tp1_metrics.get("brier_skill_score"),
    }
