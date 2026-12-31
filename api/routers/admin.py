"""
TradeAI PRO — Admin, Operations & Autonomous Control Domain Router.
===================================================================
Routes:
  - GET  /api/market-control/status
  - POST /api/market-control/toggle
  - GET  /api/telegram/status
  - POST /api/telegram/test
  - GET  /api/autonomous/status
  - GET  /api/autonomous/feed
  - POST /api/autonomous/run-cycle
  - POST /api/autonomous/toggle
  - POST /api/autonomous/review-now
  - GET  /api/models/status
  - POST /api/models/sync
  - GET  /api/learning/stats
  - GET  /api/learning/outcomes
  - GET  /api/ensemble/validate
  - GET  /api/ensemble/status
  - POST /api/retrain
  - GET  /api/retrain/status
  - POST /api/refresh
  - GET  /api/admin/runtime-controls
  - POST /api/admin/runtime-controls
  - POST /api/admin/runtime-controls/reset
  - POST /api/admin/kill-switch
  - GET  /admin, /admin/, /admin.html
"""

from __future__ import annotations

import os
import sys
import time
import json
import logging
import asyncio
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from pydantic import BaseModel
from fastapi import APIRouter, Query, HTTPException, Depends, Response, Header, BackgroundTasks
from fastapi.responses import JSONResponse, FileResponse
from starlette.requests import Request as FastApiRequest

from config import settings
import api.service as svc
from api.security import require_admin

logger = logging.getLogger(__name__)
log = logger

router = APIRouter(tags=["Admin & Control"])

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATIC_DIR = os.path.join(ROOT_DIR, "dashboard")
_DASH_HTML_HEADERS = {
    "Cache-Control": "no-store, must-revalidate",
    "Pragma": "no-cache",
}

# ── Telegram helper wrappers ─────────────────────────────────────────────────
try:
    from agents.notifications.telegram_alerts import (
        is_configured as tg_is_configured,
        send_signal_alert,
    )
except ImportError:
    def send_signal_alert(*args, **kwargs):
        return False

    def tg_is_configured():
        return False


# ── Market Control Section 6A ────────────────────────────────────────────────
class MarketControlToggleRequest(BaseModel):
    enabled: bool
    password: Optional[str] = None
    reason: Optional[str] = None


@router.get("/api/market-control/status")
async def get_market_control_status_route():
    """Return Section 6A Market Control status and NSE Focus Mode telemetry."""
    from agents.execution.market_control import get_market_control_status
    return await asyncio.to_thread(get_market_control_status)


@router.post("/api/market-control/toggle")
async def toggle_market_control_route(
    req: MarketControlToggleRequest,
    request: FastApiRequest,
    x_admin_key: Optional[str] = Header(default=None, alias="X-Admin-Key"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """
    Operator control for Crypto / Forex processing under Section 6A policy.
    - Turning ON requires server-side password verification.
    - Turning OFF verifies operator authorization and open position safeguards.
    """
    from agents.execution.market_control import set_market_control_state, verify_operator_password
    client_ip = request.client.host if request.client else "unknown"

    header_key = x_admin_key or x_api_key
    if not header_key and authorization and authorization.strip().lower().startswith("bearer "):
        header_key = authorization.strip()[7:].strip()

    candidate_key = (req.password or "").strip() or (header_key or "").strip()

    if not req.enabled:
        is_auth = False
        if header_key:
            try:
                require_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
                is_auth = True
            except HTTPException:
                pass
        if not is_auth and candidate_key:
            ok, _ = verify_operator_password(candidate_key, client_id=client_ip)
            if ok:
                is_auth = True

        if not is_auth:
            code = "AUTH_REQUIRED" if not candidate_key else "INVALID_KEY"
            msg = "Operator authorization required to disable Crypto / Forex processing."
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "code": code,
                    "error": msg,
                    "detail": msg,
                    "message": msg,
                    "state": None,
                }
            )

    success, message, state = await asyncio.to_thread(
        set_market_control_state,
        enabled=req.enabled,
        password=candidate_key,
        client_id=client_ip,
        operator="operator",
        reason=req.reason or "",
    )
    invalidate_autonomous_status_cache()
    if success:
        status_code = 200
        err_code = None
    elif "lockout" in message.lower():
        status_code = 429
        err_code = "LOCKED_OUT"
    elif "blocked" in message.lower():
        status_code = 409
        err_code = "OPEN_POSITIONS_BLOCK"
    elif any(w in message for w in ["Invalid", "Password", "unconfigured"]):
        status_code = 403
        err_code = "INVALID_KEY"
    else:
        status_code = 400
        err_code = "VALIDATION_ERROR"
    content = {
        "success": success,
        "message": message,
        "state": state,
    }
    if not success:
        content["code"] = err_code
        content["error"] = message
        content["detail"] = message
    return JSONResponse(status_code=status_code, content=content)


# ── Market Focus & Asset Class Selector ──────────────────────────────────────
class MarketFocusUpdateRequest(BaseModel):
    active_focus: str  # "nse" | "crypto" | "forex" | "all"
    nse_enabled: Optional[bool] = True
    crypto_enabled: Optional[bool] = True
    forex_enabled: Optional[bool] = True
    commodity_enabled: Optional[bool] = None
    password: Optional[str] = None
    reason: Optional[str] = None


@router.get("/api/market-control/focus")
async def get_market_focus_route():
    """Return persistent market focus configuration and active dashboard filter."""
    from agents.execution.market_control import get_market_focus_state
    return await asyncio.to_thread(get_market_focus_state)


@router.post("/api/market-control/focus")
async def update_market_focus_route(
    req: MarketFocusUpdateRequest,
    request: FastApiRequest,
    x_admin_key: Optional[str] = Header(default=None, alias="X-Admin-Key"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """
    Operator update for Market Focus & Asset Class enablement (NSE, Crypto, Forex, All).
    Requires Admin authorization via Header key, Bearer token, or request password.
    """
    from agents.execution.market_control import set_market_focus_state, verify_operator_password
    client_ip = request.client.host if request.client else "unknown"

    header_key = x_admin_key or x_api_key
    if not header_key and authorization and authorization.strip().lower().startswith("bearer "):
        header_key = authorization.strip()[7:].strip()

    candidate_key = (req.password or "").strip() or (header_key or "").strip()

    is_auth = False
    if header_key:
        try:
            require_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
            is_auth = True
        except HTTPException:
            pass
    if not is_auth and candidate_key:
        ok, _ = verify_operator_password(candidate_key, client_id=client_ip)
        if ok:
            is_auth = True

    if not is_auth:
        code = "AUTH_REQUIRED" if not candidate_key else "INVALID_KEY"
        msg = "Operator authorization required to update market focus configuration."
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "code": code,
                "error": msg,
                "detail": msg,
                "message": msg,
                "state": None,
            }
        )

    from agents.execution.market_control import get_market_focus_state, is_market_enabled, set_market_focus_state

    prev_state = await asyncio.to_thread(get_market_focus_state)
    success, message, state = await asyncio.to_thread(
        set_market_focus_state,
        active_focus=req.active_focus,
        nse_enabled=bool(req.nse_enabled),
        crypto_enabled=bool(req.crypto_enabled),
        forex_enabled=bool(req.forex_enabled),
        commodity_enabled=req.commodity_enabled,
        operator="operator",
        reason=req.reason or f"Operator set market focus to {req.active_focus.upper()}",
    )

    cache_eviction = None
    if success:
        newly_disabled = [
            m for m in ("NSE", "CRYPTO", "FOREX", "COMMODITY")
            if is_market_enabled(m, prev_state) and not is_market_enabled(m, state)
        ]
        if newly_disabled:
            from agents.execution.market_lifecycle import evict_market_caches
            cache_eviction = await asyncio.to_thread(evict_market_caches, newly_disabled)

    invalidate_autonomous_status_cache()
    status_code = 200 if success else 400
    content = {
        "success": success,
        "message": message,
        "state": state,
        "cache_eviction": cache_eviction,
    }
    if not success:
        content["code"] = "VALIDATION_ERROR"
        content["error"] = message
        content["detail"] = message
    return JSONResponse(status_code=status_code, content=content)


