#!/usr/bin/env python3
"""
10-Year Rolling Walk-Forward Audit for 'Simple Trading Book' Patterns (1D, Read-Only).

Tests deterministic chart & candlestick patterns strictly on confirmed closed bars
across 22 real 1d series (`CRYPTO`, `COMMODITY`, `NSE_EQUITY`, `FOREX` reported
separately) with:
  - Rolling 12m train / 6m non-overlapping OOS windows (`max_hold=60`, `0%` runner).
  - Stop modes: `FIXED_2.50x` and `CHAND_2.0_T3.0`.
  - Exact fees/spread/slippage (`contract_specs.py`), gap-through open fills, SL-first.
  - 1,000x direction-randomized baseline + Deflated Sharpe Ratio (`n_trials = 16`).
  - Chronological Era split: `2017-2022` vs `2023-2026`.

Zero live config changes — patterns must pass DSR >= 0.90 + both eras > 0 before
ever being considered for optional paper alert scanning.
"""
from __future__ import annotations

import argparse
import bisect
import random
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.market_intelligence.chart_patterns import (
    _find_confirmed_pivots,
    detect_candle_patterns,
    detect_chart_patterns,
)
from scripts.evaluate_signal_edge import (
    DEFAULT_COMMODITY,
    DEFAULT_CRYPTO,
    DEFAULT_FOREX,
    DEFAULT_NSE,
    _atr14,
    _drop_forming_bars,
    _fetch_binance,
    _fetch_yahoo_chart,
    _resolve_bt_spec,
    _simulate_trade_path,
)
from scripts.stop_width_wf_audit import _calc_dsr_dict, _max_dd_r, _simulate_chandelier_path
from scripts.walk_forward_1d_audit import _detect_donchian
from agents.execution.contract_specs import compute_roundtrip_cost_breakdown, simulate_realistic_fill

STRATEGIES: Tuple[str, ...] = (
    "RECTANGLE_BREAKOUT",
    "SYMMETRICAL_TRIANGLE",
    "DOUBLE_TOP_BOTTOM",
    "HEAD_AND_SHOULDERS",
    "TRIPLE_TOP_BOTTOM",
    "FLAG_PENNANT",
    "CANDLE_3_TREND",
    "DONCHIAN_55_BENCH",
)

STOP_MODES: Tuple[Dict[str, Any], ...] = (
    {"name": "FIXED_2.50x", "mode": "FIXED", "init_atr": 2.50, "trail_atr": 0.0},
    {"name": "CHAND_2.0_T3.0", "mode": "CHAND", "init_atr": 2.00, "trail_atr": 3.00},
)


def _match_strategy(
    strat: str,
    o: List[float],
    h: List[float],
    l: List[float],
    c: List[float],
    idx: int,
    atr: float,
) -> Optional[str]:
    if strat == "DONCHIAN_55_BENCH":
        d = _detect_donchian(h, l, c, idx, 55)
        return d["direction"] if d else None
    s0 = max(0, idx - 85)
    os_, hs, ls, cs = o[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1], c[s0 : idx + 1]
    if strat == "CANDLE_3_TREND":
        cp, _, _ = detect_candle_patterns(os_, hs, ls, cs, atr)
        for item in cp:
            if item["pattern"] == "THREE_WHITE_SOLDIERS":
                return "LONG"
            if item["pattern"] == "THREE_BLACK_CROWS":
                return "SHORT"
        return None
    p_hi, p_lo = _find_confirmed_pivots(hs, ls, left=2, right=2, lookback=80)
    pats = detect_chart_patterns(hs, ls, cs, p_hi, p_lo, atr)
    target_names = {
        "RECTANGLE_BREAKOUT": {"BULLISH_RECTANGLE", "BEARISH_RECTANGLE"},
        "SYMMETRICAL_TRIANGLE": {"SYMMETRICAL_TRIANGLE"},
        "DOUBLE_TOP_BOTTOM": {"DOUBLE_TOP", "DOUBLE_BOTTOM"},
        "HEAD_AND_SHOULDERS": {"HEAD_AND_SHOULDERS", "INVERSE_HEAD_AND_SHOULDERS"},
        "TRIPLE_TOP_BOTTOM": {"TRIPLE_TOP", "TRIPLE_BOTTOM"},
        "FLAG_PENNANT": {"BULL_FLAG", "BEAR_FLAG", "BULL_PENNANT", "BEAR_PENNANT"},
    }[strat]
    for p in pats:
        if p.get("pattern") in target_names and p.get("confirmed"):
            if p.get("bias") == "BULLISH":
                return "LONG"
            if p.get("bias") == "BEARISH":
                return "SHORT"
    return None


