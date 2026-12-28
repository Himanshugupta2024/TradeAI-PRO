"""
Portfolio Risk X-Ray, Drawdown Episodes & Causal Correlation-Regime Hysteresis.

Adapted from MIT-licensed patterns in HKUDS/Vibe-Trading:
  - agent/backtest/risk_xray.py
  - agent/backtest/risk_xray_drawdowns.py
  - agent/backtest/regime.py

Pure numpy/pandas — zero network I/O, zero heavy deps (Render Free 512MB safe).
Strict invariants:
  - Look-ahead is structurally impossible (all rolling stats are causal/trailing).
  - Never emits NaN/Inf in returned dicts (strict finite JSON).
  - Missing/insufficient paths report available=False instead of fabricating zero risk.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional

import numpy as np
import pandas as pd

_EPISODE_LIMIT = 5
_RECOVERY_RTOL = 1e-12
_MIN_HISTORY_BARS = 30
_PERIODS_PER_YEAR = 252


def _finite_float(val: Any, ndigits: Optional[int] = None) -> Optional[float]:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return round(x, ndigits) if ndigits is not None else x


def _label(idx_val: Any) -> Optional[str]:
    if idx_val is None:
        return None
    if hasattr(idx_val, "strftime"):
        try:
            return idx_val.strftime("%Y-%m-%d")
        except Exception:
            pass
    return str(idx_val)


def describe_drawdown_episodes(
    equity: pd.Series,
    *,
    limit: int = _EPISODE_LIMIT,
    recovery_rtol: float = _RECOVERY_RTOL,
) -> Dict[str, Any]:
    """
    Identify the deepest historical drawdown episodes from a positive wealth curve.
    An open drawdown still active at the end of the window is surfaced separately
    under `current` even if it falls outside the top `limit` episodes.
    """
    result: Dict[str, Any] = {
        "available": False,
        "reason": None,
        "duration_unit": "bars",
        "recovery_rtol": recovery_rtol,
        "total": None,
        "limit": int(limit),
        "items": [],
        "current": None,
    }
    if equity is None or len(equity) < 2:
        result["reason"] = "empty_path"
        return result

    arr = pd.to_numeric(equity, errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(arr).all():
        result["reason"] = "non_finite_wealth"
        return result
    if (arr <= 0).any():
        result["reason"] = "non_positive_wealth"
        return result

    idx = list(equity.index)
    peaks = np.maximum.accumulate(arr)
    # Normalize values within recovery_rtol of peak so float rounding doesn't delay recovery
    near_peak = np.isclose(arr, peaks, rtol=recovery_rtol, atol=0.0)
    norm_arr = np.where(near_peak, peaks, arr)

    episodes: List[Dict[str, Any]] = []
    in_dd = False
    peak_i = 0
    trough_i = 0
    trough_dd = 0.0
    for i in range(len(norm_arr)):
        dd = (norm_arr[i] - peaks[i]) / peaks[i] if peaks[i] > 0 else 0.0
        if dd < 0.0:
            if not in_dd:
                in_dd = True
                peak_i = max(0, i - 1)
                trough_i = i
                trough_dd = dd
            elif dd < trough_dd:
                trough_i = i
                trough_dd = dd
        else:
            if in_dd:
                episodes.append({
                    "peak": _label(idx[peak_i]),
                    "trough": _label(idx[trough_i]),
                    "recovery": _label(idx[i]),
                    "depth_pct": _finite_float(trough_dd * 100.0, 2),
                    "duration_bars": int(i - peak_i),
                    "recovered": True,
                })
                in_dd = False

    current_ep: Optional[Dict[str, Any]] = None
    if in_dd:
        current_ep = {
            "peak": _label(idx[peak_i]),
            "trough": _label(idx[trough_i]),
            "recovery": None,
            "depth_pct": _finite_float(trough_dd * 100.0, 2),
            "duration_bars": int((len(norm_arr) - 1) - peak_i),
            "recovered": False,
        }
        episodes.append(current_ep)

    result.update({
        "available": True,
        "reason": None,
        "total": len(episodes),
        "items": sorted(episodes, key=lambda e: e["depth_pct"] if e["depth_pct"] is not None else 0.0)[: max(1, int(limit))],
        "current": current_ep,
    })
    return result


def compute_correlation_regime(
    returns: pd.DataFrame,
    *,
    corr_window: int = 20,
    edge_threshold: float = 0.50,
    smooth_window: int = 5,
    enter_threshold: float = 0.65,
    exit_threshold: float = 0.45,
) -> Dict[str, Any]:
    """
    Causal trailing edge-density + Schmitt-trigger hysteresis regime detector.
    Labels multi-asset baskets FUSED (high correlated macro shock) vs NORMAL.
    Descriptive risk context only — not a trading signal.
    """
    if exit_threshold >= enter_threshold:
        raise ValueError("exit_threshold must be below enter_threshold")

    base: Dict[str, Any] = {
        "available": False,
        "state": "UNAVAILABLE",
        "density": None,
        "smoothed_density": None,
        "n_assets": 0,
        "n_pairs": 0,
        "thresholds": {
            "edge_abs_corr": edge_threshold,
            "enter_fused": enter_threshold,
            "exit_fused": exit_threshold,
            "corr_window": int(corr_window),
            "smooth_window": int(smooth_window),
        },
        "series": [],
        "basis": "causal_trailing_hysteresis",
    }
    if returns is None or returns.empty or returns.shape[1] < 2:
        base["reason"] = "need_at_least_2_assets"
        return base

    clean = returns.apply(pd.to_numeric, errors="coerce").dropna(how="any")
    n_assets = clean.shape[1]
    n_pairs = n_assets * (n_assets - 1) // 2
    base["n_assets"] = int(n_assets)
    base["n_pairs"] = int(n_pairs)
    if len(clean) < corr_window:
        base["reason"] = f"insufficient_overlap ({len(clean)} < {corr_window})"
        return base

    upper_mask = np.triu(np.ones((n_assets, n_assets), dtype=bool), k=1)
    density = pd.Series(np.nan, index=clean.index, dtype=float)
    for i in range(corr_window, len(clean) + 1):
        sub = clean.iloc[i - corr_window : i]
        if (sub.std(ddof=1) == 0).any():
            continue  # Constant asset leaves correlation undefined; keep unknown
        corr = sub.corr().abs().to_numpy(dtype=float)
        pair_vals = corr[upper_mask]
        if np.isfinite(pair_vals).all():
            density.iloc[i - 1] = float((pair_vals >= edge_threshold).sum()) / n_pairs

    # Trailing causal smoothing — never centered, never forward-filled across gaps
    smoothed = density.rolling(window=max(1, int(smooth_window)), min_periods=max(1, int(smooth_window))).mean()
    fused_vals: List[Optional[int]] = []
    state = 0
    for val in smoothed.to_numpy(dtype=float):
        if not math.isfinite(val):
            fused_vals.append(None)
            continue
        if state == 0 and val >= enter_threshold:
            state = 1
        elif state == 1 and val <= exit_threshold:
            state = 0
        fused_vals.append(state)

    valid_idx = [i for i, v in enumerate(fused_vals) if v is not None]
    if not valid_idx:
        base["reason"] = "insufficient_valid_density"
        return base

    last_i = valid_idx[-1]
    tail_rows = []
    for i in valid_idx[-30:]:
        tail_rows.append({
            "t": _label(clean.index[i]),
            "density": _finite_float(density.iloc[i], 3),
            "smoothed": _finite_float(smoothed.iloc[i], 3),
            "fused": int(fused_vals[i] or 0),
        })

    base.update({
        "available": True,
        "reason": None,
        "state": "FUSED" if fused_vals[last_i] == 1 else "NORMAL",
        "density": _finite_float(density.iloc[last_i], 3),
        "smoothed_density": _finite_float(smoothed.iloc[last_i], 3),
        "series": tail_rows,
    })
    return base


def compute_basket_risk_xray(
    closes: pd.DataFrame,
    weights: Optional[Mapping[str, float]] = None,
    *,
    min_history: int = _MIN_HISTORY_BARS,
    periods_per_year: int = _PERIODS_PER_YEAR,
) -> Dict[str, Any]:
    """
    Pure-function portfolio Risk X-Ray over aligned close-price columns.
    Computes annualized volatility, signed risk contributions (w * Cov(r_i, r_p) / vol_p),
    concentration (HHI), VaR/CVaR (95%/99%), top-5 drawdown episodes, and causal FUSED regime.
    """
    if closes is None or closes.empty:
        return {"available": False, "reason": "no_price_data", "assets": [], "paper_only": True}

    clean_closes = closes.apply(pd.to_numeric, errors="coerce").dropna(axis=1, how="all")
    if clean_closes.shape[1] == 0:
        return {"available": False, "reason": "no_numeric_columns", "assets": [], "paper_only": True}

    warnings: List[str] = []
    if weights is None:
        n = clean_closes.shape[1]
        w_map = {col: 1.0 / n for col in clean_closes.columns}
    else:
        w_map = {}
        for sym, raw in weights.items():
            if sym not in clean_closes.columns:
                continue
            val = float(raw)
            if math.isfinite(val) and val != 0.0:
                w_map[sym] = val
        if not w_map:
            return {"available": False, "reason": "no_nonzero_weights_with_prices", "assets": [], "paper_only": True}
        has_short = any(v < 0 for v in w_map.values())
        if not has_short:
            tot = sum(w_map.values())
            if tot <= 0:
                return {"available": False, "reason": "non_positive_weights", "assets": [], "paper_only": True}
            if abs(tot - 1.0) > 1e-6:
                warnings.append(f"weights summed to {tot:.4f}; renormalized to 1.0")
                w_map = {k: v / tot for k, v in w_map.items()}

    cols = list(w_map.keys())
    rets = clean_closes[cols].pct_change().replace([np.inf, -np.inf], np.nan).dropna(how="any")
    if len(rets) < min_history:
        return {
            "available": False,
            "reason": f"insufficient_history ({len(rets)} < {min_history})",
            "observations": int(len(rets)),
            "assets": [],
            "warnings": warnings,
            "paper_only": True,
        }

    w_vec = np.array([w_map[c] for c in cols], dtype=float)
    gross = float(np.sum(np.abs(w_vec)))
    gross_shares = np.abs(w_vec) / gross if gross > 0 else np.zeros_like(w_vec)
    hhi = float(np.sum(gross_shares ** 2))

    port_rets = pd.Series(rets.to_numpy(dtype=float) @ w_vec, index=rets.index)
    port_arr = port_rets.to_numpy(dtype=float)
    daily_vol = float(np.std(port_arr, ddof=1))
    ann_vol = daily_vol * math.sqrt(float(periods_per_year))

    cov_mat = rets.cov(ddof=1).to_numpy(dtype=float)
    port_var = float(w_vec @ cov_mat @ w_vec)
    marginal_cov = cov_mat @ w_vec

    assets_out: List[Dict[str, Any]] = []
    for i, sym in enumerate(cols):
        if port_var > 0.0 and daily_vol > 0.0:
            rc_daily = w_vec[i] * marginal_cov[i] / daily_vol
            rc_ann = rc_daily * math.sqrt(float(periods_per_year))
            rc_pct = (rc_ann / ann_vol * 100.0) if ann_vol > 0 else None
        else:
            rc_ann = None
            rc_pct = None
        asset_vol_ann = float(rets.iloc[:, i].std(ddof=1)) * math.sqrt(float(periods_per_year))
        assets_out.append({
            "symbol": str(sym),
            "weight": _finite_float(w_vec[i], 4),
            "ann_vol_pct": _finite_float(asset_vol_ann * 100.0, 2),
            "risk_contribution_pct": _finite_float(rc_ann * 100.0, 2) if rc_ann is not None else None,
            "contribution_share_pct": _finite_float(rc_pct, 1),
        })

    # Constant-weight wealth path starting at 1.0
    equity = pd.concat([
        pd.Series([1.0], index=[rets.index[0]]),
        (1.0 + port_rets).cumprod(),
    ])
    drawdowns = describe_drawdown_episodes(equity)

    def _var_cvar(conf: float) -> Dict[str, Optional[float]]:
        alpha = max(0.01, min(0.25, 1.0 - conf))
        q = float(np.quantile(port_arr, alpha))
        tail = port_arr[port_arr <= q]
        cvar = float(np.mean(tail)) if len(tail) else q
        return {
            "var_pct": _finite_float(abs(min(0.0, q)) * 100.0, 3),
            "cvar_pct": _finite_float(abs(min(0.0, cvar)) * 100.0, 3),
        }

    regime = compute_correlation_regime(rets)
    return {
        "available": True,
        "reason": None,
        "basis": "constant_weight_historical_model",
        "observations": int(len(rets)),
        "periods_per_year": int(periods_per_year),
        "ann_vol_pct": _finite_float(ann_vol * 100.0, 2),
        "concentration_hhi": _finite_float(hhi, 3),
        "tail_risk": {"95": _var_cvar(0.95), "99": _var_cvar(0.99)},
        "assets": assets_out,
        "drawdowns": drawdowns,
        "correlation_regime": regime,
        "warnings": warnings,
        "paper_only": True,
    }
