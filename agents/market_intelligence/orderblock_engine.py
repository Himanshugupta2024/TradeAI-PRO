"""
Completed 5-Minute SMC Order Block & Liquidity Detection Engine.

Design contracts:
  - Uses strictly COMPLETED 5-minute candles (drops the still-forming last bar
    when `drop_incomplete=True`).
  - Structural confirmation required: an Order Block (OB) is the last opposite-
    colored candle before a displacement impulse (`body >= mult * median_body`)
    that closes beyond the prior swing high/low — NOT every opposite candle.
  - Zero lookahead: every zone records its exact `start_ts`..`end_ts` segment.
  - Reuses existing `support_resistance.calculate_support_resistance` and
    `intraday_engine.indicators` (`compute_session_vwap_bands`, `compute_atr`).
  - Never fabricates levels: returns `status="NO_SETUP"` when unconfirmed.
"""
from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from agents.feature_engine.support_resistance import calculate_support_resistance
from agents.intraday_engine.indicators import compute_atr, compute_session_vwap_bands
from config import settings

logger = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")
_TF_SECONDS: Dict[str, float] = {
    "1m": 60.0,
    "3m": 180.0,
    "5m": 300.0,
    "15m": 900.0,
    "30m": 1800.0,
    "1h": 3600.0,
    "2h": 7200.0,
    "4h": 14400.0,
    "1d": 86400.0,
}


def _tf_to_seconds(timeframe: str) -> float:
    return _TF_SECONDS.get(str(timeframe or "5m").strip().lower(), 300.0)


@dataclass
class OrderBlockZone:
    direction: str  # "BULLISH" | "BEARISH"
    ob_low: float
    ob_high: float
    z_level: float  # equilibrium / entry reference inside zone
    invalidation: float  # S1 for BULLISH, R1 for BEARISH
    formed_idx: int
    start_ts: str
    end_ts: str
    mitigated: bool
    is_active: bool
    impulse_mult: float
    structure_event: str = "BOS"  # "BOS" | "CHoCH"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _round_px(val: float) -> float:
    """Dynamic price precision so low-priced FX/commodity/meme levels never collapse."""
    f = float(val)
    n = abs(f)
    if n == 0:
        return 0.0
    dec = 8 if n < 0.001 else (5 if n < 0.1 else (4 if n < 10 else 2))
    return round(f, dec)


def _norm_ts_iso(val: Any) -> str:
    try:
        ts = pd.Timestamp(val)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return ts.tz_convert("UTC").isoformat()
    except Exception:
        return str(val or "")


def _prepare_completed_5m_df(
    df_5m: pd.DataFrame,
    *,
    drop_incomplete: bool = True,
    now_utc: Optional[datetime] = None,
    timeframe: str = "5m",
) -> pd.DataFrame:
    """Normalize columns, sort ascending, and optionally drop an in-progress bar."""
    if df_5m is None or df_5m.empty:
        return pd.DataFrame()

    tf_clean = str(timeframe or "5m").strip().lower()
    bar_sec = _tf_to_seconds(tf_clean)
    df = df_5m.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    for col in ("open", "high", "low", "close"):
        if col not in df.columns:
            return pd.DataFrame()
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "volume" not in df.columns:
        df["volume"] = 0.0
    else:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)

    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce", utc=True)
        df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
        df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    else:
        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        df["timestamp"] = pd.date_range("2026-01-01", periods=len(df), freq=f"{int(bar_sec)}s", tz="UTC")

    if drop_incomplete and len(df) >= 2:
        ref = now_utc or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        last_ts = df["timestamp"].iloc[-1].to_pydatetime()
        bar_age_sec = (ref - last_ts).total_seconds()
        # A candle is still forming if fewer than `bar_sec` elapsed since bar open
        if 0 <= bar_age_sec < bar_sec:
            df = df.iloc[:-1].reset_index(drop=True)

    return df


