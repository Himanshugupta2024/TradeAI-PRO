"""Telegram alert system for TradeAI PRO.

Completely free — uses Telegram Bot API (no paid tier).

Setup (one-time, 2 minutes):
1. Open Telegram → search @BotFather → /newbot → copy the TOKEN
2. Open your bot, send any message, then visit:
   https://api.telegram.org/bot<TOKEN>/getUpdates
   Copy your "chat_id" from the response.
3. Add to your .env:
   TELEGRAM_BOT_TOKEN=your_token_here
   TELEGRAM_CHAT_ID=your_chat_id_here
4. Optional: TELEGRAM_ALERTS_ENABLED=true (default: false until configured)

The module silently no-ops if env vars are missing — safe to deploy.
"""

from __future__ import annotations

import hashlib
import html
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

import requests

from db.connection import SessionLocal
from db.models import TelegramAlertLog

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_DEFAULT_DASHBOARD_URL = "https://tradeai-pro.tradingpro.workers.dev"

_BOT_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "")
_CHAT_ID     = os.getenv("TELEGRAM_CHAT_ID", "")
_ENABLED     = os.getenv("TELEGRAM_ALERTS_ENABLED", "false").lower() == "true"
_API_BASE    = "https://api.telegram.org/bot"

# Minimum gap between alerts for the same symbol (prevents rapid-fire spam)
_DEDUP_MINUTES = int(os.getenv("TELEGRAM_DEDUP_MINUTES", "60"))
_LIFECYCLE_EVENTS = {
    "ENTRY_TRIGGERED",
    "TP1_HIT",
    "TP2_HIT",
    "SL_HIT",
    "SL_TRAILED",
    "SL_MOVED_BE",
    "LIQUIDATED",
    "BE_TRAIL_EXIT",
    "MANUAL_EXIT",
    "EXPIRED",
}
_MEM_SENT_TS: dict[tuple[str, str], float] = {}

# Signal emojis
_SIGNAL_EMOJI = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⏸"}
_RISK_EMOJI   = {"HIGH": "⚠️", "MEDIUM": "🔶", "LOW": "🔷"}
_LIFECYCLE_EMOJI = {
    "REGISTERED": "🆕",
    "ENTRY_TRIGGERED": "🎯",
    "TP1_HIT": "✅",
    "TP2_HIT": "🏆",
    "SL_HIT": "🛑",
    "SL_TRAILED": "📐",
    "SL_MOVED_BE": "🛡️",
    "LIQUIDATED": "💥",
    "BE_TRAIL_EXIT": "⚖️",
    "EXPIRED": "⌛",
}
_LIFECYCLE_TITLES = {
    "REGISTERED": "NEW PAPER TRADE",
    "ENTRY_TRIGGERED": "ENTRY TRIGGERED",
    "TP1_HIT": "TP1 HIT · SL → BE",
    "TP2_HIT": "TP2 HIT · FULL TARGET",
    "SL_HIT": "STOP LOSS HIT",
    "SL_TRAILED": "SL UPDATED (TRAILED)",
    "SL_MOVED_BE": "SL UPDATED → BE",
    "LIQUIDATED": "LIQUIDATED (PAPER)",
    "BE_TRAIL_EXIT": "BE / TRAIL EXIT",
    "MANUAL_EXIT": "MANUAL EXIT",
    "EXPIRED": "SETUP EXPIRED",
    "PENDING": "NEW PAPER SETUP",
    "ACTIVE": "ACTIVE PAPER TRADE",
}
_CLOSED_STATUSES = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"}


def _is_blocked_in_pytest() -> bool:
    """Block unmocked outbound Telegram HTTP during pytest runs so test data never hits live channels."""
    if not os.getenv("PYTEST_CURRENT_TEST"):
        return False
    if os.getenv("TELEGRAM_ALLOW_TEST_HTTP", "") == "1":
        return False
    return getattr(requests.post, "__module__", "").startswith("requests")


def _fmt_tg_price(val: object, symbol: str = "") -> str:
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if num != num:  # NaN
        return "—"
    sym_u = str(symbol or "").upper()
    if ("/" in sym_u or sym_u.endswith("_USD")) and "JPY" not in sym_u and abs(num) < 20:
        return f"{num:.5f}"
    an = abs(num)
    if an > 0 and an < 0.001:
        return f"{num:.8f}"
    if an < 0.1:
        return f"{num:.5f}"
    if an < 10:
        return f"{num:.4f}"
    return f"{num:,.2f}"


def _fmt_event_ist(ts_raw: object = None) -> str:
    dt: Optional[datetime] = None
    if isinstance(ts_raw, str) and ts_raw.strip():
        try:
            dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(_IST)
    return dt.astimezone(_IST).strftime("%d %b, %I:%M %p IST")


def _resolve_market_bucket(alert: dict) -> str:
    raw = str(alert.get("market") or "").strip().upper()
    if raw in {"CRYPTO", "FOREX", "COMMODITY", "NSE", "FUTURES"}:
        return raw
    sym = str(alert.get("symbol") or "").upper()
    if "/" in sym or sym.endswith("=X"):
        return "FOREX"
    if sym.endswith("USDT"):
        return "CRYPTO"
    if sym in {"GOLD", "SILVER", "CRUDEOIL", "BRENT", "NATURALGAS", "COPPER"}:
        return "COMMODITY"
    return raw or "PAPER"


def _build_chart_reply_markup(alert: dict) -> Optional[dict]:
    """Build an inline Open Chart button using a validated https:// base URL."""
    base = os.getenv("TELEGRAM_DASHBOARD_BASE_URL", _DEFAULT_DASHBOARD_URL).strip().rstrip("/")
    if not base.startswith("https://"):
        return None
    bucket = _resolve_market_bucket(alert)
    sym = str(alert.get("symbol") or "").strip().upper()
    tf = str(alert.get("timeframe") or "1h").strip().lower()
    if tf == "1day":
        tf = "1d"
    if bucket == "CRYPTO" and sym:
        url = f"{base}/crypto?symbol={quote(sym, safe='')}&tf={quote(tf, safe='')}"
        label = f"📊 Open {sym} ({tf.upper()})"
    elif bucket == "FOREX":
        url = f"{base}/#forex"
        label = f"📊 Open Forex Terminal"
    elif bucket == "COMMODITY":
        url = f"{base}/#commodity"
        label = f"📊 Open Commodities"
    else:
        url = f"{base}/#portfolio"
        label = "📊 Open Paper Desk"
    return {"inline_keyboard": [[{"text": label, "url": url}]]}


