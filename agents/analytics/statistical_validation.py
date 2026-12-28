"""
Statistical Backtest Validation (Monte Carlo Permutation & Bootstrap Sharpe CI).

Adapted from MIT-licensed patterns in HKUDS/Vibe-Trading `agent/backtest/validation.py`.
Pure numpy — deterministic with fixed seed, zero network, Render Free 512MB safe.
"""
from __future__ import annotations

import math
from numbers import Integral
from typing import Any, Dict, Optional, Sequence

import numpy as np


def _sharpe(returns: np.ndarray, bars_per_year: int = 252) -> Optional[float]:
    arr = np.asarray(returns, dtype=float)
    arr = arr[np.isfinite(arr)]
    if len(arr) < 2:
        return None
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return 0.0
    val = float(np.mean(arr)) / sd * math.sqrt(float(bars_per_year))
    return val if math.isfinite(val) else None


def _path_metrics(
    pnls: np.ndarray,
    initial_capital: float,
    bars_per_year: int,
) -> Optional[Dict[str, float]]:
    if initial_capital <= 0 or not math.isfinite(initial_capital):
        return None
    eq = initial_capital + np.cumsum(pnls)
    if not np.isfinite(eq).all() or (eq <= 0).any():
        return None
    prev = np.concatenate(([initial_capital], eq[:-1]))
    rets = pnls / prev
    sh = _sharpe(rets, bars_per_year=bars_per_year)
    if sh is None:
        return None
    peaks = np.maximum.accumulate(np.concatenate(([initial_capital], eq)))[1:]
    dds = (eq - peaks) / peaks
    max_dd = float(np.min(dds)) if len(dds) else 0.0
    return {"sharpe": float(sh), "max_dd": float(max_dd)}


def monte_carlo_permutation_test(
    trade_pnls: Sequence[float],
    initial_capital: float = 100.0,
    *,
    n_simulations: int = 1000,
    seed: int = 42,
    bars_per_year: int = 252,
) -> Dict[str, Any]:
    """
    Shuffle trade PnL order (e.g. R-multiples scaled to 1R = 1% on capital=100) to
    estimate path-dependent Sharpe and Max Drawdown p-values.
    """
    if isinstance(n_simulations, bool) or not isinstance(n_simulations, Integral) or n_simulations < 1:
        return {"available": False, "error": f"n_simulations must be >= 1, got {n_simulations}"}
    if isinstance(seed, bool) or not isinstance(seed, Integral) or seed < 0:
        return {"available": False, "error": f"seed must be >= 0, got {seed}"}

    pnls = np.asarray([float(x) for x in trade_pnls if x is not None and math.isfinite(float(x))], dtype=float)
    if len(pnls) < 3:
        return {"available": False, "error": "need at least 3 trades"}

    actual = _path_metrics(pnls, float(initial_capital), int(bars_per_year))
    if actual is None:
        return {"available": False, "error": "non-positive or non-finite equity path"}

    rng = np.random.default_rng(int(seed))
    sim_sharpes = np.empty(int(n_simulations), dtype=float)
    sim_dds = np.empty(int(n_simulations), dtype=float)
    sharpe_ge = 0
    dd_le = 0
    valid = 0
    for i in range(int(n_simulations)):
        shuffled = rng.permutation(pnls)
        sim = _path_metrics(shuffled, float(initial_capital), int(bars_per_year))
        if sim is None:
            continue
        sim_sharpes[valid] = sim["sharpe"]
        sim_dds[valid] = sim["max_dd"]
        if sim["sharpe"] >= actual["sharpe"]:
            sharpe_ge += 1
        if sim["max_dd"] <= actual["max_dd"]:
            dd_le += 1
        valid += 1

    if valid == 0:
        return {"available": False, "error": "all permutations produced non-positive equity"}

    ss = sim_sharpes[:valid]
    sd = sim_dds[:valid]
    pcts = {f"p{p}": round(float(np.percentile(ss, p)), 3) for p in (5, 25, 50, 75, 95)}
    dd_pcts = {f"p{p}": round(float(np.percentile(sd, p) * 100.0), 2) for p in (5, 50, 95)}
    return {
        "available": True,
        "n_trades": int(len(pnls)),
        "n_simulations": int(valid),
        "seed": int(seed),
        "actual_sharpe": round(actual["sharpe"], 3),
        "p_value_sharpe": round(float((sharpe_ge + 1) / (valid + 1)), 4),
        "actual_max_dd_pct": round(actual["max_dd"] * 100.0, 2),
        "p_value_max_dd": round(float((dd_le + 1) / (valid + 1)), 4),
        "sharpe_percentiles": pcts,
        "max_dd_percentiles_pct": dd_pcts,
        "note": "Order-permutation test evaluates sequence risk/DD luck; mean trade return stays invariant.",
    }


def bootstrap_sharpe_ci(
    returns: Sequence[float],
    *,
    n_bootstrap: int = 500,
    seed: int = 42,
    ci: float = 0.95,
    bars_per_year: int = 252,
) -> Dict[str, Any]:
    """Non-parametric bootstrap confidence interval for annualized Sharpe ratio."""
    arr = np.asarray([float(x) for x in returns if x is not None and math.isfinite(float(x))], dtype=float)
    if len(arr) < 5:
        return {"available": False, "error": "need at least 5 return observations"}
    point = _sharpe(arr, bars_per_year=int(bars_per_year))
    if point is None:
        return {"available": False, "error": "undefined point Sharpe"}

    alpha = max(0.01, min(0.5, 1.0 - float(ci)))
    rng = np.random.default_rng(int(seed))
    n = len(arr)
    samples = []
    for _ in range(max(100, int(n_bootstrap))):
        idx = rng.integers(0, n, size=n)
        sh = _sharpe(arr[idx], bars_per_year=int(bars_per_year))
        if sh is not None:
            samples.append(sh)

    if len(samples) < 20:
        return {"available": False, "error": "insufficient valid bootstrap samples"}

    s_arr = np.asarray(samples, dtype=float)
    lo = float(np.percentile(s_arr, alpha / 2.0 * 100.0))
    hi = float(np.percentile(s_arr, (1.0 - alpha / 2.0) * 100.0))
    return {
        "available": True,
        "n_obs": int(n),
        "n_bootstrap": int(len(samples)),
        "ci_level": round(float(ci), 2),
        "sharpe": round(point, 3),
        "ci_low": round(lo, 3),
        "ci_high": round(hi, 3),
        "includes_zero": bool(lo <= 0.0 <= hi),
    }