def _cluster_equal_levels(
    prices: List[float],
    tol_pct: float,
    kind: str,
) -> List[Dict[str, Any]]:
    """Cluster near-equal swing highs/lows into Liquidity pool lines."""
    if not prices:
        return []
    ordered = sorted(float(p) for p in prices if p > 0 and math.isfinite(p))
    clusters: List[List[float]] = []
    for p in ordered:
        if not clusters or abs(p - clusters[-1][-1]) / max(1e-9, clusters[-1][-1]) > tol_pct:
            clusters.append([p])
        else:
            clusters[-1].append(p)

    pools: List[Dict[str, Any]] = []
    for grp in clusters:
        if len(grp) >= 2:
            lvl = _round_px(sum(grp) / len(grp))
            pools.append({"level": lvl, "touches": len(grp), "kind": kind})
    pools.sort(key=lambda x: x["touches"], reverse=True)
    return pools


def _detect_fair_value_gaps(
    df: pd.DataFrame,
    *,
    atr_val: float,
    max_zones: int = 20,
) -> List[Dict[str, Any]]:
    """
    Detect completed 3-candle Fair Value Gaps (FVG) without lookahead.
      - Bullish FVG: low[i] > high[i-2]
      - Bearish FVG: high[i] < low[i-2]
    Tracks subsequent mitigation (`filled`) strictly on bars k > i.
    """
    n = len(df)
    if n < 3:
        return []
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    timestamps = df["timestamp"].tolist()

    zones: List[Dict[str, Any]] = []
    for i in range(2, n):
        min_gap = max(float(atr_val) * 0.15, float(closes[i]) * 0.0005)
        direction: Optional[str] = None
        fvg_low = 0.0
        fvg_high = 0.0
        if lows[i] > highs[i - 2] and (lows[i] - highs[i - 2]) >= min_gap:
            direction = "BULLISH"
            fvg_low = _round_px(highs[i - 2])
            fvg_high = _round_px(lows[i])
        elif highs[i] < lows[i - 2] and (lows[i - 2] - highs[i]) >= min_gap:
            direction = "BEARISH"
            fvg_low = _round_px(highs[i])
            fvg_high = _round_px(lows[i - 2])
        if direction is None or fvg_high <= fvg_low:
            continue

        filled = False
        end_idx = n - 1
        for k in range(i + 1, n):
            if direction == "BULLISH" and lows[k] <= fvg_low:
                filled = True
                end_idx = k
                break
            if direction == "BEARISH" and highs[k] >= fvg_high:
                filled = True
                end_idx = k
                break

        mid = _round_px((fvg_low + fvg_high) / 2.0)
        size_pct = round(((fvg_high - fvg_low) / max(1e-9, mid)) * 100.0, 3)
        zones.append({
            "direction": direction,
            "fvg_low": fvg_low,
            "fvg_high": fvg_high,
            "mid_level": mid,
            "size_pct": size_pct,
            "formed_idx": i,
            "start_ts": _norm_ts_iso(timestamps[i - 2]),
            "end_ts": _norm_ts_iso(timestamps[end_idx]),
            "filled": filled,
        })

    return zones[-max_zones:]


