"""
TradeAI PRO — Session Radar (Time-Aware Cross-Market Scanner, Paper-Only).
========================================================================
Answers one operational question for the current IST clock:
  "Which enabled markets are open / in peak liquidity right now, and what
   are the top Gatekeeper-approved paper setups (or honest STAND_DOWN)?"

Modular Worker Contracts:
  - Session Clock (`get_session_matrix`):
      Goal: DST-aware open/peak/off-peak/closed state for admin-enabled markets.
      Inputs: dt_utc, market_focus state, settings.COMMODITY_ENABLED.
      Outputs: Filtered markets[] ordered PEAK -> LIVE -> OFF_PEAK -> CLOSED.
      Constraints: Zero network I/O, <5ms, excludes disabled markets completely.
      Failure: Safe UNKNOWN status without fabricating live flags.
  - Cross-Market Ranker (`run_session_radar_scan`):
      Goal: Bounded sequential scan of active markets returning Top 3-5
            approved setups or honest STAND_DOWN + blocked reasons.
      Inputs: Enabled open markets, cached/bounded scanner providers, risk state.
      Outputs: {posture, markets, top_setups, blocked_setups, errors, ...}.
      Constraints: Render 512MB RAM friendly, cache-first Forex (Twelve Data cap),
                   excludes 15m crypto/commodity disabled signals, paper-only.
      Failure: Partial provider error degrades only that market entry.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from config import settings

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_LONDON = ZoneInfo("Europe/London")
_NEW_YORK = ZoneInfo("America/New_York")

RADAR_STATE_KEY = "session_radar:latest:v1"
QUOTA_STATE_KEY = "session_radar:quota:v1"
AUDIT_STATE_KEY = "session_radar:audit:v1"
HEALTH_STATE_KEY = "session_radar:health:v1"
TG_RETRY_STATE_KEY = "session_radar:tg_retry:v1"
SCAN_LOCK_JOB_NAME = "session_radar_scan"
AUDIT_MAX_ENTRIES = 100
TG_RETRY_MAX_ITEMS = 20
STRATEGY_VERSION = "sr-v2.0"
_GLOBAL_HOLIDAYS_PATH = Path(__file__).resolve().parents[2] / "config" / "global_market_holidays.json"
_GLOBAL_HOLIDAYS_CACHE: Optional[Dict[str, Dict[str, str]]] = None
_MISSING_HOLIDAY_YEARS_WARNED: set[int] = set()
_BAD_FRESHNESS = {"STALE", "CORRUPT", "UNAVAILABLE", "CACHED_DEGRADED"}
COOLDOWN_SEC = 60.0
MIN_RR_GATE = 1.5
MAX_TOP_SETUPS = 5
MAX_BLOCKED_SETUPS = 16
MAX_BLOCKED_PER_MARKET = 5
MAX_4H_FALLBACK_PER_MARKET = 4
MAX_ENTRY_DIST_PCT = 5.0
NSE_STALE_MAX_MIN = float(getattr(settings, "SESSION_RADAR_NSE_STALE_MINUTES", 30.0))
FX_STALE_MAX_MIN = max(60.0, 2.0 * float(getattr(settings, "FOREX_CACHE_MINUTES", 30)))

_STATUS_RANK = {"PEAK": 0, "LIVE": 1, "OFF_PEAK": 2, "CLOSED": 3, "UNKNOWN": 4}
_MARKET_ORDER = {"FOREX": 0, "COMMODITY": 1, "CRYPTO": 2, "NSE": 3}

_SCAN_LOCK = threading.Lock()
_SCAN_TRIGGER_CTX: contextvars.ContextVar[str] = contextvars.ContextVar("session_radar_trigger", default="manual")
_LAST_SCAN_MONO = 0.0
_LAST_SNAPSHOT: Optional[Dict[str, Any]] = None
_QUOTA_STATE: Dict[str, Any] = {"providers": {}, "updated_at_utc": None}
_AUDIT_LOG: List[Dict[str, Any]] = []
_HEALTH_STATE: Dict[str, Any] = {
    "last_success_utc": None,
    "last_error": "",
    "consecutive_failures": 0,
    "lock_contested_count": 0,
    "lock_status": "idle",
    "telegram_last_status": "unknown",
}
_TG_RETRY_QUEUE: List[Dict[str, Any]] = []


def reset_session_radar_state() -> None:
    """Reset in-memory cooldown, quota, audit, retry, health, and snapshot cache (for unit tests)."""
    global _LAST_SCAN_MONO, _LAST_SNAPSHOT, _QUOTA_STATE, _AUDIT_LOG, _HEALTH_STATE, _TG_RETRY_QUEUE
    with _SCAN_LOCK:
        _LAST_SCAN_MONO = 0.0
        _LAST_SNAPSHOT = None
        _QUOTA_STATE = {"providers": {}, "updated_at_utc": None}
        _AUDIT_LOG = []
        _HEALTH_STATE = {
            "last_success_utc": None,
            "last_error": "",
            "consecutive_failures": 0,
            "lock_contested_count": 0,
            "lock_status": "idle",
            "telegram_last_status": "unknown",
        }
        _TG_RETRY_QUEUE = []


_STEP_PREFIX_RE = re.compile(r"^(?:MTF Discipline Gate:\s*|SKIP\s*[—–-]\s*)", re.IGNORECASE)
_STEP_HEAD_RE = re.compile(r"^Step\s+\d+\s*\(", re.IGNORECASE)


def _strip_step_prefix(txt: str) -> str:
    """Strip 'Step N (...): ' with nested parens and internal colons like 'R:R', plus gate labels."""
    s = str(txt or "").strip()
    for _ in range(3):
        prev = s
        s = _STEP_PREFIX_RE.sub("", s).strip()
        m = _STEP_HEAD_RE.match(s)
        if m:
            depth = 0
            for idx in range(m.end() - 1, len(s)):
                ch = s[idx]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        tail = s[idx + 1:].lstrip()
                        if tail.startswith(":"):
                            s = tail[1:].strip()
                        break
        if s == prev:
            break
    return s


def _count_blocker_codes(blocked_rows: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for row in blocked_rows or ():
        for raw_rc in (row.get("reason_codes") or []):
            txt = _strip_step_prefix(str(raw_rc or ""))
            code = txt.split(":", 1)[0].split(" (", 1)[0].strip()[:48]
            if code:
                counts[code] = counts.get(code, 0) + 1
    return counts


def _persist_key(key: str, val: Any) -> None:
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state(key, val)
    except Exception as exc:
        logger.debug("[SessionRadar] runtime_state write kept in memory (%s): %s", key, exc)


def _record_scan_audit(entry: Dict[str, Any]) -> None:
    global _AUDIT_LOG
    _AUDIT_LOG.insert(0, dict(entry))
    _AUDIT_LOG = _AUDIT_LOG[:AUDIT_MAX_ENTRIES]
    _persist_key(AUDIT_STATE_KEY, {"entries": _AUDIT_LOG})


def get_scan_audit_trail() -> List[Dict[str, Any]]:
    if _AUDIT_LOG:
        return list(_AUDIT_LOG)
    try:
        from db.runtime_state import get_runtime_state

        stored = get_runtime_state(AUDIT_STATE_KEY)
        if isinstance(stored, dict) and isinstance(stored.get("entries"), list):
            return list(stored["entries"])
    except Exception:
        pass
    return []


def _update_scanner_health(**updates: Any) -> None:
    _HEALTH_STATE.update(updates)
    _persist_key(HEALTH_STATE_KEY, dict(_HEALTH_STATE))


def get_scanner_health() -> Dict[str, Any]:
    """Return read-only scanner health snapshot including lock, quota, and retry queue depth."""
    base = dict(_HEALTH_STATE)
    if not base.get("last_success_utc"):
        try:
            from db.runtime_state import get_runtime_state

            stored = get_runtime_state(HEALTH_STATE_KEY)
            if isinstance(stored, dict):
                base = {**base, **stored}
        except Exception:
            pass
    last_ok_raw = base.get("last_success_utc")
    last_ok_age_sec: Optional[float] = None
    if last_ok_raw:
        try:
            dt = datetime.fromisoformat(str(last_ok_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            last_ok_age_sec = round((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds(), 1)
        except (TypeError, ValueError):
            last_ok_age_sec = None
    return {
        **base,
        "last_success_age_sec": last_ok_age_sec,
        "tg_retry_queue_depth": len(_TG_RETRY_QUEUE),
        "provider_quota": get_provider_quota_state(),
        "paper_only": True,
    }


def _retry_fp(setup: Dict[str, Any]) -> str:
    m = str(setup.get("market") or "").upper()
    s = str(setup.get("symbol") or "").upper()
    d = str(setup.get("direction") or "").upper()
    ts = str(setup.get("scanned_at_utc") or "")[:13]
    return f"{m}:{s}:{d}:{ts}"


def enqueue_tg_retry(setups: List[Dict[str, Any]], *, tracked_ids: Optional[Dict[str, str]] = None, error: str = "") -> int:
    """Enqueue failed Telegram Session Radar setups into a bounded exponential-backoff retry queue."""
    global _TG_RETRY_QUEUE
    max_attempts = max(1, int(getattr(settings, "SESSION_RADAR_TG_RETRY_MAX", 3) or 3))
    existing_fps = {_retry_fp(item["setup"]) for item in _TG_RETRY_QUEUE if isinstance(item.get("setup"), dict)}
    now_utc = datetime.now(timezone.utc)
    added = 0
    for row in setups or ():
        if not isinstance(row, dict):
            continue
        fp = _retry_fp(row)
        if fp in existing_fps:
            continue
        if len(_TG_RETRY_QUEUE) >= TG_RETRY_MAX_ITEMS:
            break
        _TG_RETRY_QUEUE.append({
            "fp": fp,
            "setup": dict(row),
            "tracked_ids": dict(tracked_ids or {}),
            "attempts": 1,
            "max_attempts": max_attempts,
            "next_retry_utc": (now_utc + timedelta(seconds=60)).isoformat(),
            "last_error": str(error or "")[:120],
        })
        existing_fps.add(fp)
        added += 1
    if added:
        _persist_key(TG_RETRY_STATE_KEY, {"items": _TG_RETRY_QUEUE})
    return added


def drain_tg_retry_queue(
    *,
    now_utc: Optional[datetime] = None,
    send_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    dedup_minutes: int = 180,
) -> Dict[str, Any]:
    """Attempt due items from the bounded Telegram retry queue without duplicating already-sent fingerprints."""
    global _TG_RETRY_QUEUE
    if not _TG_RETRY_QUEUE:
        return {"attempted": 0, "sent": 0, "dropped": 0, "remaining": 0}
    ref_now = _ensure_utc(now_utc)
    if send_fn is None:
        from agents.notifications.telegram_alerts import send_session_radar_batch as send_fn
    keep: List[Dict[str, Any]] = []
    attempted = 0
    sent_total = 0
    dropped = 0
    for item in _TG_RETRY_QUEUE:
        due_raw = str(item.get("next_retry_utc") or "")
        try:
            due_dt = datetime.fromisoformat(due_raw.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            due_dt = ref_now
        if due_dt > ref_now:
            keep.append(item)
            continue
        attempted += 1
        try:
            res = send_fn([item["setup"]], dedup_minutes=dedup_minutes, tracked_ids=item.get("tracked_ids") or {})
            errs = list((res or {}).get("errors") or [])
            if not errs:
                sent_total += int((res or {}).get("sent") or 0)
                continue
            item["attempts"] = int(item.get("attempts") or 1) + 1
            item["last_error"] = str(errs[0])[:120]
        except Exception as exc:
            item["attempts"] = int(item.get("attempts") or 1) + 1
            item["last_error"] = str(exc)[:120]
        if item["attempts"] >= int(item.get("max_attempts") or 3):
            dropped += 1
            continue
        backoff_sec = 60 * (3 ** max(0, item["attempts"] - 1))
        item["next_retry_utc"] = (ref_now + timedelta(seconds=backoff_sec)).isoformat()
        keep.append(item)
    _TG_RETRY_QUEUE = keep
    _persist_key(TG_RETRY_STATE_KEY, {"items": _TG_RETRY_QUEUE})
    return {"attempted": attempted, "sent": sent_total, "dropped": dropped, "remaining": len(_TG_RETRY_QUEUE)}


def _load_global_market_holidays() -> Dict[str, Dict[str, str]]:
    global _GLOBAL_HOLIDAYS_CACHE
    if _GLOBAL_HOLIDAYS_CACHE is not None:
        return _GLOBAL_HOLIDAYS_CACHE
    try:
        raw = json.loads(_GLOBAL_HOLIDAYS_PATH.read_text(encoding="utf-8"))
        years = raw.get("years") if isinstance(raw, dict) else {}
        _GLOBAL_HOLIDAYS_CACHE = years if isinstance(years, dict) else {}
    except Exception as exc:
        logger.warning("[SessionRadar] Failed to load global_market_holidays.json: %s", exc)
        _GLOBAL_HOLIDAYS_CACHE = {}
    return _GLOBAL_HOLIDAYS_CACHE


def _is_global_market_holiday(ny_date: date) -> tuple[bool, str]:
    """Return (is_holiday, name) for major global FX/COMEX closures; fail-safe if year missing."""
    years = _load_global_market_holidays()
    yr_key = str(ny_date.year)
    if yr_key not in years:
        if ny_date.year not in _MISSING_HOLIDAY_YEARS_WARNED:
            _MISSING_HOLIDAY_YEARS_WARNED.add(ny_date.year)
            logger.warning("[SessionRadar] global_market_holidays.json missing year %s (failing open)", yr_key)
        return False, ""
    day_map = years.get(yr_key) or {}
    iso_d = ny_date.isoformat()
    name = day_map.get(iso_d)
    if name:
        return True, str(name)
    return False, ""


def _persist_quota_state(state: Dict[str, Any]) -> None:
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state(QUOTA_STATE_KEY, state)
    except Exception as exc:
        logger.debug("[SessionRadar] quota state write kept in memory: %s", exc)


def _record_provider_status(
    market_key: str,
    *,
    status: str,
    source: str = "",
    error: str = "",
    degraded_fallback: bool = False,
    quota_note: Optional[Dict[str, Any]] = None,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    providers = _QUOTA_STATE.setdefault("providers", {})
    prev = dict(providers.get(market_key) or {})
    is_err = status in ("ERROR", "HTTP_451", "YAHOO_ERROR", "RATE_LIMIT")
    is_451 = status == "HTTP_451" or "451" in error
    entry: Dict[str, Any] = {
        "status": "HTTP_451" if is_451 else status,
        "source": source or prev.get("source") or "",
        "degraded_fallback": bool(degraded_fallback),
        "last_checked_utc": now_iso,
        "last_error": str(error or "")[:160],
        "error_count": int(prev.get("error_count") or 0) + (1 if is_err else 0),
        "http_451_count": int(prev.get("http_451_count") or 0) + (1 if is_451 else 0),
        "yahoo_error_count": int(prev.get("yahoo_error_count") or 0) + (1 if status == "YAHOO_ERROR" else 0),
    }
    if not is_err and not degraded_fallback:
        entry["last_ok_utc"] = now_iso
    elif prev.get("last_ok_utc"):
        entry["last_ok_utc"] = prev["last_ok_utc"]
    if quota_note is not None:
        entry["quota"] = dict(quota_note)
    elif prev.get("quota"):
        entry["quota"] = prev["quota"]
    providers[market_key] = entry
    _QUOTA_STATE["updated_at_utc"] = now_iso
    _persist_quota_state(_QUOTA_STATE)


def get_provider_quota_state() -> Dict[str, Any]:
    """Return in-memory/persisted provider outage & quota snapshot (read-only)."""
    providers = dict(_QUOTA_STATE.get("providers") or {})
    if not providers:
        try:
            from db.runtime_state import get_runtime_state

            stored = get_runtime_state(QUOTA_STATE_KEY)
            if isinstance(stored, dict):
                return stored
        except Exception:
            pass
    return {"providers": providers, "updated_at_utc": _QUOTA_STATE.get("updated_at_utc")}


def _validate_row_data_quality(
    s: Dict[str, Any],
    market_key: str,
    *,
    freshness_override: Optional[str] = None,
    age_min_override: Optional[float] = None,
    source_ts_override: Optional[str] = None,
    degraded_fallback: bool = False,
) -> tuple[bool, str, List[str], Optional[str], Dict[str, Any]]:
    """Validate candle/quote quality envelope & OHLC sanity before allowing approval."""
    dq = s.get("data_quality") if isinstance(s.get("data_quality"), dict) else {}
    raw_fresh = (
        freshness_override
        or dq.get("freshness_status")
        or dq.get("freshness")
        or ("UNAVAILABLE" if s.get("status") == "unavailable" else "DELAYED")
    )
    fresh = str(raw_fresh).strip().upper()
    if degraded_fallback and fresh not in ("STALE", "CORRUPT", "UNAVAILABLE"):
        fresh = "CACHED_DEGRADED"

    blockers: List[str] = []
    warnings: List[str] = []
    block_flag = bool(dq.get("block_trading") is True)
    ooo_cnt = int(dq.get("out_of_order_count") or 0)
    dup_cnt = int(dq.get("duplicate_count") or 0)
    miss_cnt = int(dq.get("missing_bars_estimate") or 0)

    if fresh in _BAD_FRESHNESS:
        blockers.append(f"DATA_{fresh}" if not fresh.startswith("DATA_") else fresh)
    elif block_flag:
        blockers.append("DATA_BLOCKED")
    if ooo_cnt > 0:
        blockers.append(f"DATA_OUT_OF_ORDER ({ooo_cnt})")
    if dup_cnt > 0:
        blockers.append(f"DATA_DUPLICATE_BARS ({dup_cnt})")
    if miss_cnt >= 3:
        blockers.append(f"DATA_MISSING_BARS ({miss_cnt})")
    elif miss_cnt > 0:
        warnings.append(f"missing_bars:{miss_cnt}")

    # OHLC integrity check when OHLC fields are provided on the row or nested `ohlc`/`last_bar`
    ohlc = s.get("ohlc") if isinstance(s.get("ohlc"), dict) else (s.get("last_bar") if isinstance(s.get("last_bar"), dict) else s)
    o_v = _safe_float(ohlc.get("open"))
    h_v = _safe_float(ohlc.get("high"))
    l_v = _safe_float(ohlc.get("low"))
    c_v = _safe_float(ohlc.get("close"))
    if any(v is not None for v in (o_v, h_v, l_v, c_v)):
        if any(v is not None and v <= 0 for v in (o_v, h_v, l_v, c_v)):
            blockers.append("OHLC_INVALID (non-positive)")
        elif h_v is not None and l_v is not None and h_v < l_v:
            blockers.append("OHLC_INVALID (high<low)")
        elif None not in (o_v, h_v, l_v, c_v):
            if l_v > min(o_v, c_v) or h_v < max(o_v, c_v):
                blockers.append("OHLC_INVALID (oc_outside_hl)")

    # Basic price-level sanity if entry/sl/tp1 present
    for key in ("entry", "entry_price", "sl", "stop_loss", "tp1", "target_price"):
        if key in s and s.get(key) is not None:
            pv = _safe_float(s.get(key))
            if pv is None or pv <= 0:
                if "OHLC_INVALID (bad_level)" not in blockers:
                    blockers.append("OHLC_INVALID (bad_level)")

    src_ts = (
        source_ts_override
        or dq.get("exchange_timestamp")
        or s.get("bar_timestamp")
        or s.get("updated_at")
        or s.get("timestamp")
    )
    src_ts_str = str(src_ts) if src_ts else None
    quote_age_s = _safe_float(dq.get("quote_age_seconds"))
    if quote_age_s is None and age_min_override is not None:
        quote_age_s = round(float(age_min_override) * 60.0, 1)

    summary: Dict[str, Any] = {
        "market": market_key,
        "freshness": fresh,
        "block_trading": bool(blockers) or block_flag,
        "out_of_order_count": ooo_cnt,
        "duplicate_count": dup_cnt,
        "missing_bars_estimate": miss_cnt,
        "quote_age_seconds": quote_age_s,
        "quality_pct": _safe_float(dq.get("quality_pct")),
        "warnings": warnings,
    }
    return (len(blockers) == 0), fresh, blockers, src_ts_str, summary


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _in_range(t: dtime, start: dtime, end: dtime) -> bool:
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def _safe_float(val: Any) -> Optional[float]:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return n


def _extract_focus_visibility(
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    from agents.execution.market_control import get_market_focus_state, is_market_enabled

    if focus_state is None:
        try:
            focus_state = get_market_focus_state()
        except Exception as exc:
            logger.warning("[SessionRadar] market_focus read failed: %s", exc)
            focus_state = {
                "active_focus": "all",
                "nse_enabled": True,
                "crypto_enabled": True,
                "forex_enabled": True,
            }

    active_focus = str(focus_state.get("active_focus") or "all").strip().lower()
    if active_focus not in ("nse", "crypto", "forex", "all"):
        active_focus = "all"

    nse_on = is_market_enabled("NSE", focus_state)
    crypto_on = is_market_enabled("CRYPTO", focus_state)
    forex_on = is_market_enabled("FOREX", focus_state)
    if commodity_enabled is None:
        commodity_on = is_market_enabled("COMMODITY", focus_state)
    else:
        commodity_on = bool(commodity_enabled) and bool(focus_state.get("commodity_enabled", True)) and active_focus == "all"

    return {
        "active_focus": active_focus,
        "nse": nse_on,
        "crypto": crypto_on,
        "forex": forex_on,
        "commodity": commodity_on,
    }


def _dst_overlap_flags(now_utc: datetime) -> Dict[str, Any]:
    """Compute DST-aware London & New York trading-session booleans."""
    now_ist = now_utc.astimezone(_IST)
    now_lon = now_utc.astimezone(_LONDON)
    now_ny = now_utc.astimezone(_NEW_YORK)

    lon_weekday = now_lon.weekday() < 5
    ny_weekday = now_ny.weekday() < 5
    ist_weekday = now_ist.weekday() < 5

    # Weekend + major full-day holiday closure mirrors global FX/COMEX (Sat closed; Sun closed until 17:00 NY).
    global_holiday, global_holiday_name = _is_global_market_holiday(now_ny.date())
    global_open = (not global_holiday) and (now_ny.weekday() < 5 or (now_ny.weekday() == 6 and now_ny.hour >= 17))
    # Specifically London core & NY core only on non-holiday local weekdays.
    lon_t = dtime(now_lon.hour, now_lon.minute)
    ny_t = dtime(now_ny.hour, now_ny.minute)
    ist_t = dtime(now_ist.hour, now_ist.minute)

    london_fx = (not global_holiday) and lon_weekday and _in_range(lon_t, dtime(8, 0), dtime(16, 30))
    ny_fx = (not global_holiday) and ny_weekday and _in_range(ny_t, dtime(8, 0), dtime(17, 0))
    asian_fx = global_open and _in_range(ist_t, dtime(5, 30), dtime(14, 30))
    ny_comex = (not global_holiday) and ny_weekday and _in_range(ny_t, dtime(8, 20), dtime(17, 0))
    nse_inr_fx = (not global_holiday) and ist_weekday and _in_range(ist_t, dtime(9, 0), dtime(17, 0))

    return {
        "now_ist": now_ist,
        "now_lon": now_lon,
        "now_ny": now_ny,
        "global_holiday": global_holiday,
        "global_holiday_name": global_holiday_name,
        "global_open": global_open,
        "london_fx": london_fx,
        "ny_fx": ny_fx,
        "asian_fx": asian_fx,
        "ny_comex": ny_comex,
        "nse_inr_fx": nse_inr_fx,
    }


def _next_local_time_ist(target_tz: ZoneInfo, hh: int, mm: int, ref_utc: datetime) -> str:
    local_now = ref_utc.astimezone(target_tz)
    cand = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= local_now:
        from datetime import timedelta

        cand = cand + timedelta(days=1)
    while cand.weekday() >= 5:
        from datetime import timedelta

        cand = cand + timedelta(days=1)
    return cand.astimezone(_IST).strftime("%a %H:%M IST")


def _match_cached_event_caution(market_key: str, now_utc: datetime) -> Dict[str, Any]:
    """Read-only lookup of already-cached high-impact macro events (zero HTTP I/O)."""
    try:
        from agents.market_intelligence.economic_calendar import get_cached_live_events

        events, src = get_cached_live_events()
    except Exception:
        return {"status": "UNAVAILABLE", "title": None, "impact": None, "starts_in_min": None}
    if not events or src == "DATA_UNAVAILABLE":
        return {"status": "UNAVAILABLE", "title": None, "impact": None, "starts_in_min": None}

    mkt_aliases = {
        "FOREX": {"FOREX", "ALL"},
        "CRYPTO": {"CRYPTO", "ALL"},
        "COMMODITY": {"COMMODITY", "ALL"},
        "NSE": {"NSE", "NSE_EQUITY", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS", "ALL"},
    }.get(market_key, {market_key, "ALL"})

    best: Optional[Dict[str, Any]] = None
    best_abs = 1e9
    for ev in events:
        imp = str(getattr(ev, "impact", "") or "").upper()
        if imp not in ("HIGH_IMPACT", "CRITICAL"):
            continue
        ev_mkts = {str(x).upper() for x in (getattr(ev, "markets", None) or [])}
        if not (ev_mkts & mkt_aliases):
            continue
        raw_ts = str(getattr(ev, "timestamp_utc", "") or "").replace("Z", "+00:00")
        try:
            ev_dt = datetime.fromisoformat(raw_ts)
            if ev_dt.tzinfo is None:
                ev_dt = ev_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        diff_min = (ev_dt - now_utc).total_seconds() / 60.0
        pre_w = float(getattr(ev, "pre_window_min", 30) or 30)
        post_w = float(getattr(ev, "post_window_min", 30) or 30)
        if -post_w <= diff_min <= pre_w and abs(diff_min) < best_abs:
            best_abs = abs(diff_min)
            strict_blk = bool(getattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", True))
            ev_status = "EVENT_BLACKOUT" if (imp == "CRITICAL" and strict_blk) else "EVENT_CAUTION"
            best = {
                "status": ev_status,
                "title": str(getattr(ev, "title", "") or "High-impact event")[:80],
                "impact": imp,
                "starts_in_min": int(round(diff_min)),
            }
    return best or {"status": "CLEAR", "title": None, "impact": None, "starts_in_min": None}


def get_session_matrix(
    dt_utc: Optional[datetime] = None,
    *,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Build DST-aware session status for all admin-enabled markets.
    Disabled markets (e.g. NSE when admin turns nse_enabled=False) are omitted completely.
    """
    now_utc = _ensure_utc(dt_utc)
    vis = _extract_focus_visibility(focus_state=focus_state, commodity_enabled=commodity_enabled)
    flags = _dst_overlap_flags(now_utc)
    now_ist: datetime = flags["now_ist"]

    markets: List[Dict[str, Any]] = []

    if vis["forex"]:
        if flags["global_holiday"]:
            fx_status, fx_label, fx_pairs = "CLOSED", f"Global FX Closed ({flags['global_holiday_name']})", []
            fx_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
        elif not flags["global_open"]:
            fx_status, fx_label, fx_pairs = "CLOSED", "Global FX Closed (Weekend)", []
            fx_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
        elif flags["london_fx"] and flags["ny_fx"]:
            fx_status = "PEAK"
            fx_label = "London + NY Overlap (Peak Liquidity)"
            fx_pairs = ["EUR/USD", "GBP/USD", "USD/CAD"]
            fx_next = f"Overlap ends {_next_local_time_ist(_LONDON, 16, 30, now_utc)}"
        elif flags["london_fx"]:
            fx_status = "LIVE"
            fx_label = "London Session Active"
            fx_pairs = ["EUR/USD", "GBP/USD"]
            fx_next = f"NY overlap {_next_local_time_ist(_NEW_YORK, 8, 0, now_utc)}"
        elif flags["ny_fx"]:
            fx_status = "LIVE"
            fx_label = "New York Session Active"
            fx_pairs = ["EUR/USD", "USD/CAD", "GBP/USD"]
            fx_next = f"NY ends {_next_local_time_ist(_NEW_YORK, 17, 0, now_utc)}"
        elif flags["asian_fx"]:
            fx_status = "OFF_PEAK"
            fx_label = "Asian Session (Lower Volatility)"
            fx_pairs = ["USD/JPY", "AUD/USD"]
            fx_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"
        else:
            fx_status = "OFF_PEAK"
            fx_label = "Global FX Rollover / Transition"
            fx_pairs = ["USD/JPY", "EUR/USD"]
            fx_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"

        inr_note = "INR pairs active (09:00–17:00 IST)" if flags["nse_inr_fx"] else "INR pairs closed (17:00 IST)"
        markets.append({
            "market": "FOREX",
            "label": "Forex",
            "status": fx_status,
            "is_open": flags["global_open"],
            "session_label": fx_label,
            "sub_note": inr_note,
            "best_symbols": fx_pairs,
            "default_timeframes": ["1h", "4h"],
            "next_transition": fx_next,
            "data_source": "Yahoo v8 / Twelve Data (cache-first)",
            "data_delay_note": "Paper-only · zero live broker · free API quota protected",
            "target_tab": "forex",
            "target_url": "/#forex",
        })

    if vis["commodity"]:
        try:
            from agents.data_ingestion.commodity_fetcher import get_mcx_session_status

            mcx = get_mcx_session_status(now_ist)
        except Exception as exc:
            logger.debug("[SessionRadar] MCX status unavailable: %s", exc)
            mcx = {"is_open": False, "label": "MCX Ref Unavailable"}

        if flags["global_holiday"]:
            c_status, c_label, c_syms = "CLOSED", f"COMEX / LBMA Closed ({flags['global_holiday_name']})", []
            c_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
            c_is_open = False
        elif not flags["global_open"]:
            c_status, c_label, c_syms = "CLOSED", "COMEX / LBMA Closed (Weekend)", []
            c_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
            c_is_open = bool(mcx.get("is_open"))
        elif flags["london_fx"] and flags["ny_comex"]:
            c_status = "PEAK"
            c_label = "London + COMEX Overlap (Peak)"
            c_syms = ["GOLD", "SILVER", "CRUDEOIL"]
            c_next = f"Overlap ends {_next_local_time_ist(_LONDON, 16, 30, now_utc)}"
            c_is_open = True
        elif flags["ny_comex"]:
            c_status = "LIVE"
            c_label = "NY / COMEX Session Active"
            c_syms = ["GOLD", "CRUDEOIL", "NATURALGAS"]
            c_next = f"COMEX closes {_next_local_time_ist(_NEW_YORK, 17, 0, now_utc)}"
            c_is_open = True
        elif flags["london_fx"]:
            c_status = "LIVE"
            c_label = "London Bullion Session Active"
            c_syms = ["GOLD", "SILVER", "BRENT"]
            c_next = f"COMEX overlap {_next_local_time_ist(_NEW_YORK, 8, 20, now_utc)}"
            c_is_open = True
        elif mcx.get("is_open"):
            c_status = "LIVE"
            c_label = "MCX Session Active (Ref)"
            c_syms = ["GOLD", "SILVER", "CRUDEOIL"]
            c_next = "MCX closes 23:30 IST (ref)"
            c_is_open = True
        else:
            c_status = "OFF_PEAK"
            c_label = "Asia / Globex Off-Peak"
            c_syms = ["GOLD", "CRUDEOIL"]
            c_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"
            c_is_open = bool(flags["global_open"])

        markets.append({
            "market": "COMMODITY",
            "label": "Commodities",
            "status": c_status,
            "is_open": c_is_open,
            "session_label": c_label,
            "sub_note": str(mcx.get("label") or "MCX ref hours"),
            "best_symbols": c_syms,
            "default_timeframes": ["1h", "4h"],
            "next_transition": c_next,
            "data_source": "Yahoo COMEX/NYMEX Proxy",
            "data_delay_note": "Delayed ~10–15m proxy · MCX parity excludes duty/GST/basis",
            "target_tab": "commodity",
            "target_url": "/#commodity",
        })

    if vis["crypto"]:
        if flags["london_fx"] and flags["ny_fx"]:
            cr_status = "PEAK"
            cr_label = "24/7 Live · EU+US Overlap Flow"
        else:
            cr_status = "LIVE"
            cr_label = "24/7 Live Spot Structure"
        markets.append({
            "market": "CRYPTO",
            "label": "Crypto",
            "status": cr_status,
            "is_open": True,
            "session_label": cr_label,
            "sub_note": "15m auto OFF · min 30m (maker) · focus 1H / 4H",
            "best_symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
            "default_timeframes": ["30m", "1h", "4h"],
            "next_transition": "Always open (24/7)",
            "data_source": "Binance Spot / MTF Gatekeeper",
            "data_delay_note": "Paper-only · perp/Delta wicks differ",
            "target_tab": "crypto",
            "target_url": "/crypto",
        })

    if vis["nse"]:
        try:
            from agents.execution.market_control import is_nse_activity_window_active

            nse_open, nse_reason = is_nse_activity_window_active(now_ist)
        except Exception as exc:
            logger.debug("[SessionRadar] NSE activity check failed: %s", exc)
            nse_open, nse_reason = False, "Schedule unavailable"

        ist_t = dtime(now_ist.hour, now_ist.minute)
        if nse_open:
            is_peak_nse = _in_range(ist_t, dtime(9, 15), dtime(11, 0)) or _in_range(ist_t, dtime(14, 0), dtime(15, 30))
            n_status = "PEAK" if is_peak_nse else "LIVE"
            n_label = "NSE Open (Peak Opening/Closing Flow)" if is_peak_nse else "NSE Cash Session Live"
            n_next = "Closes 15:30 IST"
        else:
            n_status = "CLOSED"
            n_label = "NSE Closed · EOD Swing View"
            n_next = f"Opens {_next_local_time_ist(_IST, 9, 15, now_utc)}"

        markets.append({
            "market": "NSE",
            "label": "NSE Equities",
            "status": n_status,
            "is_open": bool(nse_open),
            "session_label": n_label,
            "sub_note": str(nse_reason or "09:15–15:30 IST Mon–Fri"),
            "best_symbols": ["NIFTY 50", "BANKNIFTY", "RELIANCE"],
            "default_timeframes": ["1d", "swing"],
            "next_transition": n_next,
            "data_source": "NSE Cached Intelligence",
            "data_delay_note": "Delayed ~15m Yahoo fallback when live feed inactive",
            "target_tab": "overview",
            "target_url": "/#screener",
        })

    for m in markets:
        m["event_risk"] = _match_cached_event_caution(m["market"], now_utc)
    markets.sort(key=lambda m: (_STATUS_RANK.get(m["status"], 9), _MARKET_ORDER.get(m["market"], 9)))
    return {
        "as_of_utc": now_utc.isoformat(),
        "as_of_ist": now_ist.strftime("%d %b %Y, %H:%M IST"),
        "ist_clock": now_ist.strftime("%H:%M IST"),
        "active_focus": vis["active_focus"],
        "visibility": {k: vis[k] for k in ("forex", "commodity", "crypto", "nse")},
        "markets": markets,
    }


