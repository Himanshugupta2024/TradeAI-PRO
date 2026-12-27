#!/usr/bin/env python3
"""
P1.1 Rolling Walk-Forward Stop-Width & Chandelier Trail Audit (1D, Read-Only).

Compares fixed ATR stop widths (1.35x, 2.0x, 2.5x, 3.0x) and uncapped
Chandelier trailing exits on DONCHIAN_55 and IDEA_B_VOL_TL using:
  - 10y Yahoo `1d` (`NSE_EQUITY`, `COMMODITY`, `FOREX`) + full Binance `1d` (`CRYPTO`).
  - Rolling 12-month train / 6-month non-overlapping OOS test windows (`max_hold=60`).
  - Causal SL-first + gap-through open fills + contract_specs fees/spread/slippage.
  - Strictly causal Chandelier updates (bar k tested against SL computed from <= k-1).
  - Exact R accounting, Max Drawdown (R), 1,000x direction-randomized baseline,
    Deflated Sharpe Ratio (n_trials=12), and STOP_TOO_TIGHT failure counts.
  - Reports ALL markets individually (including FOREX) + pooled ALL and EX_FOREX.

Paper-only research script — never modifies live config or risk profiles.
"""
from __future__ import annotations

import argparse
import bisect
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import timedelta, timezone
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
    _evaluate_post_sl_outcome,
    _fetch_binance,
    _fetch_yahoo_chart,
    _precompute_pivots,
    _resolve_bt_spec,
    _simulate_trade_path,
)
from scripts.walk_forward_1d_audit import _detect_donchian, classify_failure_tag

STOP_CONFIGS: Tuple[Dict[str, Any], ...] = (
    {"name": "FIXED_1.35x", "mode": "FIXED", "init_atr": 1.35, "trail_atr": 0.0},
    {"name": "FIXED_2.00x", "mode": "FIXED", "init_atr": 2.00, "trail_atr": 0.0},
    {"name": "FIXED_2.50x", "mode": "FIXED", "init_atr": 2.50, "trail_atr": 0.0},
    {"name": "FIXED_3.00x", "mode": "FIXED", "init_atr": 3.00, "trail_atr": 0.0},
    {"name": "CHAND_2.0_T3.0", "mode": "CHAND", "init_atr": 2.00, "trail_atr": 3.00},
    {"name": "CHAND_2.5_T3.0", "mode": "CHAND", "init_atr": 2.50, "trail_atr": 3.00},
)