# ── Telegram Alert Endpoints ──────────────────────────────────────────────────
@router.get("/api/telegram/status")
async def telegram_status():
    """Check if Telegram bot is configured and ready."""
    configured = tg_is_configured()
    return {
        "configured": configured,
        "enabled": os.getenv("TELEGRAM_ALERTS_ENABLED", "false").lower() == "true",
        "token_set": bool(os.getenv("TELEGRAM_BOT_TOKEN")),
        "chat_id_set": bool(os.getenv("TELEGRAM_CHAT_ID")),
        "setup_guide": "Add TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID + TELEGRAM_ALERTS_ENABLED=true to your .env file",
    }


@router.post("/api/telegram/test", dependencies=[Depends(require_admin)])
async def telegram_test_alert():
    """Send a test alert to verify Telegram bot is working."""
    if not tg_is_configured():
        return {
            "success": False,
            "message": "Telegram not configured. Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env",
        }
    sent = await asyncio.to_thread(
        send_signal_alert,
        "TEST/USDT",
        "BUY",
        0.001234,
        0.75,
        rsi=28.5,
        change_24h=12.3,
        volume_spike=3.2,
        news_sentiment="bullish",
        reason="Test alert from TradeAI PRO dashboard",
    )
    return {
        "success": sent,
        "message": "Test alert sent! Check your Telegram." if sent else "Send failed — check bot token and chat ID",
    }


@router.get("/api/telegram/commands/status")
async def telegram_commands_status():
    """Return non-secret status for 2-way Telegram commands and lifecycle auto-push."""
    from agents.notifications import telegram_alerts as _tg
    from agents.notifications.telegram_commands import SUPPORTED_COMMANDS

    return {
        "configured": _tg.is_configured(),
        "enabled": _tg._ENABLED,
        "lifecycle_auto_push": _tg.is_lifecycle_auto_push_enabled(),
        "webhook_secret_set": bool(os.getenv("TELEGRAM_WEBHOOK_SECRET")),
        "commands": list(SUPPORTED_COMMANDS),
        "setup_hint": "Call POST /api/telegram/webhook/setup (with X-Admin-Key) to activate 2-way commands on Render.",
    }


@router.post("/api/telegram/webhook")
async def telegram_webhook(request: FastApiRequest):
    """Receive Telegram Bot API updates (message & channel_post) for 2-way commands."""
    import hmac
    from agents.notifications.telegram_commands import process_telegram_update

    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if secret:
        provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(provided, secret):
            return JSONResponse(status_code=403, content={"ok": False, "error": "invalid_webhook_secret"})

    try:
        update = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid_json"})

    return await asyncio.to_thread(process_telegram_update, update)


@router.post("/api/telegram/webhook/setup", dependencies=[Depends(require_admin)])
async def telegram_webhook_setup(request: FastApiRequest):
    """Register the Render HTTPS webhook and bot command menu with Telegram Bot API."""
    import requests as _req

    tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not tok:
        return JSONResponse(status_code=400, content={"ok": False, "error": "TELEGRAM_BOT_TOKEN not set"})

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    base_url = str(
        body.get("url")
        or os.getenv("TELEGRAM_WEBHOOK_URL")
        or (os.getenv("RENDER_EXTERNAL_URL", "https://trading-api-n1wt.onrender.com").rstrip("/") + "/api/telegram/webhook")
    ).strip()
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

    def _register():
        wh_payload: dict = {
            "url": base_url,
            "allowed_updates": ["message", "channel_post"],
            "drop_pending_updates": False,
        }
        if secret:
            wh_payload["secret_token"] = secret
        r_wh = _req.post(f"https://api.telegram.org/bot{tok}/setWebhook", json=wh_payload, timeout=10).json()
        cmds = [
            {"command": "price", "description": "Check live crypto or delayed NSE/FX price"},
            {"command": "pnl", "description": "Paper lifecycle Gross R / Net R* summary"},
            {"command": "alerts", "description": "Active PENDING / ACTIVE / TP1_HIT setups"},
            {"command": "status", "description": "Market focus & AI learning status"},
            {"command": "help", "description": "List available commands"},
        ]
        r_cmd = _req.post(f"https://api.telegram.org/bot{tok}/setMyCommands", json={"commands": cmds}, timeout=10).json()
        return {"webhook": r_wh, "commands": r_cmd, "registered_url": base_url}

    res = await asyncio.to_thread(_register)
    return {"ok": bool((res.get("webhook") or {}).get("ok")), **res}


# ── Autonomous status snapshot cache & single-flight lock ─────────────────────
_AUTONOMOUS_STATUS_CACHE: Optional[Dict[str, Any]] = None
_AUTONOMOUS_STATUS_CACHE_TS: float = 0.0
_AUTONOMOUS_STATUS_LOCK: Optional[asyncio.Lock] = None
_AUTONOMOUS_STATUS_TTL_SEC: float = 10.0
_ADMIN_SNAPSHOT_CACHE: Optional[Dict[str, Any]] = None
_ADMIN_SNAPSHOT_CACHE_TS: float = 0.0
_ADMIN_SNAPSHOT_TTL_SEC: float = 5.0
_last_manual_cycle_dispatch_time: float = 0.0


def _get_autonomous_status_lock() -> asyncio.Lock:
    global _AUTONOMOUS_STATUS_LOCK
    if _AUTONOMOUS_STATUS_LOCK is None:
        _AUTONOMOUS_STATUS_LOCK = asyncio.Lock()
    return _AUTONOMOUS_STATUS_LOCK


def invalidate_autonomous_status_cache() -> None:
    global _AUTONOMOUS_STATUS_CACHE, _AUTONOMOUS_STATUS_CACHE_TS
    global _ADMIN_SNAPSHOT_CACHE, _ADMIN_SNAPSHOT_CACHE_TS
    _AUTONOMOUS_STATUS_CACHE = None
    _AUTONOMOUS_STATUS_CACHE_TS = 0.0
    _ADMIN_SNAPSHOT_CACHE = None
    _ADMIN_SNAPSHOT_CACHE_TS = 0.0


def _fetch_autonomous_status_sync():
    """Fetch status and lock info in a thread to keep DB I/O off the event loop."""
    from agents.execution.autonomous_daemon import get_autonomous_daemon
    from agents.execution.distributed_lock import DistributedLockManager
    from agents.execution.session_guard import is_nse_market_open, get_current_ist_time

    daemon = get_autonomous_daemon()
    engine = svc._get_engine()
    daemon_status = daemon.get_status(engine)

    worker_status = {}
    lock_info = None

    try:
        from db.connection import SessionLocal
        from db.runtime_state import get_runtime_states

        session = SessionLocal()
        try:
            states = get_runtime_states(
                ["eod_review:last_run:v1", "autonomous_worker:latest_status"],
                session=session,
            )

            review_marker = states.get("eod_review:last_run:v1", {})
            if not daemon_status.get("last_eod_review") and isinstance(review_marker, dict):
                daemon_status["last_eod_review"] = review_marker.get("last_review_date")

            worker_status = states.get("autonomous_worker:latest_status", {}) or {}

            lock_mgr = DistributedLockManager()
            lock_info = lock_mgr.get_lock_info("autonomous_paper_worker", session=session)
        finally:
            session.close()
    except Exception as exc:
        log.warning("[Autonomous] Database error in _fetch_autonomous_status_sync: %s", exc)

    now_ist = get_current_ist_time()
    is_nse_open, nse_reason = is_nse_market_open(now_ist)

    watchdog_status = "HEALTHY"
    watchdog_message = "Autonomous worker operating normally."
    age_minutes = None

    if lock_info and lock_info.get("is_active"):
        watchdog_status = "RUNNING"
        watchdog_message = f"Worker cycle currently executing (run_id: {lock_info.get('run_id')})."
    elif worker_status and worker_status.get("timestamp"):
        try:
            ts_str = worker_status["timestamp"]
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            age_sec = (datetime.now(timezone.utc) - ts).total_seconds()
            age_minutes = round(age_sec / 60.0, 1)

            if is_nse_open and age_minutes > 35.0:
                watchdog_status = "WORKER_STALE"
                watchdog_message = f"Last cycle completed {age_minutes:.1f}m ago during active market hours (>35m threshold)."
            elif not is_nse_open:
                watchdog_status = "MARKET_CLOSED"
                watchdog_message = f"NSE cash market is closed ({nse_reason}). Worker in off-hours standby."
            else:
                watchdog_status = "HEALTHY"
                watchdog_message = f"Worker healthy. Last cycle completed {age_minutes:.1f}m ago."
        except Exception:
            pass
    elif not is_nse_open:
        watchdog_status = "MARKET_CLOSED"
        watchdog_message = f"NSE cash market is closed ({nse_reason}). Worker in off-hours standby."
    else:
        watchdog_status = "IDLE"
        watchdog_message = "No worker cycle runs recorded yet today."

    return {
        "daemon_status": daemon_status,
        "worker_status": worker_status,
        "lock_info": lock_info,
        "watchdog": {
            "status": watchdog_status,
            "message": watchdog_message,
            "age_minutes": age_minutes,
            "is_nse_market_open": is_nse_open,
            "nse_reason": nse_reason,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        },
    }


