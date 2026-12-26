"""
OrderBlock & Liquidity Terminal API Routes.

Exposes:
  - GET  /api/orderblock/board           (Bullish/Bearish top 20, featured picks, sector flow, X-Ray, session/OI mode)
  - GET  /api/orderblock/xray            (Compact Market X-Ray dot-matrix breadth + sector leaders/laggards)
  - GET  /api/orderblock/chart/{symbol}  (Lazy completed-5m OB zones, liquidity lines, Z/S1/R1/R2, VWAP, <=3 secondary levels)
  - POST /api/orderblock/refresh         (Admin-protected manual board refresh)
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from api.security import require_admin
from config import settings

logger = logging.getLogger(__name__)
router = APIRouter(tags=["orderblock"])

_SYMBOL_RE = re.compile(r"^[A-Z0-9&._-]{1,24}$")
_CHART_CACHE: OrderedDict[str, tuple[float, Dict[str, Any]]] = OrderedDict()


def _chart_cache_get(key: str, ttl: float) -> Optional[Dict[str, Any]]:
    item = _CHART_CACHE.get(key)
    if item is None:
        return None
    ts, payload = item
    if (time.monotonic() - ts) >= ttl:
        _CHART_CACHE.pop(key, None)
        return None
    _CHART_CACHE.move_to_end(key)
    return payload


def _chart_cache_put(key: str, payload: Dict[str, Any], max_size: int) -> None:
    if key in _CHART_CACHE:
        _CHART_CACHE.move_to_end(key)
    _CHART_CACHE[key] = (time.monotonic(), payload)
    while len(_CHART_CACHE) > max_size:
        _CHART_CACHE.popitem(last=False)


def _find_board_entry(snap: Optional[Dict[str, Any]], sym: str) -> Optional[Dict[str, Any]]:
    if not isinstance(snap, dict):
        return None
    for side_key in ("bullish_board", "bearish_board"):
        for row in snap.get(side_key) or []:
            if str(row.get("symbol") or "").strip().upper().replace(".NS", "") == sym:
                return dict(row)
    return None


@router.get("/api/orderblock/board")
async def get_orderblock_board(
    response: Response,
    auto_populate: bool = Query(default=False, description="Build board on-demand if snapshot missing"),
):
    from agents.market_intelligence.orderblock_board import (
        build_live_orderblock_board,
        load_orderblock_board_snapshot,
        resolve_orderblock_session_status,
    )

    snap = await asyncio.to_thread(load_orderblock_board_snapshot)
    if not snap and auto_populate:
        try:
            snap = await asyncio.wait_for(build_live_orderblock_board(force_refresh=True), timeout=25.0)
        except Exception as exc:
            logger.warning("[OrderBlockAPI] Auto-populate failed: %s", exc)
            snap = None

    if not isinstance(snap, dict) or not snap:
        sess = resolve_orderblock_session_status()
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "session_date": None,
            "session_status": sess["label"],
            "session_code": sess["code"],
            "is_live": sess["is_live"],
            "oi_mode": "PRICE_VOLUME_ONLY",
            "total_scanned": 0,
            "bullish_count": 0,
            "bearish_count": 0,
            "choppy_count": 0,
            "bullish_board": [],
            "bearish_board": [],
            "featured_picks": {"bullish": [], "bearish": []},
            "excluded_event_risk": [],
            "market_xray": {"dots": [], "bullish_count": 0, "bearish_count": 0, "choppy_count": 0, "breadth_pct": 0.0, "leading_sectors": [], "lagging_sectors": []},
            "sector_flow": [],
        }

    # Always reflect current holiday/weekend/live label cleanly
    sess = resolve_orderblock_session_status()
    out = dict(snap)
    out["session_status"] = sess["label"]
    out["session_code"] = sess["code"]
    out["is_live"] = sess["is_live"]
    response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
    return out


@router.get("/api/orderblock/xray")
async def get_orderblock_xray(response: Response):
    from agents.market_intelligence.orderblock_board import (
        load_orderblock_board_snapshot,
        resolve_orderblock_session_status,
    )

    snap = await asyncio.to_thread(load_orderblock_board_snapshot)
    sess = resolve_orderblock_session_status()
    if not isinstance(snap, dict) or not snap:
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "session_status": sess["label"],
            "is_live": sess["is_live"],
            "oi_mode": "PRICE_VOLUME_ONLY",
            "market_xray": {"dots": [], "bullish_count": 0, "bearish_count": 0, "choppy_count": 0, "breadth_pct": 0.0, "leading_sectors": [], "lagging_sectors": []},
        }
    response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
    return {
        "session_date": snap.get("session_date"),
        "updated_at": snap.get("updated_at"),
        "session_status": sess["label"],
        "is_live": sess["is_live"],
        "oi_mode": snap.get("oi_mode", "PRICE_VOLUME_ONLY"),
        "market_xray": snap.get("market_xray") or {},
    }


@router.get("/api/orderblock/chart/{symbol}")
async def get_orderblock_chart(symbol: str, response: Response):
    from agents.market_intelligence.orderblock_board import load_orderblock_board_snapshot
    from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup

    sym = symbol.strip().upper().replace(".NS", "")
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(status_code=400, detail=f"Invalid symbol format: {symbol}")

    ttl = float(getattr(settings, "ORDERBLOCK_CHART_CACHE_TTL_SEC", 60.0))
    max_sz = int(getattr(settings, "ORDERBLOCK_CHART_CACHE_MAX", 60))
    cached = _chart_cache_get(sym, ttl)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
        return cached

    def _fetch_and_analyze() -> Dict[str, Any]:
        from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope
        from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol, fetch_ohlcv
        snap = load_orderblock_board_snapshot()
        board_row = _find_board_entry(snap, sym)
        pref_dir = board_row.get("side") if board_row else None

        df_5m = fetch_ohlcv(sym, "5d", "5m")
        src_label = "nse_fetcher_5m"
        if df_5m is None or df_5m.empty:
            yf_sym = sym if ("." in sym or sym.startswith("^")) else f"{sym}.NS"
            df_5m = fetch_arbitrary_symbol(yf_sym, "5d", "5m")
            src_label = "yfinance_5m_fallback"

        cleaned_df, dq_env = evaluate_ohlcv_quality_envelope(
            df_5m,
            symbol=sym,
            timeframe="5m",
            source=src_label,
            enforce_live_freshness=False,
        )
        ob = analyze_orderblock_setup(sym, cleaned_df, preferred_direction=pref_dir)
        ob["data_quality"] = dq_env.to_dict()
        ob["rank"] = board_row.get("rank") if board_row else None
        ob["percentile"] = board_row.get("percentile") if board_row else None
        ob["strength_score"] = board_row.get("strength_score") if board_row else None
        ob["liquidity_score"] = board_row.get("liquidity_score") if board_row else None
        ob["sector"] = board_row.get("sector") if board_row else None
        ob["pick_rule"] = board_row.get("pick_rule") if board_row else "ON_DEMAND_LOOKUP"
        ob["event_risk"] = board_row.get("event_risk") if board_row else "NORMAL"
        ob["oi_mode"] = (snap or {}).get("oi_mode", "PRICE_VOLUME_ONLY")
        ob["rank_delta"] = board_row.get("rank_delta") if board_row else None
        return ob

    try:
        result = await asyncio.wait_for(asyncio.to_thread(_fetch_and_analyze), timeout=15.0)
    except Exception as exc:
        logger.warning("[OrderBlockAPI] Chart analysis failed for %s: %s", sym, exc)
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "symbol": sym,
            "status": "NO_SETUP",
            "reason": f"FETCH_FAILED: {str(exc)[:100]}",
            "active_setup": None,
            "session_zones": [],
            "liquidity_levels": [],
            "secondary_levels": [],
            "candles": [],
        }

    if result.get("candles") and not (result.get("data_quality") or {}).get("block_trading"):
        _chart_cache_put(sym, result, max_sz)
        response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
    else:
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    return result


@router.post("/api/orderblock/refresh", dependencies=[Depends(require_admin)])
async def refresh_orderblock_board(force_scan: bool = Query(default=True)):
    from agents.market_intelligence.orderblock_board import build_live_orderblock_board

    board = await asyncio.wait_for(build_live_orderblock_board(force_refresh=force_scan), timeout=45.0)
    return board