def format_lifecycle_event_html(alert: dict, ev: Optional[dict] = None) -> str:
    """Format a structured, HTML-escaped Telegram card for paper lifecycle alerts (zero fabricated values)."""
    ev = ev or {}
    ev_type = str(ev.get("type") or alert.get("status") or "PENDING").upper()
    emoji = _LIFECYCLE_EMOJI.get(ev_type, "🔔")
    title = _LIFECYCLE_TITLES.get(ev_type, ev_type.replace("_", " "))
    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    direction = str(alert.get("direction") or "LONG").upper()
    dir_badge = "🟢 <b>LONG</b>" if direction == "LONG" else "🔴 <b>SHORT</b>"
    tf = str(alert.get("timeframe") or "1h").upper()
    bucket = _resolve_market_bucket(alert)
    status = str(alert.get("status") or ev_type).upper()

    entry_v = alert.get("entry")
    orig_sl_v = alert.get("original_sl") if alert.get("original_sl") is not None else alert.get("current_sl")
    curr_sl_v = alert.get("current_sl") if alert.get("current_sl") is not None else orig_sl_v
    tp1_v = alert.get("tp1")
    tp2_v = alert.get("tp2")

    entry_f = float(entry_v) if entry_v is not None else 0.0
    orig_sl_f = float(orig_sl_v) if orig_sl_v is not None else 0.0
    risk_f = abs(entry_f - orig_sl_f) if (entry_f > 0 and orig_sl_f > 0) else 0.0
    sl_pct = (risk_f / entry_f * 100.0) if entry_f > 0 and risk_f > 0 else None

    be_active = bool(alert.get("breakeven_active"))
    rr1 = alert.get("rr_tp1")
    rr2 = alert.get("rr_tp2")

    if be_active and ev_type in {"TP1_HIT", "BE_TRAIL_EXIT", "TP2_HIT"}:
        sl_note = "BE locked"
    elif sl_pct is not None:
        sl_note = f"risk {sl_pct:.2f}%"
    else:
        sl_note = ""

    ev_hist_types = {
        str((e or {}).get("type") or "").upper()
        for e in (alert.get("events") or [])
        if isinstance(e, dict)
    }
    tp1_hit_flag = status in {"TP1_HIT", "TP2_HIT"} or ev_type == "TP1_HIT" or "TP1_HIT" in ev_hist_types
    tp2_hit_flag = status == "TP2_HIT" or ev_type == "TP2_HIT" or "TP2_HIT" in ev_hist_types
    tp1_note = f"1:{rr1}" if rr1 is not None else ""
    if tp1_hit_flag:
        tp1_note = f"{tp1_note} · HIT" if tp1_note else "HIT"
    tp2_note = f"1:{rr2}" if rr2 is not None else ""
    if tp2_hit_flag:
        tp2_note = f"{tp2_note} · HIT" if tp2_note else "HIT"

    entry_s = _fmt_tg_price(entry_v, sym)
    sl_s = _fmt_tg_price(curr_sl_v, sym)
    tp1_s = _fmt_tg_price(tp1_v, sym)
    tp2_s = _fmt_tg_price(tp2_v, sym)
    px_w = max(len(entry_s), len(sl_s), len(tp1_s), len(tp2_s))

    table_lines = [
        f"Entry : {entry_s.rjust(px_w)}",
        f"SL    : {sl_s.rjust(px_w)}" + (f"  ({sl_note})" if sl_note else ""),
        f"TP1   : {tp1_s.rjust(px_w)}" + (f"  ({tp1_note})" if tp1_note else ""),
        f"TP2   : {tp2_s.rjust(px_w)}" + (f"  ({tp2_note})" if tp2_note else ""),
    ]
    pre_block = html.escape("\n".join(table_lines))

    lines = [
        f"{emoji} <b>{html.escape(title)}</b>",
        f"<b>{html.escape(sym)}</b> · {dir_badge} · <code>{html.escape(tf)}</code> · {html.escape(bucket)}",
        "",
        f"<pre>{pre_block}</pre>",
    ]

    # Outcome / status detail line
    cost_r_val: Optional[float] = None
    cost_bps_val: Optional[float] = None
    try:
        from agents.execution.signal_lifecycle import _resolve_alert_cost_r

        c_dec, _c_src, c_bps = _resolve_alert_cost_r(alert)
        if c_dec is not None:
            cost_r_val = float(c_dec)
            cost_bps_val = c_bps
    except Exception:
        cost_r_val = None

    if ev_type == "TP1_HIT":
        scaled = max(0, min(90, int(alert.get("scaled_out_pct") or 0)))
        if scaled > 0:
            tp1_pts_raw = alert.get("realized_tp1_pts")
            booked_txt = ""
            if isinstance(tp1_pts_raw, (int, float)):
                tp1_pts_f = float(tp1_pts_raw)
                ps = "+" if tp1_pts_f >= 0 else ""
                booked_txt = f" ({ps}{_fmt_tg_price(tp1_pts_f, sym)} pts)"
                if risk_f > 0:
                    booked_txt = f" ({ps}{_fmt_tg_price(tp1_pts_f, sym)} pts · {tp1_pts_f / risk_f:+.2f}R)"
            lines.append(f"📌 <b>{scaled}% booked{html.escape(booked_txt)}</b> · Runner <b>{100 - scaled}% open</b> · SL → BE")
        else:
            lines.append("📌 Runner <b>100% open</b> (0% booked) · SL → fee-adj. BE")
    elif ev_type in _CLOSED_STATUSES or (status in _CLOSED_STATUSES and alert.get("points_booked") is not None):
        exit_px = ev.get("price")
        pts_raw = alert.get("points_booked")
        ca_pnl = alert.get("cost_assessment") if isinstance(alert.get("cost_assessment"), dict) else {}
        full_cr_pnl = alert.get("full_cost_r")
        if full_cr_pnl is None:
            full_cr_pnl = ca_pnl.get("full_cost_r")
        gross_r_val = (float(pts_raw) / risk_f) if (pts_raw is not None and risk_f > 0) else None
        net_fee_r = (gross_r_val - cost_r_val) if (gross_r_val is not None and cost_r_val is not None) else None
        net_full_r = (
            (gross_r_val - float(full_cr_pnl))
            if (gross_r_val is not None and isinstance(full_cr_pnl, (int, float)))
            else None
        )
        verdict_metric = net_full_r if net_full_r is not None else (net_fee_r if net_fee_r is not None else gross_r_val)
        if verdict_metric is not None:
            if verdict_metric > 1e-4:
                lines.append("🟢 <b>RESULT: PROFIT (paper)</b>")
            elif verdict_metric < -1e-4:
                lines.append(
                    "🔴 <b>RESULT: LOSS after est. costs (paper)</b>"
                    if (gross_r_val is not None and gross_r_val >= -1e-4)
                    else "🔴 <b>RESULT: LOSS (paper)</b>"
                )
            else:
                lines.append("⚪ <b>RESULT: BREAKEVEN (paper)</b>")
        elif pts_raw is not None:
            if float(pts_raw) > 1e-9:
                lines.append("🟢 <b>RESULT: PROFIT (paper)</b>")
            elif float(pts_raw) < -1e-9:
                lines.append("🔴 <b>RESULT: LOSS (paper)</b>")
            else:
                lines.append("⚪ <b>RESULT: BREAKEVEN (paper)</b>")

        result_parts = []
        if exit_px is not None:
            result_parts.append(f"Exit <code>{html.escape(_fmt_tg_price(exit_px, sym))}</code>")
        if pts_raw is not None:
            pts_f = float(pts_raw)
            ps = "+" if pts_f >= 0 else ""
            pct_txt = f" ({(pts_f / entry_f * 100.0):+.2f}%)" if entry_f > 0 else ""
            result_parts.append(f"{ps}{_fmt_tg_price(pts_f, sym)} pts{pct_txt}")
        if result_parts:
            lines.append("📌 " + " · ".join(result_parts))
        if gross_r_val is not None:
            r_parts = [f"Gross <b>{gross_r_val:+.2f}R</b>"]
            if net_fee_r is not None:
                r_parts.append(f"Net* <b>{net_fee_r:+.2f}R</b>")
            if net_full_r is not None:
                r_parts.append(f"Est. Net <b>{net_full_r:+.2f}R</b>")
            r_parts.append("Rem 0% · CLOSED")
            lines.append("📊 " + " · ".join(r_parts))
    elif ev_type in ("SL_TRAILED", "SL_MOVED_BE"):
        sl_upd_px = ev.get("price") if ev.get("price") is not None else curr_sl_v
        lines.append(f"📌 SL updated → <code>{html.escape(_fmt_tg_price(sl_upd_px, sym))}</code> (runner open · paper)")
    elif ev_type == "ENTRY_TRIGGERED":
        if ev.get("price") is not None:
            lines.append(f"📌 Filled @ <code>{html.escape(_fmt_tg_price(ev.get('price'), sym))}</code> (paper)")

    # Real strategy / trail / regime / quality context (omit blanks & UNKNOWN)
    ctx_parts = []
    strat = str(alert.get("strategy_variant") or "").strip().upper()
    trail = str(alert.get("trail_mode") or "").strip().upper()
    if strat and strat != "UNKNOWN":
        ctx_parts.append(f"{strat} · {trail}" if trail else strat)
    elif trail:
        ctx_parts.append(f"Trail {trail}")
    reg = str(alert.get("regime_at_entry") or "").strip().upper()
    if reg and reg not in {"UNKNOWN", "NONE"}:
        ctx_parts.append(f"Regime: {reg}")
    qs = alert.get("quality_score")
    if isinstance(qs, (int, float)) and float(qs) > 0:
        ctx_parts.append(f"QS {float(qs):.0f} (not validated)")
    if ctx_parts:
        lines.append("⚙️ " + html.escape(" | ".join(ctx_parts)))

    ca = alert.get("cost_assessment") if isinstance(alert.get("cost_assessment"), dict) else {}
    full_cr_raw = alert.get("full_cost_r")
    if full_cr_raw is None:
        full_cr_raw = ca.get("full_cost_r")
    warn_cost_r = float(full_cr_raw) if isinstance(full_cr_raw, (int, float)) else cost_r_val
    warn_bps = ca.get("full_cost_bps_rt") if isinstance(full_cr_raw, (int, float)) else cost_bps_val
    if warn_cost_r is not None and warn_cost_r > 0.20:
        bps_label = "bps est. RT" if isinstance(full_cr_raw, (int, float)) else "bps fee"
        bps_txt = f" ({float(warn_bps):.0f} {bps_label})" if warn_bps is not None else ""
        sl_txt = f" · SL {sl_pct:.2f}%" if sl_pct is not None else ""
        lines.append(f"⚠️ <i>High cost drag: {warn_cost_r:.2f}R{html.escape(bps_txt)}{html.escape(sl_txt)}</i>")

    aid_short = str(alert.get("id") or "").strip()[:10]
    ev_ts_raw = ev.get("timestamp") or alert.get("updated_at") or alert.get("created_at")
    ts_str = _fmt_event_ist(ev_ts_raw)
    delayed_tag = ""
    if ev_type in _LIFECYCLE_EVENTS and ev_ts_raw:
        try:
            ev_dt = datetime.fromisoformat(str(ev_ts_raw).strip().replace("Z", "+00:00"))
            if ev_dt.tzinfo is None:
                ev_dt = ev_dt.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - ev_dt.astimezone(timezone.utc)).total_seconds() > 7200:
                delayed_tag = " (Delayed replay)"
        except Exception:
            pass
    id_part = f" · <code>#{html.escape(aid_short)}</code>" if aid_short else ""
    lines.append(f"🕐 {html.escape(ts_str + delayed_tag)}{id_part}")
    lines.append("<i>TradeAI PRO · Paper only (not financial advice)</i>")
    return "\n".join(lines)


