"""
Unified 7-Step Pre-Trade Checklist & NO_TRADE Gatekeeper API Route.

Read-only paper-trading safety check; never places broker or paper orders.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from api import service as svc

logger = logging.getLogger(__name__)
router = APIRouter(tags=["checklist"])


class ChecklistEvaluateRequest(BaseModel):
    symbol: str
    market: str = "FUTURES"          # FUTURES | NSE | CRYPTO | FOREX
    direction: str = "LONG"          # LONG | SHORT
    strategy_mode: str = "INTRADAY"  # INTRADAY | SWING | COMBINED
    regime: Optional[str] = "UNKNOWN"
    htf_trend: Optional[str] = "UNKNOWN"
    has_ob_zone: bool = False
    has_fvg: bool = False
    has_liquidity_sweep: bool = False
    ltf_structure_event: Optional[str] = "NONE"  # NONE | BOS | CHoCH
    volume_confirmed: bool = False
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    target_price: Optional[float] = None
    capital_inr: Optional[float] = 0.0
    max_risk_pct: Optional[float] = 1.0
    estimated_fees_inr: Optional[float] = 0.0
    estimated_slippage_inr: Optional[float] = 0.0
    open_positions_count: Optional[int] = None
    consecutive_losses_today: Optional[int] = None
    circuit_breaker_active: Optional[bool] = None
    circuit_breaker_reason: Optional[str] = None
    quote_fresh: Optional[bool] = None
    funding_signal: Optional[str] = None
    event_risk: Optional[str] = None
    oi_mode: Optional[str] = None
    setup_tag: Optional[str] = ""
    habit_tag: Optional[str] = ""
    auto_enrich: bool = False


def _hydrate_engine_risk_state(payload: dict) -> dict:
    """Populate open positions, consecutive losses, and circuit-breaker state from PaperTradingEngine."""
    needs_engine = (
        payload.get("open_positions_count") is None
        or payload.get("consecutive_losses_today") is None
        or payload.get("circuit_breaker_active") is None
    )
    if not needs_engine:
        return payload

    try:
        engine = svc._get_engine()
        if payload.get("open_positions_count") is None:
            if hasattr(engine, "get_open_trades"):
                open_pos = engine.get_open_trades()
            else:
                open_pos = getattr(engine, "open_trades", [])
            payload["open_positions_count"] = len(open_pos or [])

        risk_state = engine.get_risk_state() if hasattr(engine, "get_risk_state") else {}
        if not isinstance(risk_state, dict):
            risk_state = {}

        if payload.get("consecutive_losses_today") is None:
            consec = risk_state.get("consecutive_losses")
            if consec is None:
                consec = getattr(engine, "_consecutive_losses", 0)
            payload["consecutive_losses_today"] = int(consec or 0)

        if payload.get("circuit_breaker_active") is None:
            cb_active = risk_state.get("circuit_breaker_active")
            if cb_active is None:
                cb_active = getattr(engine, "_circuit_breaker_active", False)
            payload["circuit_breaker_active"] = bool(cb_active)
            payload["circuit_breaker_reason"] = str(
                risk_state.get("circuit_breaker_reason")
                or getattr(engine, "_circuit_breaker_reason", "")
                or ""
            )
    except Exception as exc:
        logger.warning("[Checklist] Paper engine risk state unavailable (fail-closed): %s", exc)
        payload["risk_state_unavailable"] = True
        payload.setdefault("open_positions_count", 0)
        payload.setdefault("consecutive_losses_today", 0)
        payload.setdefault("circuit_breaker_active", False)
    return payload


@router.post("/api/checklist/evaluate")
async def evaluate_checklist_route(req: ChecklistEvaluateRequest, response: Response):
    from agents.execution.pretrade_checklist import evaluate_pretrade_checklist

    response.headers["Cache-Control"] = "private, no-store, must-revalidate"
    payload = req.model_dump()

    def _hydrate_and_eval():
        _hydrate_engine_risk_state(payload)

        if payload.get("auto_enrich"):
            mkt = str(payload.get("market") or "FUTURES").upper()
            sym = str(payload.get("symbol") or "").upper()
            if mkt == "CRYPTO" and not payload.get("funding_signal"):
                try:
                    from agents.data_ingestion.crypto_derivatives import fetch_crypto_derivatives_snapshot
                    d = fetch_crypto_derivatives_snapshot(sym)
                    payload["funding_signal"] = d.get("funding_signal")
                    payload["oi_mode"] = d.get("oi_mode")
                except Exception as exc:
                    logger.debug("[Checklist] Crypto enrichment skipped: %s", exc)
            elif mkt == "FOREX" and not payload.get("event_risk"):
                try:
                    from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout
                    ev = assess_forex_event_blackout(sym)
                    payload["event_risk"] = ev.get("event_risk")
                except Exception as exc:
                    logger.debug("[Checklist] Forex enrichment skipped: %s", exc)

        verdict = evaluate_pretrade_checklist(payload)
        try:
            from agents.execution.contract_specs import (
                estimate_market_all_in_costs,
                resolve_contract_spec,
                simulate_realistic_fill,
            )
            mkt_hint = str(payload.get("market") or "FUTURES").upper()
            spec = resolve_contract_spec(str(payload.get("symbol") or ""), market_hint=mkt_hint)
            rs = verdict.setdefault("risk_summary", {})
            rs["contract_spec"] = {
                "market": spec.market,
                "tick_size": str(spec.tick_size),
                "lot_size": str(spec.lot_size),
                "qty_step": str(spec.qty_step),
                "spec_source": spec.spec_source,
            }
            ep = payload.get("entry_price")
            tp = payload.get("target_price")
            qty = int(rs.get("suggested_qty") or 0)
            if ep and float(ep) > 0:
                rs["simulated_entry_fill"] = simulate_realistic_fill(
                    str(payload.get("direction") or "LONG"),
                    float(ep),
                    spec=spec,
                    is_entry=True,
                )
            if ep and tp and qty > 0:
                rs["all_in_cost_estimate"] = estimate_market_all_in_costs(
                    symbol=str(payload.get("symbol") or ""),
                    direction=str(payload.get("direction") or "LONG"),
                    entry_price=float(ep),
                    exit_price=float(tp),
                    quantity=qty,
                    signal_type=str(payload.get("strategy_mode") or "INTRADAY"),
                    market_hint=mkt_hint,
                )
        except Exception as exc:
            logger.debug("[Checklist] Contract spec enrichment skipped: %s", exc)
        return verdict

    return await asyncio.to_thread(_hydrate_and_eval)


@router.get("/api/analytics/quant-validation")
async def get_quant_validation(
    response: Response,
    n_trials: int = 1,
    confidence_threshold: float = 65.0,
):
    """
    Live Deflated Sharpe Ratio (DSR), Probabilistic Sharpe Ratio (PSR), and
    false-positive attribution computed from closed paper-trade history.
    """
    response.headers["Cache-Control"] = "private, no-store, must-revalidate"

    def _compute():
        from agents.backtester.validation_stats import (
            analyze_false_positives,
            compute_deflated_sharpe,
        )
        history = []
        sharpe = 0.0
        try:
            engine = svc._get_engine()
            history = engine.get_history(limit=500) if hasattr(engine, "get_history") else []
            stats = engine.get_stats() if hasattr(engine, "get_stats") else {}
            sharpe = float((stats or {}).get("sharpe_ratio") or 0.0)
        except Exception as exc:
            logger.warning("[QuantValidation] Engine history unavailable: %s", exc)
            return {
                "status": "unavailable",
                "reason": "PAPER_ENGINE_UNAVAILABLE",
                "deflated_sharpe": None,
                "false_positives": None,
            }

        dsr = compute_deflated_sharpe(
            sharpe,
            n_obs=len(history),
            n_trials=max(1, min(10000, int(n_trials or 1))),
        )
        fp = analyze_false_positives(
            history,
            confidence_threshold=max(0.0, min(100.0, float(confidence_threshold))),
        )
        return {
            "status": "ok",
            "trades_analyzed": len(history),
            "deflated_sharpe": dsr,
            "false_positives": fp,
            "paper_only": True,
        }

    return await asyncio.to_thread(_compute)


class TrackPaperAlertRequest(BaseModel):
    symbol: str
    market: str = "CRYPTO"
    direction: str = "LONG"
    timeframe: str = "15m"
    entry: float
    sl: float
    tp1: float
    tp2: Optional[float] = None
    atr: Optional[float] = 0.0
    trigger_immediately: bool = False


@router.get("/api/paper-alerts")
async def get_paper_alerts_route(response: Response, limit: int = 25):
    """List tracked paper signal alerts & TP1/TP2/SL lifecycle timelines."""
    from agents.execution.signal_lifecycle import list_paper_alerts

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(list_paper_alerts, limit)


@router.post("/api/paper-alerts/track")
async def track_paper_alert_route(req: TrackPaperAlertRequest, response: Response):
    """Register a validated paper setup (min R:R >= 1.5x, strict geometry)."""
    from agents.execution.signal_lifecycle import format_signal_card_text, track_paper_signal

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    try:
        alert = await asyncio.to_thread(track_paper_signal, req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "tracked", "alert": alert, "card_text": format_signal_card_text(alert), "paper_only": True}


@router.post("/api/paper-alerts/{alert_id}/check")
async def check_paper_alert_route(alert_id: str, response: Response):
    """Evaluate a tracked alert against the latest Binance 5m bar (SL-first)."""
    from agents.execution.signal_lifecycle import check_paper_alert, format_signal_card_text

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    updated, new_events = await asyncio.to_thread(check_paper_alert, alert_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    return {
        "status": "ok",
        "alert": updated,
        "new_events": new_events,
        "card_text": format_signal_card_text(updated),
        "paper_only": True,
    }


@router.post("/api/paper-alerts/{alert_id}/send-telegram")
async def send_paper_alert_telegram_route(alert_id: str, response: Response):
    """Optionally push a tracked paper signal card via the free Telegram Bot API."""
    from agents.execution.signal_lifecycle import format_signal_card_text, get_paper_alert
    from agents.notifications.telegram_alerts import send_paper_lifecycle_text

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    alert = await asyncio.to_thread(get_paper_alert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    card_text = format_signal_card_text(alert)
    res = await asyncio.to_thread(send_paper_lifecycle_text, alert["symbol"], alert["status"], card_text)
    return {**res, "alert_id": alert_id, "card_text": card_text, "paper_only": True}


@router.delete("/api/paper-alerts/{alert_id}")
async def delete_paper_alert_route(alert_id: str, response: Response):
    """Delete a single tracked paper alert."""
    from agents.execution.signal_lifecycle import delete_paper_alert

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    removed = await asyncio.to_thread(delete_paper_alert, alert_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    return {"status": "deleted", "alert_id": alert_id, "paper_only": True}


@router.delete("/api/paper-alerts")
async def clear_closed_paper_alerts_route(response: Response):
    """Clear only finalized (TP2_HIT / SL_HIT / BE_TRAIL_EXIT) alerts; keeps active ones."""
    from agents.execution.signal_lifecycle import clear_closed_paper_alerts

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    removed_count = await asyncio.to_thread(clear_closed_paper_alerts)
    return {"status": "ok", "removed_count": removed_count, "paper_only": True}

