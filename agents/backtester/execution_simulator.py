"""
Unified Realistic Execution Simulator (Strict Paper-Only, Zero Fabrication).

Reuses `agents.execution.contract_specs` for Decimal-safe tick/step rounding,
bid/ask spread, adverse slippage, taker/maker fee selection, funding accrual,
and contract provenance.

Used by BOTH:
  - Backtest Lab (`scripts/evaluate_signal_edge.py` / `api/routers/backtest.py`)
  - Symbol Modal Backtest (`agents/backtester/engine.py` / `api/routers/market.py`)

Rules:
  - Default scenario is `BASE` (never `OPTIMISTIC`).
  - Conservative SL-first same-candle collision resolution.
  - Gap-through stops fill at bar OPEN (never magically at the stop level).
  - Missing bid/ask quotes use `ContractSpec` estimates tagged `ESTIMATED_SPREAD`.
  - Missing volume disables market impact (`IMPACT_UNAVAILABLE`, never guessed).
  - Missing funding rates record `funding_status="UNAVAILABLE"` (never claims 0% real funding).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from agents.execution.contract_specs import (
    ContractSpec,
    quantize_price_to_tick,
    quantize_qty_to_step,
    resolve_contract_spec,
)
from agents.execution.currency import to_decimal


@dataclass(frozen=True)
class ExecutionScenario:
    name: str
    spread_mult: float
    slip_mult: float
    impact_coef: float
    max_bar_vol_pct: float
    min_limit_penetration_ticks: int
    maker_fee_ratio: float  # fraction of taker fee when passive limit fills


EXECUTION_SCENARIOS: Dict[str, ExecutionScenario] = {
    "OPTIMISTIC": ExecutionScenario(
        name="OPTIMISTIC",
        spread_mult=0.75,
        slip_mult=0.50,
        impact_coef=0.05,
        max_bar_vol_pct=0.10,
        min_limit_penetration_ticks=0,
        maker_fee_ratio=0.40,
    ),
    "BASE": ExecutionScenario(
        name="BASE",
        spread_mult=1.00,
        slip_mult=1.00,
        impact_coef=0.10,
        max_bar_vol_pct=0.05,
        min_limit_penetration_ticks=1,
        maker_fee_ratio=0.50,
    ),
    "STRESS": ExecutionScenario(
        name="STRESS",
        spread_mult=2.00,
        slip_mult=2.50,
        impact_coef=0.25,
        max_bar_vol_pct=0.02,
        min_limit_penetration_ticks=2,
        maker_fee_ratio=1.00,  # stress assumes taker fee even on limits
    ),
}


def resolve_execution_scenario(name: Optional[str]) -> ExecutionScenario:
    """Resolve scenario name; defaults strictly to `BASE`."""
    key = str(name or "BASE").strip().upper()
    return EXECUTION_SCENARIOS.get(key, EXECUTION_SCENARIOS["BASE"])


def estimate_market_impact_bps(
    order_notional: float,
    bar_dollar_volume: Optional[float],
    scenario: ExecutionScenario,
) -> Tuple[float, str]:
    """Square-root participation impact when real bar volume exists; else 0 tagged UNAVAILABLE."""
    if order_notional <= 0 or bar_dollar_volume is None or not math.isfinite(bar_dollar_volume) or bar_dollar_volume <= 0:
        return 0.0, "IMPACT_UNAVAILABLE"
    participation = min(1.0, max(0.0, float(order_notional) / float(bar_dollar_volume)))
    impact_bps = scenario.impact_coef * math.sqrt(participation) * 100.0
    return round(min(150.0, impact_bps), 3), "ESTIMATED_IMPACT"


def simulate_order_fill(
    direction: str,
    reference_price: float,
    *,
    symbol: str,
    market: str = "",
    scenario: str | ExecutionScenario = "BASE",
    is_entry: bool = True,
    order_type: str = "MARKET",  # MARKET | STOP_MARKET | LIMIT
    quantity: float = 1.0,
    bar_open: Optional[float] = None,
    bar_high: Optional[float] = None,
    bar_low: Optional[float] = None,
    bar_volume: Optional[float] = None,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    spec: Optional[ContractSpec] = None,
    fee_bps_rt_override: Optional[float] = None,
    slippage_bps_override: Optional[float] = None,
    spread_bps_override: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Simulate one order leg (entry or exit) deterministically with tick/step rounding,
    spread/slippage/impact, passive-limit penetration check, and participation partial fill.
    """
    sc = resolve_execution_scenario(scenario) if isinstance(scenario, str) else scenario
    c_spec = spec or resolve_contract_spec(symbol, market_hint=market)
    d = str(direction or "LONG").strip().upper()
    is_buy = (d in ("LONG", "BUY")) if is_entry else (d in ("SHORT", "SELL"))
    otype = str(order_type or "MARKET").strip().upper()

    ref = float(reference_price or 0.0)
    if ref <= 0 or not math.isfinite(ref):
        return {
            "filled": False,
            "fill_status": "INVALID_PRICE",
            "fill_price": 0.0,
            "filled_qty": 0.0,
            "requested_qty": max(0.0, float(quantity or 0.0)),
            "half_spread_bps": 0.0,
            "slippage_bps": 0.0,
            "impact_bps": 0.0,
            "fee_bps_side": 0.0,
            "fee_tier": "NONE",
            "quote_mode": "INVALID_PRICE",
            "impact_status": "IMPACT_UNAVAILABLE",
            "spec_source": c_spec.spec_source,
            "scenario": sc.name,
        }

    req_qty = max(0.0, float(quantity or 0.0))
    step = c_spec.qty_step if c_spec.qty_step > Decimal("0") else Decimal("0.0001")
    tick = c_spec.tick_size if c_spec.tick_size > Decimal("0") else Decimal("0.0001")

    # Limit-order fillability check (no phantom touch-fills on passive limits)
    if otype == "LIMIT" and bar_high is not None and bar_low is not None:
        pen = float(tick) * sc.min_limit_penetration_ticks
        if is_buy:
            fillable = float(bar_low) <= (ref - pen)
        else:
            fillable = float(bar_high) >= (ref + pen)
        if not fillable:
            return {
                "filled": False,
                "fill_status": "UNFILLED_LIMIT",
                "fill_price": 0.0,
                "filled_qty": 0.0,
                "requested_qty": req_qty,
                "half_spread_bps": 0.0,
                "slippage_bps": 0.0,
                "impact_bps": 0.0,
                "fee_bps_side": 0.0,
                "fee_tier": "MAKER",
                "quote_mode": "LIMIT_CHECK",
                "impact_status": "NOT_APPLICABLE",
                "spec_source": c_spec.spec_source,
                "scenario": sc.name,
            }

    # Partial fill cap based on real bar volume (if available and > 0)
    filled_qty = req_qty
    fill_status = "FILLED"
    if req_qty > 0 and bar_volume is not None and math.isfinite(bar_volume) and bar_volume > 0:
        max_fill = float(bar_volume) * sc.max_bar_vol_pct
        if max_fill > 0 and req_qty > max_fill:
            q_stepped = float(quantize_qty_to_step(max_fill, step))
            if q_stepped > 0:
                filled_qty = q_stepped
                fill_status = "PARTIAL_FILL"
    if filled_qty > 0 and req_qty >= float(step):
        filled_qty = float(quantize_qty_to_step(filled_qty, step)) or filled_qty

    # Spread (live bid/ask wins over estimated profile)
    if otype == "LIMIT":
        half_spread_bps = 0.0
        slip_bps = 0.0
        quote_mode = "PASSIVE_LIMIT"
        base_px = to_decimal(ref)
        fee_tier = "MAKER"
    else:
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            mid = (to_decimal(bid) + to_decimal(ask)) / Decimal("2")
            sp_bps = ((to_decimal(ask) - to_decimal(bid)) / mid * Decimal("10000")) if mid > 0 else Decimal("0")
            half_spread_bps = float(sp_bps / Decimal("2"))
            base_px = to_decimal(ask if is_buy else bid)
            quote_mode = "BID_ASK_LIVE"
        else:
            raw_sp = float(spread_bps_override) if spread_bps_override is not None else float(c_spec.default_spread_bps)
            half_spread_bps = max(0.0, raw_sp * sc.spread_mult / 2.0)
            sign = Decimal("1") if is_buy else Decimal("-1")
            base_px = to_decimal(ref) * (Decimal("1") + to_decimal(half_spread_bps) / Decimal("10000") * sign)
            quote_mode = "ESTIMATED_SPREAD"

        raw_sl = float(slippage_bps_override) if slippage_bps_override is not None else float(c_spec.default_slippage_bps)
        slip_bps = max(0.0, raw_sl * sc.slip_mult)
        fee_tier = "TAKER"

    # Market impact (only when real bar volume is positive)
    bar_dollar_vol = (float(bar_volume) * ref) if (bar_volume is not None and math.isfinite(bar_volume) and bar_volume > 0) else None
    order_notional = filled_qty * ref
    if otype == "LIMIT":
        impact_bps, impact_status = 0.0, "NOT_APPLICABLE"
    else:
        impact_bps, impact_status = estimate_market_impact_bps(order_notional, bar_dollar_vol, sc)

    adverse_bps = slip_bps + impact_bps
    if adverse_bps > 0:
        sign = Decimal("1") if is_buy else Decimal("-1")
        raw_fill = base_px * (Decimal("1") + to_decimal(adverse_bps) / Decimal("10000") * sign)
    else:
        raw_fill = base_px

    from agents.execution.contract_specs import effective_tick_size

    eff_tick, _ = effective_tick_size(c_spec, ref)
    fill_price = float(quantize_price_to_tick(raw_fill, eff_tick))
    if fill_price <= 0:
        fill_price = ref

    # Per-side fee bps
    if fee_bps_rt_override is not None:
        taker_side = max(0.0, float(fee_bps_rt_override) / 2.0)
    else:
        taker_side = float(c_spec.taker_fee_bps_per_side)
    fee_bps_side = taker_side * (sc.maker_fee_ratio if fee_tier == "MAKER" else 1.0)

    return {
        "filled": True,
        "fill_status": fill_status,
        "fill_price": fill_price,
        "reference_price": ref,
        "filled_qty": filled_qty,
        "requested_qty": req_qty,
        "side": "BUY" if is_buy else "SELL",
        "half_spread_bps": round(half_spread_bps, 3),
        "slippage_bps": round(slip_bps, 3),
        "impact_bps": round(impact_bps, 3),
        "fee_bps_side": round(fee_bps_side, 3),
        "fee_tier": fee_tier,
        "quote_mode": quote_mode,
        "impact_status": impact_status,
        "spec_source": c_spec.spec_source,
        "scenario": sc.name,
        "paper_only": True,
    }