@router.get("/api/autonomous/status")
async def get_autonomous_status(response: Response):
    """
    Return operational status, watchdog health, and worker lock state.
    Protected by 10s server-side snapshot cache and bounded query execution.
    Sets private no-store headers to prevent edge caching of private operational state.
    """
    global _AUTONOMOUS_STATUS_CACHE, _AUTONOMOUS_STATUS_CACHE_TS
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    now_t = time.time()
    if _AUTONOMOUS_STATUS_CACHE is not None and (now_t - _AUTONOMOUS_STATUS_CACHE_TS) < _AUTONOMOUS_STATUS_TTL_SEC:
        cached_copy = dict(_AUTONOMOUS_STATUS_CACHE)
        cached_copy["cache_hit"] = True
        return cached_copy

    async with _get_autonomous_status_lock():
        now_t = time.time()
        if _AUTONOMOUS_STATUS_CACHE is not None and (now_t - _AUTONOMOUS_STATUS_CACHE_TS) < _AUTONOMOUS_STATUS_TTL_SEC:
            cached_copy = dict(_AUTONOMOUS_STATUS_CACHE)
            cached_copy["cache_hit"] = True
            return cached_copy

        t0 = time.perf_counter()
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(_fetch_autonomous_status_sync),
                timeout=8.0,
            )
        except Exception as fetch_err:
            log.warning("[Autonomous] Status fetch timeout/failure: %s", fetch_err)
            if _AUTONOMOUS_STATUS_CACHE is not None:
                cached_copy = dict(_AUTONOMOUS_STATUS_CACHE)
                cached_copy["cache_hit"] = True
                cached_copy["degraded"] = True
                return cached_copy
            # Fallback in-memory status when database or background worker telemetry times out
            from agents.execution.autonomous_daemon import get_autonomous_daemon
            from agents.execution.session_guard import is_nse_market_open, get_current_ist_time
            daemon = get_autonomous_daemon()
            engine = svc._get_engine()
            now_ist = get_current_ist_time()
            is_nse_open, nse_reason = is_nse_market_open(now_ist)
            try:
                fallback_daemon_status = daemon.get_status(engine, refresh_feed=False)
            except TypeError:
                fallback_daemon_status = daemon.get_status(engine)
            raw = {
                "daemon_status": fallback_daemon_status,
                "worker_status": {},
                "lock_info": None,
                "watchdog": {
                    "status": "MARKET_CLOSED" if not is_nse_open else "HEALTHY",
                    "message": f"NSE cash market closed ({nse_reason}). Worker in standby." if not is_nse_open else "Worker nominal (fallback)",
                    "age_minutes": None,
                    "is_nse_market_open": is_nse_open,
                    "nse_reason": nse_reason,
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                },
            }
        measured_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        payload = {
            "ok": True,
            "status": raw["daemon_status"],
            "worker": raw["worker_status"],
            "lock": raw["lock_info"],
            "watchdog": raw["watchdog"],
            "measured_query_ms": measured_ms,
            "source_timestamp": datetime.now(timezone.utc).isoformat(),
            "cache_hit": False,
        }
        _AUTONOMOUS_STATUS_CACHE = payload
        _AUTONOMOUS_STATUS_CACHE_TS = time.time()
        return payload


def _fetch_feed_db_sync(limit: int):
    items = []
    try:
        from db.connection import SessionLocal
        from db.models import AutonomousDecisionRecord
        with SessionLocal() as s:
            records = s.query(AutonomousDecisionRecord).order_by(AutonomousDecisionRecord.id.desc()).limit(limit).all()
            for r in records:
                ts_str = None
                if r.timestamp:
                    ts = r.timestamp
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    ts_str = ts.isoformat()
                meta_dict = {}
                if getattr(r, "meta_json", None):
                    try:
                        parsed_meta = json.loads(r.meta_json)
                        if isinstance(parsed_meta, dict):
                            meta_dict = parsed_meta
                    except Exception:
                        meta_dict = {}
                items.append({
                    "id": r.signal_id or f"rec-{r.id}",
                    "run_id": r.run_id,
                    "timestamp": ts_str,
                    "action": r.action,
                    "symbol": r.symbol,
                    "direction": r.direction or "HOLD",
                    "price": r.entry_price or 0.0,
                    "qs_score": r.quality_score or 0.0,
                    "ai_confidence": r.confluence_score or 0.0,
                    "risk_reward": r.risk_reward or 0.0,
                    "market_regime": r.market_regime or "UNKNOWN",
                    "source_freshness": r.source_freshness or "UNKNOWN",
                    "trade_id": r.paper_trade_id,
                    "reason": r.reason or "",
                    "asset_class": "CRYPTO" if "/" in (r.symbol or "") else "EQUITY",
                    "meta": meta_dict,
                })
    except Exception:
        pass
    return items


@router.get("/api/autonomous/feed")
async def get_autonomous_feed(response: Response, limit: int = 25):
    """Return live stream of autonomous trading decisions and management actions."""
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    from agents.execution.autonomous_daemon import (
        _merge_decision_entries,
        get_autonomous_daemon,
    )
    from db.runtime_state import get_runtime_state

    daemon = get_autonomous_daemon()
    effective_limit = max(1, min(int(limit or 25), 100))
    fetch_limit = max(effective_limit, 100)

    async def _safe_runtime_feed() -> list[dict[str, Any]]:
        try:
            raw = await asyncio.to_thread(get_runtime_state, "autonomous_feed:v1", [])
            return raw if isinstance(raw, list) else []
        except Exception as exc:
            log.debug("[AutonomousFeed] runtime_state read failed: %s", exc)
            return []

    async def _safe_db_feed() -> list[dict[str, Any]]:
        try:
            raw = await asyncio.to_thread(_fetch_feed_db_sync, fetch_limit)
            return raw if isinstance(raw, list) else []
        except Exception as exc:
            log.debug("[AutonomousFeed] AutonomousDecisionRecord read failed: %s", exc)
            return []

    runtime_feed, db_feed = await asyncio.gather(_safe_runtime_feed(), _safe_db_feed())

    merge_cap = max(100, len(runtime_feed) + len(db_feed))
    feed = _merge_decision_entries(runtime_feed, db_feed, max_entries=merge_cap)

    if not feed and daemon.decision_log:
        feed = [dict(x) for x in daemon.decision_log if isinstance(x, dict)]

    if not feed:
        now_iso = datetime.now(timezone.utc).isoformat()
        feed = [{
            "id": f"standby-{int(datetime.now(timezone.utc).timestamp())}",
            "timestamp": now_iso,
            "action": "SYSTEM_STANDBY",
            "symbol": "SYSTEM",
            "direction": "NEUTRAL",
            "price": 0.0,
            "qs_score": 0.0,
            "ai_confidence": 0.0,
            "reason": "Autonomous worker initialized and standing by for scheduled market cycle.",
            "asset_class": "SYSTEM",
        }]

    for item in feed:
        raw_ts = item.get("timestamp")
        if raw_ts and isinstance(raw_ts, str) and not raw_ts.endswith("Z") and "+" not in raw_ts:
            item["timestamp"] = raw_ts + "Z"

    cleaned_feed = []
    last_action = None
    for item in feed:
        act = (item.get("action") or "").upper()
        is_standby = act in ("MARKET_CLOSED", "SYSTEM_STANDBY")
        if is_standby and last_action in ("MARKET_CLOSED", "SYSTEM_STANDBY"):
            continue
        cleaned_feed.append(item)
        last_action = act

    final_feed = cleaned_feed[:effective_limit]
    return {"ok": True, "feed": final_feed, "count": len(final_feed)}


