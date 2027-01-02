"""Two-way Telegram command router (strictly read-only, paper-trading only).

Supports:
  - /help, /start         : command list + paper-only disclaimer
  - /price <SYMBOL>       : live Binance Spot quote (crypto) or yFinance fallback (NSE/FX)
  - /pnl                  : paper lifecycle Gross R / Net R* summary + Paper Desk stats
  - /alerts               : active PENDING / ACTIVE / TP1_HIT paper setups
  - /status               : Market Control, Telegram status, and AI Learning cold-start state

Supports both direct messages (`message`) and channel posts (`channel_post`).
Only replies to authorized chat IDs (`TELEGRAM_CHAT_ID` + optional `TELEGRAM_ALLOWED_CHAT_IDS`).
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from agents.notifications import telegram_alerts as tg

logger = logging.getLogger(__name__)

SUPPORTED_COMMANDS = ("/help", "/status", "/health", "/portfolio", "/risk", "/today", "/radar", "/alerts", "/pnl", "/price")
_MUTATING_BLOCKED = {"/buy", "/sell", "/trade", "/execute", "/close", "/cancel", "/reset", "/config", "/set", "/delete", "/kill", "/toggle"}


def _allowed_chat_ids() -> set[str]:
    from agents.notifications.config import get_all_authorized_chat_ids

    allowed = get_all_authorized_chat_ids()
    # Preserve compatibility with monkeypatched tg._CHAT_ID in existing unit tests
    patched_chat = (getattr(tg, "_CHAT_ID", "") or "").strip()
    if patched_chat:
        allowed.add(patched_chat)
    return allowed


def _is_authorized_chat(chat_id: Any) -> bool:
    allowed = _allowed_chat_ids()
    if not allowed:
        return False
    return str(chat_id).strip() in allowed


def _fmt_price(val: float) -> str:
    if val >= 1000:
        return f"{val:,.2f}"
    if val >= 1:
        return f"{val:.4f}"
    return f"{val:.6f}"


def _lookup_price(raw_symbol: str) -> str:
    sym = str(raw_symbol or "").strip().upper().replace(" ", "")
    if not sym:
        return "Usage: /price BTC (or ETHUSDT, SOL, RELIANCE, EURUSD)"

    # 1) Try Binance Spot public mirror for crypto tickers
    clean = sym.replace("/", "").replace("-", "").replace("_", "")
    candidates = [clean] if clean.endswith("USDT") else [f"{clean}USDT"]
    is_fx_or_nse = "/" in sym and not sym.endswith("/USDT")

    if not is_fx_or_nse:
        try:
            from agents.data_ingestion.binance_http import fetch_binance_spot_json

            for pair in candidates:
                row = fetch_binance_spot_json(
                    f"/api/v3/ticker/24hr?symbol={pair}",
                    timeout=5.0,
                    log=logger,
                    context_label="tg_cmd_price",
                )
                if isinstance(row, dict) and row.get("lastPrice"):
                    px = float(row["lastPrice"])
                    chg = float(row.get("priceChangePercent") or 0.0)
                    return (
                        f"{pair} (Binance Spot)\n"
                        f"Price: ${_fmt_price(px)} ({chg:+.2f}% 24h)\n"
                        f"Paper research data only."
                    )
        except Exception as exc:
            logger.debug("[TG Cmd] Binance lookup skipped for %s: %s", sym, exc)

    # 2) Fallback: NSE / Forex via Yahoo Finance
    try:
        from agents.market_intelligence.nse_fetcher import fetch_ohlcv

        lookup = sym
        if is_fx_or_nse:
            lookup = clean + "=X"
        df = fetch_ohlcv(lookup, "5d", "1d")
        close_col = "close" if (df is not None and "close" in df.columns) else ("Close" if (df is not None and "Close" in df.columns) else None)
        if df is not None and not df.empty and close_col:
            last_c = float(df[close_col].iloc[-1])
            prev_c = float(df[close_col].iloc[-2]) if len(df) >= 2 else last_c
            chg = ((last_c - prev_c) / prev_c * 100.0) if prev_c else 0.0
            unit = "₹" if not is_fx_or_nse else ""
            return (
                f"{sym} (Yahoo delayed)\n"
                f"Price: {unit}{_fmt_price(last_c)} ({chg:+.2f}%)\n"
                f"Delayed research data only."
            )
    except Exception as exc:
        logger.debug("[TG Cmd] Yahoo lookup failed for %s: %s", sym, exc)

    return f"Price unavailable for {sym}. Try /price BTC, /price ETH, or /price RELIANCE."


def _cmd_pnl() -> str:
    from agents.execution.signal_lifecycle import list_paper_alerts

    data = list_paper_alerts(limit=50)
    st = data.get("stats") or {}
    closed_n = int(st.get("closed_r_trades") or 0)
    gross_r = st.get("gross_r_booked")
    net_r = st.get("net_r_after_cost_booked")
    cost_r = st.get("total_cost_r")
    hi_cost = int(st.get("high_cost_trades") or 0)
    wr = st.get("win_rate_pct")

    gross_txt = f"{gross_r:+.2f}R" if gross_r is not None else "—"
    net_txt = f"{net_r:+.2f}R" if net_r is not None else "—"
    cost_txt = f"{cost_r:.2f}R" if cost_r is not None else "—"
    wr_txt = f"{wr:.1f}%" if wr is not None else "—"

    lines = [
        "TradeAI PRO · Paper P&L Summary",
        f"Open: {st.get('active', 0)} (Live: {st.get('open_risk_count', 0)} | Pend: {st.get('pending', 0)})",
        f"Closed (N={closed_n}): TP2={st.get('tp2_hit', 0)} SL={st.get('sl_hit', 0)} BE={st.get('be_exit', 0)} Liq={st.get('liquidated', 0)}",
        f"Gross R: {gross_txt} | Net R*: {net_txt} (cost {cost_txt})",
        f"WR: {wr_txt} | High-cost (>0.2R): {hi_cost}",
    ]
    if closed_n < 30:
        lines.append("Sample note: N < 30 (PF masked; not statistically significant).")

    # Best-effort Paper Desk DB summary (never crashes if DB offline)
    try:
        from agents.execution.paper_trading import PaperTradingEngine

        eng_stats = PaperTradingEngine().get_stats()
        if isinstance(eng_stats, dict) and eng_stats.get("total_equity") is not None:
            lines.append(
                f"Paper Desk Equity: ₹{float(eng_stats['total_equity']):,.2f} (open: {eng_stats.get('open_positions_count', 0)})"
            )
    except Exception:
        lines.append("Paper Desk DB: unavailable")

    lines.append("Paper trading only — not financial advice.")
    return "\n".join(lines)


def _cmd_alerts() -> str:
    from agents.execution.signal_lifecycle import list_paper_alerts

    rows = list_paper_alerts(limit=50).get("alerts") or []
    active = [a for a in rows if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT")]
    if not active:
        return "No active/pending paper setups right now."
    lines = [f"Active Paper Setups ({len(active)}):"]
    for a in active[:10]:
        tf = str(a.get("timeframe") or "1h").upper()
        lines.append(
            f"- [{a.get('status')}] {a.get('symbol')} {a.get('direction')} {tf} | "
            f"E:{a.get('entry')} SL:{a.get('current_sl')} TP1:{a.get('tp1')}"
        )
    if len(active) > 10:
        lines.append(f"... +{len(active) - 10} more")
    lines.append("Paper tracking only.")
    return "\n".join(lines)


def _collect_system_health_lines() -> List[str]:
    """On-demand system health snapshot (DB, daemon heartbeat, ML gate, open incidents)."""
    from datetime import datetime, timezone

    out: List[str] = []
    try:
        from db.connection import check_db_connectivity

        db_ok = check_db_connectivity()
        out.append(f"DB: {'OK' if db_ok else 'DOWN'}")
    except Exception:
        out.append("DB: unavailable")

    try:
        from agents.execution.market_control import is_nse_activity_window_active
        from db.runtime_state import get_runtime_state

        w_raw = get_runtime_state("autonomous_worker:latest_status")
        nse_open, nse_reason = is_nse_activity_window_active()
        max_age = 45 if nse_open else 85
        ts_raw = w_raw.get("timestamp") if isinstance(w_raw, dict) else None
        if ts_raw:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
            hb_lbl = "OK" if age_min <= max_age else "STALE"
            out.append(f"Daemon heartbeat: {hb_lbl} ({age_min:.0f}m ago, limit {max_age}m | {nse_reason})")
        else:
            out.append(f"Daemon heartbeat: no data ({nse_reason})")
    except Exception:
        out.append("Daemon heartbeat: unavailable")

    try:
        from agents.ai_engine.ml_promotion_gate import load_active_ml_gate

        g = load_active_ml_gate()
        if isinstance(g, dict):
            st = "VALIDATED" if g.get("approved") else "GATED"
            out.append(f"ML gate: {st}")
    except Exception:
        out.append("ML gate: unavailable")

    try:
        from db.connection import SessionLocal
        from db.models import AlertIncidentState

        with SessionLocal() as db:
            open_incs = (
                db.query(AlertIncidentState)
                .filter(AlertIncidentState.state == "OPEN")
                .order_by(AlertIncidentState.incident_key.asc())
                .all()
            )
        if not open_incs:
            out.append("Open incidents: 0 (all clear)")
        else:
            keys = ", ".join(str(i.incident_key) for i in open_incs[:5])
            out.append(f"Open incidents ({len(open_incs)}): {keys}")
    except Exception:
        out.append("Open incidents: unavailable")

    try:
        from agents.notifications.config import get_env_status_summary

        env_st = get_env_status_summary()
        push_mode = (
            "OFF (on-demand via /status or /health)"
            if env_st.get("system_alerts_on_demand_only")
            else "dedicated system channel"
        )
        out.append(f"System push alerts: {push_mode}")
    except Exception:
        pass
    return out


def _cmd_health() -> str:
    lines = ["TradeAI PRO · System Health (On-Demand)"]
    lines.extend(_collect_system_health_lines())
    lines.append("Read-only — trading channel stays clean of system alerts.")
    return "\n".join(lines)


def _cmd_status() -> str:
    lines = ["TradeAI PRO · System Status"]
    try:
        from agents.execution.market_control import is_crypto_research_allowed, is_market_enabled

        lines.append(f"NSE enabled: {is_market_enabled('NSE')}")
        lines.append(f"Crypto/FX research allowed: {is_crypto_research_allowed()}")
    except Exception:
        lines.append("Market control: unavailable")

    lines.extend(_collect_system_health_lines())

    try:
        from agents.analytics.feedback_loop import get_multi_market_learning_status

        snap = get_multi_market_learning_status()
        mkts = snap.get("markets") or []
        summary = ", ".join(
            f"{m.get('bucket') or m.get('label')}:{m.get('paper_forward_trades', 0)}/{m.get('unlock_min_trades', 30)}"
            for m in mkts[:6]
        )
        lines.append(f"Learning: {summary or 'COLD_START'}")
    except Exception:
        lines.append("Learning status: unavailable")

    lines.append(
        f"Telegram auto-push: {tg.is_lifecycle_auto_push_enabled()} | Commands: {', '.join(SUPPORTED_COMMANDS)}"
    )
    return "\n".join(lines)


def _cmd_radar() -> str:
    """Read-only summary of latest cached Session Radar snapshot (zero live scan I/O)."""
    try:
        from agents.market_intelligence.session_radar import build_session_radar_snapshot

        snap = build_session_radar_snapshot()
    except Exception as exc:
        logger.debug("[TG Cmd] Session Radar read failed: %s", exc)
        return "Session Radar unavailable right now."

    posture = str(snap.get("posture") or "IDLE").upper()
    clock = str(snap.get("ist_clock") or snap.get("as_of_ist") or "—")
    scanned = str(snap.get("scanned_at_ist") or "not yet scanned")
    mkts = ", ".join(f"{m.get('label')}:{m.get('status')}" for m in (snap.get("markets") or [])) or "none"
    top = list(snap.get("top_setups") or [])

    lines = [
        f"TradeAI PRO · Session Radar ({clock})",
        f"Posture: {posture} | Last scan: {scanned}",
        f"Markets: {mkts}",
    ]
    if not top:
        lines.append("Approved setups: none right now (STAND DOWN / protect capital).")
    else:
        lines.append(f"Approved setups ({len(top)}):")
        for r in top[:5]:
            rr = r.get("rr")
            rr_txt = f"1:{float(rr):.2f}" if isinstance(rr, (int, float)) else "—"
            lines.append(
                f"- [{r.get('market')}] {r.get('symbol')} {r.get('direction')} {str(r.get('timeframe') or '').upper()} "
                f"| E:{r.get('entry')} SL:{r.get('sl')} TP1:{r.get('tp1')} (R:R {rr_txt})"
            )
    lines.append("Paper tracking only — not financial advice.")
    return "\n".join(lines)


def _cmd_portfolio() -> str:
    """Read-only authoritative Net Ledger portfolio summary (never uses cached dashboard stats)."""
    try:
        from agents.analytics.equity_ledger import build_equity_ledger
        from agents.execution.paper_trading import PaperTradingEngine

        eng = PaperTradingEngine()
        closed = list(eng.get_history(limit=2000) or [])
        led = build_equity_ledger(
            initial_capital=float(getattr(eng, "initial_capital", 100000.0) or 100000.0),
            closed_trades=closed,
            capital_events=getattr(eng, "capital_events", None),
            unrealized_pnl=0.0,
        )
        open_n = len(getattr(eng, "open_trades", None) or [])
        return (
            "TradeAI PRO · Paper Portfolio (Authoritative Ledger)\n"
            f"Cash Equity: ₹{float(led['cash_equity']):,.2f}\n"
            f"Initial Seed: ₹{float(led['initial_capital']):,.2f}\n"
            f"Net Realized P&L: ₹{float(led['net_realized_pnl']):+,.2f} (Costs: ₹{float(led['total_costs']):,.2f})\n"
            f"Open Positions: {open_n} | Closed Trades: {len(closed)}\n"
            "Paper trading only — unrealized MTM viewable on dashboard."
        )
    except Exception as exc:
        logger.debug("[TG Cmd] /portfolio failed: %s", exc)
        return "Paper Portfolio DB unavailable right now."


def _cmd_risk() -> str:
    """Read-only risk engine state summary."""
    try:
        from agents.execution.paper_trading import PaperTradingEngine

        eng = PaperTradingEngine()
        rs = eng.get_risk_state() if hasattr(eng, "get_risk_state") else {}
        open_n = len(getattr(eng, "open_trades", None) or [])
        max_n = int(rs.get("max_open_positions") or 5)
        heat_pct = float(eng.get_portfolio_heat_pct() * 100.0) if hasattr(eng, "get_portfolio_heat_pct") else 0.0
        dd_pct = float(rs.get("drawdown_pct") or 0.0)
        cb = bool(rs.get("circuit_breaker_active", False))
        cl = int(rs.get("consecutive_losses") or 0)
        cap_flag = " [OVER CAP]" if open_n > max_n else ""
        return (
            "TradeAI PRO · Risk State (Paper Only)\n"
            f"Circuit Breaker: {'ACTIVE (HALTED)' if cb else 'OFF'}\n"
            f"Open Positions: {open_n}/{max_n}{cap_flag}\n"
            f"Portfolio Heat: {heat_pct:.2f}% | Drawdown: {dd_pct:.2f}%\n"
            f"Consecutive Losses Today: {cl}/3\n"
            "Read-only — risk limits cannot be edited via Telegram."
        )
    except Exception as exc:
        logger.debug("[TG Cmd] /risk failed: %s", exc)
        return "Risk engine state unavailable right now."


def _cmd_today() -> str:
    """Read-only IST today summary from authoritative ledger."""
    try:
        from agents.notifications.reports import build_period_summary

        rep = build_period_summary(kind="DAILY")
        perf = rep["performance"]
        eq = rep["equity"]
        sh = rep["system_health"]
        return (
            f"TradeAI PRO · Today ({rep['period_label']})\n"
            f"Ledger Equity: ₹{eq['ledger_equity']:,.2f} | Open: {eq['open_positions']}\n"
            f"Closed Today: {perf['closed_trades']} ({perf['wins']}W/{perf['losses']}L/{perf['breakevens']}BE)\n"
            f"Gross: ₹{perf['gross_pnl']:+,.2f} | Costs: -₹{perf['total_costs']:,.2f} | Net: ₹{perf['net_pnl']:+,.2f}\n"
            f"ML: {sh['ml_status']} | Open Incidents: {sh['open_incidents']}\n"
            "Paper trading only — not financial advice."
        )
    except Exception as exc:
        logger.debug("[TG Cmd] /today failed: %s", exc)
        return "Today summary unavailable right now."


def _cmd_help() -> str:
    return (
        "TradeAI PRO Bot Commands (Read-Only · Paper-Only)\n"
        "/status          - System, market focus, heartbeat, ML gate & alert status\n"
        "/health          - On-demand DB, daemon heartbeat & open incidents\n"
        "/portfolio       - Authoritative Net Ledger equity & positions\n"
        "/risk            - Circuit breaker, heat, drawdown & loss halt\n"
        "/today           - Today's IST realized Net P&L & health\n"
        "/radar           - Latest cached Session Radar setups\n"
        "/alerts          - Active PENDING / ACTIVE / TP1_HIT setups\n"
        "/pnl             - Paper lifecycle Gross R / Net R* summary\n"
        "/price BTC       - Live Binance Spot or delayed NSE/FX quote\n"
        "/help            - Show this command menu\n\n"
        "Strictly read-only. Trade execution & config changes are blocked on Telegram."
    )


def handle_telegram_command(raw_text: str) -> Optional[str]:
    """Parse a slash command text and return a plain-text reply (or None for non-commands)."""
    text = str(raw_text or "").strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in _MUTATING_BLOCKED:
        return f"Command {cmd} is blocked. Telegram commands are strictly read-only (paper-trading safety)."
    if cmd in ("/help", "/start"):
        return _cmd_help()
    if cmd == "/price":
        return _lookup_price(arg)
    if cmd == "/pnl":
        return _cmd_pnl()
    if cmd == "/alerts":
        return _cmd_alerts()
    if cmd == "/radar":
        return _cmd_radar()
    if cmd == "/status":
        return _cmd_status()
    if cmd == "/health":
        return _cmd_health()
    if cmd == "/portfolio":
        return _cmd_portfolio()
    if cmd == "/risk":
        return _cmd_risk()
    if cmd == "/today":
        return _cmd_today()
    return f"Unknown command: {cmd}. Send /help for available commands."


def process_telegram_update(update: Dict[str, Any]) -> Dict[str, Any]:
    """Handle one Telegram Bot API Update payload (message or channel_post)."""
    if not isinstance(update, dict):
        return {"ok": False, "reason": "invalid_update"}
    msg = update.get("message") or update.get("channel_post") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = str(msg.get("text") or "").strip()

    if not chat_id or not text.startswith("/"):
        return {"ok": True, "handled": False, "reason": "ignored"}

    if not _is_authorized_chat(chat_id):
        logger.warning("[TG Cmd] Ignored unauthorized chat_id=%s", chat_id)
        return {"ok": True, "handled": False, "reason": "unauthorized_chat"}

    reply = handle_telegram_command(text)
    if not reply:
        return {"ok": True, "handled": False, "reason": "not_command"}

    send_res = tg.send_chat_reply(chat_id, reply)
    return {
        "ok": True,
        "handled": True,
        "command": text.split(None, 1)[0].split("@", 1)[0].lower(),
        "sent": bool(send_res.get("sent")),
        "reply_preview": reply[:160],
    }