def _simulate_chandelier_path(
    o: List[float],
    h: List[float],
    l: List[float],
    c: List[float],
    *,
    idx: int,
    direction: str,
    entry: float,
    sl: float,
    trail_atr_mult: float,
    max_hold: int,
    spec: Any,
    fee_bps_rt: Optional[float],
) -> Dict[str, Any]:
    """Causal uncapped Chandelier exit (SL checked against <=k-1 stop, gap-through open fills)."""
    n = len(c)
    risk = abs(entry - sl)
    cur_sl = sl
    peak_hi = float(h[idx])
    trough_lo = float(l[idx])
    max_adv_px = 0.0
    max_fav_px = 0.0
    moved_beyond_init = False

    horizon_end = min(n, idx + 1 + max_hold)
    exit_idx = min(n - 1, idx + max_hold)
    exit_px = float(c[exit_idx])
    exit_reason = "TIME_EXIT"

    for k in range(idx + 1, horizon_end):
        bo, bh, bl = float(o[k]), float(h[k]), float(l[k])
        if direction == "LONG":
            if bo <= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, entry - bo))
                exit_px = bo
                exit_idx = k
                exit_reason = "TRAIL_EXIT" if moved_beyond_init else "GAP_SL_HIT"
                break
            if bl <= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, entry - cur_sl))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "TRAIL_EXIT" if moved_beyond_init else "SL_HIT"
                break
            max_adv_px = max(max_adv_px, max(0.0, entry - bl))
            max_fav_px = max(max_fav_px, max(0.0, bh - entry))
            peak_hi = max(peak_hi, bh)
            s0 = max(0, k - 220)
            atr_k = _atr14(h[s0 : k + 1], l[s0 : k + 1], c[s0 : k + 1])
            if atr_k > 0:
                cand_sl = peak_hi - trail_atr_mult * atr_k
                if cand_sl > cur_sl:
                    cur_sl = cand_sl
                    moved_beyond_init = True
        else:
            if bo >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, bo - entry))
                exit_px = bo
                exit_idx = k
                exit_reason = "TRAIL_EXIT" if moved_beyond_init else "GAP_SL_HIT"
                break
            if bh >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, cur_sl - entry))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "TRAIL_EXIT" if moved_beyond_init else "SL_HIT"
                break
            max_adv_px = max(max_adv_px, max(0.0, bh - entry))
            max_fav_px = max(max_fav_px, max(0.0, entry - bl))
            trough_lo = min(trough_lo, bl)
            s0 = max(0, k - 220)
            atr_k = _atr14(h[s0 : k + 1], l[s0 : k + 1], c[s0 : k + 1])
            if atr_k > 0:
                cand_sl = trough_lo + trail_atr_mult * atr_k
                if cand_sl < cur_sl:
                    cur_sl = cand_sl
                    moved_beyond_init = True

    sim_in = simulate_realistic_fill(direction, entry, spec=spec, is_entry=True)
    entry_fill = float(sim_in["fill_price"]) or entry
    sim_out = simulate_realistic_fill(direction, exit_px, spec=spec, is_entry=False)
    exit_fill = float(sim_out["fill_price"]) or exit_px
    gross_pts = (exit_fill - entry_fill) if direction == "LONG" else (entry_fill - exit_fill)
    eff_fee_bps = float(fee_bps_rt) if fee_bps_rt is not None else float(spec.taker_fee_bps_per_side * 2)
    fee_pts = ((entry_fill + exit_fill) / 2.0) * (eff_fee_bps / 10000.0)
    raw_gross_pts = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
    gross_r = (raw_gross_pts / risk) if risk > 0 else 0.0
    net_r = ((gross_pts - fee_pts) / risk) if risk > 0 else 0.0
    cost_r_realized = gross_r - net_r

    post_sl_outcome = None
    if exit_reason in ("SL_HIT", "GAP_SL_HIT", "TRAIL_EXIT") and net_r < 0:
        ref_tp = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
        post_sl_outcome, _, _ = _evaluate_post_sl_outcome(h, l, direction, ref_tp, exit_idx, idx, max_hold)

    return {
        "exit_idx": exit_idx,
        "exit_reason": exit_reason,
        "gross_r": round(gross_r, 4),
        "cost_r": round(cost_r_realized, 4),
        "net_r": round(net_r, 4),
        "mfe_r": round(max_fav_px / risk, 4) if risk > 0 else 0.0,
        "mae_r": round(max_adv_px / risk, 4) if risk > 0 else 0.0,
        "post_sl_outcome": post_sl_outcome,
    }