@router.post("/api/autonomous/run-cycle", dependencies=[Depends(require_admin)])
async def trigger_autonomous_cycle(payload: dict | None = None):
    """
    Trigger a single autonomous worker cycle immediately.
    Dispatches to GitHub Actions if GITHUB_TOKEN is available,
    otherwise executes single cycle in a background task.
    Enforces a 60-second cooldown rate limit.
    """
    global _last_manual_cycle_dispatch_time
    now = time.time()
    cooldown = 60.0
    elapsed = now - _last_manual_cycle_dispatch_time

    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        return {
            "ok": False,
            "error": "RATE_LIMITED",
            "message": f"Autonomous cycle was triggered recently. Please wait {remaining}s before triggering again.",
            "retry_after_sec": remaining,
        }

    payload = payload or {}
    universe = payload.get("universe", "tier1")
    force_scan = bool(payload.get("force_scan", False))
    dry_run = bool(payload.get("dry_run", False))

    gh_token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    gh_repo = os.getenv("GITHUB_REPOSITORY", "Himanshugupta2024/TradeAI-PRO")

    dispatched_via = "local_async"
    dispatch_msg = "Dispatched single autonomous cycle in local background task."

    if gh_token and gh_repo:
        try:
            import httpx
            url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/autonomous_cycle.yml/dispatches"
            headers = {
                "Authorization": f"Bearer {gh_token}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "TradeAI-PRO-API",
            }
            body = {
                "ref": "main",
                "inputs": {
                    "universe": universe,
                    "force_scan": str(force_scan).lower(),
                    "dry_run": str(dry_run).lower(),
                },
            }
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, headers=headers, json=body)
                if res.status_code in (204, 201):
                    dispatched_via = "github_actions"
                    dispatch_msg = f"Triggered GitHub Actions autonomous cycle workflow on {gh_repo}."
                    _last_manual_cycle_dispatch_time = now
                    invalidate_autonomous_status_cache()
                    return {
                        "ok": True,
                        "method": dispatched_via,
                        "message": dispatch_msg,
                        "universe": universe,
                        "dispatched_at": datetime.now(timezone.utc).isoformat(),
                    }
        except Exception as gh_err:
            log.warning("[Autonomous] GitHub workflow dispatch error: %s. Falling back to local.", gh_err)

    from api.cycle_scheduler import local_cycle_allowed

    allow_local_override = (
        bool(payload.get("allow_local", False))
        or bool(payload.get("force_scan", False))
        or bool(payload.get("force", False))
        or str(os.getenv("ALLOW_LOCAL_AUTONOMOUS_CYCLE", "false")).strip().lower() in ("1", "true", "yes", "on")
    )
    _allowed, _refusal = local_cycle_allowed()
    if not _allowed and not allow_local_override:
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": "CYCLE_DISPATCH_UNAVAILABLE",
                "message": _refusal,
                "dispatch": "disabled",
            },
        )

    _last_manual_cycle_dispatch_time = now
    from scripts.autonomous_cycle import run_single_autonomous_cycle

    async def _run_bg():
        try:
            await run_single_autonomous_cycle(
                universe_arg=universe,
                force_scan=force_scan,
                dry_run=dry_run,
                max_symbols=15,
            )
        except Exception as bg_err:
            log.error("[Autonomous] Background cycle execution failed: %s", bg_err)

    asyncio.create_task(_run_bg())

    return {
        "ok": True,
        "method": "local_async",
        "message": dispatch_msg,
        "universe": universe,
        "dispatched_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/api/autonomous/toggle", dependencies=[Depends(require_admin)])
async def toggle_autonomous(payload: dict | None = None):
    """Enable or disable autonomous trading mode."""
    invalidate_autonomous_status_cache()
    from agents.execution.autonomous_daemon import get_autonomous_daemon
    daemon = get_autonomous_daemon()
    payload = payload or {}
    if "enabled" in payload:
        daemon.enabled = bool(payload["enabled"])
    else:
        daemon.enabled = not daemon.enabled
    try:
        from db.runtime_state import set_runtime_state
        await asyncio.to_thread(set_runtime_state, "autonomous_trading_enabled", daemon.enabled)
    except Exception as state_err:
        log.warning("[Autonomous] Could not persist enabled state to DB: %s", state_err)
    engine = await asyncio.to_thread(svc._get_engine)
    daemon_status = await asyncio.to_thread(daemon.get_status, engine)
    return {"ok": True, "enabled": daemon.enabled, "status": daemon_status}


@router.post("/api/autonomous/review-now", dependencies=[Depends(require_admin)])
async def trigger_eod_review_now():
    """Manually trigger immediate daily EOD self-learning review."""
    invalidate_autonomous_status_cache()
    from agents.analytics.feedback_loop import FeedbackAnalyser
    from agents.execution.autonomous_daemon import get_autonomous_daemon
    analyser = FeedbackAnalyser()
    review = await asyncio.to_thread(analyser.run_daily_eod_review)
    daemon = get_autonomous_daemon()
    _wr = review.get("today_win_rate")
    _wr_text = f"{_wr:.1f}%" if isinstance(_wr, (int, float)) else "n/a (no closed trades)"
    await asyncio.to_thread(
        daemon.record_decision,
        action="MANUAL_EOD_REVIEW",
        symbol="ALL",
        direction="NEUTRAL",
        price=0.0,
        reason=f"Manual EOD review triggered: {review.get('today_trade_count', 0)} trades today, win rate {_wr_text}",
        pnl_pct=review.get("today_total_pnl_pct", 0.0),
    )
    return {"ok": True, "review": review}


# ── Model Bundle & Feedback Loop Endpoints ────────────────────────────────────
@router.get("/api/models/status")
async def get_model_bundle_status():
    """Which model bundle is on disk and where it came from (no artifact content)."""
    from api.model_sync import BUNDLE_KEY, current_status

    try:
        from db.runtime_state import get_runtime_state
        published = await asyncio.to_thread(get_runtime_state, BUNDLE_KEY)
    except Exception:
        published = None
    status = await asyncio.to_thread(current_status)
    if isinstance(published, dict):
        status["published"] = {
            "version": published.get("version"),
            "trained_at": published.get("trained_at"),
            "source": published.get("source"),
            "metrics": published.get("metrics") or {},
            "files": sorted((published.get("files") or {}).keys()),
        }
    else:
        status["published"] = None
    return {"ok": True, **status}


@router.post("/api/models/sync", dependencies=[Depends(require_admin)])
async def sync_model_bundle(payload: dict | None = None):
    """Apply the published model bundle to disk (admin only, explicit by design)."""
    from api.model_sync import sync_from_db

    payload = payload or {}
    force = bool(payload.get("force", False))
    result = await asyncio.to_thread(sync_from_db, force=force)
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(status_code=status_code, content={"ok": bool(result.get("ok")), **result})


@router.get("/api/learning/stats")
async def get_learning_stats_endpoint():
    """Return AI self-learning insights + current learned weights."""
    try:
        from agents.analytics.feedback_loop import get_learning_stats
        return await asyncio.to_thread(get_learning_stats)
    except Exception as exc:
        logger.error("Learning stats error: %s", exc)
        from agents.analytics.feedback_loop import DEFAULT_REGIME_WEIGHTS_2D
        return {
            "insights": {
                "signal_type_stats": {},
                "regime_stats": {},
                "session_phase_stats": {},
                "regime_matrix_stats": {},
                "rsi_zone_stats": {},
                "volume_stats": {},
                "expectancy_metrics": {
                    "avg_win": 0.0,
                    "avg_loss": 0.0,
                    "profit_factor": 1.0,
                    "expectancy": 0.0,
                    "weighted_expectancy": 0.0,
                },
                "overall": {
                    "total_trades": 0,
                    "win_rate": 0,
                    "avg_pnl_pct": 0,
                    "avg_win": 0.0,
                    "avg_loss": 0.0,
                    "profit_factor": 1.0,
                    "expectancy": 0.0,
                    "weighted_expectancy": 0.0,
                    "model_accuracy": 0,
                },
                "best_signal_type": "—",
                "worst_signal_type": "—",
                "best_regime": "—",
                "optimal_rsi_zone": "—",
            },
            "weights": {},
            "weights_2d": DEFAULT_REGIME_WEIGHTS_2D,
            "regime_matrix_stats": {},
            "session_phase_stats": {},
            "expectancy_metrics": {
                "avg_win": 0.0,
                "avg_loss": 0.0,
                "profit_factor": 1.0,
                "expectancy": 0.0,
                "weighted_expectancy": 0.0,
            },
            "learning_ingest_health": {
                "last_error": str(exc),
                "missing_trades_count": 0,
            },
            "error": str(exc),
        }


