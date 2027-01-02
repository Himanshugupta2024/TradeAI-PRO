"""Central Notification Engine for TradeAI PRO (Persistent Outbox, Dedup, Priority, Retry).

Strictly paper-trading only. Zero Redis/Celery dependencies — uses existing SQLAlchemy DB
(`notification_outbox` + `alert_incident_state`) so Render Free 512MB RAM stays safe.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from sqlalchemy.exc import IntegrityError

from agents.notifications.classifier import classify_telegram_failure
from agents.notifications.config import (
    PRIORITY_RANK,
    get_bot_token,
    get_category_policy,
    get_chat_id,
    get_effective_config,
    get_env_status_summary,
    is_alerts_enabled,
)
from agents.notifications.formatters import format_incident_html
from db.connection import SessionLocal
from db.models import AlertIncidentState, NotificationOutbox

logger = logging.getLogger(__name__)

_API_BASE = "https://api.telegram.org/bot"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_blocked_in_pytest() -> bool:
    """Prevent unmocked outbound Telegram HTTP during pytest runs."""
    if not os.getenv("PYTEST_CURRENT_TEST"):
        return False
    if os.getenv("TELEGRAM_ALLOW_TEST_HTTP", "") == "1":
        return False
    return getattr(requests.post, "__module__", "").startswith("requests")


def compute_event_id(parts: Tuple[Any, ...]) -> str:
    """Deterministic SHA-256 event ID (<= 40 chars, safe for UNIQUE index & Postgres)."""
    raw = "|".join(str(p or "").strip().upper() for p in parts)
    return "ev_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _serialize_json(obj: Any) -> Optional[str]:
    if not obj:
        return None
    try:
        return json.dumps(obj, separators=(",", ":"))
    except Exception:
        return None


def _deserialize_json(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def _send_http_item(item: NotificationOutbox) -> Tuple[bool, Optional[str], Optional[int], Optional[dict], str]:
    """Perform one Telegram Bot API send attempt with safe sendPhoto -> text -> plain fallback."""
    tok = get_bot_token()
    chat_id = get_chat_id(item.chat_target or "TRADING")
    if not tok or not chat_id:
        return False, None, 401, None, "telegram_not_configured"
    if _is_blocked_in_pytest():
        return False, None, None, None, "blocked_in_pytest"

    reply_markup = _deserialize_json(item.reply_markup_json)
    snap_meta = _deserialize_json(item.attach_snapshot_json)
    text_body = str(item.body_html or "")[:3800]

    # Optional dynamic PNG snapshot rendering (never stored as blobs in DB)
    if snap_meta and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from agents.notifications.telegram_alerts import build_alert_snapshot_png

            png_bytes = build_alert_snapshot_png(
                snap_meta.get("alert") or {},
                event_type=snap_meta.get("event_type"),
                focus_price=snap_meta.get("focus_price"),
            )
            if png_bytes:
                form_data: Dict[str, Any] = {
                    "chat_id": str(chat_id),
                    "caption": text_body[:1024],
                    "parse_mode": "HTML",
                }
                if reply_markup:
                    form_data["reply_markup"] = json.dumps(reply_markup)
                resp = requests.post(
                    f"{_API_BASE}{tok}/sendPhoto",
                    data=form_data,
                    files={"photo": (f"{(item.symbol or 'ALERT').upper()}.png", png_bytes, "image/png")},
                    timeout=15,
                )
                if resp.status_code == 200:
                    rj = resp.json() if hasattr(resp, "json") else {}
                    mid = str(((rj or {}).get("result") or {}).get("message_id") or "") or None
                    return True, mid, 200, rj, ""
                # Only fall back to text on 400 formatting errors or network exceptions; propagate 429/401/403
                if resp.status_code in (401, 403, 429):
                    rj = resp.json() if hasattr(resp, "json") else None
                    return False, None, resp.status_code, rj, f"sendPhoto HTTP {resp.status_code}"
        except Exception as exc:
            logger.debug("[Notifier] sendPhoto fallback to text for %s: %s", item.event_id, exc)

    url = f"{_API_BASE}{tok}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": str(chat_id),
        "text": text_body,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    try:
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code == 400:
            # Safe fallback: retry plain text without HTML/markup so an alert isn't lost to markup quirks
            resp = requests.post(
                url,
                json={"chat_id": str(chat_id), "text": text_body, "disable_web_page_preview": True},
                timeout=10,
            )
        try:
            rj = resp.json()
        except Exception:
            rj = None
        if 200 <= resp.status_code < 300:
            mid = str(((rj or {}).get("result") or {}).get("message_id") or "") or None
            return True, mid, resp.status_code, rj, ""
        return False, None, resp.status_code, rj, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, None, None, None, str(exc)[:240]


def _deliver_row_in_db(outbox_id: int, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Attempt delivery of one NotificationOutbox row and update status/backoff atomically."""
    ref_now = now_utc or _utc_now()
    with SessionLocal() as db:
        row = db.query(NotificationOutbox).filter(NotificationOutbox.id == outbox_id).first()
        if row is None:
            return {"sent": False, "status": "NOT_FOUND", "reason": "not_found"}
        if row.status == "SENT":
            return {"sent": True, "status": "SENT", "reason": "already_sent"}

        ok, mid, status_code, rj, err_text = _send_http_item(row)
        row.attempts = int(row.attempts or 0) + 1
        row.updated_at_utc = ref_now

        if ok:
            row.status = "SENT"
            row.telegram_message_id = mid
            row.sent_at_utc = ref_now
            row.next_retry_at_utc = None
            row.last_error = ""
            row.error_class = "NONE"
            db.commit()
            return {"sent": True, "status": "SENT", "reason": "sent", "outbox_id": row.id, "message_id": mid}

        if err_text in ("blocked_in_pytest", "telegram_not_configured"):
            row.status = "RETRY_WAIT" if err_text == "blocked_in_pytest" else "FAILED_PERMANENT"
            row.error_class = "CONFIG" if err_text == "telegram_not_configured" else "TRANSIENT"
            row.last_error = err_text
            db.commit()
            return {"sent": False, "status": row.status, "reason": err_text, "outbox_id": row.id}

        cl = classify_telegram_failure(
            status_code=status_code,
            response_json=rj,
            error_text=err_text,
            attempt=row.attempts,
        )
        row.error_class = cl.error_class
        row.last_error = cl.reason[:300]
        if not cl.retryable:
            row.status = "FAILED_PERMANENT"
            row.next_retry_at_utc = None
        elif row.attempts >= int(row.max_attempts or 5):
            row.status = "DEAD_LETTER"
            row.next_retry_at_utc = None
        else:
            row.status = "RETRY_WAIT"
            row.next_retry_at_utc = ref_now + timedelta(seconds=cl.delay_seconds)
        db.commit()
        return {
            "sent": False,
            "status": row.status,
            "error_class": row.error_class,
            "reason": row.last_error,
            "outbox_id": row.id,
        }


