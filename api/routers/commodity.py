"""
TradeAI PRO — Commodity Trading Intelligence API Routes (Paper-Only).
=====================================================================
Routes:
  - GET /api/commodity/overview     (public-cacheable when live; no-store on unavailable/force_refresh)
  - GET /api/commodity/mtf-setups   (strictly private, no-store — embeds account risk state)

Uses delayed keyless COMEX/NYMEX/ICE yFinance proxies + estimated MCX parity INR
(excludes import duty, GST, and local basis). Zero fabricated OI/prices.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Response

from config import settings

logger = logging.getLogger(__name__)
router = APIRouter(tags=["commodity"])


@router.get("/api/commodity/overview")
async def get_commodity_overview(
    response: Response,
    force_refresh: bool = Query(default=False),
):
    """Benchmark commodity quotes, estimated MCX parity INR, spreads, VaR/CVaR, and DXY correlation."""
    if not getattr(settings, "COMMODITY_ENABLED", True):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "status": "disabled",
            "data_source": "COMEX_NYMEX_PROXY_YFINANCE",
            "commodities": [],
            "paper_only": True,
        }

    from agents.market_intelligence.commodity_scanner import build_commodity_overview

    data = await asyncio.to_thread(build_commodity_overview, force_refresh=force_refresh)
    if force_refresh or data.get("status") != "live":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    else:
        response.headers["Cache-Control"] = "public, max-age=60, s-maxage=120"
    return data


@router.get("/api/commodity/mtf-setups")
async def get_commodity_mtf_setups(
    response: Response,
    symbols: str = Query(
        default="GOLD,SILVER,CRUDEOIL,BRENT,NATURALGAS,COPPER",
        description="Comma-separated commodity symbols or Yahoo tickers (max 6)",
    ),
    force_refresh: bool = Query(default=False),
):
    """
    Multi-timeframe (1D + 4H + 15m SMC + 7-Step Pre-Trade Gatekeeper)
    evaluation for commodities. Strictly private, no-store.
    """
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    if not getattr(settings, "COMMODITY_ENABLED", True):
        return {
            "status": "disabled",
            "setups": [],
            "summary": {"scanned": 0, "approved_paper": 0, "no_trade": 0},
            "paper_only": True,
        }

    from agents.market_intelligence.commodity_scanner import (
        normalize_commodity_symbols,
        scan_commodity_mtf_setups,
    )
    from api.routers.checklist import _hydrate_engine_risk_state

    sym_list = normalize_commodity_symbols(symbols)
    if not sym_list:
        raise HTTPException(status_code=400, detail="No valid commodity symbols provided.")

    def _run():
        risk_payload = _hydrate_engine_risk_state({})
        return scan_commodity_mtf_setups(
            sym_list,
            force_refresh=force_refresh,
            risk_state=risk_payload,
        )

    return await asyncio.to_thread(_run)


@router.get("/api/commodity/ohlcv/{symbol}")
async def get_commodity_ohlcv(
    symbol: str,
    response: Response,
    interval: str = Query(default="1h", description="Candle interval: 15m, 1h, 4h, 1d"),
    bars: int = Query(default=160, ge=10, le=500),
):
    """Completed OHLCV bars for commodity proxy chart (Yahoo Chart v8, delayed, paper-only)."""
    if not getattr(settings, "COMMODITY_ENABLED", True):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {"symbol": symbol.upper(), "interval": interval, "candles": [], "count": 0, "freshness": "UNAVAILABLE"}

    from agents.data_ingestion.commodity_fetcher import fetch_commodity_frames
    from agents.market_intelligence.commodity_scanner import normalize_commodity_symbols

    syms = normalize_commodity_symbols(symbol)
    if not syms:
        raise HTTPException(status_code=400, detail=f"Unsupported commodity symbol: {symbol}")
    sym = syms[0]
    iv = interval.strip().lower()
    if iv == "1day":
        iv = "1d"
    if iv not in ("15m", "1h", "4h", "1d"):
        raise HTTPException(status_code=400, detail=f"Unsupported interval: {interval}. Allowed: 15m, 1h, 4h, 1d")

    bundle = await asyncio.to_thread(fetch_commodity_frames, [sym], force_refresh=False)
    df = ((bundle.get("frames") or {}).get(sym) or {}).get(iv)
    if df is None or getattr(df, "empty", True):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return {
            "symbol": sym,
            "interval": iv,
            "candles": [],
            "count": 0,
            "freshness": "UNAVAILABLE",
            "source": "YAHOO_CHART_V8_PROXY",
            "paper_only": True,
        }

    df_tail = df.tail(bars)
    records = df_tail.assign(
        timestamp=df_tail["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    ).to_dict(orient="records")
    response.headers["Cache-Control"] = "public, max-age=60, s-maxage=120"
    return {
        "symbol": sym,
        "interval": iv,
        "candles": records,
        "count": len(records),
        "freshness": "DELAYED",
        "source": "YAHOO_CHART_V8_PROXY",
        "paper_only": True,
    }