def compute_funding_cost_r(
    *,
    direction: str,
    entry_fill: float,
    risk: float,
    hold_hours: float,
    funding_interval_hours: int,
    funding_rate_per_interval: Optional[float] = None,
) -> Tuple[float, str]:
    """
    Compute funding/rollover cost in R units strictly when rate is known.
    Returns `(0.0, "UNAVAILABLE")` when rate is missing on funding-bearing contracts.
    """
    if funding_interval_hours <= 0:
        return 0.0, "NOT_APPLICABLE"
    if funding_rate_per_interval is None or not math.isfinite(funding_rate_per_interval):
        return 0.0, "UNAVAILABLE"
    if risk <= 0 or entry_fill <= 0 or hold_hours <= 0:
        return 0.0, "AVAILABLE"
    periods = math.floor(hold_hours / funding_interval_hours)
    if periods <= 0:
        return 0.0, "AVAILABLE"
    d = str(direction or "LONG").strip().upper()
    sign = 1.0 if d in ("LONG", "BUY") else -1.0
    cost_pts = entry_fill * float(funding_rate_per_interval) * periods * sign
    return cost_pts / risk, "AVAILABLE"


def simulate_bar_exit_path(
    o: List[float],
    h: List[float],
    l: List[float],
    c: List[float],
    *,
    v: Optional[List[float]] = None,
    idx: int,
    direction: str,
    entry: float,
    sl: float,
    tp1: float,
    tp2: Optional[float] = None,
    max_hold: int = 24,
    scale_pct: int = 0,
    cost_pct: float = 0.0,
    symbol: str = "",
    market: str = "",
    spec: Optional[ContractSpec] = None,
    fee_bps_rt: Optional[float] = None,
    scenario: str | ExecutionScenario = "BASE",
    use_realistic_fills: bool = True,
    entry_timing: str = "next_open",  # next_open (default) | signal_close (legacy)
    entry_order_type: str = "MARKET",
    quantity: float = 1.0,
    bar_seconds: float = 3600.0,
    funding_rate_per_interval: Optional[float] = None,
    evaluate_post_sl_fn=None,
) -> Dict[str, Any]:
    """
    Shared conservative trade-lifecycle simulator (used by Backtest Lab & Symbol Modal):
      - `next_open`: enters at bar `idx+1` OPEN (zero look-ahead), scans exits starting bar `idx+1`.
      - `signal_close`: enters at bar `idx` CLOSE (legacy comparison only), scans exits starting bar `idx+1`.
      - Conservative SL-first same-candle collision + gap-through open fills.
      - Exact Gross R, Fee R, Spread/Slip/Impact R, Funding R, Net R identity:
            net_r == gross_r - fee_r - spread_slip_r - funding_r
    """
    n = len(c)
    tp2_eff = float(tp2) if (tp2 is not None and float(tp2) > 0) else float(tp1)
    d = str(direction or "LONG").strip().upper()
    sc = resolve_execution_scenario(scenario) if isinstance(scenario, str) else scenario
    c_spec = spec or (resolve_contract_spec(symbol, market_hint=market) if symbol or market else None)

    if entry_timing == "next_open" and (idx + 1) < n:
        entry_idx = idx + 1
        planned_entry = float(o[entry_idx])
        entry_vol = float(v[entry_idx]) if (v is not None and entry_idx < len(v)) else None
        e_hi, e_lo = float(h[entry_idx]), float(l[entry_idx])
        scan_start = entry_idx
    else:
        entry_idx = idx
        planned_entry = float(entry)
        entry_vol = float(v[idx]) if (v is not None and idx < len(v)) else None
        e_hi, e_lo = float(h[idx]), float(l[idx])
        scan_start = idx + 1

    risk = abs(planned_entry - float(sl))
    if risk <= 0:
        risk = max(planned_entry * 0.0025, 1e-8)

    # Check if gap at entry_idx already invalidated SL before entering
    if entry_timing == "next_open" and (idx + 1) < n:
        if (d == "LONG" and planned_entry <= sl) or (d == "SHORT" and planned_entry >= sl):
            return {
                "filled": False,
                "fill_status": "GAP_INVALIDATED_AT_OPEN",
                "entry_idx": entry_idx,
                "exit_idx": entry_idx,
                "planned_entry": planned_entry,
                "exit_px": planned_entry,
                "fill": planned_entry,
                "exit_fill": planned_entry,
                "rr_planned": 0.0,
                "rr_at_fill": 0.0,
                "fees_bps_rt": 0.0,
                "slippage_spread_bps_rt": 0.0,
                "impact_bps_rt": 0.0,
                "funding_status": "NOT_APPLICABLE",
                "exit_reason": "SKIPPED_GAP_OPEN",
                "hold_bars": 0,
                "gross_r": 0.0,
                "fee_r": 0.0,
                "spread_slip_r": 0.0,
                "funding_r": 0.0,
                "cost_r": 0.0,
                "net_r": 0.0,
                "mae_price": 0.0,
                "mae_r": 0.0,
                "mfe_price": 0.0,
                "mfe_r": 0.0,
                "bars_to_sl": None,
                "bars_to_tp1": None,
                "bars_to_tp2": None,
                "post_sl_outcome": None,
                "post_sl_tp1_bars": None,
                "post_sl_bars_checked": 0,
                "filled_qty": 0.0,
                "quote_mode": "GAP_SKIP",
                "impact_status": "NOT_APPLICABLE",
                "scenario": sc.name,
            }

    # Entry leg fill
    if use_realistic_fills and c_spec is not None:
        sim_in = simulate_order_fill(
            d, planned_entry,
            symbol=symbol, market=market, spec=c_spec, scenario=sc,
            is_entry=True, order_type=entry_order_type, quantity=quantity,
            bar_open=planned_entry, bar_high=e_hi, bar_low=e_lo, bar_volume=entry_vol,
            fee_bps_rt_override=fee_bps_rt,
        )
        if not sim_in["filled"]:
            return {
                "filled": False,
                "fill_status": sim_in["fill_status"],
                "entry_idx": entry_idx,
                "exit_idx": entry_idx,
                "planned_entry": planned_entry,
                "exit_px": 0.0,
                "fill": 0.0,
                "exit_fill": 0.0,
                "rr_planned": 0.0,
                "rr_at_fill": 0.0,
                "fees_bps_rt": 0.0,
                "slippage_spread_bps_rt": 0.0,
                "impact_bps_rt": 0.0,
                "funding_status": "NOT_APPLICABLE",
                "exit_reason": sim_in["fill_status"],
                "hold_bars": 0,
                "gross_r": 0.0,
                "fee_r": 0.0,
                "spread_slip_r": 0.0,
                "funding_r": 0.0,
                "cost_r": 0.0,
                "net_r": 0.0,
                "mae_price": 0.0,
                "mae_r": 0.0,
                "mfe_price": 0.0,
                "mfe_r": 0.0,
                "bars_to_sl": None,
                "bars_to_tp1": None,
                "bars_to_tp2": None,
                "post_sl_outcome": None,
                "post_sl_tp1_bars": None,
                "post_sl_bars_checked": 0,
                "filled_qty": 0.0,
                "quote_mode": sim_in["quote_mode"],
                "impact_status": sim_in["impact_status"],
                "scenario": sc.name,
            }
        entry_fill = float(sim_in["fill_price"])
        filled_qty = float(sim_in["filled_qty"])
        fill_status = sim_in["fill_status"]
        in_fee_bps = float(sim_in["fee_bps_side"])
        in_ss_bps = float(sim_in["half_spread_bps"]) + float(sim_in["slippage_bps"])
        in_imp_bps = float(sim_in["impact_bps"])
        quote_mode = sim_in["quote_mode"]
        impact_status = sim_in["impact_status"]
    else:
        entry_fill = planned_entry
        filled_qty = float(quantity)
        fill_status = "FILLED_FLAT_LEGACY"
        in_fee_bps = float(cost_pct * 100.0) / 2.0
        in_ss_bps = 0.0
        in_imp_bps = 0.0
        quote_mode = "FLAT_BPS_LEGACY"
        impact_status = "NOT_APPLICABLE"

    cur_sl = float(sl)
    tp1_hit = False
    bars_to_sl: Optional[int] = None
    bars_to_tp1: Optional[int] = None
    bars_to_tp2: Optional[int] = None
    max_adv_px = 0.0
    max_fav_px = 0.0

    horizon_end = min(n, scan_start + max_hold)
    exit_idx = min(n - 1, max(scan_start, horizon_end - 1))
    exit_px = float(c[exit_idx])
    exit_reason = "TIME_EXIT"
    exit_order_type = "MARKET"
    tp1_exit_idx: Optional[int] = None

    for k in range(scan_start, horizon_end):
        bar_open = float(o[k])
        bar_hi = float(h[k])
        bar_lo = float(l[k])
        is_entry_bar = (k == entry_idx and entry_timing == "next_open")

        if d == "LONG":
            # Gap-through check (skip entry bar open check because gap already checked above)
            if (not is_entry_bar) and bar_open <= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, planned_entry - bar_open))
                max_fav_px = max(max_fav_px, max(0.0, bar_open - planned_entry))
                exit_px = bar_open
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "GAP_SL_HIT"
                exit_order_type = "STOP_MARKET"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            if bar_lo <= cur_sl:
                # Conservative SL-first: ignore bar_hi on stopped-out bar
                max_adv_px = max(max_adv_px, max(0.0, planned_entry - cur_sl))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "SL_HIT"
                exit_order_type = "STOP_MARKET"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            max_adv_px = max(max_adv_px, max(0.0, planned_entry - bar_lo))
        else:
            if (not is_entry_bar) and bar_open >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, bar_open - planned_entry))
                max_fav_px = max(max_fav_px, max(0.0, planned_entry - bar_open))
                exit_px = bar_open
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "GAP_SL_HIT"
                exit_order_type = "STOP_MARKET"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            if bar_hi >= cur_sl:
                max_adv_px = max(max_adv_px, max(0.0, cur_sl - planned_entry))
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "BE_TRAIL_EXIT" if tp1_hit else "SL_HIT"
                exit_order_type = "STOP_MARKET"
                if not tp1_hit:
                    bars_to_sl = k - idx
                break
            max_adv_px = max(max_adv_px, max(0.0, bar_hi - planned_entry))

        if not tp1_hit:
            hit1 = (bar_hi >= tp1) if d == "LONG" else (bar_lo <= tp1)
            max_fav_px = max(max_fav_px, max(0.0, (bar_hi - planned_entry) if d == "LONG" else (planned_entry - bar_lo)))
            if hit1:
                tp1_hit = True
                bars_to_tp1 = k - idx
                tp1_exit_idx = k
                if scale_pct >= 100 or tp2 is None or abs(tp2_eff - tp1) <= 1e-12:
                    exit_px = float(tp1)
                    exit_idx = k
                    exit_reason = "TP1_HIT"
                    exit_order_type = "MARKET"
                    break
                cur_sl = planned_entry
        else:
            hit2 = (bar_hi >= tp2_eff) if d == "LONG" else (bar_lo <= tp2_eff)
            if hit2:
                max_fav_px = max(max_fav_px, max(0.0, (tp2_eff - planned_entry) if d == "LONG" else (planned_entry - tp2_eff)))
                exit_px = tp2_eff
                exit_idx = k
                exit_reason = "TP2_HIT"
                exit_order_type = "MARKET"
                bars_to_tp2 = k - idx
                break
            max_fav_px = max(max_fav_px, max(0.0, (bar_hi - planned_entry) if d == "LONG" else (planned_entry - bar_lo)))

    # Exit fill(s)
    exit_vol = float(v[exit_idx]) if (v is not None and exit_idx < len(v)) else None
    if use_realistic_fills and c_spec is not None:
        sim_out = simulate_order_fill(
            d, exit_px,
            symbol=symbol, market=market, spec=c_spec, scenario=sc,
            is_entry=False, order_type=exit_order_type, quantity=filled_qty,
            bar_open=float(o[exit_idx]), bar_high=float(h[exit_idx]), bar_low=float(l[exit_idx]), bar_volume=exit_vol,
            fee_bps_rt_override=fee_bps_rt,
        )
        exit_fill = float(sim_out["fill_price"]) or exit_px
        out_fee_bps = float(sim_out["fee_bps_side"])
        out_ss_bps = float(sim_out["half_spread_bps"]) + float(sim_out["slippage_bps"])
        out_imp_bps = float(sim_out["impact_bps"])

        if 0 < scale_pct < 100 and tp1_hit and exit_reason != "TP1_HIT":
            w1 = scale_pct / 100.0
            tp1_vol = float(v[tp1_exit_idx]) if (v is not None and tp1_exit_idx is not None and tp1_exit_idx < len(v)) else None
            sim_tp1 = simulate_order_fill(
                d, float(tp1),
                symbol=symbol, market=market, spec=c_spec, scenario=sc,
                is_entry=False, order_type="MARKET", quantity=filled_qty * w1,
                bar_volume=tp1_vol, fee_bps_rt_override=fee_bps_rt,
            )
            tp1_fill = float(sim_tp1["fill_price"]) or float(tp1)
            eff_exit_fill = w1 * tp1_fill + (1.0 - w1) * exit_fill
            raw_pts = w1 * ((tp1 - planned_entry) if d == "LONG" else (planned_entry - tp1)) + (1.0 - w1) * ((exit_px - planned_entry) if d == "LONG" else (planned_entry - exit_px))
            filled_pts = w1 * ((tp1_fill - entry_fill) if d == "LONG" else (entry_fill - tp1_fill)) + (1.0 - w1) * ((exit_fill - entry_fill) if d == "LONG" else (entry_fill - exit_fill))
            out_fee_bps = w1 * float(sim_tp1["fee_bps_side"]) + (1.0 - w1) * out_fee_bps
            out_ss_bps = w1 * (float(sim_tp1["half_spread_bps"]) + float(sim_tp1["slippage_bps"])) + (1.0 - w1) * out_ss_bps
            out_imp_bps = w1 * float(sim_tp1["impact_bps"]) + (1.0 - w1) * out_imp_bps
        else:
            eff_exit_fill = exit_fill
            raw_pts = (exit_px - planned_entry) if d == "LONG" else (planned_entry - exit_px)
            filled_pts = (exit_fill - entry_fill) if d == "LONG" else (entry_fill - exit_fill)

        gross_r = raw_pts / risk
        spread_slip_r = (raw_pts - filled_pts) / risk
        eff_fee_bps_rt = in_fee_bps + out_fee_bps
        fee_pts = ((entry_fill + eff_exit_fill) / 2.0) * (eff_fee_bps_rt / 10000.0)
        fee_r = fee_pts / risk
        hold_bars = max(1, exit_idx - entry_idx)
        funding_r, funding_status = compute_funding_cost_r(
            direction=d,
            entry_fill=entry_fill,
            risk=risk,
            hold_hours=hold_bars * (bar_seconds / 3600.0),
            funding_interval_hours=c_spec.funding_interval_hours,
            funding_rate_per_interval=funding_rate_per_interval,
        )
        net_r = gross_r - spread_slip_r - fee_r - funding_r
        cost_r = fee_r + spread_slip_r + funding_r
        slip_spread_bps_rt = round(in_ss_bps + out_ss_bps, 2)
        impact_bps_rt = round(in_imp_bps + out_imp_bps, 2)
    else:
        exit_fill = exit_px
        if 0 < scale_pct < 100 and tp1_hit and exit_reason != "TP1_HIT":
            w1 = scale_pct / 100.0
            raw_pts = w1 * ((tp1 - planned_entry) if d == "LONG" else (planned_entry - tp1)) + (1.0 - w1) * ((exit_px - planned_entry) if d == "LONG" else (planned_entry - exit_px))
        else:
            raw_pts = (exit_px - planned_entry) if d == "LONG" else (planned_entry - exit_px)
        eff_fee_bps_rt = round(cost_pct * 100.0, 2)
        cost_pts = planned_entry * (cost_pct / 100.0)
        gross_r = raw_pts / risk
        fee_r = cost_pts / risk
        spread_slip_r = 0.0
        funding_r = 0.0
        funding_status = "NOT_APPLICABLE"
        cost_r = fee_r
        net_r = gross_r - cost_r
        slip_spread_bps_rt = 0.0
        impact_bps_rt = 0.0
        hold_bars = max(1, exit_idx - entry_idx)

    rr_planned = round(abs(tp1 - planned_entry) / risk, 2) if risk > 0 else 0.0
    if d == "LONG":
        risk_fill = entry_fill - sl
        rr_at_fill = round((tp1 - entry_fill) / risk_fill, 2) if risk_fill > 0 else 0.0
    else:
        risk_fill = sl - entry_fill
        rr_at_fill = round((entry_fill - tp1) / risk_fill, 2) if risk_fill > 0 else 0.0

    post_sl_outcome: Optional[str] = None
    post_sl_tp1_bars: Optional[int] = None
    post_sl_bars_checked = 0
    if exit_reason in ("SL_HIT", "GAP_SL_HIT") and callable(evaluate_post_sl_fn):
        post_sl_outcome, post_sl_tp1_bars, post_sl_bars_checked = evaluate_post_sl_fn(
            h, l, d, tp1, exit_idx, idx, max_hold
        )

    return {
        "filled": True,
        "fill_status": fill_status,
        "entry_idx": entry_idx,
        "exit_idx": exit_idx,
        "planned_entry": planned_entry,
        "exit_px": exit_px,
        "fill": entry_fill,
        "exit_fill": exit_fill,
        "filled_qty": filled_qty,
        "rr_planned": rr_planned,
        "rr_at_fill": rr_at_fill,
        "fees_bps_rt": round(eff_fee_bps_rt, 2),
        "slippage_spread_bps_rt": slip_spread_bps_rt,
        "impact_bps_rt": impact_bps_rt,
        "funding_status": funding_status,
        "exit_reason": exit_reason,
        "hold_bars": hold_bars,
        "gross_r": gross_r,
        "fee_r": fee_r,
        "spread_slip_r": spread_slip_r,
        "funding_r": funding_r,
        "cost_r": cost_r,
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
        "quote_mode": quote_mode,
        "impact_status": impact_status,
        "scenario": sc.name,
    }
