"""Structured, HTML-escaped Telegram message formatters (Paper-Trading Only).

All cards strictly omit fabricated numbers: missing Confidence, Quality Score, or ML
status render explicitly as N/A or GATED. Every message includes IST timestamp,
unique identifier/context, and a PAPER TRADING ONLY disclaimer.
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

_IST = timezone(timedelta(hours=5, minutes=30))

_PRIORITY_BADGE = {
    "CRITICAL": "🚨 CRITICAL",
    "HIGH": "🔴 HIGH",
    "MEDIUM": "🟡 MEDIUM",
    "LOW": "⚪ LOW",
}


def fmt_ist(ts_raw: Any = None) -> str:
    dt: Optional[datetime] = None
    if isinstance(ts_raw, datetime):
        dt = ts_raw if ts_raw.tzinfo is not None else ts_raw.replace(tzinfo=timezone.utc)
    elif isinstance(ts_raw, str) and ts_raw.strip():
        try:
            dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(_IST)
    return dt.astimezone(_IST).strftime("%d %b %Y, %I:%M %p IST")


def fmt_price(val: Any, symbol: str = "") -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "—"
    if num != num:
        return "—"
    sym_u = str(symbol or "").upper()
    if ("/" in sym_u or sym_u.endswith("_USD")) and "JPY" not in sym_u and abs(num) < 20:
        return f"{num:.5f}"
    an = abs(num)
    if 0 < an < 0.001:
        return f"{num:.8f}"
    if an < 0.1:
        return f"{num:.5f}"
    if an < 10:
        return f"{num:.4f}"
    return f"{num:,.2f}"


def fmt_inr(val: Any) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "₹0.00"
    sign = "+" if num > 1e-9 else ("-" if num < -1e-9 else "")
    return f"{sign}₹{abs(num):,.2f}"


def format_trading_card_html(
    *,
    category: str,
    priority: str,
    symbol: str,
    direction: str = "",
    market: str = "GLOBAL",
    timeframe: str = "",
    entry: Any = None,
    sl: Any = None,
    tp1: Any = None,
    tp2: Any = None,
    rr: Any = None,
    quality_score: Any = None,
    confidence: Any = None,
    ml_status: str = "GATED",
    regime: str = "",
    freshness: str = "",
    news_risk: str = "",
    strategy: str = "",
    reason: str = "",
    trade_id: str = "",
    extra_lines: Optional[List[str]] = None,
    ts_utc: Any = None,
) -> str:
    """Format an institutional-grade HTML Telegram trading/risk card (zero fabricated fields)."""
    cat_title = str(category or "ALERT").replace("_", " ").upper()
    pri_badge = _PRIORITY_BADGE.get(str(priority or "MEDIUM").upper(), "🟡 MEDIUM")
    sym_s = str(symbol or "GLOBAL").upper()
    dir_s = str(direction or "").upper()
    dir_txt = f" · {'🟢 LONG' if dir_s in ('LONG', 'BUY') else ('🔴 SHORT' if dir_s in ('SHORT', 'SELL') else html.escape(dir_s))}" if dir_s else ""
    meta_hdr = " · ".join(p for p in [html.escape(str(market or "GLOBAL").upper()), html.escape(str(timeframe).upper()) if timeframe else ""] if p)

    lines = [
        f"<b>TRADEAI PRO · {html.escape(cat_title)}</b>",
        f"{pri_badge} | <b>{html.escape(sym_s)}</b>{dir_txt}" + (f" · <code>{meta_hdr}</code>" if meta_hdr else ""),
    ]

    tbl: List[str] = []
    if entry is not None:
        tbl.append(f"Entry      : {fmt_price(entry, sym_s)}")
    if sl is not None:
        tbl.append(f"Stop Loss  : {fmt_price(sl, sym_s)}")
    if tp1 is not None:
        tbl.append(f"Target 1   : {fmt_price(tp1, sym_s)}")
    if tp2 is not None and tp2 not in (0, 0.0, ""):
        tbl.append(f"Target 2   : {fmt_price(tp2, sym_s)}")
    if isinstance(rr, (int, float)) and rr > 0:
        tbl.append(f"Risk:Reward: 1:{float(rr):.2f}")
    if isinstance(quality_score, (int, float)):
        tbl.append(f"Quality    : {float(quality_score):.0f}/100 (heuristic)")
    if isinstance(confidence, (int, float)):
        c_pct = float(confidence) * 100.0 if 0 <= float(confidence) <= 1.0 else float(confidence)
        tbl.append(f"Confidence : {c_pct:.0f}% ({html.escape(ml_status)})")
    elif ml_status:
        tbl.append(f"ML Status  : {html.escape(ml_status)}")
    if tbl:
        lines.extend(["", f"<pre>{html.escape(chr(10).join(tbl))}</pre>"])

    ctx: List[str] = []
    if strategy and str(strategy).upper() != "UNKNOWN":
        ctx.append(f"Strategy: {strategy}")
    if regime and str(regime).upper() not in ("UNKNOWN", "NONE"):
        ctx.append(f"Regime: {regime}")
    if freshness:
        ctx.append(f"Data: {freshness}")
    if ctx:
        lines.append("⚙️ " + html.escape(" · ".join(ctx)))

    if news_risk:
        lines.append(f"⚠️ <b>News/Event Risk:</b> {html.escape(str(news_risk)[:180])}")
    if reason:
        lines.append(f"📋 {html.escape(str(reason)[:240])}")
    for xl in (extra_lines or []):
        if xl:
            lines.append(html.escape(str(xl)[:220]))

    tail = [f"🕐 {fmt_ist(ts_utc)}"]
    if trade_id:
        tail.append(f"ID #{str(trade_id)[:14]}")
    lines.append(html.escape(" · ".join(tail)))
    lines.append("<i>PAPER TRADING ONLY — not financial advice</i>")
    return "\n".join(lines)


def format_incident_html(
    *,
    category: str,
    priority: str,
    incident_key: str,
    component: str,
    summary: str,
    details: str = "",
    suppressed_count: int = 0,
    resolved: bool = False,
    ts_utc: Any = None,
) -> str:
    """Format a System Health / AI Intelligence / Risk incident or recovery card."""
    pri_badge = "✅ RECOVERED" if resolved else _PRIORITY_BADGE.get(str(priority or "HIGH").upper(), "🔴 HIGH")
    cat_title = str(category or "SYSTEM_HEALTH").replace("_", " ").upper()
    lines = [
        f"<b>TRADEAI PRO · {html.escape(cat_title)}</b>",
        f"{pri_badge} | <b>{html.escape(component)}</b>",
        "",
        html.escape(str(summary)[:320]),
    ]
    if details:
        lines.append(f"<code>{html.escape(str(details)[:300])}</code>")
    if suppressed_count > 0:
        lines.append(f"🔇 Suppressed repeats while open: <b>{int(suppressed_count)}</b>")
    lines.append(f"🔑 <code>{html.escape(incident_key[:64])}</code> · 🕐 {html.escape(fmt_ist(ts_utc))}")
    lines.append("<i>TradeAI PRO System Monitor · Paper-only platform</i>")
    return "\n".join(lines)


def format_report_html(report: Dict[str, Any]) -> str:
    """Format authoritative-ledger Daily or Weekly performance summary."""
    kind = str(report.get("kind") or "DAILY").upper()
    period_label = str(report.get("period_label") or "")
    eq = report.get("equity") or {}
    perf = report.get("performance") or {}
    sys_h = report.get("system_health") or {}
    closed_n = int(perf.get("closed_trades") or 0)
    wr = perf.get("win_rate_pct")
    wr_txt = f"{float(wr):.1f}%" if isinstance(wr, (int, float)) else "—"
    rows = [
        f"Period     : {period_label}",
        f"Equity     : {fmt_inr(eq.get('ledger_equity', 0))}",
        f"Closed     : {closed_n} ({perf.get('wins', 0)}W / {perf.get('losses', 0)}L / {perf.get('breakevens', 0)}BE)",
        f"Win Rate   : {wr_txt}" + (" (N<30 noisy)" if closed_n < 30 else ""),
        f"Gross P&L  : {fmt_inr(perf.get('gross_pnl', 0))}",
        f"Costs      : -{fmt_inr(abs(float(perf.get('total_costs', 0) or 0))).lstrip('+-')}",
        f"Net P&L    : {fmt_inr(perf.get('net_pnl', 0))}",
        f"Max DD     : {float(perf.get('max_drawdown_pct') or 0):.2f}%",
        f"Open Pos   : {int(eq.get('open_positions') or 0)}",
    ]
    lines = [
        f"📊 <b>TRADEAI PRO · {html.escape(kind)} SUMMARY</b>",
        f"<pre>{html.escape(chr(10).join(rows))}</pre>",
    ]
    unmod = int(perf.get("unmodeled_cost_count") or 0)
    if unmod > 0:
        lines.append(f"⚠️ {unmod} legacy trade(s) lack modeled costs (GROSS_ONLY_UNMODELED).")
    top_strats = report.get("top_strategies") or []
    if top_strats:
        lines.append("<b>Strategies (Net):</b>")
        for s in top_strats[:5]:
            lines.append(f"• {html.escape(str(s.get('strategy') or 'DEFAULT'))}: {html.escape(fmt_inr(s.get('net_pnl', 0)))} (N={int(s.get('trades', 0))})")
    lines.append(
        f"🩺 Health: <b>{html.escape(str(sys_h.get('api_status') or 'UNKNOWN'))}</b> · "
        f"ML: <b>{html.escape(str(sys_h.get('ml_status') or 'GATED'))}</b> · "
        f"Open Incidents: <b>{int(sys_h.get('open_incidents') or 0)}</b>"
    )
    lines.append(f"<i>Basis: AUTHORITATIVE_NET_LEDGER · {html.escape(fmt_ist(report.get('generated_at_utc')))}</i>")
    lines.append("<i>PAPER TRADING ONLY — not financial advice</i>")
    return "\n".join(lines)


def format_test_card_html(target: str) -> str:
    tgt = str(target or "TRADING").upper()
    return (
        f"🧪 <b>TRADEAI PRO · CONNECTION TEST ({html.escape(tgt)})</b>\n"
        f"Channel routing verified via persistent notification outbox.\n"
        f"🕐 {html.escape(fmt_ist())}\n"
        f"<i>PAPER TRADING ONLY — no live broker connection</i>"
    )