def _compute_volume_profile(
    df: pd.DataFrame,
    *,
    num_bins: int = 24,
    value_area_frac: float = 0.70,
) -> Optional[Dict[str, Any]]:
    """
    Lightweight session Volume Profile (POC, VAH, VAL) allocated across
    each completed candle's [low, high] range. Returns None if volume is zero.
    """
    if df is None or df.empty:
        return None
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    vols = df["volume"].to_numpy(dtype=float)

    total_vol = float(np.sum(np.where(vols > 0, vols, 0.0)))
    sess_low = float(np.min(lows))
    sess_high = float(np.max(highs))
    if total_vol <= 0 or not math.isfinite(sess_low) or not math.isfinite(sess_high) or sess_high <= sess_low:
        return None

    bins = max(8, min(60, int(num_bins)))
    step = (sess_high - sess_low) / bins
    hist = np.zeros(bins, dtype=float)

    for lo, hi, cl, vol in zip(lows, highs, closes, vols):
        if vol <= 0:
            continue
        if hi <= lo:
            idx = min(bins - 1, max(0, int((cl - sess_low) / step)))
            hist[idx] += vol
            continue
        b0 = min(bins - 1, max(0, int((lo - sess_low) / step)))
        b1 = min(bins - 1, max(0, int((hi - sess_low) / step)))
        span = b1 - b0 + 1
        hist[b0 : b1 + 1] += vol / span

    poc_idx = int(np.argmax(hist))
    poc = round(sess_low + (poc_idx + 0.5) * step, 2)

    # Expand 70% value area outward from POC choosing higher-volume neighbor
    target_vol = total_vol * float(value_area_frac)
    cum = float(hist[poc_idx])
    left = poc_idx
    right = poc_idx
    while cum < target_vol and (left > 0 or right < bins - 1):
        lv = hist[left - 1] if left > 0 else -1.0
        rv = hist[right + 1] if right < bins - 1 else -1.0
        if rv >= lv and right < bins - 1:
            right += 1
            cum += float(hist[right])
        elif left > 0:
            left -= 1
            cum += float(hist[left])
        else:
            break

    return {
        "poc": poc,
        "vah": round(sess_low + (right + 1) * step, 2),
        "val": round(sess_low + left * step, 2),
        "total_volume": round(total_vol, 1),
        "value_area_pct": round(float(value_area_frac) * 100.0, 1),
        "bins": bins,
    }


