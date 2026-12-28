"""
Statistical Reliability & Small-Sample Quality Guardrails.

Never hides metrics — attaches explicit sample tier, confidence intervals,
median return, outlier dominance, and return-observation counts so small
paper-trading samples (e.g., N=5) are never misread as proven edge.

Reporting tiers (descriptive, not guaranteed statistical significance):
    N < 30      -> INSUFFICIENT_SAMPLE
    30 <= N < 100  -> LOW_CONFIDENCE
    100 <= N < 250 -> PROVISIONAL
    N >= 250    -> BETTER_VALIDATION_SAMPLE
"""
from __future__ import annotations

import math
from statistics import median
from typing import Any, Dict, List, Optional


def classify_sample_tier(n: int) -> str:
    if n < 30:
        return "INSUFFICIENT_SAMPLE"
    if n < 100:
        return "LOW_CONFIDENCE"
    if n < 250:
        return "PROVISIONAL"
    return "BETTER_VALIDATION_SAMPLE"


def _wilson_ci_95(wins: int, total: int) -> Optional[List[float]]:
    if total <= 0:
        return None
    z = 1.959963984540054
    p = wins / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return [round(max(0.0, (center - half) * 100.0), 1), round(min(100.0, (center + half) * 100.0), 1)]


def _mean_ci_95(values: List[float]) -> Optional[List[float]]:
    n = len(values)
    if n < 2:
        return None
    mu = sum(values) / n
    var = sum((x - mu) ** 2 for x in values) / (n - 1)
    sd = math.sqrt(max(0.0, var))
    se = sd / math.sqrt(n)
    # Normal approximation for display; widen slightly for very small N (<30) via t-like 2.26
    z = 1.95996 if n >= 30 else 2.262
    return [round(mu - z * se, 2), round(mu + z * se, 2)]


