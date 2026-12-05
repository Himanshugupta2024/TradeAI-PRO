"""
Dynamic Daily Stock Selection Engine API Routes.

Exposes:
  - GET  /api/selector/daily         (Latest Stage A -> B -> C dynamic picks + NO_TRADE/freshness telemetry)
  - POST /api/selector/refresh       (Operator-authenticated manual refresh of dynamic selector)
  - GET  /api/selector/walkforward   (Tracked daily selection outcomes & walk-forward performance stats)
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Response

from api import service as svc
from api.security import require_admin

logger = logging.getLogger(__name__)

router = APIRouter()


def _extract_open_symbols(engine: Any) -> list[str]:
    """Extract normalized NSE symbols from engine open_trades or get_open_trades()."""
    if engine is None:
        return []
    raw_trades = getattr(engine, "open_trades", None)
    if raw_trades is None and hasattr(engine, "get_open_trades"):
        raw_trades = engine.get_open_trades()
    syms: list[str] = []
    for t in raw_trades or []:
        sym = t.get("symbol") if isinstance(t, dict) else getattr(t, "symbol", None)
        norm = str(sym or "").strip().upper().replace(".NS", "")
        if norm and norm not in syms:
            syms.append(norm)
    return syms


def _overlay_confirmed_entry_status(payload: dict[str, Any]) -> dict[str, Any]:
    """Overlay live PaperTradingEngine open trades and separate Intraday vs Swing lists."""
    if not isinstance(payload, dict):
        return {}
    out = dict(payload)
    try:
        from agents.selector.reselector import determine_selector_phase
        cur_phase, is_open_now, phase_reason = determine_selector_phase()
        out["current_market_phase"] = cur_phase
        out["market_open"] = bool(is_open_now and cur_phase in ("OPEN_VALIDATION", "ACTIVE_INTRADAY"))
        out["market_phase_reason"] = phase_reason
    except Exception:
        pass

    intraday_picks = out.get("intraday_rankings")
    if intraday_picks is None:
        intraday_picks = out.get("top_selections") or []
    swing_picks = out.get("swing_rankings") or []

    try:
        engine = svc._get_engine()
        open_syms = set(_extract_open_symbols(engine))
    except Exception as exc:
        logger.debug("[SelectorAPI] Could not read open trades: %s", exc)
        open_syms = set()

    def _tag_list(rows: list[Any], default_horizon: str, default_window: str) -> list[dict[str, Any]]:
        tagged: list[dict[str, Any]] = []
        for idx, row in enumerate(rows or []):
            r = dict(row)
            sym = str(r.get("symbol") or "").strip().upper().replace(".NS", "")
            r["execution_status"] = "CONFIRMED_ENTRY" if sym in open_syms else "WATCHLIST_CANDIDATE"
            r.setdefault("horizon", default_horizon)
            r.setdefault("holding_window", default_window)
            r.setdefault("rank", idx + 1)
            tagged.append(r)
        return tagged

    tagged_intraday = _tag_list(list(intraday_picks), "INTRADAY", "Intraday (Same-Day)")
    tagged_swing = _tag_list(list(swing_picks), "SWING", "3–8 Days (Swing)")
    out["top_selections"] = tagged_intraday
    out["intraday_rankings"] = tagged_intraday
    out["swing_rankings"] = tagged_swing
    out.setdefault("intraday_status", out.get("status") or ("ACTIVE" if tagged_intraday else "NO_TRADE"))
    out.setdefault("swing_status", "ACTIVE" if tagged_swing else "NO_TRADE")
    return out


@router.get("/api/selector/daily")
async def get_daily_selector(
    response: Response,
    auto_populate: bool = Query(default=False, description="Run selector on-demand if snapshot missing"),
):
    """Return today's dynamic NIFTY 500 -> Stage A -> B -> C shortlist and score breakdowns."""
    from agents.selector.reselector import load_daily_selection_snapshot, run_daily_selection

    snap = await asyncio.to_thread(load_daily_selection_snapshot)
    if not snap and auto_populate:
        try:
            engine = svc._get_engine()
            open_syms = _extract_open_symbols(engine)
            snap = await asyncio.wait_for(
                run_daily_selection(open_position_symbols=open_syms),
                timeout=30.0,
            )
        except Exception as exc:
            logger.warning("[SelectorAPI] On-demand dynamic selection failed: %s", exc)
            snap = None

    if not isinstance(snap, dict) or not snap:
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "status": "NO_TRADE",
            "phase": "STANDBY",
            "no_trade_reason": "NO_DYNAMIC_SELECTION_SNAPSHOT_YET",
            "top_selections": [],
            "universe_stats": {"universe_total": 0},
        }

    hydrated = _overlay_confirmed_entry_status(snap)
    if hydrated.get("status") == "NO_TRADE" and not hydrated.get("top_selections"):
        response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
    return hydrated


@router.post("/api/selector/refresh", dependencies=[Depends(require_admin)])
async def refresh_daily_selector(
    force_scan: bool = Query(default=False, description="Force refresh even outside session hours"),
):
    """Trigger immediate Stage A -> B -> C reselection cycle (admin protected)."""
    from agents.selector.outcome_tracker import record_daily_selections
    from agents.selector.reselector import run_daily_selection

    engine = svc._get_engine()
    open_syms = _extract_open_symbols(engine)
    result = await asyncio.wait_for(
        run_daily_selection(
            open_position_symbols=open_syms,
            force_scan=force_scan,
            force_refresh=True,
        ),
        timeout=45.0,
    )
    if result.get("top_selections") or result.get("swing_rankings"):
        await asyncio.to_thread(record_daily_selections, result, run_id="manual-api-refresh")
    return _overlay_confirmed_entry_status(result)


@router.get("/api/selector/walkforward")
async def get_selector_walkforward(
    resolve: bool = Query(default=False, description="Fetch latest bars via MarketDataRouter to resolve OPEN selections"),
):
    """Return recorded daily selection outcomes and empirical accuracy metrics."""
    from agents.selector.outcome_tracker import evaluate_selection_outcomes, resolve_open_selection_outcomes_async

    if resolve:
        metrics = await asyncio.wait_for(resolve_open_selection_outcomes_async(), timeout=20.0)
    else:
        metrics = await asyncio.to_thread(evaluate_selection_outcomes)
    return metrics
