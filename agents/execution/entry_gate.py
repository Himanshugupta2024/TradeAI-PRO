"""
Unified Paper Entry Gate (Single Source of Truth for Every Entry Path).

Shared by:
  - Chart ticket / `POST /api/paper-alerts/track` (`signal_lifecycle.track_paper_signal`)
  - Session Radar auto-paper tracking (`session_radar.py`)
  - Autonomous cycle (`scripts/autonomous_cycle.py`)
  - Manual alerts / tests

Reads ONE config source: `config/risk_profiles.json` (`rule_switches` +
`market_profiles[mkt].default_risk_pct = 0.5%`) plus `config/chart_edge_stats.json`
for negative-edge backtest vetoes.

Hard invariants:
  - Never loosens gates to generate more trades.
  - News/calendar may ONLY block or downgrade risk — never widens SL or boosts size.
  - Rejected setups can be shadow-tracked in `GateAblationTracker` (`gate_ablation:v1`)
    strictly outside realized/unrealized P&L.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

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
    rule_overrides: Optional[Dict[str, Any]] = None,
    record_shadow: Optional[bool] = None,
) -> Dict[str, Any]:
    """Evaluate all mandatory paper-entry gates deterministically.

    Returns `{allowed, code, reason, reasons, risk_pct_cap, news_action,
    backtest_edge, cost_assessment, shadow_recorded, rules_snapshot}`.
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

    def _block(code: str, msg: str) -> None:
        nonlocal primary_code
        if not primary_code:
            primary_code = code
        reasons.append(msg)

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

    # 6. Risk limits (0.5% default cap + open positions + consecutive losses)
    if risk_pct is not None and float(risk_pct) > default_cap + 1e-6:
        _block(
            "RISK_EXCEEDS_MAX",
            f"RISK_EXCEEDS_MAX: requested risk {float(risk_pct):.2f}% > {default_cap:.2f}% cap.",
        )
    if (
        open_positions_count is not None
        and max_open_positions is not None
        and int(max_open_positions) > 0
        and int(open_positions_count) >= int(max_open_positions)
    ):
        _block(
            "MAX_OPEN_POSITIONS",
            f"MAX_OPEN_POSITIONS: {int(open_positions_count)}/{int(max_open_positions)} open.",
        )
    if (
        consecutive_losses is not None
        and max_consecutive_losses is not None
        and int(max_consecutive_losses) > 0
        and int(consecutive_losses) >= int(max_consecutive_losses)
    ):
        _block(
            "CONSECUTIVE_LOSS_HALT",
            f"CONSECUTIVE_LOSS_HALT: {int(consecutive_losses)}/{int(max_consecutive_losses)} consecutive losses.",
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
        "code": "OK" if allowed else primary_code,
        "reason": "" if allowed else reasons[0],
        "reasons": reasons,
        "risk_pct_cap": eff_risk_cap,
        "default_risk_pct": default_cap,
        "news_action": news_action,
        "backtest_edge": edge_info,
        "cost_assessment": cost_assessment,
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