@router.get("/api/learning/outcomes")
async def get_learning_outcomes(limit: int = Query(100, le=500)):
    """Return recent raw trade outcomes logged to the feedback loop."""
    try:
        from agents.analytics.feedback_loop import get_recent_outcomes
        return {"outcomes": await asyncio.to_thread(get_recent_outcomes, limit=limit)}
    except Exception as exc:
        logger.error("Learning outcomes error: %s", exc)
        return {"outcomes": [], "error": str(exc)}


# ── AI / Ensemble Endpoints ───────────────────────────────────────────────────
_ensemble_validation_job: dict[str, Any] = {
    "status": "IDLE",
    "symbol": "BTC/USDT",
    "timeframe": "4h",
    "started_at": None,
    "completed_at": None,
    "result": None,
    "error": None,
}
_ensemble_validation_lock = asyncio.Lock()


async def _run_ensemble_validation_task(symbol: str, timeframe: str, days: int, n_folds: int):
    global _ensemble_validation_job
    async with _ensemble_validation_lock:
        _ensemble_validation_job["status"] = "RUNNING"
        _ensemble_validation_job["started_at"] = datetime.now(timezone.utc).isoformat()
        _ensemble_validation_job["symbol"] = symbol
        _ensemble_validation_job["timeframe"] = timeframe
        _ensemble_validation_job["error"] = None
        try:
            loop = asyncio.get_event_loop()
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as ex:
                from agents.backtester.ensemble_validator import (
                    result_to_dict,
                    run_walk_forward_validation,
                )
                result = await loop.run_in_executor(
                    ex,
                    lambda: run_walk_forward_validation(
                        symbol=symbol,
                        timeframe=timeframe,
                        days=days,
                        n_folds=n_folds,
                    ),
                )
            _ensemble_validation_job["result"] = result_to_dict(result)
            _ensemble_validation_job["status"] = "COMPLETE"
            _ensemble_validation_job["completed_at"] = datetime.now(timezone.utc).isoformat()
            logger.info("Ensemble validation background task completed successfully.")
        except Exception as exc:
            logger.error("Ensemble validation background task failed: %s", exc)
            _ensemble_validation_job["status"] = "FAILED"
            _ensemble_validation_job["error"] = str(exc)
            _ensemble_validation_job["completed_at"] = datetime.now(timezone.utc).isoformat()


@router.get("/api/ensemble/validate")
async def ensemble_validate(
    symbol: str = Query(default="BTC/USDT"),
    timeframe: str = Query(default="4h"),
    days: int = Query(default=365),
    n_folds: int = Query(default=5),
    run: bool = Query(default=False, description="Trigger new background run"),
):
    """
    Asynchronous walk-forward validation endpoint.
    Returns status (QUEUED / RUNNING / COMPLETE / FAILED / IDLE) and cached results instantly.
    Pass run=true to trigger a new validation run in the background without blocking the HTTP request.
    """
    global _ensemble_validation_job
    if run:
        if _ensemble_validation_job.get("status") == "RUNNING":
            return {
                "status": "RUNNING",
                "message": "Validation is currently running in the background",
                "job": _ensemble_validation_job,
            }
        _ensemble_validation_job["status"] = "QUEUED"
        _ensemble_validation_job["symbol"] = symbol
        _ensemble_validation_job["timeframe"] = timeframe
        asyncio.create_task(_run_ensemble_validation_task(symbol, timeframe, days, n_folds))
        return {
            "status": "QUEUED",
            "message": "Validation job successfully queued in background",
            "job": _ensemble_validation_job,
            "durable": False,
            "recommended_runner": "github_actions",
            "runner_note": "Render container restarts/sleep terminate in-memory jobs; run intensive ML validation via GitHub Actions workflow_dispatch for durable persistence.",
        }

    return {
        "status": _ensemble_validation_job.get("status", "IDLE"),
        "job": _ensemble_validation_job,
        "result": _ensemble_validation_job.get("result"),
        "durable": False,
        "recommended_runner": "github_actions",
        "runner_note": "Render container restarts/sleep terminate in-memory jobs; run intensive ML validation via GitHub Actions workflow_dispatch for durable persistence.",
    }


