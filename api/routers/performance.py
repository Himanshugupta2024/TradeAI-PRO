"""
Performance Intelligence & Admin Runtime Observability Router (Paper-Trading Only).

Separates financial analytics from infrastructure telemetry cleanly:
  - Public (paper-only, read-only):
      GET /api/performance/reconciliation
      GET /api/performance/strategies
  - Admin-gated (Depends(require_admin)):
      GET /api/observability/summary
      GET /api/observability/memory

All responses emit `Cache-Control: private, no-cache, no-store, must-revalidate`.
Zero duplicate routes with `portfolio.py` (`/api/performance`), `health.py` (`/api/system/memory`),
or `market.py` (`/api/search/latency`).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends, Response

from api.security import require_admin
from api.routers.portfolio import _get_default_engine

router = APIRouter(tags=["performance_intelligence"])

_NO_STORE = "private, no-cache, no-store, must-revalidate"


@router.get("/api/performance/reconciliation")
async def get_performance_reconciliation(response: Response) -> Dict[str, Any]:
    """Authoritative Net Equity Ledger, Drawdown, Sample Quality, and reconciliation discrepancies."""
    response.headers["Cache-Control"] = _NO_STORE
    from agents.analytics.performance_calculator import aggregate_trades_pnl
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.drawdown_analyzer import analyze_drawdown
    from agents.analytics.sample_quality import evaluate_sample_quality
    from agents.analytics.performance_reconciliation import reconcile_equity_state

    engine = await _get_default_engine()
    from api.routers.portfolio import get_portfolio

    portfolio = await get_portfolio(account_id="default")
    closed_trades = engine.get_history(limit=1000)
    persisted_equity = engine.get_equity_curve()
    unrealized_inr = float(portfolio.get("total_unrealized_pnl", 0.0) or 0.0)

    agg = aggregate_trades_pnl(closed_trades, open_unrealized_inr=unrealized_inr)
    ledger = build_equity_ledger(
        initial_capital=engine.initial_capital,
        closed_trades=closed_trades,
        capital_events=getattr(engine, "capital_events", None),
        unrealized_pnl=unrealized_inr,
    )
    dd_info = analyze_drawdown(ledger["curve"])
    sq = evaluate_sample_quality(
        net_pnls=agg["net_pnls"],
        win_pnls=agg["win_pnls"],
        loss_pnls=agg["loss_pnls"],
        daily_pnl_map=agg["daily_pnl"],
        initial_capital=engine.initial_capital,
        unmodeled_cost_count=len(agg["unmodeled_cost_trade_ids"]),
    )
    recon = reconcile_equity_state(
        ledger=ledger,
        persisted_capital=engine.capital,
        persisted_equity_history=persisted_equity,
        persisted_daily_pnl=getattr(engine, "_daily_pnl", {}) or {},
        canonical_daily_pnl=agg["daily_pnl"],
        unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        closed_trades=closed_trades,
    )

    return {
        "accounting_basis": agg["accounting_basis"],
        "cost_summary": {
            "gross_pnl": agg["gross_pnl"],
            "total_fees": agg["total_fees"],
            "total_funding": agg["total_funding"],
            "total_other_costs": agg["total_other_costs"],
            "total_costs": agg["total_costs"],
            "net_realized_pnl": agg["net_realized_pnl"],
            "unrealized_pnl": agg["unrealized_pnl"],
            "total_net_pnl": agg["total_net_pnl"],
            "cost_coverage": agg["cost_coverage"],
            "unmodeled_cost_trade_ids": agg["unmodeled_cost_trade_ids"],
        },
        "reconciliation": recon,
        "ledger": ledger,
        "drawdown": dd_info,
        "sample_quality": sq,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/performance/strategies")
async def get_performance_strategies(
    response: Response,
    market: str = "",
    symbol: str = "",
    strategy: str = "",
    timeframe: str = "",
    from_date: str = "",
    to_date: str = "",
    direction: str = "",
    outcome: str = "",
    regime: str = "",
) -> Dict[str, Any]:
    """Canonical Net-of-Costs breakdown by strategy and symbol with filters & sample status flags."""
    response.headers["Cache-Control"] = _NO_STORE
    from agents.analytics.performance_calculator import aggregate_trades_pnl, filter_trades

    engine = await _get_default_engine()
    closed_trades = engine.get_history(limit=1000)
    filtered = filter_trades(
        closed_trades,
        market=market or None,
        symbol=symbol or None,
        strategy=strategy or None,
        timeframe=timeframe or None,
        from_date=from_date or None,
        to_date=to_date or None,
        direction=direction or None,
        outcome=outcome or None,
        regime=regime or None,
    )
    agg = aggregate_trades_pnl(filtered)
    return {
        "calculation_version": agg["calculation_version"],
        "accounting_basis": agg["accounting_basis"],
        "cost_coverage": agg["cost_coverage"],
        "eligible_trades": agg["eligible_count"],
        "excluded_trades": agg["excluded_count"],
        "gross_pnl": agg["gross_pnl"],
        "total_costs": agg["total_costs"],
        "net_realized_pnl": agg["net_realized_pnl"],
        "wins": agg["wins"],
        "losses": agg["losses"],
        "breakevens": agg["breakevens"],
        "avg_holding_minutes": agg["avg_holding_minutes"],
        "filters_applied": {
            "market": market or "ALL",
            "symbol": symbol or "",
            "strategy": strategy or "ALL",
            "timeframe": timeframe or "all",
            "from_date": from_date or "",
            "to_date": to_date or "",
            "direction": direction or "ALL",
            "outcome": outcome or "ALL",
            "regime": regime or "ALL",
        },
        "strategies": agg["strategy_breakdown"],
        "symbols": agg["symbol_breakdown"],
        "monthly_pnl": agg["monthly_pnl"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/performance/filtered")
async def get_performance_filtered(
    response: Response,
    market: str = "",
    symbol: str = "",
    strategy: str = "",
    timeframe: str = "",
    from_date: str = "",
    to_date: str = "",
    direction: str = "",
    outcome: str = "",
    regime: str = "",
) -> Dict[str, Any]:
    """Filtered canonical Performance view (reconciles identically with aggregate_trades_pnl)."""
    response.headers["Cache-Control"] = _NO_STORE
    from agents.analytics.performance_calculator import aggregate_trades_pnl, filter_trades
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.drawdown_analyzer import analyze_drawdown
    from agents.analytics.sample_quality import evaluate_sample_quality

    engine = await _get_default_engine()
    closed_trades = engine.get_history(limit=1000)
    filtered = filter_trades(
        closed_trades,
        market=market or None,
        symbol=symbol or None,
        strategy=strategy or None,
        timeframe=timeframe or None,
        from_date=from_date or None,
        to_date=to_date or None,
        direction=direction or None,
        outcome=outcome or None,
        regime=regime or None,
    )
    agg = aggregate_trades_pnl(filtered)
    ledger = build_equity_ledger(initial_capital=engine.initial_capital, closed_trades=filtered)
    dd = analyze_drawdown(ledger["curve"])
    sq = evaluate_sample_quality(
        net_pnls=agg["net_pnls"],
        win_pnls=agg["win_pnls"],
        loss_pnls=agg["loss_pnls"],
        daily_pnl_map=agg["daily_pnl"],
        initial_capital=engine.initial_capital,
        unmodeled_cost_count=len(agg["unmodeled_cost_trade_ids"]),
    )
    return {
        "calculation_version": agg["calculation_version"],
        "accounting_basis": agg["accounting_basis"],
        "summary": {
            "total_trades": agg["eligible_count"],
            "wins": agg["wins"],
            "losses": agg["losses"],
            "breakevens": agg["breakevens"],
            "gross_pnl": agg["gross_pnl"],
            "total_costs": agg["total_costs"],
            "net_pnl": agg["net_realized_pnl"],
            "avg_holding_minutes": agg["avg_holding_minutes"],
            "cost_coverage": agg["cost_coverage"],
        },
        "drawdown": dd,
        "sample_quality": sq,
        "monthly_pnl": agg["monthly_pnl"],
        "symbol_breakdown": agg["symbol_breakdown"],
        "strategy_breakdown": agg["strategy_breakdown"],
        "ledger_curve": ledger["curve"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/observability/summary", dependencies=[Depends(require_admin)])
async def get_observability_summary(response: Response) -> Dict[str, Any]:
    """Admin-only runtime observability summary (API P50/P95/P99, cache, DB, loop lag, memory)."""
    response.headers["Cache-Control"] = _NO_STORE
    from utils.profiler import get_observability_snapshot
    from utils.memory_profiler import get_memory_telemetry_extended
    from utils.event_loop_monitor import get_event_loop_telemetry

    prof = get_observability_snapshot()
    mem = get_memory_telemetry_extended()
    loop = get_event_loop_telemetry()

    quote_latency = {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "min_ms": 0.0, "max_ms": 0.0}
    try:
        from api.routers.market import get_search_latency_stats
        quote_latency = await get_search_latency_stats()
    except Exception:
        pass

    return {
        "api": prof["api"],
        "database": prof["database"],
        "cache": prof["cache"],
        "providers": prof["providers"],
        "cpu_pct_since_last_sample": prof["cpu_pct_since_last_sample"],
        "event_loop": loop,
        "memory": {
            "rss_mb": mem["rss_mb"],
            "peak_rss_mb": mem["peak_rss_mb"],
            "growth_since_first_sample_mb": mem["growth_since_first_sample_mb"],
            "limit_mb": mem["limit_mb"],
            "headroom_mb": mem["headroom_mb"],
            "usage_pct": mem["usage_pct"],
            "is_safe": mem["is_safe"],
            "warning": mem["warning"],
            "warnings_count": len(mem["warning_history"]),
        },
        "quote_search_latency": quote_latency,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/observability/memory", dependencies=[Depends(require_admin)])
async def get_observability_memory(response: Response) -> Dict[str, Any]:
    """Admin-only extended process memory telemetry, RSS growth history, and cache entry counts."""
    response.headers["Cache-Control"] = _NO_STORE
    from utils.memory_profiler import get_memory_telemetry_extended

    mem = get_memory_telemetry_extended()
    return {
        **mem,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/intelligence/drift")
async def get_intelligence_drift(response: Response) -> Dict[str, Any]:
    """Read-only concept drift, champion/challenger status, and isolated per-market weight stores."""
    response.headers["Cache-Control"] = _NO_STORE
    from agents.analytics.drift_monitor import evaluate_outcome_drift

    engine = await _get_default_engine()
    closed = await asyncio.to_thread(engine.get_history, 500)
    ordered = sorted(
        [t for t in (closed or []) if isinstance(t, dict) and str(t.get("status") or "").upper() not in ("OPEN", "PENDING")],
        key=lambda t: str(t.get("exit_time") or t.get("timestamp") or ""),
    )
    drift = evaluate_outcome_drift(ordered, window=30)

    market_stores = []
    try:
        from agents.analytics.feedback_loop import WeightAdapter
        wa = WeightAdapter()
        for mkt in ("CRYPTO", "FOREX", "COMMODITY", "ORDERBLOCK", "FNO", "INDEX_MOVERS"):
            market_stores.append(wa.get_market_snapshot(mkt))
    except Exception as exc:
        market_stores = [{"error": str(exc)[:120]}]

    cc_status = {"status": "UNAVAILABLE"}
    try:
        from agents.ai_engine.champion_challenger import get_ledger
        led = get_ledger()
        cc_status = led.status() if hasattr(led, "status") else {"champion": getattr(led, "champion", "unknown")}
    except Exception as exc:
        cc_status = {"status": "UNAVAILABLE", "reason": str(exc)[:100]}

    return {
        "auto_mutates_weights": False,
        "drift": drift,
        "market_weight_stores": market_stores,
        "champion_challenger": cc_status,
        "note": "Drift emits alerts only; production weights never auto-mutate without validated promotion.",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