def evaluate_sample_quality(
    net_pnls: List[float],
    win_pnls: List[float],
    loss_pnls: List[float],
    daily_pnl_map: Dict[str, float],
    initial_capital: float,
    unmodeled_cost_count: int = 0,
) -> Dict[str, Any]:
    """Compute reliability metadata, CIs, Profit Factor, Sharpe/Sortino, and outlier diagnostics."""
    n = len(net_pnls)
    tier = classify_sample_tier(n)
    is_reliable = n >= 30
    wins_n = len(win_pnls)
    losses_n = len(loss_pnls)
    be_n = max(0, n - wins_n - losses_n)

    gross_profit = sum(win_pnls)
    gross_loss_abs = abs(sum(loss_pnls))
    zero_loss_flag = losses_n == 0 and n > 0
    if gross_loss_abs > 0:
        pf: Optional[float] = round(gross_profit / gross_loss_abs, 2)
    else:
        pf = None

    avg_win = round(gross_profit / wins_n, 2) if wins_n else 0.0
    avg_loss = round(sum(loss_pnls) / losses_n, 2) if losses_n else 0.0
    expectancy = round(sum(net_pnls) / n, 2) if n else 0.0
    med_pnl = round(float(median(net_pnls)), 2) if n else 0.0
    wr_pct = round((wins_n / n) * 100.0, 2) if n else None

    # Outlier dominance (e.g. DOGEUSDT single win carrying entire ledger)
    total_abs = sum(abs(x) for x in net_pnls)
    total_net = sum(net_pnls)
    if n > 0 and total_abs > 0:
        best_val = max(net_pnls)
        worst_val = min(net_pnls)
        best_share_pct = round((abs(best_val) / total_abs) * 100.0, 1)
        excl_best = round(total_net - best_val, 2)
        sign_flipped = (total_net > 0 and excl_best < 0) or (total_net < 0 and excl_best > 0)
        outlier_dominated = bool(best_share_pct >= 60.0 or sign_flipped)
    else:
        best_val = 0.0
        worst_val = 0.0
        best_share_pct = 0.0
        excl_best = 0.0
        sign_flipped = False
        outlier_dominated = False

    # Sharpe / Sortino: explicitly keep daily return observation count distinct from trade count
    daily_vals = [float(v) for v in (daily_pnl_map or {}).values() if abs(float(v)) > 1e-9]
    daily_obs = len(daily_vals)
    base_cap = max(float(initial_capital or 1.0), 1.0)
    sharpe: Optional[float] = None
    sortino: Optional[float] = None
    sharpe_basis = "UNAVAILABLE"
    sharpe_obs = 0

    def _calc_ratios(rets: List[float], annualize: bool) -> tuple[Optional[float], Optional[float]]:
        m = len(rets)
        if m < 2:
            return None, None
        mu = sum(rets) / m
        var = sum((x - mu) ** 2 for x in rets) / (m - 1)
        sd = math.sqrt(max(0.0, var))
        if sd <= 0:
            return 0.0, 0.0
        factor = math.sqrt(252.0) if annualize else 1.0
        sh = (mu / sd) * factor
        neg = [x for x in rets if x < 0]
        if len(neg) > 1:
            n_mu = sum(neg) / len(neg)
            n_sd = math.sqrt(max(0.0, sum((x - n_mu) ** 2 for x in neg) / (len(neg) - 1)))
            so = (mu / n_sd) * factor if n_sd > 0 else sh
        else:
            so = sh
        return round(sh, 2), round(so, 2)

    if daily_obs >= 2:
        d_rets = [v / base_cap for v in daily_vals]
        sharpe, sortino = _calc_ratios(d_rets, annualize=True)
        sharpe_basis = "DAILY_ANNUALIZED" if daily_obs >= 20 else "DAILY_ANNUALIZED_FEW_OBS"
        sharpe_obs = daily_obs
    elif n >= 2:
        t_rets = [v / base_cap for v in net_pnls]
        sharpe, sortino = _calc_ratios(t_rets, annualize=False)
        sharpe_basis = "PER_TRADE_UNANNUALIZED"
        sharpe_obs = n

    warnings: List[str] = []
    if n < 30:
        warnings.append(f"Small sample (N={n} < 30): {tier}. Ratios are informational only.")
    if zero_loss_flag:
        warnings.append("Zero losing trades recorded — Profit Factor is undefined (None).")
    if outlier_dominated:
        warnings.append(
            f"Outlier dominated: best trade accounts for {best_share_pct}% of |P&L|; "
            f"Net P&L excluding best trade = ₹{excl_best:,.2f}."
        )
    if sharpe_basis in ("PER_TRADE_UNANNUALIZED", "DAILY_ANNUALIZED_FEW_OBS"):
        warnings.append(f"Sharpe basis is {sharpe_basis} ({sharpe_obs} obs) — not reliable for comparison.")
    if unmodeled_cost_count > 0:
        warnings.append(f"{unmodeled_cost_count} trade(s) lack modeled fees/costs (GROSS_ONLY_UNMODELED).")

    return {
        "sample_status": tier,
        "is_reliable": is_reliable,
        "sample_size_trades": n,
        "return_observations_count": sharpe_obs,
        "wins": wins_n,
        "losses": losses_n,
        "breakevens": be_n,
        "win_rate_pct": wr_pct,
        "win_rate_ci_95": _wilson_ci_95(wins_n, n),
        "net_expectancy_inr": expectancy,
        "expectancy_ci_95": _mean_ci_95(net_pnls),
        "median_trade_pnl_inr": med_pnl,
        "avg_win_inr": avg_win,
        "avg_loss_inr": avg_loss,
        "best_trade_inr": round(best_val, 2),
        "worst_trade_inr": round(worst_val, 2),
        "profit_factor": pf,
        "profit_factor_reliable": bool(is_reliable and pf is not None),
        "zero_loss_flag": zero_loss_flag,
        "sharpe_ratio": sharpe,
        "sortino_ratio": sortino,
        "sharpe_basis": sharpe_basis,
        "sharpe_reliable": bool(daily_obs >= 20),
        "outlier_analysis": {
            "best_trade_inr": round(best_val, 2),
            "top_trade_share_of_abs_pnl_pct": best_share_pct,
            "net_pnl_excluding_best_trade_inr": excl_best,
            "sign_flipped_without_best": sign_flipped,
            "outlier_dominated": outlier_dominated,
        },
        "warnings": warnings,
    }