@router.get("/api/ensemble/status")
async def ensemble_status():
    """
    Return status of all AI models in the ensemble.
    Shows which models are active, their last training time, and current
    Fear & Greed sentiment reading.
    """
    status = {
        "statistical": {"active": True, "note": "Always active — no training required"},
        "xgboost": {"active": False, "model_path": "models/xgb_model.pkl"},
        "lstm": {"active": False, "model_path": "models/best_model.pt"},
        "sentiment": {"active": False, "fear_greed": None},
    }

    # XGBoost status
    try:
        import pickle
        xgb_path = "models/xgb_model.pkl"
        if os.path.exists(xgb_path):
            mtime = os.path.getmtime(xgb_path)
            size_kb = round(os.path.getsize(xgb_path) / 1024, 1)
            with open(xgb_path, "rb") as f:
                meta = pickle.load(f)
            status["xgboost"] = {
                "active": True,
                "model_path": xgb_path,
                "n_samples": meta.get("n_samples"),
                "symbols": meta.get("symbols", ["BTC/USDT"]),
                "timeframe": meta.get("timeframe", "4h"),
                "size_kb": size_kb,
                "trained_at": datetime.fromtimestamp(mtime).isoformat(),
            }
    except Exception as e:
        status["xgboost"]["error"] = str(e)

    # LSTM status — only active when PyTorch is installed, enabled, and legacy checkpoint is actually wired.
    try:
        import importlib.util
        from config import settings as _cfg
        lstm_path = "models/best_model.pt"
        pt_enabled = bool(getattr(_cfg, "ENABLE_PYTORCH_MODELS", False))
        has_torch = importlib.util.find_spec("torch") is not None
        if os.path.exists(lstm_path):
            status["lstm"] = {
                "active": bool(pt_enabled and has_torch),
                "model_path": lstm_path,
                "reason": "active" if (pt_enabled and has_torch) else ("torch_not_installed" if not has_torch else "ENABLE_PYTORCH_MODELS=false"),
            }
    except Exception as e:
        status["lstm"]["error"] = str(e)

    # Sentiment (Fear & Greed)
    try:
        from agents.ai_engine.crypto_sentiment import get_fear_greed_index
        fg = await asyncio.to_thread(get_fear_greed_index, timeout=3)
        status["sentiment"] = {
            "active": True,
            "fear_greed_value": fg["value"],
            "classification": fg["classification"],
            "sentiment_bias": fg["sentiment_bias"],
            "contrarian_conf": fg["contrarian_conf"],
            "source": fg.get("source", "api"),
        }
    except Exception as e:
        status["sentiment"] = {"active": False, "error": str(e)}

    active_models = sum(
        1 for k, v in status.items() if isinstance(v, dict) and v.get("active")
    )
    return {
        "ensemble_active": True,
        "active_model_count": active_models,
        "models": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── Retraining & Refresh Ops ──────────────────────────────────────────────────
@router.post("/api/retrain", dependencies=[Depends(require_admin)])
async def retrain_xgboost(
    symbols: str = Query(
        default="BTC/USDT,ETH/USDT,SOL/USDT,BNB/USDT",
        description="Comma-separated symbols to train on",
    ),
    timeframe: str = Query(default="4h", description="Candle timeframe"),
    days: int = Query(default=365, description="Days of historical data"),
    forward_bars: int = Query(default=5, ge=1, le=50, description="Forward bars for label evaluation"),
    min_return_pct: float = Query(default=1.0, ge=0.0, le=50.0, description="Minimum return % threshold"),
):
    """
    Retrain the XGBoost model on fresh crypto data.
    Runs asynchronously in a background thread via asyncio.to_thread.
    Returns a job_id that can be polled at /api/retrain/status.
    """
    is_lightweight = os.getenv("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes")
    if is_lightweight:
        raise HTTPException(
            status_code=503,
            detail="Model retraining is disabled in LIGHTWEIGHT_API_MODE to respect the Render 512MB RAM cap. Retraining must run in a dedicated worker or batch training environment.",
        )

    sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
    job_id = f"retrain_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    svc._retrain_jobs[job_id] = {
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "symbols": symbols,
        "timeframe": timeframe,
    }

    async def _background():
        try:
            result = await asyncio.to_thread(
                svc._train_xgboost_sync,
                sym_list,
                timeframe,
                days,
                forward_bars,
                min_return_pct,
            )
            svc._retrain_jobs[job_id] = {
                "status": "completed",
                "result": result,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            logger.info("XGBoost retrain complete: %s", result)
        except Exception as e:
            svc._retrain_jobs[job_id] = {
                "status": "failed",
                "error": str(e),
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            logger.error("XGBoost retrain failed: %s", e)

    asyncio.create_task(_background())

    return {
        "status": "started",
        "job_id": job_id,
        "message": "Retraining started in background. Poll /api/retrain/status for progress.",
        "symbols": sym_list,
        "timeframe": timeframe,
        "days": days,
    }


@router.get("/api/retrain/status")
async def retrain_status():
    """Return status of all retrain jobs."""
    return {"jobs": svc._retrain_jobs}


@router.post("/api/refresh", dependencies=[Depends(require_admin)])
async def refresh_data(background_tasks: BackgroundTasks):
    """Force refresh of all market data (dispatched in background to avoid gateway timeouts)."""
    background_tasks.add_task(svc._refresh_market_data)
    return {
        "status": "refreshing",
        "message": "Market data refresh started in background",
        "symbols": len(svc._market_data),
        "updated_at": datetime.now().isoformat(),
    }


@router.post("/api/cron/refresh")
async def cron_refresh_market_data(
    background_tasks: BackgroundTasks,
    x_cron_secret: Optional[str] = Header(None),
):
    """
    Cloudflare Worker Cron Keep-Alive and Live Market Refresh Trigger.
    Validates X-Cron-Secret header when CRON_SECRET is configured.
    Checks market hours gate before dispatching single-flight refresh.
    """
    import hmac
    configured_secret = os.getenv("CRON_SECRET")
    if not configured_secret:
        raise HTTPException(
            status_code=503,
            detail="CRON_SECRET not configured — cron refresh disabled (fail-closed)",
        )
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret, configured_secret):
        raise HTTPException(status_code=403, detail="Invalid cron authorization secret")

    from agents.execution.market_control import is_nse_activity_window_active
    is_open, reason = is_nse_activity_window_active()
    if not is_open:
        return {
            "status": "SKIPPED",
            "reason": f"Market closed ({reason})",
            "market_open": False,
            "dispatched": False,
        }

    is_lightweight = (
        str(os.getenv("LIGHTWEIGHT_API_MODE", "false")).strip().lower() in ("1", "true", "yes", "on")
        or not (str(os.getenv("BACKGROUND_REFRESH_ENABLED", "true")).strip().lower() in ("1", "true", "yes", "on"))
    )
    if is_lightweight:
        sync_fn = getattr(svc, "_refresh_lightweight_state", svc._refresh_signals_or_hydrate if hasattr(svc, "_refresh_signals_or_hydrate") else svc._hydrate_signals_cache_from_db)
        background_tasks.add_task(sync_fn)
        return {
            "status": "DISPATCHED",
            "mode": "lightweight_sync",
            "market_open": True,
            "dispatched": True,
            "triggered_at": datetime.now(timezone.utc).isoformat(),
        }

    background_tasks.add_task(svc._refresh_market_data)
    return {
        "status": "DISPATCHED",
        "mode": "full_refresh",
        "market_open": True,
        "dispatched": True,
        "triggered_at": datetime.now(timezone.utc).isoformat(),
    }


# ── Operator Runtime Controls (kill switch + live knobs) ─────────────────────
class RuntimeKnobUpdateRequest(BaseModel):
    values: Dict[str, Any]
    reason: Optional[str] = None


class RuntimeKnobResetRequest(BaseModel):
    reason: Optional[str] = None


class KillSwitchRequest(BaseModel):
    halted: bool
    reason: Optional[str] = None


@router.get("/api/admin/runtime-controls", dependencies=[Depends(require_admin)])
async def get_runtime_controls():
    """Return kill-switch state plus every operator-tunable knob and its effective value."""
    from agents.execution.runtime_controls import get_runtime_controls_status

    payload = await asyncio.to_thread(get_runtime_controls_status)
    return {"status": "ok", **payload}


@router.post("/api/admin/runtime-controls", dependencies=[Depends(require_admin)])
async def update_runtime_controls(payload: RuntimeKnobUpdateRequest):
    """
    Persist a validated batch of knob overrides.

    `live: true` knobs apply on the next decision; `live: false` knobs only take
    effect after the next process restart. The response names which is which.
    """
    from agents.execution.runtime_controls import (
        KNOB_SPECS,
        get_runtime_controls_status,
        set_overrides,
    )

    ok, message, _state = await asyncio.to_thread(
        set_overrides, dict(payload.values or {}), "operator", payload.reason or ""
    )
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    invalidate_autonomous_status_cache()
    applied_live = sorted(
        name for name in (payload.values or {}) if KNOB_SPECS.get(name, {}).get("live")
    )
    deferred = sorted(
        name for name in (payload.values or {}) if not KNOB_SPECS.get(name, {}).get("live")
    )
    status_payload = await asyncio.to_thread(get_runtime_controls_status)
    return {
        "status": "ok",
        "message": message,
        "applied_live": applied_live,
        "requires_restart": deferred,
        **status_payload,
    }


@router.post("/api/admin/runtime-controls/reset", dependencies=[Depends(require_admin)])
async def reset_runtime_controls(payload: RuntimeKnobResetRequest | None = None):
    """Clear every knob override and restore configured defaults."""
    from agents.execution.runtime_controls import (
        get_runtime_controls_status,
        reset_overrides,
    )

    reason = (payload.reason if payload else "") or ""
    ok, message, _state = await asyncio.to_thread(reset_overrides, "operator", reason)
    if not ok:
        raise HTTPException(status_code=500, detail=message)

    invalidate_autonomous_status_cache()
    status_payload = await asyncio.to_thread(get_runtime_controls_status)
    return {"status": "ok", "message": message, **status_payload}


@router.post("/api/admin/kill-switch", dependencies=[Depends(require_admin)])
async def toggle_kill_switch(payload: KillSwitchRequest):
    """
    Engage or release the operator kill switch.

    Engaging blocks **new** entries from the paper engine and the autonomous
    daemon. Open positions are untouched so they can still be managed.
    """
    from agents.execution.runtime_controls import (
        get_runtime_controls_status,
        set_kill_switch,
    )

    ok, message, _state = await asyncio.to_thread(
        set_kill_switch, bool(payload.halted), "operator", payload.reason or ""
    )
    if not ok:
        raise HTTPException(status_code=500, detail=message)

    invalidate_autonomous_status_cache()
    status_payload = await asyncio.to_thread(get_runtime_controls_status)
    return {"status": "ok", "message": message, **status_payload}


class ShoonyaFeedLoginRequest(BaseModel):
    userid: Optional[str] = None
    password: Optional[str] = None
    api_key: Optional[str] = None
    vendor_code: Optional[str] = None
    totp: Optional[str] = None
    usertoken: Optional[str] = None
    auth_code: Optional[str] = None


@router.get("/api/admin/feed/shoonya-status", dependencies=[Depends(require_admin)])
async def get_shoonya_feed_status():
    """Return Box C Shoonya feed connection/authentication status for Admin console."""
    from api.feed_client import get_feed_session_status
    return await get_feed_session_status()


@router.post("/api/admin/feed/shoonya-login", dependencies=[Depends(require_admin)])
async def login_shoonya_feed(payload: ShoonyaFeedLoginRequest):
    """Connect Box C live Shoonya WebSocket using operator-supplied OAuth/token/OTP."""
    from api.feed_client import login_feed_session
    res = await login_feed_session(
        {
            "userid": payload.userid or "",
            "password": payload.password or "",
            "api_key": payload.api_key or "",
            "vendor_code": payload.vendor_code or "",
            "totp": payload.totp or "",
            "usertoken": payload.usertoken or "",
            "auth_code": payload.auth_code or "",
        }
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=int(res.get("status_code") or 401),
            detail=res.get("detail") or "Shoonya feed login failed",
        )
    return {"status": "ok", **res}


# ── Telegram Command Center (Admin + Cron) ────────────────────────────────────
class TelegramConfigUpdateRequest(BaseModel):
    model_config = {"extra": "allow"}
    daily_summary_ist: Optional[str] = None
    weekly_summary_day: Optional[int] = None
    weekly_summary_ist: Optional[str] = None
    incident_reminder_minutes: Optional[int] = None
    retention_sent_days: Optional[int] = None
    min_dispatch_interval_ms: Optional[int] = None
    categories: Optional[Dict[str, Any]] = None


class TelegramTargetTestRequest(BaseModel):
    target: str = "TRADING"  # TRADING | SYSTEM


@router.post("/api/cron/notifications-tick")
async def cron_notifications_tick(x_cron_secret: Optional[str] = Header(None)):
    """Cloudflare Worker cron hook: drain outbox retries, run health monitors & scheduled summaries."""
    import hmac

    configured_secret = os.getenv("CRON_SECRET", "").strip()
    if not configured_secret:
        raise HTTPException(
            status_code=503,
            detail="CRON_SECRET not configured — notifications tick disabled (fail-closed)",
        )
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret, configured_secret):
        raise HTTPException(status_code=403, detail="Invalid cron authorization secret")

    def _run_tick() -> Dict[str, Any]:
        from agents.notifications.monitors import run_all_health_monitors
        from agents.notifications.notifier import dispatch_due_outbox, prune_old_outbox
        from agents.notifications.reports import maybe_enqueue_scheduled_reports

        monitors = run_all_health_monitors(dispatch_now=False)
        reports = maybe_enqueue_scheduled_reports(dispatch_now=False)
        # Keep cron drain safely under Cloudflare Worker's 20s fetch timeout; backlog carries to next tick.
        dispatched = dispatch_due_outbox(limit=6, max_seconds=10.0)
        pruned = prune_old_outbox()
        return {
            "status": "ok",
            "dispatched": dispatched,
            "monitors": monitors,
            "reports": {k: (v.get("status") if isinstance(v, dict) else None) for k, v in reports.items()},
            "pruned_rows": pruned,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    return await asyncio.to_thread(_run_tick)


@router.get("/api/admin/telegram/overview", dependencies=[Depends(require_admin)])
async def admin_telegram_overview(response: Response):
    """Non-secret Telegram Command Center metrics, open incidents, and category settings."""
    from agents.notifications.notifier import get_telegram_metrics

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(get_telegram_metrics)


@router.get("/api/admin/telegram/outbox", dependencies=[Depends(require_admin)])
async def admin_telegram_outbox(
    response: Response,
    status: str = Query(default=""),
    channel: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=100),
):
    """Paginated outbox & failure inspection (zero tokens or raw chat IDs)."""
    from agents.notifications.notifier import list_outbox_items

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    items = await asyncio.to_thread(list_outbox_items, status=status, channel=channel, limit=limit)
    return {"status": "ok", "count": len(items), "items": items}