def is_configured() -> bool:
    """Return True only when bot token and at least one chat ID are set (dynamic env read)."""
    return bool(
        (os.getenv("TELEGRAM_BOT_TOKEN", "") or _BOT_TOKEN).strip()
        and (
            os.getenv("TELEGRAM_TRADING_CHAT_ID", "")
            or os.getenv("TELEGRAM_CHAT_ID", "")
            or _CHAT_ID
        ).strip()
    )


def _dynamic_enabled() -> bool:
    if _ENABLED:
        return True
    return os.getenv("TELEGRAM_ALERTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def is_lifecycle_auto_push_enabled() -> bool:
    """Opt-out switch for automatic paper lifecycle Telegram pushes."""
    return os.getenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true").strip().lower() not in {"0", "false", "no", "off"}


def is_session_radar_alerts_enabled() -> bool:
    """Opt-out switch for Session Radar APPROVED_PAPER Telegram alerts."""
    return os.getenv("TELEGRAM_SESSION_RADAR_ALERTS", "true").strip().lower() not in {"0", "false", "no", "off"}


def _legacy_signal_key(signal: str) -> str:
    """Keep legacy telegram_alert_log.signal strictly within PostgreSQL VARCHAR(10)."""
    s = str(signal or "").strip().upper()
    if len(s) <= 10:
        return s
    return "H_" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]


def _use_outbox_mode() -> bool:
    if os.getenv("TELEGRAM_USE_LEGACY_DIRECT", "false").strip().lower() == "true":
        return False
    if os.getenv("PYTEST_CURRENT_TEST"):
        return os.getenv("TELEGRAM_USE_OUTBOX_IN_TESTS", "") == "1"
    return True


def _resolve_event_category(event_tag: str) -> str:
    tag_u = str(event_tag or "SIGNAL_ALERT").upper()
    if tag_u.startswith("SR_"):
        return "DAILY_HALT" if "DAILY_HALT" in tag_u else "APPROVED_SETUP"
    if tag_u.startswith("PD_"):
        return "TRADE_CLOSED"
    if tag_u.startswith("LC_"):
        return next(
            (
                c
                for c in (
                    "ENTRY_TRIGGERED",
                    "TP1_HIT",
                    "TP2_HIT",
                    "SL_HIT",
                    "SL_TRAILED",
                    "SL_MOVED_BE",
                    "BE_TRAIL_EXIT",
                    "MANUAL_EXIT",
                    "LIQUIDATED",
                    "REGISTERED",
                    "EXPIRED",
                    "CANCELLED",
                )
                if f"_{c}" in tag_u
            ),
            "SIGNAL_ALERT",
        )
    return "SIGNAL_ALERT"


def _already_sent(symbol: str, signal: str, within_minutes: int) -> bool:
    """Check in-memory cooldown, then NotificationOutbox (full keys), then legacy TelegramAlertLog."""
    import time as _time

    sym_u = str(symbol).upper()
    sig_u = str(signal).upper()
    key = (sym_u, sig_u)
    last_ts = _MEM_SENT_TS.get(key)
    if last_ts is not None and (_time.time() - last_ts) < within_minutes * 60:
        return True

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=within_minutes)
    try:
        from db.models import NotificationOutbox

        full_dk = f"{sym_u}|{sig_u}"[:160]
        with SessionLocal() as db:
            ob_exists = (
                db.query(NotificationOutbox.id)
                .filter(
                    NotificationOutbox.dedup_key == full_dk,
                    NotificationOutbox.status.in_(("SENT", "PENDING", "RETRY_WAIT")),
                    NotificationOutbox.created_at_utc >= cutoff,
                )
                .first()
            )
            if ob_exists is not None:
                _MEM_SENT_TS[key] = _time.time()
                return True
    except Exception:
        pass

    leg_sig = _legacy_signal_key(sig_u)
    try:
        with SessionLocal() as db:
            exists = (
                db.query(TelegramAlertLog)
                .filter(
                    TelegramAlertLog.symbol == sym_u,
                    TelegramAlertLog.signal == leg_sig,
                    TelegramAlertLog.sent_at >= cutoff.replace(tzinfo=None),
                )
                .first()
            )
            if exists is not None:
                _MEM_SENT_TS[key] = _time.time()
                return True
            return False
    except Exception:
        return False


