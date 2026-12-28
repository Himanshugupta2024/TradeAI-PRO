"""
TradeAI PRO — Session Radar API Routes (Paper-Only).
====================================================
Routes:
  - GET  /api/session-radar        (0-cost IST session matrix + cached snapshot; strictly private, no-store)
  - POST /api/session-radar/scan   (bounded sequential scan of enabled open markets; 60s cooldown)

Both routes emit `Cache-Control: private, no-store` so admin Market Focus
toggles (e.g. turning NSE off) take effect immediately without stale edge caches.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, Depends, Response

from api.security import require_admin

router = APIRouter(tags=["session-radar"])

_NO_STORE_HEADERS = {
    "Cache-Control": "private, no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
}


@router.get("/api/session-radar")
async def get_session_radar(response: Response):
    """Return DST-aware session status for enabled markets + last cached scan snapshot."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.market_intelligence.session_radar import build_session_radar_snapshot

    snap = await asyncio.to_thread(build_session_radar_snapshot)
    if isinstance(snap, dict):
        snap["scan_requires_admin"] = bool((os.getenv("ADMIN_API_KEY") or "").strip())
    return snap


@router.post("/api/session-radar/scan", dependencies=[Depends(require_admin)])
async def post_session_radar_scan(response: Response):
    """Run bounded sequential scan of enabled open markets (admin-gated when ADMIN_API_KEY set; 60s cooldown)."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.market_intelligence.session_radar import run_session_radar_scan

    return await asyncio.to_thread(run_session_radar_scan)
