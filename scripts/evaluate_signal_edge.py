"""
Institutional Walk-Forward Signal Edge Replay & Backtester (Zero-Cost, Paper-Only).

Evaluates explicit SL/TP comparison variants chronologically with zero look-ahead bias:
  - CURRENT_TL          (baseline fixed 1.35x ATR, no regime/entry filter, 0% scale-out)
  - ATR_ONLY_SL         (ATR_ONLY profile, 50% @ TP1 -> BE, no regime gate)
  - STRUCTURE_ONLY_SL   (STRUCTURE_ONLY profile, 50% @ TP1 -> BE, no regime gate)
  - HYBRID_SL           (Hybrid Structure + ATR noise floor + max SL cap, no regime gate)
  - HYBRID_REGIME_FILT  (Hybrid + ADX/EMA/CHOPPY/RSI regime gate)
  - HYBRID_ENTRY_CONF   (Hybrid + regime + candle-close + volume/extension check)
  - HYBRID_FULL         (Hybrid + regime + entry confirm + news hook if archive exists)

Also preserves legacy variants (RAW_TL, V2_FILTERED, V2_OB_CONF, V3_DYNAMIC_SLTP,
V3_NO_EARLY_CUT, V3_DYNAMIC_SLTP_WITH_NEWS) for API backward compatibility.

Includes:
  - Exact per-trade MAE/MFE (in R and price), bars_to_sl, bars_to_tp1, bars_to_tp2
  - Ex-post counterfactual classification on original SL hits (remaining horizon bars)
  - Gap-through stop fill realism (worse open fill when bar opens past SL)
  - Conservative same-candle SL-first collision resolution
  - Chronological In-Sample (60%) / Validation (20%) / Out-of-Sample (20%) splits
  - Sharpe, Sortino, Calmar, MaxDD, Avg Hold, Consec W/L, Exit Distribution
  - Breakdowns by symbol, regime, and timeframe
  - Deflated Sharpe Ratio (DSR) via `agents.backtester.validation_stats`
  - Honest `INSUFFICIENT_SAMPLE` / `INSUFFICIENT_VALIDATION` / `DATA_UNAVAILABLE` tags
"""
from __future__ import annotations

import argparse
import csv
import inspect
import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.backtester.costs import DELIVERY
from agents.backtester.validation_stats import compute_deflated_sharpe
from agents.execution.contract_specs import (
    ContractSpec,
    compute_roundtrip_cost_breakdown,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.execution.dynamic_sl_tp import analyze_regime_details, build_dynamic_sl_tp_plan, get_rule_switches
from agents.market_intelligence.news_engine import get_market_news_intelligence

CSV_COLUMNS = (
    "time",
    "symbol",
    "timeframe",
    "scanner",
    "direction",
    "regime",
    "quality_score",
    "planned_entry",
    "fill",
    "sl",
    "tp1",
    "exit_reason",
    "news_flag",
    "max_move_for_r",
    "max_move_against_r",
    "tp1_reached_after_sl",
    "exit_fill",
    "rr_planned",
    "rr_at_fill",
    "fees_bps_rt",
    "slippage_spread_bps_rt",
    "net_r",
)

_INTERVAL_SECONDS: Dict[str, int] = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400, "1w": 604800,
}

BINANCE_MIRRORS = ("https://data-api.binance.vision", "https://api.binance.com")
YAHOO_MIRRORS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")

DEFAULT_CRYPTO = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT")
DEFAULT_CRYPTO_COMPARE = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_NSE = ("RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "ICICIBANK.NS", "SBIN.NS")
DEFAULT_FOREX = ("EURUSD=X", "GBPUSD=X", "USDJPY=X", "AUDUSD=X", "USDCAD=X")
DEFAULT_COMMODITY = ("GC=F", "SI=F", "CL=F", "BZ=F", "NG=F", "HG=F")
DEFAULT_INDICES = ("^NSEI", "^NSEBANK")

COMPARISON_VARIANTS = (
    "CURRENT_TL",
    "ATR_ONLY_SL",
    "STRUCTURE_ONLY_SL",
    "HYBRID_SL",
    "HYBRID_REGIME_FILT",
    "HYBRID_ENTRY_CONF",
    "HYBRID_FULL",
    "OB_RETEST_ATR",
    "OB_RETEST_HYBRID",
)
ABLATION_VARIANTS = (
    "AB_SL_1.35",
    "AB_SL_1.50",
    "AB_SL_1.80",
    "AB_SL_2.20",
    "AB_SL_1.80_BE_FEE",
    "AB_SL_1.80_ADX18",
    "AB_SL_1.80_EMA_ALIGN",
)
LEGACY_VARIANTS = (
    "RAW_TL",
    "V2_FILTERED",
    "V2_OB_CONF",
    "V3_DYNAMIC_SLTP",
    "V3_NO_EARLY_CUT",
    "V3_DYNAMIC_SLTP_WITH_NEWS",
)
MAX_SL_ATR_BY_MARKET: Dict[str, float] = {
    "CRYPTO": 3.5,
    "NSE_EQUITY": 3.0,
    "INDEX_FUTURES": 2.8,
    "FOREX": 2.8,
    "COMMODITY": 3.2,
}


def _ema(closes: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) < period or period < 1:
        return out
    val = sum(closes[:period]) / period
    out[period - 1] = val
    k = 2.0 / (period + 1)
    for i in range(period, len(closes)):
        val = closes[i] * k + val * (1 - k)
        out[i] = val
    return out


def _rsi14(closes: List[float]) -> Optional[float]:
    if len(closes) < 15:
        return None
    avg_g = sum(max(0.0, closes[i] - closes[i - 1]) for i in range(1, 15)) / 14.0
    avg_l = sum(max(0.0, closes[i - 1] - closes[i]) for i in range(1, 15)) / 14.0
    for i in range(15, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * 13.0 + (d if d > 0 else 0.0)) / 14.0
        avg_l = (avg_l * 13.0 + (-d if d < 0 else 0.0)) / 14.0
    if avg_l == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_g / avg_l)


def _atr14(h: List[float], l: List[float], c: List[float]) -> float:
    n = min(len(h), len(l), len(c))
    if n < 5:
        return 0.0
    start = max(1, n - 14)
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(start, n)]
    return sum(trs) / len(trs) if trs else 0.0


def _classify_regime(c: List[float], h: List[float], l: List[float]) -> str:
    if len(c) < 25:
        return "UNKNOWN"
    last = c[-1]
    atr = _atr14(h, l, c)
    atr_pct = (atr / last * 100.0) if last > 0 else 0.0
    if atr_pct >= 3.0:
        return "HIGH_VOLATILITY"
    e20 = _ema(c, 20)[-1]
    e50 = _ema(c, 50)[-1]
    if e20 is not None and e50 is not None and last > 0:
        sep = abs(e20 - e50) / last * 100.0
        if sep >= 0.65:
            return "TRENDING"
        if sep < 0.25 and atr_pct < 1.2:
            return "CHOPPY"
    return "RANGING"


def _detect_breakout(
    h: List[float],
    l: List[float],
    c: List[float],
    left: int = 3,
    right: int = 3,
    precomputed_pivs: Optional[Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]] = None,
) -> Optional[Dict[str, Any]]:
    n = len(c)
    if n < left + right + 8:
        return None
    last_done = n - 1
    if precomputed_pivs is not None:
        all_hi, all_lo = precomputed_pivs
        cutoff = last_done - right
        p_hi = [p for p in all_hi if p[0] < cutoff]
        p_lo = [p for p in all_lo if p[0] < cutoff]
    else:
        p_hi, p_lo = [], []
        for i in range(left, last_done - right):
            if all(h[i] > h[j] for j in range(i - left, i + right + 1) if j != i):
                p_hi.append((i, h[i]))
            if all(l[i] < l[j] for j in range(i - left, i + right + 1) if j != i):
                p_lo.append((i, l[i]))

    def _build(pivs, is_res):
        tail = pivs[-6:]
        for a in range(len(tail) - 1, -1, -1):
            for b in range(a - 1, -1, -1):
                i1, v1 = tail[b]
                i2, v2 = tail[a]
                if i2 - i1 < 4:
                    continue
                if is_res and v2 >= v1:
                    continue
                if (not is_res) and v2 <= v1:
                    continue
                slope = (v2 - v1) / (i2 - i1)
                cur_line = v1 + slope * (last_done - i1)
                prev_line = v1 + slope * (last_done - 1 - i1)
                if is_res and c[last_done] > cur_line and c[last_done - 1] <= prev_line * 1.002:
                    return {"direction": "LONG", "line": cur_line}
                if (not is_res) and c[last_done] < cur_line and c[last_done - 1] >= prev_line * 0.998:
                    return {"direction": "SHORT", "line": cur_line}
        return None

    return _build(p_hi, True) or _build(p_lo, False)


def _has_ob_alignment(o: List[float], h: List[float], l: List[float], c: List[float], direction: str, atr: float) -> bool:
    if len(c) < 12 or atr <= 0:
        return False
    for j in range(len(c) - 3, max(1, len(c) - 25), -1):
        body = abs(c[j] - o[j])
        if body < atr * 1.0:
            continue
        if direction == "LONG" and c[j] > o[j] and c[j - 1] < o[j - 1]:
            if l[-1] >= l[j - 1] * 0.998:
                return True
        if direction == "SHORT" and c[j] < o[j] and c[j - 1] > o[j - 1]:
            if h[-1] <= h[j - 1] * 1.002:
                return True
    return False


def _entry_confirmed(
    o: List[float],
    h: List[float],
    l: List[float],
    c: List[float],
    v: List[float],
    direction: str,
    breakout_line: float,
    atr: float,
    *,
    max_ext_atr: float = 1.0,
) -> Tuple[bool, Optional[str]]:
    """Strict causal entry confirmation: candle-close conviction, volume, extension."""
    op, hi, lo, cl = float(o[-1]), float(h[-1]), float(l[-1]), float(c[-1])
    rng = hi - lo
    if rng <= 0:
        return False, "ZERO_RANGE_BAR"
    if direction == "LONG":
        if cl <= op or (cl - lo) / rng < 0.55:
            return False, "WEAK_CLOSE_CONF"
        ext = cl - float(breakout_line)
    else:
        if cl >= op or (hi - cl) / rng < 0.55:
            return False, "WEAK_CLOSE_CONF"
        ext = float(breakout_line) - cl

    if atr > 0 and ext > atr * max_ext_atr:
        return False, "ENTRY_EXTENDED"

    if len(v) >= 6 and float(v[-1]) > 0:
        prev_pos = [float(x) for x in v[max(0, len(v) - 21) : -1] if x and float(x) > 0]
        if len(prev_pos) >= 5:
            med = statistics.median(prev_pos)
            if med > 0 and float(v[-1]) < med:
                return False, "LOW_VOLUME"
    return True, None


def _evaluate_post_sl_outcome(
    h: List[float],
    l: List[float],
    direction: str,
    tp1: float,
    exit_idx: int,
    idx: int,
    max_hold: int,
) -> Tuple[str, Optional[int], int]:
    """
    Ex-post counterfactual check on remaining horizon bars strictly AFTER `exit_idx`.
    Never affects realized PnL, exits, or cooldowns.
    """
    horizon_end = min(len(h), idx + 1 + max_hold)
    start = exit_idx + 1
    checked = max(0, horizon_end - start)
    for j in range(start, horizon_end):
        if direction == "LONG" and float(h[j]) >= tp1:
            return "STOPPED_OUT_THEN_TARGET_REACHED", j - exit_idx, checked
        if direction == "SHORT" and float(l[j]) <= tp1:
            return "STOPPED_OUT_THEN_TARGET_REACHED", j - exit_idx, checked
    return "STOPPED_OUT_AND_TRADE_INVALIDATED", None, checked


