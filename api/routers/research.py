"""
TradeAI PRO — Research, Edge Engine & Macro Intelligence Domain Router.
======================================================================
Routes:
  - GET|POST /api/research/next-day-picks*
  - GET /api/edge/score/{symbol:path}
  - GET /api/edge/top-setups
  - GET /api/edge/research/{symbol}
  - GET /api/edge/macro-heatmap
  - GET /api/edge/risk-gauge
  - GET /api/macro/intelligence
  - GET /api/macro/sector-impact
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import weakref
from collections import OrderedDict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional, List, Dict, Any

import pandas as pd
from pydantic import BaseModel
from fastapi import APIRouter, Query, HTTPException, Depends, Response
from fastapi.responses import JSONResponse

from config import settings
import api.service as svc
from api.security import require_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["research"])

_RISK_GAUGE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_MACRO_INTEL_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_MACRO_HEATMAP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

_RISK_GAUGE_PAYLOAD_CACHE: OrderedDict[tuple[str, bool], tuple[float, dict]] = OrderedDict()
_RISK_GAUGE_PAYLOAD_CACHE_MAX = 4

_MACRO_HEATMAP_CACHE: dict[str, Any] = {"ts": 0.0, "payload": None}
_MACRO_HEATMAP_CACHE_TTL_SEC = 60.0


def _get_loop_lock(locks_map: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = locks_map.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        locks_map[loop] = lock
    return lock


def _is_lightweight_mode() -> bool:
    return os.getenv("LIGHTWEIGHT_API_MODE", "false").strip().lower() in ("1", "true", "yes", "on")

# ── Section 6B: Next Trading Day Picks Research Endpoints ─────────────────────

class NextDayGenerateRequest(BaseModel):
    force: bool = False
    max_picks: int = 5

class NextDayResolveRequest(BaseModel):
    report_id: str
    actual_candles: Dict[str, Dict[str, float]]

_EDGE_TOP_REFRESH_LOCK = threading.Lock()
_EDGE_TOP_REFRESH_THREAD: Optional[threading.Thread] = None


def _trigger_edge_top_bg_refresh(asset_class: str) -> None:
    """Warm EdgeScore cache in a single coalesced background thread on timeout."""
    global _EDGE_TOP_REFRESH_THREAD
    with _EDGE_TOP_REFRESH_LOCK:
        if _EDGE_TOP_REFRESH_THREAD is not None and _EDGE_TOP_REFRESH_THREAD.is_alive():
            return

        def _worker():
            try:
                from agents.macro.edge_score_engine import EdgeScoreEngine
                EdgeScoreEngine().get_top_setups(asset_class, -100.0, 40)
            except Exception as exc:
                logger.debug("Background EdgeScore warm-up skipped: %s", exc)

        t = threading.Thread(target=_worker, name="edge-top-setups-warm", daemon=True)
        _EDGE_TOP_REFRESH_THREAD = t
        t.start()


def _set_no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"


@router.get("/api/research/next-day-picks")
async def get_next_day_picks_route(
    response: Response,
    force_refresh: bool = Query(False, description="Force synchronous refresh"),
):
    """Return latest published Next Trading Day Picks research report (non-blocking by default)."""
    from agents.market_intelligence.next_day_picks import (
        generate_next_day_picks,
        get_latest_next_day_picks,
    )
    if force_refresh:
        report = await asyncio.to_thread(generate_next_day_picks, force_refresh=True)
    else:
        report = await asyncio.to_thread(get_latest_next_day_picks)
    if (
        not isinstance(report, dict)
        or report.get("stale")
        or report.get("status") == "WARMING_UP"
        or not report.get("report_id")
    ):
        _set_no_store(response)
    return report

@router.post("/api/research/next-day-picks/generate", dependencies=[Depends(require_admin)])
async def generate_next_day_picks_route(
    req: NextDayGenerateRequest = NextDayGenerateRequest()
):
    """
    Operator trigger to execute bounded post-close equity research.
    Rate-limited, idempotent, and enforces Section 6A zero-work for crypto/forex.
    """
    from agents.market_intelligence.next_day_picks import generate_next_day_picks
    report = await asyncio.to_thread(
        generate_next_day_picks,
        force_refresh=req.force,
        max_picks=min(10, max(1, req.max_picks))
    )
    return JSONResponse(status_code=200, content=report)

@router.get("/api/research/next-day-picks/history")
async def get_next_day_picks_history_route():
    """Return historical archive index of published research reports."""
    from agents.market_intelligence.next_day_picks import get_next_day_picks_history
    history = await asyncio.to_thread(get_next_day_picks_history)
    return {"ok": True, "count": len(history), "history": history}

@router.get("/api/research/next-day-picks/latest")
async def get_latest_next_day_picks_alias_route(
    response: Response,
    force_refresh: bool = Query(False, description="Force synchronous refresh"),
):
    """Alias for /api/research/next-day-picks to ensure /latest probes succeed."""
    return await get_next_day_picks_route(response=response, force_refresh=force_refresh)

@router.get("/api/research/next-day-picks/{report_id}")
async def get_next_day_pick_by_id_route(report_id: str):
    """Fetch specific historical Next-Day Picks report by report_id."""
    from agents.market_intelligence.next_day_picks import get_next_day_pick_by_id
    report = await asyncio.to_thread(get_next_day_pick_by_id, report_id)
    if not report:
        raise HTTPException(status_code=404, detail=f"Report {report_id} not found.")
    return report

@router.post("/api/research/next-day-picks/resolve", dependencies=[Depends(require_admin)])
async def resolve_next_day_picks_route(req: NextDayResolveRequest):
    """Independently resolve post-session trade outcomes for a published report."""
    from agents.market_intelligence.next_day_picks import resolve_report_outcomes
    result = await asyncio.to_thread(
        resolve_report_outcomes,
        report_id=req.report_id,
        actual_session_candles=req.actual_candles
    )
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(status_code=status_code, content=result)


# ── Edge Engine Endpoints ───────────────────────────────────────────────────

@router.get("/api/edge/score/{symbol:path}")

async def get_edge_score(

    symbol: str,

    force_refresh: bool = Query(

        False, description="Bypass edge cache and compute fresh"

    ),

):

    """

    Get EdgeScore breakdown for a symbol.

    Uses {symbol:path} so crypto symbols like SOL/USDT survive URL routing.

    """

    try:

        from agents.macro.edge_score_engine import EdgeScoreEngine

        symbol_clean = symbol.replace("-", "/").upper()

        if "/" in symbol_clean and "USDT" in symbol_clean:

            asset_class = "crypto"

        elif "/" in symbol_clean:

            asset_class = "forex"

        elif symbol_clean in ["NIFTY", "BANKNIFTY", "FINNIFTY"]:

            asset_class = "index"

        else:

            asset_class = "nse"

        # Run blocking EdgeScoreEngine in a thread — it makes live HTTP calls

        # and takes several seconds on cache miss. Never block the event loop.

        def _compute():

            engine = (

                EdgeScoreEngine(cache_ttl_seconds=0)

                if force_refresh

                else EdgeScoreEngine()

            )

            return engine.get_edge_score(symbol_clean, asset_class)

        breakdown = await asyncio.wait_for(

            asyncio.to_thread(_compute),

            timeout=15.0,

        )

        cache_age_seconds = max(

            0,

            int((datetime.now(timezone.utc) - breakdown.timestamp).total_seconds()),

        )

        return {

            "symbol": symbol_clean,

            "asset_class": asset_class,

            "edge_score": breakdown.edge_score,

            "macro_score": breakdown.macro_score,

            "cot_score": breakdown.cot_score,

            "sentiment_score": breakdown.sentiment_score,

            "risk_score": breakdown.risk_score,

            "momentum_score": breakdown.momentum_score,

            "seasonal_bonus": breakdown.seasonal_bonus,

            "carry_bonus": breakdown.carry_bonus,

            "timestamp": breakdown.timestamp.isoformat(),

            "cache_hit": breakdown.cache_hit,

            "cache_age_seconds": cache_age_seconds,

            "force_refresh": force_refresh,

        }

    except asyncio.TimeoutError:

        logger.warning("EdgeScore timed out for %s", symbol)

        return {

            "error": "EdgeScore calculation timed out",

            "symbol": symbol,

            "edge_score": None,

        }

    except Exception as e:

        logger.error("Failed to get EdgeScore for %s: %s", symbol, e)

        return {"error": str(e), "symbol": symbol, "edge_score": None}

def _normalize_quote_key(sym: str) -> str:
    return str(sym or "").strip().upper().replace(".NS", "")


def _build_edge_quote_lookup() -> dict[str, dict[str, Optional[float]]]:
    """
    Build symbol -> {ltp, change_pct, volume} lookup from svc._market_data,
    falling back to svc._persisted_signals_snapshot, latest_signals:v1,
    and latest_market_snapshot when LIGHTWEIGHT_API_MODE leaves _market_data empty.
    """
    lookup: dict[str, dict[str, Optional[float]]] = {}

    def _merge(sym_key: str, ltp: Any, chg: Any, vol: Any) -> None:
        clean = _normalize_quote_key(sym_key)
        if not clean:
            return
        cur = lookup.setdefault(clean, {"ltp": None, "change_pct": None, "volume": None})
        if cur["ltp"] is None and ltp is not None:
            try:
                val = float(ltp)
                if val > 0:
                    cur["ltp"] = round(val, 4 if val < 10 else 2)
            except (TypeError, ValueError):
                pass
        if cur["change_pct"] is None and chg is not None:
            try:
                cur["change_pct"] = round(float(chg), 2)
            except (TypeError, ValueError):
                pass
        if cur["volume"] is None and vol is not None:
            try:
                v_f = float(vol)
                if v_f >= 0:
                    cur["volume"] = v_f
            except (TypeError, ValueError):
                pass

    mdata = getattr(svc, "_market_data", None) or {}
    if isinstance(mdata, dict):
        for sym_k, df_sym in mdata.items():
            if isinstance(df_sym, pd.DataFrame) and not df_sym.empty and "close" in df_sym.columns:
                try:
                    c_last = float(df_sym["close"].iloc[-1])
                    chg = None
                    if len(df_sym) >= 2 and float(df_sym["close"].iloc[-2]) > 0:
                        c_prev = float(df_sym["close"].iloc[-2])
                        chg = ((c_last - c_prev) / c_prev) * 100.0
                    vol = float(df_sym["volume"].iloc[-1]) if "volume" in df_sym.columns else None
                    _merge(sym_k, c_last, chg, vol)
                except Exception:
                    continue

    snap_list = getattr(svc, "_persisted_signals_snapshot", None) or []
    if isinstance(snap_list, list):
        for sig in snap_list:
            if isinstance(sig, dict) and sig.get("symbol"):
                _merge(
                    sig["symbol"],
                    sig.get("ltp") if sig.get("ltp") is not None else (sig.get("close") if sig.get("close") is not None else sig.get("price")),
                    sig.get("change_pct") if sig.get("change_pct") is not None else sig.get("pct_change"),
                    sig.get("volume"),
                )

    if not mdata:
        try:
            from db.runtime_state import get_runtime_state
            sig_state = get_runtime_state("latest_signals:v1")
            if isinstance(sig_state, dict) and isinstance(sig_state.get("signals"), list):
                for sig in sig_state["signals"]:
                    if isinstance(sig, dict) and sig.get("symbol"):
                        _merge(
                            sig["symbol"],
                            sig.get("ltp") if sig.get("ltp") is not None else (sig.get("close") if sig.get("close") is not None else sig.get("price")),
                            sig.get("change_pct") if sig.get("change_pct") is not None else sig.get("pct_change"),
                            sig.get("volume"),
                        )
            mkt_snap = get_runtime_state("latest_market_snapshot")
            if isinstance(mkt_snap, dict) and isinstance(mkt_snap.get("prices"), dict):
                for sym_k, p_info in mkt_snap["prices"].items():
                    if isinstance(p_info, dict):
                        _merge(
                            sym_k,
                            p_info.get("close") if p_info.get("close") is not None else p_info.get("ltp"),
                            p_info.get("change_pct"),
                            p_info.get("volume"),
                        )
        except Exception:
            pass

    return lookup


def _build_top_setup_row(
    symbol: str,
    cached: Any,
    score: float,
    quote_lookup: dict[str, dict[str, Optional[float]]],
    now_utc: datetime,
    default_asset_class: str = "nse",
) -> dict[str, Any]:
    cache_age_seconds = None
    if cached is not None and getattr(cached, "timestamp", None) is not None:
        cache_age_seconds = max(0, int((now_utc - cached.timestamp).total_seconds()))

    clean_sym = _normalize_quote_key(symbol)
    q = quote_lookup.get(clean_sym) or quote_lookup.get(symbol) or {}

    return {
        "symbol": symbol,
        "asset_class": (getattr(cached, "asset_class", None) or default_asset_class) if cached is not None else default_asset_class,
        "edge_score": score,
        "ltp": q.get("ltp"),
        "change_pct": q.get("change_pct"),
        "volume": q.get("volume"),
        "factor_coverage_pct": getattr(cached, "factor_coverage_pct", 100.0) if cached is not None else 100.0,
        "confidence": getattr(cached, "confidence", 1.0) if cached is not None else 1.0,
        "rationale": (getattr(cached, "rationale", "") or "Cached Quant Score") if cached is not None else "",
        "factors": getattr(cached, "factors", {}) if cached is not None else {},
        "macro": getattr(cached, "macro_score", None) if cached is not None else None,
        "cot": getattr(cached, "cot_score", None) if cached is not None else None,
        "sentiment": getattr(cached, "sentiment_score", None) if cached is not None else None,
        "risk": getattr(cached, "risk_score", None) if cached is not None else None,
        "momentum": getattr(cached, "momentum_score", None) if cached is not None else None,
        "seasonal": getattr(cached, "seasonal_bonus", None) if cached is not None else None,
        "carry": getattr(cached, "carry_bonus", None) if cached is not None else None,
        "cache_age_seconds": cache_age_seconds,
    }


@router.get("/api/edge/top-setups")
async def get_edge_top_setups(
    response: Response,
    asset_class: str = Query(
        "all", description="Asset class: all, forex, crypto, nse, index"
    ),
    min_score: float = Query(-100.0, description="Minimum EdgeScore threshold"),
    limit: int = Query(35, le=100, description="Maximum results to return"),
    force_refresh: bool = Query(
        False, description="Bypass edge cache and compute fresh"
    ),
):
    """
    Get top-ranked symbols by EdgeScore.
    Allows read-only crypto setups when is_crypto_research_allowed() is True;
    forex stays disabled while NSE Focus Mode (crypto_forex_enabled=false) is active.
    """
    try:
        from agents.macro.edge_score_engine import EdgeScoreEngine
        from agents.execution.market_control import is_crypto_forex_enabled, is_crypto_research_allowed

        ac_lower = asset_class.lower()
        crypto_forex_on = is_crypto_forex_enabled()
        crypto_research_on = is_crypto_research_allowed()

        if ac_lower == "forex" and not crypto_forex_on:
            return {
                "asset_class": asset_class,
                "min_score": min_score,
                "count": 0,
                "setups": [],
                "force_refresh": force_refresh,
                "status": "DISABLED_BY_MARKET_CONTROL",
                "message": "FOREX is disabled while NSE Focus Mode is active.",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        if ac_lower == "crypto" and not crypto_forex_on and not crypto_research_on:
            return {
                "asset_class": asset_class,
                "min_score": min_score,
                "count": 0,
                "setups": [],
                "force_refresh": force_refresh,
                "status": "DISABLED_BY_MARKET_CONTROL",
                "message": "CRYPTO is disabled while NSE Focus Mode is active.",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

        def _compute_top():
            engine = (
                EdgeScoreEngine(cache_ttl_seconds=0)
                if force_refresh
                else EdgeScoreEngine()
            )
            ranked = engine.get_top_setups(asset_class, min_score, limit)
            cached_map = engine._load_all_cached()
            quote_lookup = _build_edge_quote_lookup()
            now_utc = datetime.now(timezone.utc)
            default_ac = ac_lower if ac_lower != "all" else "nse"
            return [
                _build_top_setup_row(
                    symbol=symbol,
                    cached=cached_map.get(symbol) or engine._load_cache(symbol),
                    score=score,
                    quote_lookup=quote_lookup,
                    now_utc=now_utc,
                    default_asset_class=default_ac,
                )
                for symbol, score in ranked
            ]

        setups = []
        timed_out = False
        try:
            setups = await asyncio.wait_for(asyncio.to_thread(_compute_top), timeout=5.0)
        except asyncio.TimeoutError:
            timed_out = True
            logger.warning("Top setups calculation timed out (5s) — serving filtered cached setups")
            _trigger_edge_top_bg_refresh(asset_class)
            try:
                def _load_timeout_fallback():
                    engine = EdgeScoreEngine()
                    cached_map = engine._load_all_cached(force_reload=True)
                    universe_items = engine._resolve_universe_items(asset_class)
                    quote_lookup = _build_edge_quote_lookup()
                    now_utc = datetime.now(timezone.utc)
                    candidates = []
                    for sym, expected_ac in universe_items:
                        cached = cached_map.get(sym)
                        if not cached:
                            continue
                        row_ac = (getattr(cached, "asset_class", None) or expected_ac).lower()
                        if ac_lower != "all" and row_ac != ac_lower:
                            continue
                        if float(cached.edge_score) < float(min_score):
                            continue
                        candidates.append((sym, cached, float(cached.edge_score), expected_ac))
                    candidates.sort(key=lambda item: item[2], reverse=True)
                    return [
                        _build_top_setup_row(
                            symbol=sym,
                            cached=cached,
                            score=score,
                            quote_lookup=quote_lookup,
                            now_utc=now_utc,
                            default_asset_class=expected_ac,
                        )
                        for sym, cached, score, expected_ac in candidates[:limit]
                    ]

                setups = await asyncio.to_thread(_load_timeout_fallback)
            except Exception:
                setups = []

        if not setups or timed_out:
            _set_no_store(response)

        return {
            "asset_class": asset_class,
            "min_score": min_score,
            "count": len(setups),
            "setups": setups,
            "force_refresh": force_refresh,
            "timed_out": timed_out,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error("Failed to get top EdgeScore setups: %s", e)
        return {"error": str(e), "asset_class": asset_class, "setups": []}


@router.get("/api/edge/research/{symbol}")
async def get_edge_research_detail(symbol: str, asset_class: str | None = None):
    """
    Get deep-dive research intelligence for an individual asset.
    Returns institutional factor decomposition, news headlines, and transparency rationale.
    """
    try:
        from agents.macro.edge_score_engine import EdgeScoreEngine
        engine = EdgeScoreEngine()
        if not asset_class:
            sym_u = symbol.upper()
            if "/" in sym_u or sym_u.endswith("USDT"):
                asset_class = "crypto" if any(k in sym_u for k in ("USDT", "BTC", "ETH", "SOL", "BNB")) else "forex"
            elif any(c.isalpha() for c in sym_u):
                asset_class = "nse"
            else:
                asset_class = "forex"

        breakdown = await asyncio.to_thread(engine.get_edge_score, symbol, asset_class)
        return {
            "status": "ok",
            "symbol": symbol,
            "asset_class": getattr(breakdown, "asset_class", asset_class),
            "edge_score": breakdown.edge_score,
            "factor_coverage_pct": getattr(breakdown, "factor_coverage_pct", 100.0),
            "confidence": getattr(breakdown, "confidence", 1.0),
            "rationale": getattr(breakdown, "rationale", ""),
            "factors": getattr(breakdown, "factors", {}),
            "legacy_breakdown": {
                "macro": breakdown.macro_score,
                "cot": breakdown.cot_score,
                "sentiment": breakdown.sentiment_score,
                "risk": breakdown.risk_score,
                "momentum": breakdown.momentum_score,
                "seasonal": breakdown.seasonal_bonus,
                "carry": breakdown.carry_bonus,
            },
            "timestamp": breakdown.timestamp.isoformat(),
        }
    except Exception as exc:
        logger.error("Failed to fetch research detail for %s: %s", symbol, exc)
        raise HTTPException(status_code=500, detail=str(exc))

@router.get("/api/edge/macro-heatmap")
async def get_edge_macro_heatmap(
    force_refresh: bool = Query(
        False, description="Bypass edge cache and compute fresh"
    ),
):
    """
    Get macro heatmap showing EdgeScore components across all asset classes.
    Uses parallel 2.5s timeout per asset class, never sets missing factor to 0,
    and falls back to durable state snapshot to prevent UI blanking.
    """
    try:
        if not force_refresh:
            cached_hm = _MACRO_HEATMAP_CACHE.get("payload")
            if isinstance(cached_hm, dict) and (time.monotonic() - float(_MACRO_HEATMAP_CACHE.get("ts") or 0.0)) < _MACRO_HEATMAP_CACHE_TTL_SEC:
                return dict(cached_hm)

        async with _get_loop_lock(_MACRO_HEATMAP_LOCKS):
            if not force_refresh:
                cached_hm = _MACRO_HEATMAP_CACHE.get("payload")
                if isinstance(cached_hm, dict) and (time.monotonic() - float(_MACRO_HEATMAP_CACHE.get("ts") or 0.0)) < _MACRO_HEATMAP_CACHE_TTL_SEC:
                    return dict(cached_hm)

            from agents.macro.edge_score_engine import EdgeScoreEngine
            from config.settings import CRYPTO_SYMBOLS, FOREX_SYMBOLS, NSE_SYMBOLS
            from db.runtime_state import get_runtime_state, set_runtime_state

            engine = (
                EdgeScoreEngine(cache_ttl_seconds=0) if force_refresh else EdgeScoreEngine()
            )

            # Load durable snapshot for fallback
            durable_cached = {}
            try:
                raw_cached = await asyncio.to_thread(get_runtime_state, "latest_macro_heatmap")
                if raw_cached and isinstance(raw_cached, dict) and "heatmap" in raw_cached:
                    durable_cached = raw_cached["heatmap"]
            except Exception:
                pass

            _nse_equities = [
                s for s in (NSE_SYMBOLS or [])
                if s not in ("NIFTY 50", "BANKNIFTY", "SENSEX", "NIFTY", "FINNIFTY", "NIFTY BANK")
            ]
            asset_samples = {
                "forex": FOREX_SYMBOLS[0] if FOREX_SYMBOLS else "EUR/USD",
                "crypto": CRYPTO_SYMBOLS[0] if CRYPTO_SYMBOLS else "BTC/USDT",
                "nse": "RELIANCE" if "RELIANCE" in _nse_equities else (_nse_equities[0] if _nse_equities else "RELIANCE"),
                "index": "NIFTY",
            }

            async def _fetch_asset_class(asset_class: str, symbol: str) -> tuple[str, dict]:
                try:
                    # 2.5s strict timeout per asset class to keep overall route responsive
                    breakdown = await asyncio.wait_for(
                        asyncio.to_thread(engine.get_edge_score, symbol, asset_class),
                        timeout=2.5,
                    )
                    cache_age_seconds = max(
                        0,
                        int((datetime.now(timezone.utc) - breakdown.timestamp).total_seconds()),
                    )
                    return asset_class, {
                        "macro_score": breakdown.macro_score,
                        "cot_score": breakdown.cot_score,
                        "sentiment_score": breakdown.sentiment_score,
                        "risk_score": breakdown.risk_score,
                        "momentum_score": breakdown.momentum_score,
                        "edge_score": breakdown.edge_score,
                        "sample_symbol": symbol,
                        "cache_hit": breakdown.cache_hit,
                        "cache_age_seconds": cache_age_seconds,
                        "status": "LIVE" if not breakdown.cache_hit else "CACHED",
                    }
                except Exception as exc:
                    logger.warning("Fast macro fetch timeout/error for %s: %s", asset_class, exc)
                    # Fallback to durable cached snapshot if available
                    if asset_class in durable_cached:
                        fallback_item = dict(durable_cached[asset_class])
                        fallback_item["status"] = "DURABLE_FALLBACK"
                        fallback_item["sample_symbol"] = symbol
                        return asset_class, fallback_item

                    # Neutral baseline rather than zero (neutral edge is 50.0)
                    return asset_class, {
                        "macro_score": 50.0,
                        "cot_score": 50.0,
                        "sentiment_score": 50.0,
                        "risk_score": 50.0,
                        "momentum_score": 50.0,
                        "edge_score": 50.0,
                        "sample_symbol": symbol,
                        "status": "NEUTRAL_FALLBACK",
                        "error": str(exc),
                    }

            results = await asyncio.gather(
                *[_fetch_asset_class(ac, sym) for ac, sym in asset_samples.items()]
            )
            heatmap = dict(results)

            has_fresh_data = any(v.get("status") in ("LIVE", "CACHED") for v in heatmap.values())
            prev_ts = raw_cached.get("timestamp") if isinstance(raw_cached, dict) else None
            payload = {
                "heatmap": heatmap,
                "force_refresh": force_refresh,
                "timestamp": datetime.now(timezone.utc).isoformat() if has_fresh_data else (prev_ts or None),
                "real_data": has_fresh_data,
                "stale_fallback": not has_fresh_data and bool(durable_cached),
            }

            if has_fresh_data:
                _MACRO_HEATMAP_CACHE["ts"] = time.monotonic()
                _MACRO_HEATMAP_CACHE["payload"] = payload
                # Only persist fresh snapshots so stale durable fallbacks never mask feed age.
                try:
                    await asyncio.to_thread(set_runtime_state, "latest_macro_heatmap", payload)
                except Exception:
                    pass

            if _is_lightweight_mode():
                svc._force_free_memory()

            return payload

    except Exception as e:
        logger.error(f"Failed to generate macro heatmap: {e}")
        return {"error": str(e), "heatmap": {}}

@router.get("/api/macro/intelligence")
async def get_macro_intelligence(force_refresh: bool = Query(False, description="Bypass cache and fetch fresh")):
    """Get real-time global commodities, yields, US indices, macro regime, and targeted breaking news."""
    from agents.market_intelligence.global_macro_fetcher import get_global_macro_fetcher
    from dataclasses import asdict
    try:
        async with _get_loop_lock(_MACRO_INTEL_LOCKS):
            fetcher = get_global_macro_fetcher()
            intel = await asyncio.to_thread(fetcher.get_intelligence, force_refresh)
            out = {"status": "ok", "macro": asdict(intel)}
            if force_refresh and _is_lightweight_mode():
                del intel
                svc._force_free_memory()
            return out
    except Exception as e:
        logger.error("Failed to get macro intelligence: %s", e)
        return {"status": "error", "error": str(e)}

@router.get("/api/macro/sector-impact")
async def get_macro_sector_impact(symbol: str = Query(..., description="Stock symbol (e.g. ASIANPAINT)"), direction: str = Query("LONG", description="Trade direction (LONG/SHORT)")):
    """Evaluate whether a proposed trade setup violates severe macro sector risk headwinds."""
    from agents.market_intelligence.global_macro_fetcher import get_global_macro_fetcher
    try:
        fetcher = get_global_macro_fetcher()
        allowed, reason = await asyncio.to_thread(fetcher.evaluate_macro_sector_gate, symbol, direction)
        return {
            "symbol": symbol.upper(),
            "direction": direction.upper(),
            "allowed": allowed,
            "block_reason": reason,
        }
    except Exception as e:
        logger.error("Failed to evaluate macro sector impact: %s", e)
        return {"allowed": True, "block_reason": None, "error": str(e)}

_RISK_GAUGE_REFRESH_TASK: Optional[asyncio.Task] = None


def _get_or_start_risk_gauge_refresh(cache_ttl_seconds: int) -> asyncio.Task:
    """Coalesce RiskGauge refreshes into a single background thread task so the event loop never blocks."""
    global _RISK_GAUGE_REFRESH_TASK
    if _RISK_GAUGE_REFRESH_TASK is not None and not _RISK_GAUGE_REFRESH_TASK.done():
        return _RISK_GAUGE_REFRESH_TASK

    from agents.macro.risk_gauge import RiskGauge

    async def _run_refresh():
        try:
            bg_gauge = RiskGauge(cache_ttl_seconds=cache_ttl_seconds)
            res = await asyncio.to_thread(bg_gauge.fetch_risk_indicators)
            if _is_lightweight_mode():
                svc._force_free_memory()
            return res
        except Exception as exc:
            logger.warning("Background RiskGauge refresh failed: %s", exc)
            return None

    task = asyncio.create_task(_run_refresh())
    _RISK_GAUGE_REFRESH_TASK = task
    return task


@router.get("/api/edge/risk-gauge")

async def get_edge_risk_gauge(

    force_refresh: bool = Query(

        False, description="Bypass risk cache and compute fresh"

    ),

):

    """

    Get current risk regime from the Edge Engine.

    Returns risk indicators (VIX, BTC, Nifty, USD/JPY, Gold) and overall

    risk score. Useful for understanding whether the market is in risk-on

    or risk-off mode.

    """

    try:

        from agents.macro.risk_gauge import RiskGauge

        def _vix_trend(change_pct) -> str:

            if change_pct is None:

                return "FLAT"

            if change_pct > 0:

                return "RISING"

            if change_pct < 0:

                return "FALLING"

            return "FLAT"

        is_mkt_open = False
        try:
            from agents.execution.session_guard import is_nse_market_open
            res_open = is_nse_market_open()
            is_mkt_open = bool(res_open[0]) if isinstance(res_open, tuple) else bool(res_open)
        except Exception:
            pass
        active_ttl = 0 if force_refresh else (60 if is_mkt_open else 300)
        gauge = RiskGauge(cache_ttl_seconds=active_ttl)

        cached = None if force_refresh else await asyncio.to_thread(gauge._load_cache)
        if cached is not None and gauge._is_cache_fresh(cached):
            payload_key = (cached.timestamp.isoformat(), bool(is_mkt_open))
            cached_entry = _RISK_GAUGE_PAYLOAD_CACHE.get(payload_key)
            if cached_entry is not None and (time.monotonic() - cached_entry[0]) < active_ttl:
                out = dict(cached_entry[1])
                out["cache_age_seconds"] = max(
                    0, int((datetime.now(timezone.utc) - cached.timestamp).total_seconds())
                )
                return out
            indicators = cached
        elif cached is not None:
            # Stale-While-Revalidate: serve cached snapshot immediately and refresh off-loop in background
            _get_or_start_risk_gauge_refresh(active_ttl)
            indicators = cached
        else:
            async with _get_loop_lock(_RISK_GAUGE_LOCKS):
                cached = None if force_refresh else await asyncio.to_thread(gauge._load_cache)
                if cached is not None and gauge._is_cache_fresh(cached):
                    indicators = cached
                elif cached is not None and not force_refresh:
                    _get_or_start_risk_gauge_refresh(active_ttl)
                    indicators = cached
                else:
                    indicators = await asyncio.wait_for(
                        asyncio.to_thread(gauge.fetch_risk_indicators),
                        timeout=35.0,
                    )
                    if _is_lightweight_mode():
                        svc._force_free_memory()

        breakdown = gauge.get_risk_breakdown(indicators)
        risk_score = breakdown["score"]
        adjustments = breakdown["adjustments"]
        weight_sum = breakdown["weight_sum"]
        score_reconciles = breakdown["score_reconciles"]
        cautions = breakdown["cautions"]
        indicators_detail = breakdown["details"]

        updated_at = indicators.timestamp.isoformat()

        regime = indicators.risk_regime

        vix_trend = _vix_trend(indicators.vix_change_pct)

        indicators_payload = {
            "vix": indicators.vix,
            "vix_change_pct": indicators.vix_change_pct,
            "vix_trend": vix_trend,
            "vix_fetched_at": indicators.vix_fetched_at.isoformat() if indicators.vix_fetched_at else None,
            "india_vix": getattr(indicators, "india_vix", None),
            "india_vix_change_pct": getattr(indicators, "india_vix_change_pct", None),
            "india_vix_trend": getattr(indicators, "india_vix_trend", "FLAT"),
            "india_vix_fetched_at": indicators.india_vix_fetched_at.isoformat() if getattr(indicators, "india_vix_fetched_at", None) else None,
            "ad_ratio": getattr(indicators, "ad_ratio", None),
            "above_ema20_pct": getattr(indicators, "above_ema20_pct", None),
            "breadth_regime": getattr(indicators, "breadth_regime", "NEUTRAL"),
            "btc_trend": indicators.btc_trend,
            "nifty_trend": indicators.nifty_trend,
            "usdjpy_level": indicators.usdjpy_level,
            "usdjpy_trend": indicators.usdjpy_trend,
            "gold_trend": indicators.gold_trend,
        }

        cache_age_seconds = max(
            0,
            int((datetime.now(timezone.utc) - indicators.timestamp).total_seconds()),
        )

        payload = {
            "risk_score": risk_score,
            "regime": regime,
            "posture": getattr(indicators, "posture", "OPEN"),
            "vetoes": getattr(indicators, "vetoes", []),
            "cautions": cautions,
            "data_integrity": getattr(indicators, "data_integrity", "CONFIRMED"),
            "adjustments": adjustments,
            "weight_sum": weight_sum,
            "normalized": True,
            "score_reconciles": score_reconciles,
            "indicators": indicators_payload,
            "indicators_detail": indicators_detail,
            "updated_at": updated_at,
            "cache_age_seconds": cache_age_seconds,
            "force_refresh": force_refresh,
            # Backward-compatible & enhanced aliases
            "risk_regime": regime,
            "vix_level": indicators.vix,
            "vix_trend": vix_trend,
            "india_vix_level": getattr(indicators, "india_vix", None),
            "india_vix_trend": getattr(indicators, "india_vix_trend", "FLAT"),
            "market_breadth": getattr(indicators, "breadth_regime", "NEUTRAL"),
            "ad_ratio": getattr(indicators, "ad_ratio", None),
            "btc_trend": indicators.btc_trend,
            "nifty_trend": indicators.nifty_trend,
            "usdjpy_trend": indicators.usdjpy_trend,
            "gold_trend": indicators.gold_trend,
            "timestamp": updated_at,
        }
        if not force_refresh and gauge._is_cache_fresh(indicators):
            payload_key = (indicators.timestamp.isoformat(), bool(is_mkt_open))
            if payload_key in _RISK_GAUGE_PAYLOAD_CACHE:
                _RISK_GAUGE_PAYLOAD_CACHE.move_to_end(payload_key)
            _RISK_GAUGE_PAYLOAD_CACHE[payload_key] = (time.monotonic(), dict(payload))
            while len(_RISK_GAUGE_PAYLOAD_CACHE) > _RISK_GAUGE_PAYLOAD_CACHE_MAX:
                _RISK_GAUGE_PAYLOAD_CACHE.popitem(last=False)
        return payload

    except Exception as e:

        logger.error(f"Failed to get risk gauge: {e}")

        return {"error": str(e)}

@router.get("/api/nse/dashboard")

async def get_nse_dashboard_snapshot():

    """Aggregate NSE dashboard snapshot for faster UI bootstrap."""

    if not svc._movers_cache.get("gainers") and (svc._market_data or svc._persisted_signals_snapshot):

        svc._refresh_movers_cache()

    mood = svc._compute_market_mood()

    summary = svc._build_ai_market_summary(mood)

    movers_updated_at = (

        svc._movers_cache.get("updated_at") or datetime.now().isoformat()

    )

    gainers = list((svc._movers_cache.get("gainers") or [])[:7])

    losers = list((svc._movers_cache.get("losers") or [])[:7])

    return {

        "timestamp": datetime.now().isoformat(),

        "last_refresh": svc._last_refresh.isoformat()

        if svc._last_refresh != datetime.min

        else None,

        "loading": svc.get_loading_status() if hasattr(svc, "get_loading_status") else svc._loading_status,

        "mood": mood,

        "ai_summary": summary,

        "movers": {

            "gainers": gainers,

            "losers": losers,

            "updated_at": movers_updated_at,

        },

    }