def _filter_snapshot_by_visibility(
    snapshot: Dict[str, Any],
    matrix: Dict[str, Any],
) -> Dict[str, Any]:
    """Ensure cached rows for admin-disabled markets disappear immediately."""
    allowed = {m["market"] for m in matrix.get("markets", [])}
    top = [r for r in (snapshot.get("top_setups") or []) if r.get("market") in allowed]
    blocked = [r for r in (snapshot.get("blocked_setups") or []) if r.get("market") in allowed]
    errors = {k: v for k, v in (snapshot.get("errors") or {}).items() if k in allowed}
    mkt_sum = [m for m in (snapshot.get("market_summary") or []) if m.get("market") in allowed]
    pq_raw = snapshot.get("provider_quota") if isinstance(snapshot.get("provider_quota"), dict) else {}
    pq_filtered = {
        "providers": {k: v for k, v in (pq_raw.get("providers") or {}).items() if k in allowed},
        "updated_at_utc": pq_raw.get("updated_at_utc"),
    }
    posture = "ACTIONABLE" if top else ("STAND_DOWN" if snapshot.get("scanned_at_utc") else "IDLE")
    return {
        **matrix,
        "posture": posture,
        "paper_only": True,
        "scanned_at_utc": snapshot.get("scanned_at_utc"),
        "scanned_at_ist": snapshot.get("scanned_at_ist"),
        "top_setups": top[:MAX_TOP_SETUPS],
        "blocked_setups": blocked[:MAX_BLOCKED_SETUPS],
        "market_summary": mkt_sum,
        "errors": errors,
        "provider_quota": pq_filtered,
        "summary": {
            "enabled_markets": len(matrix.get("markets", [])),
            "open_markets": sum(1 for m in matrix.get("markets", []) if m.get("is_open")),
            "actionable_count": len(top[:MAX_TOP_SETUPS]),
            "blocked_count": len(blocked),
        },
        "cooldown_remaining_sec": _cooldown_remaining(),
        "throttled": False,
    }


