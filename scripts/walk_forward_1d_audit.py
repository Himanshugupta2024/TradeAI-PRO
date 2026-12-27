#!/usr/bin/env python3
"""
Phase 2 Rolling Walk-Forward 1D Audit (Zero-Cost, Paper-Only, Read-Only).

Tests whether daily swing/trend strategies hold up across MULTIPLE market cycles
(not a single lucky 70/30 split):
  - Fetches 10y Yahoo `1d` (`NSE_EQUITY`, `COMMODITY`, `FOREX`) + full Binance `1d` (`CRYPTO`).
  - Rolling 12-month train / 6-month test windows (step = 6 months, non-overlapping test slices).
  - Compares 4 fixed, untuned rules:
      1. BASELINE_TL      (pivot trendline breakout)
      2. IDEA_B_VOL_TL    (pivot trendline breakout + volume > 20-day mean; skips FX)
      3. DONCHIAN_20      (close > prior 20-bar high / < prior 20-bar low)
      4. DONCHIAN_55      (close > prior 55-bar high / < prior 55-bar low)
  - Sweeps `max_hold` in `(24, 40, 60)` bars (unchanged 1.35x ATR SL, 2.0R TP1, 3.2R TP2, 0% scale-out).
  - Stratifies OOS trades by unified regime and failure taxonomy
    (`STOP_TOO_TIGHT`, `CHOP_STOP`, `COST_DRAG`, `FALSE_BREAKOUT`, `ADVERSE_MOVE`).
  - Runs 1,000x direction-randomized baseline + Deflated Sharpe Ratio on pooled OOS trades.
"""
from __future__ import annotations

import argparse
import bisect
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.backtester.validation_stats import compute_deflated_sharpe
from agents.execution.contract_specs import compute_roundtrip_cost_breakdown, simulate_realistic_fill
from agents.feature_engine.regime_engine import evaluate_unified_regime
from scripts.evaluate_signal_edge import (
    DEFAULT_COMMODITY,
    DEFAULT_CRYPTO,
    DEFAULT_FOREX,
    DEFAULT_NSE,
    _atr14,
    _check_volume_reliability,
    _detect_breakout_fast,
    _drop_forming_bars,
    _fetch_binance,
    _fetch_yahoo_chart,
    _precompute_pivots,
    _resolve_bt_spec,
    _simulate_trade_path,
)

STRATEGIES = ("BASELINE_TL", "IDEA_B_VOL_TL", "DONCHIAN_20", "DONCHIAN_55")


def classify_failure_tag(trade: Dict[str, Any], cost_r: float) -> Optional[str]:
    """Assign an objective failure taxonomy label to losing trades (net_r < 0)."""
    if float(trade.get("net_r", 0.0)) >= 0.0:
        return None
    gross_r = float(trade.get("gross_r", 0.0))
    if gross_r >= 0.0 and float(trade.get("net_r", 0.0)) < 0.0:
        return "COST_DRAG"
    if trade.get("post_sl_outcome") == "STOPPED_OUT_THEN_TARGET_REACHED":
        return "STOP_TOO_TIGHT"
    if str(trade.get("regime") or "").upper() in ("CHOPPY", "RANGING", "LOW_VOLATILITY"):
        return "CHOP_STOP"
    mfe_r = float(trade.get("mfe_r", 0.0))
    if mfe_r < 0.25:
        return "FALSE_BREAKOUT"
    if cost_r > 0.15:
        return "COST_DRAG"
    return "ADVERSE_MOVE"


def _detect_donchian(h: List[float], l: List[float], c: List[float], idx: int, period: int) -> Optional[Dict[str, Any]]:
    if idx < period + 1:
        return None
    prior_hi = max(float(x) for x in h[idx - period : idx])
    prior_lo = min(float(x) for x in l[idx - period : idx])
    cl = float(c[idx])
    prev_cl = float(c[idx - 1])
    if cl > prior_hi and prev_cl <= prior_hi:
        return {"direction": "LONG", "line": prior_hi}
    if cl < prior_lo and prev_cl >= prior_lo:
        return {"direction": "SHORT", "line": prior_lo}
    return None


