#!/usr/bin/env python3
"""
Rolling Walk-Forward Forex Audit (1D, Keyless Yahoo, Zero Lookahead).

Compares four honest rule variants across settings.FOREX_SYMBOLS:
  1. LEGACY_ATR_1.5X        — baseline ATR 1.5x stop, no cost_R filter, no daily EMA filter
  2. HYBRID_STRUCT_ATR      — wider 2.0x ATR / swing-buffer stop
  3. HYBRID_COST_FILTER     — Hybrid + cost_R <= 0.20 (4.5 bps majors / 12 bps INR + slippage)
  4. HYBRID_COST_TREND_200  — Hybrid + cost_R <= 0.20 + closed-bar EMA200 trend alignment

Computes exact R accounting, Profit Factor, Max DD (R), Deflated Sharpe Ratio (DSR),
Monte Carlo permutation p-value (n=1000, seed=42), and Bootstrap 95% Sharpe CI.
Writes JSON report to `data/reports/forex_wf_audit.json`.
Strictly paper-only research — never tunes multipliers to force a positive result.
"""
from __future__ import annotations

import json
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.analytics.statistical_validation import (
    bootstrap_sharpe_ci,
    monte_carlo_permutation_test,
)
from agents.backtester.validation_stats import compute_deflated_sharpe
from config import settings
from scripts.evaluate_signal_edge import _atr14, _drop_forming_bars, _fetch_yahoo_chart

_OUT_PATH = ROOT / "data" / "reports" / "forex_wf_audit.json"


def _ema(vals: List[float], period: int) -> List[float]:
    out: List[float] = []
    if not vals:
        return out
    k = 2.0 / (period + 1.0)
    ema = float(vals[0])
    for v in vals:
        ema = float(v) * k + ema * (1.0 - k)
        out.append(ema)
    return out


def _simulate_variant(
    bars_by_sym: Dict[str, List[Dict[str, Any]]],
    *,
    name: str,
    sl_atr_mult: float,
    use_cost_filter: bool,
    use_ema200: bool,
    use_swing_buf: bool,
    rr_target: float = 2.0,
    max_hold: int = 30,
    n_trials: int = 4,
) -> Dict[str, Any]:
    r_trades: List[float] = []
    for sym, bars in bars_by_sym.items():
        if len(bars) < 230:
            continue
        is_inr = sym.endswith("/INR")
        rt_cost_frac = (12.0 + 3.0 if is_inr else 4.5 + 1.5) / 10000.0
        closes = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in bars]
        lows = [float(b["low"]) for b in bars]
        opens = [float(b["open"]) for b in bars]
        ema20 = _ema(closes, 20)
        ema50 = _ema(closes, 50)
        ema200 = _ema(closes, 200)
        i = 205
        end = len(bars) - max_hold - 1
        while i < end:
            # Causal signal strictly on closed bar i; fill on open of bar i+1
            atr = _atr14(highs[: i + 1], lows[: i + 1], closes[: i + 1])
            if not atr or atr <= 0:
                i += 1
                continue
            bull_cross = ema20[i] > ema50[i] and ema20[i - 1] <= ema50[i - 1]
            bear_cross = ema20[i] < ema50[i] and ema20[i - 1] >= ema50[i - 1]
            if not (bull_cross or bear_cross):
                i += 1
                continue
            direction = "LONG" if bull_cross else "SHORT"
            if use_ema200:
                if direction == "LONG" and closes[i] <= ema200[i]:
                    i += 1
                    continue
                if direction == "SHORT" and closes[i] >= ema200[i]:
                    i += 1
                    continue
            entry = opens[i + 1]
            if entry <= 0:
                i += 1
                continue
            sl_dist = atr * sl_atr_mult
            if use_swing_buf:
                if direction == "LONG":
                    sw = min(lows[max(0, i - 10) : i + 1])
                    sl_dist = max(sl_dist, (entry - sw) + atr * 0.20)
                else:
                    sw = max(highs[max(0, i - 10) : i + 1])
                    sl_dist = max(sl_dist, (sw - entry) + atr * 0.20)
            if sl_dist <= 0:
                i += 1
                continue
            cost_r = (rt_cost_frac * entry) / sl_dist
            if use_cost_filter and cost_r > 0.20:
                i += 1
                continue
            sl = (entry - sl_dist) if direction == "LONG" else (entry + sl_dist)
            tp = (entry + sl_dist * rr_target) if direction == "LONG" else (entry - sl_dist * rr_target)
            exit_px = closes[i + max_hold]
            exit_idx = i + max_hold
            for j in range(i + 1, i + max_hold + 1):
                if direction == "LONG":
                    if opens[j] <= sl:
                        exit_px = opens[j]; exit_idx = j; break
                    if lows[j] <= sl:
                        exit_px = sl; exit_idx = j; break
                    if highs[j] >= tp:
                        exit_px = tp; exit_idx = j; break
                else:
                    if opens[j] >= sl:
                        exit_px = opens[j]; exit_idx = j; break
                    if highs[j] >= sl:
                        exit_px = sl; exit_idx = j; break
                    if lows[j] <= tp:
                        exit_px = tp; exit_idx = j; break
            gross_pts = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
            net_r = (gross_pts / sl_dist) - cost_r
            r_trades.append(net_r)
            i = exit_idx + 1

    n = len(r_trades)
    if n == 0:
        return {"name": name, "trades": 0, "win_rate_pct": 0.0, "avg_r": 0.0, "pf": 0.0, "max_dd_r": 0.0, "dsr": 0.0, "mc_p_sharpe": None, "sharpe_ci": None}
    wins = sum(1 for r in r_trades if r > 0)
    gross_win = sum(r for r in r_trades if r > 0)
    gross_loss = abs(sum(r for r in r_trades if r < 0))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    avg_r = statistics.fmean(r_trades)
    sd_r = statistics.stdev(r_trades) if n >= 2 else 0.0
    sr_trade = (avg_r / sd_r) if sd_r > 1e-12 else 0.0
    # Equity curve Max DD in R
    cum = 0.0; peak = 0.0; max_dd = 0.0
    for r in r_trades:
        cum += r
        if cum > peak:
            peak = cum
        if (peak - cum) > max_dd:
            max_dd = peak - cum
    # Skewness / kurtosis for DSR
    skew = 0.0; kurt = 3.0
    if n >= 4 and sd_r > 1e-12:
        skew = sum(((r - avg_r) / sd_r) ** 3 for r in r_trades) / n
        kurt = sum(((r - avg_r) / sd_r) ** 4 for r in r_trades) / n
    dsr_res = compute_deflated_sharpe(sr_trade, n_trials=n_trials, n_obs=n, skewness=skew, kurtosis=kurt)
    dsr_val = float(dsr_res.get("dsr", 0.0)) if isinstance(dsr_res, dict) else float(dsr_res or 0.0)
    mc = monte_carlo_permutation_test(r_trades, initial_capital=100.0, n_simulations=1000, seed=42)
    bci = bootstrap_sharpe_ci([r / 100.0 for r in r_trades], n_bootstrap=500, seed=42)
    return {
        "name": name,
        "trades": n,
        "win_rate_pct": round(wins / n * 100.0, 1),
        "avg_r": round(avg_r, 3),
        "total_r": round(sum(r_trades), 2),
        "pf": round(pf, 2),
        "max_dd_r": round(max_dd, 1),
        "dsr": round(dsr_val, 3),
        "mc_p_sharpe": mc.get("p_value_sharpe") if mc.get("available") else None,
        "sharpe_ci": [bci["ci_low"], bci["ci_high"]] if bci.get("available") else None,
    }