def enqueue_notification(
    *,
    category: str,
    event_id: str,
    body_html: str,
    title: str = "",
    symbol: str = "GLOBAL",
    trade_id: str = "",
    dedup_key: str = "",
    channel: Optional[str] = None,
    chat_target: Optional[str] = None,
    priority: Optional[str] = None,
    reply_markup: Optional[dict] = None,
    attach_snapshot_meta: Optional[dict] = None,
    dispatch_now: bool = True,
    force_enabled: bool = False,
    now_utc: Optional[datetime] = None,
    cooldown_minutes: Optional[int] = None,
) -> Dict[str, Any]:
    """Persistently enqueue a notification with event_id idempotency & cooldown dedup."""
    ref_now = now_utc or _utc_now()
    cat_u = str(category or "SIGNAL_ALERT").strip().upper()
    policy = get_category_policy(cat_u)
    eff_channel = str(channel or policy["channel"]).upper()
    eff_target = str(chat_target or policy["chat_target"]).upper()
    eff_priority = str(priority or policy["priority"]).upper()
    eff_rank = PRIORITY_RANK.get(eff_priority, 3)
    eff_dedup_min = int(cooldown_minutes if cooldown_minutes is not None else policy["dedup_minutes"])
    eff_max_attempts = int(policy["max_attempts"])
    ev_id = str(event_id or "").strip()[:96]
    if not ev_id:
        ev_id = compute_event_id((cat_u, symbol, trade_id, body_html[:120], ref_now.isoformat()))
    dk = str(dedup_key or ev_id).strip()[:160]

    # Honor category toggle and master env flag honestly (still record disabled events if requested?)
    if not force_enabled and (not policy["enabled"]):
        try:
            with SessionLocal() as db:
                row = NotificationOutbox(
                    event_id=ev_id,
                    dedup_key=dk,
                    channel=eff_channel,
                    category=cat_u,
                    priority=eff_priority,
                    priority_rank=eff_rank,
                    chat_target=eff_target,
                    symbol=str(symbol or "GLOBAL").upper()[:40],
                    trade_id=str(trade_id or "")[:64],
                    title=str(title or cat_u)[:160],
                    body_html=str(body_html or ""),
                    status="DISABLED_CATEGORY",
                    attempts=0,
                    max_attempts=eff_max_attempts,
                    last_error="category_disabled",
                    error_class="CONFIG",
                    created_at_utc=ref_now,
                    updated_at_utc=ref_now,
                )
                db.add(row)
                db.commit()
        except Exception:
            pass
        return {"sent": False, "queued": False, "reason": "category_disabled", "status": "DISABLED_CATEGORY"}

    if not force_enabled and not is_alerts_enabled():
        return {"sent": False, "queued": False, "reason": "disabled", "status": "DISABLED"}

    if eff_target == "SYSTEM" and not get_chat_id("SYSTEM"):
        return {
            "sent": False,
            "queued": False,
            "reason": "system_alerts_on_demand_only",
            "status": "ON_DEMAND_ONLY",
        }

    if not get_bot_token() or not get_chat_id(eff_target):
        return {"sent": False, "queued": False, "reason": "not_configured", "status": "NOT_CONFIGURED"}

    outbox_id: Optional[int] = None
    with SessionLocal() as db:
        # 1. Exact event_id idempotency check
        existing = db.query(NotificationOutbox).filter(NotificationOutbox.event_id == ev_id).first()
        if existing is not None:
            return {"sent": False, "queued": False, "reason": "dedup_event_id", "status": "SUPPRESSED_DEDUP", "outbox_id": existing.id}

        # 2. Cooldown dedup check on dedup_key (separate from event_id so retries & distinct events work)
        if eff_dedup_min > 0 and dk and dk != ev_id:
            cutoff = ref_now - timedelta(minutes=eff_dedup_min)
            recent = (
                db.query(NotificationOutbox)
                .filter(
                    NotificationOutbox.dedup_key == dk,
                    NotificationOutbox.status.in_(("SENT", "PENDING", "RETRY_WAIT")),
                    NotificationOutbox.created_at_utc >= cutoff,
                )
                .first()
            )
            if recent is not None:
                sup_row = NotificationOutbox(
                    event_id=f"sup_{ev_id}"[:96],
                    dedup_key=dk,
                    channel=eff_channel,
                    category=cat_u,
                    priority=eff_priority,
                    priority_rank=eff_rank,
                    chat_target=eff_target,
                    symbol=str(symbol or "GLOBAL").upper()[:40],
                    trade_id=str(trade_id or "")[:64],
                    title=str(title or cat_u)[:160],
                    body_html=str(body_html or "")[:500],
                    status="SUPPRESSED_DEDUP",
                    attempts=0,
                    max_attempts=eff_max_attempts,
                    last_error=f"dedup_cooldown_{eff_dedup_min}m",
                    error_class="NONE",
                    created_at_utc=ref_now,
                    updated_at_utc=ref_now,
                )
                db.add(sup_row)
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                return {"sent": False, "queued": False, "reason": "dedup_cooldown", "status": "SUPPRESSED_DEDUP"}

        new_row = NotificationOutbox(
            event_id=ev_id,
            dedup_key=dk,
            channel=eff_channel,
            category=cat_u,
            priority=eff_priority,
            priority_rank=eff_rank,
            chat_target=eff_target,
            symbol=str(symbol or "GLOBAL").upper()[:40],
            trade_id=str(trade_id or "")[:64],
            title=str(title or cat_u)[:160],
            body_html=str(body_html or ""),
            reply_markup_json=_serialize_json(reply_markup),
            attach_snapshot_json=_serialize_json(attach_snapshot_meta),
            status="PENDING",
            attempts=0,
            max_attempts=eff_max_attempts,
            next_retry_at_utc=ref_now,
            last_error="",
            error_class="NONE",
            created_at_utc=ref_now,
            updated_at_utc=ref_now,
        )
        db.add(new_row)
        try:
            db.commit()
            db.refresh(new_row)
            outbox_id = int(new_row.id)
        except IntegrityError:
            db.rollback()
            return {"sent": False, "queued": False, "reason": "dedup_event_id", "status": "SUPPRESSED_DEDUP"}

    if not dispatch_now:
        return {"sent": False, "queued": True, "status": "PENDING", "outbox_id": outbox_id, "event_id": ev_id}

    res = _deliver_row_in_db(outbox_id, now_utc=ref_now)
    res["queued"] = True
    res["event_id"] = ev_id
    return res


