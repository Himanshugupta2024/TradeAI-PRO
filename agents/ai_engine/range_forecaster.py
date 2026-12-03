"""
TradeAI-PRO — Dynamic Price Range Forecaster (Layer 5).
======================================================
Calculates dynamic price range envelopes (Lower, Upper, Target, Stop Loss)
for 2-5 day swing horizons using ATR volatility cones, multi-class probabilities,
India VIX adjustments, and swing pivot clustering.

Enforces strict physical constraints:
  lower_range < reference_price < upper_range
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def calculate_price_range(
    reference_price: float,
    atr14: float,
    prob_up: float,
    prob_down: float,
    prob_sideways: float,
    supports: Optional[List[float]] = None,
    resistances: Optional[List[float]] = None,
    vix_level: Optional[float] = None,
    horizon_bars: int = 5,
) -> Dict[str, Any]:
    """
    Compute dynamic price range boundaries and scenario targets.

    Args:
        reference_price: Last traded price or closing price.
        atr14: 14-period Average True Range in currency units.
        prob_up: Calibrated UP probability (0.0 to 100.0).
        prob_down: Calibrated DOWN probability (0.0 to 100.0).
        prob_sideways: Calibrated SIDEWAYS probability (0.0 to 100.0).
        supports: List of support levels sorted descending (nearest first).
        resistances: List of resistance levels sorted ascending (nearest first).
        vix_level: India VIX index value (e.g. 14.5).
        horizon_bars: Forecast horizon in trading bars for sqrt-time ATR cone scaling.

    Returns:
        Dict containing:
          - reference_price: float
          - lower_range: float (guaranteed < reference_price)
          - upper_range: float (guaranteed > reference_price)
          - expected_target: float
          - stop_loss: Optional[float]
          - risk_reward_ratio: Optional[float]
          - scenario: 'BULLISH' | 'BEARISH' | 'SIDEWAYS'
          - range_width_pct: float
          - horizon_bars: int
    """
    effective_horizon = max(1, int(horizon_bars or 5))
    if reference_price <= 0:
        return {
            "reference_price": 0.0,
            "lower_range": 0.0,
            "upper_range": 0.0,
            "expected_target": 0.0,
            "stop_loss": None,
            "risk_reward_ratio": None,
            "scenario": "SIDEWAYS",
            "range_width_pct": 0.0,
            "horizon_bars": effective_horizon,
        }

    # Minimum ATR floor (at least 0.5% of price if ATR is uncomputed or compressed)
    effective_atr = max(atr14 if (atr14 and atr14 > 0) else (reference_price * 0.01), reference_price * 0.005)
    horizon_mult = math.sqrt(effective_horizon)

    # 1. Macro Volatility (VIX) Scaling Multiplier
    vix_mult = 1.0
    if vix_level is not None and vix_level > 0:
        if vix_level < 13.0:
            vix_mult = 0.90  # Compression / low volatility
        elif vix_level <= 18.0:
            vix_mult = 1.00  # Normal healthy swing regime
        elif vix_level <= 24.0:
            vix_mult = 1.15  # Elevated volatility - widen brackets
        else:
            vix_mult = 1.30  # Extreme panic / turbulence

    # 2. Probability Skew Factors + sqrt(horizon_bars) volatility cone expansion
    up_skew = max(1.0, 1.2 + (prob_up / 100.0) * 0.8)
    down_skew = max(1.0, 1.2 + (prob_down / 100.0) * 0.8)

    raw_upper_dist = effective_atr * up_skew * vix_mult * horizon_mult
    raw_lower_dist = effective_atr * down_skew * vix_mult * horizon_mult

    raw_upper = reference_price + raw_upper_dist
    raw_lower = reference_price - raw_lower_dist

    # 3. Anchor Range Boundaries with Swing Pivots if Available
    clean_supports = sorted([float(s) for s in (supports or []) if s < reference_price], reverse=True)
    clean_resistances = sorted([float(r) for r in (resistances or []) if r > reference_price])

    upper_range = raw_upper
    if clean_resistances:
        nearest_res = clean_resistances[0]
        if nearest_res > reference_price and (nearest_res - reference_price) <= (raw_upper_dist * 1.4):
            upper_range = max(nearest_res, raw_upper)

    lower_range = raw_lower
    if clean_supports:
        nearest_supp = clean_supports[0]
        if nearest_supp < reference_price and (reference_price - nearest_supp) <= (raw_lower_dist * 1.4):
            lower_range = min(nearest_supp, raw_lower)

    # Floor lower range at 1% of reference price to prevent zero/negative price
    lower_range = max(lower_range, reference_price * 0.01)

    # Enforce Invariant: lower_range < reference_price < upper_range
    if lower_range >= reference_price:
        lower_range = reference_price * 0.98
    if upper_range <= reference_price:
        upper_range = reference_price * 1.02

    lower_range = round(lower_range, 2)
    upper_range = round(upper_range, 2)
    ref_price = round(reference_price, 2)

    # 4. Determine Primary Scenario & Target/SL with strict >= 1.5x R:R guardrail
    horizon_target_scale = max(1.0, math.sqrt(effective_horizon / 5.0))
    if prob_up >= 50.0 and prob_up > prob_down:
        if clean_supports:
            stop_loss = round(max(min(clean_supports[0] - (0.2 * effective_atr), ref_price - (1.2 * effective_atr)), ref_price * 0.01), 2)
        else:
            stop_loss = round(max(ref_price - (1.2 * effective_atr), ref_price * 0.01), 2)

        risk = max(ref_price - stop_loss, 0.01)
        valid_res = [r for r in clean_resistances if (r - ref_price) / risk >= 1.5]
        scenario = "BULLISH"
        if valid_res:
            target_1 = round(valid_res[0], 2)
            target_2 = round(valid_res[1], 2) if len(valid_res) > 1 else round(max(target_1 + effective_atr, ref_price + 2.5 * risk), 2)
        else:
            target_1 = round(max(ref_price + (2.5 * effective_atr * horizon_target_scale), ref_price + (1.6 * risk)), 2)
            target_2 = round(max(ref_price + (3.5 * effective_atr * horizon_target_scale), ref_price + (2.5 * risk)), 2)
        expected_target = target_1
        rr = round(max(expected_target - ref_price, 0.0) / risk, 2)

    elif prob_down >= 50.0 and prob_down > prob_up:
        if clean_resistances:
            stop_loss = round(max(clean_resistances[0] + (0.2 * effective_atr), ref_price + (1.2 * effective_atr)), 2)
        else:
            stop_loss = round(ref_price + (1.2 * effective_atr), 2)

        risk = max(stop_loss - ref_price, 0.01)
        valid_sup = [s for s in clean_supports if s >= ref_price * 0.01 and (ref_price - s) / risk >= 1.5]
        scenario = "BEARISH"
        if valid_sup:
            target_1 = round(valid_sup[0], 2)
            target_2 = round(valid_sup[1], 2) if len(valid_sup) > 1 else round(max(target_1 - effective_atr, ref_price - 2.5 * risk, ref_price * 0.01), 2)
        else:
            target_1 = round(max(min(ref_price - (2.5 * effective_atr * horizon_target_scale), ref_price - (1.6 * risk)), ref_price * 0.01), 2)
            target_2 = round(max(min(ref_price - (3.5 * effective_atr * horizon_target_scale), ref_price - (2.5 * risk)), ref_price * 0.01), 2)
        expected_target = target_1
        rr = round(max(ref_price - expected_target, 0.0) / risk, 2)
        if rr < 1.5:
            scenario = "SIDEWAYS"
            target_1 = round(ref_price + (1.0 * effective_atr), 2)
            target_2 = round(max(ref_price - (1.0 * effective_atr), ref_price * 0.01), 2)
            expected_target = ref_price
            stop_loss = lower_range
            rr = None

    else:
        scenario = "SIDEWAYS"
        target_1 = round(ref_price + (1.0 * effective_atr), 2)
        target_2 = round(max(ref_price - (1.0 * effective_atr), ref_price * 0.01), 2)
        expected_target = ref_price
        stop_loss = lower_range
        rr = None

    range_width_pct = round(((upper_range - lower_range) / ref_price) * 100.0, 2)

    return {
        "reference_price": ref_price,
        "entry_reference": ref_price,
        "lower_range": lower_range,
        "upper_range": upper_range,
        "expected_target": expected_target,
        "target_1": target_1,
        "target_2": target_2,
        "stop_loss": stop_loss,
        "risk_reward_ratio": rr,
        "scenario": scenario,
        "range_width_pct": range_width_pct,
        "horizon_bars": effective_horizon,
    }
