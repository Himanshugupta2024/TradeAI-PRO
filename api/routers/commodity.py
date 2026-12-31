"""
TradeAI PRO — Commodity Trading Intelligence API Routes (Paper-Only).
=====================================================================
Routes:
  - GET /api/commodity/overview     (public-cacheable when live; no-store on unavailable/force_refresh)
  - GET /api/commodity/mtf-setups   (strictly private, no-store — embeds account risk state)
  - GET /api/commodity/ohlcv/{sym}  (single-source completed OHLCV bars; Binance USD-M primary, Yahoo fallback)

Uses keyless Binance USD-M public TradFi perpetuals (auto mode) with full per-symbol
fallback to delayed COMEX/NYMEX/ICE Yahoo Chart v8 proxies + estimated MCX parity INR
(excludes import duty, GST, and local basis). Zero fabricated OI/prices.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Response

from config import settings

logger = logging.getLogger(__name__)
router = APIRouter(tags=["commodity"])


def _norm_source_mode(raw: str) -> str:
    mode = str(raw or "auto").strip().lower()
    if mode not in ("auto", "binance", "yfinance"):
        raise HTTPException(status_code=400, detail=f"Unsupported source: {raw}. Allowed: auto, binance, yfinance")
    return mode


@router.get("/api/commodity/overview")
async def get_commodity_overview(
    response: Response,
    force_refresh: bool = Query(default=False),
    source: str = Query(default="auto", description="Data source mode: auto, binance, yfinance"),
):
    """Benchmark commodity quotes, estimated MCX parity INR, spreads, VaR/CVaR, and DXY correlation."""
    if not getattr(settings, "COMMODITY_ENABLED", True):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {
            "status": "disabled",
            "data_source": "UNAVAILABLE",
            "commodities": [],
            "paper_only": True,
        }

    src_mode = _norm_source_mode(source)
    from agents.market_intelligence.commodity_scanner import build_commodity_overview

    data = await asyncio.to_thread(build_commodity_overview, force_refresh=force_refresh, source_mode=src_mode)
    if force_refresh or data.get("status") != "live" or src_mode == "yfinance":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    else:
        response.headers["Cache-Control"] = "public, max-age=15, s-maxage=30"
    return data


@router.get("/api/commodity/mtf-setups")
async def get_commodity_mtf_setups(
    response: Response,
    symbols: str = Query(
        default="GOLD,SILVER,CRUDEOIL,BRENT,NATURALGAS,COPPER",
        description="Comma-separated commodity symbols or Yahoo tickers (max 6)",
    ),
    force_refresh: bool = Query(default=False),
    source: str = Query(default="auto", description="Data source mode: auto, binance, yfinance"),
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

    src_mode = _norm_source_mode(source)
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
            source_mode=src_mode,
        )

    return await asyncio.to_thread(_run)


@router.get("/api/commodity/ohlcv/{symbol}")
async def get_commodity_ohlcv(
    symbol: str,
    response: Response,
    interval: str = Query(default="1h", description="Candle interval: 15m, 1h, 4h, 1d"),
    bars: int = Query(default=160, ge=10, le=500),
    source: str = Query(default="auto", description="Data source mode: auto, binance, yfinance"),
):
    """Single-source completed OHLCV bars for commodity proxy chart (Binance USD-M primary, Yahoo fallback)."""
    if not getattr(settings, "COMMODITY_ENABLED", True):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        return {"symbol": symbol.upper(), "interval": interval, "candles": [], "count": 0, "freshness": "UNAVAILABLE"}

    src_mode = _norm_source_mode(source)
    from agents.data_ingestion.commodity_fetcher import (
        BINANCE_SOURCE,
        YFINANCE_SOURCE,
        fetch_commodity_single_ohlcv,
    )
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

    meta = dict(getattr(settings, "COMMODITY_SYMBOLS", {}).get(sym) or {})
    bn_sym = str(meta.get("binance_symbol") or "")
    yf_ticker = str(meta.get("yahoo_ticker") or "")

    result = await asyncio.to_thread(
        fetch_commodity_single_ohlcv,
        sym,
        iv,
        limit=bars,
        source_mode=src_mode,
        force_refresh=False,
    )
    df = result.get("df")
    actual_src = str(result.get("source") or ("UNAVAILABLE" if (df is None or getattr(df, "empty", True)) else YFINANCE_SOURCE))
    if df is None or getattr(df, "empty", True):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return {
            "symbol": sym,
            "interval": iv,
            "candles": [],
            "count": 0,
            "freshness": "UNAVAILABLE",
            "source": actual_src,
            "binance_symbol": bn_sym or None,
            "yahoo_ticker": yf_ticker or None,
            "ws_stream": None,
            "paper_only": True,
        }

    df_tail = df.tail(bars)
    records = df_tail.assign(
        timestamp=df_tail["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    ).to_dict(orient="records")
    is_binance = actual_src == BINANCE_SOURCE
    ws_stream = f"{bn_sym.lower()}@kline_{iv}" if (is_binance and bn_sym) else None
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0" if (is_binance or src_mode == "yfinance") else "public, max-age=30, s-maxage=60"
    return {
        "symbol": sym,
        "interval": iv,
        "candles": records,
        "count": len(records),
        "freshness": "CONNECTING" if is_binance else "DELAYED",
        "source": actual_src,
        "binance_symbol": bn_sym or None,
        "yahoo_ticker": yf_ticker or None,
        "ws_stream": ws_stream,
        "paper_only": True,
    }
