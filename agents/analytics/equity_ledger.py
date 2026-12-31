"""
Authoritative Equity Ledger (Read-Only Reconstruction, Zero Fabrication).

Formula:
    Equity = Initial Capital + Deposits - Withdrawals + Net Realized P&L + Unrealized P&L

Fees and other modeled trading costs are deducted strictly once via
`performance_calculator.compute_trade_pnl`. Raw persisted `equity_history` rows
are never overwritten or smoothed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional

from agents.analytics.performance_calculator import compute_trade_pnl
from agents.execution.currency import quantize_inr, to_decimal

_IST = timezone(timedelta(hours=5, minutes=30))


def _parse_sort_ts(raw: str) -> float:
    txt = str(raw or "").strip()
    if not txt:
        return 0.0
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def build_equity_ledger(
    initial_capital: float,
    closed_trades: Iterable[Any],
    capital_events: Optional[Iterable[Dict[str, Any]]] = None,
    unrealized_pnl: float = 0.0,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Build chronological authoritative Net Equity ledger without mutating source records."""
    init_dec = quantize_inr(to_decimal(initial_capital or 0.0))
    unrealized_dec = quantize_inr(to_decimal(unrealized_pnl or 0.0))

    events: List[tuple[float, int, Dict[str, Any]]] = []

    for idx, ev in enumerate(capital_events or []):
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or ev.get("event_type") or "").upper()
        if ev_type not in ("DEPOSIT", "WITHDRAWAL"):
            continue
        amt = abs(to_decimal(ev.get("amount") or 0.0))
        ts_str = str(ev.get("timestamp") or "")
        events.append((_parse_sort_ts(ts_str), idx, {
            "kind": ev_type,
            "timestamp": ts_str,
            "amount": amt,
            "note": str(ev.get("note") or ""),
        }))

    for idx, t in enumerate(closed_trades or []):
        b = compute_trade_pnl(t)
        if b.classification == "EXCLUDED":
            continue
        events.append((_parse_sort_ts(b.exit_time), 10000 + idx, {
            "kind": "TRADE_CLOSE",
            "timestamp": b.exit_time,
            "breakdown": b,
        }))

    events.sort(key=lambda item: (item[0], item[1]))

    deposits_dec = Decimal("0")
    withdrawals_dec = Decimal("0")
    realized_dec = Decimal("0")
    gross_cum_dec = Decimal("0")
    costs_cum_dec = Decimal("0")
    equity_dec = init_dec

    curve: List[Dict[str, Any]] = [
        {
            "timestamp": "",
            "event_type": "INITIAL_CAPITAL",
            "trade_id": None,
            "symbol": None,
            "gross_pnl": 0.0,
            "costs": 0.0,
            "net_pnl": 0.0,
            "realized_cumulative": 0.0,
            "unrealized_pnl": 0.0,
            "equity": float(init_dec),
        }
    ]

    for _, _, ev in events:
        kind = ev["kind"]
        if kind == "DEPOSIT":
            amt = quantize_inr(ev["amount"])
            deposits_dec += amt
            equity_dec = quantize_inr(equity_dec + amt)
            curve.append({
                "timestamp": ev["timestamp"],
                "event_type": "DEPOSIT",
                "trade_id": None,
                "symbol": None,
                "gross_pnl": 0.0,
                "costs": 0.0,
                "net_pnl": float(amt),
                "realized_cumulative": float(realized_dec),
                "unrealized_pnl": 0.0,
                "equity": float(equity_dec),
            })
        elif kind == "WITHDRAWAL":
            amt = quantize_inr(ev["amount"])
            withdrawals_dec += amt
            equity_dec = quantize_inr(equity_dec - amt)
            curve.append({
                "timestamp": ev["timestamp"],
                "event_type": "WITHDRAWAL",
                "trade_id": None,
                "symbol": None,
                "gross_pnl": 0.0,
                "costs": 0.0,
                "net_pnl": float(-amt),
                "realized_cumulative": float(realized_dec),
                "unrealized_pnl": 0.0,
                "equity": float(equity_dec),
            })
        else:
            b = ev["breakdown"]
            g = quantize_inr(to_decimal(b.gross_pnl_inr))
            c = quantize_inr(to_decimal(b.total_costs_inr))
            n = quantize_inr(to_decimal(b.net_pnl_inr))
            gross_cum_dec = quantize_inr(gross_cum_dec + g)
            costs_cum_dec = quantize_inr(costs_cum_dec + c)
            realized_dec = quantize_inr(realized_dec + n)
            equity_dec = quantize_inr(init_dec + deposits_dec - withdrawals_dec + realized_dec)
            curve.append({
                "timestamp": b.exit_time,
                "event_type": "TRADE_CLOSE",
                "trade_id": b.trade_id,
                "symbol": b.symbol,
                "gross_pnl": float(g),
                "costs": float(c),
                "net_pnl": float(n),
                "cost_basis": b.cost_basis,
                "realized_cumulative": float(realized_dec),
                "unrealized_pnl": 0.0,
                "equity": float(equity_dec),
            })

    final_cash_equity = quantize_inr(init_dec + deposits_dec - withdrawals_dec + realized_dec)
    final_total_equity = quantize_inr(final_cash_equity + unrealized_dec)

    if unrealized_dec != Decimal("0.00"):
        curve.append({
            "timestamp": now_iso or datetime.now(timezone.utc).astimezone(_IST).isoformat(),
            "event_type": "OPEN_MTM",
            "trade_id": None,
            "symbol": None,
            "gross_pnl": 0.0,
            "costs": 0.0,
            "net_pnl": 0.0,
            "realized_cumulative": float(realized_dec),
            "unrealized_pnl": float(unrealized_dec),
            "equity": float(final_total_equity),
        })

    return {
        "accounting_basis": "NET_OF_MODELED_COSTS",
        "initial_capital": float(init_dec),
        "deposits": float(quantize_inr(deposits_dec)),
        "withdrawals": float(quantize_inr(withdrawals_dec)),
        "gross_realized_pnl": float(gross_cum_dec),
        "total_costs": float(costs_cum_dec),
        "net_realized_pnl": float(realized_dec),
        "unrealized_pnl": float(unrealized_dec),
        "cash_equity": float(final_cash_equity),
        "ledger_equity": float(final_total_equity),
        "curve": curve,
    }