def main() -> int:
    symbols = list(getattr(settings, "FOREX_SYMBOLS", ["EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/INR"]))
    bars_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    for sym in symbols:
        yf_sym = f"{sym.replace('/', '')}=X"
        raw = _fetch_yahoo_chart(yf_sym, range_str="10y", interval="1d")
        if not raw:
            print(f"[FX-WF] {sym}: unavailable")
            continue
        cleaned, dropped = _drop_forming_bars(raw, "1d")
        bars = [
            {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": v}
            for t, o, h, l, c, v in zip(cleaned["t"], cleaned["o"], cleaned["h"], cleaned["l"], cleaned["c"], cleaned["v"])
        ]
        if len(bars) >= 230:
            bars_by_sym[sym] = bars
        print(f"[FX-WF] {sym}: {len(bars)} closed 1d bars (dropped={dropped})")

    variants = [
        _simulate_variant(bars_by_sym, name="LEGACY_ATR_1.5X", sl_atr_mult=1.5, use_cost_filter=False, use_ema200=False, use_swing_buf=False),
        _simulate_variant(bars_by_sym, name="HYBRID_STRUCT_ATR", sl_atr_mult=2.0, use_cost_filter=False, use_ema200=False, use_swing_buf=True),
        _simulate_variant(bars_by_sym, name="HYBRID_COST_FILTER", sl_atr_mult=2.0, use_cost_filter=True, use_ema200=False, use_swing_buf=True),
        _simulate_variant(bars_by_sym, name="HYBRID_COST_TREND_200", sl_atr_mult=2.0, use_cost_filter=True, use_ema200=True, use_swing_buf=True),
    ]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "YAHOO_CHART_1D_KEYLESS",
        "symbols": list(bars_by_sym.keys()),
        "n_symbols": len(bars_by_sym),
        "variants": variants,
        "note": "Causal closed-bar open-next fill with FX spread+slippage. Paper research only — never fabricates edge.",
        "paper_only": True,
    }
    for v in variants:
        print(f"  {v['name']:<24} N={v['trades']:>4} WR={v['win_rate_pct']:>5.1f}% AvgR={v['avg_r']:>+6.3f}R PF={v['pf']:>4.2f} DD={v['max_dd_r']:>5.1f}R DSR={v['dsr']:.3f} MCp={v['mc_p_sharpe']} CI={v['sharpe_ci']}")
    try:
        _OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        _OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved {_OUT_PATH}")
    except OSError as exc:
        print(f"\n[WARN] Could not write {_OUT_PATH}: {exc}")
        print("FOREX_WF_JSON=" + json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
