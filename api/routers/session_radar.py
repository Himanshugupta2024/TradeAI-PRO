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
from datetime import datetime, timezone
import hmac
import logging
import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from api.security import require_admin

logger = logging.getLogger(__name__)
router = APIRouter(tags=["session-radar"])

_NO_STORE_HEADERS = {
    "Cache-Control": "private, no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
}


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


@router.get("/api/session-radar")
async def get_session_radar(response: Response):
    """Return DST-aware session status for enabled markets + last cached scan snapshot."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.market_intelligence.session_radar import (
        build_session_radar_snapshot,
        get_scanner_health,
    )

    snap = await asyncio.to_thread(build_session_radar_snapshot)
    if isinstance(snap, dict):
        snap["scan_requires_admin"] = bool((os.getenv("ADMIN_API_KEY") or "").strip())
        snap["scanner_health"] = await asyncio.to_thread(get_scanner_health)
        try:
            from agents.execution.signal_lifecycle import list_paper_alerts

            al_res = await asyncio.to_thread(list_paper_alerts, 50)
            st = (al_res or {}).get("stats") or {}
            snap["open_paper_trades"] = {
                "pending": int(st.get("pending") or 0),
                "active": int(st.get("open_risk_count") or 0),
                "tp1_open": int(st.get("tp1_open") or 0),
                "total_open": int(st.get("active") or 0),
            }
        except Exception:
            snap["open_paper_trades"] = None
    return snap


@router.get("/api/session-radar/health")
async def get_session_radar_health(response: Response):
    """Read-only scanner health, lock state, provider quota, and Telegram retry queue depth."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.market_intelligence.session_radar import get_scanner_health

    return await asyncio.to_thread(get_scanner_health)


