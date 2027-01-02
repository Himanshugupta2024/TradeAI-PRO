"""System, Feed, ML, Risk & News incident monitors for the Telegram Command Center.

Uses stateful `emit_incident_event` / `resolve_incident` so repeated failures emit
EXACTLY 1 alert while OPEN (+ optional reminder cooldown) and 1 recovery notice on close.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from agents.notifications.formatters import format_trading_card_html
from agents.notifications.notifier import (
    compute_event_id,
    emit_incident_event,
    enqueue_notification,
    resolve_incident,
)

logger = logging.getLogger(__name__)


def check_feed_health_incidents(
    feed_health_rows: List[Dict[str, Any]],
    *,
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Emit DATA_FEED_FAILURE on UNAVAILABLE/STALE feeds and FEED_RECOVERED when healthy again."""
    opened = 0
    resolved = 0
    suppressed = 0
    for row in (feed_health_rows or []):
        mkt = str(row.get("market") or "").upper()
        if not mkt or mkt == "PAPER_DB":
            # PAPER_DB handled separately as DB_DOWN (CRITICAL)
            if mkt == "PAPER_DB":
                key = "INC_DB_PRIMARY"
                if row.get("badge") == "UNAVAILABLE":
                    r = emit_incident_event(
                        incident_key=key,
                        category="DB_DOWN",
                        component="Primary Database",
                        summary="Database connectivity probe failed.",
                        details=str(row.get("data_quality") or ""),
                        dispatch_now=dispatch_now,
                        now_utc=now_utc,
                    )
                    opened += 1 if r.get("queued") else 0
                    suppressed += 1 if r.get("suppressed") else 0
                elif row.get("badge") == "LIVE":
                    r = resolve_incident(
                        incident_key=key,
                        recovery_category="SERVICE_RECOVERED",
                        component="Primary Database",
                        summary="Database connectivity restored.",
                        dispatch_now=dispatch_now,
                        now_utc=now_utc,
                    )
                    resolved += 1 if r.get("resolved") else 0
            continue

        badge = str(row.get("badge") or "UNKNOWN").upper()
        key = f"INC_FEED_{mkt}"
        if badge in ("UNAVAILABLE", "STALE"):
            delay = row.get("delay_seconds")
            det = f"provider={row.get('provider')} badge={badge}" + (f" delay={int(delay)}s" if delay is not None else "")
            r = emit_incident_event(
                incident_key=key,
                category="DATA_FEED_FAILURE",
                component=f"{mkt} Data Feed",
                summary=f"{mkt} market data feed is {badge}.",
                details=det,
                dispatch_now=dispatch_now,
                now_utc=now_utc,
            )
            opened += 1 if r.get("queued") else 0
            suppressed += 1 if r.get("suppressed") else 0
        elif badge in ("LIVE", "DELAYED"):
            r = resolve_incident(
                incident_key=key,
                recovery_category="FEED_RECOVERED",
                component=f"{mkt} Data Feed",
                summary=f"{mkt} feed recovered (status={badge}, provider={row.get('provider')}).",
                dispatch_now=dispatch_now,
                now_utc=now_utc,
            )
            resolved += 1 if r.get("resolved") else 0
    return {"opened": opened, "resolved": resolved, "suppressed": suppressed}


