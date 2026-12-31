"""Authoritative Daily & Weekly Telegram Summary Reports (Paper-Trading Only).

Strictly computed from `agents.analytics.equity_ledger.build_equity_ledger`,
`performance_calculator.aggregate_trades_pnl`, and `drawdown_analyzer.analyze_drawdown`
— NEVER from cached dashboard `/api/stats` payloads.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from agents.notifications.config import get_effective_config
from agents.notifications.formatters import format_report_html
from agents.notifications.notifier import compute_event_id, enqueue_notification

logger = logging.getLogger(__name__)
_IST = timezone(timedelta(hours=5, minutes=30))


def _load_engine_snapshot() -> Dict[str, Any]:
    from agents.execution.paper_trading import PaperTradingEngine

    eng = PaperTradingEngine()
    return {
        "initial_capital": float(getattr(eng, "initial_capital", 100000.0) or 100000.0),
        "closed_trades": list(eng.get_history(limit=2000) or []),
        "capital_events": list(getattr(eng, "capital_events", None) or []),
        "open_positions": len(getattr(eng, "open_trades", None) or []),
    }


def _collect_system_health_brief() -> Dict[str, Any]:
    open_incs = 0
    ml_st = "GATED"
    api_st = "OK"
    try:
        from agents.notifications.notifier import get_telegram_metrics

        m = get_telegram_metrics()
        open_incs = len(m.get("open_incidents") or [])
    except Exception:
        pass
    try:
        from agents.ai_engine.ml_promotion_gate import load_active_ml_gate

        g = load_active_ml_gate()
        if isinstance(g, dict) and g.get("approved"):
            ml_st = "VALIDATED"
    except Exception:
        ml_st = "GATED"
    return {"api_status": api_st, "ml_status": ml_st, "open_incidents": open_incs}


def build_period_summary(
    *,
    kind: str = "DAILY",
    now_utc: Optional[datetime] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build Daily or Weekly summary dict strictly from authoritative paper-trading ledger."""
    from agents.analytics.drawdown_analyzer import analyze_drawdown
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.performance_calculator import aggregate_trades_pnl, filter_trades

    ref_utc = now_utc or datetime.now(timezone.utc)
    now_ist = ref_utc.astimezone(_IST)
    kind_u = str(kind or "DAILY").strip().upper()

    if kind_u == "WEEKLY":
        start_ist = (now_ist - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        period_label = f"{start_ist.strftime('%d %b')} – {now_ist.strftime('%d %b %Y')} (IST)"
        period_key = f"WEEKLY:{now_ist.strftime('%G-W%V')}"
    else:
        start_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        period_label = f"{now_ist.strftime('%d %b %Y')} (IST)"
        period_key = f"DAILY:{now_ist.strftime('%Y-%m-%d')}"

    snap = snapshot if snapshot is not None else _load_engine_snapshot()
    closed_all = list(snap.get("closed_trades") or [])
    init_cap = float(snap.get("initial_capital") or 100000.0)
    cap_events = snap.get("capital_events")

    # Authoritative lifetime ledger equity + drawdown
    ledger = build_equity_ledger(
        initial_capital=init_cap,
        closed_trades=closed_all,
        capital_events=cap_events,
        unrealized_pnl=0.0,
    )
    dd = analyze_drawdown(ledger["curve"])

    # Period slice strictly by IST exit_time date
    from_date = start_ist.strftime("%Y-%m-%d")
    to_date = now_ist.strftime("%Y-%m-%d")
    period_trades = filter_trades(closed_all, from_date=from_date, to_date=to_date)
    agg = aggregate_trades_pnl(period_trades)
    eligible_n = int(agg.get("eligible_count") or 0)
    wins = int(agg.get("wins") or 0)
    losses = int(agg.get("losses") or 0)
    wr_pct = round((wins / eligible_n) * 100.0, 1) if eligible_n > 0 else None

    top_strats = sorted(
        list(agg.get("strategy_breakdown") or []),
        key=lambda r: float(r.get("net_pnl") or 0.0),
        reverse=True,
    )

    return {
        "kind": kind_u,
        "period_key": period_key,
        "period_label": period_label,
        "accounting_basis": "AUTHORITATIVE_NET_LEDGER",
        "equity": {
            "initial_capital": round(init_cap, 2),
            "ledger_equity": round(float(ledger["ledger_equity"]), 2),
            "cash_equity": round(float(ledger["cash_equity"]), 2),
            "open_positions": int(snap.get("open_positions") or 0),
        },
        "performance": {
            "closed_trades": eligible_n,
            "wins": wins,
            "losses": losses,
            "breakevens": int(agg.get("breakevens") or 0),
            "win_rate_pct": wr_pct,
            "gross_pnl": round(float(agg["gross_pnl"]), 2),
            "total_costs": round(float(agg["total_costs"]), 2),
            "net_pnl": round(float(agg["net_realized_pnl"]), 2),
            "max_drawdown_pct": round(float(dd.get("max_drawdown_pct") or 0.0), 2),
            "unmodeled_cost_count": len(agg.get("unmodeled_cost_trade_ids") or []),
        },
        "top_strategies": top_strats,
        "system_health": _collect_system_health_brief(),
        "generated_at_utc": ref_utc.isoformat(),
    }


def _hhmm_to_minutes(hhmm: str, fallback: int) -> int:
    try:
        h, m = str(hhmm).strip().split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return fallback


def maybe_enqueue_scheduled_reports(
    *,
    now_utc: Optional[datetime] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    dispatch_now: bool = True,
) -> Dict[str, Any]:
    """Emit idempotent Daily (23:30 IST) and Weekly (Sun 20:00 IST) summary reports."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    now_ist = ref_utc.astimezone(_IST)
    cfg = get_effective_config()
    cur_min = now_ist.hour * 60 + now_ist.minute
    results: Dict[str, Any] = {"daily": None, "weekly": None}

    daily_target = _hhmm_to_minutes(cfg.get("daily_summary_ist", "23:30"), 23 * 60 + 30)
    if daily_target <= cur_min < min(1440, daily_target + 30):
        rep = build_period_summary(kind="DAILY", now_utc=ref_utc, snapshot=snapshot)
        results["daily"] = enqueue_notification(
            category="DAILY_SUMMARY",
            event_id=compute_event_id(("REPORT", rep["period_key"])),
            dedup_key=rep["period_key"],
            symbol="PORTFOLIO",
            title=f"Daily Summary {rep['period_label']}",
            body_html=format_report_html(rep),
            dispatch_now=dispatch_now,
            now_utc=ref_utc,
        )

    wk_day = int(cfg.get("weekly_summary_day", 6))
    wk_target = _hhmm_to_minutes(cfg.get("weekly_summary_ist", "20:00"), 20 * 60)
    if now_ist.weekday() == wk_day and wk_target <= cur_min < min(1440, wk_target + 30):
        rep_w = build_period_summary(kind="WEEKLY", now_utc=ref_utc, snapshot=snapshot)
        results["weekly"] = enqueue_notification(
            category="WEEKLY_SUMMARY",
            event_id=compute_event_id(("REPORT", rep_w["period_key"])),
            dedup_key=rep_w["period_key"],
            symbol="PORTFOLIO",
            title=f"Weekly Summary {rep_w['period_label']}",
            body_html=format_report_html(rep_w),
            dispatch_now=dispatch_now,
            now_utc=ref_utc,
        )

    return results