def _log_sent(symbol: str, signal: str, message: str, delivered: bool) -> None:
    if delivered:
        import time as _time

        _MEM_SENT_TS[(str(symbol).upper(), str(signal).upper())] = _time.time()
    leg_sig = _legacy_signal_key(signal)
    try:
        with SessionLocal() as db:
            db.add(TelegramAlertLog(
                symbol=str(symbol or "").upper()[:30],
                signal=leg_sig,
                message=message[:2000],
                delivered=1 if delivered else 0,
            ))
            db.commit()
    except Exception as e:
        logger.debug("TelegramAlertLog write failed: %s", e)


def send_signal_alert(
    symbol: str,
    signal: str,
    price: float,
    confidence: float,
    rsi: Optional[float] = None,
    change_24h: Optional[float] = None,
    volume_spike: Optional[float] = None,
    news_sentiment: Optional[str] = None,
    reason: Optional[str] = None,
    risk_level: str = "HIGH",
) -> bool:
    """
    Send a BUY/SELL/HOLD signal alert to Telegram.

    Returns True if sent successfully, False otherwise.
    Silently returns False if not configured or disabled.
    """
    if not _ENABLED or not is_configured() or _is_blocked_in_pytest():
        return False

    # Dedup — skip if same signal sent for this coin recently
    if _already_sent(symbol, signal, _DEDUP_MINUTES):
        logger.debug("Telegram dedup: %s %s skipped (sent within %dm)", signal, symbol, _DEDUP_MINUTES)
        return False

    sig_emoji  = _SIGNAL_EMOJI.get(signal, "🔔")
    risk_emoji = _RISK_EMOJI.get(risk_level, "⚠️")

    # Format price nicely (meme coins can be very small)
    if price >= 1000:
        price_str = f"${price:,.2f}"
    elif price >= 1:
        price_str = f"${price:.4f}"
    else:
        price_str = f"${price:.6f}"

    change_str  = f"{'+' if (change_24h or 0) >= 0 else ''}{change_24h:.2f}%" if change_24h is not None else "—"
    rsi_str     = f"{rsi:.1f}" if rsi is not None else "—"
    vol_str     = f"{volume_spike:.1f}x {'🔥' if volume_spike >= 2 else ''}" if volume_spike else "—"
    news_str    = {"bullish": "🟢 Bullish", "bearish": "🔴 Bearish", "neutral": "⚫ Neutral"}.get(news_sentiment or "", "—")
    reason_str  = f"\n📋 *Reason:* {reason}" if reason else ""

    now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    time_str = now_ist.strftime("%d %b %I:%M %p IST")

    message = (
        f"{sig_emoji} *{signal} Signal — {symbol}*\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"💰 *Price:* {price_str}\n"
        f"📈 *24h Change:* {change_str}\n"
        f"📊 *RSI:* {rsi_str}\n"
        f"🌊 *Volume:* {vol_str}\n"
        f"📰 *News:* {news_str}\n"
        f"🎯 *AI Confidence:* {int(confidence * 100)}%\n"
        f"{risk_emoji} *Risk:* {risk_level}"
        f"{reason_str}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"🕐 {time_str}\n"
        f"_TradeAI PRO — Use small position sizes for meme coins_"
    )

    url = f"{_API_BASE}{_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id":    _CHAT_ID,
        "text":       message,
        "parse_mode": "Markdown",
    }

    delivered = False
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        delivered = True
        logger.info("Telegram alert sent: %s %s @ %s", signal, symbol, price_str)
    except Exception as e:
        logger.warning("Telegram alert failed for %s %s: %s", signal, symbol, e)

    _log_sent(symbol, signal, message, delivered)
    return delivered


def send_whale_alert(symbol: str, price: float, volume_spike: float) -> bool:
    """Send a whale/volume spike alert (2x+ volume)."""
    if not _ENABLED or not is_configured() or _is_blocked_in_pytest():
        return False

    if _already_sent(symbol, f"WHALE_{symbol}", within_minutes=30):
        return False

    if price >= 1:
        price_str = f"${price:.4f}"
    else:
        price_str = f"${price:.6f}"

    message = (
        f"🐋 *Volume SPIKE — {symbol}*\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"💰 *Price:* {price_str}\n"
        f"🌊 *Volume:* {volume_spike:.1f}x average 🔥\n"
        f"⚠️ Potential whale accumulation or pump — watch RSI\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"_TradeAI PRO — Not financial advice_"
    )

    url = f"{_API_BASE}{_BOT_TOKEN}/sendMessage"
    delivered = False
    try:
        resp = requests.post(url, json={"chat_id": _CHAT_ID, "text": message, "parse_mode": "Markdown"}, timeout=10)
        resp.raise_for_status()
        delivered = True
    except Exception as e:
        logger.warning("Telegram whale alert failed: %s", e)

    _log_sent(symbol, f"WHALE_{symbol}", message, delivered)
    return delivered


def send_meme_season_alert(index: float, status: str) -> bool:
    """Alert when Meme Season activates or ends."""
    if not _ENABLED or not is_configured() or _is_blocked_in_pytest():
        return False

    if _already_sent("GLOBAL", "MEME_SEASON", within_minutes=360):
        return False

    emoji = "🚀" if status == "ACTIVE" else "😴"
    message = (
        f"{emoji} *Meme Season — {status}*\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📈 *Meme Season Index:* {index:.0f}/100\n"
        f"{'🔥 Alt coins are outperforming BTC — meme coins may pump!' if status == 'ACTIVE' else '📉 BTC dominance rising — meme coins may bleed.'}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"_TradeAI PRO — Use strict position sizing_"
    )

    url = f"{_API_BASE}{_BOT_TOKEN}/sendMessage"
    delivered = False
    try:
        resp = requests.post(url, json={"chat_id": _CHAT_ID, "text": message, "parse_mode": "Markdown"}, timeout=10)
        resp.raise_for_status()
        delivered = True
    except Exception as e:
        logger.warning("Telegram meme season alert failed: %s", e)

    _log_sent("GLOBAL", "MEME_SEASON", message, delivered)
    return delivered


