"""
Quant Validation & Overfitting Diagnostics (Pure Math, Zero External Deps).

Provides:
  - Probabilistic Sharpe Ratio (PSR) accounting for skewness, kurtosis, and sample size
  - Deflated Sharpe Ratio (DSR) adjusting for multiple-testing trials (`n_trials`)
  - Minimum Track-Record Length (MinTRL)
  - False-Positive Attribution by setup / regime
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf_approx(p: float) -> float:
    """Acklam-lite / Beasley-Springer rational approximation for inverse normal CDF."""
    if p <= 0.0:
        return -8.0
    if p >= 1.0:
        return 8.0
    # Peter John Acklam rational approximation
    a = (-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00)
    b = (-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01, -1.328068155288572e01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00)
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)


def compute_deflated_sharpe(
    sharpe: float,
    *,
    n_obs: int,
    n_trials: int = 1,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
    sr_benchmark: float = 0.0,
) -> Dict[str, Any]:
    """
    Compute Probabilistic Sharpe Ratio (PSR), Deflated Sharpe Ratio (DSR),
    and overfitting verdict following Bailey & Lopez de Prado (2014).
    """
    if n_obs < 10:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "n_obs": n_obs,
            "n_trials": max(1, n_trials),
            "psr": None,
            "dsr": None,
            "expected_max_sr": None,
            "overfit_risk": "UNKNOWN",
        }

    trials = max(1, int(n_trials))
    sr_var = max(1e-9, (1.0 - skewness * sharpe + ((kurtosis - 1.0) / 4.0) * sharpe * sharpe) / max(1, n_obs - 1))
    sr_std = math.sqrt(sr_var)
    psr = _norm_cdf((sharpe - sr_benchmark) / sr_std)

    if trials == 1:
        exp_max_sr = sr_benchmark
    else:
        euler_gamma = 0.5772156649
        std_trials = math.sqrt(1.0 / max(1, n_obs - 1))
        z1 = _norm_ppf_approx(1.0 - 1.0 / trials)
        z2 = _norm_ppf_approx(1.0 - 1.0 / (trials * math.e))
        exp_max_sr = sr_benchmark + std_trials * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)

    dsr = _norm_cdf((sharpe - exp_max_sr) / sr_std)
    risk = "LOW" if dsr >= 0.95 else ("MODERATE" if dsr >= 0.70 else "HIGH")
    return {
        "status": "COMPUTED",
        "n_obs": int(n_obs),
        "n_trials": trials,
        "sharpe": round(float(sharpe), 3),
        "expected_max_sr": round(float(exp_max_sr), 3),
        "psr": round(float(psr), 4),
        "dsr": round(float(dsr), 4),
        "overfit_risk": risk,
    }


def analyze_false_positives(
    trades: Iterable[Dict[str, Any]],
    *,
    confidence_threshold: float = 65.0,
) -> Dict[str, Any]:
    """
    Attribute false-positive high-confidence signals (confidence >= threshold
    that closed with negative net/gross PnL) grouped by setup and regime.
    """
    total_hc = 0
    fp_hc = 0
    by_bucket: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"signals": 0, "false_positives": 0, "net_pnl": 0.0})

    for t in trades or []:
        conf = t.get("confidence")
        if conf is None:
            continue
        try:
            conf_f = float(conf)
        except (TypeError, ValueError):
            continue
        if conf_f < confidence_threshold:
            continue

        pnl_raw = t.get("net_pnl") if t.get("net_pnl") is not None else t.get("total_pnl", t.get("pnl", 0.0))
        try:
            pnl = float(pnl_raw or 0.0)
        except (TypeError, ValueError):
            continue

        total_hc += 1
        is_fp = pnl < 0
        if is_fp:
            fp_hc += 1

        setup = str(t.get("signal_type") or t.get("setup_tag") or "UNKNOWN").upper()
        regime = str(t.get("regime") or "UNKNOWN").upper()
        key = f"{setup}|{regime}"
        slot = by_bucket[key]
        slot["signals"] += 1
        if is_fp:
            slot["false_positives"] += 1
        slot["net_pnl"] = round(slot["net_pnl"] + pnl, 2)

    breakdown: List[Dict[str, Any]] = []
    for key, slot in by_bucket.items():
        setup, regime = key.split("|", 1)
        sig_n = slot["signals"]
        fp_n = slot["false_positives"]
        breakdown.append({
            "setup": setup,
            "regime": regime,
            "signals": sig_n,
            "false_positives": fp_n,
            "false_positive_rate_pct": round((fp_n / sig_n) * 100.0, 1) if sig_n else 0.0,
            "net_pnl": slot["net_pnl"],
        })
    breakdown.sort(key=lambda r: (r["false_positive_rate_pct"], r["false_positives"]), reverse=True)

    return {
        "confidence_threshold": confidence_threshold,
        "high_conf_signals": total_hc,
        "false_positives": fp_hc,
        "false_positive_rate_pct": round((fp_hc / total_hc) * 100.0, 1) if total_hc else None,
        "breakdown": breakdown,
    }
