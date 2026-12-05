"""
Stage B — Deep Technical Analysis on Shortlisted Candidates (~15–20 Stocks).

Reuses TradeAI PRO's existing feature_engine and intraday_engine indicators,
strategies, and risk-reward calculators without duplicating math. Fetches
OHLCV data strictly for the Stage A shortlist via MarketDataRouter with
arbitrary `.NS` fallback so stocks outside legacy NSE_SYMBOLS work seamlessly.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from agents.feature_engine.indicators import calculate_indicators
from agents.feature_engine.regime_detector import detect_regime
from agents.feature_engine.trend import classify_trend, propagate_trend_to_ltf
from agents.intraday_engine.indicators import (
    compute_adx,
    compute_atr,
    compute_cpr_levels,
    compute_ema,
    compute_rsi,
    compute_session_vwap_bands,
    compute_supertrend,
    compute_technical_snapshot,
)
from agents.intraday_engine.risk_manager import calculate_risk_reward, calculate_sl_tp
from agents.intraday_engine.strategies import STRATS
from agents.selector.stage_a_screener import StageACandidate
from config import settings

logger = logging.getLogger(__name__)


@dataclass
class StageBCandidate:
    symbol: str
    sector: str
    stage_a: StageACandidate
    direction: str  # LONG | SHORT | NEUTRAL
    strategy_name: str
    entry_ref: float
    stop_loss: float
    target: float
    risk_reward: float
    atr: float
    rsi_14: float
    adx_14: float
    trend_regime: str
    htf_trend: str
    vwap: Optional[float]
    ema_9: Optional[float]
    ema_20: Optional[float]
    ema_50: Optional[float]
    macd_hist: Optional[float]
    supertrend_dir: str
    cpr_type: str
    orb_breakout: str
    support_level: Optional[float]
    resistance_level: Optional[float]
    volume_confirmed: bool
    breakout_score: float
    trend_score: float
    momentum_score: float
    agreeing_strategies: list[str] = field(default_factory=list)
    technical_notes: list[str] = field(default_factory=list)
    geometry_valid: bool = False
    swing_direction: str = "NEUTRAL"
    swing_strategy: str = "WATCHLIST_NONE"
    swing_entry_ref: float = 0.0
    swing_stop_loss: float = 0.0
    swing_target: float = 0.0
    swing_risk_reward: float = 0.0
    swing_trend_score: float = 0.0
    swing_momentum_score: float = 0.0
    swing_breakout_score: float = 0.0
    swing_notes: list[str] = field(default_factory=list)
    swing_geometry_valid: bool = False


def _slice_today_and_prev(df_5m: pd.DataFrame) -> tuple[pd.DataFrame, Optional[pd.DataFrame]]:
    if df_5m is None or df_5m.empty or "timestamp" not in df_5m.columns:
        return df_5m, None
    ts = pd.to_datetime(df_5m["timestamp"], errors="coerce")
    dates = ts.dt.date.dropna()
    if dates.empty:
        return df_5m, None
    last_date = dates.iloc[-1]
    today_df = df_5m[dates == last_date].copy()
    prior_dates = sorted({d for d in dates if d < last_date})
    prev_df = df_5m[dates == prior_dates[-1]].copy() if prior_dates else None
    return today_df, prev_df


def _apply_intraday_sl_floor(
    entry_ref: float,
    stop_loss: float,
    target: float,
    direction: str,
    daily_atr: float,
    min_rr: float,
) -> tuple[float, float, float]:
    """Widen ultra-tight 5m intraday stops below noise floor while preserving R:R."""
    if entry_ref <= 0 or direction not in ("LONG", "SHORT"):
        return stop_loss, target, calculate_risk_reward(entry_ref, stop_loss, target)

    orig_risk = abs(entry_ref - stop_loss)
    orig_reward = abs(target - entry_ref)
    orig_rr = (orig_reward / orig_risk) if orig_risk > 1e-6 else min_rr
    target_rr = max(orig_rr, min_rr, 1.5)

    # Minimum 1.1% or 0.35x daily ATR noise buffer (capped at 3.0%) prevents instant stop-outs on morning breakouts
    noise_floor = max(entry_ref * 0.011, (daily_atr or 0.0) * 0.35)
    max_risk = entry_ref * 0.03
    desired_risk = min(max(orig_risk, noise_floor), max_risk)

    if desired_risk > orig_risk + 1e-6:
        if direction == "LONG":
            stop_loss = round(entry_ref - desired_risk, 2)
            min_tp = entry_ref + desired_risk * target_rr
            target = round(max(target, min_tp), 2)
        else:
            stop_loss = round(entry_ref + desired_risk, 2)
            min_tp = entry_ref - desired_risk * target_rr
            target = round(min(target, min_tp) if target > 0 else min_tp, 2)
    return stop_loss, target, calculate_risk_reward(entry_ref, stop_loss, target)


def _analyze_single_candidate_sync(
    cand: StageACandidate,
    df_5m: Optional[pd.DataFrame],
    df_1d: Optional[pd.DataFrame],
) -> Optional[StageBCandidate]:
    """Run deep multi-indicator analysis on one shortlisted symbol."""
    # Allow daily analysis fallback if intraday 5m unavailable (e.g., premarket)
    has_5m = df_5m is not None and not df_5m.empty and len(df_5m) >= 12
    has_1d = df_1d is not None and not df_1d.empty and len(df_1d) >= 20
    if not has_5m and not has_1d:
        return None

    primary_df = df_5m.copy() if has_5m else df_1d.copy()
    enriched = calculate_indicators(primary_df)
    if has_5m and has_1d:
        htf_enriched = calculate_indicators(df_1d.copy())
        htf_classified = classify_trend(htf_enriched)
        enriched = propagate_trend_to_ltf(enriched, htf_classified)
    else:
        enriched = classify_trend(enriched)

    regime = detect_regime(enriched)
    last_row = enriched.iloc[-1]
    ltp = float(cand.ltp or last_row.get("close", 0.0) or 0.0)
    if ltp <= 0:
        return None

    # Intraday / Feature indicators (reuse existing helpers)
    close_s = pd.to_numeric(enriched["close"], errors="coerce").dropna()
    ema9 = float(compute_ema(close_s, 9).iloc[-1]) if len(close_s) >= 9 else None
    ema20 = float(last_row.get("EMA_20")) if pd.notna(last_row.get("EMA_20")) else (float(compute_ema(close_s, 20).iloc[-1]) if len(close_s) >= 20 else None)
    ema50 = float(last_row.get("EMA_50")) if pd.notna(last_row.get("EMA_50")) else (float(compute_ema(close_s, 50).iloc[-1]) if len(close_s) >= 50 else None)

    rsi_col = f"RSI_{getattr(settings, 'RSI_PERIOD', 14)}"
    atr_col = f"ATR_{getattr(settings, 'ATR_PERIOD', 14)}"
    adx_col = f"ADX_{getattr(settings, 'ADX_PERIOD', 14)}"

    raw_rsi = last_row.get(rsi_col)
    if pd.isna(raw_rsi):
        raw_rsi = last_row.get("RSI")
    if pd.notna(raw_rsi):
        rsi_val = float(raw_rsi)
    else:
        computed_rsi = compute_rsi(close_s.reset_index(drop=True), int(getattr(settings, "RSI_PERIOD", 14)))
        rsi_val = float(computed_rsi) if computed_rsi is not None else 50.0

    macd_hist = float(last_row.get("MACD_hist")) if pd.notna(last_row.get("MACD_hist")) else 0.0

    raw_atr = last_row.get(atr_col)
    if pd.isna(raw_atr):
        raw_atr = last_row.get("ATR")
    atr_val = compute_atr(enriched, period=int(getattr(settings, "ATR_PERIOD", 14))) or (
        float(raw_atr) if pd.notna(raw_atr) else (ltp * 0.015)
    )

    adx_dict = compute_adx(enriched, period=int(getattr(settings, "ADX_PERIOD", 14)))
    raw_adx = last_row.get(adx_col)
    if pd.isna(raw_adx):
        raw_adx = last_row.get("ADX")
    adx_val = float(adx_dict["adx"]) if adx_dict else (float(raw_adx) if pd.notna(raw_adx) else 20.0)
    htf_trend = str(last_row.get("htf_trend") or "NEUTRAL").upper()

    today_df, prev_df = _slice_today_and_prev(df_5m if has_5m else enriched)
    vwap_info = compute_session_vwap_bands(today_df if len(today_df) >= 5 else enriched.tail(25))
    vwap_val = float(vwap_info["vwap"]) if vwap_info else (float(last_row.get("VWAP")) if pd.notna(last_row.get("VWAP")) else None)
    cpr_info = compute_cpr_levels(prev_df) if prev_df is not None else None
    cpr_type = str(cpr_info.get("cpr_type", "UNKNOWN")) if cpr_info else "UNKNOWN"
    st_info = compute_supertrend(today_df if len(today_df) >= 12 else enriched.tail(30))
    st_dir = str(st_info.get("direction", "NEUTRAL")).upper() if st_info else "NEUTRAL"
    snap = compute_technical_snapshot(today_df if len(today_df) >= 5 else enriched.tail(25), prev_day_df=prev_df)

    # Evaluate existing intraday strategy modules when 5m intraday history is present
    agreeing: list[str] = []
    strat_signals = []
    if has_5m and len(df_5m) >= 20:
        for fn in STRATS:
            try:
                sig = fn(cand.symbol, df_5m)
                if sig is not None and sig.direction in ("LONG", "SHORT"):
                    strat_signals.append(sig)
                    agreeing.append(sig.strategy)
            except Exception:
                continue

    # Determine dominant direction
    long_votes = sum(1 for s in strat_signals if s.direction == "LONG")
    short_votes = sum(1 for s in strat_signals if s.direction == "SHORT")

    tech_bull_pts = 0
    tech_bear_pts = 0
    if ema9 and ema20 and ema50:
        if ltp > ema9 > ema20 > ema50:
            tech_bull_pts += 2
        elif ltp < ema9 < ema20 < ema50:
            tech_bear_pts += 2
        elif ltp > ema20:
            tech_bull_pts += 1
        elif ltp < ema20:
            tech_bear_pts += 1
    if vwap_val:
        if ltp > vwap_val:
            tech_bull_pts += 1
        elif ltp < vwap_val:
            tech_bear_pts += 1
    if st_dir == "BULLISH":
        tech_bull_pts += 1
    elif st_dir == "BEARISH":
        tech_bear_pts += 1
    if macd_hist > 0 and rsi_val >= 52:
        tech_bull_pts += 1
    elif macd_hist < 0 and rsi_val <= 48:
        tech_bear_pts += 1

    if long_votes > short_votes:
        direction = "LONG"
    elif short_votes > long_votes:
        direction = "SHORT"
    elif tech_bull_pts >= 3 and tech_bull_pts > tech_bear_pts:
        direction = "LONG"
    elif tech_bear_pts >= 3 and tech_bear_pts > tech_bull_pts:
        direction = "SHORT"
    elif cand.direction_bias == "BULLISH" and tech_bull_pts >= 2 and tech_bull_pts > tech_bear_pts:
        direction = "LONG"
    elif cand.direction_bias == "BEARISH" and tech_bear_pts >= 2 and tech_bear_pts > tech_bull_pts:
        direction = "SHORT"
    else:
        direction = "NEUTRAL"

    # Best matching strategy label & entry/SL/TP reference
    dir_strats = [s for s in strat_signals if s.direction == direction]
    if dir_strats:
        best_sig = max(dir_strats, key=lambda x: float(x.score or 0.0))
        strategy_name = best_sig.strategy
        entry_ref = float(best_sig.entry or ltp)
        stop_loss = float(best_sig.stop_loss)
        min_rr_gate = float(getattr(settings, "SELECTOR_MIN_RR", 1.5))
        cand_targets = [
            float(t)
            for t in (best_sig.target, best_sig.target_2, best_sig.target_1)
            if t is not None and float(t) > 0
        ]
        target = cand_targets[0] if cand_targets else 0.0
        for ct in cand_targets:
            if calculate_risk_reward(entry_ref, stop_loss, ct) >= min_rr_gate:
                target = ct
                break
        if target <= 0.0:
            _, target = calculate_sl_tp(entry=entry_ref, atr=atr_val, direction=direction)
        rr = calculate_risk_reward(entry_ref, stop_loss, target)
    else:
        strategy_name = (
            "PDH_BREAKOUT" if (direction == "LONG" and cand.pdh_pdl_break == "ABOVE_PDH")
            else ("PDL_BREAKDOWN" if (direction == "SHORT" and cand.pdh_pdl_break == "BELOW_PDL")
                  else ("VWAP_EMA_MOMENTUM" if direction in ("LONG", "SHORT") else "WATCHLIST_NONE"))
        )
        entry_ref = ltp
        calc_dir = direction if direction in ("LONG", "SHORT") else "LONG"
        stop_loss, target = calculate_sl_tp(entry=entry_ref, atr=atr_val, direction=calc_dir)
        rr = calculate_risk_reward(entry_ref, stop_loss, target)

    if direction in ("LONG", "SHORT"):
        d_atr_floor = float(cand.baseline.get("atr_14_daily") or (entry_ref * 0.02))
        stop_loss, target, rr = _apply_intraday_sl_floor(
            entry_ref=entry_ref,
            stop_loss=stop_loss,
            target=target,
            direction=direction,
            daily_atr=d_atr_floor,
            min_rr=float(getattr(settings, "SELECTOR_MIN_RR", 1.5)),
        )

    # ORB / Breakout confirmation
    orb_high = snap.get("orb_high") if isinstance(snap, dict) else None
    orb_low = snap.get("orb_low") if isinstance(snap, dict) else None
    orb_break = "NONE"
    if orb_high and ltp > float(orb_high):
        orb_break = "ORB_HIGH_BREAK"
    elif orb_low and ltp < float(orb_low):
        orb_break = "ORB_LOW_BREAK"

    support_lvl = float(cpr_info["s1"]) if cpr_info else cand.prev_low
    resist_lvl = float(cpr_info["r1"]) if cpr_info else cand.prev_high

    volume_confirmed = cand.rvol >= 1.25
    notes: list[str] = []

    # Sub-scores (0-100) for Stage C Ranking Engine
    trend_pts = 20.0
    if direction == "LONG":
        if ema9 and ema20 and ema50 and ltp > ema9 > ema20 > ema50:
            trend_pts += 35.0
            notes.append("EMA 9>20>50 aligned")
        elif ema20 and ltp > ema20:
            trend_pts += 20.0
        if vwap_val and ltp > vwap_val:
            trend_pts += 15.0
            notes.append("Above VWAP")
        if st_dir == "BULLISH":
            trend_pts += 15.0
            notes.append("Supertrend Bullish")
    elif direction == "SHORT":
        if ema9 and ema20 and ema50 and ltp < ema9 < ema20 < ema50:
            trend_pts += 35.0
            notes.append("EMA 9<20<50 aligned")
        elif ema20 and ltp < ema20:
            trend_pts += 20.0
        if vwap_val and ltp < vwap_val:
            trend_pts += 15.0
            notes.append("Below VWAP")
        if st_dir == "BEARISH":
            trend_pts += 15.0
            notes.append("Supertrend Bearish")
    if adx_val >= 25.0:
        trend_pts += 15.0
        notes.append(f"ADX {adx_val:.1f}")
    elif adx_val >= 20.0:
        trend_pts += 8.0

    # Momentum sub-score (RSI sweet-spot + MACD)
    mom_pts = min(45.0, float(cand.raw_metrics.get("mom_pct", 50.0)) * 0.45)
    if direction == "LONG":
        if 55.0 <= rsi_val <= 74.0:
            mom_pts += 30.0
        elif 48.0 <= rsi_val < 55.0 or rsi_val > 74.0:
            mom_pts += 15.0
        if macd_hist > 0:
            mom_pts += 25.0
    elif direction == "SHORT":
        if 26.0 <= rsi_val <= 45.0:
            mom_pts += 30.0
        elif 45.0 < rsi_val <= 52.0 or rsi_val < 26.0:
            mom_pts += 15.0
        if macd_hist < 0:
            mom_pts += 25.0

    # Breakout confirmation sub-score
    brk_pts = 15.0
    if (direction == "LONG" and cand.pdh_pdl_break == "ABOVE_PDH") or (direction == "SHORT" and cand.pdh_pdl_break == "BELOW_PDL"):
        brk_pts += 30.0
        notes.append(cand.pdh_pdl_break)
    if (direction == "LONG" and orb_break == "ORB_HIGH_BREAK") or (direction == "SHORT" and orb_break == "ORB_LOW_BREAK"):
        brk_pts += 25.0
        notes.append(orb_break)
    if cpr_type == "NARROW":
        brk_pts += 12.0
    if len(agreeing) >= 2:
        brk_pts += 18.0
        notes.append(f"{len(agreeing)} strategies agree")
    elif len(agreeing) == 1:
        brk_pts += 10.0
    if volume_confirmed:
        brk_pts += 10.0

    geom_ok = (
        (direction == "LONG" and stop_loss < entry_ref < target and rr >= 1.0)
        or (direction == "SHORT" and target < entry_ref < stop_loss and rr >= 1.0)
    )

    # Multi-day Swing evaluation derived strictly from daily (1D) bars when present
    sw_dir = "NEUTRAL"
    sw_strat = "WATCHLIST_NONE"
    sw_entry = round(ltp, 2)
    sw_sl = 0.0
    sw_tp = 0.0
    sw_rr = 0.0
    sw_trend_pts = 0.0
    sw_mom_pts = 0.0
    sw_brk_pts = 0.0
    sw_notes: list[str] = []
    sw_geom_ok = False

    if has_1d:
        daily_df = htf_enriched if (has_5m and has_1d) else calculate_indicators(df_1d.copy())
        d_last = daily_df.iloc[-1]
        d_close = pd.to_numeric(daily_df["close"], errors="coerce").dropna()
        d_ema20 = float(d_last.get("EMA_20")) if pd.notna(d_last.get("EMA_20")) else (float(compute_ema(d_close, 20).iloc[-1]) if len(d_close) >= 20 else None)
        d_ema50 = float(d_last.get("EMA_50")) if pd.notna(d_last.get("EMA_50")) else (float(compute_ema(d_close, 50).iloc[-1]) if len(d_close) >= 50 else None)
        d_rsi_raw = d_last.get(rsi_col) if pd.notna(d_last.get(rsi_col)) else d_last.get("RSI")
        d_rsi = float(d_rsi_raw) if pd.notna(d_rsi_raw) else (float(compute_rsi(d_close.reset_index(drop=True), 14) or 50.0))
        d_adx_info = compute_adx(daily_df, period=14)
        d_adx = float(d_adx_info["adx"]) if d_adx_info else 18.0
        d_atr = compute_atr(daily_df, period=14) or float(cand.baseline.get("atr_14_daily") or (ltp * 0.02))
        d_macd_hist = float(d_last.get("MACD_hist")) if pd.notna(d_last.get("MACD_hist")) else 0.0

        d_hi_10 = float(pd.to_numeric(daily_df["high"], errors="coerce").iloc[-11:-1].max()) if len(daily_df) >= 12 else float(cand.prev_high or ltp)
        d_lo_10 = float(pd.to_numeric(daily_df["low"], errors="coerce").iloc[-11:-1].min()) if len(daily_df) >= 12 else float(cand.prev_low or ltp)
        ret_5d_d = ((float(d_close.iloc[-1]) - float(d_close.iloc[-6])) / float(d_close.iloc[-6]) * 100.0) if len(d_close) >= 6 and float(d_close.iloc[-6]) > 0 else cand.change_pct

        bull_d = 0
        bear_d = 0
        if d_ema20 and ltp > d_ema20:
            bull_d += 1
        elif d_ema20 and ltp < d_ema20:
            bear_d += 1
        if d_ema20 and d_ema50 and d_ema20 > d_ema50:
            bull_d += 1
        elif d_ema20 and d_ema50 and d_ema20 < d_ema50:
            bear_d += 1
        if d_macd_hist > 0 and d_rsi >= 52.0:
            bull_d += 1
        elif d_macd_hist < 0 and d_rsi <= 48.0:
            bear_d += 1
        if cand.rs_vs_nifty > 0.5:
            bull_d += 1
        elif cand.rs_vs_nifty < -0.5:
            bear_d += 1

        if bull_d >= 3 and bull_d > bear_d and d_rsi <= 74.0:
            sw_dir = "LONG"
            sw_sl = round(ltp - 1.5 * d_atr, 2)
            sw_tp = round(ltp + 2.7 * d_atr, 2)
            sw_rr = round(calculate_risk_reward(sw_entry, sw_sl, sw_tp), 2)
            if ltp > d_hi_10 > 0:
                sw_strat = "SWING_10D_BREAKOUT"
                sw_brk_pts = 85.0
                sw_notes.append("10D Daily High Breakout")
            elif d_ema20 and abs(ltp - d_ema20) / max(d_atr, 1e-6) <= 1.2:
                sw_strat = "SWING_EMA_PULLBACK"
                sw_brk_pts = 72.0
                sw_notes.append("20D EMA Pullback Continuation")
            else:
                sw_strat = "SWING_TREND_MOMENTUM"
                sw_brk_pts = 62.0
                sw_notes.append("Daily EMA Trend Alignment")
        elif bear_d >= 3 and bear_d > bull_d and d_rsi >= 26.0:
            sw_dir = "SHORT"
            sw_sl = round(ltp + 1.5 * d_atr, 2)
            sw_tp = round(ltp - 2.7 * d_atr, 2)
            sw_rr = round(calculate_risk_reward(sw_entry, sw_sl, sw_tp), 2)
            if 0 < ltp < d_lo_10:
                sw_strat = "SWING_10D_BREAKDOWN"
                sw_brk_pts = 85.0
                sw_notes.append("10D Daily Low Breakdown")
            else:
                sw_strat = "SWING_BEAR_MOMENTUM"
                sw_brk_pts = 62.0
                sw_notes.append("Daily Bearish Trend")

        if sw_dir != "NEUTRAL":
            sw_trend_pts = 35.0
            if (sw_dir == "LONG" and d_ema20 and d_ema50 and ltp > d_ema20 > d_ema50) or (
                sw_dir == "SHORT" and d_ema20 and d_ema50 and ltp < d_ema20 < d_ema50
            ):
                sw_trend_pts += 35.0
                sw_notes.append("EMA 20/50 Stacked")
            if d_adx >= 24.0:
                sw_trend_pts += 25.0
                sw_notes.append(f"1D ADX {d_adx:.1f}")
            elif d_adx >= 18.0:
                sw_trend_pts += 15.0

            sw_mom_pts = min(45.0, float(cand.raw_metrics.get("mom_pct", 50.0)) * 0.45)
            if sw_dir == "LONG":
                sw_mom_pts += 30.0 if 54.0 <= d_rsi <= 70.0 else 15.0
                if ret_5d_d >= 2.0:
                    sw_mom_pts += 25.0
                    sw_notes.append(f"5D +{ret_5d_d:.1f}%")
            else:
                sw_mom_pts += 30.0 if 30.0 <= d_rsi <= 46.0 else 15.0
                if ret_5d_d <= -2.0:
                    sw_mom_pts += 25.0
                    sw_notes.append(f"5D {ret_5d_d:.1f}%")
            if cand.rvol >= 1.2:
                sw_brk_pts = min(100.0, sw_brk_pts + 10.0)

            sw_geom_ok = (
                (sw_dir == "LONG" and sw_sl < sw_entry < sw_tp and sw_rr >= 1.5)
                or (sw_dir == "SHORT" and sw_tp < sw_entry < sw_sl and sw_rr >= 1.5)
            )

    return StageBCandidate(
        symbol=cand.symbol,
        sector=cand.sector,
        stage_a=cand,
        direction=direction,
        strategy_name=strategy_name,
        entry_ref=round(entry_ref, 2),
        stop_loss=round(stop_loss, 2),
        target=round(target, 2),
        risk_reward=round(rr, 2),
        atr=round(atr_val, 2),
        rsi_14=round(rsi_val, 1),
        adx_14=round(adx_val, 1),
        trend_regime=str(regime.value),
        htf_trend=htf_trend,
        vwap=round(vwap_val, 2) if vwap_val else None,
        ema_9=round(ema9, 2) if ema9 else None,
        ema_20=round(ema20, 2) if ema20 else None,
        ema_50=round(ema50, 2) if ema50 else None,
        macd_hist=round(macd_hist, 4) if macd_hist is not None else None,
        supertrend_dir=st_dir,
        cpr_type=cpr_type,
        orb_breakout=orb_break,
        support_level=round(support_lvl, 2) if support_lvl else None,
        resistance_level=round(resist_lvl, 2) if resist_lvl else None,
        volume_confirmed=volume_confirmed,
        breakout_score=round(min(100.0, brk_pts), 1),
        trend_score=round(min(100.0, trend_pts), 1),
        momentum_score=round(min(100.0, mom_pts), 1),
        agreeing_strategies=agreeing,
        technical_notes=notes,
        geometry_valid=geom_ok,
        swing_direction=sw_dir,
        swing_strategy=sw_strat,
        swing_entry_ref=round(sw_entry, 2),
        swing_stop_loss=round(sw_sl, 2),
        swing_target=round(sw_tp, 2),
        swing_risk_reward=round(sw_rr, 2),
        swing_trend_score=round(min(100.0, sw_trend_pts), 1),
        swing_momentum_score=round(min(100.0, sw_mom_pts), 1),
        swing_breakout_score=round(min(100.0, sw_brk_pts), 1),
        swing_notes=sw_notes,
        swing_geometry_valid=sw_geom_ok,
    )


async def analyze_shortlist(
    stage_a_candidates: list[StageACandidate],
    *,
    ohlcv_5m_map: dict[str, pd.DataFrame] | None = None,
    ohlcv_1d_map: dict[str, pd.DataFrame] | None = None,
) -> list[StageBCandidate]:
    """
    Fetch intraday 5m + daily 1d OHLCV only for Stage A shortlist (~15-20 symbols)
    and compute deep technical assessments.
    """
    if not stage_a_candidates:
        return []

    symbols = [c.symbol for c in stage_a_candidates]
    map_5m = dict(ohlcv_5m_map or {})
    map_1d = dict(ohlcv_1d_map or {})

    missing_5m = [s for s in symbols if s not in map_5m]
    missing_1d = [s for s in symbols if s not in map_1d]

    if missing_5m or missing_1d:
        from data.router import get_default_router
        router = get_default_router()
        if missing_5m:
            try:
                fetched_5m = await router.get_batch_ohlcv(missing_5m, period="5d", interval="5m")
                map_5m.update(fetched_5m or {})
            except Exception as exc:
                logger.warning("[StageB] Batch 5m OHLCV fetch failed: %s", exc)
        if missing_1d:
            try:
                fetched_1d = await router.get_batch_ohlcv(missing_1d, period="60d", interval="1d")
                map_1d.update(fetched_1d or {})
            except Exception as exc:
                logger.warning("[StageB] Batch 1d OHLCV fetch failed: %s", exc)

    if ohlcv_5m_map is not None:
        ohlcv_5m_map.update(map_5m)
    if ohlcv_1d_map is not None:
        ohlcv_1d_map.update(map_1d)

    # Bounded concurrency (Semaphore=4) speeds up Stage B ~3-4x without breaching 512MB RAM caps
    sem = asyncio.Semaphore(4)

    async def _analyze_bounded(cand: StageACandidate) -> Optional[StageBCandidate]:
        async with sem:
            sym = cand.symbol
            return await asyncio.to_thread(
                _analyze_single_candidate_sync,
                cand,
                map_5m.get(sym),
                map_1d.get(sym),
            )

    raw_results = await asyncio.gather(*(_analyze_bounded(c) for c in stage_a_candidates))
    return [res for res in raw_results if res is not None]
