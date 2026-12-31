"""
Unified Paper Entry Gate (Single Source of Truth for Every Entry Path).

Shared by:
  - Chart Signal Ticket preview (`POST /api/risk/dynamic-sl-tp`)
  - Chart ticket / manual alert submit (`POST /api/paper-alerts/track` -> `track_paper_signal`)
  - Session Radar auto-paper tracking (`session_radar.py`)
  - Autonomous cycle (`scripts/autonomous_cycle.py`)

Reads ONE config source: `config/risk_profiles.json` (`rule_switches` +
`market_profiles[mkt].default_risk_pct = 0.5%`) plus `config/chart_edge_stats.json`
for negative-edge backtest vetoes.

Reads live risk state itself across BOTH trackers:
  1. `PaperTradingEngine` (`open_trades`, `consecutive_losses`, `daily_pnl`, `circuit_breaker_active`)
  2. `signal_lifecycle` (`paper_signal_lifecycle:v1`: open alerts, today's consecutive losses, est. daily loss)

Hard invariants:
  - Fail-closed: if either tracker cannot be read, returns `NO_TRADE` (`RISK_STATE_UNAVAILABLE`).
  - Never loosens gates to generate more trades.
  - News/calendar may ONLY block or downgrade risk — never widens SL or boosts size.
  - Rejected setups can be shadow-tracked in `GateAblationTracker` (`gate_ablation:v1`)
    strictly outside realized/unrealized P&L.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_DEFAULT_MAX_RISK_PCT = 0.5


def get_market_default_risk_pct(market: str) -> float:
    """Return canonical per-trade risk % from `config/risk_profiles.json` (fallback 0.5%)."""
    try:
        from agents.execution.dynamic_sl_tp import MARKET_PROFILES, normalize_market

        prof = MARKET_PROFILES.get(normalize_market(market))
        if prof is not None and float(getattr(prof, "default_risk_pct", 0.0) or 0.0) > 0:
            return float(prof.default_risk_pct)
    except Exception:
        pass
    return _DEFAULT_MAX_RISK_PCT


def read_live_combined_risk_state() -> Dict[str, Any]:
    """Read open positions, consecutive losses, and daily loss from BOTH trackers.

    Raises RuntimeError if either tracker is unreadable so `evaluate_entry_gate`
    fails closed with `NO_TRADE` (`RISK_STATE_UNAVAILABLE`).
    """
    from datetime import datetime, timedelta, timezone
    from agents.execution.runtime_controls import effective_float, effective_int
    from agents.execution.signal_lifecycle import read_lifecycle_risk_snapshot
    from config import settings

    # Tracker 1: PaperTradingEngine
    from api import service as api_svc

    engine = api_svc._get_engine()
    if engine is None:
        raise RuntimeError("PaperTradingEngine unavailable")
    open_trades = getattr(engine, "open_trades", None)
    if open_trades is None:
        raise RuntimeError("PaperTradingEngine.open_trades unavailable")
    rs = engine.get_risk_state()
    if not isinstance(rs, dict):
        raise RuntimeError("PaperTradingEngine.get_risk_state() returned non-dict")

    today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    daily_map = getattr(engine, "_daily_pnl", None)
    if not isinstance(daily_map, dict):
        raise RuntimeError("PaperTradingEngine._daily_pnl unavailable")
    engine_daily_pnl = float(daily_map.get(today_ist, 0.0) or 0.0)
    engine_cap = float(getattr(engine, "capital", 0.0) or getattr(engine, "initial_capital", 0.0) or 0.0)
    if engine_cap <= 0:
        raise RuntimeError(f"PaperTradingEngine.capital non-positive ({engine_cap})")

    max_open = int(
        rs.get("max_open_positions")
        or effective_int("PAPER_MAX_OPEN_GLOBAL", int(getattr(settings, "MAX_POSITIONS", 5) or 5))
        or 5
    )
    max_consec = int(
        rs.get("max_consecutive_losses")
        or effective_int("MAX_CONSECUTIVE_LOSSES", int(getattr(settings, "MAX_CONSECUTIVE_LOSSES", 3) or 3))
        or 3
    )
    raw_lim = rs.get("daily_loss_limit_pct")
    if raw_lim is not None and float(raw_lim) > 0:
        lim_f = float(raw_lim)
        daily_loss_limit_pct = lim_f * 100.0 if lim_f < 1.0 else lim_f
    else:
        daily_loss_limit_pct = float(
            effective_float("DAILY_LOSS_LIMIT_PCT", float(getattr(settings, "DAILY_LOSS_LIMIT_PCT", 3.0) or 3.0))
        )

    # Tracker 2: paper_signal_lifecycle:v1 (strict read — raises on DB error)
    lc = read_lifecycle_risk_snapshot()

    engine_open = len(list(open_trades))
    alert_open = int(lc.get("open_alerts_count") or 0)
    total_open = engine_open + alert_open

    engine_consec = int(rs.get("consecutive_losses") or 0)
    alert_consec = int(lc.get("consecutive_losses_today") or 0)
    eff_consec = max(engine_consec, alert_consec)

    engine_loss_inr = abs(min(0.0, engine_daily_pnl))
    alert_loss_inr = max(0.0, float(lc.get("daily_loss_inr_est") or 0.0))
    total_daily_loss_inr = engine_loss_inr + alert_loss_inr
    daily_loss_pct = (total_daily_loss_inr / engine_cap) * 100.0

    return {
        "engine_open": engine_open,
        "alerts_open": alert_open,
        "open_positions_count": total_open,
        "max_open_positions": max_open,
        "engine_consecutive_losses": engine_consec,
        "alerts_consecutive_losses": alert_consec,
        "consecutive_losses": eff_consec,
        "max_consecutive_losses": max_consec,
        "engine_daily_pnl_inr": round(engine_daily_pnl, 2),
        "alerts_daily_loss_inr_est": round(alert_loss_inr, 2),
        "daily_loss_pct": round(daily_loss_pct, 4),
        "daily_loss_limit_pct": round(daily_loss_limit_pct, 4),
        "capital_inr": round(engine_cap, 2),
        "circuit_breaker_active": bool(rs.get("circuit_breaker_active", False)),
        "circuit_breaker_reason": str(rs.get("circuit_breaker_reason") or ""),
    }


def _maybe_record_shadow(
    *,
    symbol: str,
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    gate_reason: str,
    regime: str,
    record_shadow: Optional[bool],
) -> bool:
    """Persist rejected candidate to `GateAblationTracker` (outside P&L). Never raises."""
    should_record = (
        bool(record_shadow)
        if record_shadow is not None
        else (not bool(os.getenv("PYTEST_CURRENT_TEST")))
    )
    if not should_record:
        return False
    if not symbol or entry <= 0 or sl <= 0 or tp <= 0:
        return False
    try:
        from agents.analytics.gate_ablation import GateAblationTracker

        tracker = GateAblationTracker()
        tracker.record_blocked_candidate(
            symbol=symbol,
            direction=direction,
            entry=float(entry),
            sl=float(sl),
            tp=float(tp),
            gate_reason=str(gate_reason or "ENTRY_GATE_BLOCKED"),
            regime=str(regime or "UNKNOWN"),
        )
        return True
    except Exception as exc:
        logger.debug("[EntryGate] shadow tracking skipped for %s: %s", symbol, exc)
        return False


def evaluate_entry_gate(
    *,
    symbol: str,
    market: str = "CRYPTO",
    direction: str = "LONG",
    timeframe: str = "1h",
    entry: float = 0.0,
    sl: float = 0.0,
    tp1: float = 0.0,
    tp2: Optional[float] = None,
    strategy: str = "",
    regime: str = "UNKNOWN",
    risk_pct: Optional[float] = None,
    cost_assessment: Optional[Dict[str, Any]] = None,
    rr_at_fill: Optional[float] = None,
    news_status: Optional[str] = None,
    news_available: Optional[bool] = None,
    require_news_feed: bool = False,
    open_positions_count: Optional[int] = None,
    max_open_positions: Optional[int] = None,
    consecutive_losses: Optional[int] = None,
    max_consecutive_losses: Optional[int] = None,
    daily_loss_pct: Optional[float] = None,
    daily_loss_limit_pct: Optional[float] = None,
    circuit_breaker_active: Optional[bool] = None,
    read_live_risk_state: bool = True,
    risk_state_reader: Optional[Callable[[], Dict[str, Any]]] = None,
    rule_overrides: Optional[Dict[str, Any]] = None,
    record_shadow: Optional[bool] = None,
) -> Dict[str, Any]:
    """Evaluate all mandatory paper-entry gates deterministically (fail-closed on unreadable state).

    Returns `{allowed, verdict, code, reason, reasons, risk_pct_cap, news_action,
    backtest_edge, cost_assessment, live_risk_state, shadow_recorded, rules_snapshot}`.
    """
    from agents.execution.dynamic_sl_tp import get_chart_backtest_edge, get_rule_switches

    rules = get_rule_switches(rule_overrides)
    mkt_u = str(market or "CRYPTO").strip().upper()
    tf_c = str(timeframe or "1h").strip().lower().split("/")[0]
    dir_u = str(direction or "LONG").strip().upper()
    strat_u = str(strategy or "").strip().upper()
    default_cap = get_market_default_risk_pct(mkt_u)

    reasons: List[str] = []
    primary_code = ""
    news_action = "ALLOW"
    eff_risk_cap = default_cap
    edge_info: Optional[Dict[str, Any]] = None
    live_state: Optional[Dict[str, Any]] = None

    def _block(code: str, msg: str) -> None:
        nonlocal primary_code
        if not primary_code:
            primary_code = code
        reasons.append(msg)

    # 0. Self-read combined live risk state across BOTH trackers (fail-closed -> NO_TRADE)
    needs_live = read_live_risk_state and (
        open_positions_count is None
        or consecutive_losses is None
        or daily_loss_pct is None
        or circuit_breaker_active is None
    )
    if needs_live:
        reader = risk_state_reader or read_live_combined_risk_state
        try:
            live_state = reader()
            if not isinstance(live_state, dict):
                raise RuntimeError("risk_state_reader returned non-dict")
            if open_positions_count is None:
                open_positions_count = int(live_state["open_positions_count"])
            if max_open_positions is None:
                max_open_positions = int(live_state.get("max_open_positions") or 5)
            if consecutive_losses is None:
                consecutive_losses = int(live_state["consecutive_losses"])
            if max_consecutive_losses is None:
                max_consecutive_losses = int(live_state.get("max_consecutive_losses") or 3)
            if daily_loss_pct is None:
                daily_loss_pct = float(live_state["daily_loss_pct"])
            if daily_loss_limit_pct is None:
                daily_loss_limit_pct = float(live_state.get("daily_loss_limit_pct") or 3.0)
            if circuit_breaker_active is None:
                circuit_breaker_active = bool(live_state.get("circuit_breaker_active", False))
        except Exception as exc:
            _block(
                "RISK_STATE_UNAVAILABLE",
                f"RISK_STATE_UNAVAILABLE: cannot read open positions / loss limits across both trackers ({str(exc)[:120]}) — NO_TRADE.",
            )

    # 1. Disabled 15m timeframe (hard gate when rule switch is enabled)
    if bool(rules.get("disable_15m_signals", True)) and tf_c == "15m":
        _block(
            "TIMEFRAME_15M_DISABLED",
            "TIMEFRAME_15M_DISABLED: 15m signals are disabled in config/risk_profiles.json.",
        )

    # 2. Backtest negative-edge veto (only where chart-parity bucket exists & N >= min_sample)
    if strat_u:
        edge_info = get_chart_backtest_edge(mkt_u, tf_c, strategy=strat_u)
        if edge_info and edge_info.get("veto_no_trade"):
            _block(
                "NEGATIVE_BACKTEST_EDGE",
                f"NEGATIVE_BACKTEST_EDGE: {mkt_u}:{tf_c} {strat_u} expectancy "
                f"{edge_info.get('expectancy_r')}R over N={edge_info.get('n')} trades.",
            )

    # 3. Fill R:R gate (minimum 1.50x after slippage/spread)
    min_fill_rr = float(rules.get("min_fill_rr", 1.5))
    if bool(rules.get("enforce_fill_rr_gate", True)) and rr_at_fill is not None:
        if float(rr_at_fill) + 1e-9 < min_fill_rr:
            _block(
                "FILL_RR_BELOW_MIN",
                f"FILL_RR_BELOW_MIN: simulated fill R:R {float(rr_at_fill):.2f}x < {min_fill_rr:.2f}x.",
            )

    # 4. Cost limit gate (`cost_filter_enabled` — fixes legacy `enforce_cost_r_gate` key mismatch!)
    cost_enabled = bool(rules.get("cost_filter_enabled", True))
    if cost_enabled and isinstance(cost_assessment, dict):
        c_status = str(cost_assessment.get("cost_status") or "OK").upper()
        if c_status != "OK":
            c_warns = cost_assessment.get("cost_warnings") or []
            _block(
                c_status if c_status in ("HIGH_COST", "LOW_NET_RR", "NEGATIVE_NET_REWARD") else "COST_GATE_BLOCKED",
                str(c_warns[0]) if c_warns else f"COST_GATE_BLOCKED: status={c_status}",
            )

    # 5. News & calendar gate (may ONLY block or downgrade risk, never widen SL or boost size)
    ns_u = str(news_status or "").strip().upper()
    if ns_u in ("EVENT_BLACKOUT", "NO_NEW_TRADE", "HIGH_RISK_EVENT"):
        news_action = "BLOCK"
        _block(ns_u if ns_u != "NO_NEW_TRADE" else "NEWS_EVENT_BLACKOUT", f"{ns_u}: critical macro/news event window active.")
    elif require_news_feed and (news_available is False or ns_u in ("DATA_UNAVAILABLE", "UNAVAILABLE", "MISSING")):
        news_action = "BLOCK"
        _block("NEWS_FEED_UNAVAILABLE", "NEWS_FEED_UNAVAILABLE: live news/calendar feed unavailable (fail-closed).")
    elif ns_u in ("EVENT_CAUTION", "REDUCED_RISK", "HIGH_RISK", "MIXED_CAUTION", "BEARISH_HEADWIND"):
        news_action = "DOWNGRADE"
        eff_risk_cap = round(min(eff_risk_cap, default_cap * 0.5), 4)

    # 6. Risk limits (0.5% default cap + circuit breaker + open positions + consecutive losses + daily loss)
    if risk_pct is not None and float(risk_pct) > default_cap + 1e-6:
        _block(
            "RISK_EXCEEDS_MAX",
            f"RISK_EXCEEDS_MAX: requested risk {float(risk_pct):.2f}% > {default_cap:.2f}% cap.",
        )
    if circuit_breaker_active is True:
        cb_reason = (live_state or {}).get("circuit_breaker_reason") or "drawdown limit breached"
        _block("CIRCUIT_BREAKER_ACTIVE", f"CIRCUIT_BREAKER_ACTIVE: {cb_reason}")
    if (
        open_positions_count is not None
        and max_open_positions is not None
        and int(max_open_positions) > 0
        and int(open_positions_count) >= int(max_open_positions)
    ):
        _block(
            "MAX_OPEN_POSITIONS",
            f"MAX_OPEN_POSITIONS: {int(open_positions_count)}/{int(max_open_positions)} open across engine + alerts.",
        )
    if (
        consecutive_losses is not None
        and max_consecutive_losses is not None
        and int(max_consecutive_losses) > 0
        and int(consecutive_losses) >= int(max_consecutive_losses)
    ):
        _block(
            "CONSECUTIVE_LOSS_HALT",
            f"CONSECUTIVE_LOSS_HALT: {int(consecutive_losses)}/{int(max_consecutive_losses)} consecutive losses today.",
        )
    if (
        daily_loss_pct is not None
        and daily_loss_limit_pct is not None
        and float(daily_loss_limit_pct) > 0
        and float(daily_loss_pct) >= float(daily_loss_limit_pct)
    ):
        _block(
            "DAILY_LOSS_LIMIT_HIT",
            f"DAILY_LOSS_LIMIT_HIT: daily loss {float(daily_loss_pct):.2f}% >= {float(daily_loss_limit_pct):.2f}% limit.",
        )

    allowed = len(reasons) == 0
    shadow_recorded = False
    if not allowed:
        shadow_recorded = _maybe_record_shadow(
            symbol=symbol,
            direction=dir_u,
            entry=float(entry or 0.0),
            sl=float(sl or 0.0),
            tp=float(tp1 or 0.0),
            gate_reason=primary_code or "ENTRY_GATE_BLOCKED",
            regime=regime,
            record_shadow=record_shadow,
        )

    return {
        "allowed": allowed,
        "verdict": "APPROVED_PAPER" if allowed else "NO_TRADE",
        "code": "OK" if allowed else primary_code,
        "reason": "" if allowed else reasons[0],
        "reasons": reasons,
        "risk_pct_cap": eff_risk_cap,
        "default_risk_pct": default_cap,
        "news_action": news_action,
        "backtest_edge": edge_info,
        "cost_assessment": cost_assessment,
        "live_risk_state": live_state,
        "shadow_recorded": shadow_recorded,
        "rules_snapshot": {
            "cost_filter_enabled": cost_enabled,
            "max_cost_r": float(rules.get("max_cost_r", 0.2)),
            "disable_15m_signals": bool(rules.get("disable_15m_signals", True)),
            "enforce_fill_rr_gate": bool(rules.get("enforce_fill_rr_gate", True)),
            "min_fill_rr": min_fill_rr,
            "default_risk_pct": default_cap,
        },
        "paper_only": True,
    }