def _cooldown_remaining() -> int:
    if _LAST_SCAN_MONO <= 0:
        return 0
    rem = COOLDOWN_SEC - (time.monotonic() - _LAST_SCAN_MONO)
    return int(round(rem)) if rem > 0 else 0


def _load_persisted_snapshot() -> Optional[Dict[str, Any]]:
    if _LAST_SNAPSHOT is not None:
        return _LAST_SNAPSHOT
    try:
        from db.runtime_state import get_runtime_state

        snap = get_runtime_state(RADAR_STATE_KEY)
        if isinstance(snap, dict):
            return snap
    except Exception as exc:
        logger.debug("[SessionRadar] runtime_state read skipped: %s", exc)
    return None


def _persist_snapshot(snapshot: Dict[str, Any]) -> None:
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state(RADAR_STATE_KEY, snapshot)
    except Exception as exc:
        logger.warning("[SessionRadar] runtime_state write skipped: %s", exc)


_VALID_MARKET_REGIMES = {
    "TRENDING", "RANGING", "CHOPPY", "HIGH_VOLATILITY", "LOW_VOLATILITY", "BREAKOUT", "EVENT_DRIVEN",
}


def _evaluate_row_cost_gate(
    market_key: str,
    symbol: str,
    direction: str,
    entry: Optional[float],
    sl: Optional[float],
    tp1: Optional[float],
    tp2: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Reuse signal_lifecycle.compute_cost_assessment as the single cost-R / net-R:R source."""
    if direction not in ("LONG", "SHORT") or entry is None or sl is None or tp1 is None:
        return None
    if entry <= 0 or sl <= 0 or tp1 <= 0:
        return None
    if (direction == "LONG" and not (sl < entry < tp1)) or (direction == "SHORT" and not (tp1 < entry < sl)):
        return None
    try:
        from agents.execution.signal_lifecycle import compute_cost_assessment

        max_cr = float(getattr(settings, "SESSION_RADAR_MAX_COST_R", 0.20) or 0.20)
        res = compute_cost_assessment(
            symbol, market_key, direction, float(entry), float(sl), float(tp1), tp2,
            max_cost_r=max_cr,
            min_net_rr=MIN_RR_GATE,
        )
        return {
            "cost_r": res.get("full_cost_r"),
            "cost_r_fee_only": res.get("fee_only_cost_r"),
            "net_rr": res.get("expected_net_rr"),
            "gross_rr": res.get("expected_gross_rr"),
            "fee_bps": res.get("fee_bps_rt"),
            "spread_bps": res.get("spread_bps_rt"),
            "slippage_bps": res.get("slippage_bps_rt"),
            "full_cost_bps": res.get("full_cost_bps_rt"),
            "cost_status": res.get("cost_status"),
            "warnings": list(res.get("cost_warnings") or []),
            "blocked": str(res.get("cost_status") or "OK") != "OK",
        }
    except Exception as exc:
        logger.debug("[SessionRadar] cost gate skipped for %s/%s: %s", market_key, symbol, exc)
        return None


def _extract_market_intel(
    s: Dict[str, Any],
    *,
    entry: Optional[float],
    ltp_ref: Optional[float],
    rs: Optional[Dict[str, Any]] = None,
    active: Optional[Dict[str, Any]] = None,
    dyn: Optional[Dict[str, Any]] = None,
    cost_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract strictly data-backed market intelligence metadata (never fabricates missing fields)."""
    rs = rs if isinstance(rs, dict) else {}
    active = active if isinstance(active, dict) else {}
    dyn = dyn if isinstance(dyn, dict) else {}
    ltf = s.get("ltf_15m") if isinstance(s.get("ltf_15m"), dict) else {}
    htf = s.get("htf") if isinstance(s.get("htf"), dict) else {}
    h1 = s.get("h1") if isinstance(s.get("h1"), dict) else {}
    mc = s.get("mtf_conflict") if isinstance(s.get("mtf_conflict"), dict) else {}
    ind = s.get("indicators") if isinstance(s.get("indicators"), dict) else {}
    reg_u = s.get("regime_unified") if isinstance(s.get("regime_unified"), dict) else {}

    raw_reg = str(reg_u.get("regime") or s.get("regime") or "").strip().upper()
    regime = raw_reg if raw_reg in _VALID_MARKET_REGIMES else "UNKNOWN"

    atr = _safe_float(rs.get("atr") or active.get("atr") or dyn.get("atr") or ind.get("atr") or s.get("atr"))
    ref_px = entry if (entry is not None and entry > 0) else ltp_ref
    atr_pct = round((atr / ref_px) * 100.0, 3) if (atr is not None and atr > 0 and ref_px is not None and ref_px > 0) else _safe_float(s.get("atr_pct"))
    rel_vol = _safe_float(ltf.get("volume_ratio") or s.get("rel_volume") or s.get("volume_ratio"))

    vwap_val = _safe_float(ltf.get("vwap") or s.get("vwap"))
    vwap_ctx: Optional[str] = None
    if vwap_val is not None and vwap_val > 0 and ref_px is not None and ref_px > 0:
        diff_pct = (ref_px - vwap_val) / vwap_val * 100.0
        if diff_pct > 0.15:
            vwap_ctx = "ABOVE_VWAP"
        elif diff_pct < -0.15:
            vwap_ctx = "BELOW_VWAP"
        else:
            vwap_ctx = "NEAR_VWAP"

    spread_bps = _safe_float(s.get("spread_bps_est") or s.get("spread_bps"))
    if spread_bps is None and isinstance(cost_info, dict):
        spread_bps = _safe_float(cost_info.get("spread_bps"))

    mtf_conf: Optional[Dict[str, Any]] = None
    if any(k in (htf, h1, ltf, mc) for k in ("htf_trend", "trend", "market_structure", "hard_conflict")) or htf or h1 or mc:
        mtf_conf = {
            "htf_1d": htf.get("htf_trend") or s.get("daily_trend"),
            "htf_4h": h1.get("trend") or None,
            "market_structure": ltf.get("market_structure") or None,
            "hard_conflict": bool(mc.get("hard_conflict")) if "hard_conflict" in mc else None,
        }
    elif s.get("daily_trend"):
        mtf_conf = {"htf_1d": s.get("daily_trend"), "htf_4h": None, "market_structure": None, "hard_conflict": None}

    xm = s.get("cross_market") if isinstance(s.get("cross_market"), dict) else None
    q_score = _safe_float(s.get("quality_score") or s.get("composite_score") or s.get("strength_score"))
    return {
        "regime": regime,
        "atr": round(atr, 6) if (atr is not None and atr > 0) else None,
        "atr_pct": atr_pct,
        "rel_volume": round(rel_vol, 2) if rel_vol is not None else None,
        "vwap_context": vwap_ctx,
        "spread_bps": round(spread_bps, 2) if spread_bps is not None else None,
        "mtf_confluence": mtf_conf,
        "cross_market": xm,
        "quality_score": round(q_score, 1) if q_score is not None else None,
    }


def _per_market_open_cap(market_key: str) -> int:
    mk = str(market_key or "").strip().upper()
    mapping = {
        "CRYPTO": getattr(settings, "SESSION_RADAR_MAX_OPEN_CRYPTO", 3),
        "FOREX": getattr(settings, "SESSION_RADAR_MAX_OPEN_FOREX", 2),
        "COMMODITY": getattr(settings, "SESSION_RADAR_MAX_OPEN_COMMODITY", 2),
        "NSE": getattr(settings, "SESSION_RADAR_MAX_OPEN_NSE", 3),
    }
    return max(1, int(mapping.get(mk, 2)))


_FX_SERVICE_SINGLETON: Optional[Any] = None


def _resolve_quote_currency(symbol: str, market: str) -> str:
    mkt = str(market or "").strip().upper()
    sym = str(symbol or "").strip().upper()
    if mkt == "NSE" or sym.endswith(".NS"):
        return "INR"
    if mkt == "FOREX":
        if "/" in sym:
            parts = sym.split("/", 1)
            if len(parts[1]) == 3 and parts[1].isalpha():
                return parts[1]
        clean = sym.replace("_", "").replace("-", "")
        if len(clean) == 6 and clean.isalpha():
            return clean[3:]
        return "USD"
    if mkt == "CRYPTO":
        for suffix in ("USDT", "USDC", "FDUSD", "BUSD", "USD"):
            if sym.endswith(suffix):
                return "USDT" if suffix == "USDT" else "USD"
        return "USD"
    if mkt == "COMMODITY":
        return "USD"
    return "INR"


def _resolve_fx_to_inr(quote_ccy: str) -> Optional[float]:
    """Return verified FX rate quote_ccy -> INR, or None when unavailable (never accepts hardcoded fallback)."""
    global _FX_SERVICE_SINGLETON
    ccy = str(quote_ccy or "INR").strip().upper()
    if ccy == "INR":
        return 1.0
    try:
        from agents.execution.currency import FXRateService

        if _FX_SERVICE_SINGLETON is None:
            _FX_SERVICE_SINGLETON = FXRateService()
        rec = _FX_SERVICE_SINGLETON.get_fx_rate(ccy, "INR", allow_stale=True)
        src = str(getattr(rec, "source", "") or "").upper()
        if "CONFIG_FALLBACK_DEFAULT" in src:
            logger.debug("[SessionRadar] Skipping hardcoded FX fallback for %s/INR", ccy)
            return None
        rate = float(rec.rate)
        return rate if rate > 0 else None
    except Exception as exc:
        logger.debug("[SessionRadar] FX lookup unavailable for %s/INR: %s", ccy, exc)
        return None


def _compute_paper_risk_sizing(
    entry: Optional[float],
    sl: Optional[float],
    *,
    capital_inr: float,
    risk_pct: float,
    size_multiplier: float = 1.0,
    market: str = "NSE",
    symbol: str = "",
    fx_rate_to_inr: Optional[float] = None,
) -> tuple[Optional[float], float]:
    """Return (suggested_qty_units, risk_inr) with Decimal INR quote-currency conversion.

    Returns (None, risk_inr) if a non-INR quote currency lacks a verified FX rate
    so INR risk is never divided directly by USD/JPY SL distance.
    """
    from decimal import Decimal
    from agents.execution.currency import quantize_inr, to_decimal

    if entry is None or sl is None or entry <= 0 or sl <= 0 or capital_inr <= 0 or risk_pct <= 0 or size_multiplier <= 0:
        return 0.0, 0.0
    dist = abs(to_decimal(entry) - to_decimal(sl))
    if dist <= 0:
        return 0.0, 0.0
    risk_inr_d = quantize_inr(to_decimal(capital_inr) * to_decimal(risk_pct) * to_decimal(size_multiplier) / to_decimal(100))
    quote_ccy = _resolve_quote_currency(symbol, market)
    if quote_ccy == "INR":
        fx_val: Optional[float] = 1.0
    elif fx_rate_to_inr is not None and fx_rate_to_inr > 0:
        fx_val = float(fx_rate_to_inr)
    else:
        fx_val = _resolve_fx_to_inr(quote_ccy)
    if fx_val is None or fx_val <= 0:
        return None, float(risk_inr_d)
    dist_inr_d = dist * to_decimal(fx_val)
    if dist_inr_d <= Decimal("0"):
        return None, float(risk_inr_d)
    qty = float((risk_inr_d / dist_inr_d).quantize(to_decimal("0.0001")))
    return qty, float(risk_inr_d)


def _build_risk_gate_summary(risk_state: Optional[Dict[str, Any]] = None, *, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    rs = risk_state if isinstance(risk_state, dict) else {}
    try:
        max_losses = int(rs.get("max_consecutive_losses") or getattr(settings, "MAX_CONSECUTIVE_LOSSES", 3) or 3)
    except (TypeError, ValueError):
        max_losses = 3
    try:
        engine_consec = int(rs.get("consecutive_losses_today") if rs.get("consecutive_losses_today") is not None else (rs.get("consecutive_losses") or 0))
    except (TypeError, ValueError):
        engine_consec = 0
    if "radar_consecutive_losses" in rs and rs.get("radar_consecutive_losses") is not None:
        try:
            radar_consec = int(rs.get("radar_consecutive_losses") or 0)
        except (TypeError, ValueError):
            radar_consec = 0
    else:
        try:
            from agents.execution.signal_lifecycle import count_today_radar_consecutive_losses

            radar_consec = int(count_today_radar_consecutive_losses(now_utc=now_utc) or 0)
        except Exception:
            radar_consec = 0
    consec = max(engine_consec, radar_consec)
    return {
        "daily_halt_active": consec >= max_losses,
        "consecutive_losses": consec,
        "engine_consecutive_losses": engine_consec,
        "radar_consecutive_losses": radar_consec,
        "max_consecutive_losses": max_losses,
        "circuit_breaker_active": bool(rs.get("circuit_breaker_active")),
        "auto_track_enabled": _is_auto_track_enabled(),
        "resets_at_ist": "00:00 IST",
    }


def build_session_radar_snapshot(
    dt_utc: Optional[datetime] = None,
    *,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Zero-network-cost snapshot for initial dashboard render."""
    matrix = get_session_matrix(
        dt_utc=dt_utc,
        focus_state=focus_state,
        commodity_enabled=commodity_enabled,
    )
    cached = _load_persisted_snapshot() or {}
    out = _filter_snapshot_by_visibility(cached, matrix)
    out["risk_gate"] = _build_risk_gate_summary(_default_risk_state())
    return out


def _rank_score(market_status: str, base_score: float, rr: Optional[float], *, event_caution: bool = False) -> float:
    sess_w = 0.85 if event_caution else {"PEAK": 1.15, "LIVE": 1.0, "OFF_PEAK": 0.75, "CLOSED": 0.5}.get(market_status, 0.5)
    rr_bonus = min(max((rr or 0.0) - 1.5, 0.0), 2.0) * 10.0
    return round(min(100.0, (base_score + rr_bonus) * sess_w), 1)


def _normalize_forex_rows(
    raw_setups: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    *,
    cache_age_min: Optional[float] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    max_stale = max(60.0, 2.0 * float(getattr(settings, "FOREX_CACHE_MINUTES", 30)))
    is_stale = cache_age_min is not None and cache_age_min > max_stale
    ev_risk = market_info.get("event_risk") or {}
    ev_blackout = (ev_risk.get("status") == "EVENT_BLACKOUT") and bool(getattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", True))
    ev_caution = (ev_risk.get("status") == "EVENT_CAUTION")
    strict_cost = bool(getattr(settings, "SESSION_RADAR_STRICT_COST_GATE", True))
    age_out = int(round(cache_age_min)) if cache_age_min is not None else None
    for s in raw_setups:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        direction = str(s.get("direction") or "—").upper()
        entry = _safe_float(s.get("entry") or s.get("entry_price"))
        sl = _safe_float(s.get("sl") or s.get("stop_loss"))
        tp1 = _safe_float(s.get("tp1") or s.get("take_profit"))
        tp2 = _safe_float(s.get("tp2") or s.get("target_2"))
        rr = _safe_float(s.get("rr_ratio"))
        status = str(s.get("status") or "SKIP").upper()
        skip_reason = str(s.get("skip_reason") or "").strip()
        reasons: List[str] = [skip_reason] if skip_reason else []
        if rr is None or rr < MIN_RR_GATE:
            reasons.append(f"R:R {rr if rr is not None else '—'} < {MIN_RR_GATE}x")
        if is_stale:
            reasons.append(f"FX_CACHE_STALE ({age_out}m > {int(max_stale)}m)")
        if ev_blackout:
            reasons.insert(0, f"EVENT_BLACKOUT: {ev_risk.get('title') or 'CRITICAL macro event'}")
        cost_info = _evaluate_row_cost_gate("FOREX", sym, direction, entry, sl, tp1, tp2)
        cost_blocked = any(("COST_R_EXCEEDS_MAX" in r or "Fill R:R" in r) for r in reasons)
        if strict_cost and cost_info and cost_info["blocked"]:
            cost_blocked = True
            for cw in cost_info["warnings"][:2]:
                if cw not in reasons:
                    reasons.append(cw)
        fx_degraded = bool(((_QUOTA_STATE.get("providers") or {}).get("FOREX") or {}).get("degraded_fallback"))
        fresh_cand = "CLOSED" if not market_info["is_open"] else ("STALE" if is_stale else ("CACHED_DEGRADED" if fx_degraded else "CACHED"))
        dq_ok, fresh_lbl, dq_blockers, src_ts, dq_summary = _validate_row_data_quality(
            s,
            "FOREX",
            freshness_override=fresh_cand if market_info["is_open"] else "CLOSED",
            age_min_override=cache_age_min,
            degraded_fallback=fx_degraded and market_info["is_open"],
        )
        for db in dq_blockers:
            if db not in reasons:
                reasons.append(db)
        is_approved = (
            status == "QUALIFIED"
            and market_info["is_open"]
            and not is_stale
            and not cost_blocked
            and not ev_blackout
            and dq_ok
            and rr is not None
            and rr >= MIN_RR_GATE
        )
        intel = _extract_market_intel(s, entry=entry, ltp_ref=entry, cost_info=cost_info)
        badges: List[str] = []
        if is_stale or fresh_lbl == "STALE":
            badges.append("STALE")
        elif fresh_lbl == "CACHED_DEGRADED":
            badges.append("DEGRADED")
        if ev_blackout:
            badges.append("EVENT_BLACKOUT")
        elif ev_caution:
            badges.append("EVENT")
        if cost_blocked:
            badges.append("HIGH_COST")
        if any("OHLC_INVALID" in b for b in dq_blockers):
            badges.append("OHLC_BAD")
        row = {
            "market": "FOREX",
            "symbol": sym,
            "direction": direction,
            "timeframe": "4h",
            "strategy_version": STRATEGY_VERSION,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "rr": round(rr, 2) if rr is not None else None,
            "gross_rr": cost_info.get("gross_rr") if cost_info else (round(rr, 2) if rr is not None else None),
            "net_rr": cost_info.get("net_rr") if cost_info else None,
            "cost_r": cost_info.get("cost_r") if cost_info else None,
            "cost_assessment": cost_info,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], float(s.get("strength_score") or 50.0), rr, event_caution=(ev_caution or ev_blackout)),
            "reason_codes": [] if is_approved else reasons,
            "cache_age_min": age_out,
            "badges": badges,
            **intel,
            "data_source": "Yahoo v8 / Twelve Data (cached)",
            "data_source_ts": src_ts,
            "data_quality_summary": dq_summary,
            "freshness": fresh_lbl,
            "session_status": market_info["status"],
            "target_tab": "forex",
            "target_url": "/#forex",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _evaluate_entry_vs_ltp(
    direction: str,
    entry: Optional[float],
    sl: Optional[float],
    tp1: Optional[float],
    ltp_ref: Optional[float],
    *,
    max_progress_pct: float = 60.0,
) -> Optional[tuple[str, str, str]]:
    """Reject stale pullback entries where LTP has already breached SL or moved too close to/past TP1."""
    if direction not in ("LONG", "SHORT") or entry is None or ltp_ref is None:
        return None
    if entry <= 0 or ltp_ref <= 0:
        return None
    if direction == "LONG":
        if tp1 is not None and tp1 > entry:
            if ltp_ref >= tp1:
                return (
                    "TARGET_ALREADY_HIT",
                    f"TARGET_ALREADY_HIT (LTP {ltp_ref:g} >= TP1 {tp1:g})",
                    "TP1_HIT",
                )
            progress_pct = (ltp_ref - entry) / (tp1 - entry) * 100.0
            if progress_pct >= max_progress_pct:
                return (
                    "TOO_CLOSE_TO_TP1",
                    f"TOO_CLOSE_TO_TP1 ({progress_pct:.0f}% of target already moved; LTP {ltp_ref:g}, Entry {entry:g}, TP1 {tp1:g})",
                    "NEAR_TP1",
                )
        if sl is not None and sl < entry and ltp_ref <= sl:
            return (
                "SL_ALREADY_BREACHED",
                f"SL_ALREADY_BREACHED (LTP {ltp_ref:g} <= SL {sl:g})",
                "SL_HIT",
            )
    else:
        if tp1 is not None and tp1 < entry:
            if ltp_ref <= tp1:
                return (
                    "TARGET_ALREADY_HIT",
                    f"TARGET_ALREADY_HIT (LTP {ltp_ref:g} <= TP1 {tp1:g})",
                    "TP1_HIT",
                )
            progress_pct = (entry - ltp_ref) / (entry - tp1) * 100.0
            if progress_pct >= max_progress_pct:
                return (
                    "TOO_CLOSE_TO_TP1",
                    f"TOO_CLOSE_TO_TP1 ({progress_pct:.0f}% of target already moved; LTP {ltp_ref:g}, Entry {entry:g}, TP1 {tp1:g})",
                    "NEAR_TP1",
                )
        if sl is not None and sl > entry and ltp_ref >= sl:
            return (
                "SL_ALREADY_BREACHED",
                f"SL_ALREADY_BREACHED (LTP {ltp_ref:g} >= SL {sl:g})",
                "SL_HIT",
            )
    return None


def _normalize_mtf_rows(
    market_key: str,
    raw_setups: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    data_source: str,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for s in raw_setups:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        checklist = s.get("checklist") or {}
        rs = checklist.get("risk_summary") or {}
        decision = str(s.get("decision") or "NO_TRADE").upper()
        reasons = [str(r) for r in (checklist.get("blocking_reasons") or []) if r]
        if s.get("status") == "unavailable" and s.get("reason"):
            reasons.insert(0, str(s.get("reason")))
        active = (s.get("ltf_15m") or {}).get("active_setup") or {}
        rr = _safe_float(rs.get("risk_reward") or rs.get("rr_ratio") or active.get("rr"))
        entry = _safe_float(rs.get("entry_price") or active.get("entry") or active.get("z_level") or s.get("ltp") or s.get("ltp_usd"))
        ltp_ref = _safe_float(s.get("ltp") if market_key == "CRYPTO" else s.get("ltp_usd"))
        sl = _safe_float(rs.get("stop_loss") or active.get("sl") or active.get("invalidation"))
        tp1 = _safe_float(rs.get("target_price") or active.get("tp1") or active.get("primary_target"))
        tp2 = _safe_float(rs.get("target_2") or rs.get("tp2") or active.get("tp2") or active.get("secondary_target"))
        raw_dir = str(active.get("direction") or checklist.get("direction") or "—").upper()
        direction = "LONG" if raw_dir in ("LONG", "BULLISH") else ("SHORT" if raw_dir in ("SHORT", "BEARISH") else raw_dir)
        dist_pct = (abs(entry - ltp_ref) / ltp_ref * 100.0) if (entry is not None and ltp_ref is not None and ltp_ref > 0) else None
        far_from_ltp = dist_pct is not None and dist_pct > MAX_ENTRY_DIST_PCT
        max_prog_pct = float(getattr(settings, "SESSION_RADAR_MAX_TARGET_PROGRESS_PCT", 60.0) or 60.0)
        ltp_state = _evaluate_entry_vs_ltp(direction, entry, sl, tp1, ltp_ref, max_progress_pct=max_prog_pct)
        stale_vs_ltp = ltp_state is not None
        if ltp_state is not None:
            reasons.insert(0, ltp_state[1])
        if far_from_ltp:
            reasons.insert(0, f"FAR_FROM_LTP ({dist_pct:.1f}% away from LTP {ltp_ref:g} — old pullback OB zone)")
        exec_tf = str(s.get("exec_tf") or "15m").lower()
        is_15m_blocked = any("TIMEFRAME_15M_DISABLED" in r for r in reasons)
        tf_label = "15m/MTF" if (is_15m_blocked or exec_tf == "15m") else exec_tf
        ev_risk = market_info.get("event_risk") or {}
        ev_blackout = (ev_risk.get("status") == "EVENT_BLACKOUT") and bool(getattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", True))
        if ev_blackout:
            reasons.insert(0, f"EVENT_BLACKOUT: {ev_risk.get('title') or 'CRITICAL macro event'}")
        strict_cost = bool(getattr(settings, "SESSION_RADAR_STRICT_COST_GATE", True))
        cost_info = _evaluate_row_cost_gate(market_key, sym, direction, entry, sl, tp1, tp2)
        cost_blocked = bool(strict_cost and cost_info and cost_info["blocked"])
        if cost_blocked and cost_info:
            for cw in cost_info["warnings"][:2]:
                if cw not in reasons:
                    reasons.append(cw)
        dq_ok, fresh, dq_blockers, src_ts, dq_summary = _validate_row_data_quality(s, market_key)
        if not dq_ok:
            for db in reversed(dq_blockers):
                if db not in reasons:
                    reasons.insert(0, db)
        is_approved = (
            decision == "APPROVED_PAPER"
            and market_info["is_open"]
            and not is_15m_blocked
            and not far_from_ltp
            and not stale_vs_ltp
            and not ev_blackout
            and not cost_blocked
            and dq_ok
            and rr is not None
            and rr >= MIN_RR_GATE
        )
        dyn = s.get("dynamic_plan") or rs.get("dynamic_plan") or {}
        tc = dyn.get("trend_context") if isinstance(dyn, dict) else {}
        ec = dyn.get("execution_cost_comparison") if isinstance(dyn, dict) else {}
        tc = tc if isinstance(tc, dict) else {}
        ec = ec if isinstance(ec, dict) else {}
        warns = [str(w) for w in (dyn.get("warnings") or []) if w] if isinstance(dyn, dict) else []
        intel = _extract_market_intel(s, entry=entry, ltp_ref=ltp_ref, rs=rs, active=active, dyn=dyn, cost_info=cost_info)
        badges: List[str] = []
        if not dq_ok:
            if fresh in ("STALE", "CORRUPT", "UNAVAILABLE", "CACHED_DEGRADED"):
                badges.append(fresh)
            else:
                badges.append("DQ_BAD")
        if ev_blackout:
            badges.append("EVENT_BLACKOUT")
        if cost_blocked:
            badges.append("HIGH_COST")
        if tc.get("counter_trend_ema50"):
            badges.append("COUNTER_EMA50")
        if tc.get("tp1_crosses_ema50") or tc.get("tp2_crosses_ema50"):
            badges.append("EMA50_BARRIER")
        if any("FEE_SENSITIVE" in w for w in warns):
            badges.append("FEE_SENSITIVE")
        ev_caution = (ev_risk.get("status") == "EVENT_CAUTION")
        if ev_caution and not ev_blackout:
            badges.append("EVENT")
        if far_from_ltp:
            badges.append("FAR_OB")
        if ltp_state is not None and ltp_state[2] not in badges:
            badges.append(ltp_state[2])
        base_score = 72.0 if is_approved else (40.0 if s.get("status") == "ok" else 10.0)
        row = {
            "market": market_key,
            "symbol": sym,
            "direction": direction if direction in ("LONG", "SHORT") else "WATCH",
            "timeframe": tf_label,
            "strategy_version": STRATEGY_VERSION,
            "entry": entry,
            "ltp_ref": ltp_ref,
            "dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "rr": round(rr, 2) if rr is not None else None,
            "gross_rr": cost_info.get("gross_rr") if cost_info else (round(rr, 2) if rr is not None else None),
            "net_rr": cost_info.get("net_rr") if cost_info else None,
            "cost_r": cost_info.get("cost_r") if cost_info else None,
            "cost_assessment": cost_info,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], base_score, rr, event_caution=(ev_caution or ev_blackout)),
            "reason_codes": reasons[:4] if not is_approved else [],
            "badges": badges,
            **intel,
            "trend_stack": tc.get("trend_stack"),
            "counter_trend_ema50": tc.get("counter_trend_ema50"),
            "taker_net_rr1": ec.get("taker_net_rr1"),
            "maker_net_rr1": ec.get("maker_net_rr1"),
            "data_source": data_source,
            "data_source_ts": src_ts,
            "data_quality_summary": dq_summary,
            "freshness": fresh,
            "session_status": market_info["status"],
            "target_tab": "crypto" if market_key == "CRYPTO" else "commodity",
            "target_url": "/crypto" if market_key == "CRYPTO" else "/#commodity",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _normalize_nse_rows(
    intel: Dict[str, Any],
    market_info: Dict[str, Any],
    *,
    now_utc: Optional[datetime] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    is_open = bool(market_info["is_open"])
    max_stale = float(getattr(settings, "SESSION_RADAR_NSE_STALE_MINUTES", NSE_STALE_MAX_MIN) or NSE_STALE_MAX_MIN)
    ref_now = _ensure_utc(now_utc)
    raw_ts = intel.get("updated_at") or intel.get("generated_at") or intel.get("timestamp") or intel.get("as_of_utc")
    age_min: Optional[float] = None
    if raw_ts:
        try:
            snap_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if snap_dt.tzinfo is None:
                snap_dt = snap_dt.replace(tzinfo=timezone.utc)
            age_min = (ref_now - snap_dt.astimezone(timezone.utc)).total_seconds() / 60.0
        except (TypeError, ValueError):
            age_min = None
    is_stale = is_open and (age_min is None or age_min > max_stale)
    age_out = int(round(age_min)) if age_min is not None else None
    stale_reason = (
        f"NSE_SNAPSHOT_STALE ({age_out}m > {int(max_stale)}m)"
        if (is_stale and age_out is not None)
        else "NSE_SNAPSHOT_STALE (missing updated_at)"
    )

    ev_risk = market_info.get("event_risk") or {}
    ev_blackout = (ev_risk.get("status") == "EVENT_BLACKOUT") and bool(getattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", True))
    for s in (intel.get("top_setups") or [])[:5]:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        rr = _safe_float(s.get("rr_ratio") or s.get("risk_reward") or s.get("rr"))
        score = float(s.get("composite_score") or s.get("confluence_score") or s.get("rank_score") or 60.0)
        entry_n = _safe_float(s.get("entry") or s.get("entry_price") or s.get("price"))
        sl_n = _safe_float(s.get("sl") or s.get("stop_loss"))
        tp1_n = _safe_float(s.get("tp1") or s.get("target") or s.get("target_price"))
        tp2_n = _safe_float(s.get("tp2") or s.get("target_2"))
        dir_n = str(s.get("direction") or s.get("signal") or "LONG").upper()
        cost_info = (
            _evaluate_row_cost_gate("NSE", sym, dir_n, entry_n, sl_n, tp1_n, tp2_n)
            if (entry_n is not None and sl_n is not None and tp1_n is not None and entry_n > 0 and sl_n > 0 and tp1_n > 0)
            else {"cost_status": "OK", "cost_warnings": [], "cost_ok": True}
        )
        cost_ok = bool(cost_info.get("cost_ok", str(cost_info.get("cost_status") or "OK").upper() == "OK"))
        is_approved = is_open and (not is_stale) and (not ev_blackout) and cost_ok and rr is not None and rr >= MIN_RR_GATE
        if is_approved:
            reasons: List[str] = []
        elif not is_open:
            reasons = ["NSE_CLOSED_EOD_ONLY"]
        elif is_stale:
            reasons = [stale_reason]
        elif ev_blackout:
            reasons = [f"EVENT_BLACKOUT: {ev_risk.get('title') or 'CRITICAL macro event'}"]
        elif not cost_ok:
            reasons = [str((cost_info.get("cost_warnings") or [cost_info.get("cost_status") or "HIGH_COST"])[0])]
        else:
            reasons = [f"R:R {rr if rr is not None else '—'} < {MIN_RR_GATE}x"]
        nse_badges: List[str] = []
        if is_stale:
            nse_badges.append("STALE")
        if ev_blackout:
            nse_badges.append("EVENT_BLACKOUT")
        meta = _extract_market_intel(s, entry=entry_n, ltp_ref=entry_n)
        row = {
            "market": "NSE",
            "symbol": sym,
            "direction": dir_n,
            "timeframe": "1d/swing",
            "strategy_version": STRATEGY_VERSION,
            "entry": entry_n,
            "sl": sl_n,
            "tp1": tp1_n,
            "tp2": tp2_n,
            "rr": round(rr, 2) if rr is not None else None,
            "gross_rr": round(rr, 2) if rr is not None else None,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], score, rr, event_caution=ev_blackout),
            "reason_codes": reasons,
            "cache_age_min": age_out,
            "badges": nse_badges,
            **meta,
            "data_source": "NSE Cached Intelligence",
            "data_source_ts": str(raw_ts) if raw_ts else None,
            "data_quality_summary": {
                "market": "NSE",
                "freshness": ("STALE" if is_stale else "LIVE") if is_open else "EOD_CLOSED",
                "block_trading": bool(is_stale),
                "quote_age_seconds": round(float(age_min) * 60.0, 1) if age_min is not None else None,
            },
            "freshness": ("STALE" if is_stale else "LIVE") if is_open else "EOD_CLOSED",
            "session_status": market_info["status"],
            "target_tab": "overview",
            "target_url": "/#screener",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _default_forex_provider_with_meta() -> tuple[List[Dict[str, Any]], Optional[float]]:
    from agents.market_intelligence.forex_scanner import _scan_cache, scan_all_forex

    cache_min = float(getattr(settings, "FOREX_CACHE_MINUTES", 30))
    fetched_at = float(_scan_cache.get("fetched_at") or 0.0)
    age_min = (time.time() - fetched_at) / 60.0 if fetched_at > 0 else 1e9

    if _scan_cache.get("setups") and age_min < cache_min:
        _record_provider_status("FOREX", status="OK", source="forex_scan_cache", degraded_fallback=False)
        return [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in _scan_cache["setups"]], age_min

    stale_db_rows: List[Dict[str, Any]] = []
    stale_db_age: Optional[float] = None
    try:
        from db.runtime_state import get_runtime_state

        db_fx = get_runtime_state("latest_forex_scan:v1")
        if isinstance(db_fx, dict) and isinstance(db_fx.get("setups"), list) and db_fx["setups"]:
            rows = [dict(r) for r in db_fx["setups"]]
            upd_raw = str(db_fx.get("updated_at") or "").replace("Z", "+00:00")
            upd_age_min = 1e9
            if upd_raw:
                try:
                    upd_dt = datetime.fromisoformat(upd_raw)
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                    upd_age_min = (datetime.now(timezone.utc) - upd_dt).total_seconds() / 60.0
                except ValueError:
                    upd_age_min = 1e9
            if upd_age_min < cache_min:
                _record_provider_status("FOREX", status="OK", source="latest_forex_scan:v1", degraded_fallback=False)
                return rows, upd_age_min
            stale_db_rows = rows
            stale_db_age = upd_age_min if upd_age_min < 1e8 else None
            logger.info("[SessionRadar] latest_forex_scan:v1 stale (age=%.1fm >= %.1fm); refreshing cache-first", upd_age_min, cache_min)
    except Exception as exc:
        logger.debug("[SessionRadar] latest_forex_scan read skipped: %s", exc)

    # Bounded cache-first fallback: never passes force_refresh=True
    setups = scan_all_forex(force_refresh=False)
    if setups:
        new_fetched = float(_scan_cache.get("fetched_at") or 0.0)
        new_age = ((time.time() - new_fetched) / 60.0) if new_fetched > 0 else stale_db_age
        _record_provider_status("FOREX", status="OK", source="Yahoo v8 / Twelve Data", degraded_fallback=False)
        return [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in setups], new_age
    if stale_db_rows:
        _record_provider_status(
            "FOREX",
            status="DEGRADED",
            source="latest_forex_scan:v1",
            error="refresh_empty_using_stale_db_cache",
            degraded_fallback=True,
        )
    return stale_db_rows, stale_db_age


def _default_forex_provider() -> List[Dict[str, Any]]:
    rows, _ = _default_forex_provider_with_meta()
    return rows


def _default_risk_state() -> Dict[str, Any]:
    try:
        from api.routers.checklist import _hydrate_engine_risk_state

        return _hydrate_engine_risk_state({})
    except Exception:
        return {}


def _default_crypto_provider(
    risk_state: Dict[str, Any],
    *,
    exec_tf: str = "1h",
    symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from agents.market_intelligence.crypto_mtf_scanner import scan_crypto_mtf_setups

    return scan_crypto_mtf_setups(
        symbols or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT"],
        mode="spot",
        exec_tf=exec_tf,
        risk_state=risk_state,
        force_refresh=False,
    )


def _default_commodity_provider(
    risk_state: Dict[str, Any],
    *,
    exec_tf: str = "1h",
    symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from agents.market_intelligence.commodity_scanner import scan_commodity_mtf_setups

    return scan_commodity_mtf_setups(
        symbols or ["GOLD", "SILVER", "CRUDEOIL", "BRENT", "NATURALGAS", "COPPER"],
        exec_tf=exec_tf,
        force_refresh=False,
        risk_state=risk_state,
    )


def _short_blocker_text(reason: str) -> str:
    txt = str(reason or "").strip()
    for prefix in ("Step 5 (Risk, R:R & Costs): ", "Step 2 (HTF Structure (1D / 4H)): ", "MTF Discipline Gate: ", "SKIP — "):
        if txt.startswith(prefix):
            txt = txt[len(prefix):]
    return txt[:56]


def _pick_4h_fallback_symbols(raw_setups: List[Dict[str, Any]]) -> List[str]:
    """Select up to MAX_4H_FALLBACK_PER_MARKET non-approved 1h symbols eligible for 4h retry."""
    out: List[str] = []
    for s in raw_setups:
        if len(out) >= MAX_4H_FALLBACK_PER_MARKET:
            break
        if str(s.get("status") or "").lower() != "ok":
            continue
        if str(s.get("decision") or "").upper() == "APPROVED_PAPER":
            continue
        reasons = " ".join(str(r) for r in ((s.get("checklist") or {}).get("blocking_reasons") or []))
        if "EVENT_BLACKOUT" in reasons or "MTF_HARD_CONFLICT" in reasons or "CIRCUIT_BREAKER" in reasons:
            continue
        sym = str(s.get("symbol") or "").upper()
        if sym and sym not in out:
            out.append(sym)
    return out


def _apply_4h_fallback(
    market_key: str,
    raw_1h: List[Dict[str, Any]],
    t_1h: List[Dict[str, Any]],
    b_1h: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    data_source: str,
    fallback_fn: Callable[[List[str]], Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    retry_syms = _pick_4h_fallback_symbols(raw_1h)
    if not retry_syms:
        return t_1h, b_1h
    try:
        res_4h = fallback_fn(retry_syms)
        raw_4h = list((res_4h or {}).get("setups") or [])
        t_4h, b_4h = _normalize_mtf_rows(market_key, raw_4h, market_info, data_source)
    except Exception as exc:
        logger.debug("[SessionRadar] %s 4h fallback skipped: %s", market_key, exc)
        return t_1h, b_1h

    approved_by_sym = {r["symbol"]: r for r in t_4h}
    blocked_4h_by_sym = {r["symbol"]: r for r in b_4h}
    new_top = list(t_1h)
    new_blocked: List[Dict[str, Any]] = []
    for row in b_1h:
        sym = row["symbol"]
        if sym in approved_by_sym:
            new_top.append(approved_by_sym[sym])
            continue
        alt = blocked_4h_by_sym.get(sym)
        if alt is not None and float(alt.get("score") or 0.0) > float(row.get("score") or 0.0):
            new_blocked.append(alt)
        else:
            new_blocked.append(row)
    return new_top, new_blocked


def _summarize_market(
    m_info: Dict[str, Any],
    t_rows: List[Dict[str, Any]],
    b_rows: List[Dict[str, Any]],
    err: Optional[str] = None,
) -> Dict[str, Any]:
    top_blocker = ""
    if not t_rows and b_rows:
        best_b = sorted(b_rows, key=lambda r: (1 if r.get("direction") in ("LONG", "SHORT") else 0, float(r.get("score") or 0.0)), reverse=True)[0]
        reasons = best_b.get("reason_codes") or []
        short_r = _short_blocker_text(reasons[0]) if reasons else "filtered"
        top_blocker = f"{best_b['symbol']}: {short_r}"
    return {
        "market": m_info["market"],
        "label": m_info.get("label") or m_info["market"],
        "scanned": len(t_rows) + len(b_rows),
        "approved": len(t_rows),
        "blocked": len(b_rows),
        "top_blocker": top_blocker,
        "error": err or "",
    }


def _default_nse_provider(is_open: bool = False) -> Dict[str, Any]:
    """Prefer cached DB snapshot to protect Render Free 512MB RAM; skip heavy compute when closed."""
    try:
        from db.runtime_state import get_runtime_state

        cached = get_runtime_state("latest_overview_intelligence:v1")
        if isinstance(cached, dict) and (cached.get("top_setups") or not is_open):
            return cached
    except Exception as exc:
        logger.debug("[SessionRadar] cached overview read skipped: %s", exc)
    if not is_open:
        return {"top_setups": []}
    from api import service as svc

    return svc._compute_overview_intelligence(False)


def run_session_radar_scan(
    *,
    dt_utc: Optional[datetime] = None,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
    forex_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    crypto_provider: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    crypto_4h_provider: Optional[Callable[[List[str], Dict[str, Any]], Dict[str, Any]]] = None,
    commodity_provider: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    commodity_4h_provider: Optional[Callable[[List[str], Dict[str, Any]], Dict[str, Any]]] = None,
    nse_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    risk_state_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ignore_cooldown: bool = False,
    trigger: Optional[str] = None,
    lock_manager: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Sequentially scan enabled, open markets with a 60s per-process cooldown
    and best-effort distributed DB lock (`WorkerDistributedLock`).
    Stays inside Render Free 512MB RAM and Twelve Data daily quota.
    """
    global _LAST_SCAN_MONO, _LAST_SNAPSHOT
    trigger = str(trigger or _SCAN_TRIGGER_CTX.get() or "manual")
    now_utc = _ensure_utc(dt_utc)
    run_id = f"sr-{uuid.uuid4().hex[:10]}"
    t0_mono = time.monotonic()
    matrix = get_session_matrix(
        dt_utc=now_utc,
        focus_state=focus_state,
        commodity_enabled=commodity_enabled,
    )

    dist_lock_held = False
    dist_mgr = lock_manager
    if dist_mgr is None:
        try:
            from agents.execution.distributed_lock import DistributedLockManager

            dist_mgr = DistributedLockManager(default_duration_sec=int(getattr(settings, "SESSION_RADAR_LOCK_TTL_SEC", 120) or 120))
        except Exception:
            dist_mgr = None
    if dist_mgr is not None:
        ttl = max(30, int(getattr(settings, "SESSION_RADAR_LOCK_TTL_SEC", 120) or 120))
        try:
            acquired = bool(dist_mgr.acquire(SCAN_LOCK_JOB_NAME, run_id, duration_sec=ttl, meta={"trigger": trigger}))
        except Exception as exc:
            logger.debug("[SessionRadar] Distributed lock unavailable (falling back to local lock): %s", exc)
            acquired = True
            dist_mgr = None
        if acquired:
            dist_lock_held = dist_mgr is not None
        else:
            # Distinguish real contention from DB-table-missing exceptions inside DistributedLockManager.acquire()
            info = None
            try:
                info = dist_mgr.get_lock_info(SCAN_LOCK_JOB_NAME)
            except Exception:
                info = None
            if isinstance(info, dict) and info.get("is_active") is True and info.get("run_id") != run_id:
                _update_scanner_health(
                    lock_contested_count=int(_HEALTH_STATE.get("lock_contested_count") or 0) + 1,
                    lock_status="busy",
                )
                return {
                    **_filter_snapshot_by_visibility(_LAST_SNAPSHOT or {}, matrix),
                    "throttled": True,
                    "skipped_reason": "lock_held",
                    "run_id": run_id,
                    "cooldown_remaining_sec": _cooldown_remaining(),
                }
            # Fallback safely to in-process lock when DB lock table is unreachable
            dist_mgr = None

    scan_status = "COMPLETED"
    try:
        with _SCAN_LOCK:
            rem = 0 if ignore_cooldown else _cooldown_remaining()
            if rem > 0 and _LAST_SNAPSHOT is not None:
                out = _filter_snapshot_by_visibility(_LAST_SNAPSHOT, matrix)
                out["throttled"] = True
                out["cooldown_remaining_sec"] = rem
                return out

            _update_scanner_health(lock_status="busy")
            risk_state = (risk_state_provider or _default_risk_state)()
            top: List[Dict[str, Any]] = []
            blocked: List[Dict[str, Any]] = []
            market_summary: List[Dict[str, Any]] = []
            errors: Dict[str, str] = {}

        for m in matrix["markets"]:
            mkey = m["market"]
            try:
                if mkey == "FOREX":
                    if not m["is_open"]:
                        market_summary.append(_summarize_market(m, [], []))
                        continue
                    if forex_provider is not None:
                        _record_provider_status("FOREX", status="OK", source="Yahoo v8 / Twelve Data", degraded_fallback=False)
                        fx_rows, fx_age = forex_provider(), None
                    else:
                        fx_rows, fx_age = _default_forex_provider_with_meta()
                    t, b = _normalize_forex_rows(fx_rows, m, cache_age_min=fx_age)
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "COMMODITY":
                    if not m["is_open"]:
                        market_summary.append(_summarize_market(m, [], []))
                        continue
                    c_res = (commodity_provider or _default_commodity_provider)(risk_state)
                    raw_c = list((c_res or {}).get("setups") or [])
                    t, b = _normalize_mtf_rows("COMMODITY", raw_c, m, "Yahoo COMEX/NYMEX Proxy")
                    if commodity_4h_provider is not None:
                        t, b = _apply_4h_fallback("COMMODITY", raw_c, t, b, m, "Yahoo COMEX/NYMEX Proxy", lambda syms: commodity_4h_provider(syms, risk_state))
                    elif commodity_provider is None:
                        t, b = _apply_4h_fallback("COMMODITY", raw_c, t, b, m, "Yahoo COMEX/NYMEX Proxy", lambda syms: _default_commodity_provider(risk_state, exec_tf="4h", symbols=syms))
                    _record_provider_status("COMMODITY", status="OK", source="Yahoo COMEX/NYMEX Proxy")
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "CRYPTO":
                    cr_res = (crypto_provider or _default_crypto_provider)(risk_state)
                    raw_cr = list((cr_res or {}).get("setups") or [])
                    t, b = _normalize_mtf_rows("CRYPTO", raw_cr, m, "Binance Spot / MTF Gatekeeper")
                    if crypto_4h_provider is not None:
                        t, b = _apply_4h_fallback("CRYPTO", raw_cr, t, b, m, "Binance Spot / MTF Gatekeeper", lambda syms: crypto_4h_provider(syms, risk_state))
                    elif crypto_provider is None:
                        t, b = _apply_4h_fallback("CRYPTO", raw_cr, t, b, m, "Binance Spot / MTF Gatekeeper", lambda syms: _default_crypto_provider(risk_state, exec_tf="4h", symbols=syms))
                    _record_provider_status("CRYPTO", status="OK", source="Binance Spot / MTF Gatekeeper")
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "NSE":
                    # Only runs when NSE is enabled (already omitted from matrix when disabled)
                    nse_res = nse_provider() if nse_provider is not None else _default_nse_provider(is_open=bool(m["is_open"]))
                    t, b = _normalize_nse_rows(dict(nse_res or {}), m, now_utc=now_utc)
                    _record_provider_status("NSE", status="OK", source="NSE Cached Intelligence")
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
            except Exception as exc:
                msg = str(exc)[:180]
                p_status = "ERROR"
                if "451" in msg:
                    msg = f"UNAVAILABLE_REGION_451: {msg}"
                    p_status = "HTTP_451"
                elif "yahoo" in msg.lower() or "query1.finance" in msg.lower() or "query2.finance" in msg.lower():
                    p_status = "YAHOO_ERROR"
                elif "429" in msg or "quota" in msg.lower() or "rate limit" in msg.lower():
                    p_status = "RATE_LIMIT"
                _record_provider_status(mkey, status=p_status, error=msg)
                logger.warning("[SessionRadar] %s scan degraded: %s", mkey, msg)
                errors[mkey] = msg
                market_summary.append(_summarize_market(m, [], [], err=msg))

        top.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        blocked.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        balanced_blocked: List[Dict[str, Any]] = []
        per_mkt_cnt: Dict[str, int] = {}
        for row in blocked:
            mk = str(row.get("market") or "")
            if per_mkt_cnt.get(mk, 0) >= MAX_BLOCKED_PER_MARKET:
                continue
            per_mkt_cnt[mk] = per_mkt_cnt.get(mk, 0) + 1
            balanced_blocked.append(row)
            if len(balanced_blocked) >= MAX_BLOCKED_SETUPS:
                break

        now_ist = now_utc.astimezone(_IST)
        duration_ms = int(round((time.monotonic() - t0_mono) * 1000.0))
        blocker_counts = _count_blocker_codes(blocked)
        snapshot = {
            "run_id": run_id,
            "trigger": trigger,
            "duration_ms": duration_ms,
            "scanned_at_utc": now_utc.isoformat(),
            "scanned_at_ist": now_ist.strftime("%d %b, %H:%M IST"),
            "top_setups": top[:MAX_TOP_SETUPS],
            "blocked_setups": balanced_blocked,
            "market_summary": market_summary,
            "errors": errors,
            "provider_quota": get_provider_quota_state(),
            "risk_gate": _build_risk_gate_summary(risk_state, now_utc=now_utc),
        }
        _LAST_SNAPSHOT = snapshot
        _LAST_SCAN_MONO = time.monotonic()

        _record_scan_audit({
            "run_id": run_id,
            "trigger": trigger,
            "scanned_at_utc": now_utc.isoformat(),
            "duration_ms": duration_ms,
            "markets_scanned": [m["market"] for m in matrix["markets"]],
            "approved": len(snapshot["top_setups"]),
            "blocked": len(blocked),
            "blocker_counts": blocker_counts,
            "errors": errors,
        })
        if errors and len(errors) >= len(matrix["markets"]) and len(matrix["markets"]) > 0:
            scan_status = "FAILED"
            _update_scanner_health(
                last_error=next(iter(errors.values())),
                consecutive_failures=int(_HEALTH_STATE.get("consecutive_failures") or 0) + 1,
                lock_status="idle",
            )
        else:
            _update_scanner_health(
                last_success_utc=now_utc.isoformat(),
                last_error="" if not errors else next(iter(errors.values())),
                consecutive_failures=0,
                lock_status="idle",
            )
        logger.info(
            "[SessionRadar] scan run_id=%s trigger=%s dur_ms=%d ok=%d blocked=%d err=%s",
            run_id, trigger, duration_ms, len(snapshot["top_setups"]), len(blocked), list(errors.keys()),
        )

        _persist_snapshot(snapshot)
        out = _filter_snapshot_by_visibility(snapshot, matrix)
        out["run_id"] = run_id
        out["duration_ms"] = duration_ms
        out["risk_gate"] = snapshot["risk_gate"]
        out["cooldown_remaining_sec"] = int(COOLDOWN_SEC) if not ignore_cooldown else 0
        return out
    finally:
        if dist_lock_held and dist_mgr is not None:
            try:
                dist_mgr.release(SCAN_LOCK_JOB_NAME, run_id, status=scan_status)
            except Exception as exc:
                logger.debug("[SessionRadar] Distributed lock release failed: %s", exc)
        _update_scanner_health(lock_status="idle")


def _is_auto_track_enabled(override: Optional[bool] = None) -> bool:
    if override is not None:
        return bool(override)
    import os

    return os.getenv("SESSION_RADAR_AUTO_TRACK", "true").strip().lower() not in {"0", "false", "no", "off"}


def dispatch_session_radar_side_effects(
    snapshot: Dict[str, Any],
    *,
    auto_track: Optional[bool] = None,
    send_telegram: bool = True,
    dedup_minutes: Optional[int] = None,
    max_open_global: Optional[int] = None,
    max_open_per_market_dir: Optional[int] = None,
    paper_open_positions: Optional[List[Dict[str, Any]]] = None,
    correlation_matrix: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
) -> Dict[str, Any]:
    """
    Dispatch APPROVED_PAPER Session Radar setups to Telegram and optional paper lifecycle tracking.

    Strictly skips when snapshot is throttled, market is admin-disabled, open cap (default 5)
    is reached, or matching (market, symbol, direction) is already open.
    """
    result: Dict[str, Any] = {
        "sent": 0,
        "skipped_dedup": 0,
        "auto_tracked": 0,
        "skipped_track": [],
        "errors": [],
        "tracked_ids": {},
    }
    if not isinstance(snapshot, dict) or snapshot.get("throttled"):
        result["skipped_reason"] = "throttled_or_empty"
        return result

    def _maybe_send_halt_notice() -> None:
        rg = snapshot.get("risk_gate") or {}
        if not (send_telegram and rg.get("daily_halt_active")):
            return
        halted_cands = [
            b for b in (snapshot.get("blocked_setups") or [])
            if isinstance(b, dict)
            and any("daily halt active" in str(rc).lower() for rc in (b.get("reason_codes") or []))
            and (_safe_float(b.get("rr")) or 0.0) >= MIN_RR_GATE
        ]
        if not halted_cands:
            return
        try:
            from agents.notifications.telegram_alerts import send_session_radar_halt_notice

            date_key = datetime.now(_IST).strftime("%Y-%m-%d")
            hn = send_session_radar_halt_notice(
                halted_cands,
                consecutive_losses=int(rg.get("consecutive_losses") or 0),
                max_consecutive_losses=int(rg.get("max_consecutive_losses") or 3),
                date_ist_key=date_key,
            )
            result["halt_notice_sent"] = bool(hn.get("sent"))
        except Exception as h_exc:
            result["errors"].append(f"halt_notice: {str(h_exc)[:120]}")

    top_setups = [dict(r) for r in (snapshot.get("top_setups") or []) if isinstance(r, dict)]
    if not top_setups:
        _maybe_send_halt_notice()
        return result

    import os
    from agents.execution.market_control import is_market_enabled

    eligible: List[Dict[str, Any]] = []
    scanned_at_utc = snapshot.get("scanned_at_utc")
    for row in top_setups:
        if str(row.get("verdict") or "").upper() != "APPROVED_PAPER":
            continue
        if str(row.get("freshness") or "").upper() in _BAD_FRESHNESS:
            continue
        mkey = str(row.get("market") or "").upper()
        try:
            if not is_market_enabled(mkey):
                continue
        except Exception:
            continue
        if scanned_at_utc and not row.get("scanned_at_utc"):
            row["scanned_at_utc"] = scanned_at_utc
        eligible.append(row)

    if not eligible:
        _maybe_send_halt_notice()
        return result

    tracked_ids: Dict[str, str] = {}
    track_skip_reasons: Dict[str, str] = {}
    rg_live = snapshot.get("risk_gate") if isinstance(snapshot.get("risk_gate"), dict) else {}
    halt_active = bool(rg_live.get("daily_halt_active")) or bool(rg_live.get("circuit_breaker_active"))
    if not halt_active:
        try:
            from agents.execution.signal_lifecycle import count_today_radar_consecutive_losses

            max_l = int(rg_live.get("max_consecutive_losses") or getattr(settings, "MAX_CONSECUTIVE_LOSSES", 3) or 3)
            rc = int(count_today_radar_consecutive_losses() or 0)
            if rc >= max_l:
                halt_active = True
                rg_live = dict(rg_live)
                rg_live["daily_halt_active"] = True
                rg_live["consecutive_losses"] = max(int(rg_live.get("consecutive_losses") or 0), rc)
                rg_live["max_consecutive_losses"] = max_l
        except Exception:
            pass
    if halt_active:
        result["skipped_track"].append("daily_halt_or_circuit_breaker")
        if send_telegram and rg_live.get("daily_halt_active"):
            try:
                from agents.notifications.telegram_alerts import send_session_radar_halt_notice

                date_key = datetime.now(_IST).strftime("%Y-%m-%d")
                hn = send_session_radar_halt_notice(
                    eligible,
                    consecutive_losses=int(rg_live.get("consecutive_losses") or 0),
                    max_consecutive_losses=int(rg_live.get("max_consecutive_losses") or 3),
                    date_ist_key=date_key,
                )
                result["halt_notice_sent"] = bool(hn.get("sent"))
            except Exception as h_exc:
                result["errors"].append(f"halt_notice: {str(h_exc)[:120]}")
    elif _is_auto_track_enabled(auto_track):
        try:
            from agents.execution.idempotency import generate_signal_id
            from agents.execution.portfolio_risk import evaluate_portfolio_risk
            from agents.execution.signal_lifecycle import (
                compute_pending_expiry_iso,
                list_paper_alerts,
                track_paper_signal,
            )

            cap = max(1, int(max_open_global if max_open_global is not None else os.getenv("PAPER_MAX_OPEN_GLOBAL", "5")))
            dir_cap = max(
                1,
                int(
                    max_open_per_market_dir
                    if max_open_per_market_dir is not None
                    else getattr(settings, "SESSION_RADAR_MAX_OPEN_PER_MARKET_DIR", 2)
                ),
            )
            cand_risk_pct = float(getattr(settings, "SESSION_RADAR_RISK_PCT_PER_TRADE", 0.5) or 0.5)
            max_heat_pct = float(getattr(settings, "SESSION_RADAR_MAX_HEAT_PCT", 2.5) or 2.5)
            max_cluster_sd = int(getattr(settings, "SESSION_RADAR_MAX_CLUSTER_SAME_DIR", 2) or 2)
            cap_inr = float(getattr(settings, "PAPER_TRADING_CAPITAL", 500000.0) or 500000.0)
            capital_source = "CONFIG_FALLBACK"
            try:
                from api.service import get_authoritative_paper_capital_inr

                cap_info = get_authoritative_paper_capital_inr("default")
                if float(cap_info.get("capital_inr") or 0.0) > 0:
                    cap_inr = float(cap_info["capital_inr"])
                    capital_source = str(cap_info.get("source") or "ENGINE_LIVE")
            except Exception:
                pass
            dd_pct = float(rg_live.get("drawdown_pct") or 0.0)
            date_ist_key = datetime.now(_IST).strftime("%Y-%m-%d")

            open_rows = [
                a for a in (list_paper_alerts(limit=50).get("alerts") or [])
                if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT")
            ]
            open_count = len(open_rows)
            open_keys = {
                (
                    str(a.get("market") or "").upper(),
                    str(a.get("symbol") or "").upper(),
                    str(a.get("direction") or "").upper(),
                )
                for a in open_rows
            }
            open_signal_ids = {str(a.get("signal_id") or "") for a in open_rows if a.get("signal_id")}
            market_open_counts: Dict[str, int] = {}
            radar_dir_counts: Dict[tuple[str, str], int] = {}
            portfolio_positions: List[Dict[str, Any]] = []
            seen_pos_keys: set[tuple[str, str]] = set()
            for a in open_rows:
                mk_a = str(a.get("market") or "").upper()
                sym_a = str(a.get("symbol") or "").upper()
                dir_a = str(a.get("direction") or "").upper()
                market_open_counts[mk_a] = market_open_counts.get(mk_a, 0) + 1
                if (sym_a, dir_a) not in seen_pos_keys:
                    seen_pos_keys.add((sym_a, dir_a))
                    portfolio_positions.append({
                        "symbol": sym_a,
                        "market": mk_a,
                        "direction": dir_a,
                        "risk_pct": float(a.get("risk_pct") if a.get("risk_pct") is not None else cand_risk_pct),
                    })
                if str(a.get("strategy_variant") or "").strip().upper() == "SESSION_RADAR":
                    dk = (mk_a, dir_a)
                    radar_dir_counts[dk] = radar_dir_counts.get(dk, 0) + 1
            for extra_p in (paper_open_positions or []):
                if not isinstance(extra_p, dict):
                    continue
                ep_sym = str(extra_p.get("symbol") or "").upper()
                ep_dir = str(extra_p.get("direction") or extra_p.get("side") or "").upper()
                if ep_sym and (ep_sym, ep_dir) not in seen_pos_keys:
                    seen_pos_keys.add((ep_sym, ep_dir))
                    portfolio_positions.append({
                        "symbol": ep_sym,
                        "market": str(extra_p.get("market") or "").upper(),
                        "direction": ep_dir,
                        "risk_pct": float(extra_p.get("risk_pct") if extra_p.get("risk_pct") is not None else cand_risk_pct),
                    })

            for row in eligible:
                mkey = str(row.get("market") or "").upper()
                sym = str(row.get("symbol") or "").upper()
                direction = str(row.get("direction") or "").upper()
                if direction not in ("LONG", "SHORT"):
                    continue
                key = (mkey, sym, direction)
                if key in open_keys:
                    result["skipped_track"].append(f"{sym}:already_open")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = "already_open"
                    continue
                if open_count >= cap:
                    result["skipped_track"].append(f"{sym}:max_open_cap({cap})")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = f"max_open_cap({cap})"
                    continue
                dk = (mkey, direction)
                if radar_dir_counts.get(dk, 0) >= dir_cap:
                    result["skipped_track"].append(f"{sym}:max_radar_dir_cap({mkey}:{direction}:{dir_cap})")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = f"max_radar_dir_cap({mkey}:{direction}:{dir_cap})"
                    continue
                mkt_cap = _per_market_open_cap(mkey)
                if market_open_counts.get(mkey, 0) >= mkt_cap:
                    result["skipped_track"].append(f"{sym}:max_market_cap({mkey}:{mkt_cap})")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = f"max_market_cap({mkey}:{mkt_cap})"
                    continue
                entry_v = _safe_float(row.get("entry"))
                sl_v = _safe_float(row.get("sl"))
                tp1_v = _safe_float(row.get("tp1"))
                if entry_v is None or sl_v is None or tp1_v is None:
                    result["skipped_track"].append(f"{sym}:missing_levels")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = "missing_levels"
                    continue
                pr = evaluate_portfolio_risk(
                    symbol=sym,
                    market=mkey,
                    direction=direction,
                    candidate_risk_pct=cand_risk_pct,
                    capital_inr=cap_inr,
                    open_positions=portfolio_positions,
                    correlation_matrix=correlation_matrix,
                    drawdown_pct=dd_pct,
                    max_heat_pct=max_heat_pct,
                    max_cluster_same_dir=max_cluster_sd,
                )
                if not pr.get("allowed"):
                    blk_msg = (pr.get("blockers") or ["PORTFOLIO_RISK_BLOCKED"])[0]
                    result["skipped_track"].append(f"{sym}:{blk_msg[:96]}")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = blk_msg[:80]
                    continue
                tf_raw = str(row.get("timeframe") or "1h").lower().split("/")[0]
                from agents.execution.dynamic_sl_tp import get_rule_switches

                if tf_raw == "15m" and bool(get_rule_switches().get("disable_15m_signals", True)):
                    result["skipped_track"].append(f"{sym}:TIMEFRAME_15M_DISABLED")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = "TIMEFRAME_15M_DISABLED"
                    continue
                if tf_raw not in ("30m", "1h", "4h", "1d"):
                    tf_raw = "1h"
                strat_ver = str(row.get("strategy_version") or STRATEGY_VERSION)
                bar_ts = str(row.get("data_source_ts") or scanned_at_utc or "")
                det_sig_id = generate_signal_id(
                    sym,
                    f"SESSION_RADAR_{strat_ver}",
                    direction,
                    bar_ts,
                    date_ist_key,
                    version=strat_ver,
                )
                if det_sig_id in open_signal_ids:
                    result["skipped_track"].append(f"{sym}:duplicate_signal_id")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = "duplicate_signal_id"
                    continue
                raw_reg = str(row.get("regime") or "").strip().upper()
                clean_reg = raw_reg if raw_reg in _VALID_MARKET_REGIMES else "UNKNOWN"
                eff_mult = float(pr.get("size_multiplier") or 1.0)
                sug_qty, risk_inr = _compute_paper_risk_sizing(
                    entry_v,
                    sl_v,
                    capital_inr=cap_inr,
                    risk_pct=cand_risk_pct,
                    size_multiplier=eff_mult,
                    market=mkey,
                    symbol=sym,
                )
                payload: Dict[str, Any] = {
                    "signal_id": det_sig_id,
                    "symbol": sym,
                    "market": mkey,
                    "direction": direction,
                    "timeframe": tf_raw,
                    "entry": entry_v,
                    "sl": sl_v,
                    "tp1": tp1_v,
                    "strategy_variant": "SESSION_RADAR",
                    "strategy_version": strat_ver,
                    "regime_at_entry": clean_reg,
                    "session_status": str(row.get("session_status") or "UNKNOWN"),
                    "data_source": str(row.get("data_source") or ""),
                    "risk_pct": float(pr.get("effective_risk_pct") or cand_risk_pct),
                    "suggested_qty": sug_qty,
                    "risk_inr": risk_inr,
                    "capital_source": capital_source,
                    "engine_capital_snapshot_inr": round(cap_inr, 2),
                    "expires_at": compute_pending_expiry_iso(scanned_at_utc, tf_raw),
                }
                if row.get("atr") is not None:
                    payload["atr"] = float(row["atr"])
                if row.get("quality_score") is not None:
                    payload["quality_score"] = float(row["quality_score"])
                tp2_v = _safe_float(row.get("tp2"))
                if tp2_v is not None and tp2_v > 0:
                    payload["tp2"] = tp2_v
                ltp_ref = _safe_float(row.get("ltp_ref"))
                if ltp_ref is not None and ltp_ref > 0:
                    payload["current_price"] = ltp_ref
                try:
                    alert = track_paper_signal(payload)
                    aid = str(alert.get("id") or "")
                    if aid:
                        tracked_ids[f"{mkey}:{sym}:{direction}"] = aid
                    open_keys.add(key)
                    open_signal_ids.add(det_sig_id)
                    market_open_counts[mkey] = market_open_counts.get(mkey, 0) + 1
                    radar_dir_counts[dk] = radar_dir_counts.get(dk, 0) + 1
                    portfolio_positions.append({
                        "symbol": sym,
                        "market": mkey,
                        "direction": direction,
                        "risk_pct": float(pr.get("effective_risk_pct") or cand_risk_pct),
                    })
                    open_count += 1
                    result["auto_tracked"] += 1
                except ValueError as val_exc:
                    result["skipped_track"].append(f"{sym}:{str(val_exc)[:80]}")
                    track_skip_reasons[f"{mkey}:{sym}:{direction}"] = str(val_exc)[:80]
            result["portfolio_exposure"] = {
                "open_count": open_count,
                "max_open_global": cap,
                "open_heat_pct": round(sum(float(p.get("risk_pct") or 0.0) for p in portfolio_positions), 3),
                "max_heat_pct": max_heat_pct,
                "drawdown_pct": dd_pct,
                "by_market": dict(market_open_counts),
            }
        except Exception as tr_exc:
            result["errors"].append(f"auto_track: {str(tr_exc)[:120]}")
            logger.warning("[SessionRadar] Auto-track batch error: %s", tr_exc)

    result["tracked_ids"] = tracked_ids
    if send_telegram and not halt_active:
        for row in eligible:
            rk = f"{str(row.get('market') or '').upper()}:{str(row.get('symbol') or '').upper()}:{str(row.get('direction') or '').upper()}"
            if rk not in tracked_ids and rk in track_skip_reasons:
                row["track_skip_reason"] = track_skip_reasons[rk]
        try:
            from agents.notifications.telegram_alerts import send_session_radar_batch

            dd_min = int(dedup_minutes if dedup_minutes is not None else os.getenv("SESSION_RADAR_TG_DEDUP_MINUTES", "180"))
            result["tg_retry"] = drain_tg_retry_queue(send_fn=send_session_radar_batch, dedup_minutes=dd_min)
            tg_res = send_session_radar_batch(eligible, dedup_minutes=dd_min, tracked_ids=tracked_ids)
            result["sent"] = int(tg_res.get("sent") or 0)
            result["skipped_dedup"] = int(tg_res.get("skipped_dedup") or 0)
            outbox_owned = bool(tg_res.get("outbox_managed"))
            if tg_res.get("errors"):
                result["errors"].extend(tg_res["errors"])
                if not outbox_owned:
                    result["tg_retry_enqueued"] = enqueue_tg_retry(eligible, tracked_ids=tracked_ids, error=str(tg_res["errors"][0]))
                _update_scanner_health(telegram_last_status="outbox_managed" if outbox_owned else "error_queued")
            else:
                _update_scanner_health(telegram_last_status="outbox_queued" if (outbox_owned and result["sent"] == 0) else "ok")
        except Exception as tg_exc:
            err_s = str(tg_exc)[:120]
            result["errors"].append(f"telegram: {err_s}")
            result["tg_retry_enqueued"] = enqueue_tg_retry(eligible, tracked_ids=tracked_ids, error=err_s)
            _update_scanner_health(telegram_last_status="error_queued")
            logger.warning("[SessionRadar] Telegram dispatch error: %s", tg_exc)

    return result
