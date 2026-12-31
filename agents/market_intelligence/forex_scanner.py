"""
Forex Scanner — Institutional multi-timeframe swing setup detector for forex pairs.

Features:
- Multi-timeframe 4h pattern detection + Daily trend confirmation.
- 4/4 ML Ensemble integration (XGBoost, LightGBM, LSTM, Logistic + Calibrator).
- Currency Strength & Global Session Intelligence.
- Mandatory Qualification Gate:
    price_valid and entry_valid and stop_valid and target_valid and rr_valid
    and data_quality_valid and session_valid and trend_aligned
- Weighted Composite Strength Score (Tech 30%, AI 25%, Trend 15%, Session 10%, Vol 10%, DQ 10%).
- Backward compatibility: provides both `entry` & `entry_price`, `sl` & `stop_loss`, `tp1` & `take_profit`.
- Free plan protection: cached results for FOREX_CACHE_MINUTES with keyless fallback.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Optional

import numpy as np
import pandas as pd

from config import settings
from agents.data_ingestion.forex_fetcher import (
    get_forex_ohlcv,
    get_pip_value,
    is_session_active,
    compute_session_intelligence,
)

logger = logging.getLogger(__name__)

# ── Setup cache ───────────────────────────────────────────────────────────────
_scan_cache: dict = {"setups": [], "fetched_at": 0.0}
_scan_lock = threading.Lock()
_is_scanning: bool = False


def is_forex_scanning() -> bool:
    return _is_scanning


# ── Data class ────────────────────────────────────────────────────────────────

@dataclass
class ForexSetup:
    """An institutional forex swing trading setup."""
    symbol: str
    direction: str                  # "LONG" or "SHORT"
    pattern: str
    current_price: float
    entry: float
    entry_price: float              # alias
    sl: float
    stop_loss: float                # alias
    tp1: float
    take_profit: float              # alias
    tp2: float
    sl_pips: float
    rr_ratio: float
    strength_score: int             # composite 0–100
    technical_score: int            # max 30
    ai_score: int                   # max 25
    trend_score: int                # max 15
    session_score: int              # max 10
    volatility_score: int           # max 10
    data_quality_score: int         # max 10
    win_probability: Optional[float]  # None when ML_GATED (never fake 50.0%)
    ai_consensus: str               # e.g. "4/5" or "ML_GATED"
    model_votes: dict
    indicators: dict                # rsi, ema_trend, macd, adx, atr
    status: str                     # "QUALIFIED" or "SKIP"
    skip_reason: str
    session_active: bool
    session_name: str
    session_overlap: str
    session_liquidity: str
    daily_trend: str                # "BULLISH" or "BEARISH"
    hold_hours_min: int
    hold_hours_max: int
    timestamp_utc: str
    # Honesty, cost & macro risk extensions (backward-compatible defaults)
    cost_r: float = 0.0
    spread_bps_est: float = 4.5
    rr_at_fill: float = 0.0
    stop_mode: str = "HYBRID"
    event_risk: str = "UNAVAILABLE"
    event_reason: str = ""
    ml_status: str = "ML_GATED"
    dxy_beta: Optional[float] = None
    usd_cluster_warning: str = ""
    unvalidated_warning: str = "strength_score not validated · FOREX 1d 10y WF DSR=0.00 (paper only)"

    def to_dict(self) -> dict:
        return asdict(self)


# ── Indicator helpers ─────────────────────────────────────────────────────────

def _ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, adjust=False).mean()
    avg_loss = loss.ewm(com=period - 1, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(com=period - 1, adjust=False).mean()


def _bollinger_bands(series: pd.Series, period: int = 20, std_dev: float = 2.0):
    middle = series.rolling(period).mean()
    std = series.rolling(period).std()
    return middle + std_dev * std, middle, middle - std_dev * std


def _macd(series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = series.ewm(span=fast, adjust=False).mean()
    ema_slow = series.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def _adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close = df["close"]
    plus_dm = high.diff().clip(lower=0)
    minus_dm = -low.diff().clip(upper=0)
    plus_dm_clean = plus_dm.where(plus_dm >= minus_dm, 0.0)
    minus_dm_clean = minus_dm.where(minus_dm >= plus_dm, 0.0)
    tr = pd.concat([high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
    atr_val = tr.ewm(com=period - 1, adjust=False).mean()
    plus_di = 100 * (plus_dm_clean.ewm(com=period - 1, adjust=False).mean() / (atr_val + 1e-10))
    minus_di = 100 * (minus_dm_clean.ewm(com=period - 1, adjust=False).mean() / (atr_val + 1e-10))
    dx = 100 * (plus_di - minus_di).abs() / ((plus_di + minus_di) + 1e-10)
    return dx.ewm(com=period - 1, adjust=False).mean()


def _support_resistance(df: pd.DataFrame, lookback: int = 20) -> tuple[float, float]:
    window = df.tail(lookback)
    return float(window["high"].max()), float(window["low"].min())


# ── Pattern detection ─────────────────────────────────────────────────────────

def _detect_pattern(
    df: pd.DataFrame,
    ema20: pd.Series,
    ema50: pd.Series,
    rsi: pd.Series,
    bb_upper: pd.Series,
    bb_lower: pd.Series,
    atr_momentum: float,
    profile: dict,
) -> tuple[str, str]:
    close = df["close"]
    last = float(close.iloc[-1])
    prev = float(close.iloc[-2]) if len(close) > 1 else last

    ema20_last = float(ema20.iloc[-1])
    ema50_last = float(ema50.iloc[-1])
    rsi_last = float(rsi.iloc[-1])

    bb_upper_last = float(bb_upper.iloc[-1])
    bb_lower_last = float(bb_lower.iloc[-1])

    allowed = set(profile.get("best_patterns", []))
    momentum_ok = atr_momentum > 1.2

    # EMA20_PULLBACK: price bounced near EMA20, trending above/below EMA50
    if "EMA20_PULLBACK" in allowed or not allowed:
        if (ema20_last > ema50_last and
                abs(last - ema20_last) / (last + 1e-10) < 0.004 and
                last > ema20_last * 0.998 and
                momentum_ok):
            return "EMA20_PULLBACK", "LONG"
        if (ema20_last < ema50_last and
                abs(last - ema20_last) / (last + 1e-10) < 0.004 and
                last < ema20_last * 1.002 and
                momentum_ok):
            return "EMA20_PULLBACK", "SHORT"

    # RANGE_BREAKOUT: breakout above/below recent 20-bar high/low with ATR momentum
    if "RANGE_BREAKOUT" in allowed or not allowed:
        resistance, support = _support_resistance(df.iloc[:-1])
        if last > resistance and momentum_ok:
            return "RANGE_BREAKOUT", "LONG"
        if last < support and momentum_ok:
            return "RANGE_BREAKOUT", "SHORT"

    # BB_SQUEEZE: price near lower/upper band with reversal
    if "BB_SQUEEZE" in allowed:
        band_width = (bb_upper_last - bb_lower_last) / (bb_upper_last + 1e-10)
        if band_width < 0.025 and last < bb_lower_last * 1.003 and prev < last:
            return "BB_SQUEEZE", "LONG"
        if band_width < 0.025 and last > bb_upper_last * 0.997 and prev > last:
            return "BB_SQUEEZE", "SHORT"

    # SUPPORT_REVERSAL: price near support/resistance with confirmation close
    if "SUPPORT_REVERSAL" in allowed:
        _, support = _support_resistance(df, lookback=20)
        if abs(last - support) / (support + 1e-10) < 0.003 and last > prev and rsi_last < 55:
            return "SUPPORT_REVERSAL", "LONG"
        resistance, _ = _support_resistance(df, lookback=20)
        if abs(last - resistance) / (resistance + 1e-10) < 0.003 and last < prev and rsi_last > 45:
            return "SUPPORT_REVERSAL", "SHORT"

    # INSIDE_BAR: current bar range inside previous bar
    if "INSIDE_BAR" in allowed:
        if (df["high"].iloc[-1] < df["high"].iloc[-2] and
                df["low"].iloc[-1] > df["low"].iloc[-2] and
                momentum_ok):
            direction = "LONG" if last > ema20_last else "SHORT"
            return "INSIDE_BAR", direction

    # RSI_DIVERGENCE: price lower high but RSI higher high
    if "RSI_DIVERGENCE" in allowed and len(rsi) > 5:
        r_now = rsi.iloc[-1]
        r_prev3 = rsi.iloc[-3]
        if pd.notna(r_now) and pd.notna(r_prev3) and pd.notna(close.iloc[-3]):
            rsi_rising = float(r_now) > float(r_prev3)
            price_falling = last < float(close.iloc[-3])
            if rsi_rising and price_falling:
                return "RSI_DIVERGENCE", "LONG"
            rsi_falling = float(r_now) < float(r_prev3)
            price_rising = last > float(close.iloc[-3])
            if rsi_falling and price_rising:
                return "RSI_DIVERGENCE", "SHORT"

    return "NONE", "NONE"


def _fallback_trend_pattern(
    ema20_last: float,
    ema50_last: float,
    rsi_last: float,
    daily_trend: str,
) -> tuple[str, str]:
    """Conservative trend-continuation setup when strict pattern is absent."""
    if daily_trend == "BULLISH" and ema20_last > ema50_last and 40 <= rsi_last <= 65:
        return "TREND_CONTINUATION", "LONG"
    if daily_trend == "BEARISH" and ema20_last < ema50_last and 35 <= rsi_last <= 60:
        return "TREND_CONTINUATION", "SHORT"
    return "NONE", "NONE"


# ── Core Scanner & Qualification Gate ─────────────────────────────────────────

def scan_forex_setup(
    symbol: str,
    df_4h: pd.DataFrame,
    df_daily: pd.DataFrame,
    return_skipped: bool = False,
) -> Optional[ForexSetup]:
    """
    Analyse a single forex pair and return a fully evaluated ForexSetup.
    Strictly verifies data quality, price validity, and qualification gates.

    If return_skipped is False (default), returns None whenever a setup is disqualified.
    """
    now_utc = datetime.now(timezone.utc).isoformat()
    session_active, session_name = is_session_active(symbol)
    sess_intel = compute_session_intelligence()
    session_overlap = sess_intel.get("overlap", "OFF-HOURS")
    session_liquidity = sess_intel.get("liquidity", "MODERATE")

    inr_pairs = {"USD/INR", "EUR/INR", "GBP/INR", "JPY/INR"}
    is_inr = symbol in inr_pairs

    # INR pairs strictly require active session
    if is_inr and not session_active:
        if not return_skipped:
            return None

    # Step 1: Data Quality checks
    bars_4h = len(df_4h) if df_4h is not None and not df_4h.empty else 0
    bars_daily = len(df_daily) if df_daily is not None and not df_daily.empty else 0

    dq_score = 100
    if bars_4h < 30 or bars_daily < 20:
        dq_score = 40
    elif bars_4h < 60:
        dq_score = 70
    elif bars_4h >= 100:
        dq_score = 95

    # If completely missing candles, return None so scanner doesn't break
    if bars_4h < 10 or bars_daily < 10:
        logger.debug("[FOREX] %s: insufficient candles (4h=%d, 1D=%d)", symbol, bars_4h, bars_daily)
        return None

    # Step 2: Prices and Indicators
    close = df_4h["close"]
    current_price = float(close.iloc[-1]) if not pd.isna(close.iloc[-1]) else 0.0

    profile = settings.FOREX_PROFILES.get(symbol, {
        "max_sl_pips": 50,
        "min_rr": 1.5,
        "rsi_buy_zone": [40, 60],
        "best_patterns": ["EMA20_PULLBACK", "RANGE_BREAKOUT"],
        "hold_hours": [48, 120],
        "session": "LONDON",
    })

    ema20 = _ema(close, 20)
    ema50 = _ema(close, 50)
    ema200 = _ema(close, 200) if len(close) >= 200 else _ema(close, len(close))
    rsi = _rsi(close)
    atr = _atr(df_4h)
    bb_upper, bb_mid, bb_lower = _bollinger_bands(close)
    macd_l, macd_sig, macd_hist = _macd(close)
    adx_series = _adx(df_4h)

    current_atr = float(atr.iloc[-1]) if not pd.isna(atr.iloc[-1]) else 0.001
    rolling_atr = atr.rolling(10).mean()
    avg_atr = float(rolling_atr.iloc[-1]) if not pd.isna(rolling_atr.iloc[-1]) else current_atr
    atr_momentum = current_atr / avg_atr if avg_atr > 0 else 1.0

    rsi_last = float(rsi.iloc[-1]) if not pd.isna(rsi.iloc[-1]) else 50.0
    ema20_last = float(ema20.iloc[-1])
    ema50_last = float(ema50.iloc[-1])
    ema200_last = float(ema200.iloc[-1])
    macd_last = float(macd_l.iloc[-1]) if not pd.isna(macd_l.iloc[-1]) else 0.0
    adx_last = float(adx_series.iloc[-1]) if not pd.isna(adx_series.iloc[-1]) else 25.0

    # Step 3: Pattern detection
    pattern, direction = _detect_pattern(
        df_4h, ema20, ema50, rsi, bb_upper, bb_lower, atr_momentum, profile
    )

    # Step 4: Daily trend alignment
    daily_close = df_daily["close"]
    daily_ema20 = float(_ema(daily_close, 20).iloc[-1])
    daily_ema50 = float(_ema(daily_close, 50).iloc[-1])
    daily_trend = "BULLISH" if daily_ema20 > daily_ema50 else "BEARISH"

    if pattern == "NONE":
        pattern, direction = _fallback_trend_pattern(
            ema20_last, ema50_last, rsi_last, daily_trend
        )

    # Trend alignment check
    trend_aligned = (
        (direction == "LONG" and daily_trend == "BULLISH") or
        (direction == "SHORT" and daily_trend == "BEARISH")
    )
    if not trend_aligned:
        if not return_skipped:
            return None

    # Step 5: Trade Plan calculation (Hybrid Structure+ATR switchable via FOREX_USE_HYBRID_STOP)
    entry = current_price
    pip = get_pip_value(symbol)
    min_rr_profile = max(float(profile.get("min_rr", 1.5)), 1.5)
    max_sl_pips = float(profile.get("max_sl_pips", 50))
    use_hybrid = bool(getattr(settings, "FOREX_USE_HYBRID_STOP", True))
    stop_mode = "HYBRID" if use_hybrid else "ATR_1.5X"

    sl = 0.0
    tp1 = 0.0
    tp2 = 0.0
    sl_pips = 0.0
    rr_actual = 0.0
    raw_sl_pips = (current_atr * 1.5) / pip
    spread_bps_est = 12.0 if is_inr else 4.5
    slip_bps_est = 3.0 if is_inr else 1.5
    rt_cost_frac = (spread_bps_est + slip_bps_est) / 10000.0
    cost_r = 0.0
    rr_at_fill = 0.0

    if entry > 0 and direction in ("LONG", "SHORT"):
        sl_dist = current_atr * 1.5
        if use_hybrid and bars_4h >= 20:
            try:
                from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan
                plan = build_dynamic_sl_tp_plan(
                    market="FOREX",
                    symbol=symbol,
                    direction=direction,
                    entry=entry,
                    highs=df_4h["high"].tail(60).tolist(),
                    lows=df_4h["low"].tail(60).tolist(),
                    closes=df_4h["close"].tail(60).tolist(),
                    volumes=df_4h["volume"].tail(60).tolist() if "volume" in df_4h.columns else [],
                    atr_override=current_atr,
                    htf_trend=daily_trend,
                    capital_inr=100000.0,
                    risk_pct=0.5,
                    strategy_mode="SWING",
                    min_rr=min_rr_profile,
                    mode="HYBRID",
                    enforce_net_rr_gate=False,
                )
                cand_sl = float(plan.get("sl") or 0.0)
                if cand_sl > 0 and ((direction == "LONG" and cand_sl < entry) or (direction == "SHORT" and cand_sl > entry)):
                    sl_dist = abs(entry - cand_sl)
                    raw_sl_pips = sl_dist / pip
                else:
                    stop_mode = "ATR_1.5X_FALLBACK"
            except Exception as exc:
                logger.debug("[FOREX] Hybrid stop fallback for %s: %s", symbol, exc)
                stop_mode = "ATR_1.5X_FALLBACK"

        sl_pips = sl_dist / pip
        rr_target = max(min_rr_profile, 1.5)
        if direction == "LONG":
            sl = entry - sl_dist
            tp1 = entry + (sl_dist * rr_target)
            tp2 = entry + (sl_dist * (rr_target + 1.0))
            fill_entry = entry * (1.0 + (spread_bps_est * 0.5 + slip_bps_est * 0.5) / 10000.0)
            fill_risk = abs(fill_entry - sl)
            rr_at_fill = (tp1 - fill_entry) / fill_risk if fill_risk > 0 else 0.0
        else:
            sl = entry + sl_dist
            tp1 = entry - (sl_dist * rr_target)
            tp2 = entry - (sl_dist * (rr_target + 1.0))
            fill_entry = entry * (1.0 - (spread_bps_est * 0.5 + slip_bps_est * 0.5) / 10000.0)
            fill_risk = abs(sl - fill_entry)
            rr_at_fill = (fill_entry - tp1) / fill_risk if fill_risk > 0 else 0.0

        rr_actual = (abs(tp1 - entry) / sl_dist) if sl_dist > 0 else 0.0
        cost_r = (rt_cost_frac * entry / sl_dist) if sl_dist > 0 else 99.0

    # Step 6: AI Ensemble (HONEST GATE — never fabricate 50.0% win_probability or free ai_score)
    ai_consensus = "ML_GATED"
    win_probability: Optional[float] = None
    ml_status = "ML_GATED"
    model_votes: dict = {}

    try:
        from agents.ai_engine.ensemble import predict_advanced
        ai_res = predict_advanced(df_4h, symbol=symbol, offline=True)
        if ai_res and ai_res.get("direction") not in ("SKIP", "empty_df") and ai_res.get("calibrated_trade_win_probability") is not None:
            cal_active = bool(ai_res.get("calibration_active"))
            gate_ok = bool((ai_res.get("ml_gate") or {}).get("approved", cal_active))
            cal_ok = cal_active and gate_ok and str(ai_res.get("source") or "") not in ("STATISTICAL_ML_GATED", "STATISTICAL_FALLBACK")
            agr = ai_res.get("ensemble_agreement", 0)
            tot = ai_res.get("n_active_models", 0)
            if cal_ok and tot > 0:
                win_probability = float(ai_res.get("calibrated_trade_win_probability"))
                ai_consensus = f"{agr}/{tot}"
                ml_status = "VALIDATED"
            else:
                ai_consensus = f"ML_GATED ({agr}/{tot})" if tot > 0 else "ML_GATED"
            if ai_res.get("model_votes"):
                model_votes = ai_res["model_votes"]
    except Exception as e:
        logger.debug("[FOREX] AI ensemble inference skipped for %s: %s", symbol, e)

    # Step 6b: Free Macro RSS Event Blackout Gate
    event_risk = "UNAVAILABLE"
    event_reason = ""
    try:
        from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout
        eg = assess_forex_event_blackout(symbol)
        event_risk = str(eg.get("event_risk") or "UNAVAILABLE").upper()
        event_reason = str(eg.get("reason") or "")
    except Exception as eg_exc:
        logger.debug("[FOREX] Event gate unavailable for %s: %s", symbol, eg_exc)

    # Step 7: Heuristic Strength Score (0–100; explicitly labeled "not validated")
    tech_score = 0
    rsi_zone = profile.get("rsi_buy_zone", [40, 60])
    if rsi_zone[0] <= rsi_last <= rsi_zone[1]:
        tech_score += 10
    if direction == "LONG" and ema20_last > ema50_last:
        tech_score += 10
    elif direction == "SHORT" and ema20_last < ema50_last:
        tech_score += 10
    if pattern in ("EMA20_PULLBACK", "RANGE_BREAKOUT", "BB_SQUEEZE"):
        tech_score += 10
    elif pattern != "NONE":
        tech_score += 5

    ai_score = 0
    if win_probability is not None:
        if win_probability >= 72.0:
            ai_score = 25
        elif win_probability >= 64.0:
            ai_score = 18
        elif win_probability >= 52.0:
            ai_score = 12
        else:
            ai_score = 5

    trend_score = 0
    if direction == "LONG" and daily_trend == "BULLISH":
        trend_score = 15
    elif direction == "SHORT" and daily_trend == "BEARISH":
        trend_score = 15

    session_score = 0
    if "LONDON" in session_overlap and "NEWYORK" in session_overlap:
        session_score = 10
    elif "LONDON" in session_overlap or "NEWYORK" in session_overlap:
        session_score = 7
    elif "ASIAN" in session_overlap:
        session_score = 5
    else:
        session_score = 2

    vol_score = 0
    if 1.0 <= atr_momentum <= 1.8:
        vol_score += 6
    if sl_pips <= profile.get("max_sl_pips", 50):
        vol_score += 4

    dq_points = int(round((dq_score / 100.0) * 10))
    strength_score = min(100, max(0, tech_score + ai_score + trend_score + session_score + vol_score + dq_points))

    # Step 8: MANDATORY QUALIFICATION GATE
    price_valid = (current_price > 0 and not np.isnan(current_price))
    entry_valid = (entry > 0 and not np.isnan(entry))
    sl_valid = (sl > 0 and not np.isnan(sl) and (
        (direction == "LONG" and sl < entry) or (direction == "SHORT" and sl > entry)
    ))
    tp_valid = (tp1 > 0 and not np.isnan(tp1) and (
        (direction == "LONG" and tp1 > entry) or (direction == "SHORT" and tp1 < entry)
    ))
    rr_valid = (rr_actual + 1e-4 >= min_rr_profile)
    fill_rr_valid = (rr_at_fill + 1e-4 >= 1.5)
    cost_valid = (cost_r <= 0.20)
    event_valid = (event_risk != "EVENT_RISK_SKIP")
    dq_valid = (dq_score >= 70)
    session_valid = (not is_inr or session_active)
    pattern_valid = (pattern not in ("NONE", "UNKNOWN", ""))

    status = "QUALIFIED"
    skip_reason = ""

    if not price_valid:
        status = "SKIP"
        skip_reason = "SKIP — Missing fresh market price"
    elif not pattern_valid or direction == "NONE":
        status = "SKIP"
        skip_reason = "SKIP — No pattern detected"
    elif not trend_aligned:
        status = "SKIP"
        skip_reason = f"SKIP — Daily trend conflict ({daily_trend} trend)"
    elif raw_sl_pips > max_sl_pips:
        status = "SKIP"
        skip_reason = f"SKIP — SL pips ({raw_sl_pips:.1f}) exceed max allowed ({max_sl_pips})"
    elif not sl_valid or not tp_valid:
        status = "SKIP"
        skip_reason = "SKIP — SL/Target calculation invalid"
    elif not cost_valid:
        status = "SKIP"
        skip_reason = f"SKIP — COST_R_EXCEEDS_MAX ({cost_r:.2f}R > 0.20R; {spread_bps_est + slip_bps_est:.1f} bps RT est)"
    elif not rr_valid:
        status = "SKIP"
        skip_reason = f"SKIP — R:R too low ({rr_actual:.2f}x < {min_rr_profile:.2f}x)"
    elif not fill_rr_valid:
        status = "SKIP"
        skip_reason = f"SKIP — Fill R:R {rr_at_fill:.2f}x below 1.50x after spread/slippage"
    elif not event_valid:
        status = "SKIP"
        skip_reason = f"SKIP — EVENT_RISK_SKIP ({event_reason or 'high-impact macro catalyst'})"
    elif not session_valid:
        status = "SKIP"
        skip_reason = "SKIP — Session closed (NSE Currency 09:00–17:00 IST)"
    elif not dq_valid:
        status = "SKIP"
        skip_reason = f"SKIP — Data quality low ({dq_score}%)"

    if status != "QUALIFIED" and not return_skipped:
        return None

    hold_hours = profile.get("hold_hours", [48, 120])

    indicators_dict = {
        "rsi": round(rsi_last, 1),
        "ema_trend": "BULLISH" if ema20_last > ema50_last else "BEARISH",
        "macd": "BULLISH" if macd_last > 0 else "BEARISH",
        "adx": round(adx_last, 1),
        "atr": round(current_atr, 5),
        "spread_status": "ESTIMATED_MODEL",
        "spread_bps_est": round(spread_bps_est, 1),
    }

    return ForexSetup(
        symbol=symbol,
        direction=direction if direction != "NONE" else "LONG",
        pattern=pattern if pattern != "NONE" else "MONITORING",
        current_price=round(current_price, 5),
        entry=round(entry, 5),
        entry_price=round(entry, 5),
        sl=round(sl, 5),
        stop_loss=round(sl, 5),
        tp1=round(tp1, 5),
        take_profit=round(tp1, 5),
        tp2=round(tp2, 5),
        sl_pips=round(sl_pips, 1),
        rr_ratio=round(rr_actual, 2),
        strength_score=strength_score,
        technical_score=tech_score,
        ai_score=ai_score,
        trend_score=trend_score,
        session_score=session_score,
        volatility_score=vol_score,
        data_quality_score=dq_points,
        win_probability=round(win_probability, 1) if win_probability is not None else None,
        ai_consensus=ai_consensus,
        model_votes=model_votes,
        indicators=indicators_dict,
        status=status,
        skip_reason=skip_reason,
        session_active=session_active,
        session_name=session_name,
        session_overlap=session_overlap,
        session_liquidity=session_liquidity,
        daily_trend=daily_trend,
        hold_hours_min=hold_hours[0],
        hold_hours_max=hold_hours[1],
        timestamp_utc=now_utc,
        cost_r=round(cost_r, 3),
        spread_bps_est=round(spread_bps_est, 1),
        rr_at_fill=round(rr_at_fill, 2),
        stop_mode=stop_mode,
        event_risk=event_risk,
        event_reason=event_reason,
        ml_status=ml_status,
    )


# ── Full Scanner ──────────────────────────────────────────────────────────────

def scan_all_forex(force_refresh: bool = False) -> list[ForexSetup]:
    global _scan_cache, _is_scanning

    if _is_scanning:
        logger.info("[FOREX] Scan already in progress; returning cached setups (count=%d)", len(_scan_cache["setups"]))
        return _scan_cache["setups"]

    from agents.execution.market_control import is_crypto_research_allowed
    if not is_crypto_research_allowed():
        logger.debug("[FOREX] scan_all_forex skipped: research policy is OFF")
        return []

    now_ts = time.time()
    cache_age = (now_ts - _scan_cache["fetched_at"]) / 60
    if not force_refresh and _scan_cache["setups"] and cache_age < settings.FOREX_CACHE_MINUTES:
        logger.debug("[FOREX] scan_all_forex: cache hit (age=%.1fm)", cache_age)
        return _scan_cache["setups"]

    acquired = _scan_lock.acquire(blocking=False)
    if not acquired:
        return _scan_cache["setups"]

    try:
        _is_scanning = True
        logger.info("[FOREX] Running institutional forex scan across %d symbols", len(settings.FOREX_SYMBOLS))
        setups: list[ForexSetup] = []

        ordered_symbols = sorted(settings.FOREX_SYMBOLS, key=lambda s: 1 if s.endswith("/INR") else 0)

        for symbol in ordered_symbols:
            try:
                df_4h = get_forex_ohlcv(symbol, "4h", outputsize=150)
                df_daily = get_forex_ohlcv(symbol, "1day", outputsize=100)
                setup = scan_forex_setup(symbol, df_4h, df_daily, return_skipped=True)
                if setup is not None:
                    setups.append(setup)
            except Exception as e:
                logger.warning("[FOREX] %s scan failed: %s", symbol, e)

        # Sort: QUALIFIED setups first (by strength_score descending), then SKIP setups
        setups.sort(key=lambda s: (1 if s.status == "QUALIFIED" else 0, s.strength_score), reverse=True)
        _scan_cache = {"setups": setups, "fetched_at": time.time()}
        try:
            from db.runtime_state import set_runtime_state
            set_runtime_state(
                "latest_forex_scan:v1",
                {
                    "setups": [s.to_dict() for s in setups],
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "qualified_count": sum(1 for s in setups if s.status == "QUALIFIED"),
                },
            )
        except Exception as persist_exc:
            logger.debug("[FOREX] Persisting latest_forex_scan:v1 skipped: %s", persist_exc)
        logger.info("[FOREX] Scan complete: %d setups evaluated (%d QUALIFIED)",
                    len(setups), sum(1 for s in setups if s.status == "QUALIFIED"))
        return setups
    finally:
        _is_scanning = False
        _scan_lock.release()
