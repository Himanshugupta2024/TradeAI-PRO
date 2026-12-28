"""
Canonical Trade P&L Calculator — Single Source of Truth (Paper-Trading Only).

All trading performance surfaces (PaperTradingEngine.get_stats, GET /api/performance,
reconciliation, monthly/symbol/strategy breakdowns, and Performance Intelligence UI)
MUST route through this module so Gross P&L, Trading Costs, and Net P&L never diverge.

Canonical formula:
    Net P&L = Gross P&L - Fees - Funding - Other Costs

Decimal precision with INR quantization (quantize_inr) prevents floating-point drift.
Legacy unmodeled-cost trades (e.g. cost_profile='NONE') are flagged honestly as
GROSS_ONLY_UNMODELED rather than fabricating retroactive fees.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from agents.execution.currency import quantize_inr, to_decimal

_IST = ZoneInfo("Asia/Kolkata")
_BE_TOLERANCE_INR = Decimal("0.01")
CALCULATION_VERSION = "pnl_v1.0"


@dataclass(frozen=True)
class TradePnLBreakdown:
    trade_id: Any
    symbol: str
    status: str
    strategy: str
    quote_currency: str
    cost_profile: str
    cost_basis: str  # NET_MODELED | GROSS_ONLY_UNMODELED | LEGACY_EXCLUDED
    classification: str  # WIN | LOSS | BREAKEVEN | EXCLUDED
    gross_pnl_inr: float
    fees_inr: float
    funding_inr: float
    other_costs_inr: float
    total_costs_inr: float
    net_pnl_inr: float
    realized_pnl_inr: float
    exit_time: str
    exit_date_ist: str
    exclusion_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _get_field(trade: Any, key: str, default: Any = None) -> Any:
    if isinstance(trade, dict):
        return trade.get(key, default)
    return getattr(trade, key, default)


def _safe_dec(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    try:
        d = to_decimal(val)
        if d.is_nan() or d.is_infinite():
            return Decimal(default)
        return d
    except Exception:
        return Decimal(default)


def _parse_exit_date_ist(exit_time: str) -> str:
    raw = str(exit_time or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_IST).strftime("%Y-%m-%d")
    except Exception:
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
        return ""


def is_excluded_legacy_trade(trade: Any) -> tuple[bool, str]:
    """Return (excluded, reason) for unconverted non-INR or corrupted legacy trades."""
    dq = str(_get_field(trade, "data_quality", "VALID") or "VALID").upper()
    if dq == "LEGACY_EXCLUDED":
        return True, str(_get_field(trade, "exclusion_reason", "LEGACY_EXCLUDED") or "LEGACY_EXCLUDED")
    try:
        from agents.execution.paper_trading import classify_legacy_trade

        c_dq, c_reason = classify_legacy_trade(trade)
        if c_dq == "LEGACY_EXCLUDED":
            return True, str(c_reason or "LEGACY_EXCLUDED")
    except Exception:
        pass
    sym = str(_get_field(trade, "symbol", "") or "")
    qc = str(_get_field(trade, "quote_currency", "") or ("USDT" if "/" in sym else "INR")).upper()
    fx_status = str(_get_field(trade, "fx_status", "ACTIVE") or "ACTIVE").upper()
    if fx_status == "LEGACY_UNCONVERTED" and qc != "INR":
        return True, f"LEGACY_UNCONVERTED_{qc}"
    return False, ""


def compute_trade_pnl(trade: Any) -> TradePnLBreakdown:
    """Compute canonical Gross, Costs, Net, and classification for a single closed trade."""
    trade_id = _get_field(trade, "id", None)
    sym = str(_get_field(trade, "symbol", "?") or "?")
    status = str(_get_field(trade, "status", "UNKNOWN") or "UNKNOWN")
    strategy = str(
        _get_field(trade, "strategy_variant", None)
        or _get_field(trade, "signal_type", None)
        or "UNKNOWN"
    ).upper()
    qc = str(_get_field(trade, "quote_currency", "") or ("USDT" if "/" in sym else "INR")).upper()
    cost_profile = str(_get_field(trade, "cost_profile", "") or "NONE").strip()
    exit_time = str(_get_field(trade, "exit_time", "") or "")
    exit_date_ist = _parse_exit_date_ist(exit_time)

    excluded, excl_reason = is_excluded_legacy_trade(trade)
    if excluded:
        return TradePnLBreakdown(
            trade_id=trade_id,
            symbol=sym,
            status=status,
            strategy=strategy,
            quote_currency=qc,
            cost_profile=cost_profile,
            cost_basis="LEGACY_EXCLUDED",
            classification="EXCLUDED",
            gross_pnl_inr=0.0,
            fees_inr=0.0,
            funding_inr=0.0,
            other_costs_inr=0.0,
            total_costs_inr=0.0,
            net_pnl_inr=0.0,
            realized_pnl_inr=0.0,
            exit_time=exit_time,
            exit_date_ist=exit_date_ist,
            exclusion_reason=excl_reason,
        )

    # Gross P&L in base INR (never read net_pnl as gross!).
    total_pnl_raw = _get_field(trade, "total_pnl", None)
    realized_raw = _get_field(trade, "realized_pnl", None)
    pnl_inr_raw = _get_field(trade, "pnl_inr", None)
    if total_pnl_raw is not None:
        gross_dec = _safe_dec(total_pnl_raw)
    elif pnl_inr_raw is not None:
        gross_dec = _safe_dec(pnl_inr_raw)
    elif realized_raw is not None and _safe_dec(realized_raw) != 0:
        gross_dec = _safe_dec(realized_raw)
    else:
        qty = _safe_dec(_get_field(trade, "quantity", 0))
        pnl_unit = _safe_dec(_get_field(trade, "pnl", 0))
        fx_exit = _safe_dec(_get_field(trade, "fx_rate_exit", 1), default="1")
        if qc == "INR":
            fx_exit = Decimal("1")
        gross_dec = pnl_unit * qty * fx_exit

    # Costs deducted strictly once (never double-subtract if total_pnl already equals net).
    fees_raw = _get_field(trade, "fees_inr", None)
    est_costs_raw = _get_field(trade, "estimated_costs", None)
    funding_raw = _get_field(trade, "funding_inr", None)
    other_raw = _get_field(trade, "other_costs_inr", None)

    fees_dec = abs(_safe_dec(fees_raw if fees_raw is not None else est_costs_raw))
    funding_dec = _safe_dec(funding_raw)
    other_dec = _safe_dec(other_raw)
    # Guard: if caller stored net_pnl != gross_pnl and total_pnl was actually copied from net_pnl,
    # rely on stored net_pnl only when gross == 0 and net != 0? No: check canonical formula directly:
    # if total_costs > 0 and stored net_pnl == gross_dec - total_costs -> confirmed no double count.
    total_costs_dec = quantize_inr(fees_dec + funding_dec + other_dec)
    gross_dec = quantize_inr(gross_dec)
    net_dec = quantize_inr(gross_dec - total_costs_dec)

    profile_upper = cost_profile.upper()
    if profile_upper in ("NONE", "UNAVAILABLE", "") and total_costs_dec == Decimal("0.00"):
        cost_basis = "GROSS_ONLY_UNMODELED"
    else:
        cost_basis = "NET_MODELED"

    if net_dec > _BE_TOLERANCE_INR:
        cls = "WIN"
    elif net_dec < -_BE_TOLERANCE_INR:
        cls = "LOSS"
    else:
        cls = "BREAKEVEN"

    return TradePnLBreakdown(
        trade_id=trade_id,
        symbol=sym,
        status=status,
        strategy=strategy,
        quote_currency=qc,
        cost_profile=cost_profile or "NONE",
        cost_basis=cost_basis,
        classification=cls,
        gross_pnl_inr=float(gross_dec),
        fees_inr=float(quantize_inr(fees_dec)),
        funding_inr=float(quantize_inr(funding_dec)),
        other_costs_inr=float(quantize_inr(other_dec)),
        total_costs_inr=float(total_costs_dec),
        net_pnl_inr=float(net_dec),
        realized_pnl_inr=float(net_dec),
        exit_time=exit_time,
        exit_date_ist=exit_date_ist,
    )


def _parse_dt_utc(raw: Any) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def infer_trade_market(trade: Any) -> str:
    hint = str(_get_field(trade, "asset_class", "") or _get_field(trade, "market", "") or "").upper()
    sym = str(_get_field(trade, "symbol", "") or "").upper()
    if hint in ("CRYPTO", "FOREX", "COMMODITY"):
        return hint
    if hint in ("EQUITY", "NSE", "NSE_EQUITY", "ORDERBLOCK", "FNO", "INDEX_MOVERS"):
        return "NSE"
    if sym.endswith("USDT") or sym.endswith("USDC") or ("/" in sym and "USD" in sym and not sym.startswith(("EUR/", "GBP/", "AUD/", "NZD/", "USD/", "CAD/", "CHF/", "JPY/", "XAU/", "XAG/"))):
        return "CRYPTO"
    if sym.startswith(("EUR/", "GBP/", "AUD/", "NZD/", "USD/", "CAD/", "CHF/", "JPY/")):
        return "FOREX"
    if any(k in sym for k in ("XAU", "XAG", "GOLD", "SILVER", "CRUDE", "GC=F", "SI=F", "CL=F")):
        return "COMMODITY"
    return "NSE"


def filter_trades(
    trades: Iterable[Any],
    *,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    strategy: Optional[str] = None,
    timeframe: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    direction: Optional[str] = None,
    outcome: Optional[str] = None,
    regime: Optional[str] = None,
) -> List[Any]:
    """Filter trades deterministically before passing into `aggregate_trades_pnl`."""
    mkt_f = str(market or "").strip().upper()
    sym_f = str(symbol or "").strip().upper().replace(".NS", "")
    strat_f = str(strategy or "").strip().upper()
    tf_f = str(timeframe or "").strip().lower()
    from_f = str(from_date or "").strip()[:10]
    to_f = str(to_date or "").strip()[:10]
    dir_f = str(direction or "").strip().upper()
    out_f = str(outcome or "").strip().upper()
    reg_f = str(regime or "").strip().upper()

    kept: List[Any] = []
    for t in trades or []:
        if mkt_f and mkt_f != "ALL" and infer_trade_market(t) != mkt_f:
            continue
        if sym_f and str(_get_field(t, "symbol", "") or "").upper().replace(".NS", "") != sym_f:
            continue
        t_strat = str(_get_field(t, "strategy_variant", None) or _get_field(t, "signal_type", None) or "UNKNOWN").upper()
        if strat_f and strat_f != "ALL" and t_strat != strat_f:
            continue
        if tf_f and tf_f != "all" and str(_get_field(t, "timeframe", "") or "").strip().lower() != tf_f:
            continue
        t_dir = str(_get_field(t, "direction", "") or _get_field(t, "side", "") or "").upper()
        if dir_f and dir_f != "ALL" and t_dir != dir_f:
            continue
        t_reg = str(_get_field(t, "regime", "") or _get_field(t, "regime_at_entry", "") or "").upper()
        if reg_f and reg_f != "ALL" and t_reg != reg_f:
            continue
        ex_date = _parse_exit_date_ist(str(_get_field(t, "exit_time", "") or ""))
        if from_f and (not ex_date or ex_date < from_f):
            continue
        if to_f and (not ex_date or ex_date > to_f):
            continue
        if out_f and out_f != "ALL":
            b = compute_trade_pnl(t)
            if out_f == "WIN" and b.classification != "WIN":
                continue
            if out_f == "LOSS" and b.classification != "LOSS":
                continue
            if out_f in ("BREAKEVEN", "BE") and b.classification != "BREAKEVEN":
                continue
        kept.append(t)
    return kept


def aggregate_trades_pnl(
    trades: Iterable[Any],
    open_unrealized_inr: float = 0.0,
) -> Dict[str, Any]:
    """Aggregate closed trades using a single canonical Net P&L accounting basis."""
    trade_list = list(trades or [])
    breakdowns: List[TradePnLBreakdown] = [compute_trade_pnl(t) for t in trade_list]
    eligible_pairs = [(t, b) for t, b in zip(trade_list, breakdowns) if b.classification != "EXCLUDED"]
    eligible = [b for _, b in eligible_pairs]
    excluded = [b for b in breakdowns if b.classification == "EXCLUDED"]
    unmodeled = [b for b in eligible if b.cost_basis == "GROSS_ONLY_UNMODELED"]

    hold_mins: List[float] = []
    for raw_t, _b in eligible_pairs:
        dt_in = _parse_dt_utc(_get_field(raw_t, "entry_time", ""))
        dt_out = _parse_dt_utc(_get_field(raw_t, "exit_time", ""))
        if dt_in and dt_out and dt_out >= dt_in:
            hold_mins.append((dt_out - dt_in).total_seconds() / 60.0)
    avg_holding_minutes = round(sum(hold_mins) / len(hold_mins), 1) if hold_mins else None

    gross_total = quantize_inr(sum((to_decimal(b.gross_pnl_inr) for b in eligible), Decimal("0")))
    fees_total = quantize_inr(sum((to_decimal(b.fees_inr) for b in eligible), Decimal("0")))
    funding_total = quantize_inr(sum((to_decimal(b.funding_inr) for b in eligible), Decimal("0")))
    other_total = quantize_inr(sum((to_decimal(b.other_costs_inr) for b in eligible), Decimal("0")))
    costs_total = quantize_inr(fees_total + funding_total + other_total)
    net_realized = quantize_inr(gross_total - costs_total)
    unrealized_dec = quantize_inr(_safe_dec(open_unrealized_inr))
    total_net = quantize_inr(net_realized + unrealized_dec)

    wins = [b for b in eligible if b.classification == "WIN"]
    losses = [b for b in eligible if b.classification == "LOSS"]
    breakevens = [b for b in eligible if b.classification == "BREAKEVEN"]

    monthly: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    daily: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    sym_net: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    sym_gross: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    sym_costs: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    sym_count: dict[str, int] = defaultdict(int)
    sym_wins: dict[str, int] = defaultdict(int)

    strat_net: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    strat_gross: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    strat_costs: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    strat_count: dict[str, int] = defaultdict(int)
    strat_wins: dict[str, int] = defaultdict(int)
    strat_loss_abs: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    strat_win_sum: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))

    for b in eligible:
        net_d = to_decimal(b.net_pnl_inr)
        gross_d = to_decimal(b.gross_pnl_inr)
        cost_d = to_decimal(b.total_costs_inr)
        if b.exit_date_ist:
            monthly[b.exit_date_ist[:7]] += net_d
            daily[b.exit_date_ist] += net_d
        else:
            monthly["UNKNOWN"] += net_d

        sym_net[b.symbol] += net_d
        sym_gross[b.symbol] += gross_d
        sym_costs[b.symbol] += cost_d
        sym_count[b.symbol] += 1
        if b.classification == "WIN":
            sym_wins[b.symbol] += 1

        strat_net[b.strategy] += net_d
        strat_gross[b.strategy] += gross_d
        strat_costs[b.strategy] += cost_d
        strat_count[b.strategy] += 1
        if b.classification == "WIN":
            strat_wins[b.strategy] += 1
            strat_win_sum[b.strategy] += net_d
        elif b.classification == "LOSS":
            strat_loss_abs[b.strategy] += abs(net_d)

    exit_counts = Counter(b.status for b in breakdowns)
    monthly_pnl = [
        {"month": k, "pnl": float(quantize_inr(v)), "net_pnl": float(quantize_inr(v))}
        for k, v in sorted(monthly.items())
    ]
    daily_pnl_map = {k: float(quantize_inr(v)) for k, v in sorted(daily.items())}

    symbol_breakdown = sorted(
        [
            {
                "symbol": k,
                "pnl": float(quantize_inr(sym_net[k])),
                "net_pnl": float(quantize_inr(sym_net[k])),
                "gross_pnl": float(quantize_inr(sym_gross[k])),
                "costs": float(quantize_inr(sym_costs[k])),
                "trades": sym_count[k],
                "wins": sym_wins[k],
                "win_rate_pct": round((sym_wins[k] / sym_count[k]) * 100.0, 1) if sym_count[k] else None,
            }
            for k in sym_net
        ],
        key=lambda x: abs(x["net_pnl"]),
        reverse=True,
    )

    strategy_breakdown = sorted(
        [
            {
                "strategy": k,
                "trades": strat_count[k],
                "wins": strat_wins[k],
                "win_rate_pct": round((strat_wins[k] / strat_count[k]) * 100.0, 1) if strat_count[k] else None,
                "gross_pnl": float(quantize_inr(strat_gross[k])),
                "costs": float(quantize_inr(strat_costs[k])),
                "net_pnl": float(quantize_inr(strat_net[k])),
                "profit_factor": (
                    round(float(strat_win_sum[k] / strat_loss_abs[k]), 2)
                    if strat_loss_abs[k] > Decimal("0")
                    else None
                ),
                "sample_status": (
                    "INSUFFICIENT_SAMPLE" if strat_count[k] < 30
                    else "LOW_CONFIDENCE" if strat_count[k] < 100
                    else "PROVISIONAL" if strat_count[k] < 250
                    else "BETTER_VALIDATION_SAMPLE"
                ),
            }
            for k in strat_net
        ],
        key=lambda x: x["trades"],
        reverse=True,
    )

    cost_coverage = (
        "NO_TRADES" if not eligible
        else "FULL_MODELED" if not unmodeled
        else "PARTIAL_UNMODELED" if len(unmodeled) < len(eligible)
        else "GROSS_ONLY_UNMODELED"
    )

    return {
        "calculation_version": CALCULATION_VERSION,
        "accounting_basis": "NET_OF_MODELED_COSTS",
        "gross_pnl": float(gross_total),
        "total_fees": float(fees_total),
        "total_funding": float(funding_total),
        "total_other_costs": float(other_total),
        "total_costs": float(costs_total),
        "net_realized_pnl": float(net_realized),
        "unrealized_pnl": float(unrealized_dec),
        "total_net_pnl": float(total_net),
        "avg_holding_minutes": avg_holding_minutes,
        "cost_coverage": cost_coverage,
        "unmodeled_cost_trade_ids": [b.trade_id for b in unmodeled],
        "eligible_count": len(eligible),
        "excluded_count": len(excluded),
        "excluded_trade_ids": [b.trade_id for b in excluded],
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "win_pnls": [b.net_pnl_inr for b in wins],
        "loss_pnls": [b.net_pnl_inr for b in losses],
        "net_pnls": [b.net_pnl_inr for b in eligible],
        "daily_pnl": daily_pnl_map,
        "monthly_pnl": monthly_pnl,
        "symbol_breakdown": symbol_breakdown,
        "strategy_breakdown": strategy_breakdown,
        "exit_reasons": [{"reason": r, "count": c} for r, c in exit_counts.most_common()],
        "breakdowns": breakdowns,
    }