def dispatch_due_outbox(
    *,
    limit: int = 20,
    now_utc: Optional[datetime] = None,
    pace_ms: Optional[int] = None,
    max_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Drain PENDING and due RETRY_WAIT items in strict priority order (CRITICAL -> LOW) with optional deadline."""
    ref_now = now_utc or _utc_now()
    eff_pace = pace_ms
    if eff_pace is None:
        eff_pace = 0 if os.getenv("PYTEST_CURRENT_TEST") else int(get_effective_config().get("min_dispatch_interval_ms") or 1000)

    deadline = (time.monotonic() + float(max_seconds)) if (max_seconds is not None and float(max_seconds) > 0) else None

    with SessionLocal() as db:
        due_rows = (
            db.query(NotificationOutbox)
            .filter(
                NotificationOutbox.status.in_(("PENDING", "RETRY_WAIT")),
                (NotificationOutbox.next_retry_at_utc.is_(None)) | (NotificationOutbox.next_retry_at_utc <= ref_now),
            )
            .order_by(NotificationOutbox.priority_rank.asc(), NotificationOutbox.created_at_utc.asc())
            .limit(max(1, min(100, int(limit or 20))))
            .all()
        )
        ids = [int(r.id) for r in due_rows]

    stats = {"attempted": 0, "sent": 0, "retry_wait": 0, "failed_permanent": 0, "dead_letter": 0, "deferred_deadline": 0}
    for i, oid in enumerate(ids):
        if deadline is not None and time.monotonic() >= deadline:
            stats["deferred_deadline"] = len(ids) - i
            break
        if i > 0 and eff_pace > 0:
            sleep_s = min(eff_pace, 3000) / 1000.0
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    stats["deferred_deadline"] = len(ids) - i
                    break
                sleep_s = min(sleep_s, rem)
            time.sleep(sleep_s)
        stats["attempted"] += 1
        r = _deliver_row_in_db(oid, now_utc=ref_now)
        st = r.get("status")
        if st == "SENT":
            stats["sent"] += 1
        elif st == "RETRY_WAIT":
            stats["retry_wait"] += 1
        elif st == "FAILED_PERMANENT":
            stats["failed_permanent"] += 1
        elif st == "DEAD_LETTER":
            stats["dead_letter"] += 1
    return stats


def retry_outbox_item(outbox_id: int, *, dispatch_now: bool = True) -> Dict[str, Any]:
    """Manually re-queue a failed/dead-letter notification row for delivery."""
    ref_now = _utc_now()
    with SessionLocal() as db:
        row = db.query(NotificationOutbox).filter(NotificationOutbox.id == int(outbox_id)).first()
        if row is None:
            return {"ok": False, "status": "NOT_FOUND", "message": f"Outbox item #{outbox_id} not found."}
        row.status = "PENDING"
        row.next_retry_at_utc = ref_now
        row.max_attempts = max(int(row.max_attempts or 5), int(row.attempts or 0) + 1)
        row.updated_at_utc = ref_now
        db.commit()
    if not dispatch_now:
        return {"ok": True, "status": "PENDING", "outbox_id": int(outbox_id)}
    res = _deliver_row_in_db(int(outbox_id), now_utc=ref_now)
    return {"ok": bool(res.get("sent")), **res}


def emit_incident_event(
    *,
    incident_key: str,
    category: str,
    component: str,
    summary: str,
    details: str = "",
    priority: Optional[str] = None,
    channel: Optional[str] = None,
    reminder_minutes: Optional[int] = None,
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Open or suppress a stateful incident so repeated outages emit 1 alert (plus optional reminder)."""
    ref_now = now_utc or _utc_now()
    key = str(incident_key or "").strip()[:120]
    policy = get_category_policy(category)
    eff_rem = int(reminder_minutes if reminder_minutes is not None else get_effective_config().get("incident_reminder_minutes") or 360)
    eff_pri = str(priority or policy["priority"]).upper()
    eff_ch = str(channel or policy["channel"]).upper()

    should_notify = False
    suppressed = 0
    with SessionLocal() as db:
        inc = db.query(AlertIncidentState).filter(AlertIncidentState.incident_key == key).first()
        if inc is None or inc.state == "RESOLVED":
            if inc is None:
                inc = AlertIncidentState(
                    incident_key=key,
                    channel=eff_ch,
                    category=str(category).upper(),
                    state="OPEN",
                    last_summary=str(summary)[:500],
                    suppressed_count=0,
                    opened_at_utc=ref_now,
                    last_notified_at_utc=ref_now,
                    resolved_at_utc=None,
                )
                db.add(inc)
            else:
                inc.state = "OPEN"
                inc.category = str(category).upper()
                inc.channel = eff_ch
                inc.last_summary = str(summary)[:500]
                inc.suppressed_count = 0
                inc.opened_at_utc = ref_now
                inc.last_notified_at_utc = ref_now
                inc.resolved_at_utc = None
            should_notify = True
        else:
            last_n = inc.last_notified_at_utc
            if last_n is not None and last_n.tzinfo is None:
                last_n = last_n.replace(tzinfo=timezone.utc)
            if eff_rem > 0 and (last_n is None or (ref_now - last_n) >= timedelta(minutes=eff_rem)):
                suppressed = int(inc.suppressed_count or 0)
                inc.last_notified_at_utc = ref_now
                inc.last_summary = str(summary)[:500]
                should_notify = True
            else:
                inc.suppressed_count = int(inc.suppressed_count or 0) + 1
                suppressed = int(inc.suppressed_count)
                inc.last_summary = str(summary)[:500]
        db.commit()

    if not should_notify:
        return {"sent": False, "suppressed": True, "incident_key": key, "suppressed_count": suppressed}

    body_html = format_incident_html(
        category=category,
        priority=eff_pri,
        incident_key=key,
        component=component,
        summary=summary,
        details=details,
        suppressed_count=suppressed,
        resolved=False,
        ts_utc=ref_now,
    )
    bucket_tag = ref_now.strftime("%Y%m%d%H%M")
    return enqueue_notification(
        category=category,
        event_id=compute_event_id(("INC", key, bucket_tag, suppressed)),
        dedup_key=f"INC_OPEN_{key}",
        channel=eff_ch,
        chat_target=policy["chat_target"],
        priority=eff_pri,
        symbol="SYSTEM",
        title=f"{category}: {component}",
        body_html=body_html,
        dispatch_now=dispatch_now,
        now_utc=ref_now,
        cooldown_minutes=0,
    )


def resolve_incident(
    *,
    incident_key: str,
    recovery_category: str = "SERVICE_RECOVERED",
    component: str = "System",
    summary: str = "Recovered and healthy.",
    dispatch_now: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Close an OPEN incident and send exactly one recovery update."""
    ref_now = now_utc or _utc_now()
    key = str(incident_key or "").strip()[:120]
    suppressed = 0
    with SessionLocal() as db:
        inc = db.query(AlertIncidentState).filter(AlertIncidentState.incident_key == key).first()
        if inc is None or inc.state != "OPEN":
            return {"sent": False, "resolved": False, "reason": "not_open"}
        suppressed = int(inc.suppressed_count or 0)
        inc.state = "RESOLVED"
        inc.resolved_at_utc = ref_now
        inc.last_summary = str(summary)[:500]
        db.commit()

    body_html = format_incident_html(
        category=recovery_category,
        priority="MEDIUM",
        incident_key=key,
        component=component,
        summary=summary,
        suppressed_count=suppressed,
        resolved=True,
        ts_utc=ref_now,
    )
    policy = get_category_policy(recovery_category)
    return enqueue_notification(
        category=recovery_category,
        event_id=compute_event_id(("INC_RES", key, ref_now.strftime("%Y%m%d%H%M%S"))),
        dedup_key=f"INC_RES_{key}",
        channel=policy["channel"],
        chat_target=policy["chat_target"],
        priority="MEDIUM",
        symbol="SYSTEM",
        title=f"{recovery_category}: {component}",
        body_html=body_html,
        dispatch_now=dispatch_now,
        now_utc=ref_now,
        cooldown_minutes=0,
    )


def prune_old_outbox(*, now_utc: Optional[datetime] = None) -> int:
    """Keep outbox table bounded by deleting old SENT/SUPPRESSED/DISABLED rows past retention window."""
    ref_now = now_utc or _utc_now()
    days = max(1, int(get_effective_config().get("retention_sent_days") or 30))
    cutoff = ref_now - timedelta(days=days)
    try:
        with SessionLocal() as db:
            deleted = (
                db.query(NotificationOutbox)
                .filter(
                    NotificationOutbox.status.in_(("SENT", "SUPPRESSED_DEDUP", "DISABLED_CATEGORY")),
                    NotificationOutbox.created_at_utc < cutoff,
                )
                .delete(synchronize_session=False)
            )
            db.commit()
            return int(deleted or 0)
    except Exception as exc:
        logger.debug("[Notifier] Outbox prune skipped: %s", exc)
        return 0


def get_telegram_metrics(*, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Return non-secret monitoring metrics for Admin Console."""
    ref_now = now_utc or _utc_now()
    ist = timezone(timedelta(hours=5, minutes=30))
    today_start_ist = ref_now.astimezone(ist).replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc)

    env_st = get_env_status_summary()
    cfg = get_effective_config()
    metrics: Dict[str, Any] = {
        "connection": env_st,
        "sent_today": 0,
        "failed_today": 0,
        "suppressed_duplicates_today": 0,
        "pending_queue": 0,
        "retry_wait_queue": 0,
        "dead_letter_total": 0,
        "last_success_at_utc": None,
        "last_error": "",
        "last_error_class": "NONE",
        "open_incidents": [],
        "config": cfg,
    }
    try:
        with SessionLocal() as db:
            today_rows = (
                db.query(NotificationOutbox)
                .filter(NotificationOutbox.created_at_utc >= today_start_utc)
                .all()
            )
            for r in today_rows:
                if r.status == "SENT":
                    metrics["sent_today"] += 1
                elif r.status in ("FAILED_PERMANENT", "DEAD_LETTER"):
                    metrics["failed_today"] += 1
                elif r.status == "SUPPRESSED_DEDUP":
                    metrics["suppressed_duplicates_today"] += 1

            metrics["pending_queue"] = db.query(NotificationOutbox).filter(NotificationOutbox.status == "PENDING").count()
            metrics["retry_wait_queue"] = db.query(NotificationOutbox).filter(NotificationOutbox.status == "RETRY_WAIT").count()
            metrics["dead_letter_total"] = db.query(NotificationOutbox).filter(NotificationOutbox.status.in_(("DEAD_LETTER", "FAILED_PERMANENT"))).count()

            last_ok = (
                db.query(NotificationOutbox)
                .filter(NotificationOutbox.status == "SENT")
                .order_by(NotificationOutbox.sent_at_utc.desc())
                .first()
            )
            if last_ok and last_ok.sent_at_utc:
                metrics["last_success_at_utc"] = last_ok.sent_at_utc.isoformat()

            last_err = (
                db.query(NotificationOutbox)
                .filter(NotificationOutbox.status.in_(("FAILED_PERMANENT", "DEAD_LETTER", "RETRY_WAIT")))
                .order_by(NotificationOutbox.updated_at_utc.desc())
                .first()
            )
            if last_err:
                metrics["last_error"] = str(last_err.last_error or "")[:240]
                metrics["last_error_class"] = str(last_err.error_class or "NONE")

            open_incs = (
                db.query(AlertIncidentState)
                .filter(AlertIncidentState.state == "OPEN")
                .order_by(AlertIncidentState.opened_at_utc.desc())
                .limit(20)
                .all()
            )
            metrics["open_incidents"] = [
                {
                    "incident_key": inc.incident_key,
                    "channel": inc.channel,
                    "category": inc.category,
                    "summary": inc.last_summary,
                    "suppressed_count": int(inc.suppressed_count or 0),
                    "opened_at_utc": inc.opened_at_utc.isoformat() if inc.opened_at_utc else None,
                }
                for inc in open_incs
            ]
    except Exception as exc:
        metrics["db_error"] = str(exc)[:160]
    return metrics


def list_outbox_items(*, status: str = "", channel: str = "", limit: int = 50) -> List[Dict[str, Any]]:
    try:
        with SessionLocal() as db:
            q = db.query(NotificationOutbox)
            if status:
                q = q.filter(NotificationOutbox.status == str(status).strip().upper())
            if channel:
                q = q.filter(NotificationOutbox.channel == str(channel).strip().upper())
            rows = (
                q.order_by(NotificationOutbox.created_at_utc.desc())
                .limit(max(1, min(100, int(limit or 50))))
                .all()
            )
            return [
                {
                    "id": int(r.id),
                    "event_id": r.event_id,
                    "channel": r.channel,
                    "category": r.category,
                    "priority": r.priority,
                    "chat_target": r.chat_target,
                    "symbol": r.symbol,
                    "trade_id": r.trade_id,
                    "title": r.title,
                    "status": r.status,
                    "attempts": int(r.attempts or 0),
                    "max_attempts": int(r.max_attempts or 5),
                    "error_class": r.error_class,
                    "last_error": r.last_error,
                    "next_retry_at_utc": r.next_retry_at_utc.isoformat() if r.next_retry_at_utc else None,
                    "sent_at_utc": r.sent_at_utc.isoformat() if r.sent_at_utc else None,
                    "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else None,
                }
                for r in rows
            ]
    except Exception as exc:
        logger.debug("[Notifier] list_outbox_items failed: %s", exc)
        return []
