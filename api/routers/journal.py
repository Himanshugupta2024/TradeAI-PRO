"""
Manual Trading Journal API Routes.

Exposes:
  - GET    /api/journal              (Read-only list + calendar heatmap + P&L by setup/habit; no-store)
  - POST   /api/journal              (Admin-protected create)
  - PUT    /api/journal/{entry_id}   (Admin-protected update)
  - DELETE /api/journal/{entry_id}   (Admin-protected delete)
  - POST   /api/journal/import-paper (Admin-protected idempotent import of closed PaperTrades)
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from api import service as svc
from api.security import require_admin

logger = logging.getLogger(__name__)
router = APIRouter(tags=["journal"])


class JournalEntryRequest(BaseModel):
    symbol: str
    direction: str = "LONG"
    quantity: float = 1.0
    entry_price: float
    exit_price: float
    entry_date: Optional[str] = None
    exit_date: Optional[str] = None
    fees_inr: Optional[float] = None
    slippage_inr: Optional[float] = None
    setup_tag: Optional[str] = "GENERAL"
    habit_tag: Optional[str] = "DISCIPLINED"
    mistake_tag: Optional[str] = "NONE"
    notes: Optional[str] = ""
    signal_id: Optional[str] = None
    trade_id: Optional[str] = None
    strategy_version: Optional[str] = None
    market: Optional[str] = None
    timeframe: Optional[str] = None
    regime: Optional[str] = None
    planned_sl: Optional[float] = None
    planned_tp1: Optional[float] = None
    planned_r: Optional[float] = None
    realized_r: Optional[float] = None
    entry_hour_ist: Optional[int] = None
    pre_trade_review: Optional[dict] = None
    post_trade_review: Optional[dict] = None


@router.get("/api/journal")
async def get_journal_entries(
    response: Response,
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    setup_tag: Optional[str] = Query(default=None),
    habit_tag: Optional[str] = Query(default=None),
    mistake_tag: Optional[str] = Query(default=None),
):
    from agents.analytics.manual_journal import list_journal_entries

    response.headers["Cache-Control"] = "private, no-store, must-revalidate"
    return await asyncio.to_thread(
        list_journal_entries,
        from_date=from_date,
        to_date=to_date,
        setup_tag=setup_tag,
        habit_tag=habit_tag,
        mistake_tag=mistake_tag,
    )


@router.post("/api/journal", dependencies=[Depends(require_admin)])
async def create_journal_entry_route(req: JournalEntryRequest, response: Response):
    from agents.analytics.manual_journal import create_journal_entry

    response.headers["Cache-Control"] = "private, no-store"
    try:
        entry = await asyncio.to_thread(create_journal_entry, req.model_dump())
        return {"ok": True, "entry": entry}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/api/journal/{entry_id}", dependencies=[Depends(require_admin)])
async def update_journal_entry_route(entry_id: int, req: JournalEntryRequest, response: Response):
    from agents.analytics.manual_journal import update_journal_entry

    response.headers["Cache-Control"] = "private, no-store"
    try:
        entry = await asyncio.to_thread(update_journal_entry, entry_id, req.model_dump())
        if entry is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")
        return {"ok": True, "entry": entry}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/api/journal/{entry_id}", dependencies=[Depends(require_admin)])
async def delete_journal_entry_route(entry_id: int, response: Response):
    from agents.analytics.manual_journal import delete_journal_entry

    response.headers["Cache-Control"] = "private, no-store"
    deleted = await asyncio.to_thread(delete_journal_entry, entry_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Journal entry not found")
    return {"ok": True, "deleted_id": entry_id}


@router.post("/api/journal/import-paper", dependencies=[Depends(require_admin)])
async def import_paper_trades_to_journal(response: Response):
    from agents.analytics.manual_journal import (
        import_closed_paper_alerts,
        import_closed_paper_trades,
    )
    from agents.execution.signal_lifecycle import list_paper_alerts

    response.headers["Cache-Control"] = "private, no-store"

    def _run_import() -> dict:
        engine = svc._get_engine()
        history = engine.get_history(limit=200) if hasattr(engine, "get_history") else []
        t_count = import_closed_paper_trades(history)
        alerts = (list_paper_alerts(limit=50) or {}).get("alerts") or []
        a_count = import_closed_paper_alerts(alerts)
        return {
            "ok": True,
            "imported_count": t_count + a_count,
            "imported_trades": t_count,
            "imported_alerts": a_count,
        }

    return await asyncio.to_thread(_run_import)
