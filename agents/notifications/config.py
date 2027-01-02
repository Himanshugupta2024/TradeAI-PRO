"""Dynamic runtime configuration for the Telegram Trading & System Command Center.

Zero secrets are ever stored in runtime_state or returned by API payloads.
Tokens and chat IDs are read dynamically from environment variables on every call
so config updates and tests never get stuck behind import-time snapshots.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Tuple

logger = logging.getLogger(__name__)

CONFIG_STATE_KEY = "telegram_config:v1"

PRIORITY_RANK = {
    "CRITICAL": 1,
    "HIGH": 2,
    "MEDIUM": 3,
    "LOW": 4,
}

# Canonical category registry: (channel, chat_target, default_priority, default_enabled, default_dedup_min, default_max_attempts)
CATEGORY_DEFAULTS: Dict[str, Dict[str, Any]] = {
    # ── TRADING channel ──
    "SL_HIT":            {"channel": "TRADING", "chat_target": "TRADING", "priority": "CRITICAL", "enabled": True,  "dedup_minutes": 1440, "max_attempts": 6},
    "LIQUIDATED":        {"channel": "TRADING", "chat_target": "TRADING", "priority": "CRITICAL", "enabled": True,  "dedup_minutes": 1440, "max_attempts": 6},
    "ENTRY_TRIGGERED":   {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "TP1_HIT":           {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "TP2_HIT":           {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "BE_TRAIL_EXIT":     {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "MANUAL_EXIT":       {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "TRADE_CLOSED":      {"channel": "TRADING", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "SL_TRAILED":        {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 1440, "max_attempts": 4},
    "SL_MOVED_BE":       {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 1440, "max_attempts": 4},
    "EXPIRED":           {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 1440, "max_attempts": 4},
    "REGISTERED":        {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 1440, "max_attempts": 5},
    "APPROVED_SETUP":    {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 180,  "max_attempts": 4},
    "SETUP_INVALIDATED": {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 180,  "max_attempts": 4},
    "TRADE_EXPIRED":     {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 1440, "max_attempts": 4},
    "NEWS_RISK":         {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 120,  "max_attempts": 4},
    "SIGNAL_ALERT":      {"channel": "TRADING", "chat_target": "TRADING", "priority": "MEDIUM",   "enabled": True,  "dedup_minutes": 60,   "max_attempts": 4},
    "WHALE_SPIKE":       {"channel": "TRADING", "chat_target": "TRADING", "priority": "LOW",      "enabled": False, "dedup_minutes": 60,   "max_attempts": 3},
    "MEME_SEASON":       {"channel": "TRADING", "chat_target": "TRADING", "priority": "LOW",      "enabled": False, "dedup_minutes": 360,  "max_attempts": 3},
    # ── RISK channel ──
    "DAILY_HALT":        {"channel": "RISK", "chat_target": "TRADING", "priority": "CRITICAL", "enabled": True, "dedup_minutes": 1440, "max_attempts": 6},
    "CIRCUIT_BREAKER":   {"channel": "RISK", "chat_target": "TRADING", "priority": "CRITICAL", "enabled": True, "dedup_minutes": 1440, "max_attempts": 6},
    "RISK_WARNING":      {"channel": "RISK", "chat_target": "TRADING", "priority": "HIGH",     "enabled": True, "dedup_minutes": 180,  "max_attempts": 5},
    # ── AI_INTELLIGENCE channel ──
    "ML_FAILURE":             {"channel": "AI_INTELLIGENCE", "chat_target": "SYSTEM", "priority": "HIGH",   "enabled": True, "dedup_minutes": 360, "max_attempts": 5},
    "PREDICTION_HEALTH_FAIL": {"channel": "AI_INTELLIGENCE", "chat_target": "SYSTEM", "priority": "HIGH",   "enabled": True, "dedup_minutes": 360, "max_attempts": 5},
    "ML_GATED_CHANGE":        {"channel": "AI_INTELLIGENCE", "chat_target": "SYSTEM", "priority": "MEDIUM", "enabled": True, "dedup_minutes": 360, "max_attempts": 4},
    "DRIFT_WARNING":          {"channel": "AI_INTELLIGENCE", "chat_target": "SYSTEM", "priority": "MEDIUM", "enabled": True, "dedup_minutes": 720, "max_attempts": 4},
    # ── SYSTEM_HEALTH channel ──
    "DB_DOWN":                 {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "CRITICAL", "enabled": True, "dedup_minutes": 360, "max_attempts": 6},
    "API_DOWN":                {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "CRITICAL", "enabled": True, "dedup_minutes": 360, "max_attempts": 6},
    "HEARTBEAT_MISSED":        {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "CRITICAL", "enabled": True, "dedup_minutes": 360, "max_attempts": 6},
    "DATA_FEED_FAILURE":       {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "HIGH",     "enabled": True, "dedup_minutes": 360, "max_attempts": 5},
    "CRON_FAILURE":            {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "HIGH",     "enabled": True, "dedup_minutes": 360, "max_attempts": 5},
    "DAEMON_FAILURE":          {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "HIGH",     "enabled": True, "dedup_minutes": 360, "max_attempts": 5},
    "SERVICE_RECOVERED":       {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "MEDIUM",   "enabled": True, "dedup_minutes": 30,  "max_attempts": 5},
    "FEED_RECOVERED":          {"channel": "SYSTEM_HEALTH", "chat_target": "SYSTEM", "priority": "MEDIUM",   "enabled": True, "dedup_minutes": 30,  "max_attempts": 5},
    # ── REPORTS channel ──
    "DAILY_SUMMARY":  {"channel": "REPORTS", "chat_target": "TRADING", "priority": "LOW", "enabled": True, "dedup_minutes": 1200, "max_attempts": 4},
    "WEEKLY_SUMMARY": {"channel": "REPORTS", "chat_target": "TRADING", "priority": "LOW", "enabled": True, "dedup_minutes": 8640, "max_attempts": 4},
    # ── Diagnostics ──
    "TEST_ALERT":     {"channel": "SYSTEM_HEALTH", "chat_target": "TRADING", "priority": "MEDIUM", "enabled": True, "dedup_minutes": 0, "max_attempts": 2},
}

DEFAULT_RUNTIME_SETTINGS: Dict[str, Any] = {
    "daily_summary_ist": "23:30",      # HH:MM IST
    "weekly_summary_day": 6,           # Sunday (Monday=0..Sunday=6)
    "weekly_summary_ist": "20:00",     # HH:MM IST
    "incident_reminder_minutes": 360,  # Re-alert OPEN incident after 6h
    "retention_sent_days": 30,
    "min_dispatch_interval_ms": 1000,  # ~1 msg/sec pacing per chat
    "categories": {},
}


def get_bot_token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def is_system_trading_fallback_allowed() -> bool:
    """System alerts NEVER fall back into the Trading chat unless explicitly opted in."""
    return os.getenv("TELEGRAM_SYSTEM_ALLOW_TRADING_FALLBACK", "false").strip().lower() in {"1", "true", "yes", "on"}


def get_chat_id(target: str = "TRADING") -> str:
    """Resolve Trading or System chat ID dynamically.

    SYSTEM alerts stay strictly isolated (empty string when TELEGRAM_SYSTEM_CHAT_ID is unset)
    so system/heartbeat/recovery messages never pollute the Trading channel.
    """
    tgt = str(target or "TRADING").strip().upper()
    fallback = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tgt == "SYSTEM":
        sys_chat = os.getenv("TELEGRAM_SYSTEM_CHAT_ID", "").strip()
        if sys_chat:
            return sys_chat
        return fallback if is_system_trading_fallback_allowed() else ""
    return os.getenv("TELEGRAM_TRADING_CHAT_ID", "").strip() or fallback


def get_all_authorized_chat_ids() -> set[str]:
    """Return every chat ID allowed to invoke read-only Telegram bot commands."""
    allowed: set[str] = set()
    for env_name in ("TELEGRAM_CHAT_ID", "TELEGRAM_TRADING_CHAT_ID", "TELEGRAM_SYSTEM_CHAT_ID"):
        val = os.getenv(env_name, "").strip()
        if val:
            allowed.add(val)
    extra = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
    for part in extra.split(","):
        s = part.strip()
        if s:
            allowed.add(s)
    return allowed


def is_alerts_enabled() -> bool:
    return os.getenv("TELEGRAM_ALERTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def is_token_and_chat_configured(target: str = "TRADING") -> bool:
    return bool(get_bot_token() and get_chat_id(target))


def get_env_status_summary() -> Dict[str, Any]:
    """Non-secret status summary safe for Admin Console & /api/admin/telegram/overview."""
    default_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    trading_chat = os.getenv("TELEGRAM_TRADING_CHAT_ID", "").strip()
    system_chat = os.getenv("TELEGRAM_SYSTEM_CHAT_ID", "").strip()
    sys_fallback_on = is_system_trading_fallback_allowed()
    return {
        "enabled": is_alerts_enabled(),
        "token_set": bool(get_bot_token()),
        "default_chat_set": bool(default_chat),
        "trading_chat_set": bool(trading_chat or default_chat),
        "system_chat_set": bool(system_chat or (default_chat and sys_fallback_on)),
        "system_alerts_on_demand_only": not bool(system_chat or (default_chat and sys_fallback_on)),
        "dual_chat_split": bool(trading_chat and system_chat and trading_chat != system_chat),
        "webhook_secret_set": bool(os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()),
        "lifecycle_auto_push": os.getenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true").strip().lower() not in {"0", "false", "no", "off"},
        "session_radar_alerts": os.getenv("TELEGRAM_SESSION_RADAR_ALERTS", "true").strip().lower() not in {"0", "false", "no", "off"},
    }


def _load_runtime_raw() -> Dict[str, Any]:
    try:
        from db.runtime_state import get_runtime_state

        raw = get_runtime_state(CONFIG_STATE_KEY)
        return raw if isinstance(raw, dict) else {}
    except Exception as exc:
        logger.debug("[TG Config] runtime_state read skipped: %s", exc)
        return {}


def get_effective_config() -> Dict[str, Any]:
    """Merge runtime_state['telegram_config:v1'] overrides over safe defaults."""
    raw = _load_runtime_raw()
    cats_ov = raw.get("categories") if isinstance(raw.get("categories"), dict) else {}
    categories: Dict[str, Dict[str, Any]] = {}
    for cat, base in CATEGORY_DEFAULTS.items():
        ov = cats_ov.get(cat) if isinstance(cats_ov.get(cat), dict) else {}
        categories[cat] = {
            "category": cat,
            "channel": base["channel"],
            "chat_target": base["chat_target"],
            "priority": base["priority"],
            "enabled": bool(ov["enabled"]) if "enabled" in ov else bool(base["enabled"]),
            "dedup_minutes": int(ov["dedup_minutes"]) if "dedup_minutes" in ov else int(base["dedup_minutes"]),
            "max_attempts": int(ov["max_attempts"]) if "max_attempts" in ov else int(base["max_attempts"]),
        }
    return {
        "daily_summary_ist": str(raw.get("daily_summary_ist") or DEFAULT_RUNTIME_SETTINGS["daily_summary_ist"]),
        "weekly_summary_day": int(raw["weekly_summary_day"]) if "weekly_summary_day" in raw else DEFAULT_RUNTIME_SETTINGS["weekly_summary_day"],
        "weekly_summary_ist": str(raw.get("weekly_summary_ist") or DEFAULT_RUNTIME_SETTINGS["weekly_summary_ist"]),
        "incident_reminder_minutes": int(raw.get("incident_reminder_minutes") or DEFAULT_RUNTIME_SETTINGS["incident_reminder_minutes"]),
        "retention_sent_days": int(raw.get("retention_sent_days") or DEFAULT_RUNTIME_SETTINGS["retention_sent_days"]),
        "min_dispatch_interval_ms": int(raw.get("min_dispatch_interval_ms") or DEFAULT_RUNTIME_SETTINGS["min_dispatch_interval_ms"]),
        "categories": categories,
    }


def get_category_policy(category: str) -> Dict[str, Any]:
    cat_u = str(category or "SIGNAL_ALERT").strip().upper()
    cfg = get_effective_config()
    if cat_u in cfg["categories"]:
        return cfg["categories"][cat_u]
    return {
        "category": cat_u,
        "channel": "TRADING",
        "chat_target": "TRADING",
        "priority": "MEDIUM",
        "enabled": True,
        "dedup_minutes": 60,
        "max_attempts": 4,
    }


def _validate_hhmm(raw: str, field_name: str) -> str:
    s = str(raw or "").strip()
    parts = s.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"{field_name} must be HH:MM (24-hour IST)")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"{field_name} out of range (00:00-23:59)")
    return f"{hh:02d}:{mm:02d}"


def save_runtime_config(updates: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
    """Validate and persist non-secret Telegram notification settings."""
    if not isinstance(updates, dict):
        return False, "Payload must be a JSON object.", get_effective_config()

    current = _load_runtime_raw()
    new_raw: Dict[str, Any] = {
        "daily_summary_ist": current.get("daily_summary_ist", DEFAULT_RUNTIME_SETTINGS["daily_summary_ist"]),
        "weekly_summary_day": current.get("weekly_summary_day", DEFAULT_RUNTIME_SETTINGS["weekly_summary_day"]),
        "weekly_summary_ist": current.get("weekly_summary_ist", DEFAULT_RUNTIME_SETTINGS["weekly_summary_ist"]),
        "incident_reminder_minutes": current.get("incident_reminder_minutes", DEFAULT_RUNTIME_SETTINGS["incident_reminder_minutes"]),
        "retention_sent_days": current.get("retention_sent_days", DEFAULT_RUNTIME_SETTINGS["retention_sent_days"]),
        "min_dispatch_interval_ms": current.get("min_dispatch_interval_ms", DEFAULT_RUNTIME_SETTINGS["min_dispatch_interval_ms"]),
        "categories": dict(current.get("categories") or {}),
    }

    # Explicitly reject any accidental secret fields
    forbidden = {"token", "bot_token", "telegram_bot_token", "chat_id", "telegram_chat_id", "api_key", "secret"}
    for k in updates.keys():
        if str(k).strip().lower() in forbidden:
            return False, f"Secrets/chat IDs cannot be stored in DB config (rejected field: {k}).", get_effective_config()

    try:
        if "daily_summary_ist" in updates:
            new_raw["daily_summary_ist"] = _validate_hhmm(updates["daily_summary_ist"], "daily_summary_ist")
        if "weekly_summary_ist" in updates:
            new_raw["weekly_summary_ist"] = _validate_hhmm(updates["weekly_summary_ist"], "weekly_summary_ist")
        if "weekly_summary_day" in updates:
            wd = int(updates["weekly_summary_day"])
            if not (0 <= wd <= 6):
                raise ValueError("weekly_summary_day must be 0 (Mon) through 6 (Sun)")
            new_raw["weekly_summary_day"] = wd
        if "incident_reminder_minutes" in updates:
            rem = int(updates["incident_reminder_minutes"])
            if not (30 <= rem <= 10080):
                raise ValueError("incident_reminder_minutes must be 30..10080")
            new_raw["incident_reminder_minutes"] = rem
        if "retention_sent_days" in updates:
            ret = int(updates["retention_sent_days"])
            if not (1 <= ret <= 90):
                raise ValueError("retention_sent_days must be 1..90")
            new_raw["retention_sent_days"] = ret
        if "min_dispatch_interval_ms" in updates:
            ms = int(updates["min_dispatch_interval_ms"])
            if not (0 <= ms <= 5000):
                raise ValueError("min_dispatch_interval_ms must be 0..5000")
            new_raw["min_dispatch_interval_ms"] = ms

        if "categories" in updates:
            if not isinstance(updates["categories"], dict):
                raise ValueError("categories must be an object mapping category -> settings")
            for raw_cat, ov in updates["categories"].items():
                cat = str(raw_cat or "").strip().upper()
                if cat not in CATEGORY_DEFAULTS:
                    raise ValueError(f"Unknown alert category: {cat}")
                if not isinstance(ov, dict):
                    raise ValueError(f"Settings for {cat} must be an object")
                cur_cat = dict(new_raw["categories"].get(cat) or {})
                if "enabled" in ov:
                    cur_cat["enabled"] = bool(ov["enabled"])
                if "dedup_minutes" in ov:
                    dm = int(ov["dedup_minutes"])
                    if not (0 <= dm <= 10080):
                        raise ValueError(f"{cat}.dedup_minutes must be 0..10080")
                    cur_cat["dedup_minutes"] = dm
                if "max_attempts" in ov:
                    ma = int(ov["max_attempts"])
                    if not (1 <= ma <= 10):
                        raise ValueError(f"{cat}.max_attempts must be 1..10")
                    cur_cat["max_attempts"] = ma
                new_raw["categories"][cat] = cur_cat
    except (TypeError, ValueError) as exc:
        return False, str(exc), get_effective_config()

    try:
        from db.runtime_state import set_runtime_state

        ok = set_runtime_state(CONFIG_STATE_KEY, new_raw)
        if not ok:
            return False, "Failed to persist telegram_config:v1 to database.", get_effective_config()
    except Exception as exc:
        return False, f"DB persist error: {str(exc)[:140]}", get_effective_config()

    return True, "Telegram configuration updated.", get_effective_config()
