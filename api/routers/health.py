"""
TradeAI PRO — Health & System Inspection Domain Router.
=======================================================
Routes:
  - GET|HEAD /favicon.ico
  - GET|HEAD /api/health
  - GET|HEAD /api/ready
  - GET|HEAD /api/system/memory
  - GET /api/system/data-health
  - GET /api/health/live
  - GET /api/health/ready
  - GET /api/health/providers
"""

from __future__ import annotations

import os
import sys
import time
import math
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional, Dict, Any

from fastapi import APIRouter, Response, HTTPException, Header, status
from fastapi.responses import JSONResponse, FileResponse

from config import settings
import api.service as svc
from api.service import (
    _loading_status,
    _SERVER_START_TIME,
    _force_free_memory,
    _get_providers_telemetry,
    _get_feed_status,
    is_market_open,
)

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "dashboard")

router = APIRouter(tags=["health"])

import asyncio
import hashlib
import hmac
import subprocess
import weakref
from db.connection import check_db_connectivity

_HEALTH_CHECK_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_health_check_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _HEALTH_CHECK_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _HEALTH_CHECK_LOCKS[loop] = lock
    return lock

_BUILD_SHA_CACHE: str | None = None
_CONFIG_HASH_CACHE: str | None = None
_BOOT_TIME_CACHE: str | None = None

try:
    _commit = os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GIT_COMMIT")
    if _commit:
        _BUILD_SHA_CACHE = _commit[:8]
    else:
        _BUILD_SHA_CACHE = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True, timeout=1).strip()
except Exception:
    _BUILD_SHA_CACHE = "prod"

def _get_build_sha() -> str:
    global _BUILD_SHA_CACHE
    if _BUILD_SHA_CACHE is not None:
        return _BUILD_SHA_CACHE
    return "prod"

def _get_boot_time() -> str:
    """Return ISO UTC timestamp of server startup (cached after first resolution)."""
    global _BOOT_TIME_CACHE
    if _BOOT_TIME_CACHE is not None:
        return _BOOT_TIME_CACHE
    start_t = getattr(svc, "_SERVER_START_TIME", None)
    if start_t:
        _BOOT_TIME_CACHE = datetime.fromtimestamp(start_t, tz=timezone.utc).isoformat()
    else:
        _BOOT_TIME_CACHE = datetime.now(timezone.utc).isoformat()
    return _BOOT_TIME_CACHE

def _get_config_hash() -> str:
    """Deterministic 12-char SHA-256 fingerprint of critical risk and deployment settings."""
    global _CONFIG_HASH_CACHE
    if _CONFIG_HASH_CACHE is not None:
        return _CONFIG_HASH_CACHE
    parts = [
        str(getattr(settings, "LIGHTWEIGHT_API_MODE", False)),
        str(getattr(settings, "SWING_MAX_SECTOR_CONCENTRATION", 2)),
        str(getattr(settings, "MAX_PORTFOLIO_HEAT_PCT", 0.03)),
        str(getattr(settings, "AUTONOMOUS_TRADING_ENABLED", False)),
        str(getattr(settings, "CIRCUIT_BREAKER_MAX_LOSSES", 3)),
    ]
    raw = ":".join(parts)
    _CONFIG_HASH_CACHE = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return _CONFIG_HASH_CACHE

async def _fetch_runtime_state_safe(key: str, default: Any = None) -> Any:
    """Non-blocking runtime state fetch with strict 1.2s timeout to prevent health check timeouts."""
    try:
        from db.runtime_state import get_runtime_state
        return await asyncio.wait_for(
            asyncio.to_thread(get_runtime_state, key, default), timeout=1.2
        )
    except Exception:
        return default

async def _check_db_connectivity_with_retry() -> bool:
    """Non-blocking DB probe with bounded retry so transient analytics/pooler load doesn't flake."""
    for attempt, timeout in enumerate((2.0, 4.0)):
        try:
            ok = await asyncio.wait_for(
                asyncio.to_thread(check_db_connectivity), timeout=timeout
            )
            if ok:
                return True
        except Exception:
            pass
        if attempt == 0:
            await asyncio.sleep(0.15)
    return False


