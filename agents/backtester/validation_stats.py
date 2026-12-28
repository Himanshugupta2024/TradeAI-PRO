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


def sample_skew_kurt(values: Iterable[float]) -> Dict[str, Any]:
    """
    Compute sample skewness and Pearson kurtosis (normal = 3.0) for DSR adjustment.
    Falls back to Gaussian (0.0, 3.0) only when n < 4 or variance == 0, flagged explicitly.
    """
    xs = [float(x) for x in values if x is not None and math.isfinite(float(x))]
    n = len(xs)
    if n < 4:
        return {"skewness": 0.0, "kurtosis": 3.0, "moments_basis": "GAUSSIAN_FALLBACK", "n": n}
    mean = sum(xs) / n
    diffs = [x - mean for x in xs]
    m2 = sum(d * d for d in diffs) / n
    if m2 <= 1e-18:
        return {"skewness": 0.0, "kurtosis": 3.0, "moments_basis": "ZERO_VARIANCE", "n": n}
    m3 = sum(d * d * d for d in diffs) / n
    m4 = sum(d * d * d * d for d in diffs) / n
    skew = m3 / (m2 ** 1.5)
    kurt = max(1.0, m4 / (m2 * m2))
    return {
        "skewness": round(float(skew), 4),
        "kurtosis": round(float(kurt), 4),
        "moments_basis": "SAMPLE_MOMENTS",
        "n": n,
    }


def resolve_trial_count(
    *,
    variants_in_run: int,
    param_combos: int = 1,
    recorded_prior_trials: int = 0,
    explicit_override: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Single authoritative research-trial accounting helper for DSR across
    full summaries, chronological IS/Val/OOS splits, and walk-forward windows.
    """
    if explicit_override is not None and int(explicit_override) >= 1:
        n_tr = int(explicit_override)
        return {
            "n_trials": n_tr,
            "trial_source": "USER_OVERRIDE",
            "variants_in_run": max(1, int(variants_in_run or 1)),
            "param_combos": max(1, int(param_combos or 1)),
            "recorded_prior_trials": max(0, int(recorded_prior_trials or 0)),
        }
    v_run = max(1, int(variants_in_run or 1))
    p_comb = max(1, int(param_combos or 1))
    prior = max(0, int(recorded_prior_trials or 0))
    run_trials = v_run * p_comb
    total = max(run_trials, prior)
    source = "RUN_PLUS_DB_REGISTRY" if prior > run_trials else "RUN_VARIANTS"
    return {
        "n_trials": total,
        "trial_source": source,
        "variants_in_run": v_run,
        "param_combos": p_comb,
        "recorded_prior_trials": prior,
    }


def purged_chronological_splits(
    trades: List[Dict[str, Any]],
    *,
    n_trials: int,
    purge_bars: int = 0,
    summarize_fn,
) -> Dict[str, Any]:
    """
    Chronological 60% IS / 20% Validation / 20% OOS split with overlap purging.
    Any trade in IS (or Val) whose [entry_idx, exit_idx] overlaps the boundary
    of the next fold (or falls inside `purge_bars`) is removed from the earlier fold
    so overlapping trade horizons cannot leak future outcomes across boundaries.
    """
    ordered = sorted(trades, key=lambda x: str(x.get("decision_ts", "")))
    n = len(ordered)
    if n < 15:
        return {
            "status": "INSUFFICIENT_VALIDATION",
            "n_trials": int(n_trials),
            "purge_bars": int(purge_bars),
            "purged_trades_count": 0,
            "is": summarize_fn(ordered, n_trials=n_trials),
            "val": None,
            "oos": None,
            "note": "Need >= 15 trades for 60/20/20 purged validation split.",
        }

    i1 = int(n * 0.60)
    i2 = int(n * 0.80)
    raw_is = ordered[:i1]
    raw_val = ordered[i1:i2]
    oos_trades = ordered[i2:]

    purged = 0

    def _purge_against(prev_fold: List[Dict[str, Any]], next_fold: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        nonlocal purged
        if not prev_fold or not next_fold:
            return prev_fold
        next_start_idx = next_fold[0].get("entry_idx", next_fold[0].get("idx"))
        next_start_ts = str(next_fold[0].get("decision_ts", ""))
        kept: List[Dict[str, Any]] = []
        for t in prev_fold:
            t_exit_idx = t.get("exit_idx")
            if isinstance(next_start_idx, (int, float)) and isinstance(t_exit_idx, (int, float)):
                if t_exit_idx >= (next_start_idx - max(0, int(purge_bars))):
                    purged += 1
                    continue
            elif t.get("exit_ts") and next_start_ts and str(t["exit_ts"]) >= next_start_ts:
                purged += 1
                continue
            kept.append(t)
        return kept

    is_trades = _purge_against(raw_is, raw_val)
    val_trades = _purge_against(raw_val, oos_trades)

    status = "SPLIT_60_20_20"
    if len(is_trades) < 3 or len(val_trades) < 3 or len(oos_trades) < 3:
        status = "INSUFFICIENT_VALIDATION"

    return {
        "status": status,
        "purge_enabled": True,
        "n_trials": int(n_trials),
        "purge_bars": int(purge_bars),
        "purged_trades_count": purged,
        "is": summarize_fn(is_trades, n_trials=n_trials),
        "val": summarize_fn(val_trades, n_trials=n_trials),
        "oos": summarize_fn(oos_trades, n_trials=n_trials),
        "note": "Single purged chronological split — not proof of robustness without multi-window WF.",
    }


def evaluate_wf_stability(windows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize walk-forward window stability and flag single-split fragility."""
    valid = [w for w in (windows or []) if w and int(w.get("trades", 0)) > 0]
    if not valid:
        return {"status": "INSUFFICIENT_VALIDATION", "windows": 0, "positive_window_ratio": None, "median_oos_expr": None, "warning": "NO_VALID_WINDOWS"}
    pos = sum(1 for w in valid if float(w.get("expectancy_r", 0.0)) > 0)
    exps = sorted(float(w.get("expectancy_r", 0.0)) for w in valid)
    mid = len(exps) // 2
    med = exps[mid] if len(exps) % 2 == 1 else (exps[mid - 1] + exps[mid]) / 2.0
    warn = "SINGLE_SPLIT_NOT_SUFFICIENT" if len(valid) < 2 else None
    return {
        "status": "COMPUTED" if len(valid) >= 2 else "INSUFFICIENT_VALIDATION",
        "windows": len(valid),
        "positive_windows": pos,
        "positive_window_ratio": round(pos / len(valid), 3),
        "median_oos_expr": round(med, 3),
        "warning": warn,
    }