def send_paper_lifecycle_text(
    symbol: str,
    event_tag: str,
    message: str,
    *,
    parse_mode: Optional[str] = None,
    reply_markup: Optional[dict] = None,
    attach_snapshot_meta: Optional[dict] = None,
) -> dict:
    """
    Send a formatted paper signal/TP1/TP2 card via Telegram Bot API.
    Delegates to the persistent outbox notifier (honoring admin category toggles) when enabled.
    """
    if not is_configured():
        return {"sent": False, "reason": "not_configured"}
    if not _dynamic_enabled():
        return {"sent": False, "reason": "disabled"}
    if _is_blocked_in_pytest():
        return {"sent": False, "reason": "blocked_in_pytest"}

    if _use_outbox_mode():
        try:
            from agents.notifications.notifier import compute_event_id, enqueue_notification

            sym_u = str(symbol or "GLOBAL").upper()
            tag_u = str(event_tag or "SIGNAL_ALERT").upper()
            cat = _resolve_event_category(tag_u)
            if cat == "CANCELLED":
                cat = "SETUP_INVALIDATED"
            # Stable tags carry unique trade/setup identifiers -> zero hour-boundary event_id drift
            if tag_u.startswith(("LC_", "PD_", "SR_")):
                ev_id = compute_event_id(("OUTBOX_LC", sym_u, tag_u))
            else:
                ev_id = compute_event_id(("OUTBOX_LC", sym_u, tag_u, datetime.now(timezone.utc).strftime("%Y%m%d")))

            res = enqueue_notification(
                category=cat,
                event_id=ev_id,
                dedup_key=f"{sym_u}|{tag_u}"[:160],
                symbol=sym_u,
                title=f"{sym_u} {tag_u}"[:160],
                body_html=str(message)[:3800],
                reply_markup=reply_markup,
                attach_snapshot_meta=attach_snapshot_meta,
                dispatch_now=True,
                force_enabled=False,
            )
            return {
                "sent": bool(res.get("sent")),
                "queued": bool(res.get("queued")),
                "status": res.get("status") or "",
                "reason": res.get("reason") or res.get("status") or "queued",
                "outbox_id": res.get("outbox_id"),
                "outbox_managed": True,
            }
        except Exception as exc:
            logger.debug("Outbox route fell back to direct send (%s %s): %s", symbol, event_tag, exc)

    tok = (os.getenv("TELEGRAM_BOT_TOKEN", "") or _BOT_TOKEN).strip()
    cid = (os.getenv("TELEGRAM_TRADING_CHAT_ID", "") or os.getenv("TELEGRAM_CHAT_ID", "") or _CHAT_ID).strip()
    url = f"{_API_BASE}{tok}/sendMessage"
    payload: dict = {"chat_id": cid, "text": str(message)[:3800], "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code == 400 and (parse_mode or reply_markup):
            resp = requests.post(
                url,
                json={"chat_id": cid, "text": str(message)[:3800], "disable_web_page_preview": True},
                timeout=10,
            )
        resp.raise_for_status()
        _log_sent(symbol, event_tag, message, True)
        return {"sent": True, "reason": "sent"}
    except Exception as exc:
        logger.warning("Telegram lifecycle alert failed (%s %s): %s", symbol, event_tag, exc)
        _log_sent(symbol, event_tag, message, False)
        return {"sent": False, "reason": str(exc)[:140]}


def send_chat_reply(chat_id: str | int, message: str) -> dict:
    """Send a plain-text reply to a specific authorized Telegram chat/channel."""
    if not _BOT_TOKEN or not chat_id:
        return {"sent": False, "reason": "not_configured"}
    if _is_blocked_in_pytest():
        return {"sent": False, "reason": "blocked_in_pytest"}
    url = f"{_API_BASE}{_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": str(chat_id), "text": str(message)[:3800]},
            timeout=10,
        )
        resp.raise_for_status()
        return {"sent": True, "reason": "sent"}
    except Exception as exc:
        logger.warning("Telegram command reply failed: %s", exc)
        return {"sent": False, "reason": str(exc)[:140]}


def _is_real_lifecycle_text_fn() -> bool:
    return getattr(send_paper_lifecycle_text, "__module__", "") == __name__


def build_alert_snapshot_png(
    alert: dict,
    *,
    candles: Optional[list[dict]] = None,
    event_type: Optional[str] = None,
    focus_price: Optional[float] = None,
    fetch_live: bool = True,
) -> Optional[bytes]:
    """Render a TradingView-style v2 dark PNG snapshot for a paper alert (zero fabricated candles)."""
    try:
        from agents.notifications.chart_snapshot import (
            fetch_candles_for_snapshot,
            render_trade_snapshot_png,
        )

        bars = list(candles) if candles is not None else []
        src = "LIVE_BARS" if bars else ""
        if not bars and fetch_live and not os.getenv("PYTEST_CURRENT_TEST"):
            bars, src = fetch_candles_for_snapshot(alert)
        return render_trade_snapshot_png(
            alert,
            bars,
            event_type=event_type,
            source_label=src,
            focus_price=focus_price,
        )
    except Exception as exc:
        logger.debug("Chart snapshot render failed for %s: %s", alert.get("symbol"), exc)
        return None


def send_paper_lifecycle_photo(
    symbol: str,
    event_tag: str,
    png_bytes: bytes,
    caption_html: str,
    *,
    reply_markup: Optional[dict] = None,
    attach_snapshot_meta: Optional[dict] = None,
) -> dict:
    """Send a TradingView-style PNG snapshot via NotificationOutbox (preferred) or direct fallback."""
    import json as _json

    if not is_configured():
        return {"sent": False, "reason": "not_configured"}
    if not _dynamic_enabled():
        return {"sent": False, "reason": "disabled"}
    if _is_blocked_in_pytest():
        return {"sent": False, "reason": "blocked_in_pytest"}

    if _use_outbox_mode():
        if attach_snapshot_meta:
            return send_paper_lifecycle_text(
                symbol,
                event_tag,
                caption_html,
                parse_mode="HTML",
                reply_markup=reply_markup,
                attach_snapshot_meta=attach_snapshot_meta,
            )
        # Raw png_bytes without snapshot metadata: honor category toggle and record delivery in outbox (zero blobs)
        cat = _resolve_event_category(event_tag)
        if cat == "CANCELLED":
            cat = "SETUP_INVALIDATED"
        try:
            from agents.notifications.config import get_category_policy

            if not get_category_policy(cat)["enabled"]:
                return {"sent": False, "queued": False, "reason": "category_disabled", "status": "DISABLED_CATEGORY", "outbox_managed": True}
        except Exception:
            pass

    if not png_bytes:
        return send_paper_lifecycle_text(symbol, event_tag, caption_html, parse_mode="HTML", reply_markup=reply_markup)

    tok = (os.getenv("TELEGRAM_BOT_TOKEN", "") or _BOT_TOKEN).strip()
    cid = (os.getenv("TELEGRAM_TRADING_CHAT_ID", "") or os.getenv("TELEGRAM_CHAT_ID", "") or _CHAT_ID).strip()
    url = f"{_API_BASE}{tok}/sendPhoto"
    form_data: dict = {
        "chat_id": str(cid),
        "caption": str(caption_html)[:1024],
        "parse_mode": "HTML",
    }
    if reply_markup:
        form_data["reply_markup"] = _json.dumps(reply_markup)
    try:
        resp = requests.post(
            url,
            data=form_data,
            files={"photo": (f"{str(symbol).upper()}_{str(event_tag).upper()}.png", png_bytes, "image/png")},
            timeout=15,
        )
        if resp.status_code == 400 and ("parse_mode" in form_data or "reply_markup" in form_data):
            resp = requests.post(
                url,
                data={"chat_id": str(cid), "caption": str(caption_html)[:1024]},
                files={"photo": (f"{str(symbol).upper()}.png", png_bytes, "image/png")},
                timeout=15,
            )
        resp.raise_for_status()
        _log_sent(symbol, event_tag, caption_html, True)
        if _use_outbox_mode():
            try:
                from agents.notifications.config import PRIORITY_RANK, get_category_policy
                from agents.notifications.notifier import compute_event_id
                from db.models import NotificationOutbox

                sym_u = str(symbol or "GLOBAL").upper()
                tag_u = str(event_tag or "SIGNAL_ALERT").upper()
                cat = _resolve_event_category(tag_u)
                pol = get_category_policy(cat)
                rj = resp.json() if hasattr(resp, "json") else {}
                mid = str(((rj or {}).get("result") or {}).get("message_id") or "") or None
                now_utc = datetime.now(timezone.utc)
                with SessionLocal() as db:
                    db.add(NotificationOutbox(
                        event_id=compute_event_id(("OUTBOX_LC", sym_u, tag_u)),
                        dedup_key=f"{sym_u}|{tag_u}"[:160],
                        channel=pol["channel"],
                        category=cat,
                        priority=pol["priority"],
                        priority_rank=PRIORITY_RANK.get(pol["priority"], 3),
                        chat_target=pol["chat_target"],
                        symbol=sym_u[:40],
                        title=f"{sym_u} {tag_u}"[:160],
                        body_html=str(caption_html)[:3800],
                        status="SENT",
                        attempts=1,
                        max_attempts=int(pol["max_attempts"]),
                        telegram_message_id=mid,
                        last_error="",
                        error_class="NONE",
                        created_at_utc=now_utc,
                        sent_at_utc=now_utc,
                        updated_at_utc=now_utc,
                    ))
                    db.commit()
            except Exception:
                pass
        return {"sent": True, "reason": "sent_photo", "outbox_managed": _use_outbox_mode()}
    except Exception as exc:
        logger.warning("Telegram sendPhoto failed (%s %s), falling back to text: %s", symbol, event_tag, exc)
        return send_paper_lifecycle_text(symbol, event_tag, caption_html, parse_mode="HTML", reply_markup=reply_markup)