def _run_series(
    bars: Dict[str, List[Any]],
    *,
    market: str,
    symbol: str,
    strategy: str,
    cfg: Dict[str, Any],
    max_hold: int = 60,
    train_days: int = 365,
    test_days: int = 182,
) -> List[Dict[str, Any]]:
    o, h, l, c, v, ts_list = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"], bars["t"]
    n = len(c)
    if n < 260:
        return []
    if strategy == "IDEA_B_VOL_TL":
        ok_v, _, _ = _check_volume_reliability(v, market)
        if not ok_v:
            return []

    epochs = [
        (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)).timestamp()
        for dt in ts_list
    ]
    start_dt = ts_list[0].replace(tzinfo=timezone.utc) if ts_list[0].tzinfo is None else ts_list[0].astimezone(timezone.utc)
    end_dt = ts_list[-1].replace(tzinfo=timezone.utc) if ts_list[-1].tzinfo is None else ts_list[-1].astimezone(timezone.utc)
    first_test = start_dt + timedelta(days=train_days)

    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market)
    rt_cost_frac = float(compute_roundtrip_cost_breakdown(symbol, market_hint=market)["total_frac_rt"])
    p_hi, p_lo = _precompute_pivots(h, l, 3, 3)

    init_mult = float(cfg["init_atr"])
    mode = cfg["mode"]
    trail_mult = float(cfg["trail_atr"])

    out: List[Dict[str, Any]] = []
    win_start = first_test
    win_id = 0
    while win_start < end_dt:
        win_end = win_start + timedelta(days=test_days)
        i_start = max(60, bisect.bisect_left(epochs, win_start.timestamp()))
        i_end = min(n - 2, bisect.bisect_left(epochs, win_end.timestamp()))
        if i_end > i_start + 5:
            cooldown = i_start
            win_tag = f"W{win_id:02d}_{win_start.strftime('%Y%m')}"
            for idx in range(i_start, i_end):
                if idx < cooldown:
                    continue
                sig = _detect_donchian(h, l, c, idx, 55) if strategy == "DONCHIAN_55" else _detect_breakout_fast(h, l, c, idx, p_hi, p_lo, 3)
                if not sig:
                    continue
                direction = sig["direction"]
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
                risk = max(atr * init_mult, entry * 0.0025)
                if (rt_cost_frac * entry) / risk > 0.20 + 1e-12:
                    continue
                sl = (entry - risk) if direction == "LONG" else (entry + risk)
                opp_d = "SHORT" if direction == "LONG" else "LONG"
                opp_sl = (entry - risk) if opp_d == "LONG" else (entry + risk)

                if mode == "FIXED":
                    tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
                    tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)
                    sim_in = simulate_realistic_fill(direction, entry, spec=bt_spec, is_entry=True)
                    ef = float(sim_in["fill_price"]) or entry
                    risk_f = (ef - sl) if direction == "LONG" else (sl - ef)
                    rew_f = (tp1 - ef) if direction == "LONG" else (ef - tp1)
                    if risk_f <= 0 or (rew_f / risk_f) + 1e-9 < 1.5:
                        continue
                    actual = _simulate_trade_path(
                        o, h, l, c, idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
                        max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                    )
                    opp_t1 = (entry + risk * 2.0) if opp_d == "LONG" else max(1e-6, entry - risk * 2.0)
                    opp_t2 = (entry + risk * 3.2) if opp_d == "LONG" else max(1e-6, entry - risk * 3.2)
                    opp = _simulate_trade_path(
                        o, h, l, c, idx=idx, direction=opp_d, entry=entry, sl=opp_sl, tp1=opp_t1, tp2=opp_t2,
                        max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                    )
                else:
                    actual = _simulate_chandelier_path(
                        o, h, l, c, idx=idx, direction=direction, entry=entry, sl=sl,
                        trail_atr_mult=trail_mult, max_hold=max_hold, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                    )
                    opp = _simulate_chandelier_path(
                        o, h, l, c, idx=idx, direction=opp_d, entry=entry, sl=opp_sl,
                        trail_atr_mult=trail_mult, max_hold=max_hold, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
                    )

                reg_info = evaluate_unified_regime(c[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1], volumes=v[s0 : idx + 1])
                rec = {
                    "window": win_tag,
                    "exit_epoch": epochs[actual["exit_idx"]],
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
                out.append(rec)
                cooldown = actual["exit_idx"] + 2
        win_start = win_end
        win_id += 1
    return out


def _max_dd_r(trades: List[Dict[str, Any]]) -> float:
    eq = 0.0
    peak = 0.0
    mdd = 0.0
    for t in sorted(trades, key=lambda x: x["exit_epoch"]):
        eq += float(t["net_r"])
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > mdd:
            mdd = dd
    return mdd


def _random_1000(trades: List[Dict[str, Any]], seed: int = 42) -> float:
    if not trades:
        return 0.0
    n = len(trades)
    actual = sum(float(t["net_r"]) for t in trades) / n
    rng = random.Random(seed)
    beat = 0
    for _ in range(1000):
        tot = sum(float(t["rand_long_net_r"]) if rng.random() < 0.5 else float(t["rand_short_net_r"]) for t in trades)
        if actual > (tot / n):
            beat += 1
    return beat / 10.0


def _calc_dsr_dict(rs: List[float], n_trials: int = 12) -> Dict[str, Any]:
    """Compute non-annualized per-trade PSR/DSR with sample skew & kurtosis (Bailey & LdP 2014)."""
    n = len(rs)
    if n < 10:
        return {"dsr": None, "psr": None, "sharpe": None, "overfit_risk": "UNKNOWN"}
    mean_r = statistics.mean(rs)
    std_r = statistics.stdev(rs)
    if std_r <= 1e-12:
        return {"dsr": None, "psr": None, "sharpe": None, "overfit_risk": "UNKNOWN"}
    sr = mean_r / std_r
    m3 = sum(((x - mean_r) / std_r) ** 3 for x in rs) / n
    m4 = sum(((x - mean_r) / std_r) ** 4 for x in rs) / n
    return compute_deflated_sharpe(sr, n_obs=n, n_trials=n_trials, skewness=m3, kurtosis=m4)


def _stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "gross_r": 0.0, "cost_r": 0.0, "net_r": 0.0, "sum_r": 0.0, "pf": 0.0, "mdd": 0.0, "dsr": None, "psr": None, "sr": None, "risk": "UNKNOWN"}
    rs = [float(t["net_r"]) for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [abs(r) for r in rs if r < 0]
    pf = sum(wins) / sum(losses) if losses else 99.9
    d = _calc_dsr_dict(rs, n_trials=12)
    return {
        "n": len(rs),
        "wr": 100.0 * len(wins) / len(rs),
        "gross_r": statistics.mean(float(t["gross_r"]) for t in trades),
        "cost_r": statistics.mean(float(t["cost_r"]) for t in trades),
        "net_r": statistics.mean(rs),
        "sum_r": sum(rs),
        "pf": pf,
        "mdd": _max_dd_r(trades),
        "dsr": d.get("dsr"),
        "psr": d.get("psr"),
        "sr": d.get("sharpe"),
        "risk": d.get("overfit_risk", "UNKNOWN"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-hold", type=int, default=60)
    args = ap.parse_args()

    print("Fetching 10y Yahoo 1d + full Binance 1d bars (once)...")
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
    print(f"Loaded {len(series)} 1d series. max_hold={args.max_hold}, 0% scale-out, rolling 12m/6m OOS.")

    for strat in ("DONCHIAN_55", "IDEA_B_VOL_TL"):
        print(f"\n================ {strat} (1d, max_hold={args.max_hold}) ================")
        for cfg in STOP_CONFIGS:
            trades: List[Dict[str, Any]] = []
            for mkt, sym, b in series:
                trades.extend(_run_series(b, market=mkt, symbol=sym, strategy=strat, cfg=cfg, max_hold=args.max_hold))
            sm = _stats(trades)
            ex_fx = [t for t in trades if t["market"] != "FOREX"]
            sf = _stats(ex_fx)
            beat_all = _random_1000(trades)
            beat_ex = _random_1000(ex_fx)
            by_w: Dict[str, List[float]] = defaultdict(list)
            for t in ex_fx:
                by_w[t["window"]].append(float(t["net_r"]))
            pos_w = sum(1 for rs in by_w.values() if rs and statistics.mean(rs) > 0)
            fails = Counter(t["failure_tag"] for t in trades if t.get("failure_tag"))
            from datetime import datetime as _dt
            split_ts = _dt(2023, 1, 1, tzinfo=timezone.utc).timestamp()
            dsr_s = f"{sf['dsr']:.3f}({sf['risk'][:3]})" if sf["dsr"] is not None else "n/a"
            psr_s = f"{sf['psr']:.3f}" if sf["psr"] is not None else "n/a"
            print(
                f"  {cfg['name']:15s} | ALL N={sm['n']:4d} NetR={sm['net_r']:+.4f} PF={sm['pf']:.2f} Beat={beat_all:5.1f}% | "
                f"EX_FX N={sf['n']:4d} WR={sf['wr']:4.1f}% CostR={sf['cost_r']:.3f} NetR={sf['net_r']:+.4f} SumR={sf['sum_r']:+6.1f} "
                f"PF={sf['pf']:.2f} DD={sf['mdd']:5.1f}R PSR={psr_s} DSR={dsr_s} Beat={beat_ex:5.1f}% PosW={pos_w}/{len(by_w)}"
            )
            e1_ex = [t for t in ex_fx if t["exit_epoch"] < split_ts]
            e2_ex = [t for t in ex_fx if t["exit_epoch"] >= split_ts]
            s1, s2 = _stats(e1_ex), _stats(e2_ex)
            d1 = f"{s1['dsr']:.2f}" if s1["dsr"] is not None else "n/a"
            d2 = f"{s2['dsr']:.2f}" if s2["dsr"] is not None else "n/a"
            print(
                f"      ERAS : 2017-22 EX_FX N={s1['n']:3d} NetR={s1['net_r']:+.3f} PF={s1['pf']:.2f} DD={s1['mdd']:4.1f}R DSR={d1} | "
                f"2023-26 EX_FX N={s2['n']:3d} NetR={s2['net_r']:+.3f} PF={s2['pf']:.2f} DD={s2['mdd']:4.1f}R DSR={d2}"
            )
            by_m: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for t in trades:
                by_m[t["market"]].append(t)
            m_parts = []
            for mk in sorted(by_m):
                ms = _stats(by_m[mk])
                m_dsr = f"{ms['dsr']:.2f}" if ms["dsr"] is not None else "n/a"
                m1 = _stats([t for t in by_m[mk] if t["exit_epoch"] < split_ts])
                m2 = _stats([t for t in by_m[mk] if t["exit_epoch"] >= split_ts])
                m_parts.append(f"{mk}:{ms['net_r']:+.3f}(PF={ms['pf']:.2f},DSR={m_dsr}|17-22:{m1['net_r']:+.2f}/23-26:{m2['net_r']:+.2f})")
            print(f"      MKTS : {' | '.join(m_parts)}")
            print(f"      FAILS: {dict(fails.most_common(4))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