def _run_series(
    bars: Dict[str, List[Any]],
    *,
    market: str,
    symbol: str,
    strat: str,
    stop_cfg: Dict[str, Any],
    max_hold: int = 60,
    train_days: int = 365,
    test_days: int = 182,
) -> List[Dict[str, Any]]:
    o, h, l, c, ts_list = bars["o"], bars["h"], bars["l"], bars["c"], bars["t"]
    n = len(c)
    if n < 260:
        return []
    epochs = [
        (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)).timestamp()
        for dt in ts_list
    ]
    start_dt = ts_list[0].replace(tzinfo=timezone.utc) if ts_list[0].tzinfo is None else ts_list[0].astimezone(timezone.utc)
    end_dt = ts_list[-1].replace(tzinfo=timezone.utc) if ts_list[-1].tzinfo is None else ts_list[-1].astimezone(timezone.utc)
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market)
    rt_cost_frac = float(compute_roundtrip_cost_breakdown(symbol, market_hint=market)["total_frac_rt"])
    init_mult = float(stop_cfg["init_atr"])
    mode = stop_cfg["mode"]
    trail_mult = float(stop_cfg["trail_atr"])

    out: List[Dict[str, Any]] = []
    win_start = start_dt + timedelta(days=train_days)
    while win_start < end_dt:
        win_end = win_start + timedelta(days=test_days)
        i_start = max(60, bisect.bisect_left(epochs, win_start.timestamp()))
        i_end = min(n - 2, bisect.bisect_left(epochs, win_end.timestamp()))
        if i_end > i_start + 5:
            cooldown = i_start
            for idx in range(i_start, i_end):
                if idx < cooldown:
                    continue
                s0 = max(0, idx - 220)
                atr = _atr14(h[s0 : idx + 1], l[s0 : idx + 1], c[s0 : idx + 1])
                if atr <= 0:
                    continue
                direction = _match_strategy(strat, o, h, l, c, idx, atr)
                if not direction:
                    continue
                if market == "NSE_EQUITY" and direction == "SHORT":
                    continue
                entry = float(c[idx])
                risk = max(atr * init_mult, entry * 0.0025)
                if (rt_cost_frac * entry) / risk > 0.20 + 1e-12:
                    continue
                sl = (entry - risk) if direction == "LONG" else (entry + risk)
                opp_d = "SHORT" if direction == "LONG" else "LONG"
                opp_sl = (entry - risk) if opp_d == "LONG" else (entry + risk)
                if mode == "FIXED":
                    tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
                    tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)
                    ef = float(simulate_realistic_fill(direction, entry, spec=bt_spec, is_entry=True)["fill_price"]) or entry
                    risk_f = (ef - sl) if direction == "LONG" else (sl - ef)
                    rew_f = (tp1 - ef) if direction == "LONG" else (ef - tp1)
                    if risk_f <= 0 or (rew_f / risk_f) + 1e-9 < 1.5:
                        continue
                    actual = _simulate_trade_path(o, h, l, c, idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2, max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt)
                    ot1 = (entry + risk * 2.0) if opp_d == "LONG" else max(1e-6, entry - risk * 2.0)
                    ot2 = (entry + risk * 3.2) if opp_d == "LONG" else max(1e-6, entry - risk * 3.2)
                    opp = _simulate_trade_path(o, h, l, c, idx=idx, direction=opp_d, entry=entry, sl=opp_sl, tp1=ot1, tp2=ot2, max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt)
                else:
                    actual = _simulate_chandelier_path(o, h, l, c, idx=idx, direction=direction, entry=entry, sl=sl, trail_atr_mult=trail_mult, max_hold=max_hold, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt)
                    opp = _simulate_chandelier_path(o, h, l, c, idx=idx, direction=opp_d, entry=entry, sl=opp_sl, trail_atr_mult=trail_mult, max_hold=max_hold, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt)
                out.append({
                    "exit_epoch": epochs[actual["exit_idx"]],
                    "market": market,
                    "net_r": actual["net_r"],
                    "cost_r": actual["cost_r"],
                    "rand_long_net_r": actual["net_r"] if direction == "LONG" else opp["net_r"],
                    "rand_short_net_r": actual["net_r"] if direction == "SHORT" else opp["net_r"],
                })
                cooldown = actual["exit_idx"] + 2
        win_start = win_end
    return out


