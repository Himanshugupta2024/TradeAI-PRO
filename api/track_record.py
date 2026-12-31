"""
Public Track-Record Builder — Unified with Canonical Performance Engine.

Zero duplicate P&L or equity math: delegates directly to
`agents.analytics.performance_calculator`, `equity_ledger`, `drawdown_analyzer`,
`sample_quality`, and `performance_reconciliation`.

Strictly PAPER_FORWARD only — never mixes Historical Backtest or Shadow Simulation
results into the public paper-trading track record.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from agents.analytics.drawdown_analyzer import analyze_drawdown
from agents.analytics.equity_ledger import build_equity_ledger
from agents.analytics.performance_calculator import (
    CALCULATION_VERSION,
    aggregate_trades_pnl,
    compute_trade_pnl,
    infer_trade_market,
)
from agents.analytics.performance_reconciliation import reconcile_equity_state
from agents.analytics.sample_quality import evaluate_sample_quality


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number else default


def trade_pnl(trade: dict) -> float:
    """Canonical Net P&L in INR (single source of truth via performance_calculator)."""
    return compute_trade_pnl(trade).net_pnl_inr


def _trade_return_pct(trade: dict) -> Optional[float]:
    pnl = trade_pnl(trade)
    entry = _as_float(trade.get("entry_price"))
    qty = _as_float(trade.get("quantity"), 1.0)
    notional = entry * qty
    if notional <= 0:
        return None
    return round(pnl / notional * 100.0, 2)


def _normalise_trade(trade: dict) -> dict:
    b = compute_trade_pnl(trade)
    return {
        "id": trade.get("id"),
        "trade_id": str(trade.get("trade_id") or trade.get("id") or ""),
        "signal_id": str(trade.get("signal_id") or ""),
        "symbol": b.symbol,
        "market": infer_trade_market(trade),
        "direction": str(trade.get("direction") or trade.get("side") or "").upper(),
        "strategy": b.strategy,
        "entry_price": _as_float(trade.get("entry_price")),
        "exit_price": _as_float(trade.get("exit_price")),
        "quantity": _as_float(trade.get("quantity"), 1.0),
        "quote_currency": b.quote_currency,
        "fx_status": str(trade.get("fx_status") or "ACTIVE"),
        "pnl": b.net_pnl_inr,
        "gross_pnl": b.gross_pnl_inr,
        "estimated_costs": b.total_costs_inr,
        "net_pnl": b.net_pnl_inr,
        "cost_basis": b.cost_basis,
        "classification": b.classification,
        "data_source": "PAPER_FORWARD",
        "return_pct": _trade_return_pct(trade),
        "exit_reason": trade.get("exit_reason") or trade.get("status") or "",
        "entry_time": trade.get("entry_time"),
        "exit_time": b.exit_time or trade.get("timestamp"),
        "raw_total_pnl_excluded": round(_as_float(trade.get("total_pnl")), 2) if b.classification == "EXCLUDED" else None,
    }


def _summarise(trades: list[dict]) -> dict:
    agg = aggregate_trades_pnl(trades)
    gross_profit = sum(agg["win_pnls"])
    gross_loss = abs(sum(agg["loss_pnls"]))
    return {
        "total_trades": agg["eligible_count"],
        "wins": agg["wins"],
        "losses": agg["losses"],
        "breakevens": agg["breakevens"],
        "win_rate_pct": round(agg["wins"] / agg["eligible_count"] * 100.0, 1) if agg["eligible_count"] else 0.0,
        "pnl": agg["net_realized_pnl"],
        "gross_pnl": agg["gross_pnl"],
        "total_costs": agg["total_costs"],
        "net_pnl": agg["net_realized_pnl"],
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win": round(gross_profit / agg["wins"], 2) if agg["wins"] else 0.0,
        "avg_loss": round(sum(agg["loss_pnls"]) / agg["losses"], 2) if agg["losses"] else 0.0,
    }


def _compute_streaks(breakdowns: list[Any]) -> tuple[int, int]:
    max_w = max_l = cur_w = cur_l = 0
    for b in breakdowns:
        if b.classification == "WIN":
            cur_w += 1
            cur_l = 0
            max_w = max(max_w, cur_w)
        elif b.classification == "LOSS":
            cur_l += 1
            cur_w = 0
            max_l = max(max_l, cur_l)
        else:
            cur_w = cur_l = 0
    return max_w, max_l


def build_track_record(
    trades: Iterable[dict],
    initial_capital: Optional[float] = None,
    min_sample: int = 100,
    *,
    persisted_capital: Optional[float] = None,
    persisted_equity_history: Optional[Iterable[dict]] = None,
    persisted_daily_pnl: Optional[dict] = None,
) -> dict:
    """Build verified PAPER_FORWARD public record using the canonical P&L & ledger engine."""
    closed: list[dict] = []
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        status = str(trade.get("status") or "").upper()
        if status in ("OPEN", "PENDING"):
            continue
        if not trade.get("exit_time") and not trade.get("exit_price"):
            continue
        closed.append(trade)

    closed.sort(key=lambda t: str(t.get("exit_time") or t.get("timestamp") or ""))

    agg = aggregate_trades_pnl(closed)
    eligible_ids = set(range(len(closed)))
    unconverted_trades: list[dict] = []
    excluded_trades: list[dict] = []
    inr_closed: list[dict] = []

    for idx, t in enumerate(closed):
        b = agg["breakdowns"][idx]
        qc = b.quote_currency
        is_unconv = str(t.get("fx_status") or "").upper() == "LEGACY_UNCONVERTED" and qc != "INR"
        if b.classification == "EXCLUDED":
            eligible_ids.discard(idx)
            if is_unconv:
                unconverted_trades.append(t)
            excluded_trades.append({
                **t,
                "data_quality": "LEGACY_EXCLUDED",
                "exclusion_reason": b.exclusion_reason,
            })
        else:
            inr_closed.append(t)

    start_equity = _as_float(initial_capital) if initial_capital is not None else 0.0
    ledger = build_equity_ledger(initial_capital=start_equity, closed_trades=closed)
    dd = analyze_drawdown(ledger["curve"])
    sq = evaluate_sample_quality(
        net_pnls=agg["net_pnls"],
        win_pnls=agg["win_pnls"],
        loss_pnls=agg["loss_pnls"],
        daily_pnl_map=agg["daily_pnl"],
        initial_capital=max(start_equity, 1.0),
        unmodeled_cost_count=len(agg["unmodeled_cost_trade_ids"]),
    )

    recon = None
    if persisted_capital is not None or persisted_equity_history is not None:
        recon = reconcile_equity_state(
            ledger=ledger,
            persisted_capital=persisted_capital if persisted_capital is not None else ledger["cash_equity"],
            persisted_equity_history=persisted_equity_history or [],
            persisted_daily_pnl=persisted_daily_pnl or {},
            canonical_daily_pnl=agg["daily_pnl"],
            unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        )

    eligible_bds = [b for b in agg["breakdowns"] if b.classification != "EXCLUDED"]
    max_cw, max_cl = _compute_streaks(eligible_bds)

    overall = _summarise(inr_closed)
    inr_normalised = [_normalise_trade(t) for t in inr_closed]
    curve = [{"t": p["timestamp"], "equity": p["equity"]} for p in ledger["curve"] if p.get("event_type") != "INITIAL_CAPITAL"]

    by_year: dict[str, list[dict]] = defaultdict(list)
    for t in inr_closed:
        stamp = str(t.get("exit_time") or t.get("timestamp") or "")
        by_year[stamp[:4] if len(stamp) >= 4 else "unknown"].append(t)
    per_year = [{"year": y, **_summarise(items)} for y, items in sorted(by_year.items())]

    by_strategy: dict[str, list[dict]] = defaultdict(list)
    for t in inr_closed:
        k = str(t.get("strategy_variant") or t.get("signal_type") or t.get("strategy") or "UNKNOWN").upper()
        by_strategy[k].append(t)
    per_strategy = [{"strategy": k, **_summarise(items)} for k, items in sorted(by_strategy.items(), key=lambda kv: -len(kv[1]))]

    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for t in inr_closed:
        by_symbol[str(t.get("symbol") or "?")].append(t)
    per_symbol = [{"symbol": k, **_summarise(items)} for k, items in sorted(by_symbol.items(), key=lambda kv: -len(kv[1]))[:15]]

    by_market: dict[str, list[dict]] = defaultdict(list)
    for t in inr_closed:
        by_market[infer_trade_market(t)].append(t)
    per_market = [{"market": k, **_summarise(items)} for k, items in sorted(by_market.items(), key=lambda kv: -len(kv[1]))]

    best = max((t["pnl"] for t in inr_normalised), default=0.0)
    worst = min((t["pnl"] for t in inr_normalised), default=0.0)

    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "paper_only": True,
        "category": "PAPER_FORWARD",
        "calculation_version": CALCULATION_VERSION,
        "accounting_basis": agg["accounting_basis"],
        "cost_coverage": agg["cost_coverage"],
        "reconciliation_status": recon["status"] if recon else "NOT_CHECKED",
        "reconciliation": recon,
        "initial_capital": round(start_equity, 2) if initial_capital is not None else None,
        "sample_status": "VALID" if overall["total_trades"] >= min_sample else "INSUFFICIENT_SAMPLE",
        "sample_tier": sq["sample_status"],
        "sample_quality": sq,
        "min_sample": min_sample,
        **overall,
        "expectancy_inr": sq["net_expectancy_inr"],
        "sharpe_ratio": sq["sharpe_ratio"],
        "sortino_ratio": sq["sortino_ratio"],
        "sharpe_basis": sq["sharpe_basis"],
        "max_consecutive_wins": max_cw,
        "max_consecutive_losses": max_cl,
        "avg_holding_minutes": agg["avg_holding_minutes"],
        "best_trade": round(best, 2),
        "worst_trade": round(worst, 2),
        "max_drawdown": dd["max_drawdown_inr"],
        "max_drawdown_pct": dd["max_drawdown_pct"],
        "equity_curve": curve,
        "monthly_heatmap": agg["monthly_pnl"],
        "per_year": per_year,
        "per_strategy": per_strategy,
        "per_symbol": per_symbol,
        "per_market": per_market,
        "trades": inr_normalised,
        "backtest_summary": None,
        "shadow_summary": None,
        "separate_streams_note": "Historical backtests (/api/intelligence/backtest-results) and shadow simulations (/api/analytics/shadow-replay) are kept strictly separate from PAPER_FORWARD.",
        "unconverted_legacy_trades": [_normalise_trade(t) for t in unconverted_trades],
        "excluded_legacy_trades_count": len(excluded_trades),
        "excluded_legacy_trades": [
            {
                **_normalise_trade(t),
                "data_quality": str(t.get("data_quality") or "LEGACY_EXCLUDED"),
                "exclusion_reason": str(t.get("exclusion_reason") or ""),
            }
            for t in excluded_trades
        ],
        "disclaimer": (
            "Paper trading only. No broker connection, no real orders. "
            "Not investment advice. Not a SEBI-registered research analyst or investment adviser. "
            "Every closed trade is shown, including losses; results are not audited."
        ),
    }