def send_trade_opened_alert(
    alert: dict,
    *,
    candles: Optional[list[dict]] = None,
) -> dict:
    """Auto-push a TradingView-style snapshot + HTML card whenever a new paper trade is placed."""
    if not _dynamic_enabled() or not is_configured() or not is_lifecycle_auto_push_enabled():
        return {"sent": False, "reason": "disabled_or_unconfigured"}
    if not isinstance(alert, dict):
        return {"sent": False, "reason": "invalid_alert"}

    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    aid = str(alert.get("id") or "").strip()
    dedup_tag = f"LC_{aid}_REGISTERED" if aid else f"LC_{sym}_REGISTERED"
    if _already_sent(sym, dedup_tag, within_minutes=1440):
        return {"sent": False, "reason": "dedup"}

    ev = {"type": "REGISTERED", "price": alert.get("entry"), "timestamp": alert.get("created_at")}
    caption_html = format_lifecycle_event_html(alert, ev)
    markup = _build_chart_reply_markup(alert)
    if _use_outbox_mode() and candles is None:
        return send_paper_lifecycle_text(
            sym,
            dedup_tag,
            caption_html,
            parse_mode="HTML",
            reply_markup=markup,
            attach_snapshot_meta={"alert": alert, "event_type": "NEW PAPER TRADE"},
        )
    png_bytes = build_alert_snapshot_png(alert, candles=candles, event_type="NEW PAPER TRADE")
    if png_bytes:
        return send_paper_lifecycle_photo(sym, dedup_tag, png_bytes, caption_html, reply_markup=markup)
    return send_paper_lifecycle_text(sym, dedup_tag, caption_html, parse_mode="HTML", reply_markup=markup)


def send_lifecycle_event_batch(alert: dict, new_events: list[dict], *, attach_snapshot: bool = True) -> int:
    """Auto-push notable paper lifecycle transitions once per event (with chart snapshot)."""
    if not _dynamic_enabled() or not is_configured() or not is_lifecycle_auto_push_enabled():
        return 0
    if not isinstance(alert, dict) or not new_events:
        return 0

    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    aid = str(alert.get("id") or "")
    markup = _build_chart_reply_markup(alert)
    outbox_mode = _use_outbox_mode() and _is_real_lifecycle_text_fn()
    want_photo = bool(attach_snapshot and _is_real_lifecycle_text_fn() and (outbox_mode or not os.getenv("PYTEST_CURRENT_TEST")))
    sent_count = 0

    for ev in new_events:
        ev_type = str((ev or {}).get("type") or "").upper()
        if ev_type not in _LIFECYCLE_EVENTS:
            continue
        if ev_type in ("SL_TRAILED", "SL_MOVED_BE") and ev.get("price") is not None:
            try:
                px_key = f"{float(ev['price']):.6g}"
            except (TypeError, ValueError):
                px_key = "0"
            dedup_tag = f"LC_{aid}_{ev_type}_{px_key}" if aid else f"LC_{ev_type}_{px_key}"
        else:
            dedup_tag = f"LC_{aid}_{ev_type}" if aid else f"LC_{ev_type}"
        if _already_sent(sym, dedup_tag, within_minutes=1440):
            continue
        text_html = format_lifecycle_event_html(alert, ev)
        if want_photo:
            ev_px = ev.get("price")
            focus_px = float(ev_px) if ev_px is not None else None
            if outbox_mode:
                res = send_paper_lifecycle_text(
                    sym,
                    dedup_tag,
                    text_html,
                    parse_mode="HTML",
                    reply_markup=markup,
                    attach_snapshot_meta={"alert": alert, "event_type": ev_type, "focus_price": focus_px},
                )
                if res.get("sent"):
                    sent_count += 1
                continue
            png_bytes = build_alert_snapshot_png(alert, event_type=ev_type, focus_price=focus_px)
            if png_bytes:
                res = send_paper_lifecycle_photo(sym, dedup_tag, png_bytes, text_html, reply_markup=markup)
                if res.get("sent"):
                    sent_count += 1
                continue
        try:
            res = send_paper_lifecycle_text(sym, dedup_tag, text_html, parse_mode="HTML", reply_markup=markup)
        except TypeError:
            # Backward compatibility with monkeypatched 3-arg test doubles
            res = send_paper_lifecycle_text(sym, dedup_tag, text_html)
        if res.get("sent"):
            sent_count += 1
    return sent_count


