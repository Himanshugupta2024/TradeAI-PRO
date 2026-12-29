"""
TradeAI PRO — Forex Domain Router.
==================================
Routes:
  - GET /api/forex/rates
  - GET /api/forex/signals
  - GET /api/forex/intelligence
  - GET /api/forex/signal/{symbol}
  - GET /api/forex/sessions
  - GET /api/forex/ohlcv/{symbol}
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Query, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from config import settings
from api.security import require_admin
from agents.execution.market_control import is_crypto_forex_enabled, is_crypto_research_allowed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["forex"])
_FOREX_PAIR_RE = re.compile(r"^[A-Z]{3}[/_][A-Z]{3}$")
_FOREX_ALLOWED_INTERVALS = frozenset({"5m", "15m", "1h", "4h", "1day", "1d"})

# Fallback definitions if fetcher is missing
try:
    from agents.data_ingestion.forex_fetcher import (
        get_all_forex_rates,
        get_forex_ohlcv,
        get_global_live_quotes,
        get_last_rates_source,
        get_twelve_data_quota_status,
    )
    from agents.market_intelligence.forex_scanner import (
        is_forex_scanning,
        scan_all_forex,
        scan_forex_setup,
        _scan_cache,
    )
except ImportError:
    def get_all_forex_rates():
        return {}
    def get_last_rates_source():
        return "unavailable"
    def get_global_live_quotes(*args, **kwargs):
        return {"quotes": [], "fx_majors": [], "spot_metals": [], "source": "UNAVAILABLE", "freshness": "UNAVAILABLE", "paper_only": True}
    def get_twelve_data_quota_status():
        return {"key_configured": False, "credits_used_today": 0, "credits_limit": 800, "live_soft_cap": 720, "backed_off": False}
    def get_forex_ohlcv(*args, **kwargs):
        import pandas as pd
        return pd.DataFrame()
    def is_forex_scanning():
        return False
    def scan_all_forex():
        return []
    def scan_forex_setup(*args, **kwargs):
        return None
    _scan_cache = {}

@router.get("/api/forex/rates")
async def get_forex_rates():
    from agents.execution.market_control import is_crypto_research_allowed
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only FX conversion rates are disabled under NSE Focus Mode (Section 6A)."}
        )

    """Return live rates for all configured forex pairs."""

    try:

        rates = await asyncio.to_thread(get_all_forex_rates)
        src = get_last_rates_source()
        quota = get_twelve_data_quota_status()

        return {

            "rates": rates,

            "updated_at": datetime.now(timezone.utc).isoformat(),

            "source": src,

            "freshness": "LIVE" if src == "twelve_data" else ("DELAYED" if src in ("yfinance", "mixed", "cache") else "UNAVAILABLE"),

            "key_configured": quota.get("key_configured", False),

            "credits_used_today": quota.get("credits_used_today", 0),

            "credits_limit": quota.get("credits_limit", 800),

            "paper_only": True,

        }

    except Exception as e:

        logger.error("Forex rates error: %s", e)

        return JSONResponse(status_code=503, content={"error": str(e), "rates": {}})


@router.get("/api/forex/live-quotes")
async def get_forex_live_quotes(force: bool = Query(False, description="Force refresh if server cache is >=60s old")):
    """Paced batch live quotes for global FX majors + spot Gold/Silver (XAU/USD, XAG/USD). Paper-only."""
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only Forex research is disabled under current Market Control policy."}
        )
    try:
        payload = await asyncio.to_thread(get_global_live_quotes, force_refresh=force)
        is_live = payload.get("freshness") == "LIVE" and payload.get("source") in ("TWELVE_DATA", "MIXED")
        headers = {
            "Cache-Control": "private, max-age=15" if is_live else "no-store, no-cache, must-revalidate, max-age=0"
        }
        return JSONResponse(status_code=200, content=payload, headers=headers)
    except Exception as e:
        logger.error("Forex live quotes error: %s", type(e).__name__)
        return JSONResponse(
            status_code=503,
            content={"error": "Global live quotes unavailable", "quotes": [], "freshness": "UNAVAILABLE", "paper_only": True},
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

@router.get("/api/forex/signals")

async def get_forex_signals():
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only Forex research is disabled under current Market Control policy."}
        )

    """Return cached forex swing setups sorted by strength score, segregated by qualification."""

    try:

        from agents.market_intelligence.forex_scanner import _scan_cache, is_forex_scanning, scan_all_forex

        if _scan_cache.get("setups"):

            all_dicts = [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in _scan_cache["setups"]]

        else:

            db_fx = None
            try:
                from db.runtime_state import get_runtime_state
                db_fx = await asyncio.to_thread(get_runtime_state, "latest_forex_scan:v1")
            except Exception:
                db_fx = None

            if isinstance(db_fx, dict) and isinstance(db_fx.get("setups"), list) and db_fx.get("setups"):
                all_dicts = [dict(row) for row in db_fx["setups"]]
            else:
                if not is_forex_scanning():
                    def _run_bg_scan():
                        try:
                            scan_all_forex()
                        except Exception as bg_exc:
                            logger.warning("Background forex scan failed: %s", bg_exc)
                    asyncio.create_task(asyncio.to_thread(_run_bg_scan))
                all_dicts = []

        qualified = [s for s in all_dicts if s.get("status") == "QUALIFIED"]

        skipped = [s for s in all_dicts if s.get("status") == "SKIP"]

        top_setups = qualified[:3]

        return {

            "setups": all_dicts,

            "qualified_setups": qualified,

            "top_setups": top_setups,

            "skipped_setups": skipped,

            "count": len(all_dicts),

            "qualified_count": len(qualified),

            "scanning_in_background": is_forex_scanning(),

            "updated_at": datetime.now().isoformat(),

        }

    except Exception as e:

        logger.error("Forex signals error: %s", e)

        return JSONResponse(status_code=503, content={"error": str(e), "setups": []})

@router.get("/api/forex/intelligence")

async def get_forex_intelligence():
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only Forex research is disabled under current Market Control policy."}
        )

    """Return relative currency strengths, risk sentiment, and session overlap liquidity."""

    try:

        from agents.data_ingestion.forex_fetcher import (
            _ohlcv_cache,
            compute_currency_strengths,
            compute_session_intelligence,
        )
        from agents.market_intelligence.forex_correlation import compute_pair_correlation_matrix
        from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout
        from agents.market_intelligence.forex_risk import compute_historical_var_cvar

        sess = await asyncio.to_thread(compute_session_intelligence)

        cs = await asyncio.to_thread(compute_currency_strengths)

        event_gate = await asyncio.to_thread(assess_forex_event_blackout, "USD/INR")

        def _corr_and_var_from_cache():
            import pandas as pd
            from agents.analytics.risk_xray import compute_basket_risk_xray
            closes_by_pair = {}
            iv_by_pair = {}
            for (pair, iv), entry in list((_ohlcv_cache or {}).items()):
                if iv not in ("1day", "4h") or not isinstance(entry, dict):
                    continue
                df = entry.get("df")
                if df is not None and hasattr(df, "empty") and not df.empty and "close" in df.columns:
                    # Prefer 1day over 4h when both cached
                    if pair not in closes_by_pair or iv == "1day":
                        closes_by_pair[pair] = df["close"]
                        iv_by_pair[pair] = iv
            var_metrics = {}
            for pair, ser in closes_by_pair.items():
                vm = compute_historical_var_cvar(ser, confidence=0.95, min_periods=30, window_label=iv_by_pair.get(pair, "1d"))
                if vm is not None:
                    var_metrics[pair] = vm
            risk_xray = {"available": False, "reason": "need_at_least_2_cached_pairs", "assets": [], "paper_only": True}
            if len(closes_by_pair) >= 2:
                try:
                    c_df = pd.DataFrame({k: pd.to_numeric(v, errors="coerce") for k, v in closes_by_pair.items()}).dropna(how="all")
                    risk_xray = compute_basket_risk_xray(c_df, min_history=20)
                except Exception as rx_exc:
                    logger.debug("[Forex] Risk X-Ray skipped: %s", rx_exc)
            if len(closes_by_pair) < 2:
                return {}, "unavailable", var_metrics, risk_xray
            mat = compute_pair_correlation_matrix(closes_by_pair, min_periods=15)
            return mat, ("cached_ohlcv" if mat else "unavailable"), var_metrics, risk_xray

        corr_matrix, corr_source, var_metrics, risk_xray = await asyncio.to_thread(_corr_and_var_from_cache)

        def _macro_snapshot_sync():
            try:
                from dataclasses import asdict
                from agents.market_intelligence.global_macro_fetcher import get_global_macro_fetcher
                intel = get_global_macro_fetcher().get_intelligence(force_refresh=False)
                return {
                    "feed_source": str(getattr(intel, "feed_source", "FALLBACK")),
                    "macro_regime": str(getattr(intel, "macro_regime", "NEUTRAL")),
                    "macro_cue_summary": str(getattr(intel, "macro_cue_summary", "")),
                    "timestamp": getattr(intel, "timestamp", None),
                    "quotes": {
                        "dxy": asdict(intel.dxy_dollar_index),
                        "us_10y": asdict(intel.us_10y_yield),
                        "brent": asdict(intel.brent_crude),
                        "wti": asdict(intel.wti_crude),
                        "gold": asdict(intel.gold),
                        "sp500": asdict(intel.sp500),
                        "nasdaq": asdict(intel.nasdaq),
                    },
                }
            except Exception as m_exc:
                logger.debug("[Forex] Macro snapshot unavailable: %s", m_exc)
                return {"feed_source": "UNAVAILABLE", "macro_regime": "UNKNOWN", "quotes": {}}

        macro_snapshot = await asyncio.to_thread(_macro_snapshot_sync)

        return {

            "session_intelligence": sess,

            "currency_strengths": cs.get("strengths", {}),

            "risk_sentiment": cs.get("risk_sentiment", "NEUTRAL"),

            "growth_score": cs.get("growth_score", 0.0),

            "safe_haven_score": cs.get("safe_haven_score", 0.0),

            "event_gate": event_gate,

            "correlation_matrix": corr_matrix,

            "correlation_source": corr_source,

            "var_metrics": var_metrics,

            "risk_xray": risk_xray,

            "wf_honesty_note": "10y rolling WF audit: FOREX 1d DSR = 0.00 across all stop widths — paper research & macro context only.",

            "macro_snapshot": macro_snapshot,

            "paper_only": True,

            "read_only_mode": not is_crypto_forex_enabled(),

            "updated_at": datetime.now().isoformat(),

        }

    except Exception as e:

        logger.error("Forex intelligence error: %s", e)

        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/api/forex/signal/{symbol}")

async def get_forex_signal(symbol: str):
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only Forex research is disabled under current Market Control policy."}
        )

    """

    Return a fresh single-pair forex setup.

    symbol format in URL: EUR_USD  (underscore; converted to EUR/USD internally)

    """

    try:

        norm = symbol.strip().upper()
        if not _FOREX_PAIR_RE.match(norm):
            raise HTTPException(status_code=400, detail=f"Invalid forex symbol format: {symbol}")
        display_symbol = norm.replace("_", "/")

        df_4h = await asyncio.to_thread(get_forex_ohlcv, display_symbol, "4h", 200)

        df_daily = await asyncio.to_thread(get_forex_ohlcv, display_symbol, "1day", 100)

        setup = await asyncio.to_thread(

            scan_forex_setup, display_symbol, df_4h, df_daily

        )

        from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout

        event_gate = await asyncio.to_thread(assess_forex_event_blackout, display_symbol)

        if setup is None:

            return {

                "symbol": display_symbol,

                "setup": None,

                "event_gate": event_gate,

                "paper_only": True,

                "message": "No valid setup found",

            }

        return {
            "symbol": display_symbol,
            "setup": setup.to_dict(),
            "event_gate": event_gate,
            "paper_only": True,
        }

    except HTTPException:
        raise
    except Exception as e:

        logger.error("Forex single signal error for %s: %s", symbol, e)

        return JSONResponse(status_code=503, content={"error": str(e), "setup": None})

@router.get("/api/forex/sessions")

async def get_forex_sessions():

    """

    Return current session status for all forex sessions.

    Includes: active/inactive flag, best pairs, and minutes until next session open.

    """

    try:

        from zoneinfo import ZoneInfo

        from agents.data_ingestion.forex_fetcher import is_session_active

        _IST = ZoneInfo("Asia/Kolkata")

        now_ist = datetime.now(_IST)

        now_time = now_ist.strftime("%H:%M")

        result = {}

        from config import settings as _s

        def _minutes_until(target_time: str) -> int:

            th, tm = map(int, target_time.split(":"))

            nh, nm = map(int, now_time.split(":"))

            target_mins = th * 60 + tm

            now_mins = nh * 60 + nm

            diff = target_mins - now_mins

            if diff <= 0:

                diff += 1440  # next day

            return diff

        def _in_session(start: str, end: str, current: str) -> bool:

            if start <= end:

                return start <= current < end

            return current >= start or current < end

        is_weekend_global = now_ist.weekday() == 5 or (now_ist.weekday() == 6 and now_ist.hour < 23)
        is_weekend_nse = now_ist.weekday() >= 5

        for sess_name, sess_data in _s.FOREX_SESSIONS.items():

            start = sess_data["start"]

            end = sess_data["end"]

            closed_wknd = is_weekend_nse if sess_name == "NSE_INR" else is_weekend_global
            active = False if closed_wknd else _in_session(start, end, now_time)

            minutes_to_open = 0 if active else _minutes_until(start)

            result[sess_name] = {

                "active": active,

                "start_ist": start,

                "end_ist": end,

                "best_pairs": sess_data.get("best_pairs", []),

                "minutes_to_open": minutes_to_open,

            }

        return {

            "sessions": result,

            "current_ist": now_time,

            "is_weekend": is_weekend_global,

            "updated_at": now_ist.isoformat(),

        }

    except Exception as e:

        logger.error("Forex sessions error: %s", e)

        return JSONResponse(status_code=503, content={"error": str(e), "sessions": {}})

@router.get("/api/forex/ohlcv/{symbol}")

async def get_forex_ohlcv_endpoint(

    symbol: str,

    interval: str = Query("4h", description="Candle interval: 5m, 15m, 1h, 4h, 1day"),

    bars: int = Query(120, ge=10, le=500, description="Number of candles to return"),

):
    if not is_crypto_research_allowed():
        return JSONResponse(
            status_code=403,
            content={"error": "Read-only Forex research is disabled under current Market Control policy."}
        )

    """

    Return OHLCV candles for a forex pair (for charting).

    symbol format in URL: EUR_USD  (underscore; converted to EUR/USD internally)

    """

    try:

        norm = symbol.strip().upper()
        if not _FOREX_PAIR_RE.match(norm):
            raise HTTPException(status_code=400, detail=f"Invalid forex symbol format: {symbol}")
        iv = interval.strip()
        if iv not in _FOREX_ALLOWED_INTERVALS:
            raise HTTPException(status_code=400, detail=f"Unsupported interval: {interval}. Allowed: 5m, 15m, 1h, 4h, 1day")
        if iv == "1d":
            iv = "1day"
        display_symbol = norm.replace("_", "/")

        df = await asyncio.to_thread(get_forex_ohlcv, display_symbol, iv, bars)

        if df.empty:
            return JSONResponse(
                status_code=200,
                content={"symbol": display_symbol, "interval": iv, "candles": [], "count": 0, "freshness": "UNAVAILABLE", "source": "unavailable"},
                headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
            )

        records = df.assign(

            timestamp=df["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        ).to_dict(orient="records")

        return {

            "symbol": display_symbol,

            "interval": iv,

            "candles": records,

            "count": len(records),

            "freshness": "DELAYED",

            "source": "YAHOO_CHART_V8",

            "paper_only": True,

        }

    except HTTPException:
        raise
    except Exception as e:

        logger.error("Forex OHLCV error for %s: %s", symbol, e)

        return JSONResponse(status_code=503, content={"error": str(e), "candles": []})


class ForexPaperTradeRequest(BaseModel):
    symbol: str
    direction: str
    entry: float
    stop_loss: float
    target: float
    atr: float = 0.0
    confidence: float = 65.0
    strategy: str = "FOREX_SWING_4H"


@router.post("/api/forex/paper-trade", dependencies=[Depends(require_admin)])
async def execute_forex_paper_trade(req: ForexPaperTradeRequest):
    """Execute a strict paper-only Forex swing trade into INR base accounting."""
    if not is_crypto_forex_enabled():
        return JSONResponse(
            status_code=403,
            content={"error": "Crypto & Forex trading is disabled under NSE Focus Mode (Section 6A)."},
        )

    from agents.execution.paper_trading import PaperTradingEngine, validate_trade_geometry
    from agents.execution.currency import resolve_instrument_identity

    sym = req.symbol.strip().upper().replace("_", "/")
    ac, _, _ = resolve_instrument_identity(sym)
    if ac != "FOREX":
        raise HTTPException(status_code=400, detail=f"Expected a Forex pair (got {sym} -> {ac})")

    d = req.direction.strip().upper()
    ok_geom, geom_msg = validate_trade_geometry(d, float(req.entry), float(req.stop_loss), float(req.target))
    if not ok_geom:
        raise HTTPException(status_code=400, detail=geom_msg)

    def _exec_sync():
        engine = PaperTradingEngine()
        trade = engine.execute(
            symbol=sym,
            direction=d,
            entry=float(req.entry),
            sl=float(req.stop_loss),
            tp=float(req.target),
            atr=float(req.atr or 0.0),
            signal_type=req.strategy,
            regime="TREND",
            confidence=float(req.confidence or 65.0),
            p_calibrated=None,
            p_source="forex_manual_paper",
            min_rr=1.5,
        )
        return trade, engine.last_rejection_reason, engine.get_slot_buckets_summary()

    trade, rej_reason, buckets = await asyncio.to_thread(_exec_sync)
    if not trade:
        return JSONResponse(
            status_code=400,
            content={"executed": False, "error": rej_reason or "Risk rules rejected trade", "slot_buckets": buckets},
        )
    try:
        from agents.notifications.telegram_alerts import send_trade_opened_alert

        en_f = float(trade.entry_price)
        sl_f = float(req.stop_loss)
        tp_f = float(req.target)
        rk = abs(en_f - sl_f)
        snap_alert = {
            "id": str(trade.id),
            "symbol": str(trade.symbol),
            "market": "FOREX",
            "direction": str(trade.direction).upper(),
            "timeframe": "1h",
            "status": "ACTIVE",
            "entry": en_f,
            "original_sl": sl_f,
            "current_sl": sl_f,
            "tp1": tp_f,
            "tp2": tp_f,
            "rr_tp1": round(abs(tp_f - en_f) / rk, 2) if rk > 0 else None,
            "strategy_variant": str(req.strategy or "FOREX_PAPER"),
            "regime_at_entry": "TREND",
        }
        asyncio.create_task(asyncio.to_thread(send_trade_opened_alert, snap_alert))
    except Exception:
        pass
    return {
        "executed": True,
        "paper_only": True,
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "direction": trade.direction,
        "quantity": trade.quantity,
        "entry_price": trade.entry_price,
        "slot_buckets": buckets,
    }