def _run_rolling_windows_for_series(
    bars: Dict[str, List[Any]],
    *,
    market: str,
    symbol: str,
    strategy: str,
    max_hold: int,
    train_days: int = 365,
    test_days: int = 182,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Simulate non-overlapping rolling 6-month OOS windows causally."""
    o, h, l, c, v, ts_list = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"], bars["t"]
    n = len(c)
    if n < 260:
        return [], "INSUFFICIENT_BARS"
    if strategy == "IDEA_B_VOL_TL":
        ok_v, _, v_reason = _check_volume_reliability(v, market)
        if not ok_v:
            return [], f"SKIP_VOL:{v_reason}"

    epochs = [
        (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)).timestamp()
        for dt in ts_list
    ]
    start_dt = ts_list[0].replace(tzinfo=timezone.utc) if ts_list[0].tzinfo is None else ts_list[0].astimezone(timezone.utc)
    end_dt = ts_list[-1].replace(tzinfo=timezone.utc) if ts_list[-1].tzinfo is None else ts_list[-1].astimezone(timezone.utc)
    first_test_start = start_dt + timedelta(days=train_days)

    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market)
    cost_bd = compute_roundtrip_cost_breakdown(symbol, market_hint=market)
    rt_cost_frac = float(cost_bd["total_frac_rt"])
    p_hi, p_lo = _precompute_pivots(h, l, 3, 3)

    oos_trades: List[Dict[str, Any]] = []
    win_start = first_test_start
    win_id = 0
    while win_start < end_dt:
        win_end = win_start + timedelta(days=test_days)
        i_start = max(60, bisect.bisect_left(epochs, win_start.timestamp()))
        i_end = min(n - 2, bisect.bisect_left(epochs, win_end.timestamp()))
        if i_end > i_start + 5:
            cooldown_until = i_start
            win_tag = f"W{win_id:02d}_{win_start.strftime('%Y%m')}"
            for idx in range(i_start, i_end):
                if idx < cooldown_until:
                    continue
                if strategy in ("BASELINE_TL", "IDEA_B_VOL_TL"):
                    sig = _detect_breakout_fast(h, l, c, idx, p_hi, p_lo, 3)
                elif strategy == "DONCHIAN_20":
                    sig = _detect_donchian(h, l, c, idx, 20)
                else:
                    sig = _detect_donchian(h, l, c, idx, 55)
                if not sig:
                    continue
                direction = sig["direction"]
                # NSE cash overnight SHORT stays excluded from cash cluster
                if market == "NSE_EQUITY" and direction == "SHORT":
                    continue
                if strategy == "IDEA_B_VOL_TL":
                    if idx < 20:
                        continue
                    avg_v = sum(float(x) for x in v[idx - 20 : idx]) / 20.0
                    if avg_v <= 0 or float(v[idx]) <= avg_v:
                        continue

                s0 = max(0, idx - 220)
                atr = _atr14(h[s0 : idx + 1], l[s0 : idx + 1], c[s0 : idx + 1])
                if atr <= 0:
                    continue
                entry = float(c[idx])
                risk = max(atr * 1.35, entry * 0.0025)
                if (rt_cost_frac * entry) / risk > 0.20 + 1e-12:
                    continue
                sl = (entry - risk) if direction == "LONG" else (entry + risk)
                tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
                tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)

                sim_in = simulate_realistic_fill(direction, entry, spec=bt_spec, is_entry=True)
                ef = float(sim_in["fill_price"]) or entry
                risk_f = (ef - sl) if direction == "LONG" else (sl - ef)
                rew_f = (tp1 - ef) if direction == "LONG" else (ef - tp1)
                if risk_f <= 0 or (rew_f / risk_f) + 1e-9 < 1.5:
                    continue

                reg_info = evaluate_unified_regime(c[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1], volumes=v[s0 : idx + 1])
                actual = _simulate_trade_path(
                    o, h, l, c,
                    idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
                    max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                )
                opp_d = "SHORT" if direction == "LONG" else "LONG"
                opp_sl = (entry - risk) if opp_d == "LONG" else (entry + risk)
                opp_t1 = (entry + risk * 2.0) if opp_d == "LONG" else max(1e-6, entry - risk * 2.0)
                opp_t2 = (entry + risk * 3.2) if opp_d == "LONG" else max(1e-6, entry - risk * 3.2)
                opp = _simulate_trade_path(
                    o, h, l, c,
                    idx=idx, direction=opp_d, entry=entry, sl=opp_sl, tp1=opp_t1, tp2=opp_t2,
                    max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                )
                rec = {
                    "window": win_tag,
                    "market": market,
                    "symbol": symbol,
                    "direction": direction,
                    "regime": reg_info["regime"],
                    "gross_r": actual["gross_r"],
                    "cost_r": actual["cost_r"],
                    "net_r": actual["net_r"],
                    "mfe_r": actual["mfe_r"],
                    "mae_r": actual["mae_r"],
                    "post_sl_outcome": actual["post_sl_outcome"],
                    "rand_long_net_r": actual["net_r"] if direction == "LONG" else opp["net_r"],
                    "rand_short_net_r": actual["net_r"] if direction == "SHORT" else opp["net_r"],
                }
                rec["failure_tag"] = classify_failure_tag(rec, actual["cost_r"])
                oos_trades.append(rec)
                cooldown_until = actual["exit_idx"] + 2
        win_start = win_end
        win_id += 1

    return oos_trades, None


def _random_1000(trades: List[Dict[str, Any]], seed: int = 42) -> Tuple[float, float, float]:
    if not trades:
        return 0.0, 0.0, 0.0
    n = len(trades)
    actual_mean = sum(float(t["net_r"]) for t in trades) / n
    rng = random.Random(seed)
    means = []
    for _ in range(1000):
        tot = 0.0
        for t in trades:
            tot += float(t["rand_long_net_r"]) if rng.random() < 0.5 else float(t["rand_short_net_r"])
        means.append(tot / n)
    means.sort()
    beat = sum(1 for x in means if actual_mean > x) / 10.0
    return means[500], means[950], beat


def _summarize(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "gross_r": 0.0, "cost_r": 0.0, "net_r": 0.0, "pf": 0.0, "dsr": None}
    rs = [float(t["net_r"]) for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [abs(r) for r in rs if r < 0]
    pf = sum(wins) / sum(losses) if losses else 99.9
    dsr_val = None
    if len(rs) >= 30:
        mean_r = statistics.mean(rs)
        std_r = statistics.stdev(rs)
        if std_r > 1e-12:
            n = len(rs)
            m3 = sum(((x - mean_r) / std_r) ** 3 for x in rs) / n
            m4 = sum(((x - mean_r) / std_r) ** 4 for x in rs) / n
            dsr_res = compute_deflated_sharpe(mean_r / std_r, n_obs=n, n_trials=12, skewness=m3, kurtosis=m4)
            dsr_val = dsr_res.get("dsr")
    return {
        "n": len(rs),
        "wr": 100.0 * len(wins) / len(rs),
        "gross_r": statistics.mean(float(t["gross_r"]) for t in trades),
        "cost_r": statistics.mean(float(t["cost_r"]) for t in trades),
        "net_r": statistics.mean(rs),
        "pf": pf,
        "dsr": dsr_val,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--holds", default="24,40,60")
    ap.add_argument("--markets", default="crypto,nse,commodity,forex")
    args = ap.parse_args()
    holds = [int(x.strip()) for x in args.holds.split(",") if x.strip()]
    mkts = {x.strip().lower() for x in args.markets.split(",") if x.strip()}

    print("Loading 10y Yahoo 1d + full Binance 1d bars...")
    series: List[Tuple[str, str, Dict[str, List[Any]]]] = []
    if "crypto" in mkts:
        for s in DEFAULT_CRYPTO:
            b = _fetch_binance(s, "1d", 2500)
            if b:
                b, _ = _drop_forming_bars(b, "1d")
                series.append(("CRYPTO", s, b))
    if "nse" in mkts:
        for s in DEFAULT_NSE:
            b = _fetch_yahoo_chart(s, "10y", "1d")
            if b:
                b, _ = _drop_forming_bars(b, "1d")
                series.append(("NSE_EQUITY", s, b))
    if "commodity" in mkts:
        for s in DEFAULT_COMMODITY:
            b = _fetch_yahoo_chart(s, "10y", "1d")
            if b:
                b, _ = _drop_forming_bars(b, "1d")
                series.append(("COMMODITY", s, b))
    if "forex" in mkts:
        for s in DEFAULT_FOREX:
            b = _fetch_yahoo_chart(s, "10y", "1d")
            if b:
                b, _ = _drop_forming_bars(b, "1d")
                series.append(("FOREX", s, b))

    print(f"Loaded {len(series)} 1d series.")
    for m, s, b in series[:6]:
        print(f"  sample {m:10s} {s:12s}: {len(b['c'])} bars ({b['t'][0].date()} -> {b['t'][-1].date()})")

    for hold in holds:
        print(f"\n================ ROLLING 12m/6m WALK-FORWARD (1d, max_hold={hold}) ================")
        for strat in STRATEGIES:
            all_tr: List[Dict[str, Any]] = []
            for mkt, sym, b in series:
                trs, _skip = _run_rolling_windows_for_series(b, market=mkt, symbol=sym, strategy=strat, max_hold=hold)
                all_tr.extend(trs)
            sm = _summarize(all_tr)
            rmed, rp95, beat = _random_1000(all_tr)
            by_win: Dict[str, List[float]] = defaultdict(list)
            for t in all_tr:
                by_win[t["window"]].append(float(t["net_r"]))
            pos_wins = sum(1 for rs in by_win.values() if rs and statistics.mean(rs) > 0)
            tot_wins = len(by_win)
            print(
                f"  {strat:14s} | N={sm['n']:4d} | WR={sm['wr']:5.1f}% | GrossR={sm['gross_r']:+.4f} | "
                f"CostR={sm['cost_r']:.4f} | NetR={sm['net_r']:+.4f} | PF={sm['pf']:.2f} | "
                f"RandMed={rmed:+.4f} p95={rp95:+.4f} Beat={beat:5.1f}% | PosWin={pos_wins}/{tot_wins}"
            )
            # Market breakdown for max_hold=40 (middle baseline) or all positive strategies
            if hold == holds[len(holds) // 2] or sm["net_r"] > 0:
                by_m: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
                for t in all_tr:
                    by_m[t["market"]].append(t)
                for mk in sorted(by_m):
                    ms = _summarize(by_m[mk])
                    print(f"      {mk:11s} | N={ms['n']:4d} | WR={ms['wr']:5.1f}% | NetR={ms['net_r']:+.4f} | PF={ms['pf']:.2f}")
                by_reg: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
                for t in all_tr:
                    by_reg[t["regime"]].append(t)
                reg_parts = [f"{rk}:{statistics.mean(float(x['net_r']) for x in rv):+.3f}({len(rv)})" for rk, rv in sorted(by_reg.items())]
                print(f"      REGIMES: {' | '.join(reg_parts)}")
                fails = Counter(t["failure_tag"] for t in all_tr if t.get("failure_tag"))
                if fails:
                    print(f"      FAILS  : {dict(fails.most_common())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