def format_session_radar_setup_html(row: dict, *, tracked_id: Optional[str] = None) -> str:
    """Format an APPROVED_PAPER Session Radar setup as an aligned HTML Telegram card."""
    sym = str(row.get("symbol") or "UNKNOWN").upper()
    market = str(row.get("market") or "GLOBAL").upper()
    direction = str(row.get("direction") or "WATCH").upper()
    dir_emoji = "🟢" if direction == "LONG" else ("🔴" if direction == "SHORT" else "📡")
    tf = str(row.get("timeframe") or "1h").upper()
    sess = str(row.get("session_status") or "LIVE").upper()
    rr_val = row.get("rr")
    score_val = row.get("score")

    entry_s = _fmt_tg_price(row.get("entry"), sym)
    sl_s = _fmt_tg_price(row.get("sl"), sym)
    tp1_s = _fmt_tg_price(row.get("tp1"), sym)
    tp1_raw = row.get("tp1")
    tp2_raw = row.get("tp2")
    tp2_distinct = False
    if tp2_raw not in (None, "", 0, 0.0):
        try:
            tp2_f = float(tp2_raw)
            tp1_f = float(tp1_raw) if tp1_raw not in (None, "", 0, 0.0) else 0.0
            tp2_distinct = tp2_f > 0 and (tp1_f <= 0 or abs(tp2_f - tp1_f) > max(1e-9, abs(tp1_f) * 1e-6))
        except (TypeError, ValueError):
            tp2_distinct = False
    tp2_s = _fmt_tg_price(tp2_raw, sym) if tp2_distinct else None
    px_w = max(len(entry_s), len(sl_s), len(tp1_s), len(tp2_s) if tp2_s else 0)

    tbl = [
        f"Entry : {entry_s.rjust(px_w)}",
        f"SL    : {sl_s.rjust(px_w)}",
        f"TP1   : {tp1_s.rjust(px_w)}" + (f"  (1:{float(rr_val):.2f})" if isinstance(rr_val, (int, float)) else ""),
    ]
    if tp2_s:
        tbl.append(f"TP2   : {tp2_s.rjust(px_w)}")
    pre_block = html.escape("\n".join(tbl))

    meta_parts = [f"Session: {sess}"]
    if isinstance(score_val, (int, float)):
        meta_parts.append(f"Score: {float(score_val):.0f}")
    fresh = str(row.get("freshness") or "").upper()
    if fresh:
        meta_parts.append(fresh)
    src = str(row.get("data_source") or "").strip()

    lines = [
        f"{dir_emoji} <b>SESSION RADAR · APPROVED (PAPER)</b>",
        f"<b>{html.escape(sym)}</b> · {html.escape(direction)} · <code>{html.escape(tf)}</code> · {html.escape(market)}",
        "",
        f"<pre>{pre_block}</pre>",
        f"📡 {html.escape(' · '.join(meta_parts))}",
    ]
    badges = [str(b) for b in (row.get("badges") or []) if b]
    if badges:
        lines.append(f"🏷 {html.escape(' · '.join(badges))}")
    if src:
        lines.append(f"🔎 <i>{html.escape(src)}</i>")
    if tracked_id:
        lines.append(f"📌 Auto-tracked <code>#{html.escape(str(tracked_id)[:10])}</code> (Entry/SL/TP live alerts ON)")
    elif row.get("track_skip_reason"):
        skip_rsn = str(row.get("track_skip_reason"))[:100]
        lines.append(f"⚠️ Not auto-tracked: <code>{html.escape(skip_rsn)}</code> (paper alert only)")
    ts_str = _fmt_event_ist(row.get("scanned_at_utc"))
    lines.append(f"🕐 {html.escape(ts_str)}")
    lines.append("<i>TradeAI PRO · Paper only (not financial advice)</i>")
    return "\n".join(lines)


def send_session_radar_batch(
    top_setups: list[dict],
    *,
    dedup_minutes: int = 180,
    tracked_ids: Optional[dict[str, str]] = None,
    max_per_scan: int = 5,
) -> dict:
    """Push new APPROVED_PAPER Session Radar setups to Telegram with fingerprint dedup."""
    out = {"sent": 0, "skipped_dedup": 0, "skipped_unapproved": 0, "errors": []}
    if not _ENABLED or not is_configured() or not is_session_radar_alerts_enabled():
        return out
    if _is_blocked_in_pytest():
        return out
    if not isinstance(top_setups, list) or not top_setups:
        return out

    tracked_map = tracked_ids or {}
    for row in top_setups[: max(1, int(max_per_scan or 5))]:
        if not isinstance(row, dict):
            continue
        if str(row.get("verdict") or "").upper() != "APPROVED_PAPER":
            out["skipped_unapproved"] += 1
            continue
        market = str(row.get("market") or "GLOBAL").upper()
        sym = str(row.get("symbol") or "").upper()
        direction = str(row.get("direction") or "").upper()
        tf = str(row.get("timeframe") or "1h").upper()
        if not sym or direction not in ("LONG", "SHORT"):
            out["skipped_unapproved"] += 1
            continue
        try:
            entry_key = f"{float(row.get('entry') or 0.0):.6g}"
        except (TypeError, ValueError):
            entry_key = "0"
        dedup_tag = f"SR_{market}_{sym}_{direction}_{tf}_{entry_key}"
        if _already_sent(sym, dedup_tag, within_minutes=max(15, int(dedup_minutes))):
            out["skipped_dedup"] += 1
            continue
        tr_id = tracked_map.get(f"{market}:{sym}:{direction}")
        msg_html = format_session_radar_setup_html(row, tracked_id=tr_id)
        markup = _build_chart_reply_markup({"market": market, "symbol": sym, "timeframe": tf.lower()})
        sent_ok = False
        if _is_real_lifecycle_text_fn() and (_use_outbox_mode() or not os.getenv("PYTEST_CURRENT_TEST")):
            snap_alert = {
                "id": tr_id or "",
                "symbol": sym,
                "market": market,
                "direction": direction,
                "timeframe": tf.lower(),
                "status": "APPROVED_PAPER",
                "entry": row.get("entry"),
                "original_sl": row.get("sl"),
                "current_sl": row.get("sl"),
                "tp1": row.get("tp1"),
                "tp2": row.get("tp2"),
                "rr_tp1": row.get("rr") or row.get("rr_tp1"),
                "event_risk_active": bool(row.get("event_risk_active")),
            }
            if _use_outbox_mode():
                res = send_paper_lifecycle_text(
                    sym,
                    dedup_tag,
                    msg_html,
                    parse_mode="HTML",
                    reply_markup=markup,
                    attach_snapshot_meta={"alert": snap_alert, "event_type": "RADAR APPROVED"},
                )
                if res.get("sent"):
                    out["sent"] += 1
                elif res.get("status") == "DISABLED_CATEGORY":
                    out["skipped_unapproved"] += 1
                elif not res.get("outbox_managed"):
                    out["errors"].append(f"{sym}: {res.get('reason', 'send_failed')}")
                else:
                    out["outbox_managed"] = True
                continue
            png_bytes = build_alert_snapshot_png(snap_alert, event_type="RADAR APPROVED")
            if png_bytes:
                res = send_paper_lifecycle_photo(sym, dedup_tag, png_bytes, msg_html, reply_markup=markup)
                sent_ok = bool(res.get("sent"))
                if not sent_ok:
                    out["errors"].append(f"{sym}: {res.get('reason', 'send_failed')}")
                else:
                    out["sent"] += 1
                continue
        try:
            res = send_paper_lifecycle_text(sym, dedup_tag, msg_html, parse_mode="HTML", reply_markup=markup)
        except TypeError:
            res = send_paper_lifecycle_text(sym, dedup_tag, msg_html)
        if res.get("sent"):
            out["sent"] += 1
        elif res.get("status") == "DISABLED_CATEGORY":
            out["skipped_unapproved"] += 1
        elif res.get("outbox_managed"):
            out["outbox_managed"] = True
        else:
            out["errors"].append(f"{sym}: {res.get('reason', 'send_failed')}")
    return out