def _detect_session_order_blocks(
    df: pd.DataFrame,
    *,
    swing_lookback: int = 4,
    min_disp_mult: float = 1.5,
    atr_val: float = 0.0,
) -> tuple[List[OrderBlockZone], List[Dict[str, Any]], Optional[str]]:
    """
    Identify structurally confirmed bullish & bearish Order Blocks without lookahead.
    Also classifies each structural break as BOS (continuation) or CHoCH (reversal).

    Confirmation criteria at bar `i`:
      - Impulse candle `i` body >= `min_disp_mult * trailing_median_body` (20 bars)
      - Bullish break: bar `i` closes above max(high[i-swing_lookback:i])
      - Bearish break: bar `i` closes below min(low[i-swing_lookback:i])
    """
    n = len(df)
    if n < max(12, swing_lookback + 4):
        return [], [], None

    opens = df["open"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    timestamps = df["timestamp"].tolist()
    bodies = np.abs(closes - opens)

    zones: List[OrderBlockZone] = []
    structure_events: List[Dict[str, Any]] = []
    current_structure: Optional[str] = None
    last_zone_bar = -4

    for i in range(max(swing_lookback + 1, 5), n):
        start_med = max(0, i - 20)
        med_body = float(np.median(bodies[start_med:i]))
        if med_body <= 0:
            continue
        disp_mult = bodies[i] / med_body
        if disp_mult < min_disp_mult:
            continue

        prior_high = float(np.max(highs[i - swing_lookback : i]))
        prior_low = float(np.min(lows[i - swing_lookback : i]))

        is_bull_break = closes[i] > prior_high and closes[i] > opens[i]
        is_bear_break = closes[i] < prior_low and closes[i] < opens[i]
        if not (is_bull_break or is_bear_break):
            continue
        if i - last_zone_bar < 2:
            continue

        direction = "BULLISH" if is_bull_break else "BEARISH"
        event_type = "CHoCH" if (current_structure is not None and current_structure != direction) else "BOS"
        current_structure = direction
        structure_events.append({
            "type": event_type,
            "direction": direction,
            "bar_idx": i,
            "ts": _norm_ts_iso(timestamps[i]),
            "price": round(float(closes[i]), 2),
        })

        ob_idx = -1
        for j in range(i - 1, max(-1, i - 4), -1):
            if direction == "BULLISH" and closes[j] < opens[j]:
                ob_idx = j
                break
            if direction == "BEARISH" and closes[j] > opens[j]:
                ob_idx = j
                break
        if ob_idx < 0:
            continue

        ob_low = _round_px(lows[ob_idx])
        ob_high = _round_px(highs[ob_idx])
        if ob_high <= ob_low:
            continue
        z_level = _round_px((ob_low + ob_high) / 2.0)
        invalidation = _round_px(ob_low * 0.999) if direction == "BULLISH" else _round_px(ob_high * 1.001)
        if direction == "BULLISH" and invalidation >= z_level:
            invalidation = _round_px(ob_low - max(float(atr_val) * 0.15, abs(ob_low) * 0.001))
        elif direction == "BEARISH" and invalidation <= z_level:
            invalidation = _round_px(ob_high + max(float(atr_val) * 0.15, abs(ob_high) * 0.001))

        # Evaluate mitigation strictly on subsequent completed bars (> i) using
        # wick-based breach so OB invalidation matches real stop-loss execution.
        mitigated = False
        end_idx = n - 1
        for k in range(i + 1, n):
            if direction == "BULLISH" and lows[k] <= invalidation:
                mitigated = True
                end_idx = k
                break
            if direction == "BEARISH" and highs[k] >= invalidation:
                mitigated = True
                end_idx = k
                break

        zones.append(
            OrderBlockZone(
                direction=direction,
                ob_low=ob_low,
                ob_high=ob_high,
                z_level=z_level,
                invalidation=invalidation,
                formed_idx=ob_idx,
                start_ts=_norm_ts_iso(timestamps[ob_idx]),
                end_ts=_norm_ts_iso(timestamps[end_idx]),
                mitigated=mitigated,
                is_active=False,
                impulse_mult=round(float(disp_mult), 2),
                structure_event=event_type,
            )
        )
        last_zone_bar = i

    return zones, structure_events[-20:], current_structure


def analyze_orderblock_setup(
    symbol: str,
    df_5m: pd.DataFrame,
    *,
    preferred_direction: Optional[str] = None,
    drop_incomplete: bool = True,
    now_utc: Optional[datetime] = None,
    max_chart_bars: int = 80,
    timeframe: str = "5m",
    news_context: Optional[Dict[str, Any]] = None,
    event_risk: Optional[str] = None,
    max_signal_age_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Analyze completed bars for SMC Order Block zones, Liquidity levels,
    VWAP, S/R targets, R:R, historical session replay zones, and up to 3
    secondary levels behind the active setup.
    """
    sym = str(symbol or "").strip().upper().replace(".NS", "")
    tf_clean = str(timeframe or "5m").strip().lower()
    min_disp = float(getattr(settings, "ORDERBLOCK_OB_MIN_DISPLACEMENT_MULT", 1.5))
    eq_tol = float(getattr(settings, "ORDERBLOCK_EQUAL_LEVEL_TOL_PCT", 0.0015))

    df = _prepare_completed_5m_df(
        df_5m,
        drop_incomplete=drop_incomplete,
        now_utc=now_utc,
        timeframe=tf_clean,
    )
    if df.empty or len(df) < 12:
        return {
            "symbol": sym,
            "timeframe": tf_clean,
            "status": "NO_SETUP",
            "reason": f"INSUFFICIENT_COMPLETED_{tf_clean.upper()}_BARS",
            "active_setup": None,
            "session_zones": [],
            "fvg_zones": [],
            "structure_events": [],
            "market_structure": None,
            "last_structure_event": None,
            "dealing_range": None,
            "volume_profile": None,
            "liquidity_levels": [],
            "secondary_levels": [],
            "candles": [],
            "vwap": None,
            "atr": None,
        }

    # Split today's session vs previous session for PDH/PDL and session replay
    ist_dates = df["timestamp"].dt.tz_convert(_IST).dt.date
    last_date = ist_dates.iloc[-1]
    today_df = df[ist_dates == last_date].reset_index(drop=True)
    prior_dates = sorted({d for d in ist_dates if d < last_date})
    prev_df = df[ist_dates == prior_dates[-1]].reset_index(drop=True) if prior_dates else pd.DataFrame()
    work_df = today_df if len(today_df) >= 12 else df.tail(max_chart_bars).reset_index(drop=True)

    # Reuse existing indicators & S/R engine
    vwap_info = compute_session_vwap_bands(work_df)
    vwap_val = _round_px(vwap_info["vwap"]) if vwap_info and vwap_info.get("vwap") else None
    atr_val = compute_atr(work_df, period=14)
    atr_clean = _round_px(atr_val) if atr_val and atr_val > 0 else _round_px(float(work_df["close"].iloc[-1]) * 0.004)

    sr_support = None
    sr_resist = None
    try:
        sr_df = calculate_support_resistance(df.tail(120), pivot_window=4, lookback=80)
        if not sr_df.empty:
            s_last = sr_df["support"].dropna()
            r_last = sr_df["resistance"].dropna()
            if not s_last.empty:
                sr_support = _round_px(s_last.iloc[-1])
            if not r_last.empty:
                sr_resist = _round_px(r_last.iloc[-1])
    except Exception as exc:
        logger.debug("[OrderBlockEngine] S/R helper skipped for %s: %s", sym, exc)

    # Detect session Order Blocks + BOS/CHoCH structure + FVG + Volume Profile
    zones, structure_events, market_structure = _detect_session_order_blocks(
        work_df, swing_lookback=4, min_disp_mult=min_disp, atr_val=atr_clean
    )
    fvg_zones = _detect_fair_value_gaps(work_df, atr_val=atr_clean)
    volume_profile = _compute_volume_profile(work_df)

    # Detect Liquidity pools (equal highs/lows + session high/low + PDH/PDL)
    highs = work_df["high"].to_numpy(dtype=float)
    lows = work_df["low"].to_numpy(dtype=float)
    swing_highs: List[float] = []
    swing_lows: List[float] = []
    for i in range(2, len(work_df) - 2):
        if highs[i] >= highs[i - 1] and highs[i] >= highs[i + 1] and highs[i] >= highs[i - 2] and highs[i] >= highs[i + 2]:
            swing_highs.append(float(highs[i]))
        if lows[i] <= lows[i - 1] and lows[i] <= lows[i + 1] and lows[i] <= lows[i - 2] and lows[i] <= lows[i + 2]:
            swing_lows.append(float(lows[i]))

    eq_highs = _cluster_equal_levels(swing_highs, eq_tol, "EQUAL_HIGH_LIQ")
    eq_lows = _cluster_equal_levels(swing_lows, eq_tol, "EQUAL_LOW_LIQ")
    sess_high = round(float(np.max(highs)), 2)
    sess_low = round(float(np.min(lows)), 2)

    liquidity_levels: List[Dict[str, Any]] = []
    liquidity_levels.extend(eq_highs[:2])
    liquidity_levels.extend(eq_lows[:2])
    liquidity_levels.append({"level": sess_high, "touches": 1, "kind": "SESSION_HIGH"})
    liquidity_levels.append({"level": sess_low, "touches": 1, "kind": "SESSION_LOW"})
    if not prev_df.empty:
        pdh = round(float(prev_df["high"].max()), 2)
        pdl = round(float(prev_df["low"].min()), 2)
        liquidity_levels.append({"level": pdh, "touches": 1, "kind": "PDH"})
        liquidity_levels.append({"level": pdl, "touches": 1, "kind": "PDL"})

    ltp = _round_px(work_df["close"].iloc[-1])
    pref = (preferred_direction or "").strip().upper()
    unmitigated = [z for z in zones if not z.mitigated]
    if pref in ("BULLISH", "BEARISH"):
        pref_matches = [z for z in unmitigated if z.direction == pref]
        active_zone = pref_matches[-1] if pref_matches else None
    else:
        active_zone = unmitigated[-1] if unmitigated else None

    if active_zone is not None:
        active_zone.is_active = True

    active_setup: Optional[Dict[str, Any]] = None
    secondary_levels: List[Dict[str, Any]] = []
    setup_invalid_reason: Optional[str] = None

    if active_zone is not None:
        from agents.execution.direction_guard import normalize_direction, validate_trade_plan
        from agents.execution.dynamic_sl_tp import (
            build_dynamic_sl_tp_plan,
            default_max_signal_age_sec,
        )

        eff_max_age_sec: Optional[float] = None
        if max_signal_age_sec is not None and float(max_signal_age_sec) > 0:
            eff_max_age_sec = float(max_signal_age_sec)
        elif now_utc is not None:
            eff_max_age_sec = default_max_signal_age_sec(tf_clean)

        entry_z = active_zone.z_level
        latest_bar_ts = _norm_ts_iso(work_df["timestamp"].iloc[-1])
        sym_u = sym.upper()
        if sym_u.endswith("USDT") or "/USDT" in sym_u:
            ob_market = "CRYPTO"
        elif any(k in sym_u for k in ("NIFTY", "BANKNIFTY", "FINNIFTY")):
            ob_market = "INDEX_FUTURES"
        elif "/" in sym_u and any(fx in sym_u for fx in ("EUR", "GBP", "JPY", "AUD", "CAD", "CHF")):
            ob_market = "FOREX"
        else:
            ob_market = "NSE_EQUITY"

        # Filter out broken liquidity/S/R already swept past by displacement (between OB entry and current LTP).
        if active_zone.direction == "BULLISH":
            eff_res = [
                float(x) for x in ([sr_resist] if sr_resist is not None else []) + [lv["level"] for lv in liquidity_levels]
                if float(x) > max(entry_z, ltp)
            ]
            eff_sup = [float(sr_support)] if sr_support is not None else []
        else:
            eff_res = [float(sr_resist)] if sr_resist is not None else []
            eff_sup = [
                float(x) for x in ([sr_support] if sr_support is not None else []) + [lv["level"] for lv in liquidity_levels]
                if 0 < float(x) < min(entry_z, ltp)
            ]

        dyn_plan = build_dynamic_sl_tp_plan(
            market=ob_market,
            symbol=sym,
            direction=active_zone.direction,
            entry=entry_z,
            highs=[float(x) for x in work_df["high"].tolist()],
            lows=[float(x) for x in work_df["low"].tolist()],
            closes=[float(x) for x in work_df["close"].tolist()],
            volumes=[float(x) for x in work_df["volume"].tolist()],
            atr_override=atr_clean,
            ob_low=active_zone.ob_low,
            ob_high=active_zone.ob_high,
            sr_supports=eff_sup,
            sr_resistances=eff_res,
            liquidity_levels=(),
            vwap=vwap_val,
            htf_trend=pref if pref in ("BULLISH", "BEARISH") else None,
            mode="HYBRID",
            timeframe=tf_clean,
            current_price=ltp,
            last_candle_ts=latest_bar_ts,
            max_age_sec=eff_max_age_sec,
            now_utc=now_utc,
            event_risk=event_risk,
            news_context=news_context,
        )
        inv = dyn_plan.get("sl")
        geom_check = validate_trade_plan(
            dyn_plan.get("direction"),
            entry_z,
            inv,
            dyn_plan.get("tp1"),
            dyn_plan.get("tp2"),
            dyn_plan.get("tp3"),
            signal_direction=active_zone.direction,
            current_price=ltp,
            last_candle_ts=latest_bar_ts,
            max_age_sec=eff_max_age_sec,
            now_utc=now_utc,
            symbol=sym,
            timeframe=tf_clean,
        )
        if not geom_check["valid"] or normalize_direction(active_zone.direction) != dyn_plan.get("direction"):
            setup_invalid_reason = geom_check["status"]
        else:
            if active_zone.direction == "BULLISH":
                targets = {
                    "r1": dyn_plan["tp1"],
                    "r2": dyn_plan["tp2"],
                    "r3": dyn_plan["tp3"],
                    "s1": inv,
                }
                primary_target = dyn_plan["tp1"]
                rr = dyn_plan["rr1"]
                invalidation_label = "S1"
                behind_candidates = [
                    {"level": z.z_level, "range": [z.ob_low, z.ob_high], "kind": f"OB_{z.direction}"}
                    for z in reversed(unmitigated)
                    if z is not active_zone and z.ob_high < active_zone.ob_low
                ]
                if sr_support and sr_support < inv:
                    behind_candidates.append({"level": sr_support, "range": None, "kind": "SUPPORT_SR"})
                for lp in eq_lows:
                    if lp["level"] < inv:
                        behind_candidates.append({"level": lp["level"], "range": None, "kind": "LIQUIDITY_POOL"})
            else:
                targets = {
                    "s1": dyn_plan["tp1"],
                    "s2": dyn_plan["tp2"],
                    "s3": dyn_plan["tp3"],
                    "r1": inv,
                }
                primary_target = dyn_plan["tp1"]
                rr = dyn_plan["rr1"]
                invalidation_label = "R1"
                behind_candidates = [
                    {"level": z.z_level, "range": [z.ob_low, z.ob_high], "kind": f"OB_{z.direction}"}
                    for z in reversed(unmitigated)
                    if z is not active_zone and z.ob_low > active_zone.ob_high
                ]
                if sr_resist and sr_resist > inv:
                    behind_candidates.append({"level": sr_resist, "range": None, "kind": "RESISTANCE_SR"})
                for lp in eq_highs:
                    if lp["level"] > inv:
                        behind_candidates.append({"level": lp["level"], "range": None, "kind": "LIQUIDITY_POOL"})

            # Deduplicate and cap secondary levels behind the active setup at 3
            seen_lvls: set[float] = set()
            for item in behind_candidates:
                lvl = _round_px(item["level"])
                if lvl not in seen_lvls:
                    seen_lvls.add(lvl)
                    secondary_levels.append(item)
                if len(secondary_levels) >= 3:
                    break

            ob_height_atr = round((active_zone.ob_high - active_zone.ob_low) / max(atr_clean, 1e-9), 2) if atr_clean > 0 else None
            active_setup = {
                "signal_id": dyn_plan["signal_id"],
                "timeframe": tf_clean,
                "direction": active_zone.direction,
                "trade_direction": dyn_plan["direction"],
                "signal_decision": dyn_plan["signal_decision"],
                "ob_low": active_zone.ob_low,
                "ob_high": active_zone.ob_high,
                "ob_height_atr": ob_height_atr,
                "z_level": entry_z,
                "invalidation": inv,
                "invalidation_label": invalidation_label,
                "targets": targets,
                "primary_target": primary_target,
                "risk_reward": rr,
                "impulse_mult": active_zone.impulse_mult,
                "structure_event": active_zone.structure_event,
                "formed_at": active_zone.start_ts,
                "dynamic_plan": dyn_plan,
            }

    # Prepare compact candle slice for HTML5 Canvas chart
    chart_slice = work_df.tail(max_chart_bars)
    candles = [
        {
            "t": _norm_ts_iso(row.timestamp),
            "o": _round_px(row.open),
            "h": _round_px(row.high),
            "l": _round_px(row.low),
            "c": _round_px(row.close),
            "v": round(float(row.volume), 1),
        }
        for row in chart_slice.itertuples(index=False)
    ]

    eq_mid = _round_px((sess_high + sess_low) / 2.0)
    dealing_range = {
        "range_high": sess_high,
        "range_low": sess_low,
        "equilibrium": eq_mid,
        "premium_zone": [eq_mid, sess_high],
        "discount_zone": [sess_low, eq_mid],
        "price_location": "PREMIUM" if ltp > eq_mid else ("DISCOUNT" if ltp < eq_mid else "EQUILIBRIUM"),
    }

    res_payload: Dict[str, Any] = {
        "symbol": sym,
        "timeframe": tf_clean,
        "status": "CONFIRMED" if active_setup is not None else "NO_SETUP",
        "ltp": ltp,
        "vwap": vwap_val,
        "atr": atr_clean,
        "session_date": last_date.isoformat(),
        "completed_bars": len(work_df),
        "support_sr": sr_support,
        "resistance_sr": sr_resist,
        "active_setup": active_setup,
        "dealing_range": dealing_range,
        "market_structure": market_structure,
        "last_structure_event": structure_events[-1] if structure_events else None,
        "structure_events": structure_events,
        "session_zones": [z.to_dict() for z in zones],
        "fvg_zones": fvg_zones,
        "volume_profile": volume_profile,
        "liquidity_levels": liquidity_levels,
        "secondary_levels": secondary_levels,
        "candles": candles,
    }
    if setup_invalid_reason is not None:
        res_payload["reason"] = setup_invalid_reason
    return res_payload
