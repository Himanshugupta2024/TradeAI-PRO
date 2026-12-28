"""Serve the static TradeAI PRO Knowledge Center page (strictly read-only, paper-only docs)."""

from __future__ import annotations

import os

from fastapi import APIRouter
from fastapi.responses import FileResponse

from api.paths import STATIC_DIR

router = APIRouter(tags=["knowledge"])

_DASH_HTML_HEADERS = {
    "Cache-Control": "no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@router.api_route("/knowledge-center", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/knowledge-center/", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/knowledge-center.html", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/learn", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/learn/", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_knowledge_center():
    """Serve the TradeAI PRO Knowledge Center & Interactive User Learning Hub."""
    page_path = os.path.join(STATIC_DIR, "knowledge-center.html")
    if os.path.exists(page_path):
        return FileResponse(page_path, headers=_DASH_HTML_HEADERS)
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers=_DASH_HTML_HEADERS)
