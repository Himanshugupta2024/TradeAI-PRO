"""
Exchange Contract Specs & Realistic Paper-Fill Simulation (Strict Paper-Only).

Provides Decimal-safe execution realism across NSE Equities, NSE Futures,
Crypto Spot/Perp, and Forex without mutating existing NSE statutory profiles
in `agents/execution/trade_costs.py`.

All default spread/slippage/fee constants are explicitly tagged as
`ESTIMATED_REFERENCE_PROFILE` (never represented as live broker quotes).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple

from agents.execution.currency import to_decimal
from agents.execution.trade_costs import estimate_trade_costs


@dataclass(frozen=True)
class ContractSpec:
    market: str
    tick_size: Decimal
    lot_size: Decimal
    qty_step: Decimal
    default_spread_bps: Decimal
    default_slippage_bps: Decimal
    taker_fee_bps_per_side: Decimal
    funding_interval_hours: int
    spec_source: str = "ESTIMATED_REFERENCE_PROFILE"


def _spec_from_yaml(section: str, key: str, fallback: ContractSpec) -> ContractSpec:
    try:
        from config.market_rules import get_contract_spec_dict

        d = get_contract_spec_dict(section, key)
        if not d:
            return fallback
        return ContractSpec(
            market=str(d.get("market") or fallback.market),
            tick_size=Decimal(str(d.get("tick_size", fallback.tick_size))),
            lot_size=Decimal(str(d.get("lot_size", fallback.lot_size))),
            qty_step=Decimal(str(d.get("qty_step", fallback.qty_step))),
            default_spread_bps=Decimal(str(d.get("default_spread_bps", fallback.default_spread_bps))),
            default_slippage_bps=Decimal(str(d.get("default_slippage_bps", fallback.default_slippage_bps))),
            taker_fee_bps_per_side=Decimal(str(d.get("taker_fee_bps_per_side", fallback.taker_fee_bps_per_side))),
            funding_interval_hours=int(d.get("funding_interval_hours", fallback.funding_interval_hours)),
            spec_source=str(d.get("spec_source") or fallback.spec_source),
        )
    except Exception:
        return fallback


_NSE_EQUITY_SPEC = _spec_from_yaml(
    "contract_specs",
    "NSE_EQUITY",
    ContractSpec(
        market="NSE_EQUITY",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        qty_step=Decimal("1"),
        default_spread_bps=Decimal("3.0"),
        default_slippage_bps=Decimal("5.0"),
        taker_fee_bps_per_side=Decimal("0.0"),  # covered by statutory trade_costs.py
        funding_interval_hours=0,
    ),
)

_CRYPTO_SPOT_SPEC = _spec_from_yaml(
    "contract_specs",
    "CRYPTO_SPOT",
    ContractSpec(
        market="CRYPTO_SPOT",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("0.0001"),
        qty_step=Decimal("0.0001"),
        default_spread_bps=Decimal("4.0"),
        default_slippage_bps=Decimal("5.0"),
        taker_fee_bps_per_side=Decimal("10.0"),  # ~0.10% typical spot taker
        funding_interval_hours=0,
    ),
)

_CRYPTO_PERP_SPEC = _spec_from_yaml(
    "contract_specs",
    "CRYPTO_PERP",
    ContractSpec(
        market="CRYPTO_PERP",
        tick_size=Decimal("0.10"),
        lot_size=Decimal("0.001"),
        qty_step=Decimal("0.001"),
        default_spread_bps=Decimal("3.0"),
        default_slippage_bps=Decimal("5.0"),
        taker_fee_bps_per_side=Decimal("5.0"),  # ~0.05% typical perp taker
        funding_interval_hours=8,
    ),
)

_FOREX_MAJOR_SPEC = _spec_from_yaml(
    "contract_specs",
    "FOREX",
    ContractSpec(
        market="FOREX",
        tick_size=Decimal("0.0001"),
        lot_size=Decimal("1000"),  # micro-lot reference
        qty_step=Decimal("1"),
        default_spread_bps=Decimal("1.5"),
        default_slippage_bps=Decimal("1.0"),
        taker_fee_bps_per_side=Decimal("0.5"),
        funding_interval_hours=24,
    ),
)

_FOREX_JPY_SPEC = _spec_from_yaml(
    "contract_specs",
    "FOREX_JPY",
    ContractSpec(
        market="FOREX_JPY",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1000"),
        qty_step=Decimal("1"),
        default_spread_bps=Decimal("1.5"),
        default_slippage_bps=Decimal("1.0"),
        taker_fee_bps_per_side=Decimal("0.5"),
        funding_interval_hours=24,
    ),
)

_INDEX_FUTURES_SPECS: Dict[str, ContractSpec] = {
    "NIFTY": _spec_from_yaml(
        "index_futures_specs",
        "NIFTY",
        ContractSpec(
            market="NSE_FUTURES",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("75"),
            qty_step=Decimal("75"),
            default_spread_bps=Decimal("1.5"),
            default_slippage_bps=Decimal("2.5"),
            taker_fee_bps_per_side=Decimal("2.0"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "BANKNIFTY": _spec_from_yaml(
        "index_futures_specs",
        "BANKNIFTY",
        ContractSpec(
            market="NSE_FUTURES",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("30"),
            qty_step=Decimal("30"),
            default_spread_bps=Decimal("2.0"),
            default_slippage_bps=Decimal("3.0"),
            taker_fee_bps_per_side=Decimal("2.0"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "FINNIFTY": _spec_from_yaml(
        "index_futures_specs",
        "FINNIFTY",
        ContractSpec(
            market="NSE_FUTURES",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("65"),
            qty_step=Decimal("65"),
            default_spread_bps=Decimal("2.5"),
            default_slippage_bps=Decimal("3.5"),
            taker_fee_bps_per_side=Decimal("2.0"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
}


_COMMODITY_DEFAULT_SPEC = _spec_from_yaml(
    "contract_specs",
    "COMMODITY_DEFAULT",
    ContractSpec(
        market="COMMODITY",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        qty_step=Decimal("1"),
        default_spread_bps=Decimal("3.0"),
        default_slippage_bps=Decimal("4.0"),
        taker_fee_bps_per_side=Decimal("2.5"),  # estimated reference incl. brokerage/CTT proxy
        funding_interval_hours=0,
        spec_source="STATIC_REFERENCE_LOT_SPEC",
    ),
)

_COMMODITY_SPECS: Dict[str, ContractSpec] = {
    "GOLD": _spec_from_yaml(
        "commodity_specs",
        "GOLD",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.10"),
            lot_size=Decimal("10"),  # GOLDM reference (100g = 10 × 10g quotes)
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("2.0"),
            default_slippage_bps=Decimal("3.0"),
            taker_fee_bps_per_side=Decimal("2.0"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "SILVER": _spec_from_yaml(
        "commodity_specs",
        "SILVER",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.005"),
            lot_size=Decimal("5"),  # SILVERM reference (5kg)
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("3.0"),
            default_slippage_bps=Decimal("4.0"),
            taker_fee_bps_per_side=Decimal("2.5"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "CRUDEOIL": _spec_from_yaml(
        "commodity_specs",
        "CRUDEOIL",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("10"),  # CRUDEOILM reference (10 bbl)
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("3.0"),
            default_slippage_bps=Decimal("4.0"),
            taker_fee_bps_per_side=Decimal("2.5"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "BRENT": _spec_from_yaml(
        "commodity_specs",
        "BRENT",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("3.0"),
            default_slippage_bps=Decimal("4.0"),
            taker_fee_bps_per_side=Decimal("2.5"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "NATURALGAS": _spec_from_yaml(
        "commodity_specs",
        "NATURALGAS",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.001"),
            lot_size=Decimal("1250"),
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("5.0"),
            default_slippage_bps=Decimal("6.0"),
            taker_fee_bps_per_side=Decimal("3.0"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
    "COPPER": _spec_from_yaml(
        "commodity_specs",
        "COPPER",
        ContractSpec(
            market="COMMODITY",
            tick_size=Decimal("0.0005"),
            lot_size=Decimal("2500"),
            qty_step=Decimal("1"),
            default_spread_bps=Decimal("3.0"),
            default_slippage_bps=Decimal("4.0"),
            taker_fee_bps_per_side=Decimal("2.5"),
            funding_interval_hours=0,
            spec_source="STATIC_REFERENCE_LOT_SPEC",
        ),
    ),
}
_COMMODITY_SPECS["GOLDM"] = _COMMODITY_SPECS["GOLD"]
_COMMODITY_SPECS["SILVERM"] = _COMMODITY_SPECS["SILVER"]
_COMMODITY_SPECS["CRUDEOILM"] = _COMMODITY_SPECS["CRUDEOIL"]


def _price_tier_crypto_tick(ref: Decimal) -> Decimal:
    """Price-aware fallback tick size so sub-$20 crypto never rounds to $0.01 / $0.10."""
    if ref <= Decimal("0"):
        return Decimal("0.00001")
    if ref < Decimal("0.0001"):
        return Decimal("0.00000001")
    if ref < Decimal("0.01"):
        return Decimal("0.000001")
    if ref < Decimal("0.1"):
        return Decimal("0.00001")
    if ref < Decimal("1"):
        return Decimal("0.0001")
    if ref < Decimal("10"):
        return Decimal("0.001")
    return Decimal("0.01")


def effective_tick_size(
    spec: ContractSpec,
    reference_price: float | Decimal,
    symbol: str = "",
) -> Tuple[Decimal, bool]:
    """Return `(tick_size, was_adjusted)` with exchange-safe crypto precision.

    Prevents static `CRYPTO_SPOT.tick_size = 0.01` / `CRYPTO_PERP.tick_size = 0.10`
    from corrupting low-price coins (e.g. DOGE 0.04645 -> 0.05 = +7.64% fake slippage).
    """
    base_tick = spec.tick_size
    if spec.market not in ("CRYPTO_SPOT", "CRYPTO_PERP"):
        return base_tick, False
    ref = to_decimal(reference_price)
    if symbol:
        try:
            from agents.intraday_engine.types import get_instrument_tick_size
            sym_tick = Decimal(str(get_instrument_tick_size(symbol)))
            if sym_tick > Decimal("0") and (ref <= Decimal("0") or sym_tick <= ref * Decimal("0.001")):
                return sym_tick, sym_tick != base_tick
        except Exception:
            pass
    if ref > Decimal("0") and base_tick > ref * Decimal("0.0005"):
        adj = _price_tier_crypto_tick(ref)
        if adj < base_tick:
            return adj, True
    return base_tick, False


def resolve_contract_spec(symbol: str, *, market_hint: str = "") -> ContractSpec:
    """Resolve Decimal contract specifications for NSE, F&O, Crypto, Forex, or Commodity."""
    sym = str(symbol or "").strip().upper()
    hint = str(market_hint or "").strip().upper()

    if hint in ("COMMODITY", "MCX") or sym in ("GC=F", "SI=F", "CL=F", "BZ=F", "NG=F", "HG=F"):
        ticker_map = {"GC=F": "GOLD", "SI=F": "SILVER", "CL=F": "CRUDEOIL", "BZ=F": "BRENT", "NG=F": "NATURALGAS", "HG=F": "COPPER"}
        key = ticker_map.get(sym, sym)
        return _COMMODITY_SPECS.get(key, _COMMODITY_DEFAULT_SPEC)
    if hint == "CRYPTO_PERP":
        base = _CRYPTO_PERP_SPEC
        try:
            from agents.intraday_engine.types import get_instrument_tick_size
            sym_tick = Decimal(str(get_instrument_tick_size(sym)))
            if sym_tick > Decimal("0") and sym_tick != base.tick_size:
                return replace(base, tick_size=sym_tick)
        except Exception:
            pass
        return base
    if hint == "CRYPTO" or hint == "CRYPTO_SPOT" or sym.endswith("USDT") or sym.endswith("FDUSD"):
        base = _CRYPTO_PERP_SPEC if "PERP" in sym else _CRYPTO_SPOT_SPEC
        try:
            from agents.intraday_engine.types import get_instrument_tick_size
            sym_tick = Decimal(str(get_instrument_tick_size(sym)))
            if sym_tick > Decimal("0") and sym_tick != base.tick_size:
                return replace(base, tick_size=sym_tick)
        except Exception:
            pass
        return base
    if hint == "FOREX" or (len(sym) == 7 and sym[3] in ("/", "_") and sym.replace("/", "").replace("_", "").isalpha()):
        return _FOREX_JPY_SPEC if "JPY" in sym else _FOREX_MAJOR_SPEC

    clean_root = sym.replace(".NS", "").replace("FUT", "").strip()
    if hint in ("FUTURES", "FNO", "NSE_FUTURES") and clean_root in _INDEX_FUTURES_SPECS:
        return _INDEX_FUTURES_SPECS[clean_root]
    if clean_root in _INDEX_FUTURES_SPECS and sym.endswith("FUT"):
        return _INDEX_FUTURES_SPECS[clean_root]
    return _NSE_EQUITY_SPEC


def quantize_price_to_tick(price: float | Decimal, tick_size: Decimal) -> Decimal:
    """Round price to the nearest exchange tick size."""
    p = to_decimal(price)
    if tick_size <= Decimal("0"):
        return p
    return (p / tick_size).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick_size


def quantize_qty_to_step(quantity: float | Decimal, step_size: Decimal) -> Decimal:
    """Round quantity DOWN to exchange step/lot size so risk caps are never exceeded."""
    q = to_decimal(quantity)
    if q <= Decimal("0") or step_size <= Decimal("0"):
        return Decimal("0")
    return (q / step_size).to_integral_value(rounding=ROUND_DOWN) * step_size


def simulate_realistic_fill(
    direction: str,
    reference_price: float | Decimal,
    *,
    spec: ContractSpec,
    is_entry: bool = True,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    slippage_bps: Optional[float] = None,
    symbol: str = "",
) -> Dict[str, Any]:
    """
    Compute realistic side-aware paper fill incorporating bid/ask spread and
    adverse slippage (BUY fills higher, SELL fills lower).
    """
    d = str(direction or "LONG").strip().upper()
    is_buy = (d in ("LONG", "BUY")) if is_entry else (d in ("SHORT", "SELL"))
    ref = to_decimal(reference_price)
    ts_iso = datetime.now(timezone.utc).isoformat()
    if ref <= Decimal("0"):
        return {"fill_price": 0.0, "spread_cost_bps": 0.0, "slippage_bps": 0.0, "source": "INVALID_PRICE", "timestamp_utc": ts_iso}

    if bid is not None and ask is not None and bid > 0 and ask >= bid:
        base_px = to_decimal(ask if is_buy else bid)
        mid = (to_decimal(bid) + to_decimal(ask)) / Decimal("2")
        spread_bps = ((to_decimal(ask) - to_decimal(bid)) / mid * Decimal("10000")) if mid > 0 else Decimal("0")
        half_spread_bps = spread_bps / Decimal("2")
        quote_mode = "BID_ASK_LIVE"
    else:
        half_spread_bps = spec.default_spread_bps / Decimal("2")
        mult_sp = Decimal("1") + (half_spread_bps / Decimal("10000")) * (Decimal("1") if is_buy else Decimal("-1"))
        base_px = ref * mult_sp
        quote_mode = "ESTIMATED_SPREAD"

    slip_b = to_decimal(slippage_bps) if slippage_bps is not None else spec.default_slippage_bps
    if slip_b < Decimal("0"):
        slip_b = Decimal("0")
    mult_sl = Decimal("1") + (slip_b / Decimal("10000")) * (Decimal("1") if is_buy else Decimal("-1"))
    raw_fill = base_px * mult_sl
    eff_tick, tick_adjusted = effective_tick_size(spec, ref, symbol=symbol)
    tick_fill = quantize_price_to_tick(raw_fill, eff_tick)

    return {
        "fill_price": float(tick_fill),
        "raw_fill_price": float(raw_fill),
        "reference_price": float(ref),
        "tick_size_used": str(eff_tick),
        "tick_adjusted": tick_adjusted,
        "timestamp_utc": ts_iso,
        "side": "BUY" if is_buy else "SELL",
        "half_spread_bps": round(float(half_spread_bps), 3),
        "slippage_bps": round(float(slip_b), 3),
        "quote_mode": quote_mode,
        "paper_only": True,
    }


def compute_roundtrip_cost_breakdown(symbol: str, *, market_hint: str = "") -> Dict[str, Any]:
    """Single source of truth for round-trip fees + spread + slippage bps matching backtest fills."""
    from agents.backtester.costs import DELIVERY

    spec = resolve_contract_spec(symbol, market_hint=market_hint)
    if spec.market == "NSE_EQUITY":
        fee_bps_rt = round(float(DELIVERY.roundtrip_bps()), 2)
        fee_source = "NSE_DELIVERY_STATUTORY"
    else:
        fee_bps_rt = round(float(spec.taker_fee_bps_per_side * Decimal("2")), 2)
        fee_source = spec.spec_source
    # simulate_realistic_fill charges half-spread + slippage on entry and exit
    spread_bps_rt = round(float(spec.default_spread_bps), 2)
    slippage_bps_rt = round(float(spec.default_slippage_bps * Decimal("2")), 2)
    slip_spread_bps_rt = round(spread_bps_rt + slippage_bps_rt, 2)
    total_bps_rt = round(fee_bps_rt + slip_spread_bps_rt, 2)
    return {
        "spec": spec,
        "market": spec.market,
        "fee_bps_rt": fee_bps_rt,
        "spread_bps_rt": spread_bps_rt,
        "slippage_bps_rt": slippage_bps_rt,
        "slip_spread_bps_rt": slip_spread_bps_rt,
        "total_bps_rt": total_bps_rt,
        "total_frac_rt": total_bps_rt / 10000.0,
        "cost_source": f"BACKTEST_MATCH_{fee_source}",
    }


def estimate_market_all_in_costs(
    *,
    symbol: str,
    direction: str,
    entry_price: float,
    exit_price: float,
    quantity: float,
    signal_type: str = "",
    market_hint: str = "",
    holding_hours: float = 0.0,
    funding_rate_8h: Optional[float] = None,
    rollover_bps: float = 0.0,
) -> Dict[str, Any]:
    """
    Estimate all-in round-trip execution cost including NSE statutory fees
    (via `trade_costs.py`), estimated Crypto/Forex taker fees, optional Crypto
    8h funding accrual, and optional F&O rollover cost.
    """
    spec = resolve_contract_spec(symbol, market_hint=market_hint)
    qty_d = to_decimal(quantity)
    avg_notional = ((to_decimal(entry_price) + to_decimal(exit_price)) / Decimal("2")) * qty_d
    if avg_notional <= Decimal("0"):
        return {
            "market": spec.market,
            "cost_basis": spec.spec_source,
            "trading_fee": 0.0,
            "funding_cost": 0.0,
            "rollover_cost": 0.0,
            "total_cost": 0.0,
        }

    if spec.market == "NSE_EQUITY":
        nse_est = estimate_trade_costs(
            entry_price=entry_price,
            exit_price=exit_price,
            quantity=quantity,
            symbol=symbol,
            signal_type=signal_type,
        )
        trading_fee = to_decimal(nse_est["total_cost"])
        cost_basis = f"NSE_STATUTORY:{nse_est['profile']}"
    else:
        fee_bps_rt = spec.taker_fee_bps_per_side * Decimal("2")
        trading_fee = (avg_notional * fee_bps_rt / Decimal("10000"))
        cost_basis = f"ESTIMATED_FEE_PROFILE:{spec.market}"

    funding_cost = Decimal("0")
    if spec.funding_interval_hours > 0 and holding_hours > 0 and funding_rate_8h is not None:
        periods = Decimal(str(math.floor(holding_hours / spec.funding_interval_hours)))
        d = str(direction or "LONG").strip().upper()
        # Positive funding: LONG pays (+cost), SHORT receives (-cost).
        sign = Decimal("1") if d in ("LONG", "BUY") else Decimal("-1")
        funding_cost = avg_notional * to_decimal(funding_rate_8h) * periods * sign

    roll_cost = (avg_notional * to_decimal(max(0.0, rollover_bps)) / Decimal("10000"))
    total = (trading_fee + funding_cost + roll_cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "market": spec.market,
        "cost_basis": cost_basis,
        "trading_fee": float(trading_fee.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "funding_cost": float(funding_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "rollover_cost": float(roll_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "total_cost": float(total),
        "spec": {k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(spec).items()},
    }