def _stats(trades: List[Dict[str, Any]], n_trials: int = 16) -> Dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "cost_r": 0.0, "net_r": 0.0, "pf": 0.0, "dd": 0.0, "dsr": None, "risk": "UNK"}
    rs = [float(t["net_r"]) for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [abs(r) for r in rs if r < 0]
    d = _calc_dsr_dict(rs, n_trials=n_trials)
    return {
        "n": len(rs),
        "wr": 100.0 * len(wins) / len(rs),
        "cost_r": statistics.mean(float(t["cost_r"]) for t in trades),
        "net_r": statistics.mean(rs),
        "pf": sum(wins) / sum(losses) if losses else 99.9,
        "dd": _max_dd_r(trades),
        "dsr": d.get("dsr"),
        "risk": (d.get("overfit_risk") or "UNK")[:3],
    }


def _beat_rand(trades: List[Dict[str, Any]], seed: int = 42) -> float:
    if not trades:
        return 0.0
    n = len(trades)
    actual = sum(float(t["net_r"]) for t in trades) / n
    rng = random.Random(seed)
    beat = sum(1 for _ in range(1000) if actual > (sum(float(t["rand_long_net_r"]) if rng.random() < 0.5 else float(t["rand_short_net_r"]) for t in trades) / n))
    return beat / 10.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-hold", type=int, default=60)
    args = ap.parse_args()
    n_trials = len(STRATEGIES) * len(STOP_MODES)
    split_ts = datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()

    print("Loading 10y Yahoo 1d + full Binance 1d bars...")
    series: List[Tuple[str, str, Dict[str, List[Any]]]] = []
    for s in DEFAULT_CRYPTO:
        b = _fetch_binance(s, "1d", 2500)
        if b:
            b, _ = _drop_forming_bars(b, "1d")
            series.append(("CRYPTO", s, b))
    for s in DEFAULT_NSE:
        b = _fetch_yahoo_chart(s, "10y", "1d")
        if b:
            b, _ = _drop_forming_bars(b, "1d")
            series.append(("NSE_EQUITY", s, b))
    for s in DEFAULT_COMMODITY:
        b = _fetch_yahoo_chart(s, "10y", "1d")
        if b:
            b, _ = _drop_forming_bars(b, "1d")
            series.append(("COMMODITY", s, b))
    for s in DEFAULT_FOREX:
        b = _fetch_yahoo_chart(s, "10y", "1d")
        if b:
            b, _ = _drop_forming_bars(b, "1d")
            series.append(("FOREX", s, b))
    print(f"Loaded {len(series)} 1d series. n_trials={n_trials}, max_hold={args.max_hold}, 0% runner.")

    for cfg in STOP_MODES:
        print(f"\n================ STOP MODE: {cfg['name']} (1d, max_hold={args.max_hold}) ================")
        for strat in STRATEGIES:
            trs: List[Dict[str, Any]] = []
            for mkt, sym, b in series:
                trs.extend(_run_series(b, market=mkt, symbol=sym, strat=strat, stop_cfg=cfg, max_hold=args.max_hold))
            ex_fx = [t for t in trs if t["market"] != "FOREX"]
            sa, sf = _stats(trs, n_trials), _stats(ex_fx, n_trials)
            s1 = _stats([t for t in ex_fx if t["exit_epoch"] < split_ts], n_trials)
            s2 = _stats([t for t in ex_fx if t["exit_epoch"] >= split_ts], n_trials)
            dsr_s = f"{sf['dsr']:.2f}({sf['risk']})" if sf["dsr"] is not None else "n/a"
            beat = _beat_rand(ex_fx)
            print(
                f"  {strat:20s} | ALL N={sa['n']:4d} NetR={sa['net_r']:+.3f} | "
                f"EX_FX N={sf['n']:4d} WR={sf['wr']:4.1f}% NetR={sf['net_r']:+.3f} PF={sf['pf']:.2f} DD={sf['dd']:5.1f}R DSR={dsr_s} Beat={beat:5.1f}% | "
                f"17-22:{s1['net_r']:+.2f}({s1['n']}) / 23-26:{s2['net_r']:+.2f}({s2['n']})"
            )
            by_m: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for t in trs:
                by_m[t["market"]].append(t)
            m_txt = " | ".join(f"{mk}:{_stats(by_m[mk], n_trials)['net_r']:+.2f}(N={len(by_m[mk])},DSR={(_stats(by_m[mk], n_trials)['dsr'] or 0):.2f})" for mk in sorted(by_m))
            print(f"      MKTS: {m_txt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