@router.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)

async def favicon():

    """Serve favicon at site root — browsers request /favicon.ico on the API host."""

    path = os.path.join(STATIC_DIR, "favicon.ico")

    if os.path.isfile(path):

        return FileResponse(path, media_type="image/x-icon")

    return Response(status_code=204)

_HEALTH_RESPONSE_CACHE: dict = {}
_HEALTH_RESPONSE_TS: float = 0.0
_HEALTH_RESPONSE_TTL: float = 8.0  # 8 seconds cache to eliminate DB contention and guarantee sub-second health probes

@router.api_route("/api/health", methods=["GET", "HEAD"])
async def health_check(response: Response = None):
    """Health check endpoint — shows loading progress, server status, and DB availability."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"

    global _HEALTH_RESPONSE_CACHE, _HEALTH_RESPONSE_TS
    now_mono = time.monotonic()
    if _HEALTH_RESPONSE_CACHE and (now_mono - _HEALTH_RESPONSE_TS) < _HEALTH_RESPONSE_TTL:
        cached = dict(_HEALTH_RESPONSE_CACHE)
        cached["uptime_seconds"] = round(time.time() - getattr(svc, "_SERVER_START_TIME", time.time()), 1)
        return cached

    async with _get_health_check_lock():
        now_mono = time.monotonic()
        if _HEALTH_RESPONSE_CACHE and (now_mono - _HEALTH_RESPONSE_TS) < _HEALTH_RESPONSE_TTL:
            cached = dict(_HEALTH_RESPONSE_CACHE)
            cached["uptime_seconds"] = round(time.time() - getattr(svc, "_SERVER_START_TIME", time.time()), 1)
            return cached

        res_payload = await _compute_health_payload()
        if res_payload.get("database", {}).get("connected") and res_payload.get("memory_tier") != "CRITICAL":
            _HEALTH_RESPONSE_CACHE = res_payload
            _HEALTH_RESPONSE_TS = time.monotonic()
        else:
            _HEALTH_RESPONSE_CACHE = {}
            _HEALTH_RESPONSE_TS = 0.0
        return res_payload


async def _compute_health_payload() -> Dict[str, Any]:

    try:

        from agents.ai_engine.ensemble import get_model_status

        ai_engine_info = await asyncio.to_thread(get_model_status)

    except Exception as _e:

        ai_engine_info = {
            "mode": "Statistical Heuristic (fallback)",
            "badge_text": "AI Engine: Statistical Heuristic (0/4 models fitted)",
            "badge_short": "🧠 AI: Heuristic (0/4 ML)",
            "fitted_count": 0,
            "total_ml_models": 4,
            "statistical_heuristic": True,
        }

    try:
        db_ok = await _check_db_connectivity_with_retry()
    except Exception:
        db_ok = False
    feed_status = await asyncio.to_thread(svc._get_feed_status)
    api_health = "API_UP" if db_ok else "API_DEGRADED"

    symbols_loaded = len(svc._market_data)
    is_lightweight = os.getenv("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes")
    initial_load_disabled = os.getenv("INITIAL_LOAD_ENABLED", "true").lower() in ("0", "false", "no")
    is_ready_on_demand = svc._loading_status.get("ready", False) or initial_load_disabled
    if symbols_loaded == 0 and (is_lightweight or is_ready_on_demand or feed_status.get("source") in ("WORKER_DB", "INTRADAY_STORE")):
        symbols_loaded = len(svc.TOP_NSE_SYMBOLS) if getattr(svc, "TOP_NSE_SYMBOLS", None) else 20

    uptime_sec = round(time.time() - getattr(svc, "_SERVER_START_TIME", time.time()), 1)

    status_str = "ok" if db_ok and (symbols_loaded > 0 or is_lightweight or is_ready_on_demand) else "degraded" if not db_ok else "starting"

    worker_status = await _fetch_runtime_state_safe("autonomous_worker:latest_status")

    try:
        from api.health_v2 import evaluate_health_v2
        nse_enabled = None
        active_focus = None
        try:
            from agents.execution.market_control import get_market_focus_state
            mf = get_market_focus_state()
            if isinstance(mf, dict):
                nse_enabled = bool(mf.get("nse_enabled", True))
                active_focus = str(mf.get("active_focus") or "")
        except Exception:
            pass
        h2 = evaluate_health_v2(
            db_ok=db_ok,
            feed_status=feed_status,
            worker_status=worker_status,
            nse_enabled=nse_enabled,
            active_focus=active_focus,
        )
    except Exception as exc:
        logger.warning("Health v2 evaluation fallback: %s", exc)
        h2 = {
            "status": status_str,
            "healthy": db_ok,
            "health_tier": {"infra": "UP" if db_ok else "DOWN", "worker": "UNKNOWN", "freshness": "UNKNOWN"},
            "health_reasons": {"infra": "Database connected" if db_ok else "Database down", "worker": "Unknown", "freshness": "Unknown"},
            "overall_reason": "Health v2 fallback",
            "data_age_seconds": feed_status.get("age_seconds"),
            "data_age_human": "Data: 15m Delayed",
            "is_market_open": is_market_open(),
            "market_session_status": "UNKNOWN",
        }

    h2_status = str(h2.get("status", "degraded")).upper()
    if h2_status in ("HEALTHY", "OK"):
        status_str = "ok"
    elif h2_status in ("STARTING",):
        status_str = "starting"
    else:
        status_str = "degraded" 

    signals_count = len(svc._signal_cache)
    if signals_count == 0:
        if getattr(svc, "_persisted_signals_snapshot", None):
            signals_count = len(svc._persisted_signals_snapshot)
        else:
            snap = await _fetch_runtime_state_safe("latest_signals:v1")
            if snap and isinstance(snap, dict):
                signals_count = int(snap.get("count", len(snap.get("signals", []))))
            if signals_count == 0:
                try:
                    import db.intraday_store as ids
                    latest_scan = await asyncio.to_thread(ids.load_latest_scan)
                    if latest_scan:
                        sigs = latest_scan.get("signals") or []
                        signals_count = len(sigs) if sigs else int(latest_scan.get("signal_count") or 0)
                except Exception:
                    pass

    memory_rss_mb = None
    memory_tier = "OK"
    try:
        from utils.memory_profiler import get_process_rss_mb
        memory_rss_mb = get_process_rss_mb(collect_gc=False)
        if memory_rss_mb is not None:
            if memory_rss_mb >= 500.0:
                memory_tier = "CRITICAL"
            elif memory_rss_mb >= 470.0:
                memory_tier = "HIGH"
            elif memory_rss_mb >= 430.0:
                memory_tier = "WARN"
            else:
                memory_tier = "OK"
    except Exception:
        pass

    is_critically_oom = memory_tier == "CRITICAL"
    final_healthy = False if is_critically_oom else h2.get("healthy", db_ok)
    if is_critically_oom and status_str == "ok":
        status_str = "degraded"

    res_payload = {
        "status": status_str,
        "healthy": final_healthy,
        "memory_tier": memory_tier,
        "api_health": api_health,
        "health_tier": h2.get("health_tier", {}),
        "health_reasons": h2.get("health_reasons", {}),
        "overall_reason": h2.get("overall_reason", ""),
        "data_age_seconds": h2.get("data_age_seconds"),
        "data_age_human": h2.get("data_age_human", "Data: 15m Delayed"),
        "last_bar_at": feed_status.get("last_bar_at") or h2.get("last_bar_at"),
        "bar_age_seconds": feed_status.get("bar_age_seconds") or h2.get("bar_age_seconds"),
        "data_age_source": h2.get("data_age_source"),
        "is_market_open": h2.get("is_market_open", False),
        "market_snapshot_health": feed_status.get("market_snapshot_health", "UNAVAILABLE"),
        "worker_health": feed_status.get("worker_health", "NO_RECENT_RUN"),
        "database": {"connected": db_ok},
        "loading": (
            svc.get_loading_status()
            if hasattr(svc, "get_loading_status")
            else {
                **getattr(svc, "_loading_status", {}),
                "loaded": min(symbols_loaded, max(len(getattr(svc, "TOP_NSE_SYMBOLS", [])), symbols_loaded)),
                "total": max(len(getattr(svc, "TOP_NSE_SYMBOLS", [])), symbols_loaded),
            }
        ),
        "feed": feed_status,
        "symbols_loaded": symbols_loaded,
        "signals_cached": signals_count,
        "ai_engine": ai_engine_info,
        "providers": (
            getattr(svc, "_get_providers_telemetry", lambda: {})()
            if hasattr(svc, "_get_providers_telemetry")
            else {}
        ),
        "last_refresh": (
            svc._last_refresh.isoformat()
            if svc._last_refresh != datetime.min
            else feed_status.get("last_update")
        ),
        "uptime_seconds": uptime_sec,
        "memory_rss_mb": memory_rss_mb,
        "build_sha": _get_build_sha(),
        "boot_time": _get_boot_time(),
        "config_hash": _get_config_hash(),
        "sidecar_active": bool(ai_engine_info.get("sidecar_active", False) or ai_engine_info.get("sidecar_models", {})),
        "feed_lag_seconds": feed_status.get("bar_age_seconds") if feed_status.get("bar_age_seconds") is not None else feed_status.get("age_seconds"),
        "server_time": datetime.now(timezone.utc).isoformat(),
    }
    return res_payload

@router.api_route("/api/ready", methods=["GET", "HEAD"])
async def readiness_check(response: Response = None):
    """Readiness probe: verifies DB connectivity and that market data or snapshots are available."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    try:
        db_ok = await _check_db_connectivity_with_retry()
    except Exception:
        db_ok = False
    symbols_count = len(svc._market_data)
    is_lightweight = os.getenv("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes")

    ready = db_ok and (
        symbols_count > 0
        or svc._loading_status.get("ready", False)
        or is_lightweight
    )

    if not ready:
        reasons = []
        if not db_ok:
            reasons.append("Database unavailable")
        if symbols_count == 0 and not is_lightweight:
            reasons.append("Zero market symbols loaded")

        return JSONResponse(
            status_code=503,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
            },
            content={
                "ready": False,
                "status": "degraded" if not db_ok else "warming_up",
                "reasons": reasons,
                "symbols_loaded": symbols_count,
                "db_connected": db_ok,
            },
        )

    return {

        "ready": True,

        "status": "ready",

        "symbols_loaded": symbols_count,
        "db_connected": db_ok,
        "last_refresh": svc._last_refresh.isoformat() if svc._last_refresh != datetime.min else None,
    }