@router.post("/api/admin/telegram/config", dependencies=[Depends(require_admin)])
async def admin_telegram_update_config(payload: TelegramConfigUpdateRequest):
    """Persist validated non-secret Telegram category toggles, dedup windows & retry caps."""
    from agents.notifications.config import save_runtime_config

    updates = {k: v for k, v in payload.model_dump(exclude_none=True).items()}
    ok, msg, cfg = await asyncio.to_thread(save_runtime_config, updates)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg, "config": cfg}


@router.post("/api/admin/telegram/outbox/{outbox_id}/retry", dependencies=[Depends(require_admin)])
async def admin_telegram_retry_item(outbox_id: int):
    """Manually re-queue and retry a single outbox notification item."""
    from agents.notifications.notifier import retry_outbox_item

    res = await asyncio.to_thread(retry_outbox_item, outbox_id, True)
    if res.get("status") == "NOT_FOUND":
        raise HTTPException(status_code=404, detail=res.get("message", "Outbox item not found"))
    return {"status": "ok" if res.get("sent") else res.get("status", "retry_wait"), **res}


@router.post("/api/admin/telegram/test", dependencies=[Depends(require_admin)])
async def admin_telegram_target_test(payload: TelegramTargetTestRequest):
    """Send a test card through the persistent outbox to Trading or System chat."""
    from agents.notifications.formatters import format_test_card_html
    from agents.notifications.notifier import compute_event_id, enqueue_notification

    tgt = str(payload.target or "TRADING").strip().upper()
    if tgt not in ("TRADING", "SYSTEM"):
        raise HTTPException(status_code=400, detail="target must be TRADING or SYSTEM")

    res = await asyncio.to_thread(
        enqueue_notification,
        category="TEST_ALERT",
        event_id=compute_event_id(("TEST", tgt, datetime.now(timezone.utc).isoformat())),
        dedup_key="",
        channel="SYSTEM_HEALTH" if tgt == "SYSTEM" else "TRADING",
        chat_target=tgt,
        priority="MEDIUM",
        symbol="TEST",
        title=f"Connection Test ({tgt})",
        body_html=format_test_card_html(tgt),
        dispatch_now=True,
        force_enabled=True,
        cooldown_minutes=0,
    )
    return {"status": "ok" if res.get("sent") else res.get("status", "error"), "target": tgt, **res}


# ── Batched Admin Snapshot & Read-Only Governance ─────────────────────────────
def _safe_json_file(rel_path: str) -> Optional[Dict[str, Any]]:
    from pathlib import Path

    p = Path(ROOT_DIR) / rel_path
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug("[AdminGovernance] Failed reading %s: %s", rel_path, exc)
        return None


def _build_admin_snapshot_sync() -> Dict[str, Any]:
    """Assemble lightweight operator snapshot in one worker thread (zero secrets)."""
    errors: Dict[str, str] = {}
    out: Dict[str, Any] = {
        "status": "ok",
        "paper_only": True,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
    }

    # 1. Autonomous status + watchdog
    try:
        raw_auto = _fetch_autonomous_status_sync()
        out["autonomous"] = {
            "ok": True,
            "status": raw_auto["daemon_status"],
            "worker": raw_auto["worker_status"],
            "lock": raw_auto["lock_info"],
            "watchdog": raw_auto["watchdog"],
        }
    except Exception as exc:
        errors["autonomous"] = str(exc)
        out["autonomous"] = None

    # 2. Risk & portfolio stats from authoritative default engine
    try:
        engine = svc._get_engine()
        out["risk"] = engine.get_risk_state()
    except Exception as exc:
        errors["risk"] = str(exc)
        out["risk"] = None

    try:
        engine = svc._get_engine()
        stats = engine.get_stats()
        out["stats"] = stats if isinstance(stats, dict) else None
    except Exception as exc:
        errors["stats"] = str(exc)
        out["stats"] = None

    # 3. Market control & focus
    mc_state_audit: List[Dict[str, Any]] = []
    mf_state_audit: List[Dict[str, Any]] = []
    try:
        from agents.execution.market_control import get_market_control_status
        mc = get_market_control_status()
        out["market_control"] = mc
        mc_state_audit = [
            {"source": "market_control", **e}
            for e in (mc.get("recent_audit") or [])
            if isinstance(e, dict)
        ]
    except Exception as exc:
        errors["market_control"] = str(exc)
        out["market_control"] = None

    try:
        from agents.execution.market_control import get_market_focus_state
        mf = get_market_focus_state()
        out["market_focus"] = mf
        mf_state_audit = [
            {"source": "market_focus", **e}
            for e in (mf.get("audit_log") or [])[-10:]
            if isinstance(e, dict)
        ]
    except Exception as exc:
        errors["market_focus"] = str(exc)
        out["market_focus"] = None

    # 4. Runtime controls (kill switch + knobs)
    rc_audit: List[Dict[str, Any]] = []
    try:
        from agents.execution.runtime_controls import get_runtime_controls_status
        rc = get_runtime_controls_status()
        out["runtime_controls"] = rc
        ks = rc.get("kill_switch") or {}
        if ks.get("updated_at"):
            rc_audit.append({
                "source": "kill_switch",
                "action": "HALTED" if ks.get("halted") else "ARMED",
                "timestamp": ks.get("updated_at"),
                "operator": ks.get("updated_by") or "operator",
                "reason": ks.get("reason") or "",
            })
        om = rc.get("override_meta") or {}
        if om.get("updated_at"):
            rc_audit.append({
                "source": "runtime_knobs",
                "action": f"OVERRIDES ({om.get('count', 0)})",
                "timestamp": om.get("updated_at"),
                "operator": om.get("updated_by") or "operator",
                "reason": om.get("reason") or "",
            })
    except Exception as exc:
        errors["runtime_controls"] = str(exc)
        out["runtime_controls"] = None

    # 5. Model bundle summary
    try:
        from api.model_sync import BUNDLE_KEY, current_status
        from db.runtime_state import get_runtime_state
        m_status = current_status()
        pub = get_runtime_state(BUNDLE_KEY)
        if isinstance(pub, dict):
            m_status["published"] = {
                "version": pub.get("version"),
                "trained_at": pub.get("trained_at"),
                "source": pub.get("source"),
                "metrics": pub.get("metrics") or {},
                "files": sorted((pub.get("files") or {}).keys()),
            }
        else:
            m_status["published"] = None
        out["models_summary"] = m_status
    except Exception as exc:
        errors["models_summary"] = str(exc)
        out["models_summary"] = None

    # 6. Lightweight data health summary (no external HTTP calls)
    try:
        feed = svc._get_feed_status() if hasattr(svc, "_get_feed_status") else {}
        out["data_health_summary"] = {
            "feed_status": feed.get("status") if isinstance(feed, dict) else "UNKNOWN",
            "symbols_loaded": len(getattr(svc, "_market_data", {}) or {}),
            "uptime_seconds": round(time.time() - getattr(svc, "_SERVER_START_TIME", time.time()), 1),
        }
    except Exception as exc:
        errors["data_health_summary"] = str(exc)
        out["data_health_summary"] = None

    combined_audit = mc_state_audit + mf_state_audit + rc_audit
    combined_audit.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    out["audit_trail"] = combined_audit[:30]
    out["errors"] = errors
    return out


