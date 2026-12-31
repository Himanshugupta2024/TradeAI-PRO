"""
Round-trip transaction-cost estimate for a closed paper trade.

Reuses the same statutory profiles as the backtester so paper results and
backtests agree: delivery ~29.3 bps round trip, intraday ~8.25 bps, before
slippage. Paper fills already assume no slippage, so only statutory charges
are deducted here.

Crypto pairs are outside the NSE cost model and return a zero-cost profile
rather than a made-up number.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from agents.backtester.costs import DELIVERY, INTRADAY

ZERO_COST = {
    "profile": "NONE",
    "buy_cost": 0.0,
    "sell_cost": 0.0,
    "total_cost": 0.0,
    "roundtrip_bps": 0.0,
    "effective_bps": 0.0,
    "spread_cost": 0.0,
    "swap_cost": 0.0,
    "nights_held": 0,
}


def _nights_held(entry_time: str, exit_time: str) -> int:
    if not entry_time or not exit_time:
        return 0
    try:
        en = datetime.fromisoformat(str(entry_time).replace("Z", "+00:00"))
        ex = datetime.fromisoformat(str(exit_time).replace("Z", "+00:00"))
        if en.tzinfo is None:
            en = en.replace(tzinfo=timezone.utc)
        if ex.tzinfo is None:
            ex = ex.replace(tzinfo=timezone.utc)
        return max(0, (ex.astimezone(timezone.utc).date() - en.astimezone(timezone.utc).date()).days)
    except Exception:
        return 0


def _resolve_global_asset_class(symbol: str, signal_type: str = "") -> str:
    sig_u = str(signal_type or "").upper()
    sym_u = str(symbol or "").upper()
    try:
        from config import settings as _cfg

        comm_syms = {str(k).upper() for k in (getattr(_cfg, "COMMODITY_SYMBOLS", {}) or {}).keys()}
    except Exception:
        comm_syms = set()
    if sig_u.startswith("COMMODITY") or sym_u in comm_syms:
        return "COMMODITY"
    from agents.execution.currency import resolve_instrument_identity

    ac, _, _ = resolve_instrument_identity(sym_u)
    return str(ac or "EQUITY").upper()


def cost_profile_for(symbol: str, signal_type: str):
    """Delivery for swing/positional/default equity, intraday only when explicitly intraday; None for crypto."""
    upper = str(symbol or "").upper()
    if "/" in upper or upper.endswith("USDT"):
        return None
    sig = str(signal_type or "").upper()
    if any(k in sig for k in ("INTRADAY", "MIS", "ORB", "SCALP", "VWAP")):
        return INTRADAY
    # Default equity (SWING, COMBINED, NEXT_DAY, RESEARCH, BREAKOUT, etc.) requires CNC delivery (~29.3 bps)
    return DELIVERY


def estimate_trade_costs(
    *,
    entry_price: float,
    exit_price: float,
    quantity: float,
    symbol: str,
    signal_type: str = "",
    include_crypto_ref: bool = False,
    include_global_ref: bool = False,
    entry_time: str = "",
    exit_time: str = "",
    swap_bps_per_day: float | None = None,
) -> dict:
    entry = float(entry_price or 0.0)
    exit_ = float(exit_price or 0.0)
    qty = float(quantity or 0.0)
    ac_u = _resolve_global_asset_class(symbol, signal_type) if (include_crypto_ref or include_global_ref) else ""
    profile = cost_profile_for(symbol, signal_type)
    if profile is None or (include_global_ref and ac_u in ("FOREX", "COMMODITY")):
        if (include_crypto_ref or include_global_ref) and entry > 0 and exit_ > 0 and qty > 0:
            try:
                from agents.execution.contract_specs import (
                    _COMMODITY_SPECS,
                    _COMMODITY_DEFAULT_SPEC,
                    _CRYPTO_SPOT_SPEC,
                    _FOREX_JPY_SPEC,
                    _FOREX_MAJOR_SPEC,
                )

                spec = None
                prof_label = ""
                include_spread_swap = False
                default_swap_bps = 0.0
                if ac_u == "CRYPTO":
                    spec = _CRYPTO_SPOT_SPEC
                    prof_label = "CRYPTO_ESTIMATED_REF"
                elif include_global_ref and ac_u == "FOREX":
                    spec = _FOREX_JPY_SPEC if "JPY" in str(symbol or "").upper() else _FOREX_MAJOR_SPEC
                    prof_label = "FOREX_ESTIMATED_REF"
                    include_spread_swap = True
                    default_swap_bps = float(os.getenv("FOREX_SWAP_BPS_PER_DAY", "0.75"))
                elif include_global_ref and ac_u == "COMMODITY":
                    spec = _COMMODITY_SPECS.get(str(symbol or "").upper(), _COMMODITY_DEFAULT_SPEC)
                    prof_label = "COMMODITY_ESTIMATED_REF"
                    include_spread_swap = True
                    default_swap_bps = float(os.getenv("COMMODITY_SWAP_BPS_PER_DAY", "0.50"))
                if spec is not None:
                    side_bps = float(spec.taker_fee_bps_per_side)
                    buy_notional = entry * qty
                    sell_notional = exit_ * qty
                    avg_notional = (buy_notional + sell_notional) / 2.0
                    buy_cost = buy_notional * side_bps / 10_000.0
                    sell_cost = sell_notional * side_bps / 10_000.0
                    spread_bps = float(spec.default_spread_bps) if include_spread_swap else 0.0
                    spread_cost = avg_notional * spread_bps / 10_000.0
                    nights = _nights_held(entry_time, exit_time) if include_spread_swap else 0
                    eff_swap_rate = float(swap_bps_per_day) if swap_bps_per_day is not None else default_swap_bps
                    swap_cost = (avg_notional * max(0.0, eff_swap_rate) * nights / 10_000.0) if (include_spread_swap and nights > 0) else 0.0
                    total = buy_cost + sell_cost + spread_cost + swap_cost
                    rt_bps = side_bps * 2.0 + spread_bps + (max(0.0, eff_swap_rate) * nights if include_spread_swap else 0.0)
                    return {
                        "profile": prof_label,
                        "spec_source": spec.spec_source,
                        "buy_cost": round(buy_cost, 6),
                        "sell_cost": round(sell_cost, 6),
                        "spread_cost": round(spread_cost, 6),
                        "swap_cost": round(swap_cost, 6),
                        "nights_held": nights,
                        "total_cost": round(total, 6),
                        "roundtrip_bps": round(rt_bps, 2),
                        "effective_bps": round(total / avg_notional * 10_000.0, 2) if avg_notional > 0 else 0.0,
                    }
            except Exception:
                pass
        return dict(ZERO_COST)

    if entry <= 0 or exit_ <= 0 or qty <= 0:
        out = dict(ZERO_COST)
        out["profile"] = profile.name
        return out

    buy_notional = entry * qty
    sell_notional = exit_ * qty
    buy_cost = buy_notional * profile.buy_bps() / 10_000.0
    sell_cost = sell_notional * profile.sell_bps() / 10_000.0
    total = buy_cost + sell_cost
    average_notional = (buy_notional + sell_notional) / 2.0

    return {
        "profile": profile.name,
        "buy_cost": round(buy_cost, 2),
        "sell_cost": round(sell_cost, 2),
        "total_cost": round(total, 2),
        "roundtrip_bps": round(profile.roundtrip_bps(), 2),
        "effective_bps": round(total / average_notional * 10_000.0, 2) if average_notional > 0 else 0.0,
    }
