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

from agents.backtester.costs import DELIVERY, INTRADAY

ZERO_COST = {
    "profile": "NONE",
    "buy_cost": 0.0,
    "sell_cost": 0.0,
    "total_cost": 0.0,
    "roundtrip_bps": 0.0,
    "effective_bps": 0.0,
}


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
) -> dict:
    entry = float(entry_price or 0.0)
    exit_ = float(exit_price or 0.0)
    qty = float(quantity or 0.0)
    profile = cost_profile_for(symbol, signal_type)
    if profile is None:
        if include_crypto_ref and entry > 0 and exit_ > 0 and qty > 0:
            try:
                from agents.execution.currency import resolve_instrument_identity
                from agents.execution.contract_specs import _CRYPTO_SPOT_SPEC

                ac, _, _ = resolve_instrument_identity(symbol)
                if str(ac or "").upper() == "CRYPTO":
                    side_bps = float(_CRYPTO_SPOT_SPEC.taker_fee_bps_per_side)
                    buy_notional = entry * qty
                    sell_notional = exit_ * qty
                    buy_cost = buy_notional * side_bps / 10_000.0
                    sell_cost = sell_notional * side_bps / 10_000.0
                    total = buy_cost + sell_cost
                    avg_notional = (buy_notional + sell_notional) / 2.0
                    return {
                        "profile": "CRYPTO_ESTIMATED_REF",
                        "buy_cost": round(buy_cost, 6),
                        "sell_cost": round(sell_cost, 6),
                        "total_cost": round(total, 6),
                        "roundtrip_bps": round(side_bps * 2.0, 2),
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