def _resolve_bt_spec(symbol: str, market: str) -> Tuple[ContractSpec, float]:
    """Resolve exchange spec + fee-only RT bps via shared cost helper."""
    mkt_u = str(market or "").upper()
    sym_u = str(symbol or "").upper()
    if mkt_u == "INDEX_FUTURES":
        idx_map = {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY"}
        bd = compute_roundtrip_cost_breakdown(idx_map.get(sym_u, sym_u), market_hint="FUTURES")
        return bd["spec"], float(bd["fee_bps_rt"])
    bd = compute_roundtrip_cost_breakdown(sym_u, market_hint=mkt_u)
    return bd["spec"], float(bd["fee_bps_rt"])


def _drop_forming_bars(
    bars: Dict[str, List[Any]],
    interval: str,
    *,
    now_utc: Optional[datetime] = None,
) -> Tuple[Dict[str, List[Any]], int]:
    """Drop trailing incomplete/forming bar(s) based on interval close time."""
    ts = bars.get("t") or []
    dur = _INTERVAL_SECONDS.get(str(interval or "").strip().lower(), 0)
    if not ts or dur <= 0:
        return bars, 0
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    cutoff = len(ts)
    while cutoff > 0:
        bar_dt = ts[cutoff - 1]
        if not isinstance(bar_dt, datetime):
            break
        if bar_dt.tzinfo is None:
            bar_dt = bar_dt.replace(tzinfo=timezone.utc)
        if bar_dt + timedelta(seconds=dur) > ref:
            cutoff -= 1
        else:
            break
    dropped = len(ts) - cutoff
    if dropped <= 0:
        return bars, 0
    return {k: list(v[:cutoff]) for k, v in bars.items()}, dropped


def _write_signals_csv(trades: List[Dict[str, Any]], csv_path: Path) -> int:
    """Write every executed backtest signal row to CSV using exact requested columns."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_COLUMNS))
        writer.writeheader()
        for t in trades:
            post_sl = t.get("post_sl_outcome")
            if post_sl == "STOPPED_OUT_THEN_TARGET_REACHED":
                tp1_after_sl = "YES"
            elif post_sl == "STOPPED_OUT_AND_TRADE_INVALIDATED":
                tp1_after_sl = "NO"
            else:
                tp1_after_sl = "N/A"
            writer.writerow({
                "time": t.get("decision_ts", ""),
                "symbol": t.get("symbol", ""),
                "timeframe": t.get("timeframe", ""),
                "scanner": t.get("scanner", ""),
                "direction": t.get("direction", ""),
                "regime": t.get("regime", ""),
                "quality_score": "" if t.get("quality_score") is None else t.get("quality_score"),
                "planned_entry": round(float(t.get("entry", 0.0)), 8),
                "fill": round(float(t.get("fill", t.get("entry", 0.0))), 8),
                "sl": round(float(t.get("sl", 0.0)), 8),
                "tp1": round(float(t.get("tp1", 0.0)), 8),
                "exit_reason": t.get("exit_reason", ""),
                "news_flag": t.get("news_flag", "DATA_UNAVAILABLE"),
                "max_move_for_r": t.get("mfe_r", 0.0),
                "max_move_against_r": t.get("mae_r", 0.0),
                "tp1_reached_after_sl": tp1_after_sl,
                "exit_fill": round(float(t.get("exit_fill", t.get("exit_px", 0.0))), 8),
                "rr_planned": t.get("rr_planned", ""),
                "rr_at_fill": t.get("rr_at_fill", ""),
                "fees_bps_rt": t.get("fees_bps_rt", ""),
                "slippage_spread_bps_rt": t.get("slippage_spread_bps_rt", ""),
                "net_r": round(float(t.get("net_r", 0.0)), 4),
            })
    return len(trades)


def _simulate_trade_path(
    o: List[float],
    h: List[float],
    l: List[float],
    c: List[float],
    *,
    idx: int,
    direction: str,
    entry: float,
    sl: float,
    tp1: float,
    tp2: float,
    max_hold: int,
    scale_pct: int,
    cost_pct: float,
    spec: Optional[ContractSpec] = None,
    fee_bps_rt: Optional[float] = None,
) -> Dict[str, Any]:
    """Simulate a single trade path conservatively (SL-first + gap-through open fills)."""
    n = len(c)
    risk = abs(entry - sl)
    cur_sl = sl
    tp1_hit = False
    bars_to_sl: Optional[int] = None
    bars_to_tp1: Optional[int] = None
    bars_to_tp2: Optional[int] = None
    max_adv_px = 0.0
    max_fav_px = 0.0

    horizon_end = min(n, idx + 1 + max_hold)
    exit_idx = min(n - 1, idx + max_hold)
    exit_px = float(c[exit_idx])
    exit_reason = "TIME_EXIT"

    for k in range(idx + 1, horizon_end):
        bar_open = float(o[k])
        bar_hi = float(h[k])
        bar_lo = float(l[k])
        if direction == "LONG":
            if bar_open <= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, entry - bar_open))
                max_fav_px = max(max_fav_px, max(0.0, bar_open - entry))
                exit_px = bar_open  # Gap-through worse fill
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "GAP_SL_HIT"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            if bar_lo <= cur_sl:
                # Conservative SL-first: ignore bar_hi on stopped-out bar
                max_adv_px = max(max_adv_px, max(0.0, entry - cur_sl))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "SL_HIT"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            max_adv_px = max(max_adv_px, max(0.0, entry - bar_lo))
        else:
            if bar_open >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, bar_open - entry))
                max_fav_px = max(max_fav_px, max(0.0, entry - bar_open))
                exit_px = bar_open  # Gap-through worse fill
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "GAP_SL_HIT"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            if bar_hi >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, cur_sl - entry))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "SL_HIT"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            max_adv_px = max(max_adv_px, max(0.0, bar_hi - entry))

        if not tp1_hit:
            hit1 = (bar_hi >= tp1) if direction == "LONG" else (bar_lo <= tp1)
            max_fav_px = max(max_fav_px, max(0.0, (bar_hi - entry) if direction == "LONG" else (entry - bar_lo)))
            if hit1:
                tp1_hit = True
                bars_to_tp1 = k - idx
                cur_sl = entry
        else:
            hit2 = (bar_hi >= tp2) if direction == "LONG" else (bar_lo <= tp2)
            if hit2:
                max_fav_px = max(max_fav_px, max(0.0, (tp2 - entry) if direction == "LONG" else (entry - tp2)))
                exit_px = tp2
                exit_idx = k
                exit_reason = "TP2_HIT"
                bars_to_tp2 = k - idx
                break
            max_fav_px = max(max_fav_px, max(0.0, (bar_hi - entry) if direction == "LONG" else (entry - bar_lo)))

    if spec is not None:
        sim_in = simulate_realistic_fill(direction, entry, spec=spec, is_entry=True)
        entry_fill = float(sim_in["fill_price"]) or entry
        sim_out = simulate_realistic_fill(direction, exit_px, spec=spec, is_entry=False)
        exit_fill = float(sim_out["fill_price"]) or exit_px
        if scale_pct > 0 and tp1_hit:
            w1 = scale_pct / 100.0
            sim_tp1 = simulate_realistic_fill(direction, tp1, spec=spec, is_entry=False)
            tp1_fill = float(sim_tp1["fill_price"]) or tp1
            p1_pts = (tp1_fill - entry_fill) if direction == "LONG" else (entry_fill - tp1_fill)
            p2_pts = (exit_fill - entry_fill) if direction == "LONG" else (entry_fill - exit_fill)
            gross_pts = w1 * p1_pts + (1.0 - w1) * p2_pts
        else:
            gross_pts = (exit_fill - entry_fill) if direction == "LONG" else (entry_fill - exit_fill)
        eff_fee_bps = float(fee_bps_rt) if fee_bps_rt is not None else float(spec.taker_fee_bps_per_side * 2)
        fee_pts = ((entry_fill + exit_fill) / 2.0) * (eff_fee_bps / 10000.0)
        net_r = (gross_pts - fee_pts) / risk
        slip_spread_bps_rt = round(
            float(sim_in["half_spread_bps"] + sim_in["slippage_bps"] + sim_out["half_spread_bps"] + sim_out["slippage_bps"]),
            2,
        )
    else:
        entry_fill = entry
        exit_fill = exit_px
        if scale_pct > 0 and tp1_hit:
            w1 = scale_pct / 100.0
            p1_pts = (tp1 - entry) if direction == "LONG" else (entry - tp1)
            p2_pts = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
            gross_pts = w1 * p1_pts + (1.0 - w1) * p2_pts
        else:
            gross_pts = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
        eff_fee_bps = round(cost_pct * 100.0, 2)
        cost_pts = entry * (cost_pct / 100.0)
        net_r = (gross_pts - cost_pts) / risk
        slip_spread_bps_rt = 0.0

    rr_planned = round(abs(tp1 - entry) / risk, 2) if risk > 0 else 0.0
    # Explicit raw (before-cost) vs cost vs after-cost R accounting
    if scale_pct > 0 and tp1_hit:
        w1 = scale_pct / 100.0
        raw_p1 = (tp1 - entry) if direction == "LONG" else (entry - tp1)
        raw_p2 = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
        raw_gross_pts = w1 * raw_p1 + (1.0 - w1) * raw_p2
    else:
        raw_gross_pts = (exit_px - entry) if direction == "LONG" else (entry - exit_px)
    gross_r = raw_gross_pts / risk if risk > 0 else 0.0
    cost_r_realized = gross_r - net_r

    if direction == "LONG":
        risk_fill = entry_fill - sl
        rr_at_fill = round((tp1 - entry_fill) / risk_fill, 2) if risk_fill > 0 else 0.0
    else:
        risk_fill = sl - entry_fill
        rr_at_fill = round((entry_fill - tp1) / risk_fill, 2) if risk_fill > 0 else 0.0

    post_sl_outcome: Optional[str] = None
    post_sl_tp1_bars: Optional[int] = None
    post_sl_bars_checked = 0
    if exit_reason in ("SL_HIT", "GAP_SL_HIT"):
        post_sl_outcome, post_sl_tp1_bars, post_sl_bars_checked = _evaluate_post_sl_outcome(
            h, l, direction, tp1, exit_idx, idx, max_hold
        )

    return {
        "exit_idx": exit_idx,
        "exit_px": exit_px,
        "fill": entry_fill,
        "exit_fill": exit_fill,
        "rr_planned": rr_planned,
        "rr_at_fill": rr_at_fill,
        "fees_bps_rt": round(eff_fee_bps, 2),
        "slippage_spread_bps_rt": slip_spread_bps_rt,
        "exit_reason": exit_reason,
        "hold_bars": max(1, exit_idx - idx),
        "gross_r": gross_r,
        "cost_r": cost_r_realized,
        "net_r": net_r,
        "mae_price": round(max_adv_px, 8),
        "mae_r": round(max_adv_px / risk, 4),
        "mfe_price": round(max_fav_px, 8),
        "mfe_r": round(max_fav_px / risk, 4),
        "bars_to_sl": bars_to_sl,
        "bars_to_tp1": bars_to_tp1,
        "bars_to_tp2": bars_to_tp2,
        "post_sl_outcome": post_sl_outcome,
        "post_sl_tp1_bars": post_sl_tp1_bars,
        "post_sl_bars_checked": post_sl_bars_checked,
    }


def _call_dynamic_plan(kwargs: Dict[str, Any], max_sl_atr: Optional[float]) -> Dict[str, Any]:
    sig_params = inspect.signature(build_dynamic_sl_tp_plan).parameters
    call_kw = dict(kwargs)
    if max_sl_atr is not None and "max_sl_atr" in sig_params:
        call_kw["max_sl_atr"] = max_sl_atr
    return build_dynamic_sl_tp_plan(**call_kw)


def _precompute_pivots(h: List[float], l: List[float], left: int = 3, right: int = 3) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    n = len(h)
    p_hi: List[Tuple[int, float]] = []
    p_lo: List[Tuple[int, float]] = []
    for i in range(left, max(left, n - right)):
        if all(h[i] > h[j] for j in range(i - left, i + right + 1) if j != i):
            p_hi.append((i, h[i]))
        if all(l[i] < l[j] for j in range(i - left, i + right + 1) if j != i):
            p_lo.append((i, l[i]))
    return p_hi, p_lo


def _detect_breakout_fast(h: List[float], l: List[float], c: List[float], idx: int, p_hi: List[Tuple[int, float]], p_lo: List[Tuple[int, float]], right: int = 3) -> Optional[Dict[str, Any]]:
    import bisect
    cutoff = idx - right
    def _build(all_p: List[Tuple[int, float]], is_res: bool) -> Optional[Dict[str, Any]]:
        pos = bisect.bisect_left(all_p, (cutoff, -float("inf")))
        tail = all_p[max(0, pos - 6) : pos]
        for a in range(len(tail) - 1, -1, -1):
            for b in range(a - 1, -1, -1):
                i1, v1 = tail[b]
                i2, v2 = tail[a]
                if i2 - i1 < 4:
                    continue
                if is_res and v2 >= v1:
                    continue
                if (not is_res) and v2 <= v1:
                    continue
                slope = (v2 - v1) / (i2 - i1)
                cur_line = v1 + slope * (idx - i1)
                prev_line = v1 + slope * (idx - 1 - i1)
                if is_res and c[idx] > cur_line and c[idx - 1] <= prev_line * 1.002:
                    return {"direction": "LONG", "line": cur_line}
                if (not is_res) and c[idx] < cur_line and c[idx - 1] >= prev_line * 0.998:
                    return {"direction": "SHORT", "line": cur_line}
        return None
    return _build(p_hi, True) or _build(p_lo, False)


def _simulate_variant(
    bars: Dict[str, List[Any]],
    variant: str,
    *,
    cost_pct: float,
    market: str = "CRYPTO",
    symbol: str = "REPLAY",
    timeframe: str = "1h",
    max_hold: int = 24,
    historical_news: Optional[List[Dict[str, Any]]] = None,
    historical_events: Optional[List[Dict[str, Any]]] = None,
    use_realistic_fills: bool = False,
) -> List[Dict[str, Any]]:
    o, h, l, c, v = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"]
    ts_list: List[datetime] = bars.get("t") or [datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(len(c))]
    n = len(c)
    trades: List[Dict[str, Any]] = []
    cooldown_until = 0
    start_idx = 205 if n > 230 else 45
    mkt_cap_atr = MAX_SL_ATR_BY_MARKET.get(market.upper(), 3.2)
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market) if use_realistic_fills else (None, None)
    has_news_archive = historical_news is not None or historical_events is not None

    is_baseline = variant in ("RAW_TL", "CURRENT_TL", "V2_FILTERED", "V2_OB_CONF")
    plan_mode: Optional[str] = None
    if variant in ("ATR_ONLY_SL",):
        plan_mode = "ATR_ONLY"
    elif variant in ("STRUCTURE_ONLY_SL",):
        plan_mode = "STRUCTURE_ONLY"
    elif variant in ("HYBRID_SL", "HYBRID_REGIME_FILT", "HYBRID_ENTRY_CONF", "HYBRID_FULL", "V3_DYNAMIC_SLTP", "V3_NO_EARLY_CUT", "V3_DYNAMIC_SLTP_WITH_NEWS"):
        plan_mode = "HYBRID"

    if apply_ob_retest := variant in ("OB_RETEST_ATR", "OB_RETEST_HYBRID"):
        return _simulate_ob_retest_variant(
            bars,
            variant,
            cost_pct=cost_pct,
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            max_hold=max_hold,
            use_realistic_fills=use_realistic_fills,
        )

    if variant.startswith("AB_SL_"):
        return _simulate_ablation_variant(
            bars,
            variant,
            cost_pct=cost_pct,
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            max_hold=max_hold,
            use_realistic_fills=use_realistic_fills,
        )

    apply_regime_gate = variant in (
        "V2_FILTERED", "V2_OB_CONF", "V3_DYNAMIC_SLTP", "V3_NO_EARLY_CUT", "V3_DYNAMIC_SLTP_WITH_NEWS",
        "HYBRID_REGIME_FILT", "HYBRID_ENTRY_CONF", "HYBRID_FULL",
    )
    apply_adx_ema_gate = variant in ("HYBRID_REGIME_FILT", "HYBRID_ENTRY_CONF", "HYBRID_FULL")
    apply_entry_conf = variant in ("HYBRID_ENTRY_CONF", "HYBRID_FULL")
    apply_news_hook = variant in ("HYBRID_FULL", "V3_DYNAMIC_SLTP_WITH_NEWS")
    apply_max_sl_cap = variant in ("HYBRID_SL", "HYBRID_REGIME_FILT", "HYBRID_ENTRY_CONF", "HYBRID_FULL")
    all_p_hi, all_p_lo = _precompute_pivots(h, l, 3, 3)

    for idx in range(start_idx, n - 2):
        if idx < cooldown_until:
            continue
        bo = _detect_breakout_fast(h, l, c, idx, all_p_hi, all_p_lo, 3)
        if not bo:
            continue
        c_slice = c[max(0, idx - 220) : idx + 1]
        h_slice = h[max(0, idx - 220) : idx + 1]
        l_slice = l[max(0, idx - 220) : idx + 1]
        o_slice = o[max(0, idx - 220) : idx + 1]
        v_slice = v[max(0, idx - 220) : idx + 1]
        direction = bo["direction"]
        atr = _atr14(h_slice, l_slice, c_slice)
        if atr <= 0:
            continue
        regime = _classify_regime(c_slice, h_slice, l_slice)

        if apply_regime_gate:
            rsi = _rsi14(c_slice)
            if rsi is not None and ((direction == "LONG" and rsi > 72) or (direction == "SHORT" and rsi < 28)):
                continue
            if regime == "CHOPPY":
                continue
            if variant == "V2_OB_CONF" and not _has_ob_alignment(o_slice, h_slice, l_slice, c_slice, direction, atr):
                continue

        if apply_adx_ema_gate:
            reg_info = analyze_regime_details(c_slice, h_slice, l_slice, volumes=v_slice)
            adx14 = reg_info.get("adx14")
            if reg_info.get("regime") in ("CHOPPY", "EVENT_DRIVEN"):
                continue
            if adx14 is not None and float(adx14) < 18.0:
                continue
            e20 = _ema(c_slice, 20)[-1]
            e50 = _ema(c_slice, 50)[-1]
            if e20 is not None and e50 is not None:
                if (direction == "LONG" and e20 <= e50) or (direction == "SHORT" and e20 >= e50):
                    continue

        if apply_entry_conf:
            ok_conf, _ = _entry_confirmed(o_slice, h_slice, l_slice, c_slice, v_slice, direction, bo["line"], atr, max_ext_atr=1.0)
            if not ok_conf:
                continue

        entry = float(c[idx])
        decision_dt = ts_list[idx]
        scale_pct = 0
        news_ctx = None
        quality_score: Optional[Any] = None
        news_flag = "DATA_UNAVAILABLE" if not has_news_archive else "NOT_USED_BASELINE"

        if not is_baseline and plan_mode is not None:
            if apply_news_hook and (historical_news is not None or historical_events is not None):
                news_ctx = get_market_news_intelligence(
                    market=market,
                    symbol=symbol,
                    as_of_utc=decision_dt,
                    raw_items_override=historical_news if historical_news is not None else [],
                    events_override=historical_events if historical_events is not None else [],
                )
            sr_res, sr_sup = [], []
            for p_i in range(max(2, idx - 55), idx - 2):
                if all(h[p_i] >= h[j] for j in range(p_i - 2, p_i + 3) if j != p_i):
                    sr_res.append(h[p_i])
                if all(l[p_i] <= l[j] for j in range(p_i - 2, p_i + 3) if j != p_i):
                    sr_sup.append(l[p_i])
            scale_pct = 0 if variant == "V3_NO_EARLY_CUT" else 50
            # Suppress CHOPPY block inside dynamic_sl_tp for pure SL-placement ablations
            plan_regime = regime if apply_regime_gate else ("RANGING" if regime == "CHOPPY" else regime)
            plan = _call_dynamic_plan(
                {
                    "market": market,
                    "symbol": symbol,
                    "direction": direction,
                    "entry": entry,
                    "highs": h[max(0, idx - 55) : idx + 1],
                    "lows": l[max(0, idx - 55) : idx + 1],
                    "closes": c[max(0, idx - 55) : idx + 1],
                    "volumes": v[max(0, idx - 55) : idx + 1],
                    "sr_supports": sr_sup,
                    "sr_resistances": sr_res,
                    "mode": plan_mode,
                    "scale_out_tp1_pct": scale_pct,
                    "regime_override": plan_regime,
                    "news_context": news_ctx,
                    "estimated_roundtrip_bps": cost_pct * 100.0,
                    "enforce_net_rr_gate": True,
                    "fx_rate_to_inr": 85.0,
                    "timeframe": timeframe,
                    "rules_override": {
                        "force_hybrid_stop_mode": False,
                        "disable_15m_signals": False,
                    },
                },
                max_sl_atr=mkt_cap_atr if apply_max_sl_cap else None,
            )
            if plan.get("verdict") != "APPROVED_PAPER":
                continue
            sl, tp1, tp2 = float(plan["sl"]), float(plan["tp1"]), float(plan["tp2"])
            quality_score = (plan.get("quality_score") or {}).get("score")
            if apply_news_hook and news_ctx is not None:
                news_flag = str((plan.get("news_context") or {}).get("event_risk_action") or "DATA_UNAVAILABLE")
            risk = abs(entry - sl)
            if risk <= 0:
                continue
            if apply_max_sl_cap and (risk / atr) > mkt_cap_atr + 1e-9:
                continue
        else:
            risk = max(atr * 1.35, entry * 0.0025)
            sl = (entry - risk) if direction == "LONG" else (entry + risk)
            tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
            tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)

        sim = _simulate_trade_path(
            o, h, l, c,
            idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            max_hold=max_hold, scale_pct=scale_pct, cost_pct=cost_pct,
            spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
        )
        trades.append({
            "idx": idx,
            "decision_ts": decision_dt.isoformat(),
            "symbol": symbol,
            "timeframe": timeframe,
            "scanner": variant,
            "direction": direction,
            "regime": regime,
            "quality_score": quality_score,
            "entry": entry,
            "fill": sim["fill"],
            "exit_fill": sim["exit_fill"],
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "rr_planned": sim["rr_planned"],
            "rr_at_fill": sim["rr_at_fill"],
            "fees_bps_rt": sim["fees_bps_rt"],
            "slippage_spread_bps_rt": sim["slippage_spread_bps_rt"],
            "news_flag": news_flag,
            "hold_bars": sim["hold_bars"],
            "exit_reason": sim["exit_reason"],
            "net_r": sim["net_r"],
            "mae_price": sim["mae_price"],
            "mae_r": sim["mae_r"],
            "mfe_price": sim["mfe_price"],
            "mfe_r": sim["mfe_r"],
            "bars_to_sl": sim["bars_to_sl"],
            "bars_to_tp1": sim["bars_to_tp1"],
            "bars_to_tp2": sim["bars_to_tp2"],
            "post_sl_outcome": sim["post_sl_outcome"],
            "post_sl_tp1_bars": sim["post_sl_tp1_bars"],
            "post_sl_bars_checked": sim["post_sl_bars_checked"],
            "news_applied": news_ctx is not None,
        })
        cooldown_until = sim["exit_idx"] + 1
    return trades


def _bucket_sl_stats(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(items)
    if n == 0:
        return {"trades": 0, "win_rate_pct": 0.0, "expectancy_r": 0.0, "sl_hit_pct": 0.0, "tp1_hit_pct": 0.0, "avg_mae_r": 0.0, "avg_mfe_r": 0.0, "stopped_then_tp_count": 0, "stopped_invalidated_count": 0}
    rs = [t["net_r"] for t in items]
    sl_n = sum(1 for t in items if t.get("exit_reason") in ("SL_HIT", "GAP_SL_HIT"))
    tp1_n = sum(1 for t in items if t.get("bars_to_tp1") is not None)
    st_tp = sum(1 for t in items if t.get("post_sl_outcome") == "STOPPED_OUT_THEN_TARGET_REACHED")
    st_inv = sum(1 for t in items if t.get("post_sl_outcome") == "STOPPED_OUT_AND_TRADE_INVALIDATED")
    return {
        "trades": n,
        "win_rate_pct": round(sum(1 for r in rs if r > 0) / n * 100.0, 1),
        "expectancy_r": round(sum(rs) / n, 3),
        "sl_hit_pct": round(sl_n / n * 100.0, 1),
        "tp1_hit_pct": round(tp1_n / n * 100.0, 1),
        "avg_mae_r": round(sum(float(t.get("mae_r") or 0.0) for t in items) / n, 3),
        "avg_mfe_r": round(sum(float(t.get("mfe_r") or 0.0) for t in items) / n, 3),
        "stopped_then_tp_count": st_tp,
        "stopped_invalidated_count": st_inv,
    }


def _summarize(trades: List[Dict[str, Any]], *, n_trials: int = 7) -> Dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "trades": 0, "status": "INSUFFICIENT_SAMPLE", "win_rate_pct": 0.0, "expectancy_r": 0.0,
            "total_r": 0.0, "profit_factor": None, "max_dd_r": 0.0, "avg_dd_r": 0.0,
            "sharpe": None, "sortino": None, "calmar": None, "dsr": None, "overfit_risk": "UNKNOWN",
            "avg_hold_bars": 0.0, "max_consec_wins": 0, "max_consec_losses": 0, "exit_dist": {},
            "sl_hit_pct": 0.0, "tp1_hit_pct": 0.0, "tp2_hit_pct": 0.0,
            "avg_time_to_sl": None, "avg_time_to_tp": None, "avg_time_to_tp2": None,
            "avg_mae_r": 0.0, "avg_mfe_r": 0.0,
            "stopped_then_tp_count": 0, "stopped_invalidated_count": 0, "stopped_then_tp_rate_pct": None,
            "by_symbol": {}, "by_regime": {}, "by_timeframe": {},
            "equity_curve": [], "dd_curve": [],
        }
    rs = [t["net_r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [abs(r) for r in rs if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else None
    eq = peak = max_dd = 0.0
    dds: List[float] = []
    cw = cl = mcw = mcl = 0
    exit_dist: Dict[str, int] = defaultdict(int)
    sym_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    reg_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    tf_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    sl_times: List[int] = []
    tp1_times: List[int] = []
    tp2_times: List[int] = []
    stopped_then_tp = 0
    stopped_inv = 0

    for t in trades:
        r = t["net_r"]
        eq += r
        peak = max(peak, eq)
        dd = peak - eq
        max_dd = max(max_dd, dd)
        dds.append(dd)
        if r > 0:
            cw += 1; cl = 0; mcw = max(mcw, cw)
        else:
            cl += 1; cw = 0; mcl = max(mcl, cl)
        exit_dist[t.get("exit_reason", "OTHER")] += 1
        sym_buckets[str(t.get("symbol", "UNKNOWN"))].append(t)
        reg_buckets[str(t.get("regime", "UNKNOWN"))].append(t)
        tf_buckets[str(t.get("timeframe", "UNKNOWN"))].append(t)
        if t.get("bars_to_sl") is not None:
            sl_times.append(int(t["bars_to_sl"]))
        if t.get("bars_to_tp1") is not None:
            tp1_times.append(int(t["bars_to_tp1"]))
        if t.get("bars_to_tp2") is not None:
            tp2_times.append(int(t["bars_to_tp2"]))
        if t.get("post_sl_outcome") == "STOPPED_OUT_THEN_TARGET_REACHED":
            stopped_then_tp += 1
        elif t.get("post_sl_outcome") == "STOPPED_OUT_AND_TRADE_INVALIDATED":
            stopped_inv += 1

    sl_hits = len(sl_times)
    tp1_hits = len(tp1_times)
    tp2_hits = exit_dist.get("TP2_HIT", 0)
    mean_r = sum(rs) / n
    sd_r = statistics.stdev(rs) if n >= 2 else 0.0
    down_vals = [r for r in rs if r < 0]
    down_sd = math.sqrt(sum(r * r for r in down_vals) / max(1, len(down_vals))) if down_vals else 0.0
    sharpe = (mean_r / sd_r) if sd_r > 0 else 0.0
    sortino = (mean_r / down_sd) if down_sd > 0 else None
    calmar = (eq / max_dd) if max_dd > 0 else None
    dsr_info = compute_deflated_sharpe(sharpe, n_obs=n, n_trials=n_trials)
    eq_pts: List[float] = []
    dd_pts: List[float] = []
    run_eq = run_peak = 0.0
    for r in rs:
        run_eq += r
        run_peak = max(run_peak, run_eq)
        eq_pts.append(round(run_eq, 3))
        dd_pts.append(round(run_peak - run_eq, 3))
    if len(eq_pts) > 120:
        step = len(eq_pts) / 120.0
        idxs = sorted({min(len(eq_pts) - 1, int(i * step)) for i in range(120)} | {len(eq_pts) - 1})
        eq_pts = [eq_pts[i] for i in idxs]
        dd_pts = [dd_pts[i] for i in idxs]
    return {
        "trades": n,
        "status": "OK" if n >= 30 else "INSUFFICIENT_SAMPLE",
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "expectancy_r": round(mean_r, 3),
        "total_r": round(eq, 2),
        "profit_factor": round(pf, 2) if pf is not None else None,
        "max_dd_r": round(max_dd, 2),
        "avg_dd_r": round(sum(dds) / len(dds), 2),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3) if sortino is not None else None,
        "calmar": round(calmar, 3) if calmar is not None else None,
        "dsr": dsr_info.get("dsr"),
        "overfit_risk": dsr_info.get("overfit_risk"),
        "avg_hold_bars": round(sum(t.get("hold_bars", 1) for t in trades) / n, 1),
        "max_consec_wins": mcw,
        "max_consec_losses": mcl,
        "exit_dist": dict(exit_dist),
        "sl_hit_pct": round(sl_hits / n * 100.0, 1),
        "tp1_hit_pct": round(tp1_hits / n * 100.0, 1),
        "tp2_hit_pct": round(tp2_hits / n * 100.0, 1),
        "avg_time_to_sl": round(sum(sl_times) / sl_hits, 2) if sl_hits else None,
        "avg_time_to_tp": round(sum(tp1_times) / tp1_hits, 2) if tp1_hits else None,
        "avg_time_to_tp2": round(sum(tp2_times) / len(tp2_times), 2) if tp2_times else None,
        "avg_mae_r": round(sum(float(t.get("mae_r") or 0.0) for t in trades) / n, 3),
        "avg_mfe_r": round(sum(float(t.get("mfe_r") or 0.0) for t in trades) / n, 3),
        "stopped_then_tp_count": stopped_then_tp,
        "stopped_invalidated_count": stopped_inv,
        "stopped_then_tp_rate_pct": round(stopped_then_tp / sl_hits * 100.0, 1) if sl_hits else None,
        "by_symbol": {k: _bucket_sl_stats(v) for k, v in sorted(sym_buckets.items())},
        "by_regime": {k: _bucket_sl_stats(v) for k, v in sorted(reg_buckets.items())},
        "by_timeframe": {k: _bucket_sl_stats(v) for k, v in sorted(tf_buckets.items())},
        "equity_curve": eq_pts,
        "dd_curve": dd_pts,
    }


def _chronological_splits(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    ordered = sorted(trades, key=lambda x: x.get("decision_ts", ""))
    n = len(ordered)
    if n < 15:
        return {"status": "INSUFFICIENT_VALIDATION", "is": _summarize(ordered), "val": None, "oos": None}
    i1 = int(n * 0.60)
    i2 = int(n * 0.80)
    return {
        "status": "SPLIT_60_20_20",
        "is": _summarize(ordered[:i1]),
        "val": _summarize(ordered[i1:i2]),
        "oos": _summarize(ordered[i2:]),
    }


def _detect_ob_setup_at(
    o: List[float], h: List[float], l: List[float], c: List[float], idx: int, *, min_disp: float = 1.5, swing_lb: int = 4
) -> Optional[Dict[str, Any]]:
    """Zero-look-ahead single-bar SMC Order Block detector matching orderblock_engine.py rules."""
    if idx < max(22, swing_lb + 5):
        return None
    bodies = [abs(c[j] - o[j]) for j in range(idx - 20, idx)]
    med_body = statistics.median(bodies) if bodies else 0.0
    if med_body <= 0:
        return None
    disp_mult = abs(c[idx] - o[idx]) / med_body
    if disp_mult < min_disp:
        return None
    prior_hi = max(h[idx - swing_lb : idx])
    prior_lo = min(l[idx - swing_lb : idx])
    is_bull = c[idx] > prior_hi and c[idx] > o[idx]
    is_bear = c[idx] < prior_lo and c[idx] < o[idx]
    if not (is_bull or is_bear):
        return None
    direction = "LONG" if is_bull else "SHORT"
    ob_idx = -1
    for j in range(idx - 1, max(-1, idx - 4), -1):
        if direction == "LONG" and c[j] < o[j]:
            ob_idx = j
            break
        if direction == "SHORT" and c[j] > o[j]:
            ob_idx = j
            break
    if ob_idx < 0:
        return None
    ob_low = float(l[ob_idx])
    ob_high = float(h[ob_idx])
    if ob_high <= ob_low:
        return None
    return {
        "direction": direction,
        "ob_low": ob_low,
        "ob_high": ob_high,
        "z_level": (ob_low + ob_high) / 2.0,
    }


def _simulate_ob_retest_variant(
    bars: Dict[str, List[Any]],
    variant: str,
    *,
    cost_pct: float,
    market: str = "CRYPTO",
    symbol: str = "REPLAY",
    timeframe: str = "1h",
    max_hold: int = 24,
    use_realistic_fills: bool = False,
) -> List[Dict[str, Any]]:
    o, h, l, c, v = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"]
    ts_list: List[datetime] = bars.get("t") or [datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(len(c))]
    n = len(c)
    trades: List[Dict[str, Any]] = []
    cooldown_until = 0
    start_idx = 205 if n > 230 else 45
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market) if use_realistic_fills else (None, None)
    use_hybrid = variant == "OB_RETEST_HYBRID"
    mkt_cap_atr = MAX_SL_ATR_BY_MARKET.get(market.upper(), 3.5)
    min_sl_cost_dist_mult = 3.0 if market.upper() == "CRYPTO" else 2.5

    for idx in range(start_idx, n - 4):
        if idx < cooldown_until:
            continue
        ob = _detect_ob_setup_at(o, h, l, c, idx)
        if not ob:
            continue
        atr = _atr14(h[: idx + 1], l[: idx + 1], c[: idx + 1])
        if atr <= 0:
            continue
        direction = ob["direction"]
        entry = float(ob["z_level"])
        # Wait strictly forward (up to 8 bars) for limit retest inside OB midpoint
        fill_idx = None
        for k in range(idx + 1, min(n - 2, idx + 9)):
            inv_px = ob["ob_low"] * 0.999 if direction == "LONG" else ob["ob_high"] * 1.001
            if (direction == "LONG" and c[k] < inv_px) or (direction == "SHORT" and c[k] > inv_px):
                break
            if l[k] <= entry <= h[k]:
                fill_idx = k
                break
        if fill_idx is None:
            continue
        if use_hybrid:
            raw_sl = (ob["ob_low"] - 0.35 * atr) if direction == "LONG" else (ob["ob_high"] + 0.35 * atr)
            min_dist = 1.80 * atr
            risk = max(abs(entry - raw_sl), min_dist)
        else:
            risk = 1.80 * atr
        min_fee_dist = entry * (cost_pct / 100.0) * min_sl_cost_dist_mult
        if risk < min_fee_dist or (risk / atr) > mkt_cap_atr:
            continue
        sl = (entry - risk) if direction == "LONG" else (entry + risk)
        tp1 = (entry + risk * 1.8) if direction == "LONG" else max(1e-8, entry - risk * 1.8)
        tp2 = (entry + risk * 2.8) if direction == "LONG" else max(1e-8, entry - risk * 2.8)
        regime = _classify_regime(c[: idx + 1], h[: idx + 1], l[: idx + 1])
        path = _simulate_trade_path(
            o, h, l, c,
            idx=fill_idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            max_hold=max_hold, scale_pct=50, cost_pct=cost_pct, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
        )
        trades.append({
            "idx": idx,
            "fill_idx": fill_idx,
            "decision_ts": ts_list[fill_idx].isoformat(),
            "symbol": symbol,
            "timeframe": timeframe,
            "scanner": variant,
            "direction": direction,
            "regime": regime,
            "planned_entry": round(entry, 6),
            "sl": round(sl, 6),
            "tp1": round(tp1, 6),
            "tp2": round(tp2, 6),
            "news_applied": False,
            **path,
        })
        cooldown_until = path["exit_idx"] + 2
    return trades


def _simulate_ablation_variant(
    bars: Dict[str, List[Any]],
    variant: str,
    *,
    cost_pct: float,
    market: str = "CRYPTO",
    symbol: str = "REPLAY",
    timeframe: str = "1h",
    max_hold: int = 24,
    use_realistic_fills: bool = False,
) -> List[Dict[str, Any]]:
    o, h, l, c, v = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"]
    ts_list: List[datetime] = bars.get("t") or [datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(len(c))]
    n = len(c)
    trades: List[Dict[str, Any]] = []
    cooldown_until = 0
    start_idx = 205 if n > 230 else 45
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market) if use_realistic_fills else (None, None)

    sl_mult_map = {"AB_SL_1.35": 1.35, "AB_SL_1.50": 1.50, "AB_SL_1.80": 1.80, "AB_SL_2.20": 2.20}
    sl_mult = sl_mult_map.get(variant, 1.80)
    use_be_fee = variant == "AB_SL_1.80_BE_FEE"
    use_adx = variant == "AB_SL_1.80_ADX18"
    use_ema = variant == "AB_SL_1.80_EMA_ALIGN"
    all_p_hi, all_p_lo = _precompute_pivots(h, l, 3, 3)

    for idx in range(start_idx, n - 2):
        if idx < cooldown_until:
            continue
        bo = _detect_breakout_fast(h, l, c, idx, all_p_hi, all_p_lo, 3)
        if not bo:
            continue
        direction = bo["direction"]
        s0 = max(0, idx - 220)
        c_slice, h_slice, l_slice, v_slice = c[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1], v[s0 : idx + 1]
        atr = _atr14(h_slice, l_slice, c_slice)
        if atr <= 0:
            continue
        if use_adx:
            reg_info = analyze_regime_details(c_slice, h_slice, l_slice, volumes=v_slice)
            adx14 = reg_info.get("adx14")
            if adx14 is None or float(adx14) < 18.0:
                continue
        if use_ema:
            e20 = _ema(c_slice, 20)[-1]
            e50 = _ema(c_slice, 50)[-1]
            if e20 is None or e50 is None or (direction == "LONG" and e20 <= e50) or (direction == "SHORT" and e20 >= e50):
                continue
        entry = float(c[idx])
        risk = max(atr * sl_mult, entry * 0.0025)
        sl = (entry - risk) if direction == "LONG" else (entry + risk)
        tp1 = (entry + risk * 1.6) if direction == "LONG" else max(1e-8, entry - risk * 1.6)
        tp2 = (entry + risk * 2.5) if direction == "LONG" else max(1e-8, entry - risk * 2.5)
        path = _simulate_trade_path(
            o, h, l, c,
            idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            max_hold=max_hold, scale_pct=50, cost_pct=cost_pct, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
        )
        # Note BE fee offset impact when TP1 hit then stopped at breakeven
        if use_be_fee and path.get("exit_reason") == "BE_TRAIL_EXIT":
            path["net_r"] = round(path["net_r"] + (entry * cost_pct / 100.0 * 0.5) / risk, 4)
        trades.append({
            "idx": idx,
            "decision_ts": ts_list[idx].isoformat(),
            "symbol": symbol,
            "timeframe": timeframe,
            "scanner": variant,
            "direction": direction,
            "regime": _classify_regime(c_slice, h_slice, l_slice),
            "planned_entry": round(entry, 6),
            "sl": round(sl, 6),
            "tp1": round(tp1, 6),
            "tp2": round(tp2, 6),
            "news_applied": False,
            **path,
        })
        cooldown_until = path["exit_idx"] + 2
    return trades


def _fetch_binance(symbol: str, interval: str = "1h", limit: int = 500) -> Optional[Dict[str, List[Any]]]:
    """Fetch up to `limit` completed Binance spot klines (paginates automatically past 1000)."""
    target = max(60, int(limit or 500))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for base in BINANCE_MIRRORS:
        try:
            collected: List[List[Any]] = []
            end_time: Optional[int] = None
            seen_ts: set[int] = set()
            while len(collected) < target:
                batch_lim = min(1000, target - len(collected))
                params: Dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": batch_lim}
                if end_time is not None:
                    params["endTime"] = end_time
                r = httpx.get(f"{base}/api/v3/klines", params=params, timeout=12.0)
                if r.status_code != 200:
                    break
                rows = r.json()
                if not isinstance(rows, list) or not rows:
                    break
                closed_rows = [x for x in rows if int(x[6]) < now_ms] if len(rows[0]) > 6 else rows
                new_rows = [x for x in closed_rows if int(x[0]) not in seen_ts]
                if not new_rows:
                    break
                for x in new_rows:
                    seen_ts.add(int(x[0]))
                collected = new_rows + collected
                oldest_open = int(rows[0][0])
                if end_time is not None and oldest_open >= end_time:
                    break
                end_time = oldest_open - 1
                if len(rows) < batch_lim:
                    break
            if len(collected) > 50:
                collected.sort(key=lambda x: int(x[0]))
                collected = collected[-target:]
                return {
                    "t": [datetime.fromtimestamp(int(x[0]) / 1000.0, tz=timezone.utc) for x in collected],
                    "o": [float(x[1]) for x in collected],
                    "h": [float(x[2]) for x in collected],
                    "l": [float(x[3]) for x in collected],
                    "c": [float(x[4]) for x in collected],
                    "v": [float(x[5]) for x in collected],
                }
        except Exception:
            continue
    return None


def _fetch_yahoo_chart(symbol: str, range_str: str = "2y", interval: str = "1d", max_bars: Optional[int] = None) -> Optional[Dict[str, List[Any]]]:
    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.1"}
    for base in YAHOO_MIRRORS:
        try:
            r = httpx.get(f"{base}/v8/finance/chart/{symbol}", params={"range": range_str, "interval": interval}, headers=headers, timeout=12.0)
            if r.status_code != 200:
                continue
            res = (r.json().get("chart") or {}).get("result") or []
            if not res:
                continue
            ts_raw = res[0].get("timestamp") or []
            q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
            t, o, h, l, c, v = [], [], [], [], [], []
            for ti, oi, hi, li, ci, vi in zip(ts_raw, q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])):
                if None in (ti, oi, hi, li, ci):
                    continue
                t.append(datetime.fromtimestamp(int(ti), tz=timezone.utc))
                o.append(float(oi)); h.append(float(hi)); l.append(float(li)); c.append(float(ci)); v.append(float(vi or 0.0))
            if max_bars and len(c) > max_bars:
                t, o, h, l, c, v = t[-max_bars:], o[-max_bars:], h[-max_bars:], l[-max_bars:], c[-max_bars:], v[-max_bars:]
            if len(c) > 60:
                return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
        except Exception:
            continue
    return None


def _print_table(title: str, results: Dict[str, Dict[str, Any]]) -> None:
    print(f"\n=== {title} ===")
    for var, s in results.items():
        oos = (s.get("splits") or {}).get("oos")
        oos_txt = f"OOS={oos['expectancy_r']:+.2f}R(N={oos['trades']})" if oos else "OOS=N/A"
        sl_tp = s.get("stopped_then_tp_rate_pct")
        pass_ok = bool(
            s["trades"] >= 100
            and oos and oos.get("expectancy_r", -1) > 0
            and (s.get("profit_factor") or 0) >= 1.2
            and (sl_tp is None or sl_tp <= 15.0)
            and (s.get("dsr") or 0) >= 0.95
        )
        gate_tag = "EDGE_OK" if pass_ok else ("INSUFF" if s["trades"] < 30 else "NO_EDGE")
        print(
            f"  {var:19s} | N={s['trades']:3d} | WR={s['win_rate_pct']:5.1f}% | ExpR={s['expectancy_r']:+.3f} | "
            f"TotalR={s['total_r']:+6.2f} | PF={str(s['profit_factor']):4s} | DD={s['max_dd_r']:5.2f}R | "
            f"SL={s['sl_hit_pct']:4.1f}% | TP1={s['tp1_hit_pct']:4.1f}% | TP2={s['tp2_hit_pct']:4.1f}% | "
            f"MAE={s['avg_mae_r']:.2f}R | MFE={s['avg_mfe_r']:.2f}R | "
            f"SL->TP={s['stopped_then_tp_count']:2d}/{s['stopped_invalidated_count']:2d} | "
            f"DSR={str(s['dsr']):6s} | {oos_txt} | {gate_tag}"
        )


def _summarize_step2_bucket(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact Step-2 summary: trades, win rate, R before costs, cost, R after costs, PF."""
    n = len(trades)
    if n == 0:
        return {
            "trades": 0,
            "win_rate_pct": 0.0,
            "gross_r_avg": 0.0,
            "cost_r_avg": 0.0,
            "net_r_avg": 0.0,
            "gross_r_total": 0.0,
            "cost_r_total": 0.0,
            "net_r_total": 0.0,
            "profit_factor": None,
        }
    grs = [float(t.get("gross_r", t.get("net_r", 0.0))) for t in trades]
    crs = [float(t.get("cost_r", 0.0)) for t in trades]
    nrs = [float(t.get("net_r", 0.0)) for t in trades]
    wins = [r for r in nrs if r > 0]
    losses = [abs(r) for r in nrs if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else None
    return {
        "trades": n,
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "gross_r_avg": round(sum(grs) / n, 4),
        "cost_r_avg": round(sum(crs) / n, 4),
        "net_r_avg": round(sum(nrs) / n, 4),
        "gross_r_total": round(sum(grs), 2),
        "cost_r_total": round(sum(crs), 2),
        "net_r_total": round(sum(nrs), 2),
        "profit_factor": round(pf, 2) if pf is not None else None,
    }


def _run_random_baseline_1000(
    trades: List[Dict[str, Any]],
    *,
    n_runs: int = 1000,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Exact direction-randomized baseline: same symbols, entry times, stop/target
    distances, exits, costs, and filters — only LONG/SHORT flipped randomly.
    """
    import random

    n = len(trades)
    if n == 0:
        return {"runs": n_runs, "trades": 0, "actual_net_r_avg": 0.0, "rand_median_net_r_avg": 0.0, "rand_p5_net_r_avg": 0.0, "rand_p95_net_r_avg": 0.0, "beat_pct": None}
    rng = random.Random(seed)
    long_vals = [float(t["rand_long_net_r"]) for t in trades]
    short_vals = [float(t["rand_short_net_r"]) for t in trades]
    actual_avg = sum(float(t["net_r"]) for t in trades) / n
    run_avgs: List[float] = []
    beats = 0
    for _ in range(n_runs):
        s = 0.0
        for lv, sv in zip(long_vals, short_vals):
            s += lv if rng.getrandbits(1) else sv
        avg = s / n
        run_avgs.append(avg)
        if actual_avg > avg:
            beats += 1
    run_avgs.sort()
    p5 = run_avgs[max(0, int(0.05 * (n_runs - 1)))]
    p50 = run_avgs[n_runs // 2]
    p95 = run_avgs[min(n_runs - 1, int(0.95 * (n_runs - 1)))]
    return {
        "runs": n_runs,
        "trades": n,
        "actual_net_r_avg": round(actual_avg, 4),
        "rand_mean_net_r_avg": round(sum(run_avgs) / n_runs, 4),
        "rand_median_net_r_avg": round(p50, 4),
        "rand_p5_net_r_avg": round(p5, 4),
        "rand_p95_net_r_avg": round(p95, 4),
        "beat_pct": round((beats / n_runs) * 100.0, 1),
    }


def _simulate_step2_series(
    bars: Dict[str, List[Any]],
    *,
    market: str,
    symbol: str,
    timeframe: str,
    rules: Dict[str, Any],
    stop_mode: str = "CURRENT_TL",
    max_hold: int = 24,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Simulate OLD vs NEW Step-1 rules identically on one OHLCV series using 70/30
    chronological split tagging (`dev` = oldest 70%, `test` = newest 30%).
    Returns `(eligible_trades, futures_only_trades)`.
    """
    o, h, l, c, v = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"]
    ts_list: List[datetime] = bars["t"]
    n = len(c)
    if n < 80:
        return [], []
    split_bar = int(n * 0.70)
    start_idx = 205 if n > 240 else 45
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market)
    cost_bd = compute_roundtrip_cost_breakdown(
        {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY"}.get(symbol, symbol),
        market_hint="FUTURES" if market == "INDEX_FUTURES" else market,
    )
    rt_cost_frac = float(cost_bd["total_frac_rt"])
    use_bt_cost = bool(rules.get("use_backtest_cost_model", True))
    disable_15m = bool(rules.get("disable_15m_signals", True))
    no_nse_short = bool(rules.get("nse_cash_no_overnight_short", True))
    cost_filt_on = bool(rules.get("cost_filter_enabled", True))
    max_cost_r = float(rules.get("max_cost_r", 0.2))
    fill_rr_on = bool(rules.get("enforce_fill_rr_gate", True))
    min_fill_rr = float(rules.get("min_fill_rr", 1.5))

    if disable_15m and timeframe == "15m":
        return [], []

    all_p_hi, all_p_lo = _precompute_pivots(h, l, 3, 3)
    eligible: List[Dict[str, Any]] = []
    futures_only: List[Dict[str, Any]] = []
    cooldown_until = 0

    for idx in range(start_idx, n - 2):
        if idx < cooldown_until:
            continue
        bo = _detect_breakout_fast(h, l, c, idx, all_p_hi, all_p_lo, 3)
        if not bo:
            continue
        direction = bo["direction"]
        s0 = max(0, idx - 220)
        c_slice, h_slice, l_slice, v_slice = c[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1], v[s0 : idx + 1]
        atr = _atr14(h_slice, l_slice, c_slice)
        if atr <= 0:
            continue
        entry = float(c[idx])
        if entry <= 0:
            continue

        if stop_mode == "CURRENT_TL":
            # Exact legacy baseline multipliers (UNCHANGED)
            risk = max(atr * 1.35, entry * 0.0025)
            sl = (entry - risk) if direction == "LONG" else (entry + risk)
            tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
            tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)
            scale_pct = 0
        else:
            sr_res, sr_sup = [], []
            for p_i in range(max(2, idx - 55), idx - 2):
                if all(h[p_i] >= h[j] for j in range(p_i - 2, p_i + 3) if j != p_i):
                    sr_res.append(h[p_i])
                if all(l[p_i] <= l[j] for j in range(p_i - 2, p_i + 3) if j != p_i):
                    sr_sup.append(l[p_i])
            plan_rules = dict(rules)
            # Keep NSE cash SHORT segregated explicitly below instead of dropping silently before bucket reporting
            plan_rules["nse_cash_no_overnight_short"] = False
            plan = build_dynamic_sl_tp_plan(
                market=market,
                symbol=symbol,
                direction=direction,
                entry=entry,
                highs=h[max(0, idx - 55) : idx + 1],
                lows=l[max(0, idx - 55) : idx + 1],
                closes=c[max(0, idx - 55) : idx + 1],
                volumes=v[max(0, idx - 55) : idx + 1],
                sr_supports=sr_sup,
                sr_resistances=sr_res,
                mode="HYBRID",
                scale_out_tp1_pct=50,
                timeframe=timeframe,
                enforce_net_rr_gate=True,
                fx_rate_to_inr=85.0,
                rules_override=plan_rules,
            )
            if plan.get("verdict") != "APPROVED_PAPER":
                continue
            sl, tp1, tp2 = float(plan["sl"]), float(plan["tp1"]), float(plan["tp2"])
            risk = abs(entry - sl)
            scale_pct = 50
            if risk <= 0:
                continue

        # Step 1.1: Cost filter on planned stop distance
        if cost_filt_on:
            planned_cost_r = (rt_cost_frac * entry) / risk
            if planned_cost_r > max_cost_r + 1e-12:
                continue

        # Step 1.5: Check R:R again at actual/simulated fill price
        if fill_rr_on:
            sim_in = simulate_realistic_fill(direction, entry, spec=bt_spec, is_entry=True)
            entry_fill_px = float(sim_in["fill_price"]) or entry
            risk_f = (entry_fill_px - sl) if direction == "LONG" else (sl - entry_fill_px)
            rew_f = (tp1 - entry_fill_px) if direction == "LONG" else (entry_fill_px - tp1)
            rr_f = (rew_f / risk_f) if risk_f > 0 else 0.0
            if rr_f + 1e-9 < min_fill_rr:
                continue

        tp1_dist = abs(tp1 - entry)
        tp2_dist = abs(tp2 - entry)
        cost_pct_legacy = 0.20 if market == "CRYPTO" else (0.39 if market == "NSE_EQUITY" else (0.03 if market == "FOREX" else 0.08))
        sim_spec = bt_spec if use_bt_cost else None
        sim_fee = bt_fee_bps_rt if use_bt_cost else None

        actual = _simulate_trade_path(
            o, h, l, c,
            idx=idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            max_hold=max_hold, scale_pct=scale_pct, cost_pct=cost_pct_legacy,
            spec=sim_spec, fee_bps_rt=sim_fee,
        )
        # Precompute mirrored direction with identical distances/exits/costs for exact 1,000x random baseline
        opp_dir = "SHORT" if direction == "LONG" else "LONG"
        opp_sl = (entry - risk) if opp_dir == "LONG" else (entry + risk)
        opp_tp1 = (entry + tp1_dist) if opp_dir == "LONG" else max(1e-6, entry - tp1_dist)
        opp_tp2 = (entry + tp2_dist) if opp_dir == "LONG" else max(1e-6, entry - tp2_dist)
        opp = _simulate_trade_path(
            o, h, l, c,
            idx=idx, direction=opp_dir, entry=entry, sl=opp_sl, tp1=opp_tp1, tp2=opp_tp2,
            max_hold=max_hold, scale_pct=scale_pct, cost_pct=cost_pct_legacy,
            spec=sim_spec, fee_bps_rt=sim_fee,
        )

        rec = {
            "idx": idx,
            "split": "dev" if idx < split_bar else "test",
            "decision_ts": ts_list[idx].isoformat(),
            "market": market,
            "symbol": symbol,
            "timeframe": timeframe,
            "direction": direction,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "gross_r": actual["gross_r"],
            "cost_r": actual["cost_r"],
            "net_r": actual["net_r"],
            "exit_reason": actual["exit_reason"],
            "rand_long_net_r": actual["net_r"] if direction == "LONG" else opp["net_r"],
            "rand_short_net_r": actual["net_r"] if direction == "SHORT" else opp["net_r"],
        }
        if no_nse_short and market == "NSE_EQUITY" and direction == "SHORT":
            rec["trade_eligibility"] = "futures only"
            futures_only.append(rec)
        else:
            rec["trade_eligibility"] = "cash_or_futures"
            eligible.append(rec)
        cooldown_until = actual["exit_idx"] + 2
    return eligible, futures_only


def _run_step2_report(args: argparse.Namespace) -> int:
    """Execute Step-2 evaluation: >=2y 1h/1d, 70/30 dev/test, 1000x random, Old vs New rules."""
    old_rules = {
        "cost_filter_enabled": False,
        "use_backtest_cost_model": False,
        "disable_15m_signals": False,
        "nse_cash_no_overnight_short": False,
        "enforce_fill_rr_gate": False,
        "disable_quality_score_gating": False,
        "force_hybrid_stop_mode": False,
    }
    new_rules = get_rule_switches()

    datasets = [
        ("CRYPTO", "1h", DEFAULT_CRYPTO, lambda s: _fetch_binance(s, "1h", 17520)),
        ("CRYPTO", "1d", DEFAULT_CRYPTO, lambda s: _fetch_binance(s, "1d", 1000)),
        ("CRYPTO", "15m", DEFAULT_CRYPTO_COMPARE, lambda s: _fetch_binance(s, "15m", 3000)),
        ("NSE_EQUITY", "1h", DEFAULT_NSE, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("NSE_EQUITY", "1d", DEFAULT_NSE, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
        ("FOREX", "1h", DEFAULT_FOREX, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("FOREX", "1d", DEFAULT_FOREX, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
        ("COMMODITY", "1h", DEFAULT_COMMODITY, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("COMMODITY", "1d", DEFAULT_COMMODITY, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
    ]

    coverage: List[Dict[str, Any]] = []
    results: Dict[str, Any] = {"OLD_CURRENT_TL": {}, "NEW_CURRENT_TL": {}, "NEW_HYBRID": {}}
    futures_only_all: List[Dict[str, Any]] = []
    bucket_trades: Dict[str, List[Dict[str, Any]]] = {k: [] for k in results}

    print("Fetching >=2y historical bars (or maximum available from free public APIs)...")
    series_cache: List[Tuple[str, str, str, Dict[str, List[Any]]]] = []
    for mkt, tf, syms, loader in datasets:
        for sym in syms:
            b = loader(sym)
            if not b:
                coverage.append({"market": mkt, "timeframe": tf, "symbol": sym, "bars": 0, "status": "DATA_UNAVAILABLE"})
                continue
            b, dropped = _drop_forming_bars(b, tf)
            ts = b["t"]
            span_days = round((ts[-1] - ts[0]).total_seconds() / 86400.0, 1) if len(ts) >= 2 else 0.0
            coverage.append({
                "market": mkt, "timeframe": tf, "symbol": sym, "bars": len(ts),
                "dropped_forming": dropped, "first_ts": ts[0].date().isoformat(),
                "last_ts": ts[-1].date().isoformat(), "span_days": span_days,
                "meets_2y": span_days >= 700.0,
            })
            series_cache.append((mkt, tf, sym, b))

    for mkt, tf, sym, b in series_cache:
        t_old, _ = _simulate_step2_series(b, market=mkt, symbol=sym, timeframe=tf, rules=old_rules, stop_mode="CURRENT_TL")
        bucket_trades["OLD_CURRENT_TL"].extend(t_old)

        t_new_tl, f_new_tl = _simulate_step2_series(b, market=mkt, symbol=sym, timeframe=tf, rules=new_rules, stop_mode="CURRENT_TL")
        bucket_trades["NEW_CURRENT_TL"].extend(t_new_tl)
        futures_only_all.extend([{**x, "setup": "NEW_CURRENT_TL"} for x in f_new_tl])

        t_new_hyb, f_new_hyb = _simulate_step2_series(b, market=mkt, symbol=sym, timeframe=tf, rules=new_rules, stop_mode="HYBRID")
        bucket_trades["NEW_HYBRID"].extend(t_new_hyb)
        futures_only_all.extend([{**x, "setup": "NEW_HYBRID"} for x in f_new_hyb])

    print("\n=== DATA COVERAGE SUMMARY ===")
    for mkt, tf, _, _ in datasets:
        rows = [c for c in coverage if c["market"] == mkt and c["timeframe"] == tf and c.get("bars", 0) > 0]
        if not rows:
            print(f"  {mkt:11s} {tf:3s}: DATA_UNAVAILABLE")
            continue
        min_b, max_b = min(r["bars"] for r in rows), max(r["bars"] for r in rows)
        f_dt = min(r["first_ts"] for r in rows)
        l_dt = max(r["last_ts"] for r in rows)
        days = max(r["span_days"] for r in rows)
        flag = "OK >=2y" if days >= 700 else f"SOURCE_CAP ({days:.0f}d)"
        print(f"  {mkt:11s} {tf:3s}: {len(rows)} syms | bars={min_b}..{max_b} | {f_dt} -> {l_dt} | {flag}")

    def _print_group(label: str, trs: List[Dict[str, Any]]) -> Dict[str, Any]:
        print(f"\n=== {label} (70% DEV / 30% TEST, 1000x Random Baseline) ===")
        all_s = _summarize_step2_bucket(trs)
        dev_t = [t for t in trs if t["split"] == "dev"]
        test_t = [t for t in trs if t["split"] == "test"]
        dev_s = _summarize_step2_bucket(dev_t)
        test_s = _summarize_step2_bucket(test_t)
        rnd_all = _run_random_baseline_1000(trs, n_runs=1000, seed=42)
        rnd_test = _run_random_baseline_1000(test_t, n_runs=1000, seed=42)
        print(
            f"  ALL   | N={all_s['trades']:4d} | WR={all_s['win_rate_pct']:5.1f}% | GrossR={all_s['gross_r_avg']:+.4f} | "
            f"CostR={all_s['cost_r_avg']:.4f} | NetR={all_s['net_r_avg']:+.4f} | PF={str(all_s['profit_factor']):4s} | "
            f"RandMed={rnd_all['rand_median_net_r_avg']:+.4f} p95={rnd_all['rand_p95_net_r_avg']:+.4f} Beat={rnd_all['beat_pct']}%"
        )
        print(
            f"  DEV   | N={dev_s['trades']:4d} | WR={dev_s['win_rate_pct']:5.1f}% | GrossR={dev_s['gross_r_avg']:+.4f} | "
            f"CostR={dev_s['cost_r_avg']:.4f} | NetR={dev_s['net_r_avg']:+.4f} | PF={str(dev_s['profit_factor']):4s}"
        )
        print(
            f"  TEST  | N={test_s['trades']:4d} | WR={test_s['win_rate_pct']:5.1f}% | GrossR={test_s['gross_r_avg']:+.4f} | "
            f"CostR={test_s['cost_r_avg']:.4f} | NetR={test_s['net_r_avg']:+.4f} | PF={str(test_s['profit_factor']):4s} | "
            f"RandMed={rnd_test['rand_median_net_r_avg']:+.4f} p95={rnd_test['rand_p95_net_r_avg']:+.4f} Beat={rnd_test['beat_pct']}%"
        )
        by_md: Dict[str, Any] = {}
        keys = sorted({(t["market"], t["timeframe"], t["direction"]) for t in trs})
        for m, tf, d in keys:
            sub = [t for t in trs if t["market"] == m and t["timeframe"] == tf and t["direction"] == d]
            sub_s = _summarize_step2_bucket(sub)
            by_md[f"{m}:{tf}:{d}"] = sub_s
            print(
                f"    {m:11s} {tf:3s} {d:5s} | N={sub_s['trades']:4d} | WR={sub_s['win_rate_pct']:5.1f}% | "
                f"GrossR={sub_s['gross_r_avg']:+.4f} | CostR={sub_s['cost_r_avg']:.4f} | NetR={sub_s['net_r_avg']:+.4f} | PF={str(sub_s['profit_factor']):4s}"
            )
        return {"all": all_s, "dev": dev_s, "test": test_s, "random_all": rnd_all, "random_test": rnd_test, "by_market_tf_dir": by_md}

    for k in ("OLD_CURRENT_TL", "NEW_CURRENT_TL", "NEW_HYBRID"):
        results[k] = _print_group(k, bucket_trades[k])

    print("\n=== SEPARATE REPORT: NSE CASH OVERNIGHT SHORT ('futures only') ===")
    for setup_name in ("NEW_CURRENT_TL", "NEW_HYBRID"):
        sub = [x for x in futures_only_all if x.get("setup") == setup_name]
        ss = _summarize_step2_bucket(sub)
        rnd = _run_random_baseline_1000(sub, n_runs=1000, seed=42)
        print(
            f"  {setup_name:15s} (futures only) | N={ss['trades']:4d} | WR={ss['win_rate_pct']:5.1f}% | "
            f"GrossR={ss['gross_r_avg']:+.4f} | CostR={ss['cost_r_avg']:.4f} | NetR={ss['net_r_avg']:+.4f} | "
            f"PF={str(ss['profit_factor']):4s} | Beat={rnd['beat_pct']}%"
        )

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "rules_new": new_rules,
        "rules_old": old_rules,
        "coverage": coverage,
        "results": results,
        "futures_only_nse_short": {
            "NEW_CURRENT_TL": _summarize_step2_bucket([x for x in futures_only_all if x.get("setup") == "NEW_CURRENT_TL"]),
            "NEW_HYBRID": _summarize_step2_bucket([x for x in futures_only_all if x.get("setup") == "NEW_HYBRID"]),
        },
        "paper_only": True,
    }
    if args.out:
        out_p = Path(args.out)
        try:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            print(f"\nSaved Step-2 report -> {out_p}")
        except OSError as exc:
            print(f"\nCould not write {out_p}: {exc}")
    return 0


def _build_closed_daily_sma_table(
    daily_bars: Dict[str, List[Any]],
    period: int = 200,
) -> Tuple[List[float], List[Optional[str]]]:
    """Build sorted `(daily_close_epoch_sec, trend)` using strictly completed daily candles."""
    ts_list = daily_bars.get("t") or []
    closes = daily_bars.get("c") or []
    close_epochs: List[float] = []
    trends: List[Optional[str]] = []
    running_sum = 0.0
    for i, (dt_val, cl) in enumerate(zip(ts_list, closes)):
        cl_f = float(cl)
        running_sum += cl_f
        if i >= period:
            running_sum -= float(closes[i - period])
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        close_epochs.append((dt_val + timedelta(seconds=86400)).timestamp())
        if i + 1 >= period:
            sma = running_sum / period
            if cl_f > sma:
                trends.append("LONG")
            elif cl_f < sma:
                trends.append("SHORT")
            else:
                trends.append("FLAT")
        else:
            trends.append(None)
    return close_epochs, trends


def _lookup_last_closed_daily_trend(
    bar_open_dt: datetime,
    timeframe: str,
    close_epochs: List[float],
    trends: List[Optional[str]],
) -> Optional[str]:
    """Return trend of the latest daily candle closed at or before `bar_open_dt + bar_dur`."""
    import bisect

    if not close_epochs:
        return None
    if bar_open_dt.tzinfo is None:
        bar_open_dt = bar_open_dt.replace(tzinfo=timezone.utc)
    bar_dur = _INTERVAL_SECONDS.get(str(timeframe or "1h").strip().lower(), 3600)
    bar_close_epoch = (bar_open_dt + timedelta(seconds=bar_dur)).timestamp()
    pos = bisect.bisect_right(close_epochs, bar_close_epoch) - 1
    if pos < 0:
        return None
    return trends[pos]


def _check_volume_reliability(
    volumes: List[float],
    market: str,
    *,
    max_zero_frac: float = 0.20,
) -> Tuple[bool, float, str]:
    """Verify whether OHLCV volume is real & reliable (skips FX/zero-volume feeds)."""
    if str(market or "").upper() == "FOREX":
        n = len(volumes)
        z_frac = (sum(1 for x in volumes if not x or float(x) <= 0.0) / n) if n else 1.0
        return False, round(z_frac, 4), "NO_CENTRALIZED_FX_VOLUME"
    n = len(volumes)
    if n < 30:
        return False, 1.0, "INSUFFICIENT_BARS"
    zero_cnt = sum(1 for x in volumes if not x or float(x) <= 0.0)
    z_frac = zero_cnt / n
    if z_frac > max_zero_frac:
        return False, round(z_frac, 4), f"ZERO_VOL_FRAC_{z_frac*100:.1f}%"
    pos_vals = [float(x) for x in volumes if x and float(x) > 0.0]
    if not pos_vals or statistics.median(pos_vals) <= 0.0:
        return False, round(z_frac, 4), "ZERO_MEDIAN_VOLUME"
    return True, round(z_frac, 4), "RELIABLE"


def _simulate_step3_series(
    bars: Dict[str, List[Any]],
    *,
    market: str,
    symbol: str,
    timeframe: str,
    idea: str,
    daily_bars: Optional[Dict[str, List[Any]]] = None,
    rules: Optional[Dict[str, Any]] = None,
    max_hold: int = 24,
    sma_period: int = 200,
    vol_lookback: int = 20,
    retest_max_wait: int = 8,
    retest_inv_atr: float = 0.5,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """
    Evaluate one Step-3 entry idea in isolation on `NEW_CURRENT_TL` rules (UNCHANGED
    SL/TP multipliers: 1.35x ATR SL, 2.0R TP1, 3.2R TP2, 0% scale-out, max_hold=24).
      idea in {"BASELINE", "IDEA_A_DAILY_SMA200", "IDEA_B_VOLUME", "IDEA_C_RETEST"}
    Returns `(eligible_trades, futures_only_trades, skip_reason)`.
    """
    active_rules = rules if rules is not None else get_rule_switches()
    if bool(active_rules.get("disable_15m_signals", True)) and timeframe == "15m":
        return [], [], "TIMEFRAME_15M_DISABLED"

    o, h, l, c, v = bars["o"], bars["h"], bars["l"], bars["c"], bars["v"]
    ts_list: List[datetime] = bars["t"]
    n = len(c)
    if n < 220:
        return [], [], "INSUFFICIENT_BARS_FOR_200D"

    # Idea B pre-check: skip unreliable volume markets explicitly
    if idea == "IDEA_B_VOLUME":
        vol_ok, z_frac, v_reason = _check_volume_reliability(v, market)
        if not vol_ok:
            return [], [], f"SKIPPED_UNRELIABLE_VOLUME:{v_reason}"

    # Idea A pre-build: strictly closed daily SMA200 lookup table
    d_epochs: List[float] = []
    d_trends: List[Optional[str]] = []
    if idea == "IDEA_A_DAILY_SMA200":
        src_daily = bars if timeframe == "1d" else daily_bars
        if not src_daily or len(src_daily.get("c") or []) < sma_period:
            return [], [], "INSUFFICIENT_DAILY_HISTORY_FOR_SMA200"
        d_epochs, d_trends = _build_closed_daily_sma_table(src_daily, period=sma_period)

    split_bar = int(n * 0.70)
    start_idx = 205
    bt_spec, bt_fee_bps_rt = _resolve_bt_spec(symbol, market)
    cost_bd = compute_roundtrip_cost_breakdown(
        {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY"}.get(symbol, symbol),
        market_hint="FUTURES" if market == "INDEX_FUTURES" else market,
    )
    rt_cost_frac = float(cost_bd["total_frac_rt"])
    max_cost_r = float(active_rules.get("max_cost_r", 0.2))
    min_fill_rr = float(active_rules.get("min_fill_rr", 1.5))
    no_nse_short = bool(active_rules.get("nse_cash_no_overnight_short", True))

    all_p_hi, all_p_lo = _precompute_pivots(h, l, 3, 3)
    eligible: List[Dict[str, Any]] = []
    futures_only: List[Dict[str, Any]] = []
    cooldown_until = 0

    for idx in range(start_idx, n - 2):
        if idx < cooldown_until:
            continue
        bo = _detect_breakout_fast(h, l, c, idx, all_p_hi, all_p_lo, 3)
        if not bo:
            continue
        direction = bo["direction"]
        s0 = max(0, idx - 220)
        c_slice, h_slice, l_slice = c[s0 : idx + 1], h[s0 : idx + 1], l[s0 : idx + 1]
        atr_bo = _atr14(h_slice, l_slice, c_slice)
        if atr_bo <= 0:
            continue

        # Idea A: require alignment with last CLOSED daily 200-SMA
        if idea == "IDEA_A_DAILY_SMA200":
            dt_trend = _lookup_last_closed_daily_trend(ts_list[idx], timeframe, d_epochs, d_trends)
            if dt_trend != direction:
                continue

        # Idea B: require breakout candle volume > trailing 20-bar mean
        if idea == "IDEA_B_VOLUME":
            if idx < vol_lookback:
                continue
            prev_vols = [float(x) for x in v[idx - vol_lookback : idx]]
            avg_vol = sum(prev_vols) / len(prev_vols) if prev_vols else 0.0
            if avg_vol <= 0 or float(v[idx]) <= avg_vol:
                continue

        # Entry index & price (Idea C waits causally for retest hold close inside same split)
        entry_idx = idx
        bo_split = "dev" if idx < split_bar else "test"
        if idea == "IDEA_C_RETEST":
            lvl = float(bo["line"])
            end_limit = (split_bar - 1) if bo_split == "dev" else (n - 2)
            max_k = min(end_limit, idx + retest_max_wait)
            found_k: Optional[int] = None
            for k in range(idx + 1, max_k + 1):
                if direction == "LONG":
                    if c[k] < lvl - atr_bo * retest_inv_atr:
                        break
                    if l[k] <= lvl and c[k] >= lvl:
                        found_k = k
                        break
                else:
                    if c[k] > lvl + atr_bo * retest_inv_atr:
                        break
                    if h[k] >= lvl and c[k] <= lvl:
                        found_k = k
                        break
            if found_k is None:
                continue
            entry_idx = found_k

        entry = float(c[entry_idx])
        if entry <= 0:
            continue

        # Exact unchanged baseline SL/TP multipliers
        risk = max(atr_bo * 1.35, entry * 0.0025)
        sl = (entry - risk) if direction == "LONG" else (entry + risk)
        tp1 = (entry + risk * 2.0) if direction == "LONG" else max(1e-6, entry - risk * 2.0)
        tp2 = (entry + risk * 3.2) if direction == "LONG" else max(1e-6, entry - risk * 3.2)

        # Step-1 Rule 1: cost_R <= 0.2
        if ((rt_cost_frac * entry) / risk) > max_cost_r + 1e-12:
            continue

        # Step-1 Rule 5: R:R at fill price >= 1.5
        sim_in = simulate_realistic_fill(direction, entry, spec=bt_spec, is_entry=True)
        entry_fill_px = float(sim_in["fill_price"]) or entry
        risk_f = (entry_fill_px - sl) if direction == "LONG" else (sl - entry_fill_px)
        rew_f = (tp1 - entry_fill_px) if direction == "LONG" else (entry_fill_px - tp1)
        if risk_f <= 0 or (rew_f / risk_f) + 1e-9 < min_fill_rr:
            continue

        tp1_dist = abs(tp1 - entry)
        tp2_dist = abs(tp2 - entry)
        actual = _simulate_trade_path(
            o, h, l, c,
            idx=entry_idx, direction=direction, entry=entry, sl=sl, tp1=tp1, tp2=tp2,
            max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
        )
        opp_dir = "SHORT" if direction == "LONG" else "LONG"
        opp_sl = (entry - risk) if opp_dir == "LONG" else (entry + risk)
        opp_tp1 = (entry + tp1_dist) if opp_dir == "LONG" else max(1e-6, entry - tp1_dist)
        opp_tp2 = (entry + tp2_dist) if opp_dir == "LONG" else max(1e-6, entry - tp2_dist)
        opp = _simulate_trade_path(
            o, h, l, c,
            idx=entry_idx, direction=opp_dir, entry=entry, sl=opp_sl, tp1=opp_tp1, tp2=opp_tp2,
            max_hold=max_hold, scale_pct=0, cost_pct=0.0, spec=bt_spec, fee_bps_rt=bt_fee_bps_rt,
        )

        rec = {
            "idx": entry_idx,
            "bo_idx": idx,
            "split": "dev" if entry_idx < split_bar else "test",
            "decision_ts": ts_list[entry_idx].isoformat(),
            "market": market,
            "symbol": symbol,
            "timeframe": timeframe,
            "direction": direction,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "gross_r": actual["gross_r"],
            "cost_r": actual["cost_r"],
            "net_r": actual["net_r"],
            "exit_reason": actual["exit_reason"],
            "rand_long_net_r": actual["net_r"] if direction == "LONG" else opp["net_r"],
            "rand_short_net_r": actual["net_r"] if direction == "SHORT" else opp["net_r"],
        }
        if no_nse_short and market == "NSE_EQUITY" and direction == "SHORT":
            rec["trade_eligibility"] = "futures only"
            futures_only.append(rec)
        else:
            rec["trade_eligibility"] = "cash_or_futures"
            eligible.append(rec)
        cooldown_until = actual["exit_idx"] + 2
    return eligible, futures_only, None


def _run_step3_report(args: argparse.Namespace) -> int:
    """Test Ideas A, B, C one at a time on DEV (70%) then once on TEST (30%) + 1,000x random."""
    rules = get_rule_switches()
    ideas = ("BASELINE", "IDEA_A_DAILY_SMA200", "IDEA_B_VOLUME", "IDEA_C_RETEST")
    datasets = [
        ("CRYPTO", "1h", DEFAULT_CRYPTO, lambda s: _fetch_binance(s, "1h", 17520)),
        ("CRYPTO", "1d", DEFAULT_CRYPTO, lambda s: _fetch_binance(s, "1d", 1000)),
        ("NSE_EQUITY", "1h", DEFAULT_NSE, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("NSE_EQUITY", "1d", DEFAULT_NSE, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
        ("FOREX", "1h", DEFAULT_FOREX, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("FOREX", "1d", DEFAULT_FOREX, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
        ("COMMODITY", "1h", DEFAULT_COMMODITY, lambda s: _fetch_yahoo_chart(s, "730d", "1h")),
        ("COMMODITY", "1d", DEFAULT_COMMODITY, lambda s: _fetch_yahoo_chart(s, "5y", "1d")),
    ]

    print("Fetching >=2y 1h and 1d bars for Step-3 isolated entry-idea evaluation...")
    series_cache: List[Tuple[str, str, str, Dict[str, List[Any]]]] = []
    daily_map: Dict[Tuple[str, str], Dict[str, List[Any]]] = {}
    for mkt, tf, syms, loader in datasets:
        for sym in syms:
            b = loader(sym)
            if not b:
                continue
            b, _ = _drop_forming_bars(b, tf)
            series_cache.append((mkt, tf, sym, b))
            if tf == "1d":
                daily_map[(mkt, sym)] = b

    print("\n=== VOLUME RELIABILITY AUDIT (for Idea B) ===")
    for mkt, tf, sym, b in series_cache:
        ok_v, zf, vr = _check_volume_reliability(b["v"], mkt)
        if not ok_v:
            print(f"  SKIP {mkt:10s} {tf:2s} {sym:12s} | zero_vol={zf*100:5.1f}% | {vr}")
    vol_ok_summary = {}
    for mkt in ("CRYPTO", "NSE_EQUITY", "FOREX", "COMMODITY"):
        for tf in ("1h", "1d"):
            rows = [b for m, t, _s, b in series_cache if m == mkt and t == tf]
            if not rows:
                continue
            oks = [_check_volume_reliability(r["v"], mkt) for r in rows]
            kept = sum(1 for x in oks if x[0])
            avg_z = sum(x[1] for x in oks) / len(oks) * 100.0
            vol_ok_summary[f"{mkt}:{tf}"] = f"{kept}/{len(oks)} kept (avg zero={avg_z:.1f}%)"
    for k, v_txt in sorted(vol_ok_summary.items()):
        print(f"  {k:15s}: {v_txt}")

    for idea in ideas:
        all_elig: List[Dict[str, Any]] = []
        all_fut: List[Dict[str, Any]] = []
        skipped: List[str] = []
        for mkt, tf, sym, b in series_cache:
            el, fu, skip_r = _simulate_step3_series(
                b, market=mkt, symbol=sym, timeframe=tf, idea=idea,
                daily_bars=daily_map.get((mkt, sym)), rules=rules,
            )
            if skip_r:
                skipped.append(f"{mkt}:{tf}:{sym}({skip_r})")
            all_elig.extend(el)
            all_fut.extend(fu)

        print(f"\n================ {idea} ================")
        if skipped:
            print(f"  Skipped ({len(skipped)}): {', '.join(skipped[:8])}{' ...' if len(skipped) > 8 else ''}")

        for scope_lbl, pred in (("ALL (1h+1d)", lambda x: True), ("1h ONLY", lambda x: x["timeframe"] == "1h"), ("1d ONLY", lambda x: x["timeframe"] == "1d")):
            sub = [t for t in all_elig if pred(t)]
            dev_t = [t for t in sub if t["split"] == "dev"]
            test_t = [t for t in sub if t["split"] == "test"]
            dev_s = _summarize_step2_bucket(dev_t)
            test_s = _summarize_step2_bucket(test_t)
            rnd_dev = _run_random_baseline_1000(dev_t, n_runs=1000, seed=42)
            rnd_test = _run_random_baseline_1000(test_t, n_runs=1000, seed=42)
            keep_ok = (
                test_s["trades"] >= 100
                and test_s["net_r_avg"] > 0.0
                and (rnd_test["beat_pct"] is not None and rnd_test["beat_pct"] > 95.0)
            )
            verdict = "KEEP" if keep_ok else "REJECT"
            print(f"  [{scope_lbl}] -> {verdict}")
            print(
                f"    DEV  | N={dev_s['trades']:4d} | WR={dev_s['win_rate_pct']:5.1f}% | GrossR={dev_s['gross_r_avg']:+.4f} | "
                f"CostR={dev_s['cost_r_avg']:.4f} | NetR={dev_s['net_r_avg']:+.4f} | PF={str(dev_s['profit_factor']):4s} | "
                f"RandMed={rnd_dev['rand_median_net_r_avg']:+.4f} p95={rnd_dev['rand_p95_net_r_avg']:+.4f} Beat={rnd_dev['beat_pct']}%"
            )
            print(
                f"    TEST | N={test_s['trades']:4d} | WR={test_s['win_rate_pct']:5.1f}% | GrossR={test_s['gross_r_avg']:+.4f} | "
                f"CostR={test_s['cost_r_avg']:.4f} | NetR={test_s['net_r_avg']:+.4f} | PF={str(test_s['profit_factor']):4s} | "
                f"RandMed={rnd_test['rand_median_net_r_avg']:+.4f} p95={rnd_test['rand_p95_net_r_avg']:+.4f} Beat={rnd_test['beat_pct']}%"
            )
            # Market/TF/Direction breakdown on TEST split
            keys = sorted({(t["market"], t["timeframe"], t["direction"]) for t in test_t})
            for m, tf, d in keys:
                sub_m = [t for t in test_t if t["market"] == m and t["timeframe"] == tf and t["direction"] == d]
                ms = _summarize_step2_bucket(sub_m)
                print(
                    f"      TEST {m:10s} {tf:2s} {d:5s} | N={ms['trades']:4d} | WR={ms['win_rate_pct']:5.1f}% | "
                    f"GrossR={ms['gross_r_avg']:+.4f} | CostR={ms['cost_r_avg']:.4f} | NetR={ms['net_r_avg']:+.4f} | PF={str(ms['profit_factor']):4s}"
                )

        if all_fut:
            fu_test = [t for t in all_fut if t["split"] == "test"]
            fs_all = _summarize_step2_bucket(all_fut)
            fs_test = _summarize_step2_bucket(fu_test)
            rnd_fu = _run_random_baseline_1000(fu_test, n_runs=1000, seed=42)
            print(
                f"  [FUTURES ONLY NSE SHORT] ALL N={fs_all['trades']} NetR={fs_all['net_r_avg']:+.4f} | "
                f"TEST N={fs_test['trades']} NetR={fs_test['net_r_avg']:+.4f} PF={fs_test['profit_factor']} Beat={rnd_fu['beat_pct']}%"
            )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="crypto,crypto15m,nse,forex,commodity,indices")
    ap.add_argument("--symbols", default="", help="Optional comma-separated crypto symbol override")
    ap.add_argument("--bars", type=int, default=1000)
    ap.add_argument("--ablate", action="store_true", default=False, help="Run independent single-variable SL/filter ablations")
    ap.add_argument("--step2-report", action="store_true", default=False, help="Run Step-2 >=2y 70/30 old-vs-new + 1000x random baseline report")
    ap.add_argument("--step3-report", action="store_true", default=False, help="Run Step-3 isolated entry ideas A/B/C on DEV then TEST + 1000x random")
    ap.add_argument("--out", default="reports/signal_edge_latest.json")
    ap.add_argument("--csv-out", default="")
    ap.add_argument("--drop-forming", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--realistic-fills", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--news-archive", default="")
    ap.add_argument("--include-legacy", action="store_true", default=False)
    ap.add_argument("--persist-db", action="store_true", default=True)
    ap.add_argument("--no-persist-db", action="store_true", default=False)
    args = ap.parse_args()

    if args.step3_report:
        return _run_step3_report(args)
    if args.step2_report:
        return _run_step2_report(args)

    markets = {m.strip().lower() for m in args.markets.split(",") if m.strip()}
    variants = (
        ABLATION_VARIANTS
        if args.ablate
        else (COMPARISON_VARIANTS + (LEGACY_VARIANTS if args.include_legacy else ()))
    )
    crypto_syms = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip()) or DEFAULT_CRYPTO_COMPARE

    historical_news: Optional[List[Dict[str, Any]]] = None
    historical_events: Optional[List[Dict[str, Any]]] = None
    if args.news_archive:
        arch_path = Path(args.news_archive)
        if arch_path.exists():
            raw_arch = json.loads(arch_path.read_text(encoding="utf-8"))
            historical_news = raw_arch.get("items") if isinstance(raw_arch, dict) else None
            historical_events = raw_arch.get("events") if isinstance(raw_arch, dict) else None

    has_news_archive = historical_news is not None or historical_events is not None
    report: Dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "bars": args.bars,
        "completed_candles_only": bool(args.drop_forming),
        "realistic_fills": bool(args.realistic_fills),
        "same_candle_resolution": "SL_FIRST",
        "variants": list(variants),
        "news_coverage_pct": 0.0,
        "news_note": (
            f"Historical news archive loaded from {args.news_archive}."
            if has_news_archive
            else "No historical archived news dataset bundled; HYBRID_FULL tagged DATA_UNAVAILABLE / INSUFFICIENT_VALIDATION (0% coverage, zero fabricated news)."
        ),
        "markets": {},
        "overall": {},
        "paper_only": True,
    }

    configs = [
        ("crypto", "crypto_1h", "1h", crypto_syms, "CRYPTO", 0.20, lambda s: _fetch_binance(s, "1h", args.bars)),
        ("crypto15m", "crypto_15m", "15m", crypto_syms, "CRYPTO", 0.20, lambda s: _fetch_binance(s, "15m", args.bars)),
        ("nse", "nse_1d", "1d", DEFAULT_NSE, "NSE_EQUITY", 0.39, lambda s: _fetch_yahoo_chart(s, "2y", "1d")),
        ("forex", "forex_1h", "1h", DEFAULT_FOREX, "FOREX", 0.03, lambda s: _fetch_yahoo_chart(s, "60d", "1h", min(1200, args.bars))),
        ("commodity", "commodity_1h", "1h", DEFAULT_COMMODITY, "COMMODITY", 0.08, lambda s: _fetch_yahoo_chart(s, "60d", "1h", min(1200, args.bars))),
        ("indices", "indices_1d", "1d", DEFAULT_INDICES, "INDEX_FUTURES", 0.12, lambda s: _fetch_yahoo_chart(s, "2y", "1d")),
    ]

    pooled_by_var: Dict[str, List[Dict[str, Any]]] = {k: [] for k in variants}
    news_applied_total = 0
    news_eligible_total = 0

    for key, label, tf, symbols, mkt_tag, cost_rt, loader in configs:
        if key not in markets:
            continue
        by_var: Dict[str, List[Dict[str, Any]]] = {k: [] for k in variants}
        loaded = []
        bar_counts: Dict[str, int] = {}
        forming_dropped: Dict[str, int] = {}
        for sym in symbols:
            bars = loader(sym)
            if not bars:
                continue
            dropped_n = 0
            if args.drop_forming:
                bars, dropped_n = _drop_forming_bars(bars, tf)
            if len(bars["c"]) <= 60:
                continue
            loaded.append(sym)
            bar_counts[sym] = len(bars["c"])
            forming_dropped[sym] = dropped_n
            for var in variants:
                tr = _simulate_variant(
                    bars, var, cost_pct=cost_rt, market=mkt_tag, symbol=sym, timeframe=tf,
                    historical_news=historical_news, historical_events=historical_events,
                    use_realistic_fills=bool(args.realistic_fills),
                )
                by_var[var].extend(tr)
                pooled_by_var[var].extend(tr)
        if not loaded:
            print(f"Skipping {label}: no symbols returned >= 60 real bars.")
            continue
        res_map = {}
        for var in variants:
            s = _summarize(by_var[var], n_trials=len(variants))
            s["scale_out_tp1_pct"] = 0 if var in ("RAW_TL", "CURRENT_TL", "V2_FILTERED", "V2_OB_CONF", "V3_NO_EARLY_CUT") else 50
            if var in ("HYBRID_FULL", "V3_DYNAMIC_SLTP_WITH_NEWS"):
                n_app = sum(1 for t in by_var[var] if t.get("news_applied"))
                news_applied_total += n_app
                news_eligible_total += len(by_var[var])
                if not has_news_archive:
                    s["news_status"] = "DATA_UNAVAILABLE"
                    s["validation_tag"] = "INSUFFICIENT_VALIDATION"
                else:
                    s["news_status"] = "ARCHIVE_POINT_IN_TIME"
            s["splits"] = _chronological_splits(by_var[var])
            res_map[var] = s
        report["markets"][label] = {
            "symbols": loaded,
            "timeframe": tf,
            "bar_counts": bar_counts,
            "forming_dropped": forming_dropped,
            "cost_pct_rt": cost_rt,
            "execution_model": "CONTRACT_SPEC_FILL_PLUS_FEES" if args.realistic_fills else "FLAT_COST_PCT",
            "results": res_map,
        }

    if has_news_archive and news_eligible_total > 0:
        report["news_coverage_pct"] = round(news_applied_total / news_eligible_total * 100.0, 1)

    for var in variants:
        s = _summarize(pooled_by_var[var], n_trials=len(variants))
        s["scale_out_tp1_pct"] = 0 if var in ("RAW_TL", "CURRENT_TL", "V2_FILTERED", "V2_OB_CONF", "V3_NO_EARLY_CUT") else 50
        if var in ("HYBRID_FULL", "V3_DYNAMIC_SLTP_WITH_NEWS") and not has_news_archive:
            s["news_status"] = "DATA_UNAVAILABLE"
            s["validation_tag"] = "INSUFFICIENT_VALIDATION"
        s["splits"] = _chronological_splits(pooled_by_var[var])
        report["overall"][var] = s

    if args.csv_out:
        all_trades = [t for var in variants for t in pooled_by_var[var]]
        all_trades.sort(key=lambda x: (x.get("decision_ts", ""), x.get("symbol", ""), x.get("scanner", "")))
        csv_path = Path(args.csv_out)
        try:
            n_rows = _write_signals_csv(all_trades, csv_path)
            print(f"Saved CSV -> {csv_path} ({n_rows} rows)")
        except OSError as exc:
            print(f"Could not write CSV {csv_path}: {exc}")

    if args.out:
        out_path = Path(args.out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(f"Saved -> {out_path}")
        except OSError as exc:
            print(f"Could not write {out_path}: {exc} (trying runtime_state DB fallback)")
    if args.persist_db and not args.no_persist_db:
        try:
            from db.connection import init_db
            from db.runtime_state import set_runtime_state

            init_db()
            ok_db = set_runtime_state("backtest_results:v1", report)
            print(f"Persisted runtime_state['backtest_results:v1'] -> {ok_db}")
        except Exception as exc:
            print(f"Could not persist runtime_state: {exc}")

    _print_table("OVERALL POOLED COMPARISON (all loaded markets/timeframes)", report["overall"])
    for mkt, block in report["markets"].items():
        _print_table(f"{mkt} (symbols={','.join(block['symbols'])}, cost_rt={block['cost_pct_rt']}%)", block["results"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
