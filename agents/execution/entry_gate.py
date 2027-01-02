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

    engine_open_list = list(open_trades)
    engine_open = len(engine_open_list)
    alert_open = int(lc.get("open_alerts_count") or 0)
    total_open = engine_open + alert_open

    open_positions_detail: List[Dict[str, Any]] = []
    for t in engine_open_list:
        t_sym = str(getattr(t, "symbol", None) or (t.get("symbol") if isinstance(t, dict) else "") or "").strip().upper()
        t_dir = str(getattr(t, "direction", None) or (t.get("direction") if isinstance(t, dict) else "") or "LONG").strip().upper()
        t_mkt = str(getattr(t, "asset_class", None) or (t.get("asset_class") if isinstance(t, dict) else "") or "").strip().upper()
        t_risk = getattr(t, "risk_pct", None) if not isinstance(t, dict) else t.get("risk_pct")
        if t_risk is None:
            try:
                en_f = float(getattr(t, "entry_price", None) or (t.get("entry_price") if isinstance(t, dict) else 0.0) or 0.0)
                sl_f = float(getattr(t, "stop_loss", None) or (t.get("stop_loss") if isinstance(t, dict) else 0.0) or 0.0)
                qty_f = float(getattr(t, "quantity", None) or (t.get("quantity") if isinstance(t, dict) else 0.0) or 0.0)
                fx_f = float(getattr(t, "fx_rate_entry", None) or (t.get("fx_rate_entry") if isinstance(t, dict) else 1.0) or 1.0)
                if fx_f <= 0 or t_mkt == "EQUITY":
                    fx_f = 1.0
                if en_f > 0 and sl_f > 0 and qty_f > 0 and engine_cap > 0:
                    t_risk = round((abs(en_f - sl_f) * qty_f * fx_f / engine_cap) * 100.0, 4)
            except Exception:
                t_risk = None
        if t_sym:
            open_positions_detail.append({
                "symbol": t_sym,
                "direction": "LONG" if t_dir in ("LONG", "BUY") else "SHORT",
                "market": t_mkt,
                "risk_pct": float(t_risk) if t_risk is not None else None,
            })
    for a_det in (lc.get("open_alerts_detail") or []):
        if isinstance(a_det, dict) and a_det.get("symbol"):
            open_positions_detail.append({
                "symbol": str(a_det["symbol"]).strip().upper(),
                "direction": "LONG" if str(a_det.get("direction") or "LONG").upper() in ("LONG", "BUY") else "SHORT",
                "market": str(a_det.get("market") or "").strip().upper(),
                "risk_pct": float(a_det["risk_pct"]) if a_det.get("risk_pct") is not None else None,
            })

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
        "open_positions_detail": open_positions_detail,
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


_CRYPTO_MAJOR_CLUSTER = frozenset({"BTC", "ETH", "SOL"})


def _crypto_cluster_base(symbol: str) -> Optional[str]:
    s = str(symbol or "").strip().upper().replace("/", "").replace("-", "").replace("_", "")
    for base in _CRYPTO_MAJOR_CLUSTER:
        if s == base or s == f"{base}USDT" or s == f"{base}USD" or s == f"{base}USDC" or s == f"{base}PERP":
            return base
    return None


def _max_crypto_cluster_risk_pct() -> float:
    try:
        from config.market_rules import load_price_limits_config

        cfg = load_price_limits_config()
        pl = cfg.get("portfolio_limits") if isinstance(cfg, dict) else None
        if isinstance(pl, dict) and pl.get("max_crypto_cluster_risk_pct") is not None:
            return float(pl["max_crypto_cluster_risk_pct"])
    except Exception:
        pass
    return 1.0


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
    open_positions_detail: Optional[List[Dict[str, Any]]] = None,
    max_open_positions: Optional[int] = None,
    consecutive_losses: Optional[int] = None,
    max_consecutive_losses: Optional[int] = None,
    daily_loss_pct: Optional[float] = None,
    daily_loss_limit_pct: Optional[float] = None,
    circuit_breaker_active: Optional[bool] = None,
    max_crypto_cluster_risk_pct: Optional[float] = None,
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
            if open_positions_detail is None and isinstance(live_state.get("open_positions_detail"), list):
                open_positions_detail = list(live_state["open_positions_detail"])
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

    # 2. Backtest negative-edge veto (applies to explicit strategy AND MANUAL/unlabeled via TRENDLINE_BREAKOUT bucket)
    edge_info = get_chart_backtest_edge(mkt_u, tf_c, strategy=strat_u) if strat_u else None
    if edge_info is None:
        ref_edge = get_chart_backtest_edge(mkt_u, tf_c, strategy="TRENDLINE_BREAKOUT")
        if ref_edge and ref_edge.get("veto_no_trade"):
            edge_info = ref_edge
    if edge_info and edge_info.get("veto_no_trade"):
        _block(
            "NEGATIVE_BACKTEST_EDGE",
            f"NEGATIVE_BACKTEST_EDGE: {mkt_u}:{tf_c} {strat_u or 'TRENDLINE_BREAKOUT'} "
            f"(bucket {edge_info.get('strategy', 'TRENDLINE_BREAKOUT')}) expectancy "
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

    # 7. Hard BTC/ETH/SOL same-direction combined risk cap (> 1.0% -> NO_TRADE block)
    cluster_cap = float(
        max_crypto_cluster_risk_pct
        if max_crypto_cluster_risk_pct is not None
        else _max_crypto_cluster_risk_pct()
    )
    cand_cluster_base = _crypto_cluster_base(symbol)
    crypto_cluster_risk_pct: Optional[float] = None
    if cand_cluster_base is not None and cluster_cap > 0 and open_positions_detail is not None:
        cand_dir_norm = "LONG" if dir_u in ("LONG", "BUY") else "SHORT"
        existing_cluster_risk = 0.0
        for p in open_positions_detail:
            if not isinstance(p, dict):
                continue
            p_base = _crypto_cluster_base(p.get("symbol", ""))
            if p_base is None:
                continue
            p_dir = "LONG" if str(p.get("direction") or "LONG").upper() in ("LONG", "BUY") else "SHORT"
            if p_dir != cand_dir_norm:
                continue
            p_r = p.get("risk_pct")
            existing_cluster_risk += float(p_r) if (p_r is not None and float(p_r) > 0) else default_cap
        cand_eff_risk = float(risk_pct) if (risk_pct is not None and float(risk_pct) > 0) else eff_risk_cap
        crypto_cluster_risk_pct = round(existing_cluster_risk + cand_eff_risk, 4)
        if crypto_cluster_risk_pct > cluster_cap + 1e-6:
            _block(
                "CRYPTO_CLUSTER_RISK_CAP",
                f"CRYPTO_CLUSTER_RISK_CAP: combined BTC/ETH/SOL {cand_dir_norm} risk "
                f"{crypto_cluster_risk_pct:.2f}% > {cluster_cap:.2f}% hard limit "
                f"(existing {existing_cluster_risk:.2f}% + candidate {cand_eff_risk:.2f}%).",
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
        "crypto_cluster_risk_pct": crypto_cluster_risk_pct,
        "max_crypto_cluster_risk_pct": cluster_cap,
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