def _build_admin_governance_sync() -> Dict[str, Any]:
    """Read-only governance summary: risk caps, edge vetoes, ML gates & benchmark card."""
    import yaml
    from pathlib import Path

    price_limits = None
    pl_path = Path(ROOT_DIR) / "config" / "price_limits.yaml"
    if pl_path.is_file():
        try:
            loaded = yaml.safe_load(pl_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                price_limits = loaded
        except Exception as exc:
            logger.debug("[AdminGovernance] Failed reading price_limits.yaml: %s", exc)

    raw_edge = _safe_json_file("config/chart_edge_stats.json")
    edge_summary = None
    if isinstance(raw_edge, dict):
        buckets = []
        for bkey, bval in (raw_edge.get("buckets") or {}).items():
            if not isinstance(bval, dict):
                continue
            buckets.append({
                "key": bkey,
                "market": bval.get("market"),
                "timeframe": bval.get("timeframe"),
                "n": bval.get("n"),
                "wr_pct": bval.get("wr_pct"),
                "avg_cost_r": bval.get("avg_cost_r"),
                "expectancy_r": bval.get("expectancy_r"),
                "holdout_n": bval.get("holdout_n"),
                "holdout_expectancy_r": bval.get("holdout_expectancy_r"),
                "profit_factor": bval.get("profit_factor"),
                "sample_tier": bval.get("sample_tier"),
                "veto_no_trade": bool(bval.get("veto_no_trade")),
                "veto_reason": bval.get("veto_reason") or ("NEGATIVE_EXPECTANCY" if bval.get("veto_no_trade") else None),
            })
        edge_summary = {
            "version": raw_edge.get("version"),
            "generated_at": raw_edge.get("generated_at"),
            "source": raw_edge.get("source"),
            "note": raw_edge.get("note"),
            "buckets": buckets,
        }

    # ML Promotion gates (read-only)
    ml_gates: Dict[str, Any] = {
        "require_net_expectancy": True,
        "nse": None,
        "crypto": None,
        "batch_heartbeat": None,
    }
    try:
        from agents.ai_engine.ml_promotion_gate import (
            load_active_crypto_ml_gate,
            load_active_ml_gate,
        )
        ml_gates["nse"] = load_active_ml_gate()
        ml_gates["crypto"] = load_active_crypto_ml_gate()
    except Exception as exc:
        ml_gates["error"] = str(exc)

    try:
        from db.runtime_state import get_runtime_state
        hb = get_runtime_state("ml_batch_heartbeat:v1")
        if isinstance(hb, dict):
            ml_gates["batch_heartbeat"] = {
                "updated_at": hb.get("updated_at") or hb.get("timestamp"),
                "status": hb.get("status"),
                "source": hb.get("source"),
            }
    except Exception:
        pass

    # Latest persisted signal edge benchmark card
    benchmark: Dict[str, Any] = {
        "status": "DATA_UNAVAILABLE",
        "message": "No persisted benchmark run found yet.",
    }
    bench_raw = _safe_json_file("reports/signal_edge_latest.json")
    storage = "file"
    if not bench_raw:
        try:
            from db.runtime_state import get_runtime_state
            stored = get_runtime_state("backtest_results:v1")
            if isinstance(stored, dict) and isinstance(stored.get("markets"), dict) and stored["markets"]:
                bench_raw = stored
                storage = "runtime_state"
        except Exception:
            pass
    if isinstance(bench_raw, dict):
        try:
            from agents.analytics.run_card import build_run_card_from_benchmark
            benchmark = {
                "status": "OK",
                "storage": storage,
                "run_card": build_run_card_from_benchmark(bench_raw, storage=storage),
                "generated_at": bench_raw.get("generated_at"),
            }
        except Exception as exc:
            benchmark = {"status": "ERROR", "message": str(exc)}

    return {
        "status": "ok",
        "paper_only": True,
        "read_only": True,
        "price_limits": price_limits,
        "chart_edge_stats": edge_summary,
        "ml_gates": ml_gates,
        "benchmark": benchmark,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/admin/snapshot", dependencies=[Depends(require_admin)])
async def get_admin_snapshot(response: Response, force: bool = Query(default=False)):
    """Batched operator snapshot to replace 20+ separate admin polling requests."""
    global _ADMIN_SNAPSHOT_CACHE, _ADMIN_SNAPSHOT_CACHE_TS
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    now_t = time.time()
    if (
        not force
        and _ADMIN_SNAPSHOT_CACHE is not None
        and (now_t - _ADMIN_SNAPSHOT_CACHE_TS) < _ADMIN_SNAPSHOT_TTL_SEC
    ):
        cached = dict(_ADMIN_SNAPSHOT_CACHE)
        cached["cache_hit"] = True
        return cached

    snap = await asyncio.to_thread(_build_admin_snapshot_sync)

    # Reuse /api/health cached probe for exact DB/RSS parity without double DB hits.
    try:
        from api.routers.health import health_check
        h = await health_check()
        if isinstance(h, dict):
            snap["health"] = {
                "status": h.get("status"),
                "uptime_seconds": h.get("uptime_seconds"),
                "symbols_loaded": h.get("symbols_loaded"),
                "memory_rss_mb": h.get("memory_rss_mb"),
                "memory_tier": h.get("memory_tier"),
                "database": h.get("database"),
                "ai_engine": h.get("ai_engine"),
            }
    except Exception as exc:
        snap.setdefault("errors", {})["health"] = str(exc)
        snap["health"] = None

    snap["cache_hit"] = False
    _ADMIN_SNAPSHOT_CACHE = snap
    _ADMIN_SNAPSHOT_CACHE_TS = time.time()
    return snap


@router.get("/api/admin/governance", dependencies=[Depends(require_admin)])
async def get_admin_governance(response: Response):
    """Read-only view of risk limits, edge vetoes, ML promotion gates, and benchmark run card."""
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return await asyncio.to_thread(_build_admin_governance_sync)


# ── Admin Web Console ─────────────────────────────────────────────────────────
@router.api_route("/admin", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/admin/", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/admin.html", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_admin():
    """Serve the operator / administrative console."""
    admin_path = os.path.join(STATIC_DIR, "admin.html")
    if os.path.exists(admin_path):
        return FileResponse(admin_path, headers={
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "X-Frame-Options": "DENY",
        })
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers=_DASH_HTML_HEADERS)