@router.get("/api/session-radar/analytics")
async def get_session_radar_analytics(response: Response):
    """Read-only Session Radar Performance Lab analytics (paper-only; never fakes curves)."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.execution.signal_lifecycle import list_paper_alerts
    from agents.market_intelligence.session_radar import get_scan_audit_trail
    from agents.market_intelligence.session_radar_analytics import build_session_radar_analytics

    al_res = await asyncio.to_thread(list_paper_alerts, 500)
    alerts = (al_res or {}).get("alerts") or []
    audit = await asyncio.to_thread(get_scan_audit_trail)
    return build_session_radar_analytics(alerts, audit_entries=audit)


@router.post("/api/session-radar/scan", dependencies=[Depends(require_admin)])
async def post_session_radar_scan(response: Response):
    """Run bounded sequential scan of enabled open markets (admin-gated when ADMIN_API_KEY set; 60s cooldown)."""
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v
    from agents.market_intelligence.session_radar import (
        dispatch_session_radar_side_effects,
        run_session_radar_scan,
    )

    res = await asyncio.to_thread(run_session_radar_scan)
    if isinstance(res, dict) and not res.get("throttled"):
        try:
            res["notifications"] = await asyncio.to_thread(dispatch_session_radar_side_effects, res)
            logger.info(
                "[SessionRadar] manual scan run_id=%s dur_ms=%s notif=%s",
                res.get("run_id"),
                res.get("duration_ms"),
                res["notifications"],
            )
        except Exception as exc:
            logger.warning("[SessionRadar] Manual scan side-effects failed (non-fatal): %s", exc)
            res["notifications"] = {"errors": [str(exc)[:120]], "sent": 0, "auto_tracked": 0}
    return res


@router.post("/api/cron/session-radar-tick")
async def cron_session_radar_tick(
    response: Response,
    x_cron_secret: Optional[str] = Header(None),
):
    """
    Authenticated Cloudflare Worker cron hook (paper-only):
    1. Auto-scans Session Radar every SESSION_RADAR_AUTO_SCAN_MINUTES (default 30m)
       and dispatches deduped APPROVED_PAPER Telegram alerts + optional auto-track.
    2. Runs backup check_all_open_paper_alerts(limit=25) sweep (0 HTTP when 0 open).
    """
    for k, v in _NO_STORE_HEADERS.items():
        response.headers[k] = v

    configured_secret = os.getenv("CRON_SECRET")
    if not configured_secret:
        raise HTTPException(
            status_code=503,
            detail="CRON_SECRET not configured — session radar cron disabled (fail-closed)",
        )
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret, configured_secret):
        raise HTTPException(status_code=403, detail="Invalid cron authorization secret")

    from agents.execution.signal_lifecycle import check_all_open_paper_alerts
    from agents.market_intelligence.session_radar import (
        build_session_radar_snapshot,
        dispatch_session_radar_side_effects,
        run_session_radar_scan,
    )

    try:
        interval_min = max(5, int(os.getenv("SESSION_RADAR_AUTO_SCAN_MINUTES", "30")))
    except ValueError:
        interval_min = 30

    out: Dict[str, Any] = {
        "status": "ok",
        "interval_min": interval_min,
        "radar_ran": False,
        "radar_skipped": None,
        "notifications": None,
        "paper_alerts": None,
        "paper_only": True,
    }

    now_utc = datetime.now(timezone.utc)
    snap = await asyncio.to_thread(build_session_radar_snapshot)
    last_dt = _parse_iso_utc((snap or {}).get("scanned_at_utc") if isinstance(snap, dict) else None)
    age_sec = (now_utc - last_dt).total_seconds() if last_dt is not None else None

    if age_sec is not None and 0 <= age_sec < interval_min * 60:
        out["radar_skipped"] = "fresh"
        out["last_scan_age_sec"] = round(age_sec, 1)
    else:
        try:
            from agents.market_intelligence.session_radar import _SCAN_TRIGGER_CTX

            def _run_cron_scan():
                tok = _SCAN_TRIGGER_CTX.set("cron")
                try:
                    return run_session_radar_scan()
                finally:
                    _SCAN_TRIGGER_CTX.reset(tok)

            res = await asyncio.to_thread(_run_cron_scan)
            out["radar_ran"] = not bool(isinstance(res, dict) and res.get("throttled"))
            if isinstance(res, dict) and res.get("throttled"):
                out["radar_skipped"] = res.get("skipped_reason") or "throttled"
            elif isinstance(res, dict):
                out["scan_duration_ms"] = res.get("duration_ms")
                out["run_id"] = res.get("run_id")
                out["notifications"] = await asyncio.to_thread(dispatch_session_radar_side_effects, res)
                logger.info(
                    "[SessionRadarCron] run_id=%s dur_ms=%s sent=%s dedup=%s tracked=%s skipped=%s errors=%s",
                    out.get("run_id"),
                    out.get("scan_duration_ms"),
                    (out["notifications"] or {}).get("sent"),
                    (out["notifications"] or {}).get("skipped_dedup"),
                    (out["notifications"] or {}).get("auto_tracked"),
                    len((out["notifications"] or {}).get("skipped_track") or []),
                    (out["notifications"] or {}).get("errors"),
                )
        except Exception as exc:
            logger.warning("[SessionRadarCron] Auto-scan failed (non-fatal): %s", exc)
            out["radar_skipped"] = "error"
            out["radar_error"] = str(exc)[:160]

    try:
        out["paper_alerts"] = await asyncio.to_thread(check_all_open_paper_alerts, 25)
    except Exception as exc:
        logger.warning("[SessionRadarCron] Backup paper-alert sweep failed (non-fatal): %s", exc)
        out["paper_alerts"] = {"status": "error", "error": str(exc)[:160]}

    try:
        from api.service import _reconcile_open_positions_on_startup

        await _reconcile_open_positions_on_startup()
        out["engine_reconcile"] = "ok"
    except Exception as exc:
        logger.warning("[SessionRadarCron] Engine reconcile failed (non-fatal): %s", exc)
        out["engine_reconcile"] = f"error:{str(exc)[:120]}"

    return out