def check_ml_health_incident(
    *,
    ml_status: str,
    reason: str = "",
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Alert on ML failure or gate status transitions without fabricating probabilities."""
    st = str(ml_status or "GATED").upper()
    key = "INC_ML_PIPELINE"
    if st in ("FAILED", "ERROR", "DEGENERATE"):
        return emit_incident_event(
            incident_key=key,
            category="ML_FAILURE",
            component="ML Inference & Calibration",
            summary=f"ML pipeline reported {st}. Models remain fail-closed gated.",
            details=reason[:280],
            dispatch_now=dispatch_now,
            now_utc=now_utc,
        )
    if st in ("VALIDATED", "GATED", "OK"):
        return resolve_incident(
            incident_key=key,
            recovery_category="SERVICE_RECOVERED",
            component="ML Inference & Calibration",
            summary=f"ML pipeline healthy (status={st}).",
            dispatch_now=dispatch_now,
            now_utc=now_utc,
        )
    return {"sent": False, "skipped": True}


def check_risk_warning_incident(
    *,
    open_positions: int,
    max_positions: int = 5,
    heat_pct: float = 0.0,
    max_heat_pct: float = 3.0,
    drawdown_pct: float = 0.0,
    max_drawdown_warn_pct: float = 5.0,
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Emit RISK_WARNING when portfolio breaches exposure/over-cap/drawdown guards."""
    issues: List[str] = []
    if open_positions > max_positions:
        issues.append(f"OVER CAP: {open_positions}/{max_positions} open positions")
    if heat_pct > max_heat_pct:
        issues.append(f"HEAT HIGH: {heat_pct:.2f}% > {max_heat_pct:.2f}% max")
    if drawdown_pct >= max_drawdown_warn_pct:
        issues.append(f"DRAWDOWN: {drawdown_pct:.2f}% >= {max_drawdown_warn_pct:.2f}% warn")

    key = "INC_PORTFOLIO_RISK"
    if issues:
        return emit_incident_event(
            incident_key=key,
            category="RISK_WARNING",
            component="Portfolio Risk Engine",
            summary=" · ".join(issues),
            details=f"open={open_positions}/{max_positions} heat={heat_pct:.2f}% dd={drawdown_pct:.2f}%",
            dispatch_now=dispatch_now,
            now_utc=now_utc,
        )
    return resolve_incident(
        incident_key=key,
        recovery_category="SERVICE_RECOVERED",
        component="Portfolio Risk Engine",
        summary="Portfolio risk returned within configured limits.",
        dispatch_now=dispatch_now,
        now_utc=now_utc,
    )


def check_daemon_heartbeat(
    *,
    last_heartbeat_iso: Optional[str],
    max_age_minutes: int = 45,
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Emit HEARTBEAT_MISSED if autonomous daemon heartbeat goes stale."""
    ref_now = now_utc or datetime.now(timezone.utc)
    if not last_heartbeat_iso:
        return {"sent": False, "reason": "no_heartbeat_recorded"}
    try:
        dt = datetime.fromisoformat(str(last_heartbeat_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_min = (ref_now - dt).total_seconds() / 60.0
    except Exception:
        return {"sent": False, "reason": "invalid_heartbeat_ts"}

    key = "INC_DAEMON_HEARTBEAT"
    if age_min > max_age_minutes:
        return emit_incident_event(
            incident_key=key,
            category="HEARTBEAT_MISSED",
            component="Autonomous Daemon",
            summary=f"Daemon heartbeat stale ({age_min:.0f}m > {max_age_minutes}m threshold).",
            details=f"last_heartbeat={last_heartbeat_iso}",
            dispatch_now=dispatch_now,
            now_utc=ref_now,
        )
    return resolve_incident(
        incident_key=key,
        recovery_category="SERVICE_RECOVERED",
        component="Autonomous Daemon",
        summary=f"Autonomous daemon heartbeat healthy ({age_min:.0f}m ago).",
        dispatch_now=dispatch_now,
        now_utc=ref_now,
    )


def notify_setup_invalidated(
    *,
    symbol: str,
    market: str,
    direction: str,
    timeframe: str,
    trade_id: str = "",
    reason: str = "Setup invalidated before trigger",
    entry: Any = None,
    sl: Any = None,
    dispatch_now: bool = True,
) -> Dict[str, Any]:
    body = format_trading_card_html(
        category="SETUP_INVALIDATED",
        priority="MEDIUM",
        symbol=symbol,
        direction=direction,
        market=market,
        timeframe=timeframe,
        entry=entry,
        sl=sl,
        ml_status="GATED",
        reason=reason,
        trade_id=trade_id,
    )
    return enqueue_notification(
        category="SETUP_INVALIDATED",
        event_id=compute_event_id(("INVALIDATED", market, symbol, trade_id, reason[:40])),
        dedup_key=f"INV_{market}_{symbol}_{trade_id or direction}",
        symbol=symbol,
        trade_id=trade_id,
        title=f"Setup Invalidated: {symbol}",
        body_html=body,
        dispatch_now=dispatch_now,
    )


def notify_news_risk(
    *,
    symbol: str,
    market: str,
    headline: str,
    impact: str = "CRITICAL",
    dispatch_now: bool = True,
) -> Dict[str, Any]:
    body = format_trading_card_html(
        category="NEWS_RISK",
        priority="MEDIUM",
        symbol=symbol,
        market=market,
        ml_status="GATED",
        news_risk=f"{impact}: {headline}",
        reason="Approaching high-impact event — new paper entries may be blocked by Event Gate.",
    )
    return enqueue_notification(
        category="NEWS_RISK",
        event_id=compute_event_id(("NEWS_RISK", market, symbol, headline[:60])),
        dedup_key=f"NEWS_{market}_{symbol}_{headline[:40]}",
        symbol=symbol,
        title=f"News Risk ({impact}): {symbol}",
        body_html=body,
        dispatch_now=dispatch_now,
    )


def run_all_health_monitors(
    *,
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
    feed_health_rows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Best-effort monitor sweep called by /api/cron/notifications-tick (zero external HTTP calls)."""
    out: Dict[str, Any] = {}
    try:
        from api.data_honesty import build_unified_feed_health_row
        from db.connection import check_db_connectivity

        rows = list(feed_health_rows) if feed_health_rows is not None else []
        if feed_health_rows is None:
            db_ok = check_db_connectivity()
            rows.append(
                build_unified_feed_health_row(
                    market="PAPER_DB",
                    provider="POSTGRES_OR_SQLITE",
                    last_update_utc=(now_utc or datetime.now(timezone.utc)).isoformat() if db_ok else None,
                    delay_seconds=0.0 if db_ok else None,
                    connection_status="OK" if db_ok else "OFFLINE",
                    data_quality="AUTHORITATIVE" if db_ok else "UNAVAILABLE",
                    is_delayed_proxy=False,
                )
            )
            try:
                from db.runtime_state import get_runtime_state

                w_snap = get_runtime_state("autonomous_worker:latest_status")
                if isinstance(w_snap, dict) and w_snap.get("timestamp"):
                    rows.append(
                        build_unified_feed_health_row(
                            market="NSE_WORKER",
                            provider="AUTONOMOUS_SNAPSHOT",
                            last_update_utc=str(w_snap.get("timestamp")),
                            connection_status="OK" if str(w_snap.get("status") or "").upper() not in ("FAILED", "ERROR", "OFFLINE") else "ERROR",
                            data_quality="SNAPSHOT_ONLY",
                            is_delayed_proxy=True,
                            delayed_max_delay_sec=3600.0,
                        )
                    )
            except Exception:
                pass
        out["feed_health"] = check_feed_health_incidents(rows, dispatch_now=dispatch_now, now_utc=now_utc)
    except Exception as exc:
        out["feed_health_error"] = str(exc)[:120]

    try:
        from db.runtime_state import get_runtime_state

        w_raw = get_runtime_state("autonomous_worker:latest_status")
        if isinstance(w_raw, dict):
            # Off-hours/weekends run hourly crypto cycles (60m cadence), so use 85m threshold
            # instead of 45m to eliminate false alarms at :50 every hour.
            hb_max_age_min = 85
            try:
                from agents.execution.market_control import is_nse_activity_window_active

                nse_open, _ = is_nse_activity_window_active(now_utc)
                hb_max_age_min = 45 if nse_open else 85
            except Exception:
                hb_max_age_min = 85
            out["heartbeat"] = check_daemon_heartbeat(
                last_heartbeat_iso=w_raw.get("timestamp"),
                max_age_minutes=hb_max_age_min,
                dispatch_now=dispatch_now,
                now_utc=now_utc,
            )
    except Exception as exc:
        out["heartbeat_error"] = str(exc)[:120]

    try:
        from agents.execution.paper_trading import PaperTradingEngine

        eng = PaperTradingEngine()
        rs = eng.get_risk_state() if hasattr(eng, "get_risk_state") else {}
        out["risk"] = check_risk_warning_incident(
            open_positions=len(getattr(eng, "open_trades", []) or []),
            max_positions=int(rs.get("max_open_positions") or 5),
            heat_pct=float(eng.get_portfolio_heat_pct() * 100.0) if hasattr(eng, "get_portfolio_heat_pct") else 0.0,
            drawdown_pct=float(rs.get("drawdown_pct") or 0.0),
            dispatch_now=dispatch_now,
            now_utc=now_utc,
        )
    except Exception as exc:
        out["risk_error"] = str(exc)[:120]

    try:
        from agents.ai_engine.ml_promotion_gate import load_active_ml_gate

        g = load_active_ml_gate()
        if isinstance(g, dict):
            out["ml"] = check_ml_health_incident(
                ml_status="VALIDATED" if g.get("approved") else "GATED",
                reason=str(g.get("reason") or ""),
                dispatch_now=dispatch_now,
                now_utc=now_utc,
            )
    except Exception as exc:
        out["ml_error"] = str(exc)[:120]

    return out
