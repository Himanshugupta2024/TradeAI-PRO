"""
Hybrid Dynamic SL/TP Engine v1.1.0 (Paper-Only, Multi-Market, Decimal-Safe).

Reads versioned market & FY-scoped tax profiles from `config/risk_profiles.json`.
Combines:
  - Market structure (confirmed swing low/high or OB boundaries)
  - ATR(14) volatility buffer + percentile + ADX(14) + Bollinger Band width
  - Regime detection (TRENDING / RANGING / HIGH_VOLATILITY / LOW_VOLATILITY / CHOPPY / EVENT_DRIVEN)
  - Opposing S/R front-running + net-of-cost R:R gate (`NO_TRADE` if violated)
  - News & Economic Event Risk integration (never widens SL, never boosts size on bullish news)
  - Auditable Trade Quality Score (strictly separate from win probability)
  - FX-guarded Decimal position sizing + FY-versioned India VDA tax BE%

Hard safety contracts:
  - Strictly analytical / paper-only (never places live broker orders).
  - Never fabricates prices, OI, news, historical accuracy, or liquidation guarantees.
  - Default verdict is NO_TRADE when mandatory checks fail.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agents.execution.contract_specs import (
    compute_roundtrip_cost_breakdown,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.execution.currency import quantize_inr, to_decimal
from agents.execution.direction_guard import (
    normalize_direction,
    validate_trade_plan,
)
from agents.execution.position_sizing import (
    calculate_forex_position,
    calculate_position_size,
    compute_risk_pct,
)
from agents.execution.trade_costs import estimate_trade_costs

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "risk_profiles.json"
_CHART_EDGE_PATH = Path(__file__).resolve().parents[2] / "config" / "chart_edge_stats.json"
DEFAULT_TAX_FY = "FY2025-26"


def _load_chart_edge_stats() -> Dict[str, Any]:
    try:
        data = json.loads(_CHART_EDGE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("buckets"), dict):
            return data
    except Exception:
        pass
    return {"version": "missing", "min_sample_for_veto": 30, "buckets": {}}


_CHART_EDGE_CFG = _load_chart_edge_stats()


def get_chart_backtest_edge(
    market: str,
    timeframe: str,
    strategy: str = "TRENDLINE_BREAKOUT",
) -> Optional[Dict[str, Any]]:
    """Return verified chart-parity backtest stats for (market, timeframe, strategy)."""
    mkt_u = normalize_market(market)
    tf_c = str(timeframe or "").strip().lower()
    strat_u = str(strategy or "TRENDLINE_BREAKOUT").strip().upper()
    buckets = (_CHART_EDGE_CFG or {}).get("buckets") or {}
    row = buckets.get(f"{mkt_u}:{tf_c}")
    if not isinstance(row, dict):
        return None
    if str(row.get("strategy") or "TRENDLINE_BREAKOUT").strip().upper() != strat_u:
        return None
    min_n = int((_CHART_EDGE_CFG or {}).get("min_sample_for_veto") or 30)
    n_val = int(row.get("n") or 0)
    exp_r = row.get("expectancy_r")
    holdout_exp = row.get("holdout_expectancy_r")
    explicit_veto = bool(row.get("veto_no_trade") is True)
    holdout_neg = bool(holdout_exp is not None and float(holdout_exp) < 0.0)
    veto = explicit_veto or holdout_neg or bool(n_val >= min_n and exp_r is not None and float(exp_r) < 0.0)
    out = dict(row)
    out["min_sample_for_veto"] = min_n
    out["veto_no_trade"] = veto
    return out


def _load_risk_config() -> Dict[str, Any]:
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "market_profiles" in data:
            return data
    except Exception:
        pass
    return {
        "version": "1.1.0-fallback",
        "effective_date": "2026-12-27",
        "tax_profiles": {
            DEFAULT_TAX_FY: {
                "IN_VDA_CRYPTO": {
                    "effective_tax_frac": 0.312,
                    "tax_rate_pct": 30.0,
                    "cess_pct": 4.0,
                    "tds_sell_pct": 1.0,
                    "loss_setoff_allowed": False,
                    "source": "Fallback FY2025-26 Sec 115BBH/194S reference — verify CBDT.",
                }
            }
        },
        "market_profiles": {},
    }


_RISK_CFG = _load_risk_config()
CALCULATION_VERSION = str(_RISK_CFG.get("version") or "1.2.0")
TAX_FY_PROFILES = _RISK_CFG.get("tax_profiles") or {}

_DEFAULT_RULE_SWITCHES: Dict[str, Any] = {
    "cost_filter_enabled": True,
    "max_cost_r": 0.2,
    "use_backtest_cost_model": True,
    "disable_15m_signals": True,
    "nse_cash_no_overnight_short": True,
    "enforce_fill_rr_gate": True,
    "min_fill_rr": 1.5,
    "disable_quality_score_gating": True,
    "force_hybrid_stop_mode": True,
}


def get_rule_switches(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return active Step-1 rule switches from config/risk_profiles.json with optional overrides."""
    cfg_sw = _RISK_CFG.get("rule_switches")
    merged: Dict[str, Any] = dict(_DEFAULT_RULE_SWITCHES)
    if isinstance(cfg_sw, dict):
        for k, v in cfg_sw.items():
            merged[k] = v
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if v is not None:
                merged[k] = v
    return merged

_VDA_DEFAULT = (TAX_FY_PROFILES.get(DEFAULT_TAX_FY) or {}).get("IN_VDA_CRYPTO") or {}
INDIA_VDA_EFFECTIVE_TAX = Decimal(str(_VDA_DEFAULT.get("effective_tax_frac", 0.312)))
INDIA_VDA_TDS_SELL_PCT = Decimal(str(_VDA_DEFAULT.get("tds_sell_pct", 1.0)))


@dataclass(frozen=True)
class MarketSlTpProfile:
    market: str
    sl_atr_buffer: float
    min_sl_atr: float
    max_sl_atr: float
    fallback_sl_atr: float
    max_tp1_atr: float
    front_run_atr: float
    default_min_rr: float
    round_nudge: bool
    gap_risk_note: bool
    notes: str
    min_sl_cost_mult: float = 2.5
    roundtrip_cost_bps: float = 20.0
    be_buffer_atr: float = 0.10


def _profile_from_cfg(name: str, fallback: MarketSlTpProfile) -> MarketSlTpProfile:
    raw = (_RISK_CFG.get("market_profiles") or {}).get(name)
    if not isinstance(raw, dict):
        return fallback
    return MarketSlTpProfile(
        market=name,
        sl_atr_buffer=float(raw.get("sl_atr_buffer", fallback.sl_atr_buffer)),
        min_sl_atr=float(raw.get("min_sl_atr", fallback.min_sl_atr)),
        max_sl_atr=float(raw.get("max_sl_atr", fallback.max_sl_atr)),
        fallback_sl_atr=float(raw.get("fallback_sl_atr", fallback.fallback_sl_atr)),
        max_tp1_atr=float(raw.get("max_tp1_atr", fallback.max_tp1_atr)),
        front_run_atr=float(raw.get("front_run_atr", fallback.front_run_atr)),
        default_min_rr=float(raw.get("default_min_rr", fallback.default_min_rr)),
        round_nudge=bool(raw.get("round_nudge", fallback.round_nudge)),
        gap_risk_note=bool(raw.get("gap_risk_note", fallback.gap_risk_note)),
        notes=str(raw.get("notes", fallback.notes)),
        min_sl_cost_mult=float(raw.get("min_sl_cost_mult", fallback.min_sl_cost_mult)),
        roundtrip_cost_bps=float(raw.get("roundtrip_cost_bps", fallback.roundtrip_cost_bps)),
        be_buffer_atr=float(raw.get("be_buffer_atr", fallback.be_buffer_atr)),
    )


MARKET_PROFILES: Dict[str, MarketSlTpProfile] = {
    "CRYPTO": _profile_from_cfg("CRYPTO", MarketSlTpProfile("CRYPTO", 0.35, 1.80, 3.50, 1.80, 3.80, 0.15, 1.5, True, False, "24/7 crypto profile.", 3.0, 20.0, 0.15)),
    "NSE_EQUITY": _profile_from_cfg("NSE_EQUITY", MarketSlTpProfile("NSE_EQUITY", 0.25, 1.35, 3.00, 1.50, 3.00, 0.12, 1.5, False, True, "NSE equity profile.", 2.5, 39.0, 0.10)),
    "INDEX_FUTURES": _profile_from_cfg("INDEX_FUTURES", MarketSlTpProfile("INDEX_FUTURES", 0.25, 1.35, 2.80, 1.50, 3.00, 0.12, 1.5, False, True, "Index futures profile.", 2.5, 12.0, 0.10)),
    "FOREX": _profile_from_cfg("FOREX", MarketSlTpProfile("FOREX", 0.20, 1.20, 2.80, 1.50, 2.80, 0.10, 1.5, False, False, "Forex paper-only profile.", 2.5, 3.0, 0.10)),
    "COMMODITY": _profile_from_cfg("COMMODITY", MarketSlTpProfile("COMMODITY", 0.30, 1.40, 3.20, 1.75, 3.20, 0.15, 1.5, True, True, "Commodity profile.", 2.5, 8.0, 0.12)),
}