@router.api_route("/api/system/memory", methods=["GET", "HEAD"])
async def get_system_memory_telemetry(response: Response = None):
    """Real-time process RSS memory and Render 512MB RAM guardrail telemetry."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"

    import platform
    from utils.memory_profiler import check_memory_guardrail

    guard = check_memory_guardrail(collect_gc=False)
    rss_mb = float(guard.get("current_rss_mb", 0.0))
    limit_mb = 512.0
    usage_pct = round((rss_mb / limit_mb) * 100.0, 1)

    status = "HEALTHY"
    if rss_mb >= guard.get("max_peak_mb", 430.0):
        status = "CRITICAL"
    elif rss_mb >= guard.get("max_steady_mb", 380.0):
        status = "WARNING"

    return {
        "status": status,
        "rss_mb": rss_mb,
        "unit": "MB",
        "limit_mb": limit_mb,
        "headroom_mb": guard.get("headroom_mb", round(max(0.0, limit_mb - rss_mb), 2)),
        "usage_pct": usage_pct,
        "max_steady_mb": guard.get("max_steady_mb", 380.0),
        "max_peak_mb": guard.get("max_peak_mb", 430.0),
        "is_safe": guard.get("is_safe", True),
        "warning": guard.get("warning", False),
        "platform": platform.system(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/system/data-health")
async def get_system_data_health():
    """
    Consolidated Subsystem Observability Endpoint.
    Returns operational health, snapshot age, data freshness, and diagnostics across 9 core subsystems.
    """
    now_utc = datetime.now(timezone.utc)
    try:
        db_ok = await _check_db_connectivity_with_retry()
    except Exception:
        db_ok = False

    # 1. Feed / Market Snapshot
    feed_status = await asyncio.to_thread(svc._get_feed_status)

    # 2. Intraday Scanner Store
    intraday_status = {"status": "UNAVAILABLE", "age_seconds": None, "last_scan": None}
    try:
        from db import intraday_store
        latest_iscan = await asyncio.to_thread(intraday_store.load_latest_scan)
        if latest_iscan and latest_iscan.get("scan_time"):
            st = latest_iscan["scan_time"]
            freshness = latest_iscan.get("freshness_status")
            intraday_status = {
                "status": "HEALTHY",
                "last_scan": st,
                "age_seconds": latest_iscan.get("scan_age_seconds"),
                "signal_count": latest_iscan.get("signal_count", len(latest_iscan.get("signals") or [])),
                "freshness_status": freshness,
                "data_status": freshness,
            }
    except Exception as exc:
        intraday_status["error"] = str(exc)

    # 3. Swing Scanner Store
    swing_status = {"status": "UNAVAILABLE", "count": 0, "last_update": None}
    try:
        from db.runtime_state import get_runtime_state
        swing_snap = await asyncio.to_thread(get_runtime_state, "latest_swing_scan")
        if swing_snap and isinstance(swing_snap, dict):
            swing_status = {
                "status": "HEALTHY",
                "last_update": swing_snap.get("timestamp"),
                "count": len(swing_snap.get("setups", [])),
                "symbols_scanned": swing_snap.get("symbols_scanned", 0),
            }
        elif svc._swing_cache.get("setups"):
            swing_status = {
                "status": "HEALTHY (IN_MEMORY)",
                "last_update": svc._swing_cache.get("updated_at"),
                "count": len(svc._swing_cache["setups"]),
            }
    except Exception as exc:
        swing_status["error"] = str(exc)

    # 4. Breakout Scanner
    breakout_status = {"status": "UNAVAILABLE", "count": 0, "last_update": None}
    try:
        from db.runtime_state import get_runtime_state
        bo_snap = await asyncio.to_thread(get_runtime_state, "latest_breakouts")
        if bo_snap and isinstance(bo_snap, dict):
            breakout_status = {
                "status": bo_snap.get("status", "HEALTHY"),
                "count": bo_snap.get("total_breakouts", 0),
                "symbols_scanned": bo_snap.get("symbols_scanned", 0),
                "last_update": bo_snap.get("updated_at"),
            }
    except Exception as exc:
        breakout_status["error"] = str(exc)

    # 5. Institutional Flow
    flow_status = {"status": "UNAVAILABLE", "date": None}
    try:
        from agents.market_intelligence import market_data as tradeflow_module
        if not tradeflow_module._tradeflow_cache:
            try:
                from db.runtime_state import get_runtime_state
                persisted_flow = await asyncio.to_thread(
                    get_runtime_state, "tradeflow_snapshot:v1"
                )
                if persisted_flow:
                    tradeflow_module.restore_tradeflow_cache(persisted_flow)
            except Exception as restore_exc:
                flow_status["error"] = str(restore_exc)

        cached_flow = tradeflow_module._tradeflow_cache
        if cached_flow:
            flow_status = {
                "status": "STALE" if cached_flow.get("stale") else "HEALTHY",
                "date": cached_flow.get("display_date") or cached_flow.get("date"),
                "source": cached_flow.get("source"),
                "flows_count": len(cached_flow.get("flows", [])),
                "age_minutes": cached_flow.get("age_minutes"),
            }
    except Exception as exc:
        flow_status["error"] = str(exc)

    # 6. Macro Heatmap
    macro_status = {"status": "UNAVAILABLE", "last_update": None}
    try:
        from db.runtime_state import get_runtime_state
        macro_snap = await asyncio.to_thread(get_runtime_state, "latest_macro_heatmap")
        if macro_snap and isinstance(macro_snap, dict):
            macro_status = {
                "status": "HEALTHY",
                "last_update": macro_snap.get("timestamp"),
                "factors_count": len(macro_snap.get("heatmap", {})),
            }
    except Exception as exc:
        macro_status["error"] = str(exc)

    # 7. Signal Scorecard
    scorecard_status = {"status": "UNAVAILABLE", "total_signals": 0, "win_rate": None}
    try:
        from agents.analytics.trade_journal import get_journal
        sc = await asyncio.to_thread(get_journal().get_scorecard)
        if sc:
            scorecard_status = {
                "status": "HEALTHY" if sc.get("total_signals", 0) > 0 else "WARMING_UP",
                "total_signals": sc.get("total_signals", 0),
                "win_rate": sc.get("overall_win_rate"),
                "wins": sc.get("wins", 0),
                "losses": sc.get("losses", 0),
            }
    except Exception as exc:
        scorecard_status["error"] = str(exc)

    # 8. Autonomous Worker
    worker_status = {"status": "NO_RECENT_RUN", "last_run": None}
    try:
        from db.runtime_state import get_runtime_state
        w_raw = await asyncio.to_thread(get_runtime_state, "autonomous_worker:latest_status")
        if w_raw and isinstance(w_raw, dict):
            worker_status = {
                "status": feed_status.get("worker_health", "WORKER_OK"),
                "last_run": w_raw.get("timestamp"),
                "run_id": w_raw.get("run_id"),
                "trades_executed": w_raw.get("trades_executed", 0),
                "open_positions": w_raw.get("open_positions", 0),
            }
    except Exception as exc:
        worker_status["error"] = str(exc)

    # 9. WebSocket Transport
    ws_status = {
        "active_clients": len(getattr(svc.broadcaster, "_clients", [])),
        "status": "ACTIVE" if len(getattr(svc.broadcaster, "_clients", [])) > 0 else "IDLE_READY",
        "transport": "SNAPSHOT_BROADCASTER",
    }

    overall_system_status = (
        "HEALTHY"
        if db_ok and feed_status.get("market_snapshot_health") in ("CURRENT", "DELAYED", "EOD")
        else "DEGRADED"
    )

    from api.data_honesty import build_unified_feed_health_row

    nse_prov = str(feed_status.get("source") or feed_status.get("feed_source") or "TRADINGVIEW_YF")
    nse_conn = "OK" if feed_status.get("quote_state") in ("LIVE", "DELAYED") else ("EOD" if feed_status.get("quote_state") == "EOD" else "UNKNOWN")
    nse_age = feed_status.get("bar_age_seconds")
    if nse_age is None and feed_status.get("age_seconds") is not None:
        nse_age = feed_status.get("age_seconds")
    nse_delayed = "DELAY" in nse_prov.upper() or "YF" in nse_prov.upper() or "YAHOO" in nse_prov.upper()
    macro_ts = macro_status.get("last_update")
    feed_health = [
        build_unified_feed_health_row(
            market="NSE",
            provider=nse_prov,
            last_update_utc=feed_status.get("last_update") or feed_status.get("timestamp"),
            delay_seconds=nse_age,
            connection_status=nse_conn,
            data_quality="GOOD" if nse_conn == "OK" and not feed_status.get("stale") else ("DEGRADED" if nse_conn == "OK" else "UNKNOWN"),
            is_delayed_proxy=nse_delayed,
        ),
        build_unified_feed_health_row(
            market="CRYPTO",
            provider="BINANCE_PUBLIC_WS_REST",
            last_update_utc=now_utc.isoformat() if ws_status.get("active_clients", 0) > 0 else None,
            delay_seconds=None,
            connection_status="UNKNOWN",
            data_quality="CLIENT_WS_PRIMARY",
            is_delayed_proxy=False,
        ),
        build_unified_feed_health_row(
            market="FOREX",
            provider="YAHOO_CHART_V8_PROXY",
            last_update_utc=None,
            delay_seconds=None,
            connection_status="OK",
            data_quality="DELAYED_PROXY",
            is_delayed_proxy=True,
        ),
        build_unified_feed_health_row(
            market="COMMODITY",
            provider="BINANCE_USDM_OR_YAHOO_PROXY",
            last_update_utc=None,
            delay_seconds=None,
            connection_status="OK",
            data_quality="PROXY_NO_OI",
            is_delayed_proxy=True,
        ),
        build_unified_feed_health_row(
            market="MACRO",
            provider="FREE_RSS_AND_PUBLIC_QUOTES",
            last_update_utc=macro_ts,
            delay_seconds=None,
            connection_status="OK" if macro_status.get("status") == "HEALTHY" else "UNKNOWN",
            data_quality="GOOD" if macro_status.get("status") == "HEALTHY" else "UNAVAILABLE",
            is_delayed_proxy=True,
        ),
        build_unified_feed_health_row(
            market="PAPER_DB",
            provider="POSTGRES_OR_SQLITE",
            last_update_utc=now_utc.isoformat() if db_ok else None,
            delay_seconds=0.0 if db_ok else None,
            connection_status="OK" if db_ok else "OFFLINE",
            data_quality="AUTHORITATIVE" if db_ok else "UNAVAILABLE",
            is_delayed_proxy=False,
        ),
    ]

    return {
        "status": overall_system_status,
        "api_health": "API_UP" if db_ok else "API_DEGRADED",
        "timestamp": now_utc.isoformat(),
        "feed_health": feed_health,
        "subsystems": {
            "nse_snapshot": feed_status,
            "intraday_scanner": intraday_status,
            "swing_scanner": swing_status,
            "breakout_scanner": breakout_status,
            "institutional_flow": flow_status,
            "macro": macro_status,
            "signal_scorecard": scorecard_status,
            "autonomous_worker": worker_status,
            "websocket": ws_status,
        },
    }

@router.get("/api/health/live")
async def liveness_check(response: Response = None):
    """Ultra-lightweight liveness probe (sub-1ms)."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    start_t = getattr(svc, "_SERVER_START_TIME", time.time())
    return {
        "status": "alive",
        "uptime_seconds": round(time.time() - start_t, 2),
        "build_sha": _get_build_sha(),
        "boot_time": _get_boot_time(),
        "config_hash": _get_config_hash(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

@router.get("/api/health/ready")
async def health_ready_check(response: Response = None):
    """Readiness probe alias for standard k8s/cloud health checks."""
    return await readiness_check(response=response)

@router.get("/api/health/providers")

async def health_providers_check():

    """Telemetry for upstream data providers."""

    telemetry = svc._get_providers_telemetry() if hasattr(svc, "_get_providers_telemetry") else {}

    return {

        "providers": telemetry,

        "timestamp": datetime.now(timezone.utc).isoformat(),

    }



@router.get("/api/warmup")
async def warmup_check():
    """
    Dedicated warm-up endpoint for edge workers / cron jobs.
    Returns WARMING_UP if market cache is empty and container is booting.
    Returns READY if market cache or lightweight DB snapshot is hydrated.
    In LIGHTWEIGHT_API_MODE skips heavy web-tier _refresh_market_data() scraping.
    """
    symbols_loaded = len(getattr(svc, "_market_data", {}))
    persisted_count = len(getattr(svc, "_persisted_signals_snapshot", None) or [])
    is_lightweight = str(os.getenv("LIGHTWEIGHT_API_MODE", "false")).strip().lower() in ("1", "true", "yes", "on")
    is_ready = (
        bool(getattr(svc, "_loading_status", {}).get("ready", False))
        or symbols_loaded >= 5
        or (is_lightweight and persisted_count > 0)
    )

    if not is_ready:
        if is_lightweight:
            if hasattr(svc, "_hydrate_signals_cache_from_db"):
                asyncio.create_task(svc._hydrate_signals_cache_from_db())
        elif hasattr(svc, "_get_refresh_lock"):
            lock = svc._get_refresh_lock()
            if lock and not lock.locked():
                asyncio.create_task(svc._refresh_market_data())

    status_str = "READY" if is_ready else "WARMING_UP"
    return {
        "status": status_str,
        "is_ready": is_ready,
        "symbols_loaded": symbols_loaded,
        "phase": getattr(svc, "_loading_status", {}).get("phase", "warming_up"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


from pydantic import BaseModel, Field

class ProbeTelemetryPayload(BaseModel):
    box: str = Field(default="edge", description="Source identifier: edge, box_a, box_b")
    status: str = Field(default="HEALTHY", description="Status code: HEALTHY, DEGRADED, CRITICAL, ALIVE")
    latency_ms: Optional[float] = Field(default=None, description="Round-trip latency in ms")
    sidecar_active: Optional[bool] = Field(default=None, description="Optional ML sidecar active state")
    details: Optional[Dict[str, Any]] = Field(default=None, description="Optional diagnostic details")


@router.post("/api/telemetry/probe")
async def record_edge_telemetry_probe(
    payload: ProbeTelemetryPayload,
    x_cron_secret: Optional[str] = Header(default=None, alias="X-Cron-Secret"),
):
    """
    Ingest a health/latency probe from Cloudflare Worker cron or monitoring agent.
    Enforces X-Cron-Secret via constant-time comparison when CRON_SECRET is configured
    (and fails closed in production/Render if CRON_SECRET is missing).
    Non-blocking: records into database asynchronously.
    """
    configured_secret = (os.getenv("CRON_SECRET") or "").strip()
    is_prod = bool(
        getattr(settings, "IS_PRODUCTION", False)
        or os.getenv("RENDER")
        or os.getenv("ENVIRONMENT", "").strip().lower() in ("production", "prod")
    )
    if configured_secret:
        if not x_cron_secret or not hmac.compare_digest(x_cron_secret, configured_secret):
            raise HTTPException(status_code=403, detail="Invalid cron authorization secret")
    elif is_prod:
        raise HTTPException(
            status_code=503,
            detail="CRON_SECRET not configured — telemetry probe disabled (fail-closed)",
        )

    from db.health_store import record_health_probe
    from utils.memory_profiler import get_process_rss_mb

    uptime_sec = round(time.time() - getattr(svc, "_SERVER_START_TIME", time.time()), 1)
    rss_mb = get_process_rss_mb(collect_gc=False)
    feed_status = await asyncio.to_thread(svc._get_feed_status)
    feed_lag = feed_status.get("bar_age_seconds") if feed_status.get("bar_age_seconds") is not None else feed_status.get("age_seconds")

    if payload.sidecar_active is not None:
        sidecar_active = bool(payload.sidecar_active)
    elif isinstance(payload.details, dict) and "sidecar_active" in payload.details:
        sidecar_active = bool(payload.details["sidecar_active"])
    else:
        try:
            from agents.ai_engine.ensemble import get_model_status
            ai_info = await asyncio.to_thread(get_model_status)
            sidecar_active = bool(
                ai_info.get("sidecar_active", False) or ai_info.get("sidecar_models", {})
            )
        except Exception:
            sidecar_active = False

    asyncio.create_task(
        asyncio.to_thread(
            record_health_probe,
            box=payload.box,
            status=payload.status,
            latency_ms=payload.latency_ms,
            memory_rss_mb=rss_mb,
            uptime_seconds=uptime_sec,
            feed_lag_seconds=feed_lag,
            sidecar_active=sidecar_active,
            build_sha=_get_build_sha(),
            config_hash=_get_config_hash(),
            details=payload.details,
        )
    )

    return {
        "recorded": True,
        "sidecar_active": sidecar_active,
        "build_sha": _get_build_sha(),
        "config_hash": _get_config_hash(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/telemetry/probes")
async def get_telemetry_probes_history(
    box: Optional[str] = None,
    limit: int = 50,
    hours: int = 24,
):
    """
    Query recent automated health probe history and 24-hour aggregate summary.
    Eliminates manual terminal curling by providing instant observability data.
    """
    from db.health_store import get_recent_probes, get_health_summary

    clamped_limit = min(max(1, limit), 200)
    clamped_hours = min(max(1, hours), 168)

    summary = await asyncio.to_thread(get_health_summary, hours=clamped_hours)
    recent = await asyncio.to_thread(get_recent_probes, box=box, limit=clamped_limit, hours=clamped_hours)

    return {
        "summary": summary,
        "probes": recent,
        "server_time": datetime.now(timezone.utc).isoformat(),
    }