def send_session_radar_halt_notice(
    blocked_rows: list[dict],
    *,
    consecutive_losses: int,
    max_consecutive_losses: int,
    date_ist_key: str,
) -> dict:
    """Send at most one honest daily Telegram notice when qualifying setups are paused by the 3-loss halt."""
    if not _dynamic_enabled() or not is_configured() or not is_session_radar_alerts_enabled():
        return {"sent": False, "reason": "disabled_or_unconfigured"}
    if _is_blocked_in_pytest():
        return {"sent": False, "reason": "blocked_in_pytest"}
    if not blocked_rows:
        return {"sent": False, "reason": "no_blocked_rows"}

    dedup_tag = f"SR_DAILY_HALT_{str(date_ist_key).strip()}"
    if _already_sent("GLOBAL", dedup_tag, within_minutes=1440):
        return {"sent": False, "reason": "dedup"}

    lines = [
        "⏸ <b>SESSION RADAR · AUTO-TRACK PAUSED (PAPER)</b>",
        f"Daily loss halt active: <b>{int(consecutive_losses)}/{int(max_consecutive_losses)}</b> consecutive losses today.",
        "Qualifying setups held back to protect capital:",
        "",
    ]
    for r in blocked_rows[:5]:
        sym = html.escape(str(r.get("symbol") or "").upper())
        d = html.escape(str(r.get("direction") or "").upper())
        tf = html.escape(str(r.get("timeframe") or "").upper())
        rr_v = r.get("rr")
        rr_txt = f" · R:R 1:{float(rr_v):.2f}" if isinstance(rr_v, (int, float)) else ""
        lines.append(f"• <b>{sym}</b> {d} <code>{tf}</code>{rr_txt}")
    lines.extend([
        "",
        "🔄 Auto-resets at <b>00:00 IST</b> (no manual override applied).",
        "<i>TradeAI PRO · Paper only (not financial advice)</i>",
    ])
    msg_html = "\n".join(lines)
    markup = _build_chart_reply_markup({"market": "CRYPTO", "symbol": "BTCUSDT", "timeframe": "4h"})
    try:
        res = send_paper_lifecycle_text("GLOBAL", dedup_tag, msg_html, parse_mode="HTML", reply_markup=markup)
    except TypeError:
        res = send_paper_lifecycle_text("GLOBAL", dedup_tag, msg_html)
    return res


def _fmt_inr(val: float) -> str:
    sign = "+" if val > 1e-9 else ("-" if val < -1e-9 else "")
    return f"{sign}₹{abs(val):,.2f}"


def format_paper_trade_closed_html(trade: dict) -> str:
    """Format a closed PaperTradingEngine trade with exact INR profit/loss, fees, and R-multiple."""
    sym = str(trade.get("symbol") or "UNKNOWN").upper()
    direction = str(trade.get("direction") or "LONG").upper()
    dir_badge = "🟢 <b>LONG</b>" if direction in ("LONG", "BUY") else "🔴 <b>SHORT</b>"
    status = str(trade.get("status") or "CLOSED").upper()
    gross_pnl = float(trade.get("total_pnl") or 0.0)
    est_costs = float(trade.get("estimated_costs") or 0.0)
    net_pnl = float(trade.get("net_pnl") if trade.get("net_pnl") is not None else (gross_pnl - est_costs))
    pnl_pct = float(trade.get("pnl_pct") or 0.0)

    if net_pnl > 0.01:
        emoji, title = "🟢", f"PAPER PROFIT · {_fmt_inr(net_pnl)}"
    elif net_pnl < -0.01:
        emoji, title = "🔴", f"PAPER LOSS · {_fmt_inr(net_pnl)}"
    else:
        emoji, title = "⚪", "PAPER BREAKEVEN · ₹0.00"

    entry_v = float(trade.get("entry_price") or 0.0)
    exit_v = float(trade.get("exit_price") or 0.0)
    sl_v = float(trade.get("stop_raw") or trade.get("stop_loss") or 0.0)
    tp_v = float(trade.get("target") or 0.0)
    qty_v = float(trade.get("initial_quantity") or trade.get("quantity") or 0.0)

    entry_s = _fmt_tg_price(entry_v, sym)
    exit_s = _fmt_tg_price(exit_v, sym)
    sl_s = _fmt_tg_price(sl_v, sym)
    tp_s = _fmt_tg_price(tp_v, sym)
    px_w = max(len(entry_s), len(exit_s), len(sl_s), len(tp_s))
    pre_block = html.escape(
        "\n".join([
            f"Entry : {entry_s.rjust(px_w)}",
            f"Exit  : {exit_s.rjust(px_w)}",
            f"SL    : {sl_s.rjust(px_w)}",
            f"TP    : {tp_s.rjust(px_w)}",
        ])
    )

    lines = [
        f"{emoji} <b>{html.escape(title)}</b>",
        f"<b>{html.escape(sym)}</b> · {dir_badge} · <code>{html.escape(status)}</code>",
    ]
    if trade.get("delayed_replay"):
        lines.append("⏳ <b>Delayed replay</b> (closed on historical bar timestamp)")
    lines.extend([
        "",
        f"<pre>{pre_block}</pre>",
        f"💰 Net P&amp;L: <b>{html.escape(_fmt_inr(net_pnl))}</b> ({pnl_pct:+.2f}%) · Qty <code>{qty_v:g}</code>",
    ])
    if est_costs > 0:
        lines.append(f"💸 Gross {html.escape(_fmt_inr(gross_pnl))} · Est. Fees -₹{est_costs:,.2f}")
    risk_unit = abs(entry_v - sl_v) if (entry_v > 0 and sl_v > 0) else 0.0
    if risk_unit > 1e-6 and qty_v > 0:
        fx_exit = float(trade.get("fx_rate_exit") or trade.get("fx_rate_entry") or 1.0)
        risk_inr = risk_unit * qty_v * max(fx_exit, 1e-6)
        if risk_inr > 1e-6:
            lines.append(f"📊 Gross <b>{gross_pnl / risk_inr:+.2f}R</b> · Net <b>{net_pnl / risk_inr:+.2f}R</b>")

    tid = trade.get("id")
    acct = str(trade.get("account_id") or "").strip().upper()
    ts_str = _fmt_event_ist(trade.get("exit_time"))
    meta_tail = [ts_str]
    if acct and acct != "DEFAULT":
        meta_tail.append(acct)
    if tid is not None:
        meta_tail.append(f"#{tid}")
    lines.append("🕐 " + html.escape(" · ".join(meta_tail)))
    lines.append("<i>TradeAI PRO · Paper Desk only (not financial advice)</i>")
    return "\n".join(lines)


def send_paper_trade_closed_alert(trade: dict) -> dict:
    """Push a deduped INR profit/loss alert when a PaperTradingEngine trade closes."""
    if not _ENABLED or not is_configured() or not is_lifecycle_auto_push_enabled():
        return {"sent": False, "reason": "disabled_or_unconfigured"}
    if _is_blocked_in_pytest():
        return {"sent": False, "reason": "blocked_in_pytest"}
    if not isinstance(trade, dict):
        return {"sent": False, "reason": "invalid_trade"}

    sym = str(trade.get("symbol") or "").upper()
    if not sym or sym.startswith(("TEST", "MOCK", "DEMO", "SIM_")):
        return {"sent": False, "reason": "test_symbol_skipped"}

    status = str(trade.get("status") or "CLOSED").upper()
    acct = str(trade.get("account_id") or "default").strip().lower()
    tid = str(trade.get("id") or "0")
    dedup_tag = f"PD_{acct}_{tid}_{status}"
    if _already_sent(sym, dedup_tag, within_minutes=1440):
        return {"sent": False, "reason": "dedup"}

    msg_html = format_paper_trade_closed_html(trade)
    market = "CRYPTO" if ("/" in sym and "USDT" in sym) else ("FOREX" if "/" in sym else "NSE")
    markup = _build_chart_reply_markup({"market": market, "symbol": sym.replace("/", ""), "timeframe": "1h"})
    try:
        return send_paper_lifecycle_text(sym, dedup_tag, msg_html, parse_mode="HTML", reply_markup=markup)
    except TypeError:
        return send_paper_lifecycle_text(sym, dedup_tag, msg_html)
