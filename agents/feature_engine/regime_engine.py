"""
Unified Market Regime & Strategy Routing Engine (Canonical Single Source).

Reconciles the 3 existing regime detectors (`regime_detector`, `regime_classifier`,
and `dynamic_sl_tp.analyze_regime_details`) into one honest output contract that
dispatches allowed strategies by regime instead of running breakouts everywhere.

Design contracts:
  - Missing/insufficient bars yield `UNKNOWN` with empty `allowed_strategies`.
  - `CHOPPY` and `EVENT_DRIVEN` always return `allowed_strategies = []` (`NO_TRADE`).
  - `RANGING` and `LOW_VOLATILITY` disallow chasing breakouts.
  - Paper-only analytics; zero broker dependencies.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from agents.execution.dynamic_sl_tp import analyze_regime_details

CANONICAL_REGIMES = (
    "TRENDING",
    "BREAKOUT",
    "RANGING",
    "CHOPPY",
    "HIGH_VOLATILITY",
    "LOW_VOLATILITY",
    "EVENT_DRIVEN",
    "UNKNOWN",
)

REGIME_ALLOWED_STRATEGIES: Dict[str, List[str]] = {
    "TRENDING": ["VOLUME_BREAKOUT_1D", "TREND_PULLBACK", "MOMENTUM_CONTINUATION"],
    "BREAKOUT": ["VOLUME_BREAKOUT_1D", "MOMENTUM_CONTINUATION"],
    "RANGING": ["RANGE_MEAN_REVERSION", "LIQUIDITY_SWEEP"],
    "LOW_VOLATILITY": ["RANGE_MEAN_REVERSION"],
    "HIGH_VOLATILITY": ["REDUCED_SIZE_TREND"],
    "CHOPPY": [],
    "EVENT_DRIVEN": [],
    "UNKNOWN": [],
}


def _infer_trend_direction(closes: Sequence[float]) -> str:
    n = len(closes)
    if n < 20:
        return "UNKNOWN"
    s = pd.Series([float(x) for x in closes], dtype="float64")
    e20 = float(s.ewm(span=20, adjust=False).mean().iloc[-1])
    e50 = float(s.ewm(span=50, adjust=False).mean().iloc[-1]) if n >= 50 else e20
    last = float(s.iloc[-1])
    if last <= 0:
        return "UNKNOWN"
    spread_pct = abs(e20 - e50) / last * 100.0
    if spread_pct < 0.15:
        return "SIDEWAYS"
    if last >= e20 and e20 > e50:
        return "BULLISH"
    if last <= e20 and e20 < e50:
        return "BEARISH"
    return "SIDEWAYS"


def evaluate_unified_regime(
    closes: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    *,
    volumes: Sequence[float] = (),
    vwap: Optional[float] = None,
    event_risk_action: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute canonical regime state, trend direction, metrics, and allowed strategies."""
    details = analyze_regime_details(
        closes,
        highs,
        lows,
        volumes=volumes,
        vwap=vwap,
        event_risk_action=event_risk_action,
    )
    regime = str(details.get("regime") or "UNKNOWN").strip().upper()
    if regime not in REGIME_ALLOWED_STRATEGIES:
        regime = "UNKNOWN"

    allowed = list(REGIME_ALLOWED_STRATEGIES[regime])
    trend_dir = _infer_trend_direction(closes) if regime != "UNKNOWN" else "UNKNOWN"
    breakout_allowed = any(s in allowed for s in ("VOLUME_BREAKOUT_1D", "MOMENTUM_CONTINUATION"))
    size_mult = (
        0.0 if regime in ("CHOPPY", "EVENT_DRIVEN", "UNKNOWN")
        else (0.5 if regime == "HIGH_VOLATILITY" else (0.75 if regime in ("RANGING", "LOW_VOLATILITY") else 1.0))
    )

    return {
        "regime": regime,
        "trend_dir": trend_dir,
        "atr_pct": details.get("atr_pct"),
        "atr_percentile": details.get("atr_percentile"),
        "adx14": details.get("adx14"),
        "bb_width_pct": details.get("bb_width_pct"),
        "ema20_slope_pct": details.get("ema20_slope_pct"),
        "vol_ratio": details.get("vol_ratio"),
        "vwap_dev_pct": details.get("vwap_dev_pct"),
        "allowed_strategies": allowed,
        "breakout_allowed": breakout_allowed,
        "size_multiplier": size_mult,
        "no_trade_required": len(allowed) == 0,
    }


def evaluate_unified_regime_from_df(
    df: pd.DataFrame,
    *,
    vwap: Optional[float] = None,
    event_risk_action: Optional[str] = None,
) -> Dict[str, Any]:
    """Convenience wrapper accepting an OHLCV DataFrame."""
    if df is None or df.empty:
        return evaluate_unified_regime((), (), (), event_risk_action=event_risk_action)
    cols = {str(c).strip().lower(): c for c in df.columns}
    for req in ("close", "high", "low"):
        if req not in cols:
            return evaluate_unified_regime((), (), (), event_risk_action=event_risk_action)
    closes = pd.to_numeric(df[cols["close"]], errors="coerce").dropna().tolist()
    highs = pd.to_numeric(df[cols["high"]], errors="coerce").dropna().tolist()
    lows = pd.to_numeric(df[cols["low"]], errors="coerce").dropna().tolist()
    n = min(len(closes), len(highs), len(lows))
    volumes: Sequence[float] = ()
    if "volume" in cols:
        vs = pd.to_numeric(df[cols["volume"]], errors="coerce").fillna(0.0).tolist()
        if len(vs) >= n:
            volumes = vs[-n:]
    return evaluate_unified_regime(
        closes[-n:],
        highs[-n:],
        lows[-n:],
        volumes=volumes,
        vwap=vwap,
        event_risk_action=event_risk_action,
    )


def is_strategy_allowed_in_regime(strategy: str, regime_info: Dict[str, Any]) -> bool:
    """Return True only if `strategy` is explicitly permitted in `regime_info`."""
    strat_u = str(strategy or "").strip().upper()
    if not strat_u or not isinstance(regime_info, dict):
        return False
    allowed = {str(x).strip().upper() for x in (regime_info.get("allowed_strategies") or [])}
    return strat_u in allowed