_DEFAULT_MAX_SIGNAL_AGE_SEC: Dict[str, float] = {
    "1m": 300.0,
    "3m": 900.0,
    "5m": 1200.0,
    "15m": 2700.0,
    "30m": 5400.0,
    "1h": 10800.0,
    "2h": 21600.0,
    "4h": 43200.0,
    "1d": 345600.0,
    "1w": 1209600.0,
}


def default_max_signal_age_sec(timeframe: str) -> float:
    """Return timeframe-scoped maximum allowed age (seconds) for a signal candle."""
    return _DEFAULT_MAX_SIGNAL_AGE_SEC.get(str(timeframe or "1h").strip().lower(), 10800.0)


def normalize_market(market: str) -> str:
    m = str(market or "CRYPTO").strip().upper()
    if m in MARKET_PROFILES:
        return m
    if m in ("NSE", "EQUITY", "STOCK", "STOCKS", "ORDERBLOCK", "INDEX_MOVERS"):
        return "NSE_EQUITY"
    if m in ("FUTURES", "FNO", "F&O", "INDEX", "NIFTY", "BANKNIFTY"):
        return "INDEX_FUTURES"
    if m in ("FX", "CURRENCY"):
        return "FOREX"
    if m in ("GOLD", "SILVER", "MCX", "COMMODITIES", "XAU", "XAG"):
        return "COMMODITY"
    return "CRYPTO"


def round_price(value: float, reference: Optional[float] = None) -> float:
    ref = abs(float(reference if reference is not None else value))
    v = float(value)
    if ref < 0.001:
        return round(v, 8)
    if ref < 0.1:
        return round(v, 5)
    if ref < 10.0:
        return round(v, 4)
    return round(v, 2)


def calc_atr14(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14) -> float:
    n = min(len(highs), len(lows), len(closes))
    if n < 2:
        return 0.0
    trs: List[float] = []
    start = max(1, n - period)
    for i in range(start, n):
        hi, lo, prev_c = float(highs[i]), float(lows[i]), float(closes[i - 1])
        if hi <= 0 or lo <= 0 or prev_c <= 0:
            continue
        trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
    return (sum(trs) / len(trs)) if trs else 0.0


def calc_atr_percentile(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14, lookback: int = 50) -> Optional[float]:
    n = min(len(highs), len(lows), len(closes))
    if n < period + 10:
        return None
    series: List[float] = []
    start = max(period + 1, n - lookback)
    for end in range(start, n + 1):
        a = calc_atr14(highs[:end], lows[:end], closes[:end], period)
        px = float(closes[end - 1])
        if a > 0 and px > 0:
            # Scale-free ATR% so smooth uptrends don't falsely trigger 100th percentile HIGH_VOLATILITY
            series.append(a / px)
    if len(series) < 5:
        return None
    cur = series[-1]
    if max(series) - min(series) <= 1e-12:
        return 50.0
    below = sum(1 for x in series if x < cur)
    equal = sum(1 for x in series if x == cur)
    return round(((below + 0.5 * equal) / len(series)) * 100.0, 1)


def calc_adx14(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14) -> Optional[float]:
    n = min(len(highs), len(lows), len(closes))
    if n < period * 2 + 2:
        return None
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, n):
        up = float(highs[i]) - float(highs[i - 1])
        dn = float(lows[i - 1]) - float(lows[i])
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        trs.append(max(float(highs[i]) - float(lows[i]), abs(float(highs[i]) - float(closes[i - 1])), abs(float(lows[i]) - float(closes[i - 1]))))

    def _wilder(arr: List[float]) -> List[float]:
        s = sum(arr[:period])
        out = [s]
        for x in arr[period:]:
            s = s - (s / period) + x
            out.append(s)
        return out

    str_w, pdm_w, mdm_w = _wilder(trs), _wilder(plus_dm), _wilder(minus_dm)
    dx_list: List[float] = []
    for tr_v, p_v, m_v in zip(str_w, pdm_w, mdm_w):
        if tr_v <= 0:
            dx_list.append(0.0)
            continue
        pdi = 100.0 * p_v / tr_v
        mdi = 100.0 * m_v / tr_v
        denom = pdi + mdi
        dx_list.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    if len(dx_list) < period:
        return None
    adx = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def calc_bb_width_pct(closes: Sequence[float], period: int = 20) -> Optional[float]:
    if len(closes) < period:
        return None
    w = [float(x) for x in closes[-period:]]
    mid = sum(w) / period
    if mid <= 0:
        return None
    var = sum((x - mid) ** 2 for x in w) / period
    sd = math.sqrt(var)
    return round(((4.0 * sd) / mid) * 100.0, 3)


def _ema_series(closes: Sequence[float], period: int) -> List[Optional[float]]:
    vals = [float(x) for x in closes]
    out: List[Optional[float]] = [None] * len(vals)
    if len(vals) < period or period < 1:
        return out
    ema = sum(vals[:period]) / period
    out[period - 1] = ema
    k = 2.0 / (period + 1)
    for i in range(period, len(vals)):
        ema = vals[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def analyze_regime_details(
    closes: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    *,
    volumes: Sequence[float] = (),
    vwap: Optional[float] = None,
    event_risk_action: Optional[str] = None,
) -> Dict[str, Any]:
    """Rich multi-factor regime classification (`TRENDING|RANGING|HIGH_VOLATILITY|LOW_VOLATILITY|CHOPPY|EVENT_DRIVEN`)."""
    n = min(len(closes), len(highs), len(lows))
    if event_risk_action in ("EVENT_BLACKOUT", "NO_NEW_TRADE"):
        return {"regime": "EVENT_DRIVEN", "atr_pct": None, "atr_percentile": None, "adx14": None, "bb_width_pct": None, "ema20_slope_pct": None, "vol_ratio": None, "vwap_dev_pct": None}
    if n < 25 or float(closes[-1]) <= 0:
        return {"regime": "UNKNOWN", "atr_pct": None, "atr_percentile": None, "adx14": None, "bb_width_pct": None, "ema20_slope_pct": None, "vol_ratio": None, "vwap_dev_pct": None}

    last = float(closes[-1])
    atr = calc_atr14(highs, lows, closes, 14)
    atr_pct = round((atr / last) * 100.0, 3)
    atr_pctl = calc_atr_percentile(highs, lows, closes, 14, 50)
    adx = calc_adx14(highs, lows, closes, 14)
    bbw = calc_bb_width_pct(closes, 20)
    e20_s = _ema_series(closes, 20)
    e50_s = _ema_series(closes, 50)
    e20_slope = None
    if len(e20_s) >= 6 and e20_s[-1] and e20_s[-6] and e20_s[-6] > 0:
        e20_slope = round(((e20_s[-1] - e20_s[-6]) / e20_s[-6]) * 100.0, 3)

    vol_ratio = None
    if len(volumes) >= 21:
        base = sorted(float(x) for x in volumes[-21:-1] if x and float(x) > 0)
        if base and float(volumes[-1]) > 0:
            med = base[len(base) // 2]
            vol_ratio = round(float(volumes[-1]) / med, 2) if med > 0 else None

    vwap_dev = round(((last - float(vwap)) / float(vwap)) * 100.0, 3) if (vwap and float(vwap) > 0) else None

    prior_hi = max(float(x) for x in highs[-21:-1])
    prior_lo = min(float(x) for x in lows[-21:-1])
    is_breakout = (last > prior_hi or last < prior_lo) and (vol_ratio is None or vol_ratio >= 1.2)

    if atr_pct >= 3.0:
        regime = "HIGH_VOLATILITY"
    elif is_breakout:
        regime = "BREAKOUT"
    elif atr_pctl is not None and atr_pctl >= 90.0:
        regime = "HIGH_VOLATILITY"
    elif (adx is not None and adx >= 25.0) or (
        e20_s[-1] is not None and e50_s[-1] is not None and abs(e20_s[-1] - e50_s[-1]) / last * 100.0 >= 0.65
    ):
        regime = "TRENDING"
    elif (adx is not None and adx < 16.0 and atr_pct < 1.2) or (
        e20_s[-1] is not None and e50_s[-1] is not None and abs(e20_s[-1] - e50_s[-1]) / last * 100.0 < 0.25 and atr_pct < 1.2
    ):
        regime = "CHOPPY"
    elif atr_pct < 0.45 or (atr_pctl is not None and atr_pctl <= 15.0):
        regime = "LOW_VOLATILITY"
    else:
        regime = "RANGING"

    return {
        "regime": regime,
        "atr_pct": atr_pct,
        "atr_percentile": atr_pctl,
        "adx14": adx,
        "bb_width_pct": bbw,
        "ema20_slope_pct": e20_slope,
        "vol_ratio": vol_ratio,
        "vwap_dev_pct": vwap_dev,
    }


def detect_regime(closes: Sequence[float], highs: Sequence[float], lows: Sequence[float]) -> str:
    return str(analyze_regime_details(closes, highs, lows)["regime"])


def _find_recent_swing(highs: Sequence[float], lows: Sequence[float], direction: str, entry: float, left: int = 2, right: int = 2, lookback: int = 40) -> Optional[float]:
    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return None
    hi_end = n - right
    lo_start = max(left, n - lookback)
    if direction == "LONG":
        for i in range(hi_end - 1, lo_start - 1, -1):
            lvl = float(lows[i])
            if 0 < lvl < entry and all(lvl <= float(lows[j]) for j in range(i - left, i + right + 1) if j != i):
                return lvl
        tail = [float(x) for x in lows[max(0, n - 12) : n] if 0 < float(x) < entry]
        return min(tail) if tail else None
    for i in range(hi_end - 1, lo_start - 1, -1):
        lvl = float(highs[i])
        if lvl > entry and all(lvl >= float(highs[j]) for j in range(i - left, i + right + 1) if j != i):
            return lvl
    tail = [float(x) for x in highs[max(0, n - 12) : n] if float(x) > entry]
    return max(tail) if tail else None


def _round_step_for_price(price: float) -> float:
    p = abs(float(price))
    if p >= 10000:
        return 1000.0
    if p >= 1000:
        return 100.0
    if p >= 100:
        return 10.0
    if p >= 10:
        return 1.0
    if p >= 1:
        return 0.5
    return 0.0


def nudge_off_round_number(sl: float, direction: str, atr: float, ref_price: float) -> Tuple[float, bool]:
    step = _round_step_for_price(ref_price)
    if step <= 0:
        return sl, False
    nearest = round(sl / step) * step
    proximity = max(atr * 0.12, step * 0.05)
    if abs(sl - nearest) > proximity:
        return sl, False
    offset = max(atr * 0.15, step * 0.06, abs(ref_price) * 0.0006)
    if direction == "LONG":
        nudged = nearest - offset
        return (nudged if nudged < sl else sl - offset * 0.5), True
    nudged = nearest + offset
    return (nudged if nudged > sl else sl + offset * 0.5), True


def _compute_breakeven_win_rate_pct(rr: float, effective_tax_frac: float = 0.0) -> Optional[float]:
    if not math.isfinite(rr) or rr <= 0:
        return None
    net_reward = rr * (1.0 - max(0.0, min(0.95, effective_tax_frac)))
    if net_reward <= 0:
        return None
    return round((1.0 / (1.0 + net_reward)) * 100.0, 1)


def _compute_trade_quality_score(
    *,
    regime: str,
    rr1: float,
    net_rr1: float,
    req_min_rr: float,
    has_structure: bool,
    noise_floor_applied: bool,
    vol_ratio: Optional[float],
    htf_trend: Optional[str],
    direction: str,
    news_sentiment: Optional[str],
    event_action: Optional[str],
    valid_qs: bool = False,
) -> Dict[str, Any]:
    """Auditable 0-100 structural quality score (NOT a win probability)."""
    factors: Dict[str, int] = {}
    pos: List[str] = []
    neg: List[str] = []
    missing: List[str] = []

    # Structure (0-25)
    if has_structure:
        s_pts = 20 if noise_floor_applied else 25
        (pos if not noise_floor_applied else neg).append(
            "Clean swing/OB structural invalidation" if not noise_floor_applied else "Tight structural stop required ATR noise-floor widening"
        )
    else:
        s_pts = 10
        missing.append("No confirmed swing/OB anchor (ATR fallback used)")
    factors["structure"] = s_pts

    # Net R:R (0-25)
    if net_rr1 >= req_min_rr + 0.5:
        r_pts = 25; pos.append(f"Strong net R:R ({net_rr1:.2f}R)")
    elif net_rr1 >= req_min_rr:
        r_pts = 18; pos.append(f"Net R:R clears guardrail ({net_rr1:.2f}R)")
    else:
        r_pts = 0; neg.append(f"Net R:R ({net_rr1:.2f}R) below minimum {req_min_rr:.2f}R")
    factors["net_rr"] = r_pts

    # Regime (0-20)
    if regime == "TRENDING":
        g_pts = 20; pos.append("Trending regime supports continuation")
    elif regime == "BREAKOUT":
        g_pts = 18; pos.append("Breakout beyond prior 20-bar range")
    elif regime in ("RANGING", "LOW_VOLATILITY"):
        g_pts = 12
    elif regime == "HIGH_VOLATILITY":
        g_pts = 8; neg.append("High volatility requires reduced sizing")
    elif regime in ("CHOPPY", "EVENT_DRIVEN", "EVENT_BLACKOUT"):
        g_pts = 0; neg.append(f"Unsuitable regime: {regime}")
    else:
        g_pts = 10; missing.append("Insufficient bars for full regime detection")
    factors["regime"] = g_pts

    # Volume (0-10)
    if vol_ratio is None:
        v_pts = 5; missing.append("Volume ratio unavailable")
    elif vol_ratio >= 1.25:
        v_pts = 10; pos.append(f"Volume expansion ({vol_ratio:.2f}x median)")
    else:
        v_pts = 4; neg.append(f"Muted volume ({vol_ratio:.2f}x median)")
    factors["volume"] = v_pts

    # HTF alignment (0-10)
    htf_u = str(htf_trend or "").strip().upper()
    if not htf_u or htf_u == "UNKNOWN":
        h_pts = 5; missing.append("Higher-timeframe trend not supplied")
    elif (direction == "LONG" and htf_u == "BULLISH") or (direction == "SHORT" and htf_u == "BEARISH"):
        h_pts = 10; pos.append(f"Aligned with HTF {htf_u}")
    elif htf_u == "SIDEWAYS":
        h_pts = 5
    else:
        h_pts = 0; neg.append(f"Counter-trend vs HTF {htf_u}")
    factors["htf_alignment"] = h_pts

    # News/Event context (0-10)
    ns_u = str(news_sentiment or "").upper()
    ea_u = str(event_action or "").upper()
    if ea_u in ("EVENT_BLACKOUT", "NO_NEW_TRADE"):
        n_pts = 0; neg.append(f"Event risk gate active ({ea_u})")
    elif ea_u == "REDUCED_RISK":
        n_pts = 3; neg.append("High-impact event window (REDUCED_RISK)")
    elif ea_u == "DATA_UNAVAILABLE" or not ns_u or ns_u == "UNKNOWN":
        n_pts = 5; missing.append("News/calendar data unavailable")
    elif (direction == "LONG" and ns_u == "BEARISH") or (direction == "SHORT" and ns_u == "BULLISH"):
        n_pts = 2; neg.append(f"Headline sentiment ({ns_u}) opposes {direction}")
    elif (direction == "LONG" and ns_u == "BULLISH") or (direction == "SHORT" and ns_u == "BEARISH"):
        n_pts = 9; pos.append(f"Headline sentiment ({ns_u}) aligns (informational only)")
    else:
        n_pts = 6
    factors["news_context"] = n_pts

    total = max(0, min(100, sum(factors.values())))
    if not valid_qs:
        return {
            "score": total,
            "label": "not validated",
            "status": "not validated",
            "validated": False,
            "is_win_probability": False,
            "factors": factors,
            "positive_factors": pos,
            "negative_factors": neg,
            "missing_data": missing,
        }
    return {
        "score": total,
        "label": "STRONG" if total >= 75 else ("MODERATE" if total >= 55 else "WEAK"),
        "status": "VALIDATED",
        "validated": True,
        "is_win_probability": False,
        "factors": factors,
        "positive_factors": pos,
        "negative_factors": neg,
        "missing_data": missing,
    }


def build_dynamic_sl_tp_plan(
    *,
    market: str,
    symbol: str,
    direction: str,
    entry: float,
    highs: Sequence[float] = (),
    lows: Sequence[float] = (),
    closes: Sequence[float] = (),
    volumes: Sequence[float] = (),
    atr_override: Optional[float] = None,
    ob_low: Optional[float] = None,
    ob_high: Optional[float] = None,
    sr_supports: Sequence[float] = (),
    sr_resistances: Sequence[float] = (),
    liquidity_levels: Sequence[float] = (),
    pdh: Optional[float] = None,
    pdl: Optional[float] = None,
    pwh: Optional[float] = None,
    pwl: Optional[float] = None,
    vwap: Optional[float] = None,
    opening_range: Optional[Tuple[float, float]] = None,
    htf_trend: Optional[str] = None,
    capital_inr: float = 100000.0,
    risk_pct: float = 0.5,
    leverage: float = 1.0,
    strategy_mode: str = "INTRADAY",
    min_rr: Optional[float] = None,
    mode: str = "HYBRID",
    trail_mode: str = "ATR",
    scale_out_tp1_pct: int = 50,
    regime_override: Optional[str] = None,
    event_risk: Optional[str] = None,
    news_context: Optional[Dict[str, Any]] = None,
    estimated_roundtrip_bps: Optional[float] = None,
    enforce_net_rr_gate: bool = True,
    fx_rate_to_inr: Optional[float] = None,
    tax_fy: str = DEFAULT_TAX_FY,
    timeframe: str = "1h",
    signal_direction: Optional[str] = None,
    current_price: Optional[float] = None,
    last_candle_ts: Optional[str] = None,
    max_age_sec: Optional[float] = None,
    enforce_expiry: bool = False,
    now_utc: Optional[Any] = None,
    max_sl_atr: Optional[float] = None,
    max_entry_ext_atr: Optional[float] = 1.0,
    require_retest: bool = False,
    actual_fill_price: Optional[float] = None,
    execution_mode: str = "TAKER",
    strategy: Optional[str] = None,
    enforce_backtest_edge_veto: bool = True,
    require_news_feed: bool = False,
    rules_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a complete auditable SL/TP, sizing, tax-BE%, news-risk, and quality plan."""
    calculated_at = datetime.now(timezone.utc).isoformat()
    rules = get_rule_switches(rules_override)
    mkt = normalize_market(market)
    profile = MARKET_PROFILES[mkt]
    dir_u = normalize_direction(direction) or str(direction or "").strip().upper()
    tf_clean = str(timeframe or "1h").strip().lower()

    mode_u = str(mode or "HYBRID").strip().upper()
    if mode_u not in ("HYBRID", "STRUCTURE_ATR", "ATR_ONLY", "STRUCTURE_ONLY"):
        mode_u = "HYBRID"
    mode_forced_hybrid = False
    if bool(rules.get("force_hybrid_stop_mode", True)) and mode_u == "STRUCTURE_ONLY":
        mode_u = "HYBRID"
        mode_forced_hybrid = True
    effective_mode = "HYBRID" if mode_u == "STRUCTURE_ATR" else mode_u

    trail_u = str(trail_mode or "ATR").strip().upper()
    if trail_u not in ("ATR", "STRUCTURE", "EMA20"):
        trail_u = "ATR"
    strat_u = str(strategy_mode or "INTRADAY").strip().upper()

    req_min_rr = float(min_rr) if (min_rr is not None and float(min_rr) > 0) else (
        2.0 if strat_u == "COMBINED" else profile.default_min_rr
    )
    req_min_rr = max(1.5, req_min_rr)

    entry_f = float(entry or 0.0)
    warnings: List[str] = []
    blockers: List[str] = []
    evidence: List[str] = []
    if mode_forced_hybrid:
        warnings.append("STRUCTURE_ONLY stop automatically switched to HYBRID (force_hybrid_stop_mode=true).")

    # Rule: turn off 15m signals behind config switch
    tf_15m_blocked = False
    if bool(rules.get("disable_15m_signals", True)) and tf_clean == "15m":
        tf_15m_blocked = True
        blockers.append("TIMEFRAME_15M_DISABLED: 15m signals are turned off (rule_switches.disable_15m_signals=true).")

    # Rule: NSE cash stocks disallow overnight SHORT ("futures only")
    trade_eligibility = "cash_or_futures"
    futures_only_blocked = False
    if (
        bool(rules.get("nse_cash_no_overnight_short", True))
        and mkt == "NSE_EQUITY"
        and dir_u == "SHORT"
        and strat_u != "INTRADAY_MIS"
    ):
        trade_eligibility = "futures only"
        futures_only_blocked = True
        blockers.append("FUTURES_ONLY: NSE cash stocks do not allow overnight SHORT (futures only).")

    if dir_u not in ("LONG", "SHORT") or not math.isfinite(entry_f) or entry_f <= 0:
        reason = "Direction must be LONG/SHORT and entry must be positive."
        return {
            "verdict": "NO_TRADE",
            "block_reason": "INVALID_TRADE_PLAN",
            "signal_decision": "INVALID_TRADE_PLAN",
            "invalidation_reason": reason,
            "signal_id": "",
            "calculated_at": calculated_at,
            "last_candle_ts": last_candle_ts,
            "calculation_version": CALCULATION_VERSION,
            "market": mkt,
            "symbol": str(symbol or "").upper(),
            "direction": dir_u,
            "mode": mode_u,
            "blockers": [reason],
            "warnings": warnings,
            "paper_only": True,
        }

    # News & Economic Event Risk context (never widens SL, never boosts size)
    ev_obj = (news_context or {}).get("event_risk") if isinstance(news_context, dict) else None
    ev_action = str(
        ev_obj.get("action")
        if isinstance(ev_obj, dict)
        else (event_risk or "")
    ).strip().upper() or "DATA_UNAVAILABLE"
    cal_source = str(ev_obj.get("calendar_source") or "").strip().upper() if isinstance(ev_obj, dict) else ""
    news_status = str((news_context or {}).get("status") or "DATA_UNAVAILABLE").strip().upper() if isinstance(news_context, dict) else "DATA_UNAVAILABLE"
    news_sent = str((news_context or {}).get("sentiment") or "UNKNOWN").strip().upper() if isinstance(news_context, dict) else "UNKNOWN"
    news_feed_missing = (
        (not isinstance(news_context, dict))
        or news_status == "DATA_UNAVAILABLE"
        or ev_action == "DATA_UNAVAILABLE"
        or cal_source == "DATA_UNAVAILABLE"
    )
    news_feed_blocked = False
    if ev_action == "EVENT_BLACKOUT":
        blockers.append("EVENT_BLACKOUT: High-impact/critical event window active — stand aside.")
    elif ev_action == "NO_NEW_TRADE":
        blockers.append("NO_NEW_TRADE: Event window forbids new paper entries.")
    elif ev_action == "HIGH_RISK_EVENT":
        blockers.append("HIGH_RISK_EVENT: High-impact event active — stand aside.")
    elif ev_action == "REDUCED_RISK":
        warnings.append("Event risk is REDUCED_RISK: risk budget halved (SL never widened).")
    elif require_news_feed and news_feed_missing:
        news_feed_blocked = True
        blockers.append("NEWS_FEED_UNAVAILABLE: News/event calendar feed failed to load — trade blocked (fail-closed).")
    elif ev_action == "DATA_UNAVAILABLE" and news_context is not None:
        warnings.append("News/event feed unavailable; continuing on validated price structure only.")

    # Verified chart-parity backtest edge gate (veto negative expectancy setups with N >= 30)
    strat_u = str(strategy or "").strip().upper()
    backtest_edge = get_chart_backtest_edge(mkt, tf_clean, strat_u) if strat_u else None
    backtest_edge_blocked = False
    if enforce_backtest_edge_veto and backtest_edge and backtest_edge.get("veto_no_trade"):
        backtest_edge_blocked = True
        blockers.append(
            f"NEGATIVE_BACKTEST_EDGE: {mkt} {tf_clean.upper()} {strat_u} replay "
            f"ExpR {float(backtest_edge['expectancy_r']):+.3f}R (N={backtest_edge['n']}, "
            f"PF {backtest_edge.get('profit_factor')}, {backtest_edge.get('total_cost_bps_rt')} bps RT, "
            f"{backtest_edge.get('period')}) — NO_TRADE."
        )

    atr = float(atr_override) if (atr_override is not None and float(atr_override) > 0) else calc_atr14(highs, lows, closes, 14)
    if not math.isfinite(atr) or atr <= 0:
        atr = entry_f * 0.005
        warnings.append("ATR(14) unavailable from bars; fell back to conservative 0.5% volatility proxy.")

    regime_details = analyze_regime_details(
        closes, highs, lows,
        volumes=volumes,
        vwap=vwap,
        event_risk_action=ev_action if ev_action in ("EVENT_BLACKOUT", "NO_NEW_TRADE") else None,
    )
    regime = str(regime_override or "").strip().upper() if regime_override else regime_details["regime"]
    if ev_action in ("EVENT_BLACKOUT", "NO_NEW_TRADE", "HIGH_RISK_EVENT"):
        regime = "EVENT_DRIVEN"
    if regime == "CHOPPY":
        blockers.append("NO_TRADE: CHOPPY_MARKET — market regime is CHOPPY; stand aside.")

    # ── 1. Dynamic Stop Loss ──────────────────────────────────────────────────
    sl_buf = atr * profile.sl_atr_buffer
    swing_anchor = _find_recent_swing(highs, lows, dir_u, entry_f)
    ob_anchor: Optional[float] = None
    if dir_u == "LONG" and ob_low is not None and 0 < float(ob_low) < entry_f:
        ob_anchor = float(ob_low)
    elif dir_u == "SHORT" and ob_high is not None and float(ob_high) > entry_f:
        ob_anchor = float(ob_high)

    has_structure = (ob_anchor is not None) or (swing_anchor is not None)
    noise_floor_applied = False
    atr_buffer_applied = 0.0
    adjustments: List[str] = []
    if effective_mode == "ATR_ONLY":
        sl_raw = (entry_f - atr * profile.fallback_sl_atr) if dir_u == "LONG" else (entry_f + atr * profile.fallback_sl_atr)
        sl_basis = f"ATR_ONLY ({profile.fallback_sl_atr:.2f}×ATR)"
        structural_ref = "ATR_ONLY"
        has_structure = False
    else:
        anchor = ob_anchor if ob_anchor is not None else swing_anchor
        anchor_name = "OB" if ob_anchor is not None else "Swing"
        if anchor is not None:
            sl_raw = (anchor - sl_buf) if dir_u == "LONG" else (anchor + sl_buf)
            sl_basis = f"{anchor_name} {'low' if dir_u == 'LONG' else 'high'} {'-' if dir_u == 'LONG' else '+'} {profile.sl_atr_buffer:.2f}×ATR"
            structural_ref = f"{anchor_name.upper()}_{'LOW' if dir_u == 'LONG' else 'HIGH'}:{round_price(anchor, entry_f)}"
            atr_buffer_applied = round_price(sl_buf, entry_f)
        else:
            sl_raw = (entry_f - atr * profile.fallback_sl_atr) if dir_u == "LONG" else (entry_f + atr * profile.fallback_sl_atr)
            sl_basis = f"ATR fallback ({profile.fallback_sl_atr:.2f}×ATR — no swing found)"
            structural_ref = "ATR_FALLBACK"

        if effective_mode == "HYBRID":
            min_dist = atr * profile.min_sl_atr
            if abs(entry_f - sl_raw) < min_dist:
                sl_raw = (entry_f - min_dist) if dir_u == "LONG" else (entry_f + min_dist)
                noise_floor_applied = True
                adjustments.append("NOISE_FLOOR")
                sl_basis += f" → widened to {profile.min_sl_atr:.2f}×ATR noise floor"
                evidence.append(f"Tiny structural stop widened to {profile.min_sl_atr:.2f}×ATR noise floor; size recalculated to preserve risk.")

    round_nudge_applied = False
    if profile.round_nudge:
        sl_raw, round_nudge_applied = nudge_off_round_number(sl_raw, dir_u, atr, entry_f)
        if round_nudge_applied:
            adjustments.append("ROUND_NUMBER_NUDGE")
            sl_basis += " + round-lvl nudge"
            evidence.append("SL nudged past psychological round number to reduce stop-hunt clustering.")

    sl = round_price(max(1e-8, sl_raw), entry_f)
    risk_per_unit = abs(entry_f - sl)
    if risk_per_unit <= 0 or (dir_u == "LONG" and sl >= entry_f) or (dir_u == "SHORT" and sl <= entry_f):
        blockers.append("Stop Loss geometry invalid relative to entry.")
        risk_per_unit = max(atr, entry_f * 0.002)

    eff_max_sl_atr = float(max_sl_atr) if (max_sl_atr is not None and float(max_sl_atr) > 0) else profile.max_sl_atr
    sl_atr_distance = round(risk_per_unit / atr, 2) if atr > 0 else 0.0
    sl_pct_distance = round((risk_per_unit / entry_f) * 100.0, 3) if entry_f > 0 else 0.0
    stop_too_large = risk_per_unit > (atr * eff_max_sl_atr + 1e-9)
    if stop_too_large:
        blockers.append(
            f"STOP_DISTANCE_TOO_LARGE: SL distance {sl_atr_distance:.2f}×ATR exceeds cap {eff_max_sl_atr:.2f}×ATR — never force trade."
        )

    # Leverage honesty (never claim stop guarantees liquidation protection)
    lev = max(1.0, float(leverage or 1.0))
    liquidation_assessment = "NOT_APPLICABLE_SPOT"
    if mkt == "CRYPTO" and lev > 1.0:
        liquidation_assessment = "ESTIMATED_ONLY_UNVERIFIED_EXCHANGE_TIER"
        approx_liq_dist = entry_f * (0.90 / lev)
        if risk_per_unit > approx_liq_dist * 0.75:
            blockers.append(
                f"LIQUIDATION_PROXIMITY_FAIL: SL ({risk_per_unit / entry_f * 100:.2f}%) exceeds 75% of approx isolated liquidation distance ({approx_liq_dist / entry_f * 100:.2f}%) at {lev:.1f}× leverage."
            )
        warnings.append(
            f"Leverage {lev:.1f}×: exchange maintenance margin/tier specs unavailable — SL does NOT guarantee protection against liquidation."
        )

    if profile.gap_risk_note:
        warnings.append("Overnight/session gaps can fill past SL worse than planned.")
    if pdh and pdl:
        evidence.append(f"PDH/PDL reference: {round_price(pdh, entry_f)} / {round_price(pdl, entry_f)}.")
    if pwh and pwl:
        evidence.append(f"PWH/PWL reference: {round_price(pwh, entry_f)} / {round_price(pwl, entry_f)}.")
    if mkt == "INDEX_FUTURES" and vwap and vwap > 0:
        evidence.append(f"Session VWAP reference: {round_price(vwap, entry_f)}.")
    if mkt == "INDEX_FUTURES" and opening_range and len(opening_range) == 2:
        evidence.append(f"Opening range reference: {round_price(opening_range[0], entry_f)}–{round_price(opening_range[1], entry_f)}.")

    # ── 2. Dynamic Take Profits (Front-Run S/R + PDH/PDL/PWH/PWL + ATR Cap) ───
    extra_res = [float(x) for x in (pdh, pwh) if x is not None and float(x) > entry_f]
    extra_sup = [float(x) for x in (pdl, pwl) if x is not None and 0 < float(x) < entry_f]
    front_run_buf = max(atr * profile.front_run_atr, entry_f * 0.001)
    if dir_u == "LONG":
        opp_raw = sorted({float(x) for x in list(sr_resistances) + list(liquidity_levels) + extra_res if float(x) > entry_f})
        opp_front = [round_price(x - front_run_buf, entry_f) for x in opp_raw if (x - front_run_buf) > entry_f]
    else:
        opp_raw = sorted({float(x) for x in list(sr_supports) + list(liquidity_levels) + extra_sup if 0 < float(x) < entry_f}, reverse=True)
        opp_front = [round_price(x + front_run_buf, entry_f) for x in opp_raw if 0 < (x + front_run_buf) < entry_f]

    nearest_opp_raw = opp_raw[0] if opp_raw else None
    nearest_opp_front = opp_front[0] if opp_front else None
    tp_capped = False
    opposing_blocked = False

    min_tp1_dist = risk_per_unit * req_min_rr
    max_tp1_dist = max(min_tp1_dist, risk_per_unit * 2.0 if effective_mode == "ATR_ONLY" else 0.0, atr * profile.max_tp1_atr)

    if nearest_opp_front is not None:
        avail_dist = abs(nearest_opp_front - entry_f)
        avail_rr = avail_dist / risk_per_unit if risk_per_unit > 0 else 0.0
        if avail_rr + 1e-9 < req_min_rr:
            opposing_blocked = True
            blockers.append(
                f"OPPOSING_LEVEL_TOO_CLOSE: Front-run opposing level {nearest_opp_front} leaves only {avail_rr:.2f}R (< {req_min_rr:.2f}R minimum)."
            )
            tp1 = nearest_opp_front
        elif avail_dist <= max_tp1_dist:
            tp1 = nearest_opp_front
            evidence.append(f"TP1 front-runs opposing level {round_price(nearest_opp_raw, entry_f)} by {round_price(front_run_buf, entry_f)}.")
        else:
            tp1_dist = min(risk_per_unit * 2.0, max_tp1_dist)
            tp1 = round_price((entry_f + tp1_dist) if dir_u == "LONG" else max(1e-8, entry_f - tp1_dist), entry_f)
            tp_capped = True
            evidence.append(f"Far opposing level {round_price(nearest_opp_raw, entry_f)} exceeded {profile.max_tp1_atr:.2f}×ATR cap; TP1 scaled to {round_price(tp1, entry_f)}.")
    else:
        tp1_mult = max(req_min_rr, 2.0)
        tp1_dist = min(risk_per_unit * tp1_mult, max_tp1_dist)
        tp1 = round_price((entry_f + tp1_dist) if dir_u == "LONG" else max(1e-8, entry_f - tp1_dist), entry_f)

    rr1 = round(abs(tp1 - entry_f) / risk_per_unit, 2) if risk_per_unit > 0 else 0.0

    if dir_u == "LONG":
        beyond_tp1 = [x for x in opp_front if x > tp1 + risk_per_unit * 0.25]
        tp2 = beyond_tp1[0] if beyond_tp1 else round_price(entry_f + risk_per_unit * max(2.0, rr1 + 0.5), entry_f)
        if tp2 <= tp1:
            tp2 = round_price(tp1 + risk_per_unit * 0.5, entry_f)
        beyond_tp2 = [x for x in beyond_tp1 if x > tp2 + risk_per_unit * 0.25]
        tp3 = beyond_tp2[0] if beyond_tp2 else round_price(entry_f + risk_per_unit * max(3.0, (tp2 - entry_f) / risk_per_unit + 1.0), entry_f)
        if tp3 <= tp2:
            tp3 = round_price(tp2 + risk_per_unit * 1.0, entry_f)
    else:
        beyond_tp1 = [x for x in opp_front if x < tp1 - risk_per_unit * 0.25]
        tp2 = beyond_tp1[0] if beyond_tp1 else round_price(max(1e-8, entry_f - risk_per_unit * max(2.0, rr1 + 0.5)), entry_f)
        if tp2 >= tp1:
            tp2 = round_price(max(1e-8, tp1 - risk_per_unit * 0.5), entry_f)
        beyond_tp2 = [x for x in beyond_tp1 if x < tp2 - risk_per_unit * 0.25]
        tp3 = beyond_tp2[0] if beyond_tp2 else round_price(max(1e-8, entry_f - risk_per_unit * max(3.0, (entry_f - tp2) / risk_per_unit + 1.0)), entry_f)
        if tp3 >= tp2:
            tp3 = round_price(max(1e-8, tp2 - risk_per_unit * 1.0), entry_f)

    rr2 = round(abs(tp2 - entry_f) / risk_per_unit, 2) if risk_per_unit > 0 else 0.0
    rr3 = round(abs(tp3 - entry_f) / risk_per_unit, 2) if risk_per_unit > 0 else 0.0

    # ── 3. Risk-Based Decimal Sizing & Cost/Tax Honesty ───────────────────────
    cap_dec = quantize_inr(to_decimal(capital_inr))
    base_risk_clamped = max(0.0, min(1.0, float(risk_pct or 0.5)))
    if ev_action == "REDUCED_RISK":
        base_risk_clamped = round(base_risk_clamped * 0.5, 4)
    risk_cfg = compute_risk_pct(
        base_risk_pct=base_risk_clamped,
        regime=regime if regime not in ("UNKNOWN", "EVENT_DRIVEN") else None,
        max_risk_pct=1.0,
    )
    eff_risk_pct = risk_cfg["risk_pct"]
    risk_amt_inr = quantize_inr(cap_dec * to_decimal(eff_risk_pct) / Decimal("100"))

    cost_hint = "FUTURES" if mkt == "INDEX_FUTURES" else mkt
    bt_cost = compute_roundtrip_cost_breakdown(symbol or mkt, market_hint=cost_hint)
    spec = bt_cost["spec"]
    use_bt_cost = bool(rules.get("use_backtest_cost_model", True))
    exec_mode_u = str(execution_mode or "TAKER").strip().upper()
    if exec_mode_u not in ("TAKER", "MAKER_LIMIT"):
        exec_mode_u = "TAKER"
    maker_crypto_bps = 8.0
    if estimated_roundtrip_bps is not None:
        roundtrip_bps = float(estimated_roundtrip_bps)
        cost_model_tag = "CALLER_OVERRIDE"
    elif exec_mode_u == "MAKER_LIMIT" and mkt == "CRYPTO":
        roundtrip_bps = maker_crypto_bps
        cost_model_tag = "CRYPTO_MAKER_LIMIT_EST"
        warnings.append(
            "MAKER_LIMIT (8.0 bps RT) assumes resting limit fills on both legs; unfilled orders and adverse selection are not guaranteed."
        )
    elif use_bt_cost:
        roundtrip_bps = float(bt_cost["total_bps_rt"])
        cost_model_tag = str(bt_cost["cost_source"])
    else:
        spec_rt_bps = float((spec.default_spread_bps + spec.default_slippage_bps + spec.taker_fee_bps_per_side) * Decimal("2"))
        roundtrip_bps = max(spec_rt_bps, float(profile.roundtrip_cost_bps or 0.0))
        cost_model_tag = "LEGACY_PROFILE"
    rt_cost_frac = roundtrip_bps / 10000.0
    cost_per_unit_rt_pre = (entry_f * rt_cost_frac) if entry_f > 0 else 0.0
    true_be_offset = round_price(cost_per_unit_rt_pre, entry_f) if cost_per_unit_rt_pre > 0 else 0.0
    cost_r = round((rt_cost_frac * entry_f) / risk_per_unit, 4) if risk_per_unit > 0 else 999.0
    fee_drag_r = round(cost_r, 3)

    max_cost_r = float(rules.get("max_cost_r", 0.2))
    cost_filter_enabled = bool(rules.get("cost_filter_enabled", True))
    cost_r_blocked = False
    stop_too_tight_for_fees = False
    if cost_filter_enabled and cost_r > max_cost_r + 1e-12:
        cost_r_blocked = True
        blockers.append(
            f"COST_R_EXCEEDS_MAX: cost_R={cost_r:.3f} > {max_cost_r:.2f} "
            f"(round-trip cost {roundtrip_bps:.2f} bps × entry / |entry - SL|)."
        )
    elif (not cost_filter_enabled) and enforce_net_rr_gate:
        min_sl_cost_dist = cost_per_unit_rt_pre * float(profile.min_sl_cost_mult or 0.0)
        if min_sl_cost_dist > 0 and risk_per_unit + 1e-12 < min_sl_cost_dist:
            stop_too_tight_for_fees = True
            blockers.append(
                f"STOP_TOO_TIGHT_FOR_FEES: SL distance {sl_pct_distance:.3f}% is narrower than {profile.min_sl_cost_mult:.1f}× est. {roundtrip_bps:.1f} bps roundtrip cost (fee drag {fee_drag_r:.2f}R)."
            )

    # Check R:R again at actual/simulated fill price (below min_fill_rr = NO_TRADE)
    if actual_fill_price is not None and float(actual_fill_price) > 0:
        entry_fill_px = float(actual_fill_price)
        fill_source = "ACTUAL_FILL"
        fill_timestamp = calculated_at
    else:
        sim_in = simulate_realistic_fill(dir_u, entry_f, spec=spec, is_entry=True, symbol=symbol)
        entry_fill_px = float(sim_in["fill_price"]) if float(sim_in.get("fill_price") or 0) > 0 else 0.0
        fill_source = str(sim_in.get("quote_mode") or "ESTIMATED_SPREAD")
        fill_timestamp = str(sim_in.get("timestamp_utc") or calculated_at)
    fill_dev_pct = (abs(entry_fill_px - entry_f) / entry_f) if (entry_f > 0 and entry_fill_px > 0) else 1.0
    stale_fill_blocked = False
    fill_rr_blocked = False
    min_fill_rr = float(rules.get("min_fill_rr", 1.5))
    if entry_fill_px <= 0 or fill_dev_pct > 0.02:
        stale_fill_blocked = True
        rr_at_fill = None
        blockers.append(
            f"STALE_PRICE: fill price {round_price(entry_fill_px, entry_f)} deviates {fill_dev_pct * 100.0:.2f}% "
            f"from entry {round_price(entry_f, entry_f)} (source={fill_source}, ts={fill_timestamp})."
        )
    else:
        risk_at_fill = (entry_fill_px - sl) if dir_u == "LONG" else (sl - entry_fill_px)
        reward_at_fill = (tp1 - entry_fill_px) if dir_u == "LONG" else (entry_fill_px - tp1)
        rr_at_fill = round(reward_at_fill / risk_at_fill, 2) if risk_at_fill > 0 else 0.0
        if bool(rules.get("enforce_fill_rr_gate", True)) and rr_at_fill + 1e-9 < min_fill_rr:
            fill_rr_blocked = True
            blockers.append(
                f"FILL_RR_BELOW_MIN: R:R at fill price {round_price(entry_fill_px, entry_f)} is {rr_at_fill:.2f} (< {min_fill_rr:.2f} minimum)."
            )

    fx_used: Optional[float] = None
    fx_source = "UNAVAILABLE"
    if mkt == "FOREX":
        fx_pos = calculate_forex_position(
            symbol=symbol or "EUR/USD", entry=entry_f, sl=sl,
            account_balance=float(cap_dec), risk_pct=eff_risk_pct / 100.0,
        )
        qty: float = float(fx_pos["lot_size"])
        qty_unit = "lots"
        notional = entry_f * qty * 1000.0
        fx_source = "CACHED_OR_FX_TABLE"
    elif mkt in ("CRYPTO", "COMMODITY"):
        quote_ccy = "USDT" if mkt == "CRYPTO" else "USD"
        fx_used = float(fx_rate_to_inr) if (fx_rate_to_inr is not None and float(fx_rate_to_inr) > 0) else None
        fx_source = "CALLER_PROVIDED" if fx_used else "UNAVAILABLE"
        if fx_used is None:
            try:
                from agents.execution.currency import FXRateService

                fx_rec = FXRateService.get_instance().get_fx_rate(quote_ccy, "INR", allow_stale=True)
                if fx_rec and fx_rec.rate > 0:
                    fx_used = float(fx_rec.rate)
                    fx_source = str(fx_rec.source)
            except Exception:
                fx_used = None
        if fx_used and fx_used > 0 and risk_per_unit > 0:
            risk_amt_quote = risk_amt_inr / to_decimal(fx_used)
            raw_qty = risk_amt_quote / to_decimal(risk_per_unit)
            qty = float(raw_qty.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)) if mkt == "CRYPTO" else float(raw_qty.to_integral_value(rounding=ROUND_DOWN))
            qty_unit = "units"
            notional = entry_f * qty
        else:
            qty, qty_unit, notional = 0.0, "units", 0.0
            warnings.append(f"{quote_ccy}/INR FX rate unavailable; qty withheld instead of mixing INR and {quote_ccy}.")
    else:
        qty = float(int(calculate_position_size(capital=float(cap_dec), risk_pct=eff_risk_pct, entry=entry_f, stop_loss=sl)))
        qty_unit = "units"
        notional = entry_f * qty
        fx_used = 1.0
        fx_source = "IDENTITY_INR"

    if mkt == "NSE_EQUITY" and qty > 0:
        cost_info = estimate_trade_costs(entry_price=entry_f, exit_price=tp1, quantity=qty, symbol=symbol or "NSE", signal_type=strat_u)
        est_cost = round(float(cost_info["total_cost"]), 2)
        cost_source = cost_info["profile"]
    else:
        est_cost = round(notional * roundtrip_bps / 10000.0, 2) if notional > 0 else 0.0
        cost_source = cost_model_tag

    # Also align dynamic_sl_tp.py's existing cost_source metadata for NSE when caller uses backtest cost model
    if mkt == "NSE_EQUITY" and qty > 0 and use_bt_cost:
        cost_source = cost_model_tag
    cost_per_unit_rt = (entry_f * roundtrip_bps / 10000.0) if entry_f > 0 else 0.0
    net_risk_unit = risk_per_unit + cost_per_unit_rt
    net_reward_unit = max(0.0, abs(tp1 - entry_f) - cost_per_unit_rt)
    net_rr1 = round(net_reward_unit / net_risk_unit, 2) if net_risk_unit > 0 else 0.0

    # Net-of-cost R:R gate
    net_rr_blocked = False
    if enforce_net_rr_gate and not opposing_blocked and net_rr1 + 1e-9 < req_min_rr:
        net_rr_blocked = True
        blockers.append(
            f"NET_RR_BELOW_MIN: Net R:R after est. {roundtrip_bps:.1f} bps costs is {net_rr1:.2f}R (< {req_min_rr:.2f}R minimum; gross {rr1:.2f}R)."
        )

    # Trend stack & EMA50 barrier awareness (advisory — closes counter-trend blind spot without hurting 1H Donchian entries)
    e20_vals = _ema_series(closes, 20)
    e50_vals = _ema_series(closes, 50)
    e20_last = e20_vals[-1] if e20_vals else None
    e50_last = e50_vals[-1] if e50_vals else None
    if e20_last is not None and e50_last is not None:
        if entry_f > e20_last > e50_last:
            trend_stack = "BULLISH_STACK"
        elif entry_f < e20_last < e50_last:
            trend_stack = "BEARISH_STACK"
        else:
            trend_stack = "MIXED"
    else:
        trend_stack = "UNAVAILABLE"
    counter_trend_ema50 = bool(
        e50_last is not None and ((dir_u == "LONG" and entry_f < e50_last) or (dir_u == "SHORT" and entry_f > e50_last))
    )
    tp1_crosses_ema50 = bool(
        e50_last is not None
        and ((dir_u == "LONG" and entry_f < e50_last < tp1) or (dir_u == "SHORT" and entry_f > e50_last > tp1))
    )
    tp2_crosses_ema50 = bool(
        e50_last is not None
        and ((dir_u == "LONG" and entry_f < e50_last < tp2) or (dir_u == "SHORT" and entry_f > e50_last > tp2))
    )
    if counter_trend_ema50:
        warnings.append(
            f"COUNTER_TREND_EMA50: {dir_u} entry {round_price(entry_f, entry_f)} is on the weak side of EMA50 ({round_price(e50_last, entry_f)})."
        )
    if tp1_crosses_ema50 or tp2_crosses_ema50:
        crossed_lbl = "TP1" if tp1_crosses_ema50 else "TP2"
        warnings.append(
            f"EMA50_BARRIER: {crossed_lbl} crosses EMA50 ({round_price(e50_last, entry_f)}) {'resistance' if dir_u == 'LONG' else 'support'}."
        )
    if tf_clean == "4h" and (
        (dir_u == "LONG" and trend_stack == "BEARISH_STACK") or (dir_u == "SHORT" and trend_stack == "BULLISH_STACK")
    ):
        warnings.append(
            f"HTF_4H_STACK_CONFLICT: {dir_u} opposes 4H {trend_stack} (8-pair 1000-bar test: stack filter cut 4H DD 23.7R -> 10.0R, OOS PF 1.54)."
        )
    trend_context = {
        "ema20": round_price(e20_last, entry_f) if e20_last is not None else None,
        "ema50": round_price(e50_last, entry_f) if e50_last is not None else None,
        "trend_stack": trend_stack,
        "counter_trend_ema50": counter_trend_ema50,
        "tp1_crosses_ema50": tp1_crosses_ema50,
        "tp2_crosses_ema50": tp2_crosses_ema50,
        "htf_trend_supplied": str(htf_trend or "").strip().upper() or None,
    }

    # Honest taker vs maker-limit fee impact comparison (Crypto only; fill risk disclosed)
    taker_ref_bps = float(bt_cost["total_bps_rt"]) if mkt == "CRYPTO" else roundtrip_bps
    taker_cpu = (entry_f * taker_ref_bps / 10000.0) if entry_f > 0 else 0.0
    taker_net_rr1 = round(max(0.0, abs(tp1 - entry_f) - taker_cpu) / (risk_per_unit + taker_cpu), 2) if (risk_per_unit + taker_cpu) > 0 else 0.0
    maker_ref_bps = maker_crypto_bps if mkt == "CRYPTO" else roundtrip_bps
    maker_cpu = (entry_f * maker_ref_bps / 10000.0) if entry_f > 0 else 0.0
    maker_cost_r = round(maker_cpu / risk_per_unit, 4) if risk_per_unit > 0 else 999.0
    maker_net_rr1 = round(max(0.0, abs(tp1 - entry_f) - maker_cpu) / (risk_per_unit + maker_cpu), 2) if (risk_per_unit + maker_cpu) > 0 else 0.0
    saved_r_with_maker = round(maker_net_rr1 - taker_net_rr1, 2)
    execution_cost_comparison = {
        "execution_mode": exec_mode_u,
        "taker_rt_bps": round(taker_ref_bps, 2),
        "taker_net_rr1": taker_net_rr1,
        "maker_rt_bps": round(maker_ref_bps, 2),
        "maker_cost_r": maker_cost_r,
        "maker_net_rr1": maker_net_rr1,
        "saved_r_with_maker": saved_r_with_maker,
    }
    if (
        mkt == "CRYPTO"
        and exec_mode_u == "TAKER"
        and (cost_r_blocked or net_rr_blocked)
        and maker_net_rr1 + 1e-9 >= req_min_rr
        and maker_cost_r <= max_cost_r + 1e-12
    ):
        warnings.append(
            f"FEE_SENSITIVE: Blocked at {roundtrip_bps:.1f} bps taker ({net_rr1:.2f}R), clears at {maker_ref_bps:.1f} bps maker limit ({maker_net_rr1:.2f}R, +{saved_r_with_maker:.2f}R) — limit fill not guaranteed."
        )

    fy_bucket = TAX_FY_PROFILES.get(tax_fy) or TAX_FY_PROFILES.get(DEFAULT_TAX_FY) or {}
    if mkt == "CRYPTO":
        vda_cfg = fy_bucket.get("IN_VDA_CRYPTO") or {}
        tax_frac = float(vda_cfg.get("effective_tax_frac", float(INDIA_VDA_EFFECTIVE_TAX)))
        tax_notes: Dict[str, Any] = {
            "regime": "INDIA_VDA",
            "financial_year": tax_fy,
            "source": str(vda_cfg.get("source") or "Income Tax Act Sec 115BBH/194S"),
            "effective_tax_rate_pct": round(tax_frac * 100.0, 2),
            "loss_setoff_allowed": False,
            "tds_sell_pct": float(vda_cfg.get("tds_sell_pct", 1.0)),
            "tds_note": "1% TDS on sell turnover is cash-flow withholding, distinct from final tax liability.",
            "breakeven_win_rate_pre_tax_pct": _compute_breakeven_win_rate_pct(net_rr1 if net_rr1 > 0 else rr1, 0.0),
            "breakeven_win_rate_post_tax_pct": _compute_breakeven_win_rate_pct(rr1, tax_frac),
            "universal_disclaimer": "Illustrative post-tax estimate only; not personal tax advice.",
        }
    else:
        non_vda_cfg = fy_bucket.get("IN_NON_VDA") or {}
        tax_notes = {
            "regime": "STATUTORY_COST_ONLY",
            "financial_year": tax_fy,
            "source": str(non_vda_cfg.get("source") or "Statutory transaction charges profile."),
            "effective_tax_rate_pct": None,
            "note": str(non_vda_cfg.get("note") or "Income tax slab not assumed."),
            "breakeven_win_rate_pre_tax_pct": _compute_breakeven_win_rate_pct(net_rr1 if net_rr1 > 0 else rr1, 0.0),
            "breakeven_win_rate_post_tax_pct": None,
        }

    quality = _compute_trade_quality_score(
        regime=regime, rr1=rr1, net_rr1=net_rr1, req_min_rr=req_min_rr,
        has_structure=has_structure, noise_floor_applied=noise_floor_applied,
        vol_ratio=regime_details.get("vol_ratio"), htf_trend=htf_trend,
        direction=dir_u, news_sentiment=news_sent, event_action=ev_action,
        valid_qs=not bool(rules.get("disable_quality_score_gating", True)),
    )

    eff_max_age_sec: Optional[float] = None
    if max_age_sec is not None and float(max_age_sec) > 0:
        eff_max_age_sec = float(max_age_sec)
    elif enforce_expiry:
        eff_max_age_sec = default_max_signal_age_sec(tf_clean)

    guard = validate_trade_plan(
        dir_u,
        entry_f,
        sl,
        tp1,
        tp2,
        tp3,
        signal_direction=signal_direction,
        current_price=current_price,
        last_candle_ts=last_candle_ts,
        max_age_sec=eff_max_age_sec,
        now_utc=now_utc,
        symbol=symbol,
        timeframe=timeframe,
    )

    entry_ext_atr: Optional[float] = None
    entry_extended = False
    if current_price is not None:
        try:
            cp_f = float(current_price)
        except (TypeError, ValueError):
            cp_f = 0.0
        if math.isfinite(cp_f) and cp_f > 0 and atr > 0:
            ext_dist = (cp_f - entry_f) if dir_u == "LONG" else (entry_f - cp_f)
            entry_ext_atr = round(ext_dist / atr, 2)
            if (
                max_entry_ext_atr is not None
                and float(max_entry_ext_atr) > 0
                and ext_dist > atr * float(max_entry_ext_atr) + 1e-9
            ):
                entry_extended = True
                warnings.append(
                    f"WAIT_FOR_PULLBACK: price {round_price(cp_f, entry_f)} is {entry_ext_atr:.2f}×ATR beyond entry {round_price(entry_f, entry_f)} (max {float(max_entry_ext_atr):.2f}×ATR)."
                )

    scale_pct = max(0, min(90, int(scale_out_tp1_pct)))
    block_reason: Optional[str] = None
    invalidation_reason: Optional[str] = None
    if not guard["valid"]:
        verdict = "NO_TRADE"
        block_reason = guard["status"]
        signal_decision = guard["status"]
        invalidation_reason = guard["reason"]
        blockers.insert(0, f"{guard['status']}: {guard['reason']}")
    elif blockers or rr1 + 1e-9 < req_min_rr:
        verdict = "NO_TRADE"
        signal_decision = "NO_TRADE"
        if stale_fill_blocked:
            block_reason = "STALE_PRICE"
        elif tf_15m_blocked:
            block_reason = "TIMEFRAME_15M_DISABLED"
        elif futures_only_blocked:
            block_reason = "FUTURES_ONLY"
        elif ev_action in ("EVENT_BLACKOUT", "NO_NEW_TRADE", "HIGH_RISK_EVENT"):
            block_reason = f"NEWS_{ev_action}"
        elif backtest_edge_blocked:
            block_reason = "NEGATIVE_BACKTEST_EDGE"
        elif news_feed_blocked:
            block_reason = "NEWS_FEED_UNAVAILABLE"
        elif regime == "CHOPPY":
            block_reason = "CHOPPY_MARKET"
        elif stop_too_large:
            block_reason = "STOP_DISTANCE_TOO_LARGE"
        elif cost_r_blocked:
            block_reason = "COST_R_EXCEEDS_MAX"
        elif stop_too_tight_for_fees:
            block_reason = "STOP_TOO_TIGHT_FOR_FEES"
        elif opposing_blocked:
            block_reason = "OPPOSING_LEVEL_TOO_CLOSE"
        elif fill_rr_blocked:
            block_reason = "FILL_RR_BELOW_MIN"
        elif any("LIQUIDATION_PROXIMITY_FAIL" in b for b in blockers):
            block_reason = "LIQUIDATION_PROXIMITY_FAIL"
        elif regime == "EVENT_DRIVEN":
            block_reason = f"REGIME_{regime}"
        elif net_rr_blocked:
            block_reason = "NET_RR_BELOW_MIN"
        else:
            block_reason = "GUARDRAIL_BLOCK"
        invalidation_reason = " | ".join(dict.fromkeys(blockers)) if blockers else block_reason
    elif entry_extended:
        verdict = "NO_TRADE"
        block_reason = "WAIT_FOR_PULLBACK"
        signal_decision = "WAIT_FOR_PULLBACK"
        invalidation_reason = f"Entry extended {entry_ext_atr:.2f}×ATR beyond planned entry (max {float(max_entry_ext_atr):.2f}×ATR)."
    elif require_retest:
        verdict = "NO_TRADE"
        block_reason = "WAIT_FOR_RETEST"
        signal_decision = "WAIT_FOR_RETEST"
        invalidation_reason = "Retest confirmation required before paper entry."
    else:
        verdict = "APPROVED_PAPER"
        signal_decision = "BUY_SETUP" if dir_u == "LONG" else "SELL_SETUP"

    if verdict == "NO_TRADE" and block_reason in ("STOP_DISTANCE_TOO_LARGE", "CHOPPY_MARKET"):
        explanation = f"NO_TRADE: {block_reason} — {invalidation_reason}"
    elif verdict == "NO_TRADE" and signal_decision in ("WAIT_FOR_PULLBACK", "WAIT_FOR_RETEST", "INVALID_TRADE_PLAN", "SL_HIT", "EXPIRED"):
        explanation = f"{signal_decision}: {invalidation_reason}"
    elif verdict == "NO_TRADE" and blockers:
        explanation = f"NO_TRADE ({block_reason}): {' | '.join(dict.fromkeys(blockers))}"
    else:
        explanation = f"{dir_u} {symbol} validated on {mkt} ({mode_u}): SL {sl} ({sl_basis}), TP1 {tp1} ({rr1:.2f}R gross / {net_rr1:.2f}R net), quality {quality['score']}/100 ({quality['label']})."

    theoretical_qty = qty
    executable_qty = qty if verdict == "APPROVED_PAPER" else 0.0
    qty_withheld_reason = None if verdict == "APPROVED_PAPER" else (block_reason or signal_decision)

    return {
        "verdict": verdict,
        "block_reason": block_reason,
        "signal_decision": signal_decision,
        "invalidation_reason": invalidation_reason,
        "signal_id": guard["signal_id"],
        "calculated_at": calculated_at,
        "last_candle_ts": last_candle_ts,
        "max_age_sec": eff_max_age_sec,
        "calculation_version": CALCULATION_VERSION,
        "market": mkt,
        "symbol": str(symbol or "").upper(),
        "direction": dir_u,
        "mode": mode_u,
        "regime": regime,
        "regime_details": regime_details,
        "entry": round_price(entry_f, entry_f),
        "entry_fill_price": round_price(entry_fill_px, entry_f),
        "entry_fill_source": fill_source,
        "entry_fill_timestamp": fill_timestamp,
        "entry_extension_atr": entry_ext_atr,
        "trade_eligibility": trade_eligibility,
        "futures_only": futures_only_blocked,
        "cost_r": cost_r,
        "max_cost_r": max_cost_r,
        "cost_model": cost_model_tag,
        "execution_mode": exec_mode_u,
        "execution_cost_comparison": execution_cost_comparison,
        "trend_context": trend_context,
        "rr_at_fill": rr_at_fill,
        "min_fill_rr": min_fill_rr,
        "mode_forced_hybrid": mode_forced_hybrid,
        "sl": sl,
        "sl_basis": sl_basis,
        "sl_pct_distance": sl_pct_distance,
        "sl_atr_distance": sl_atr_distance,
        "max_sl_atr": eff_max_sl_atr,
        "structural_ref": structural_ref,
        "atr_buffer": atr_buffer_applied,
        "applied_adjustment": ", ".join(adjustments) if adjustments else "NONE",
        "risk_per_unit": round_price(risk_per_unit, entry_f),
        "atr14": round_price(atr, entry_f),
        "noise_floor_applied": noise_floor_applied,
        "round_nudge_applied": round_nudge_applied,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rr1": rr1,
        "rr2": rr2,
        "rr3": rr3,
        "net_rr_tp1": net_rr1,
        "min_rr_required": req_min_rr,
        "front_run_level": round_price(nearest_opp_raw, entry_f) if nearest_opp_raw is not None else None,
        "tp_capped": tp_capped,
        "liquidation_assessment": liquidation_assessment,
        "scale_out_plan": {
            "tp1_close_pct": scale_pct,
            "runner_pct": 100 - scale_pct,
            "move_sl_to": "TRUE_BREAKEVEN",
            "true_be_offset": true_be_offset,
            "fee_drag_r": fee_drag_r,
            "be_buffer_atr": profile.be_buffer_atr,
            "trail_mode": trail_u,
        },
        "sizing": {
            "capital_inr": float(cap_dec),
            "base_risk_pct": risk_cfg["base_pct"],
            "effective_risk_pct": eff_risk_pct,
            "risk_binding": risk_cfg["binding"],
            "risk_amount_inr": float(risk_amt_inr),
            "qty": executable_qty,
            "theoretical_qty": theoretical_qty,
            "qty_withheld_reason": qty_withheld_reason,
            "qty_unit": qty_unit,
            "fx_rate_used": fx_used,
            "fx_source": fx_source,
            "estimated_roundtrip_bps": round(roundtrip_bps, 2),
            "estimated_cost_quote": est_cost,
            "cost_source": cost_source,
        },
        "news_context": {
            "event_risk_action": ev_action,
            "calendar_source": cal_source or "DATA_UNAVAILABLE",
            "sentiment": news_sent,
            "status": news_status,
            "fail_closed_required": bool(require_news_feed),
        },
        "backtest_edge": backtest_edge,
        "quality_score": quality,
        "tax_notes": tax_notes,
        "profile": asdict(profile),
        "data_provenance": {
            "config_version": CALCULATION_VERSION,
            "tax_fy": tax_fy,
            "fx_source": fx_source,
            "cost_source": cost_source,
            "news_status": (news_context or {}).get("status", "DATA_UNAVAILABLE") if isinstance(news_context, dict) else "DATA_UNAVAILABLE",
        },
        "explanation": explanation,
        "evidence": evidence,
        "warnings": warnings,
        "blockers": blockers,
        "paper_only": True,
    }
