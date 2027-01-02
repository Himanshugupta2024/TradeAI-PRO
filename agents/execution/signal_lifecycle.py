"""
Paper Signal Lifecycle Tracker (Entry -> TP1 -> Trailing SL -> TP2 / SL_HIT).

Persists bounded state (max 50 alerts) in `runtime_state` key
`paper_signal_lifecycle:v1` so it survives Render Free restarts when Postgres
is connected and never needs local disk persistence.

Hard safety contracts:
- Strictly paper-only tracking — never places live orders.
- Enforces valid LONG/SHORT geometry and minimum R:R >= 1.5x at TP1.
- Conservative SL-first resolution when one candle touches both SL and TP.
- Uses Decimal math for exact R:R and points-booked accounting.
- Never fabricates win rates or hides stopped-out alerts.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from agents.execution.contract_specs import (
    compute_roundtrip_cost_breakdown,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.execution.currency import to_decimal
from agents.execution.direction_guard import (
    make_signal_id,
    parse_iso_ts,
    validate_trade_plan,
)
from agents.execution.trailing_sl import TrailingStopManager
from db.runtime_state import get_runtime_state, set_runtime_state

logger = logging.getLogger(__name__)

STATE_KEY = "paper_signal_lifecycle:v1"
_IST = timezone(timedelta(hours=5, minutes=30))
MAX_ALERTS = 50
_TERMINAL_STATUSES = frozenset({
    "TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED",
})
_ALLOWED_TRANSITIONS: Dict[str, frozenset[str]] = {
    "PENDING": frozenset({"ACTIVE", "EXPIRED", "CANCELLED"}),
    "ACTIVE": frozenset({"TP1_HIT", "TP2_HIT", "SL_HIT", "LIQUIDATED", "MANUAL_EXIT"}),
    "TP1_HIT": frozenset({"TP2_HIT", "BE_TRAIL_EXIT", "MANUAL_EXIT"}),
}


def is_valid_status_transition(src: str, dst: str) -> bool:
    """Strict paper lifecycle state machine validator (blocks backward transitions from terminal states)."""
    s = str(src or "").strip().upper()
    d = str(dst or "").strip().upper()
    if s == d:
        return True
    if s in _TERMINAL_STATUSES:
        return False
    return d in _ALLOWED_TRANSITIONS.get(s, frozenset())
MIN_RR_TP1 = Decimal("1.5")
CANONICAL_MARKETS = (
    "ORDERBLOCK",
    "FNO",
    "CRYPTO",
    "FOREX",
    "COMMODITY",
    "INDEX_MOVERS",
)
_YAHOO_TF_MAP = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}
_YAHOO_RANGE_MAP = {"1m": "5d", "5m": "5d", "15m": "1mo", "30m": "1mo", "1h": "3mo", "4h": "3mo", "1d": "1y"}
_COMMODITY_TICKER_MAP = {
    "GOLD": "GC=F", "GOLDM": "GC=F", "XAUUSD": "GC=F", "XAU/USD": "GC=F",
    "SILVER": "SI=F", "SILVERM": "SI=F", "XAGUSD": "SI=F", "XAG/USD": "SI=F",
    "CRUDEOIL": "CL=F", "CRUDEOILM": "CL=F", "WTI": "CL=F",
    "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F",
}
_INDEX_TICKER_MAP = {
    "NIFTY": "^NSEI", "NIFTY50": "^NSEI", "NIFTY 50": "^NSEI",
    "BANKNIFTY": "^NSEBANK", "NIFTYBANK": "^NSEBANK", "SENSEX": "^BSESN",
}


def normalize_market_bucket(market: Any, symbol: str = "", strategy_variant: str = "") -> str:
    """Normalize any terminal/market alias into one of the 6 canonical market buckets."""
    from agents.analytics.feedback_loop import classify_market_bucket

    return classify_market_bucket(
        asset_class=str(market or "").strip().upper(),
        symbol=symbol,
        signal_type=strategy_variant,
    )


def _to_yahoo_ticker(symbol: str, bucket: str) -> str:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return ""
    if sym.startswith("^") or sym.endswith("=X") or sym.endswith("=F") or sym.endswith(".NS"):
        return sym
    if bucket == "FOREX":
        clean = sym.replace("/", "").replace("_", "")
        return f"{clean}=X" if len(clean) == 6 else sym
    if bucket == "COMMODITY":
        return _COMMODITY_TICKER_MAP.get(sym, sym)
    if bucket in ("FNO", "INDEX_MOVERS"):
        clean = sym.replace("FUT", "").strip()
        if clean in _INDEX_TICKER_MAP:
            return _INDEX_TICKER_MAP[clean]
        return f"{clean}.NS"
    return f"{sym}.NS"

_LOCK = threading.Lock()
_MEMORY_STATE: Dict[str, Any] = {"alerts": []}


_BE_SL_MSG_RE = re.compile(r"SL\s*(?:→|->|to)\s*BE\s+([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)


def _extract_be_sl_price(event: Dict[str, Any]) -> Optional[float]:
    """Return moved SL price for a BE event — never confuse TP1 hit price with the active stop."""
    raw_sl = event.get("sl_price")
    if raw_sl not in (None, ""):
        try:
            val = float(raw_sl)
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
    ev_type = str(event.get("type") or "").upper()
    if ev_type == "SL_MOVED_BE":
        try:
            val = float(event.get("price") or 0.0)
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
        return None
    if ev_type == "TP1_HIT":
        m = _BE_SL_MSG_RE.search(str(event.get("message") or ""))
        if m:
            try:
                val = float(m.group(1))
                if math.isfinite(val) and val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_alerts() -> List[Dict[str, Any]]:
    try:
        stored = get_runtime_state(STATE_KEY)
        if isinstance(stored, dict) and isinstance(stored.get("alerts"), list):
            return list(stored["alerts"])
    except Exception as exc:
        logger.debug("[SignalLifecycle] runtime_state read fallback to memory: %s", exc)
    return list(_MEMORY_STATE.get("alerts") or [])


def _save_alerts(alerts: List[Dict[str, Any]]) -> None:
    capped = alerts[:MAX_ALERTS]
    payload = {"alerts": capped, "updated_at": _now_iso()}
    _MEMORY_STATE["alerts"] = capped
    try:
        set_runtime_state(STATE_KEY, payload)
    except Exception as exc:
        logger.debug("[SignalLifecycle] runtime_state write kept in memory: %s", exc)


def reset_lifecycle_memory() -> None:
    """Clear in-memory fallback list (for isolated unit tests)."""
    with _LOCK:
        _MEMORY_STATE["alerts"] = []


def _fmt_px(val: float) -> str:
    n = abs(float(val))
    if n < 0.001:
        return f"{val:.8f}"
    if n < 0.1:
        return f"{val:.5f}"
    if n < 10:
        return f"{val:.4f}"
    return f"{val:,.2f}"


def format_signal_card_text(alert: Dict[str, Any]) -> str:
    """Format a compact aligned text card for copy or plain-text fallback."""
    d = str(alert.get("direction") or "LONG").upper()
    emoji = "🟢" if d == "LONG" else "🔴"
    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    tf = str(alert.get("timeframe") or "1h").upper()
    status = str(alert.get("status") or "PENDING")
    entry_f = float(alert["entry"])
    orig_sl_f = float(alert.get("original_sl") or alert["current_sl"])
    risk_f = abs(entry_f - orig_sl_f)
    sl_pct = (risk_f / entry_f * 100.0) if entry_f > 0 and risk_f > 0 else None
    sl_suffix = " (BE)" if alert.get("breakeven_active") else (f" (-{sl_pct:.2f}%)" if sl_pct is not None else "")
    lines = [
        f"{emoji} {sym} {d} (PAPER · {status} · {tf})",
        f"Entry: {_fmt_px(entry_f)}",
        f"TP1:   {_fmt_px(float(alert['tp1']))} (1:{alert.get('rr_tp1', '—')})",
        f"TP2:   {_fmt_px(float(alert['tp2']))} (1:{alert.get('rr_tp2', '—')})",
        f"SL:    {_fmt_px(float(alert['current_sl']))}{sl_suffix}",
    ]
    if alert.get("points_booked") is not None:
        pts = float(alert["points_booked"])
        sign = "+" if pts >= 0 else ""
        extra = ""
        if risk_f > 0:
            gr = pts / risk_f
            c_dec, _, _ = _resolve_alert_cost_r(alert)
            extra = f" | {gr:+.2f}R gross"
            if c_dec is not None:
                extra += f" · {gr - float(c_dec):+.2f}R net*"
        lines.append(f"Result: {sign}{_fmt_px(pts)} pts{extra} (paper)")
    lines.append("TradeAI PRO · Paper evaluation only (not financial advice)")
    return "\n".join(lines)


def _validate_geometry(direction: str, entry: float, sl: float, tp1: float, tp2: Optional[float]) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    e_d = to_decimal(entry)
    s_d = to_decimal(sl)
    t1_d = to_decimal(tp1)
    if e_d <= 0 or s_d <= 0 or t1_d <= 0:
        raise ValueError("Entry, SL, and TP1 must be positive numbers.")

    risk = abs(e_d - s_d)
    if risk <= 0:
        raise ValueError("SL cannot equal Entry.")

    if direction == "LONG":
        if not (s_d < e_d < t1_d):
            raise ValueError("LONG geometry requires SL < Entry < TP1.")
        t2_d = to_decimal(tp2) if (tp2 is not None and float(tp2) > 0) else (e_d + risk * Decimal("3"))
        if t2_d <= t1_d:
            raise ValueError("LONG geometry requires TP1 < TP2.")
    elif direction == "SHORT":
        if not (t1_d < e_d < s_d):
            raise ValueError("SHORT geometry requires TP1 < Entry < SL.")
        t2_d = to_decimal(tp2) if (tp2 is not None and float(tp2) > 0) else max(Decimal("0.000001"), e_d - risk * Decimal("3"))
        if t2_d >= t1_d:
            raise ValueError("SHORT geometry requires TP2 < TP1.")
    else:
        raise ValueError("Direction must be LONG or SHORT.")

    guard = validate_trade_plan(direction, entry, sl, tp1, float(t2_d), min_rr=float(MIN_RR_TP1))
    if not guard["valid"]:
        rr1_tmp = (abs(t1_d - e_d) / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rr1_tmp < MIN_RR_TP1:
            raise ValueError(f"TP1 Risk:Reward {rr1_tmp}x is below minimum {MIN_RR_TP1}x guardrail.")
        raise ValueError(guard["reason"] or "Invalid trade plan geometry.")

    rr1 = (abs(t1_d - e_d) / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rr2 = (abs(t2_d - e_d) / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return t2_d, rr1, rr2, risk


def compute_isolated_liq_metrics(
    direction: str,
    entry: float,
    sl: float,
    leverage: float = 1.0,
    *,
    mmr: float = 0.005,
    roundtrip_bps: float = 34.0,
) -> Dict[str, Any]:
    """Compute approximate isolated-margin liquidation & safety status using Decimal math."""
    d = str(direction or "LONG").strip().upper()
    e_d = to_decimal(entry)
    s_d = to_decimal(sl)
    lev_d = to_decimal(leverage)
    mmr_d = max(Decimal("0.001"), min(Decimal("0.10"), to_decimal(mmr)))
    rt_d = to_decimal(roundtrip_bps) / Decimal("10000")
    if lev_d < Decimal("1") or lev_d > Decimal("20"):
        raise ValueError("Leverage must be between 1x and 20x (isolated paper simulator).")
    if e_d <= 0 or s_d <= 0:
        raise ValueError("Entry and SL must be positive numbers.")
    sl_pct = abs(e_d - s_d) / e_d
    denom = sl_pct * Decimal("1.25") + mmr_d + rt_d
    max_safe = max(1, min(20, int(Decimal("1") / denom))) if denom > 0 else 1
    fee_pct_margin = float(((to_decimal(roundtrip_bps) / Decimal("100")) * lev_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if lev_d == Decimal("1"):
        return {
            "leverage": 1.0,
            "margin_mode": "SPOT",
            "mmr": float(mmr_d),
            "est_liq_price": None,
            "max_safe_leverage": max_safe,
            "liq_status": "SPOT_NO_LIQ",
            "fee_pct_on_margin": fee_pct_margin,
        }
    inv_l = Decimal("1") / lev_d
    liq_dist_pct = inv_l - mmr_d
    if d == "SHORT":
        liq_d = e_d * (Decimal("1") + inv_l - mmr_d)
        breached = (liq_d <= s_d) or (liq_dist_pct <= sl_pct)
    else:
        liq_d = max(Decimal("0"), e_d * (Decimal("1") - inv_l + mmr_d))
        breached = (liq_d >= s_d) or (liq_dist_pct <= sl_pct)
    liq_status = "LIQ_BEFORE_SL" if breached else ("LIQ_BUFFER_TIGHT" if liq_dist_pct < sl_pct * Decimal("1.25") else "OK")
    return {
        "leverage": float(lev_d),
        "margin_mode": "ISOLATED",
        "mmr": float(mmr_d),
        "est_liq_price": float(liq_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "max_safe_leverage": max_safe,
        "liq_status": liq_status,
        "fee_pct_on_margin": fee_pct_margin,
    }


def _safe_pf(win_sum: Decimal, loss_sum: Decimal) -> Optional[float]:
    """Return Profit Factor rounded to 2dp; None when loss_sum == 0 (never Inf)."""
    if loss_sum <= 0:
        return None
    if win_sum <= 0:
        return 0.0
    return float((win_sum / loss_sum).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _sample_tier(n: int) -> str:
    if n < 30:
        return "INSUFFICIENT_SAMPLE"
    if n < 100:
        return "LOW_CONFIDENCE"
    if n < 250:
        return "PROVISIONAL"
    return "BETTER_VALIDATION_SAMPLE"


def _spec_hint_for_market(market_bucket: str) -> str:
    if market_bucket == "FNO":
        return "FUTURES"
    if market_bucket in ("ORDERBLOCK", "INDEX_MOVERS"):
        return "NSE_EQUITY"
    return market_bucket


def compute_cost_assessment(
    symbol: str,
    market: str,
    direction: str,
    entry: float,
    sl: float,
    tp1: float,
    tp2: Optional[float] = None,
    *,
    cost_be_offset: Optional[float] = None,
    max_cost_r: Optional[float] = None,
    min_net_rr: Optional[float] = None,
) -> Dict[str, Any]:
    """Single-source-of-truth cost-aware risk assessment before accepting a paper signal.

    Separates fees, spread, and slippage using `contract_specs.compute_roundtrip_cost_breakdown`
    and preserves backward-compatible `fee_only_bps` from `MARKET_PROFILES` (`cost_be_offset` if >0).
    """
    from agents.execution.dynamic_sl_tp import MARKET_PROFILES, get_rule_switches, normalize_market

    e_d = to_decimal(entry)
    s_d = to_decimal(sl)
    t1_d = to_decimal(tp1)
    if e_d <= 0 or s_d <= 0 or t1_d <= 0:
        raise ValueError("Entry, SL, and TP1 must be positive numbers.")
    risk_d = abs(e_d - s_d)
    if risk_d <= 0:
        raise ValueError("SL cannot equal Entry.")
    rew_d = abs(t1_d - e_d)
    d_up = str(direction or "LONG").strip().upper()
    if (d_up == "LONG" and not (s_d < e_d < t1_d)) or (d_up == "SHORT" and not (t1_d < e_d < s_d)):
        raise ValueError(f"Invalid {d_up} geometry for cost assessment.")

    bucket = normalize_market_bucket(market, symbol=symbol)
    spec_hint = _spec_hint_for_market(bucket)
    bd = compute_roundtrip_cost_breakdown(symbol, market_hint=spec_hint)

    norm_mkt = "NSE_EQUITY" if bucket in ("ORDERBLOCK", "INDEX_MOVERS") else normalize_market(bucket)
    prof = MARKET_PROFILES.get(norm_mkt)
    profile_fee_bps = float(prof.roundtrip_cost_bps or 0.0) if prof else float(bd.get("fee_bps_rt") or 0.0)
    fee_bps_rt = float(bd.get("fee_bps_rt") or profile_fee_bps)
    spread_bps_rt = float(bd.get("spread_bps_rt") or 0.0)
    slippage_bps_rt = float(bd.get("slippage_bps_rt") or 0.0)

    has_recorded = cost_be_offset is not None and float(cost_be_offset) > 0.0
    if has_recorded:
        rec_off_d = to_decimal(cost_be_offset)
        fee_pts_d = rec_off_d
        fee_bps_used = float((rec_off_d * Decimal("10000") / e_d).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
        cost_source = "RECORDED_OFFSET"
    else:
        fee_bps_used = profile_fee_bps
        fee_pts_d = e_d * to_decimal(fee_bps_used) / Decimal("10000")
        cost_source = "ESTIMATED_REFERENCE_PROFILE"

    # Full realistic cost includes fee + spread + slippage; fee-only kept separate for parity
    spread_pts_d = e_d * to_decimal(spread_bps_rt) / Decimal("10000")
    slippage_pts_d = e_d * to_decimal(slippage_bps_rt) / Decimal("10000")
    full_cost_pts_d = fee_pts_d + spread_pts_d + slippage_pts_d
    full_cost_bps_used = round(fee_bps_used + spread_bps_rt + slippage_bps_rt, 2)

    expected_net_reward_d = rew_d - full_cost_pts_d
    expected_net_reward_fee_only_d = rew_d - fee_pts_d
    gross_rr_d = rew_d / risk_d
    # Include full RT cost in effective denominator loss as conservative net R:R
    net_risk_d = risk_d + full_cost_pts_d
    net_rr_d = expected_net_reward_d / net_risk_d if net_risk_d > 0 else Decimal("0")
    net_rr_fee_only_d = expected_net_reward_fee_only_d / (risk_d + fee_pts_d)
    cost_r_full_d = full_cost_pts_d / risk_d
    cost_r_fee_only_d = fee_pts_d / risk_d
    cost_to_reward_d = (full_cost_pts_d / rew_d) if rew_d > 0 else Decimal("999")
    sl_dist_pct = float((risk_d / e_d * Decimal("100")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))

    rules = get_rule_switches()
    eff_max_cost_r = float(max_cost_r if max_cost_r is not None else rules.get("max_cost_r", 0.20))
    eff_min_net_rr = float(min_net_rr if min_net_rr is not None else rules.get("min_net_rr", 1.50))

    warnings: List[str] = []
    if float(cost_r_full_d) > eff_max_cost_r + 1e-12:
        warnings.append(
            f"COST_R_EXCEEDS_MAX: est. full RT cost {float(cost_r_full_d):.3f}R ({full_cost_bps_used:.1f} bps: "
            f"fee {fee_bps_used:.1f} + spread {spread_bps_rt:.1f} + slip {slippage_bps_rt:.1f}) > {eff_max_cost_r:.2f}R max "
            f"(SL dist {sl_dist_pct:.2f}%)."
        )
    elif float(cost_r_fee_only_d) > eff_max_cost_r + 1e-12:
        warnings.append(
            f"FEE_COST_R_HIGH: fee-only cost {float(cost_r_fee_only_d):.3f}R > {eff_max_cost_r:.2f}R max."
        )
    if float(expected_net_reward_d) <= 0:
        warnings.append("NET_UNPROFITABLE: expected TP1 gross reward does not cover estimated fee+spread+slippage.")
    elif float(net_rr_d) < eff_min_net_rr:
        warnings.append(
            f"NET_RR_BELOW_MIN: net R:R {float(net_rr_d):.2f}x (gross {float(gross_rr_d):.2f}x) < {eff_min_net_rr:.2f}x min after fee+spread+slippage."
        )
    if float(cost_to_reward_d) > 0.20:
        warnings.append(
            f"HIGH_COST_TO_REWARD: costs consume {float(cost_to_reward_d * Decimal('100')):.1f}% of expected TP1 reward."
        )

    if float(expected_net_reward_d) <= 0:
        cost_status = "NET_UNPROFITABLE"
    elif float(cost_r_full_d) > eff_max_cost_r + 1e-12:
        cost_status = "HIGH_COST"
    elif float(net_rr_d) < eff_min_net_rr:
        cost_status = "LOW_NET_RR"
    else:
        cost_status = "OK"

    return {
        "market": bucket,
        "cost_source": cost_source,
        "fee_bps_rt": round(fee_bps_used, 2),
        "spread_bps_rt": round(spread_bps_rt, 2),
        "slippage_bps_rt": round(slippage_bps_rt, 2),
        "full_cost_bps_rt": full_cost_bps_used,
        "sl_distance_pct": sl_dist_pct,
        "expected_gross_reward_pts": float(rew_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_gross_rr": float(gross_rr_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "expected_fee_pts": float(fee_pts_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_spread_pts": float(spread_pts_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_slippage_pts": float(slippage_pts_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_total_cost_pts": float(full_cost_pts_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_net_reward_pts": float(expected_net_reward_d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)),
        "expected_net_rr": float(net_rr_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "expected_net_rr_fee_only": float(net_rr_fee_only_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "fee_only_cost_r": round(float(cost_r_fee_only_d), 3),
        "full_cost_r": round(float(cost_r_full_d), 3),
        "cost_to_reward_ratio": round(float(cost_to_reward_d), 4),
        "cost_to_reward_pct": round(float(cost_to_reward_d * Decimal("100")), 1),
        "max_cost_r_limit": eff_max_cost_r,
        "min_net_rr_limit": eff_min_net_rr,
        "min_sl_pct_for_max_cost_r": round((full_cost_bps_used / 100.0) / max(eff_max_cost_r, 0.01), 2),
        "cost_status": cost_status,
        "cost_warnings": warnings,
        "eligible_under_strict_cost_gate": len(warnings) == 0 or (float(cost_r_full_d) <= eff_max_cost_r + 1e-12 and float(net_rr_d) >= eff_min_net_rr and float(expected_net_reward_d) > 0),
        "paper_only": True,
    }


def track_paper_signal(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Register a validated paper setup into the TP1/TP2 + trailing-SL lifecycle tracker."""
    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("Symbol is required.")
    raw_market = str(payload.get("market") or "CRYPTO").strip().upper()
    direction = str(payload.get("direction") or "LONG").strip().upper()
    timeframe = str(payload.get("timeframe") or "1h").strip().lower()
    timeframe_warning = "15M_HIGH_NOISE" if timeframe == "15m" else None
    strategy_variant = str(payload.get("strategy_variant") or "MANUAL").strip().upper()[:24]
    market = normalize_market_bucket(raw_market, symbol=symbol, strategy_variant=strategy_variant)
    regime_at_entry = str(payload.get("regime_at_entry") or "UNKNOWN").strip().upper()[:24]
    net_rr_raw = payload.get("net_rr_at_entry")
    net_rr_at_entry = float(net_rr_raw) if net_rr_raw not in (None, "") else None
    qs_raw = payload.get("quality_score")
    quality_score: Optional[float] = None
    if qs_raw not in (None, ""):
        try:
            q_f = float(qs_raw)
            if 0.0 <= q_f <= 100.0:
                quality_score = round(q_f, 1)
        except (TypeError, ValueError):
            quality_score = None
    auto_log_feedback = bool(payload.get("auto_log_feedback", True))
    entry = float(payload["entry"])
    sl = float(payload["sl"])
    tp1 = float(payload["tp1"])
    tp2_raw = payload.get("tp2")
    tp3_raw = payload.get("tp3")
    atr = float(payload["atr"]) if payload.get("atr") is not None else 0.0
    scaled_out_pct = max(0, min(90, int(payload.get("scaled_out_pct") or 0)))
    sl_mode = str(payload.get("sl_mode") or "ATR").strip().upper()
    if sl_mode not in ("ATR", "STRUCTURE", "EMA20"):
        sl_mode = "ATR"
    sl_basis = str(payload.get("sl_basis") or "").strip()[:120]
    raw_be_off = payload.get("cost_be_offset")
    try:
        parsed_be_off = float(raw_be_off) if raw_be_off not in (None, "") else 0.0
    except (TypeError, ValueError):
        parsed_be_off = 0.0
    if parsed_be_off > 0.0:
        cost_be_offset = parsed_be_off
        cost_be_source = "RECORDED_OFFSET"
    else:
        try:
            from agents.execution.dynamic_sl_tp import MARKET_PROFILES, normalize_market
            prof = MARKET_PROFILES[normalize_market(market)]
            cost_be_offset = round(entry * float(prof.roundtrip_cost_bps or 0.0) / 10000.0, 8) if entry > 0 else 0.0
            cost_be_source = "MARKET_DEFAULT"
        except Exception:
            cost_be_offset = 0.0
            cost_be_source = "UNAVAILABLE"

    t2_d, rr1, rr2, _ = _validate_geometry(direction, entry, sl, tp1, float(tp2_raw) if tp2_raw else None)
    cost_assess = compute_cost_assessment(
        symbol=symbol,
        market=market,
        direction=direction,
        entry=entry,
        sl=sl,
        tp1=tp1,
        tp2=float(t2_d),
        cost_be_offset=cost_be_offset if cost_be_source == "RECORDED_OFFSET" else None,
        max_cost_r=payload.get("max_cost_r"),
        min_net_rr=payload.get("min_net_rr"),
    )
    lev_raw = payload.get("leverage")
    lev_val = float(lev_raw) if lev_raw not in (None, "") else 1.0
    if lev_val > 1.0 and market != "CRYPTO":
        raise ValueError("Leverage simulator currently supports CRYPTO isolated paper setups only.")
    liq_info = compute_isolated_liq_metrics(direction, entry, sl, lev_val)
    if liq_info["liq_status"] == "LIQ_BEFORE_SL":
        raise ValueError(
            f"LIQ_BEFORE_SL: est. liquidation {_fmt_px(liq_info['est_liq_price'])} triggers before SL {_fmt_px(sl)} at {lev_val:g}x (max safe: {liq_info['max_safe_leverage']}x)."
        )
    spec_hint = "FUTURES" if market == "FNO" else ("NSE_EQUITY" if market in ("ORDERBLOCK", "INDEX_MOVERS") else market)
    spec = resolve_contract_spec(symbol, market_hint=spec_hint)
    sim_fill = simulate_realistic_fill(direction, entry, spec=spec, is_entry=True, symbol=symbol)
    fill_px = float(sim_fill.get("fill_price") or 0.0)
    fill_source = str(sim_fill.get("quote_mode") or "ESTIMATED_SPREAD")
    fill_tick = str(sim_fill.get("tick_size_used") or spec.tick_size)
    fill_ts = str(sim_fill.get("timestamp_utc") or _now_iso())
    stale_reasons: List[str] = []
    fill_dev_pct = (abs(fill_px - entry) / entry) if (entry > 0 and fill_px > 0) else 1.0
    if fill_px <= 0 or fill_dev_pct > 0.02:
        stale_reasons.append(
            f"STALE_PRICE: simulated fill {fill_px} deviates {fill_dev_pct * 100.0:.2f}% from entry {entry} "
            f"(source={fill_source}, tick={fill_tick}, ts={fill_ts})."
        )
        rr_at_fill = None
    else:
        risk_fill = (fill_px - sl) if direction == "LONG" else (sl - fill_px)
        reward_fill = (tp1 - fill_px) if direction == "LONG" else (fill_px - tp1)
        rr_at_fill = round(reward_fill / risk_fill, 2) if risk_fill > 0 else 0.0
    if payload.get("current_price") is not None:
        cp_val = float(payload["current_price"])
        if bool(payload.get("trigger_immediately")) and entry > 0 and cp_val > 0 and (abs(cp_val - entry) / entry) > 0.02:
            stale_reasons.append(
                f"STALE_PRICE: live price {cp_val} deviates {abs(cp_val - entry) / entry * 100.0:.2f}% from entry {entry}."
            )
        cp_guard = validate_trade_plan(
            direction, entry, sl, tp1, float(t2_d),
            current_price=cp_val,
            symbol=symbol, timeframe=timeframe,
        )
        if not cp_guard["valid"]:
            stale_reasons.append(f"{cp_guard['status']}: {cp_guard['reason']}")
    from agents.execution.dynamic_sl_tp import get_rule_switches
    from agents.execution.entry_gate import evaluate_entry_gate

    rules = get_rule_switches()
    # Build explicit rule overrides only when caller explicitly supplies a toggle
    # (never defaults to disabling cost_filter_enabled!).
    rule_overrides: Dict[str, Any] = {}
    if payload.get("enforce_cost_gate") is not None:
        rule_overrides["cost_filter_enabled"] = bool(payload["enforce_cost_gate"])
    if payload.get("allow_15m") is True:
        rule_overrides["disable_15m_signals"] = False
    if payload.get("max_cost_r") is not None:
        rule_overrides["max_cost_r"] = float(payload["max_cost_r"])
    if payload.get("min_fill_rr") is not None:
        rule_overrides["min_fill_rr"] = float(payload["min_fill_rr"])

    gate = evaluate_entry_gate(
        symbol=symbol,
        market=market,
        direction=direction,
        timeframe=timeframe,
        entry=entry,
        sl=sl,
        tp1=tp1,
        tp2=float(t2_d),
        strategy=str(payload.get("strategy") or strategy_variant),
        regime=regime_at_entry,
        risk_pct=(float(payload["risk_pct"]) if payload.get("risk_pct") not in (None, "") else None),
        cost_assessment=cost_assess,
        rr_at_fill=rr_at_fill,
        news_status=payload.get("news_status") or payload.get("event_risk_action"),
        news_available=payload.get("news_available"),
        require_news_feed=bool(payload.get("require_news_feed", False)),
        rule_overrides=rule_overrides or None,
        record_shadow=payload.get("record_shadow"),
    )
    if stale_reasons or not gate["allowed"]:
        combined = stale_reasons + list(gate.get("reasons") or [])
        if not combined:
            combined = [gate["reason"] or f"{gate['code']}: ENTRY_GATE_BLOCKED"]
        raise ValueError(" | ".join(dict.fromkeys(combined)))
    tp3_val: Optional[float] = None
    if tp3_raw is not None and float(tp3_raw) > 0:
        cand_tp3 = float(tp3_raw)
        if (direction == "LONG" and cand_tp3 >= float(t2_d)) or (direction == "SHORT" and cand_tp3 <= float(t2_d)):
            tp3_val = cand_tp3

    now = _now_iso()
    expires_at_val = payload.get("expires_at")
    if not expires_at_val and strategy_variant == "SESSION_RADAR":
        expires_at_val = compute_pending_expiry_iso(now, timeframe)
    alert_id = uuid.uuid4().hex[:10]
    sig_id = str(payload.get("signal_id") or "").strip() or make_signal_id(
        symbol, timeframe, direction, entry, sl, tp1, payload.get("last_candle_ts") or ""
    )
    from config import settings as _cfg

    raw_settle = payload.get("engine_settle_enabled")
    engine_settle_enabled = (
        bool(raw_settle)
        if raw_settle is not None
        else bool(getattr(_cfg, "PAPER_LIFECYCLE_SETTLE_TO_ENGINE", True))
    )
    alert: Dict[str, Any] = {
        "id": alert_id,
        "signal_id": sig_id,
        "symbol": symbol,
        "market": market,
        "direction": direction,
        "timeframe": timeframe,
        "timeframe_warning": timeframe_warning,
        "setup_tf": str(payload.get("setup_tf") or timeframe).strip().lower(),
        "data_source": str(payload.get("data_source") or "").strip().upper() or None,
        "entry": entry,
        "entry_fill_price": fill_px,
        "fill_source": fill_source,
        "fill_tick_size": fill_tick,
        "fill_timestamp_utc": fill_ts,
        "rr_at_fill": rr_at_fill,
        "original_sl": sl,
        "current_sl": sl,
        "tp1": tp1,
        "tp2": float(t2_d),
        "tp3": tp3_val,
        "atr": max(0.0, atr),
        "rr_tp1": float(rr1),
        "rr_tp2": float(rr2),
        "strategy_variant": strategy_variant,
        "strategy_version": str(payload.get("strategy_version") or "").strip() or None,
        "session_status": str(payload.get("session_status") or "").strip().upper() or None,
        "regime_at_entry": regime_at_entry,
        "quality_score": quality_score,
        "risk_pct": float(payload["risk_pct"]) if payload.get("risk_pct") is not None else None,
        "suggested_qty": float(payload["suggested_qty"]) if payload.get("suggested_qty") is not None else None,
        "risk_inr": float(payload["risk_inr"]) if payload.get("risk_inr") is not None else None,
        "capital_source": str(payload.get("capital_source") or "").strip().upper() or None,
        "engine_settle_enabled": engine_settle_enabled,
        "paper_trade_id": None,
        "engine_sync_status": "PENDING_ENTRY" if engine_settle_enabled else "DISABLED",
        "engine_capital_snapshot_inr": (
            float(payload["engine_capital_snapshot_inr"])
            if payload.get("engine_capital_snapshot_inr") not in (None, "")
            else None
        ),
        "engine_qty": None,
        "engine_margin_mode": None,
        "spread_bps": cost_assess.get("spread_bps_rt"),
        "slippage_bps": cost_assess.get("slippage_bps_rt"),
        "realistic_fills_enabled": bool(
            payload.get("realistic_fills")
            if payload.get("realistic_fills") is not None
            else (
                strategy_variant == "SESSION_RADAR"
                and str(getattr(__import__("config.settings", fromlist=["settings"]), "SESSION_RADAR_REALISTIC_FILLS", False)).lower() == "true"
            )
        ),
        "net_rr_at_entry": net_rr_at_entry if net_rr_at_entry is not None else cost_assess["expected_net_rr"],
        "cost_assessment": cost_assess,
        "cost_warnings": list(cost_assess["cost_warnings"]),
        "entry_gate": {
            "allowed": gate["allowed"],
            "code": gate["code"],
            "risk_pct_cap": gate["risk_pct_cap"],
            "news_action": gate["news_action"],
            "rules_snapshot": gate["rules_snapshot"],
        },
        "auto_log_feedback": auto_log_feedback,
        "feedback_logged_id": None,
        "feedback_status": "PENDING_CLOSE",
        "scaled_out_pct": scaled_out_pct,
        "remaining_pct": 100,
        "realized_tp1_pts": None,
        "unrealized_tp1_pts": None,
        "sl_mode": sl_mode,
        "sl_basis": sl_basis,
        "cost_be_offset": cost_be_offset,
        "cost_be_source": cost_be_source,
        "leverage": liq_info["leverage"],
        "margin_mode": liq_info["margin_mode"],
        "mmr": liq_info["mmr"],
        "est_liq_price": liq_info["est_liq_price"],
        "max_safe_leverage": liq_info["max_safe_leverage"],
        "liq_status": liq_info["liq_status"],
        "fee_pct_on_margin": liq_info["fee_pct_on_margin"],
        "expires_at": expires_at_val,
        "breakeven_active": False,
        "status": "PENDING",
        "points_booked": None,
        "created_at": now,
        "updated_at": now,
        "events": [
            {
                "type": "REGISTERED",
                "price": entry,
                "message": f"{symbol} {direction} paper setup tracked · Entry {_fmt_px(entry)} / TP1 {_fmt_px(tp1)} / TP2 {_fmt_px(float(t2_d))} / SL {_fmt_px(sl)}",
                "timestamp": now,
            }
        ],
        "paper_only": True,
    }
    if payload.get("trigger_immediately"):
        alert["status"] = "ACTIVE"
        alert["events"].append({
            "type": "ENTRY_TRIGGERED",
            "price": entry,
            "message": f"{symbol} {direction} Entry active @ {_fmt_px(entry)} (paper)",
            "timestamp": now,
        })

    with _LOCK:
        alerts = _load_alerts()
        open_statuses = {"PENDING", "ACTIVE", "TP1_HIT"}
        new_lev = round(float(liq_info["leverage"]), 2)
        cross_tf_dups: List[str] = []
        for existing in alerts:
            if str(existing.get("status") or "") not in open_statuses:
                continue
            if str(existing.get("symbol") or "").strip().upper() != symbol:
                continue
            if str(existing.get("direction") or "").strip().upper() != direction:
                continue
            ex_lev = round(float(existing.get("leverage") or 1.0), 2)
            if ex_lev != new_lev:
                continue
            try:
                ex_entry = float(existing.get("entry") or 0.0)
                ex_sl = float(existing.get("original_sl") or existing.get("current_sl") or 0.0)
            except (TypeError, ValueError):
                continue
            if ex_entry <= 0 or ex_sl <= 0:
                continue
            entry_diff_pct = abs(entry - ex_entry) / max(entry, ex_entry)
            sl_diff_pct = abs(sl - ex_sl) / max(sl, ex_sl)
            if entry_diff_pct <= 0.001 and sl_diff_pct <= 0.001:
                ex_tf = str(existing.get("timeframe") or "").strip().lower()
                if ex_tf == timeframe:
                    raise ValueError(
                        f"DUPLICATE_OPEN_ALERT: {symbol} {direction} ({timeframe}) already open "
                        f"@ {_fmt_px(ex_entry)} / SL {_fmt_px(ex_sl)} (id {existing.get('id')}, status {existing.get('status')})."
                    )
                cross_tf_dups.append(f"{existing.get('id')} ({ex_tf.upper()})")
        if cross_tf_dups:
            warn_msg = (
                f"CROSS_TF_DUPLICATE_WARN: matching open {symbol} {direction} setup already exists on "
                f"{', '.join(cross_tf_dups)} (correlated exposure)."
            )
            alert.setdefault("cost_warnings", []).append(warn_msg)
            alert["cross_tf_duplicate_warning"] = warn_msg
        if strategy_variant == "SESSION_RADAR":
            from config import settings as _cfg

            dir_cap = max(1, int(getattr(_cfg, "SESSION_RADAR_MAX_OPEN_PER_MARKET_DIR", 2)))
            radar_dir_open = sum(
                1 for ex in alerts
                if str(ex.get("status") or "") in open_statuses
                and str(ex.get("strategy_variant") or "").strip().upper() == "SESSION_RADAR"
                and str(ex.get("market") or "").strip().upper() == market
                and str(ex.get("direction") or "").strip().upper() == direction
            )
            if radar_dir_open >= dir_cap:
                raise ValueError(
                    f"MAX_RADAR_MARKET_DIR_OPEN: {radar_dir_open} open SESSION_RADAR {market} {direction} alerts (max {dir_cap})."
                )
        alerts.insert(0, alert)
        _save_alerts(alerts)
    if payload.get("trigger_immediately") and alert.get("engine_settle_enabled"):
        _sync_alert_open_to_engine(alert, entry_price=entry, entry_time=now)
        with _LOCK:
            alerts = _load_alerts()
            for i, a in enumerate(alerts):
                if a.get("id") == alert_id:
                    alerts[i] = alert
                    break
            _save_alerts(alerts)
    return alert


_TF_MINUTES_MAP: Dict[str, int] = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240, "1d": 1440,
}


def compute_pending_expiry_iso(
    created_at_iso: Optional[str],
    timeframe: str,
    bars: Optional[int] = None,
) -> str:
    """Return UTC ISO timestamp equal to `created_at + bars * timeframe_minutes`."""
    from config import settings as _cfg

    tf_min = _TF_MINUTES_MAP.get(str(timeframe or "1h").strip().lower(), 60)
    n_bars = max(1, int(bars if bars is not None else getattr(_cfg, "SESSION_RADAR_PENDING_EXPIRY_BARS", 6)))
    base_dt = parse_iso_ts(created_at_iso) or datetime.now(timezone.utc)
    return (base_dt + timedelta(minutes=tf_min * n_bars)).isoformat()


def count_today_radar_consecutive_losses(now_utc: Optional[datetime] = None) -> int:
    """Count consecutive losses among SESSION_RADAR alerts closed today (IST, resets 00:00 IST).

    EXPIRED / CANCELLED / still-open alerts do not affect the streak.
    """
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    today_ist = ref_utc.astimezone(_IST).date()
    closed_statuses = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT"}

    with _LOCK:
        alerts = _load_alerts()

    closed_today: List[Tuple[datetime, str, Optional[float]]] = []
    for a in alerts:
        if str(a.get("strategy_variant") or "").strip().upper() != "SESSION_RADAR":
            continue
        st = str(a.get("status") or "").strip().upper()
        if st not in closed_statuses:
            continue
        evs = a.get("events") or []
        close_raw = (evs[-1].get("timestamp") if evs and isinstance(evs[-1], dict) else None) or a.get("updated_at")
        close_dt = parse_iso_ts(close_raw)
        if close_dt is None:
            continue
        if close_dt.astimezone(_IST).date() != today_ist:
            continue
        pts_raw = a.get("points_booked")
        pts_val = float(pts_raw) if pts_raw is not None else None
        closed_today.append((close_dt, st, pts_val))

    closed_today.sort(key=lambda row: row[0])
    streak = 0
    for _dt, st, pts in closed_today:
        if pts is not None:
            if pts < -1e-6:
                streak += 1
            elif pts > 1e-6:
                streak = 0
        elif st in ("SL_HIT", "LIQUIDATED"):
            streak += 1
    return streak


def read_lifecycle_risk_snapshot(
    now_utc: Optional[datetime] = None,
    exclude_alert_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read `paper_signal_lifecycle:v1` risk state without swallowing DB errors.

    Raises on unreadable persistence so callers (entry_gate) fail closed with NO_TRADE.
    Alerts linked to a `PaperTrade` (`paper_trade_id` set) and `exclude_alert_id` are skipped
    so PaperTradingEngine never double-counts or self-blocks an alert promoting into an open trade.
    """
    raw = get_runtime_state(STATE_KEY)
    if raw is None:
        alerts: List[Dict[str, Any]] = []
    elif isinstance(raw, dict) and isinstance(raw.get("alerts"), list):
        alerts = [dict(a) for a in raw["alerts"] if isinstance(a, dict)]
    elif isinstance(raw, list):
        alerts = [dict(a) for a in raw if isinstance(a, dict)]
    else:
        raise RuntimeError(f"Invalid {STATE_KEY} payload type: {type(raw).__name__}")

    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    today_ist = ref_utc.astimezone(_IST).date()
    open_statuses = {"PENDING", "ACTIVE", "TP1_HIT"}
    closed_statuses = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT"}
    excl_id = str(exclude_alert_id or "").strip()

    open_count = 0
    open_alerts_detail: List[Dict[str, Any]] = []
    closed_today: List[Tuple[datetime, str, Optional[float], Optional[float], Optional[float]]] = []
    for a in alerts:
        if a.get("paper_trade_id") is not None:
            continue
        if excl_id and str(a.get("id") or "").strip() == excl_id:
            continue
        st = str(a.get("status") or "").strip().upper()
        if st in open_statuses:
            open_count += 1
            open_alerts_detail.append({
                "symbol": str(a.get("symbol") or "").strip().upper(),
                "market": str(a.get("market") or "").strip().upper(),
                "direction": str(a.get("direction") or "LONG").strip().upper(),
                "risk_pct": float(a["risk_pct"]) if a.get("risk_pct") not in (None, "") else None,
            })
            continue
        if st not in closed_statuses:
            continue
        evs = a.get("events") or []
        close_raw = (evs[-1].get("timestamp") if evs and isinstance(evs[-1], dict) else None) or a.get("updated_at")
        close_dt = parse_iso_ts(close_raw)
        if close_dt is None or close_dt.astimezone(_IST).date() != today_ist:
            continue
        pts_val = float(a["points_booked"]) if a.get("points_booked") is not None else None
        risk_inr_val = float(a["risk_inr"]) if a.get("risk_inr") not in (None, "") else None
        risk_pts = None
        try:
            en = float(a.get("entry") or 0.0)
            sl = float(a.get("original_sl") or a.get("current_sl") or 0.0)
            if en > 0 and abs(en - sl) > 1e-12:
                risk_pts = abs(en - sl)
        except (TypeError, ValueError):
            risk_pts = None
        closed_today.append((close_dt, st, pts_val, risk_inr_val, risk_pts))

    closed_today.sort(key=lambda row: row[0])
    consec_losses = 0
    daily_loss_inr = 0.0
    for _dt, st, pts, risk_inr_val, risk_pts in closed_today:
        is_loss = (pts is not None and pts < -1e-6) or (pts is None and st in ("SL_HIT", "LIQUIDATED"))
        if is_loss:
            consec_losses += 1
            if risk_inr_val is not None and risk_inr_val > 0:
                if pts is not None and risk_pts is not None and risk_pts > 0:
                    daily_loss_inr += abs(pts / risk_pts) * risk_inr_val
                else:
                    daily_loss_inr += risk_inr_val
        elif pts is not None and pts > 1e-6:
            consec_losses = 0

    return {
        "open_alerts_count": open_count,
        "open_alerts_detail": open_alerts_detail,
        "consecutive_losses_today": consec_losses,
        "daily_loss_inr_est": round(daily_loss_inr, 2),
        "total_alerts": len(alerts),
    }


def evaluate_alert_candle(
    alert: Dict[str, Any],
    *,
    high: float,
    low: float,
    close: float,
    atr: Optional[float] = None,
    ema20: Optional[float] = None,
    swing_stop: Optional[float] = None,
    current_price: Optional[float] = None,
    bar_open: Optional[float] = None,
    expires_at: Optional[str] = None,
    ts_iso: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Advance one alert against a candle with conservative SL-first ordering.
    Supports optional partial scale-out (`scaled_out_pct` > 0) at TP1 followed
    by true breakeven + runner trailing (`ATR` | `STRUCTURE` | `EMA20`),
    plus explicit `SL_HIT` / `TP1_HIT` / `EXPIRED` transitions.
    Returns `(updated_alert, newly_added_events)`.
    """
    st = str(alert.get("status") or "PENDING")
    if st in ("TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED"):
        return alert, []

    ts = ts_iso or _now_iso()
    d = str(alert.get("direction") or "LONG").upper()
    entry = float(alert["entry"])
    cur_sl = float(alert["current_sl"])
    tp1 = float(alert["tp1"])
    tp2 = float(alert["tp2"])
    eff_high = max(float(high), float(current_price)) if (current_price is not None and current_price > 0) else float(high)
    eff_low = min(float(low), float(current_price)) if (current_price is not None and current_price > 0) else float(low)
    exp_dt = parse_iso_ts(expires_at if expires_at is not None else alert.get("expires_at"))
    now_dt = parse_iso_ts(ts) or datetime.now(timezone.utc)
    is_expired = (exp_dt is not None and now_dt >= exp_dt)
    scale_pct = max(0, min(90, int(alert.get("scaled_out_pct") or 0)))
    be_offset = max(0.0, float(alert.get("cost_be_offset") or 0.0))
    sl_mode = str(alert.get("sl_mode") or "ATR").upper()
    use_atr = float(atr if (atr is not None and atr > 0) else (alert.get("atr") or 0.0))
    sym = str(alert.get("symbol") or "")
    new_events: List[Dict[str, Any]] = []

    def _emit(ev_type: str, px: float, msg: str, *, extra: Optional[Dict[str, Any]] = None) -> None:
        # Idempotency guard: skip exact duplicate (type, price, timestamp) events
        for existing in (alert.get("events") or []):
            if existing.get("type") == ev_type and existing.get("timestamp") == ts and float(existing.get("price") or 0) == float(px):
                return
        ev = {"type": ev_type, "price": px, "message": msg, "timestamp": ts}
        if extra:
            ev.update(extra)
        alert.setdefault("events", []).append(ev)
        new_events.append(ev)

    def _pts(exit_px: float) -> float:
        delta = (to_decimal(exit_px) - to_decimal(entry)) if d == "LONG" else (to_decimal(entry) - to_decimal(exit_px))
        return float(delta.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))

    def _blended_pts(runner_exit_px: float) -> float:
        if scale_pct <= 0 or alert.get("realized_tp1_pts") is None:
            return _pts(runner_exit_px)
        w1 = to_decimal(scale_pct) / Decimal("100")
        w2 = Decimal("1") - w1
        total = w1 * to_decimal(alert["realized_tp1_pts"]) + w2 * to_decimal(_pts(runner_exit_px))
        return float(total.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))

    def _gap_sl_fill(sl_px: float) -> float:
        if bar_open is None:
            return sl_px
        try:
            op = float(bar_open)
        except (TypeError, ValueError):
            return sl_px
        if not math.isfinite(op) or op <= 0:
            return sl_px
        if d == "LONG":
            return op if op < sl_px else sl_px
        return op if op > sl_px else sl_px

    entered_this_bar = False
    if st == "PENDING":
        if eff_low <= entry <= eff_high:
            alert["status"] = "ACTIVE"
            st = "ACTIVE"
            entered_this_bar = True
            _emit("ENTRY_TRIGGERED", entry, f"{sym} {d} Entry triggered @ {_fmt_px(entry)} (paper)")
        elif is_expired:
            alert["status"] = "EXPIRED"
            alert["remaining_pct"] = 0
            _emit("EXPIRED", float(close), f"{sym} {d} setup expired before entry (paper)")
            st = "EXPIRED"

    if st in ("ACTIVE", "TP1_HIT"):
        # Track running MAE / MFE in R-units for honest failure-mode diagnosis
        orig_sl = float(alert.get("original_sl") or cur_sl)
        risk_u = abs(entry - orig_sl)
        if risk_u > 0:
            fav_px = eff_high if d == "LONG" else eff_low
            adv_px = eff_low if d == "LONG" else eff_high
            bar_mfe_r = ((fav_px - entry) if d == "LONG" else (entry - fav_px)) / risk_u
            bar_mae_r = ((adv_px - entry) if d == "LONG" else (entry - adv_px)) / risk_u
            prev_mfe = alert.get("mfe_r")
            prev_mae = alert.get("mae_r")
            alert["mfe_r"] = round(max(float(prev_mfe) if prev_mfe is not None else bar_mfe_r, bar_mfe_r), 3)
            alert["mae_r"] = round(min(float(prev_mae) if prev_mae is not None else bar_mae_r, bar_mae_r), 3)

    if st == "ACTIVE":
        est_liq = float(alert["est_liq_price"]) if alert.get("est_liq_price") not in (None, "", 0, 0.0) else None
        liq_hit = est_liq is not None and ((eff_low <= est_liq) if d == "LONG" else (eff_high >= est_liq))
        sl_hit = (eff_low <= cur_sl) if d == "LONG" else (eff_high >= cur_sl)
        tp2_hit = (eff_high >= tp2) if d == "LONG" else (eff_low <= tp2)
        tp1_hit = (eff_high >= tp1) if d == "LONG" else (eff_low <= tp1)

        # Conservative LIQ-first, then SL-first resolution on same-candle overlap
        if liq_hit:
            alert["status"] = "LIQUIDATED"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(est_liq)
            if entered_this_bar:
                alert["entry_bar_same_bar_exit"] = True
            _emit("LIQUIDATED", est_liq, f"{sym} LIQUIDATED @ approx {_fmt_px(est_liq)} ({alert.get('leverage', 1):g}x ISO, {alert['points_booked']:+} pts, paper)")
        elif sl_hit:
            sl_fill = cur_sl if entered_this_bar else _gap_sl_fill(cur_sl)
            alert["status"] = "SL_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(sl_fill)
            if entered_this_bar:
                alert["entry_bar_same_bar_exit"] = True
            gap_note = " [gap]" if sl_fill != cur_sl else ""
            _emit("SL_HIT", sl_fill, f"{sym} SL hit @ {_fmt_px(sl_fill)}{gap_note} ({alert['points_booked']:+} pts, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(tp2)
            if entered_this_bar:
                alert["entry_bar_same_bar_exit"] = True
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif tp1_hit:
            alert["status"] = "TP1_HIT"
            if entered_this_bar:
                alert["entry_bar_same_bar_exit"] = True
            # Move SL to true breakeven (+ optional cost offset), never loosens
            target_be = (entry + be_offset) if d == "LONG" else max(0.000001, entry - be_offset)
            new_sl = max(cur_sl, target_be) if d == "LONG" else min(cur_sl, target_be)
            alert["current_sl"] = round(float(new_sl), 8)
            alert["breakeven_active"] = True
            tp1_pts = _pts(tp1)
            if scale_pct > 0:
                alert["realized_tp1_pts"] = tp1_pts
                alert["unrealized_tp1_pts"] = 0.0
                alert["remaining_pct"] = 100 - scale_pct
                booked = float((to_decimal(tp1_pts) * to_decimal(scale_pct) / Decimal("100")).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))
                alert["points_booked"] = booked
                _emit(
                    "TP1_HIT",
                    tp1,
                    f"{sym} TP1 hit @ {_fmt_px(tp1)}! Scaled {scale_pct}% (+{_fmt_px(booked)} pts), SL → BE {_fmt_px(alert['current_sl'])}.",
                    extra={"sl_price": alert["current_sl"]},
                )
            else:
                # Preserve legacy `points_booked` field while marking unrealized so realized totals never double-count
                alert["unrealized_tp1_pts"] = tp1_pts
                alert["points_booked"] = tp1_pts
                _emit(
                    "TP1_HIT",
                    tp1,
                    f"{sym} TP1 hit @ {_fmt_px(tp1)}! 0% scaled (runner open), SL → BE {_fmt_px(alert['current_sl'])}.",
                    extra={"sl_price": alert["current_sl"]},
                )

    elif st == "TP1_HIT":
        sl_hit = (eff_low <= cur_sl) if d == "LONG" else (eff_high >= cur_sl)
        tp2_hit = (eff_high >= tp2) if d == "LONG" else (eff_low <= tp2)
        if sl_hit:
            sl_fill = _gap_sl_fill(cur_sl)
            alert["status"] = "BE_TRAIL_EXIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _blended_pts(sl_fill)
            gap_note = " [gap]" if sl_fill != cur_sl else ""
            _emit("BE_TRAIL_EXIT", sl_fill, f"{sym} trailing/BE SL hit @ {_fmt_px(sl_fill)}{gap_note} ({alert['points_booked']:+} pts locked, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _blended_pts(tp2)
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif use_atr > 0 or ema20 is not None or swing_stop is not None:
            tsm = TrailingStopManager.__new__(TrailingStopManager)
            tsm.trailing_atr_mult = 2.0
            tsm.breakeven_threshold = 1.0
            tsm.trail_only_after_be = False  # TP1_HIT runner already sits at BE/profit
            tsm._states = {}
            tsm._state_file = "__lifecycle_ephemeral__.json"
            tsm._state_key = "trailing_sl_state:__lifecycle_ephemeral__.json"
            tsm._save_state = lambda: None  # keep ephemeral in-memory only
            tsm.register(1, d, entry=entry, sl=cur_sl, atr=use_atr, trail_mode=sl_mode)
            trailed = tsm.update(1, d, current_high=high, current_low=low, atr=use_atr, target=tp2, ema20=ema20, swing_stop=swing_stop)
            if trailed is not None:
                tightened = max(cur_sl, trailed) if d == "LONG" else min(cur_sl, trailed)
                if (d == "LONG" and tightened > cur_sl) or (d == "SHORT" and tightened < cur_sl):
                    alert["current_sl"] = round(float(tightened), 8)
                    _emit("SL_TRAILED", alert["current_sl"], f"{sym} SL ({sl_mode}) trailed to {_fmt_px(alert['current_sl'])} (paper)")

    if new_events:
        alert["updated_at"] = ts
    return alert, new_events


def _resolve_alert_cost_r(alert: Dict[str, Any]) -> Tuple[Optional[Decimal], str, Optional[float]]:
    """Return (cost_r_decimal, source, roundtrip_bps) using recorded offset or config/risk_profiles.json default."""
    entry_d = to_decimal(alert.get("entry") or 0)
    orig_sl_d = to_decimal(alert.get("original_sl") or alert.get("current_sl") or 0)
    risk_d = abs(entry_d - orig_sl_d)
    if entry_d <= 0 or risk_d <= 0:
        return None, "UNAVAILABLE", None

    be_off = float(alert.get("cost_be_offset") or 0.0)
    if be_off > 0:
        be_off_d = to_decimal(be_off)
        rt_bps = float((be_off_d * Decimal("10000") / entry_d).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
        return be_off_d / risk_d, "RECORDED_OFFSET", rt_bps

    try:
        from agents.execution.dynamic_sl_tp import MARKET_PROFILES, normalize_market

        raw_mkt = str(alert.get("market") or "CRYPTO").strip().upper()
        if raw_mkt in ("ORDERBLOCK", "INDEX_MOVERS"):
            norm_mkt = "NSE_EQUITY"
        else:
            norm_mkt = normalize_market(raw_mkt)
        prof = MARKET_PROFILES.get(norm_mkt)
        bps_f = float(prof.roundtrip_cost_bps or 0.0) if prof else 0.0
        if bps_f > 0:
            cost_pts_d = entry_d * to_decimal(bps_f) / Decimal("10000")
            return cost_pts_d / risk_d, "MARKET_DEFAULT", round(bps_f, 1)
    except Exception as exc:
        logger.debug("[SignalLifecycle] default cost profile lookup failed: %s", exc)
    return None, "UNAVAILABLE", None


def _compute_drawdown_and_streaks(series: List[float]) -> Dict[str, Any]:
    """Compute max drawdown in R and max consecutive wins/losses over chronologically ordered trades."""
    if not series:
        return {"max_dd_r": 0.0, "max_consec_wins": 0, "max_consec_losses": 0}
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    cw = 0
    cl = 0
    max_w = 0
    max_l = 0
    for val in series:
        cum += val
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
        if val > 0:
            cw += 1
            cl = 0
            if cw > max_w:
                max_w = cw
        elif val < 0:
            cl += 1
            cw = 0
            if cl > max_l:
                max_l = cl
        else:
            cw = 0
            cl = 0
    return {
        "max_dd_r": round(max_dd, 2),
        "max_consec_wins": max_w,
        "max_consec_losses": max_l,
    }


def _resolve_alert_full_cost_breakdown(alert: Dict[str, Any]) -> Dict[str, Any]:
    """Return full RT cost breakdown (fee + spread + slippage) matching contract_specs.py."""
    entry_d = to_decimal(alert.get("entry") or 0)
    orig_sl_d = to_decimal(alert.get("original_sl") or alert.get("current_sl") or 0)
    risk_d = abs(entry_d - orig_sl_d)
    if entry_d <= 0 or risk_d <= 0:
        return {
            "fee_bps": None, "spread_bps": None, "slippage_bps": None, "full_bps": None,
            "full_cost_r": None, "source": "UNAVAILABLE",
        }
    fee_cost_r_d, fee_src, fee_bps = _resolve_alert_cost_r(alert)
    if fee_cost_r_d is None:
        return {
            "fee_bps": None, "spread_bps": None, "slippage_bps": None, "full_bps": None,
            "full_cost_r": None, "source": "UNAVAILABLE",
        }
    try:
        sym = str(alert.get("symbol") or "").upper()
        bucket = normalize_market_bucket(alert.get("market"), symbol=sym)
        bd = compute_roundtrip_cost_breakdown(sym, market_hint=_spec_hint_for_market(bucket))
        sp_bps = float(bd.get("spread_bps_rt") or 0.0)
        sl_bps = float(bd.get("slippage_bps_rt") or 0.0)
        sp_sl_d = entry_d * to_decimal(sp_bps + sl_bps) / Decimal("10000")
        full_cost_r_d = fee_cost_r_d + (sp_sl_d / risk_d)
        return {
            "fee_bps": fee_bps,
            "spread_bps": round(sp_bps, 2),
            "slippage_bps": round(sl_bps, 2),
            "full_bps": round(float(fee_bps or 0.0) + sp_bps + sl_bps, 2),
            "full_cost_r": full_cost_r_d,
            "source": f"{fee_src}+EST_SPREAD_SLIP",
        }
    except Exception:
        return {
            "fee_bps": fee_bps, "spread_bps": 0.0, "slippage_bps": 0.0, "full_bps": fee_bps,
            "full_cost_r": fee_cost_r_d, "source": fee_src,
        }


def _new_group_bucket() -> Dict[str, Any]:
    return {
        "trades": 0, "gross_wins": 0, "net_wins": 0, "losses": 0, "net_losses": 0,
        "sum_r": 0.0, "sum_net_r": 0.0, "sum_cost_r": 0.0,
        "gross_win_r": Decimal("0"), "gross_loss_r": Decimal("0"),
        "net_win_r": Decimal("0"), "net_loss_r": Decimal("0"),
    }


def _finalize_group_buckets(raw: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key, b in raw.items():
        n_tr = b["trades"]
        out[key] = {
            "trades": n_tr,
            "wins": b["gross_wins"],
            "gross_wins": b["gross_wins"],
            "net_wins": b["net_wins"],
            "losses": b["losses"],
            "net_losses": b["net_losses"],
            "win_rate_pct": round((b["gross_wins"] / n_tr) * 100.0, 1) if n_tr else 0.0,
            "gross_win_rate_pct": round((b["gross_wins"] / n_tr) * 100.0, 1) if n_tr else 0.0,
            "net_win_rate_pct": round((b["net_wins"] / n_tr) * 100.0, 1) if n_tr else 0.0,
            "gross_r": round(b["sum_r"], 2),
            "net_r": round(b["sum_net_r"], 2),
            "cost_r": round(b["sum_cost_r"], 2),
            "avg_r": round(b["sum_r"] / n_tr, 3) if n_tr else 0.0,
            "avg_net_r": round(b["sum_net_r"] / n_tr, 3) if n_tr else 0.0,
            "profit_factor": _safe_pf(b["gross_win_r"], b["gross_loss_r"]),
            "net_profit_factor": _safe_pf(b["net_win_r"], b["net_loss_r"]),
            "sample_ok": n_tr >= 30,
            "sample_tier": _sample_tier(n_tr),
        }
    return out


def list_paper_alerts(limit: int = 25) -> Dict[str, Any]:
    with _LOCK:
        alerts = _load_alerts()
    closed_final = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"}
    active_cnt = sum(1 for a in alerts if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT"))
    open_risk_cnt = sum(1 for a in alerts if a.get("status") in ("ACTIVE", "TP1_HIT"))
    pending_cnt = sum(1 for a in alerts if a.get("status") == "PENDING")
    tp1_cnt = sum(1 for a in alerts if a.get("status") == "TP1_HIT")
    tp2_cnt = sum(1 for a in alerts if a.get("status") == "TP2_HIT")
    sl_cnt = sum(1 for a in alerts if a.get("status") == "SL_HIT")
    liq_cnt = sum(1 for a in alerts if a.get("status") == "LIQUIDATED")
    be_cnt = sum(1 for a in alerts if a.get("status") == "BE_TRAIL_EXIT")
    manual_cnt = sum(1 for a in alerts if a.get("status") == "MANUAL_EXIT")
    cancel_cnt = sum(1 for a in alerts if a.get("status") == "CANCELLED")
    exp_cnt = sum(1 for a in alerts if a.get("status") == "EXPIRED")
    closed_cnt = tp2_cnt + sl_cnt + liq_cnt + be_cnt + manual_cnt + cancel_cnt + exp_cnt

    net_pts = Decimal("0")
    net_r = Decimal("0")
    net_r_after_cost = Decimal("0")
    full_net_r_after_cost = Decimal("0")
    total_cost_r_dec = Decimal("0")
    total_full_cost_r_dec = Decimal("0")
    net_cost_samples = 0
    full_cost_samples = 0
    high_cost_trades = 0
    full_high_cost_trades = 0
    cost_sources_seen: set[str] = set()
    r_samples = 0
    wins_all = 0
    losses_all = 0
    net_wins_all = 0
    net_losses_all = 0
    full_net_wins_all = 0
    be_wins_gross = 0
    be_losses_net = 0
    gross_win_r_all = Decimal("0")
    gross_loss_r_all = Decimal("0")
    net_win_r_all = Decimal("0")
    net_loss_r_all = Decimal("0")
    full_net_win_r_all = Decimal("0")
    full_net_loss_r_all = Decimal("0")
    total_fee_drag_r = 0.0
    fee_drag_samples = 0

    by_strategy: Dict[str, Dict[str, Any]] = {}
    manual_bucket: Dict[str, Any] = _new_group_bucket()
    by_symbol: Dict[str, Dict[str, Any]] = {}
    by_timeframe: Dict[str, Dict[str, Any]] = {}
    chrono_rows: List[Tuple[str, float, Optional[float]]] = []
    unreliable_legacy_non_crypto_cnt = 0
    enriched: List[Dict[str, Any]] = []

    for raw_a in alerts:
        a = dict(raw_a)
        entry_f = float(a.get("entry") or 0)
        orig_sl_f = float(a.get("original_sl") or a.get("current_sl") or 0)
        tp1_f = float(a.get("tp1") or 0)
        risk_a = abs(entry_f - orig_sl_f)
        rew_a = abs(tp1_f - entry_f) if (entry_f > 0 and tp1_f > 0) else 0.0
        be_off_a = float(a.get("cost_be_offset") or 0.0)
        if risk_a > 0 and be_off_a > 0:
            total_fee_drag_r += be_off_a / risk_a
            fee_drag_samples += 1

        cost_r_d, cost_src, rt_bps = _resolve_alert_cost_r(a)
        full_bd = _resolve_alert_full_cost_breakdown(a)
        full_cost_r_d: Optional[Decimal] = full_bd["full_cost_r"]

        a["cost_r"] = round(float(cost_r_d), 3) if cost_r_d is not None else None
        a["cost_source"] = cost_src
        a["cost_bps_used"] = rt_bps
        a["fee_bps_used"] = full_bd["fee_bps"]
        a["spread_bps_used"] = full_bd["spread_bps"]
        a["slippage_bps_used"] = full_bd["slippage_bps"]
        a["full_cost_bps_used"] = full_bd["full_bps"]
        a["full_cost_r"] = round(float(full_cost_r_d), 3) if full_cost_r_d is not None else None
        a["full_cost_model_source"] = full_bd["source"]
        a["high_cost_flag"] = bool(cost_r_d is not None and cost_r_d > Decimal("0.2"))
        a["full_high_cost_flag"] = bool(full_cost_r_d is not None and full_cost_r_d > Decimal("0.2"))
        if rew_a > 0 and entry_f > 0 and full_bd["full_bps"] is not None:
            full_pts_est = entry_f * (float(full_bd["full_bps"]) / 10000.0)
            a["cost_to_reward_pct"] = round((full_pts_est / rew_a) * 100.0, 1)
        else:
            a["cost_to_reward_pct"] = None

        # Extract BE, trailing SL, exit metadata from event log for transparent UI rendering
        evs = list(a.get("events") or [])
        a["be_history"] = [
            {
                "price": _extract_be_sl_price(e),
                "tp_price": e.get("price") if str(e.get("type") or "") == "TP1_HIT" else None,
                "timestamp": e.get("timestamp"),
                "type": e.get("type"),
            }
            for e in evs if str(e.get("type") or "") in ("TP1_HIT", "SL_MOVED_BE")
        ]
        a["trail_history"] = [
            {"price": e.get("price"), "timestamp": e.get("timestamp"), "message": e.get("message")}
            for e in evs if str(e.get("type") or "") == "SL_TRAILED"
        ]
        last_ev = evs[-1] if evs else None
        st_row = str(a.get("status") or "")
        bucket_row = normalize_market_bucket(a.get("market"), symbol=a.get("symbol", ""))
        is_legacy_non_crypto = (
            st_row in closed_final
            and bucket_row != "CRYPTO"
            and a.get("replay_mode") != "TIMESTAMPED_BARS_V2"
        )
        if is_legacy_non_crypto:
            a["result_reliable"] = False
            a["reliability_flag"] = "LEGACY_SINGLE_BAR_NO_TIMESTAMP_REPLAY"
            a["reliability_note"] = "Closed before timestamped missed-bar replay (Fix 1); do not use in tuning."
            unreliable_legacy_non_crypto_cnt += 1
        else:
            a["result_reliable"] = True
            a["reliability_flag"] = None
            a["reliability_note"] = None
        if st_row in closed_final and last_ev:
            a["exit_reason"] = str(last_ev.get("type") or st_row)
            a["exit_price"] = last_ev.get("price")
        else:
            a["exit_reason"] = None
            a["exit_price"] = None

        scale_pct_row = max(0, min(90, int(a.get("scaled_out_pct") or 0)))
        # Realized pts: finalized trades OR TP1_HIT with actual partial scale-out (>0%)
        realized_pts_row: Optional[float] = None
        if st_row in closed_final and a.get("points_booked") is not None:
            realized_pts_row = float(a["points_booked"])
        elif st_row == "TP1_HIT":
            if scale_pct_row > 0 and a.get("points_booked") is not None:
                realized_pts_row = float(a["points_booked"])
            else:
                realized_pts_row = 0.0
        a["realized_pts_booked"] = realized_pts_row
        if realized_pts_row is not None:
            net_pts += to_decimal(realized_pts_row)

        r_mult_val: Optional[float] = None
        net_r_row: Optional[float] = None
        net_r_full_row: Optional[float] = None
        if a.get("points_booked") is not None and st_row in ({"TP1_HIT"} | closed_final) and risk_a > 0:
            r_exact = to_decimal(a["points_booked"]) / to_decimal(risk_a)
            r_dec = r_exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            r_mult_val = float(r_dec)
            if cost_r_d is not None:
                net_r_row = float((r_exact - cost_r_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            if full_cost_r_d is not None:
                net_r_full_row = float((r_exact - full_cost_r_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        a["r_multiple"] = r_mult_val
        a["gross_r"] = r_mult_val
        a["net_r_after_cost"] = net_r_row
        a["net_r_full_cost"] = net_r_full_row
        enriched.append(a)

        if st_row in closed_final and a.get("points_booked") is not None and risk_a > 0:
            r_d = to_decimal(a["points_booked"]) / to_decimal(risk_a)
            r_f = float(r_d)
            net_r += r_d
            r_samples += 1
            nr_d: Optional[Decimal] = None
            if cost_r_d is not None:
                nr_d = r_d - cost_r_d
                net_r_after_cost += nr_d
                total_cost_r_dec += cost_r_d
                net_cost_samples += 1
                cost_sources_seen.add(cost_src)
                if cost_r_d > Decimal("0.2"):
                    high_cost_trades += 1
                if nr_d > 0:
                    net_wins_all += 1
                    net_win_r_all += nr_d
                elif nr_d < 0:
                    net_losses_all += 1
                    net_loss_r_all += abs(nr_d)
            if full_cost_r_d is not None:
                fnr_d = r_d - full_cost_r_d
                full_net_r_after_cost += fnr_d
                total_full_cost_r_dec += full_cost_r_d
                full_cost_samples += 1
                if full_cost_r_d > Decimal("0.2"):
                    full_high_cost_trades += 1
                if fnr_d > 0:
                    full_net_wins_all += 1
                    full_net_win_r_all += fnr_d
                elif fnr_d < 0:
                    full_net_loss_r_all += abs(fnr_d)

            pts = float(a.get("points_booked") or 0)
            if pts > 0:
                wins_all += 1
                gross_win_r_all += r_d
                if st_row == "BE_TRAIL_EXIT":
                    be_wins_gross += 1
            elif pts < 0:
                losses_all += 1
                gross_loss_r_all += abs(r_d)
            if st_row == "BE_TRAIL_EXIT" and nr_d is not None and nr_d < 0:
                be_losses_net += 1

            close_ts = str((last_ev or {}).get("timestamp") or a.get("updated_at") or a.get("created_at") or "")
            chrono_rows.append((close_ts, r_f, float(nr_d) if nr_d is not None else None))

            strat_k = str(a.get("strategy_variant") or "MANUAL").upper()
            sym_k = str(a.get("symbol") or "UNKNOWN").upper()
            tf_k = str(a.get("timeframe") or "1h").lower()
            targets = [
                (manual_bucket if strat_k == "MANUAL" else by_strategy.setdefault(strat_k, _new_group_bucket())),
                by_symbol.setdefault(sym_k, _new_group_bucket()),
                by_timeframe.setdefault(tf_k, _new_group_bucket()),
            ]
            for b in targets:
                b["trades"] += 1
                b["sum_r"] += r_f
                if pts > 0:
                    b["gross_wins"] += 1
                    b["gross_win_r"] += r_d
                elif pts < 0:
                    b["losses"] += 1
                    b["gross_loss_r"] += abs(r_d)
                if nr_d is not None:
                    b["sum_net_r"] += float(nr_d)
                    b["sum_cost_r"] += float(cost_r_d)
                    if nr_d > 0:
                        b["net_wins"] += 1
                        b["net_win_r"] += nr_d
                    elif nr_d < 0:
                        b["net_losses"] += 1
                        b["net_loss_r"] += abs(nr_d)

    chrono_rows.sort(key=lambda x: x[0])
    gross_dd_stk = _compute_drawdown_and_streaks([r[1] for r in chrono_rows])
    net_dd_stk = _compute_drawdown_and_streaks([r[2] for r in chrono_rows if r[2] is not None])

    sliced = enriched[: max(1, min(50, int(limit or 25)))]
    scorecard = _finalize_group_buckets(by_strategy)
    manual_stats = _finalize_group_buckets({"MANUAL": manual_bucket}).get("MANUAL") if manual_bucket["trades"] else None
    sym_board = _finalize_group_buckets(by_symbol)
    tf_board = _finalize_group_buckets(by_timeframe)

    pf_all = _safe_pf(gross_win_r_all, gross_loss_r_all)
    net_pf_all = _safe_pf(net_win_r_all, net_loss_r_all)
    full_net_pf_all = _safe_pf(full_net_win_r_all, full_net_loss_r_all)
    gross_r_out = float(net_r.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if r_samples else None
    avg_gross_r_out = float((net_r / to_decimal(r_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if r_samples else None
    avg_net_r_out = float((net_r_after_cost / to_decimal(net_cost_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None
    avg_full_net_r_out = float((full_net_r_after_cost / to_decimal(full_cost_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if full_cost_samples else None
    gross_wr = round((wins_all / r_samples) * 100.0, 1) if r_samples else None
    net_wr = round((net_wins_all / net_cost_samples) * 100.0, 1) if net_cost_samples else None
    full_net_wr = round((full_net_wins_all / full_cost_samples) * 100.0, 1) if full_cost_samples else None
    cost_model_label = (
        "RECORDED_OFFSET" if cost_sources_seen == {"RECORDED_OFFSET"}
        else ("MARKET_DEFAULT" if cost_sources_seen == {"MARKET_DEFAULT"} else ("MIXED" if cost_sources_seen else "UNAVAILABLE"))
    )
    tier = _sample_tier(r_samples)
    return {
        "status": "ok",
        "total": len(alerts),
        "active_count": active_cnt,
        "stats": {
            "active": active_cnt,
            "open_risk_count": open_risk_cnt,
            "pending": pending_cnt,
            "tp1_open": tp1_cnt,
            "tp2_hit": tp2_cnt,
            "sl_hit": sl_cnt,
            "liquidated": liq_cnt,
            "be_exit": be_cnt,
            "be_wins_gross": be_wins_gross,
            "be_losses_net": be_losses_net,
            "manual_exit": manual_cnt,
            "cancelled": cancel_cnt,
            "expired": exp_cnt,
            "unreliable_legacy_non_crypto_count": unreliable_legacy_non_crypto_cnt,
            "closed": closed_cnt,
            "closed_r_trades": r_samples,
            "sample_tier": tier,
            "sample_ok": r_samples >= 30,
            "net_r_booked": gross_r_out,
            "gross_r_booked": gross_r_out,
            "total_cost_r": float(total_cost_r_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "avg_cost_r": float((total_cost_r_dec / to_decimal(net_cost_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "net_r_after_cost_booked": float(net_r_after_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "avg_net_r_after_cost": avg_net_r_out,
            "full_total_cost_r": float(total_full_cost_r_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if full_cost_samples else None,
            "full_net_r_after_cost_booked": float(full_net_r_after_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if full_cost_samples else None,
            "avg_full_net_r": avg_full_net_r_out,
            "high_cost_trades": high_cost_trades,
            "full_high_cost_trades": full_high_cost_trades,
            "cost_model_source": cost_model_label,
            "avg_r": avg_gross_r_out,
            "expectancy_r_gross": avg_gross_r_out,
            "expectancy_r_net": avg_net_r_out,
            "expectancy_r_full_net": avg_full_net_r_out,
            "win_rate_pct": gross_wr,
            "gross_win_rate_pct": gross_wr,
            "net_win_rate_pct": net_wr,
            "full_net_win_rate_pct": full_net_wr,
            "profit_factor": pf_all,
            "net_profit_factor": net_pf_all,
            "full_net_profit_factor": full_net_pf_all,
            "max_drawdown_r_gross": gross_dd_stk["max_dd_r"],
            "max_drawdown_r_net": net_dd_stk["max_dd_r"],
            "max_consecutive_wins": gross_dd_stk["max_consec_wins"],
            "max_consecutive_losses": gross_dd_stk["max_consec_losses"],
            "max_consecutive_net_wins": net_dd_stk["max_consec_wins"],
            "max_consecutive_net_losses": net_dd_stk["max_consec_losses"],
            "net_points_booked": float(net_pts.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            "avg_fee_drag_r": round(total_fee_drag_r / fee_drag_samples, 3) if fee_drag_samples else None,
            "by_strategy": scorecard,
            "manual_stats": manual_stats,
            "by_symbol": sym_board,
            "by_timeframe": tf_board,
        },
        "alerts": sliced,
        "paper_only": True,
    }


def delete_paper_alert(alert_id: str) -> bool:
    """Delete a single tracked paper alert by id."""
    with _LOCK:
        alerts = _load_alerts()
        remaining = [a for a in alerts if a.get("id") != alert_id]
        if len(remaining) == len(alerts):
            return False
        _save_alerts(remaining)
    return True


def clear_closed_paper_alerts() -> int:
    """Remove finalized alerts while keeping active ones."""
    closed = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED"}
    with _LOCK:
        alerts = _load_alerts()
        kept = [a for a in alerts if a.get("status") not in closed]
        removed = len(alerts) - len(kept)
        if removed:
            _save_alerts(kept)
    return removed


def manual_close_paper_alert(
    alert_id: str,
    *,
    exit_price: Optional[float] = None,
    reason: str = "MANUAL_EXIT",
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Cancel a PENDING alert or close an ACTIVE/TP1_HIT paper alert at exit_price (paper-only)."""
    with _LOCK:
        alerts = _load_alerts()
        idx = next((i for i, a in enumerate(alerts) if a.get("id") == alert_id), None)
        if idx is None:
            return None, "NOT_FOUND"
        alert = dict(alerts[idx])
        alert["events"] = list(alert.get("events") or [])

    st = str(alert.get("status") or "PENDING")
    if st in ("TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED"):
        return alert, "ALREADY_CLOSED"

    ts = _now_iso()
    sym = str(alert.get("symbol") or "")
    d = str(alert.get("direction") or "LONG").upper()
    exit_ev: Optional[Dict[str, Any]] = None
    cancel_ev: Optional[Dict[str, Any]] = None
    if st == "PENDING":
        alert["status"] = "CANCELLED"
        alert["remaining_pct"] = 0
        alert["points_booked"] = 0.0
        alert["updated_at"] = ts
        cancel_ev = {
            "type": "CANCELLED",
            "price": float(alert["entry"]),
            "message": f"{sym} {d} pending setup cancelled before entry (paper).",
            "timestamp": ts,
        }
        alert["events"].append(cancel_ev)
        alert["feedback_status"] = "SKIPPED_CANCELLED"
    else:
        px = float(exit_price) if (exit_price is not None and float(exit_price) > 0) else None
        if px is None:
            bar = fetch_latest_market_bar(sym, alert.get("timeframe", "1h"), alert.get("market", "CRYPTO"))
            if bar is not None:
                px = float(bar[2])
        if px is None or px <= 0:
            return alert, "EXIT_PRICE_REQUIRED"
        entry = float(alert["entry"])
        scale_pct = max(0, min(90, int(alert.get("scaled_out_pct") or 0)))
        delta = (to_decimal(px) - to_decimal(entry)) if d == "LONG" else (to_decimal(entry) - to_decimal(px))
        runner_pts = float(delta.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))
        if scale_pct > 0 and alert.get("realized_tp1_pts") is not None:
            w1 = to_decimal(scale_pct) / Decimal("100")
            pts = float((w1 * to_decimal(alert["realized_tp1_pts"]) + (Decimal("1") - w1) * to_decimal(runner_pts)).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))
        else:
            pts = runner_pts
        alert["status"] = "MANUAL_EXIT"
        alert["remaining_pct"] = 0
        alert["points_booked"] = pts
        alert["updated_at"] = ts
        clean_reason = str(reason or "MANUAL_EXIT").strip().upper()[:32]
        exit_ev = {
            "type": "MANUAL_EXIT",
            "price": px,
            "message": f"{sym} {d} closed manually @ {_fmt_px(px)} ({pts:+} pts, {clean_reason}, paper).",
            "timestamp": ts,
        }
        alert["events"].append(exit_ev)
        if alert.get("paper_trade_id") is not None:
            _sync_alert_close_to_engine(
                alert,
                exit_price=px,
                exit_status="MANUAL_EXIT",
                exit_time=ts,
                is_replay=False,
            )
        _maybe_log_closed_alert_to_feedback(alert)
        _maybe_auto_import_alert_to_journal(alert)

    with _LOCK:
        alerts = _load_alerts()
        for i, a in enumerate(alerts):
            if a.get("id") == alert_id:
                alerts[i] = alert
                break
        _save_alerts(alerts)
    if exit_ev is not None:
        _maybe_push_lifecycle_events_to_telegram(alert, [exit_ev])
    elif cancel_ev is not None:
        try:
            from agents.notifications.monitors import notify_setup_invalidated

            notify_setup_invalidated(
                symbol=sym,
                market=str(alert.get("market") or "GLOBAL"),
                direction=d,
                timeframe=str(alert.get("timeframe") or ""),
                trade_id=str(alert.get("id") or ""),
                reason=str(cancel_ev.get("message") or "Pending setup cancelled before entry"),
                entry=alert.get("entry"),
                sl=alert.get("current_sl") or alert.get("original_sl"),
            )
        except Exception as exc:
            logger.debug("[SignalLifecycle] Cancelled setup Telegram notify skipped: %s", exc)
    return alert, "OK"


def move_alert_sl_to_breakeven(alert_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Tighten SL on an ACTIVE/TP1_HIT alert to fee-adjusted breakeven (never loosens)."""
    with _LOCK:
        alerts = _load_alerts()
        idx = next((i for i, a in enumerate(alerts) if a.get("id") == alert_id), None)
        if idx is None:
            return None, "NOT_FOUND"
        alert = dict(alerts[idx])
        alert["events"] = list(alert.get("events") or [])

    st = str(alert.get("status") or "PENDING")
    if st not in ("ACTIVE", "TP1_HIT"):
        return alert, "NOT_ACTIVE"

    d = str(alert.get("direction") or "LONG").upper()
    entry = float(alert["entry"])
    cur_sl = float(alert["current_sl"])
    be_off = max(0.0, float(alert.get("cost_be_offset") or 0.0))
    target_be = (entry + be_off) if d == "LONG" else max(0.000001, entry - be_off)
    new_sl = max(cur_sl, target_be) if d == "LONG" else min(cur_sl, target_be)
    if (d == "LONG" and new_sl <= cur_sl) or (d == "SHORT" and new_sl >= cur_sl):
        return alert, "ALREADY_AT_OR_BETTER_THAN_BE"

    ts = _now_iso()
    alert["current_sl"] = round(float(new_sl), 8)
    alert["breakeven_active"] = True
    alert["updated_at"] = ts
    sl_ev = {
        "type": "SL_MOVED_BE",
        "price": alert["current_sl"],
        "sl_price": alert["current_sl"],
        "message": f"{alert.get('symbol', '')} SL moved manually to fee-adjusted BE {_fmt_px(alert['current_sl'])} (paper).",
        "timestamp": ts,
    }
    alert["events"].append(sl_ev)
    with _LOCK:
        alerts = _load_alerts()
        for i, a in enumerate(alerts):
            if a.get("id") == alert_id:
                alerts[i] = alert
                break
        _save_alerts(alerts)
    _maybe_push_lifecycle_events_to_telegram(alert, [sl_ev])
    return alert, "OK"


def get_paper_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        for a in _load_alerts():
            if a.get("id") == alert_id:
                return a
    return None


def fetch_crypto_completed_bars_for_replay(
    symbol: str,
    timeframe: str = "1m",
    limit: int = 1000,
    *,
    start_ms: Optional[int] = None,
    max_pages: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Fetch chronological COMPLETED Binance Spot bars for missed-bar replay (keyless).

    Always drops any still-forming candle (`close_ms > now_ms`), includes `open` for
    gap-through-stop fills, and paginates forward without a hard page cap when
    `start_ms` is provided and `max_pages is None`.
    Returns `[]` on error (never fabricates bars).
    """
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    sym = str(symbol or "").upper().replace("/", "").replace("-", "").strip()
    if not sym.endswith("USDT"):
        sym = f"{sym}USDT"
    tf = str(timeframe or "1m").strip().lower()
    if tf not in ("1m", "5m", "15m", "30m", "1h", "4h", "1d"):
        tf = "1m"
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    def _parse_rows(raw_rows: Any, seen: set[int]) -> Tuple[List[Dict[str, Any]], int]:
        out: List[Dict[str, Any]] = []
        last_open = 0
        if not isinstance(raw_rows, list):
            return out, last_open
        for row in raw_rows:
            if not isinstance(row, (list, tuple)) or len(row) < 7:
                continue
            try:
                open_ms = int(row[0])
                op = float(row[1])
                hi = float(row[2])
                lo = float(row[3])
                cl = float(row[4])
                close_ms = int(row[6])
            except (TypeError, ValueError):
                continue
            if open_ms > last_open:
                last_open = open_ms
            if open_ms in seen or close_ms > now_ms or hi < lo or cl <= 0 or op <= 0:
                continue
            seen.add(open_ms)
            out.append({
                "open_ms": open_ms,
                "close_ms": close_ms,
                "open": op,
                "high": hi,
                "low": lo,
                "close": cl,
                "atr": 0.0,
            })
        return out, last_open

    try:
        parsed: List[Dict[str, Any]] = []
        seen_open: set[int] = set()
        if start_ms is not None and int(start_ms) > 0:
            cursor = int(start_ms)
            page_limit = max(1, int(max_pages)) if max_pages is not None else None
            page_idx = 0
            while page_limit is None or page_idx < page_limit:
                page_idx += 1
                raw = fetch_binance_spot_json(
                    f"/api/v3/klines?symbol={sym}&interval={tf}&startTime={cursor}&limit=1000",
                    timeout=8.0,
                    log=logger,
                    context_label=f"lifecycle_replay:{tf}:p{page_idx}",
                )
                if not isinstance(raw, list) or not raw:
                    break
                chunk, last_open = _parse_rows(raw, seen_open)
                parsed.extend(chunk)
                if len(raw) < 1000 or last_open < cursor:
                    break
                cursor = last_open + 1
                if cursor > now_ms:
                    break
        else:
            req_limit = min(max(int(limit) + 1, 3), 1000)
            raw = fetch_binance_spot_json(
                f"/api/v3/klines?symbol={sym}&interval={tf}&limit={req_limit}",
                timeout=8.0,
                log=logger,
                context_label=f"lifecycle_replay:{tf}",
            )
            if not isinstance(raw, list) or len(raw) < 2:
                return []
            chunk, _ = _parse_rows(raw[:-1], seen_open)  # always drop trailing forming bar
            parsed.extend(chunk)

        parsed.sort(key=lambda b: int(b["open_ms"]))
        trs: List[float] = []
        prev_c: Optional[float] = None
        for bar in parsed:
            hi, lo, cl = float(bar["high"]), float(bar["low"]), float(bar["close"])
            if prev_c is not None:
                trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
            prev_c = cl
            bar["atr"] = float((sum(trs[-14:]) / min(len(trs), 14)) if trs else 0.0)
        return parsed
    except Exception as exc:
        logger.debug("[SignalLifecycle] Binance replay fetch failed for %s (%s): %s", sym, tf, exc)
        return []


def fetch_crypto_replay_bars_since(
    symbol: str,
    *,
    start_ms: int,
    alert_timeframe: str = "1h",
    max_pages: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], str, bool]:
    """Fetch completed Binance Spot **1m** bars since `start_ms` regardless of gap length.

    No fallback to 5m/1h/1d: always paginates `1m` forward in 1,000-bar chunks until
    caught up to `now_ms` (or `max_pages` if explicitly supplied by a caller).
    Returns `(bars, "1m", truncated)`.
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    tf_use = "1m"
    tf_ms = 60_000
    eff_max_pages = max(1, int(max_pages)) if max_pages is not None else None

    try:
        bars = fetch_crypto_completed_bars_for_replay(
            symbol,
            tf_use,
            limit=1000,
            start_ms=int(start_ms) if int(start_ms or 0) > 0 else None,
            max_pages=eff_max_pages,
        )
    except TypeError:
        # Backward compatibility with callers/tests stubbing the legacy 3-arg signature
        bars = fetch_crypto_completed_bars_for_replay(symbol, tf_use, limit=1000)
    if not bars:
        return [], tf_use, False
    truncated = False
    if int(start_ms or 0) > 0:
        if eff_max_pages is not None and int(bars[-1]["close_ms"]) < (now_ms - 2 * tf_ms) and len(bars) >= eff_max_pages * 1000 - 2:
            truncated = True
        if int(bars[0]["open_ms"]) > int(start_ms) + 2 * tf_ms:
            truncated = True
    return bars, tf_use, truncated


def fetch_market_completed_bars_for_replay(
    symbol: str,
    timeframe: str = "1h",
    market: str = "CRYPTO",
    *,
    limit: int = 100,
    source: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch chronological COMPLETED timestamped bars for any market (Crypto, Forex, Commodity, NSE).

    Each bar carries `{open_ms, close_ms, high, low, close, atr}` with `close_ms <= now_ms`.
    Returns `[]` on error or empty feed (never fabricates bars).
    """
    bucket = normalize_market_bucket(market, symbol=symbol)
    if bucket == "CRYPTO":
        return fetch_crypto_completed_bars_for_replay(symbol, timeframe, limit=limit)

    tf = str(timeframe or "1h").strip().lower()
    dur_sec = _TF_MINUTES_MAP.get(tf, 60) * 60
    dur_ms = dur_sec * 1000
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    src_u = str(source or "").strip().upper()
    if bucket == "COMMODITY" and src_u == "BINANCE_USDM_PROXY":
        try:
            from agents.data_ingestion.commodity_fetcher import fetch_binance_commodity_klines
            from config import settings as _cfg

            sym_k = str(symbol or "").strip().upper()
            meta = getattr(_cfg, "COMMODITY_SYMBOLS", {}).get(sym_k) or {}
            bn_sym = str(meta.get("binance_symbol") or "")
            if not bn_sym:
                return []
            df = fetch_binance_commodity_klines(
                bn_sym, tf, limit=min(max(int(limit) + 2, 10), 200), drop_last_forming=True
            )
            if df is None or df.empty:
                return []
            parsed: List[Dict[str, Any]] = []
            trs: List[float] = []
            prev_c: Optional[float] = None
            for idx_val, row in df.iterrows():
                ts_raw = row["timestamp"] if "timestamp" in df.columns else idx_val
                open_ms = _parse_iso_ms(ts_raw.isoformat() if hasattr(ts_raw, "isoformat") else ts_raw)
                if open_ms <= 0:
                    continue
                close_ms = open_ms + dur_ms
                if close_ms > now_ms:
                    continue
                hi, lo, cl = float(row["high"]), float(row["low"]), float(row["close"])
                op_raw = row["open"] if "open" in df.columns else None
                op_val = float(op_raw) if op_raw is not None else None
                if hi < lo or cl <= 0:
                    continue
                if prev_c is not None:
                    trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
                prev_c = cl
                atr_val = (sum(trs[-14:]) / min(len(trs), 14)) if trs else 0.0
                parsed.append({
                    "open_ms": open_ms,
                    "close_ms": close_ms,
                    "open": op_val if (op_val is not None and op_val > 0) else None,
                    "high": hi,
                    "low": lo,
                    "close": cl,
                    "atr": float(atr_val),
                })
            return parsed
        except Exception as exc:
            logger.debug("[SignalLifecycle] Binance USD-M replay fetch failed for %s (%s): %s", symbol, tf, exc)
            return []

    import httpx

    yf_tf = _YAHOO_TF_MAP.get(tf, "60m")
    yf_rng = _YAHOO_RANGE_MAP.get(tf, "3mo")
    ticker = _to_yahoo_ticker(symbol, bucket)
    if not ticker:
        return []
    yf_dur_sec = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}.get(yf_tf, dur_sec)
    yf_dur_ms = yf_dur_sec * 1000
    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.1"}
    for base in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            r = httpx.get(
                f"{base}/v8/finance/chart/{ticker}",
                params={"range": yf_rng, "interval": yf_tf},
                headers=headers,
                timeout=8.0,
            )
            if r.status_code != 200:
                continue
            res = (r.json().get("chart") or {}).get("result") or []
            if not res:
                continue
            ts_raw = res[0].get("timestamp") or []
            q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
            parsed = []
            trs = []
            prev_c = None
            opens_raw = q.get("open", [])
            for idx_b, (ti, hi_v, lo_v, cl_v) in enumerate(zip(ts_raw, q.get("high", []), q.get("low", []), q.get("close", []))):
                if None in (ti, hi_v, lo_v, cl_v):
                    continue
                open_ms = int(ti) * 1000
                close_ms = open_ms + yf_dur_ms
                if close_ms > now_ms:
                    continue
                hi, lo, cl = float(hi_v), float(lo_v), float(cl_v)
                op_raw = opens_raw[idx_b] if idx_b < len(opens_raw) else None
                op_val = float(op_raw) if op_raw is not None else None
                if hi < lo or cl <= 0:
                    continue
                if prev_c is not None:
                    trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
                prev_c = cl
                atr_val = (sum(trs[-14:]) / min(len(trs), 14)) if trs else 0.0
                parsed.append({
                    "open_ms": open_ms,
                    "close_ms": close_ms,
                    "open": op_val if (op_val is not None and op_val > 0) else None,
                    "high": hi,
                    "low": lo,
                    "close": cl,
                    "atr": float(atr_val),
                })
            if parsed:
                return parsed[-max(1, min(int(limit), 2200)):]
        except Exception as exc:
            logger.debug("[SignalLifecycle] Yahoo replay fetch failed for %s (%s): %s", ticker, bucket, exc)
            continue
    return []


def _parse_iso_ms(ts_val: Any) -> int:
    if not ts_val:
        return 0
    try:
        dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _replay_start_cursor(alert: Dict[str, Any]) -> Tuple[int, int]:
    """Return `(min_open_ms, min_close_ms_exclusive)` for honest zero-lookahead replay.

    - Subsequent checks advance strictly past `last_checked_bar_close_ms`.
    - First check uses `ENTRY_TRIGGERED` timestamp for `ACTIVE`/`TP1_HIT` alerts,
      or `created_at` for `PENDING` alerts, requiring `open_ms >= anchor_ms`
      so a pre-creation/pre-entry wick cannot falsely trigger fill, TP, or SL.
    """
    last_checked = int(alert.get("last_checked_bar_close_ms") or 0)
    if last_checked > 0:
        return 0, last_checked
    status = str(alert.get("status") or "PENDING").upper()
    anchor_iso = alert.get("created_at")
    if status in ("ACTIVE", "TP1_HIT"):
        for ev in (alert.get("events") or []):
            if str(ev.get("type") or "").upper() == "ENTRY_TRIGGERED" and ev.get("timestamp"):
                anchor_iso = ev["timestamp"]
                break
    return _parse_iso_ms(anchor_iso), 0


def fetch_latest_crypto_bar(symbol: str, timeframe: str = "5m") -> Optional[Tuple[float, float, float, float]]:
    """Fetch latest COMPLETED Binance Spot bar `(high, low, close, tr_atr)` — keyless."""
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    sym = str(symbol or "").upper().replace("/", "")
    if not sym.endswith("USDT"):
        sym = f"{sym}USDT"
    tf = str(timeframe or "5m").strip().lower()
    if tf not in ("1m", "5m", "15m", "30m", "1h", "4h", "1d"):
        tf = "5m"
    try:
        raw = fetch_binance_spot_json(f"/api/v3/klines?symbol={sym}&interval={tf}&limit=17", timeout=5.0, log=logger, context_label="lifecycle")
        if not isinstance(raw, list) or len(raw) < 3:
            return None
        closed = raw[:-1]  # drop still-forming live candle
        trs = []
        for i in range(1, len(closed)):
            if len(closed[i]) < 5 or len(closed[i - 1]) < 5:
                continue
            hi, lo, prev_c = float(closed[i][2]), float(closed[i][3]), float(closed[i - 1][4])
            trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
        atr = (sum(trs) / len(trs)) if trs else 0.0
        last = closed[-1]
        return float(last[2]), float(last[3]), float(last[4]), float(atr)
    except Exception as exc:
        logger.debug("[SignalLifecycle] Binance bar fetch failed for %s: %s", sym, exc)
        return None


def fetch_latest_market_bar(
    symbol: str,
    timeframe: str = "1h",
    market: str = "CRYPTO",
    *,
    source: Optional[str] = None,
) -> Optional[Tuple[float, float, float, float]]:
    """Fetch latest COMPLETED OHLC+ATR bar for any of the 6 market terminals (keyless, zero mock)."""
    bucket = normalize_market_bucket(market, symbol=symbol)
    if bucket == "CRYPTO":
        return fetch_latest_crypto_bar(symbol, timeframe)

    src_u = str(source or "").strip().upper()
    if bucket == "COMMODITY" and src_u == "BINANCE_USDM_PROXY":
        try:
            from agents.data_ingestion.commodity_fetcher import fetch_binance_commodity_klines
            from config import settings as _cfg

            sym_k = str(symbol or "").strip().upper()
            meta = getattr(_cfg, "COMMODITY_SYMBOLS", {}).get(sym_k) or {}
            bn_sym = str(meta.get("binance_symbol") or "")
            if not bn_sym:
                return None
            df = fetch_binance_commodity_klines(bn_sym, timeframe, limit=20, drop_last_forming=True)
            if df is None or len(df) < 3:
                return None
            tail = df.tail(16)
            hs = tail["high"].tolist()
            ls = tail["low"].tolist()
            cs = tail["close"].tolist()
            trs = [max(hs[i] - ls[i], abs(hs[i] - cs[i - 1]), abs(ls[i] - cs[i - 1])) for i in range(1, len(tail))]
            atr = (sum(trs) / len(trs)) if trs else 0.0
            return float(hs[-1]), float(ls[-1]), float(cs[-1]), float(atr)
        except Exception as exc:
            logger.debug("[SignalLifecycle] Binance USD-M bar fetch failed for %s: %s", symbol, exc)
            return None

    import httpx

    tf = str(timeframe or "1h").strip().lower()
    yf_tf = _YAHOO_TF_MAP.get(tf, "60m")
    yf_rng = _YAHOO_RANGE_MAP.get(tf, "3mo")
    ticker = _to_yahoo_ticker(symbol, bucket)
    if not ticker:
        return None
    dur_sec = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}.get(yf_tf, 3600)
    now_utc = datetime.now(timezone.utc)
    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.1"}
    for base in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            r = httpx.get(
                f"{base}/v8/finance/chart/{ticker}",
                params={"range": yf_rng, "interval": yf_tf},
                headers=headers,
                timeout=8.0,
            )
            if r.status_code != 200:
                continue
            res = (r.json().get("chart") or {}).get("result") or []
            if not res:
                continue
            ts_raw = res[0].get("timestamp") or []
            q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
            rows = []
            for ti, hi, li, ci in zip(ts_raw, q.get("high", []), q.get("low", []), q.get("close", [])):
                if None in (ti, hi, li, ci):
                    continue
                bar_dt = datetime.fromtimestamp(int(ti), tz=timezone.utc)
                if (bar_dt.timestamp() + dur_sec) > now_utc.timestamp():
                    continue
                rows.append((float(hi), float(li), float(ci)))
            if len(rows) < 3:
                continue
            tail = rows[-16:]
            trs = [max(tail[i][0] - tail[i][1], abs(tail[i][0] - tail[i - 1][2]), abs(tail[i][1] - tail[i - 1][2])) for i in range(1, len(tail))]
            atr = (sum(trs) / len(trs)) if trs else 0.0
            last_h, last_l, last_c = tail[-1]
            return last_h, last_l, last_c, float(atr)
        except Exception as exc:
            logger.debug("[SignalLifecycle] Yahoo bar fetch failed for %s (%s): %s", ticker, bucket, exc)
            continue
    return None


def classify_failure_tag(alert: Dict[str, Any]) -> str:
    """Deterministic post-trade diagnosis tag using status, MAE/MFE, cost_R, and event risk."""
    st = str(alert.get("status") or "").upper()
    entry = float(alert.get("entry") or 0.0)
    orig_sl = float(alert.get("original_sl") or alert.get("current_sl") or 0.0)
    risk = abs(entry - orig_sl)
    be_off = float(alert.get("cost_be_offset") or 0.0)
    cost_r = (be_off / risk) if (risk > 0 and be_off > 0) else 0.0
    pts = alert.get("points_booked")
    r_mult = (float(pts) / risk) if (pts is not None and risk > 0) else 0.0
    mfe_r = float(alert.get("mfe_r") or 0.0)
    ev_risk = str(alert.get("event_risk") or "").upper()

    if st in ("TP2_HIT", "TP1_HIT"):
        return "TP_HIT_CLEAN"
    if ev_risk == "EVENT_RISK_SKIP":
        return "EVENT_VOLATILITY_SHOCK"
    if st in ("SL_HIT", "LIQUIDATED"):
        if alert.get("tp1_reached_after_sl") is True:
            return "SL_STOP_TOO_TIGHT"
        if mfe_r >= 1.0:
            return "SL_STOP_TOO_TIGHT"
        if cost_r > 0.20:
            return "EXECUTION_COST_DRAG"
        return "SL_INVALID_SETUP"
    if st in ("BE_TRAIL_EXIT", "MANUAL_EXIT") and r_mult <= 0 and cost_r > 0.20:
        return "EXECUTION_COST_DRAG"
    if st == "EXPIRED":
        return "TIMEOUT_NO_FOLLOW"
    if st == "CANCELLED":
        return "NO_FILL"
    return "OK" if r_mult > 0 else "SL_INVALID_SETUP"


def _resolve_paper_engine():
    from api.service import get_engine_for_account

    return get_engine_for_account("default")


def _sync_alert_open_to_engine(
    alert: Dict[str, Any],
    *,
    entry_price: Optional[float] = None,
    entry_time: Optional[str] = None,
) -> None:
    """Open a linked PaperTrade when a newly enabled alert becomes ACTIVE (idempotent, never raises)."""
    if not alert.get("engine_settle_enabled"):
        return
    if alert.get("paper_trade_id") is not None:
        return
    try:
        engine = _resolve_paper_engine()
        cap_snap = float(getattr(engine, "capital", 0.0) or 0.0)
        lev = float(alert.get("leverage") or 1.0)
        req_rp = float(alert["risk_pct"]) if alert.get("risk_pct") not in (None, "") else None
        trade = engine.execute(
            symbol=str(alert["symbol"]),
            direction=str(alert["direction"]),
            entry=float(entry_price if entry_price is not None else alert["entry"]),
            sl=float(alert.get("original_sl") or alert["current_sl"]),
            tp=float(alert.get("tp2") or alert["tp1"]),
            atr=float(alert.get("atr") or 0.0),
            signal_type=str(alert.get("strategy_variant") or "SIGNAL_LIFECYCLE"),
            regime=str(alert.get("regime_at_entry") or "UNKNOWN"),
            confidence=float(alert.get("quality_score") or 0.0),
            min_rr=1.5,
            allow_duplicate_symbol=False,
            timeframe=str(alert.get("timeframe") or "1h"),
            external_alert_id=str(alert["id"]),
            exclude_alert_id=str(alert["id"]),
            requested_risk_pct=req_rp,
            entry_time_override=entry_time,
            suppress_close_telegram=True,
        )
        alert["engine_capital_snapshot_inr"] = round(cap_snap, 2) if cap_snap > 0 else alert.get("engine_capital_snapshot_inr")
        if trade is None:
            rej = str(getattr(engine, "last_rejection_reason", "") or "ENGINE_REJECTED")[:120]
            alert["engine_sync_status"] = f"BLOCKED:{rej}"
            return
        alert["paper_trade_id"] = int(trade.id)
        alert["engine_sync_status"] = "LINKED_OPEN"
        alert["engine_qty"] = float(trade.quantity)
        alert["engine_margin_mode"] = "SPOT_CAPPED_BY_ENGINE" if lev > 1.0 else "SPOT_1X"
        if not alert.get("capital_source"):
            alert["capital_source"] = "ENGINE_LIVE"
    except Exception as exc:
        logger.warning("[SignalLifecycle] Engine open sync blocked for %s: %s", alert.get("id"), exc)
        alert["engine_sync_status"] = f"BLOCKED:{exc.__class__.__name__}"


def _sync_alert_partial_to_engine(
    alert: Dict[str, Any],
    *,
    exit_price: float,
    close_fraction: float,
    exit_time: Optional[str] = None,
    move_sl_to: Optional[float] = None,
) -> None:
    """Apply idempotent TP1 partial scale-out to the linked PaperTrade (never raises)."""
    trade_id = alert.get("paper_trade_id")
    if trade_id is None or close_fraction <= 0:
        return
    try:
        engine = _resolve_paper_engine()
        res = engine.apply_external_partial_exit(
            int(trade_id),
            exit_price=float(exit_price),
            close_fraction=float(close_fraction),
            exit_time=exit_time,
            move_sl_to=move_sl_to,
        )
        if res.get("ok") or res.get("reason") == "ALREADY_PARTIAL":
            alert["engine_sync_status"] = "LINKED_PARTIAL"
    except Exception as exc:
        logger.warning("[SignalLifecycle] Engine partial sync skipped for %s: %s", alert.get("id"), exc)


def _sync_alert_close_to_engine(
    alert: Dict[str, Any],
    *,
    exit_price: float,
    exit_status: str,
    exit_time: Optional[str] = None,
    is_replay: bool = False,
) -> None:
    """Idempotently close the linked PaperTrade at replay fill price & timestamp (never raises)."""
    trade_id = alert.get("paper_trade_id")
    if trade_id is None:
        return
    try:
        engine = _resolve_paper_engine()
        res = engine.close_trade_external(
            int(trade_id),
            exit_price=float(exit_price),
            status=str(exit_status),
            exit_time=exit_time,
            is_replay=is_replay,
            suppress_telegram=True,
        )
        if res.get("ok") or res.get("reason") == "ALREADY_CLOSED":
            alert["engine_sync_status"] = "SETTLED_CLOSED"
    except Exception as exc:
        logger.warning("[SignalLifecycle] Engine close sync skipped for %s: %s", alert.get("id"), exc)


def _sync_alert_events_to_engine(
    alert: Dict[str, Any],
    new_events: List[Dict[str, Any]],
    *,
    is_replay: bool = False,
) -> None:
    """Walk newly emitted lifecycle events in order and settle against PaperTradingEngine."""
    if not new_events or not alert.get("engine_settle_enabled"):
        return
    terminal_exit_types = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT"}
    scale_pct = max(0, min(90, int(alert.get("scaled_out_pct") or 0)))
    for ev in new_events:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").upper()
        ev_px = float(ev.get("price") or alert.get("entry") or 0.0)
        ev_ts = ev.get("timestamp")
        if ev_type == "ENTRY_TRIGGERED":
            _sync_alert_open_to_engine(alert, entry_price=ev_px, entry_time=ev_ts)
        elif ev_type == "TP1_HIT" and scale_pct > 0:
            _sync_alert_partial_to_engine(
                alert,
                exit_price=ev_px,
                close_fraction=scale_pct / 100.0,
                exit_time=ev_ts,
                move_sl_to=float(alert.get("current_sl") or 0.0) or None,
            )
        elif ev_type in terminal_exit_types:
            _sync_alert_close_to_engine(
                alert,
                exit_price=ev_px,
                exit_status=ev_type,
                exit_time=ev_ts,
                is_replay=is_replay,
            )


def _maybe_log_closed_alert_to_feedback(alert: Dict[str, Any]) -> None:
    """Persist closed paper alert outcome to TradeOutcomeLogger, bucketed by market terminal."""
    if alert.get("paper_trade_id") is not None:
        alert["feedback_status"] = "DELEGATED_TO_ENGINE"
        return
    if not alert.get("auto_log_feedback", True):
        return
    if alert.get("feedback_logged_id") is not None:
        return
    status = str(alert.get("status") or "")
    if status not in ("TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"):
        return
    pts = alert.get("points_booked")
    entry = float(alert.get("entry") or 0.0)
    if pts is None or entry <= 0.0:
        return
    sym = str(alert.get("symbol") or "").upper()
    if sym.startswith(("TEST", "MOCK", "DEMO", "SIM_")):
        alert["feedback_status"] = "SKIPPED_TEST"
        return

    direction = str(alert.get("direction") or "LONG").upper()
    exit_px = (entry + float(pts)) if direction == "LONG" else max(0.000001, entry - float(pts))
    pnl_pct = round((float(pts) / entry) * 100.0, 4)
    bucket = normalize_market_bucket(alert.get("market"), symbol=sym, strategy_variant=str(alert.get("strategy_variant") or ""))
    qs = alert.get("quality_score")
    conf_val = float(qs) if qs is not None else 0.0
    regime = str(alert.get("regime_at_entry") or "UNKNOWN").upper()
    try:
        from agents.analytics.feedback_loop import TradeOutcomeLogger

        logger_fb = TradeOutcomeLogger()
        out_id = logger_fb.log_closed_trade(
            trade_id=f"pa-{alert['id']}",
            symbol=sym,
            direction=direction,
            signal_type=str(alert.get("strategy_variant") or "COMBINED"),
            regime=regime,
            entry_price=entry,
            exit_price=exit_px,
            pnl_pct=pnl_pct,
            exit_reason=status,
            confidence=conf_val,
            asset_class=bucket,
            entry_time=alert.get("created_at"),
            exit_time=alert.get("updated_at") or _now_iso(),
            stop_loss=float(alert.get("original_sl") or 0.0) or None,
            target=float(alert.get("tp1") or 0.0) or None,
            environment="PAPER_FORWARD",
        )
        alert["feedback_logged_id"] = out_id
        alert["failure_tag"] = classify_failure_tag(alert)
        try:
            from agents.ai_engine.shadow_evaluator import get_shadow_evaluator
            outcome_label = {
                "TP2_HIT": "TP2_FIRST", "SL_HIT": "SL_FIRST", "LIQUIDATED": "LIQUIDATED",
                "BE_TRAIL_EXIT": "TP1_FIRST", "EXPIRED": "TIMEOUT", "CANCELLED": "NO_FILL",
            }.get(status, status)
            get_shadow_evaluator().record_candidate_signal({
                "symbol": sym,
                "market_bucket": bucket,
                "dataset_split": "actual_paper",
                "direction": direction,
                "decision": direction,
                "timeframe": alert.get("timeframe"),
                "strategy": alert.get("strategy_variant"),
                "regime": regime,
                "entry_price": entry,
                "sl_price": float(alert.get("original_sl") or 0.0) or None,
                "tp1_price": float(alert.get("tp1") or 0.0) or None,
                "tp2_price": float(alert.get("tp2") or 0.0) or None,
                "atr": float(alert.get("atr") or 0.0) or None,
                "quality_score": conf_val,
                "event_risk": alert.get("event_risk"),
                "realized_net_r": round(float(pts) / abs(entry - float(alert.get("original_sl") or entry)), 3) if (entry != float(alert.get("original_sl") or entry)) else None,
                "mae_r": alert.get("mae_r"),
                "mfe_r": alert.get("mfe_r"),
                "failure_tag": alert["failure_tag"],
                "outcome_label": outcome_label,
                "p_source": "paper_lifecycle_actual",
            })
        except Exception:
            pass
        if out_id is None:
            alert["feedback_status"] = "SKIPPED_OR_DUP"
        elif regime in ("UNKNOWN", "", None) or conf_val <= 0.0:
            alert["feedback_status"] = "LOGGED_LEGACY_INCOMPLETE"
        else:
            alert["feedback_status"] = "LOGGED_PAPER_FORWARD"
    except Exception as exc:
        logger.debug("[SignalLifecycle] Feedback log skipped for %s: %s", alert.get("id"), exc)
        alert["feedback_status"] = "ERROR"


def _maybe_auto_import_alert_to_journal(
    alert: Dict[str, Any],
    *,
    force_journal: bool = False,
    session_factory=None,
    fx_service=None,
) -> None:
    """Auto-import finalized paper alerts into ManualJournal (`alert:<id>`); never breaks lifecycle."""
    import os

    if alert.get("paper_trade_id") is not None:
        alert["journal_status"] = "DELEGATED_TO_ENGINE"
        return
    if alert.get("journal_status") == "IMPORTED":
        return
    status = str(alert.get("status") or "").upper()
    if status not in ("TP2_HIT", "SL_HIT", "BE_TRAIL_EXIT", "MANUAL_EXIT"):
        alert["journal_status"] = "SKIPPED"
        return
    sym = str(alert.get("symbol") or "").upper()
    if sym.startswith(("TEST", "MOCK", "DEMO", "SIM_")) and not force_journal:
        alert["journal_status"] = "SKIPPED_TEST"
        return
    if os.getenv("PYTEST_CURRENT_TEST") and not force_journal:
        alert["journal_status"] = "SKIPPED_TEST"
        return
    try:
        from agents.analytics.manual_journal import import_closed_paper_alerts

        kwargs: Dict[str, Any] = {}
        if session_factory is not None:
            kwargs["session_factory"] = session_factory
        if fx_service is not None:
            kwargs["fx_service"] = fx_service
        count = import_closed_paper_alerts([alert], **kwargs)
        alert["journal_status"] = "IMPORTED" if count >= 1 else "EXISTS_OR_SKIPPED"
    except Exception as exc:
        logger.debug("[SignalLifecycle] Auto journal import skipped for %s: %s", alert.get("id"), exc)
        alert["journal_status"] = "ERROR"


def _maybe_push_lifecycle_events_to_telegram(alert: Dict[str, Any], new_events: List[Dict[str, Any]]) -> None:
    """Best-effort auto-push for ENTRY_TRIGGERED/TP1_HIT/TP2_HIT/SL_HIT/LIQUIDATED/BE_TRAIL_EXIT."""
    if not new_events:
        return
    try:
        from agents.notifications.telegram_alerts import send_lifecycle_event_batch

        send_lifecycle_event_batch(alert, new_events)
    except Exception as exc:
        logger.debug("[SignalLifecycle] Telegram auto-push skipped: %s", exc)


def check_paper_alert(
    alert_id: str,
    *,
    bar_override: Optional[Tuple[float, float, float, float]] = None,
    bars_override: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Evaluate open paper alert against missed completed bars (Crypto) or latest bar (other markets).

    Crypto replays completed Binance Spot bars strictly chronologically since
    `last_checked_bar_close_ms` (or `open_ms >= created_at` / `ENTRY_TRIGGERED` on first check),
    stopping immediately at terminal statuses (`SL_HIT`, `TP2_HIT`, etc.).
    """
    terminal_statuses = ("TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED")
    with _LOCK:
        alerts = _load_alerts()
        target_idx = next((i for i, a in enumerate(alerts) if a.get("id") == alert_id), None)
        if target_idx is None:
            return None, []
        alert = dict(alerts[target_idx])
        alert["events"] = list(alert.get("events") or [])
    if alert.get("status") in terminal_statuses:
        return alert, []

    if bar_override is not None:
        if len(bar_override) >= 5:
            h, l, c, atr, bar_open = bar_override[:5]
        else:
            h, l, c, atr = bar_override
            bar_open = None
        updated, new_events = evaluate_alert_candle(
            alert, high=h, low=l, close=c, atr=atr, bar_open=bar_open
        )
        if new_events:
            _sync_alert_events_to_engine(updated, new_events, is_replay=False)
            if updated.get("status") in terminal_statuses:
                _maybe_log_closed_alert_to_feedback(updated)
                _maybe_auto_import_alert_to_journal(updated)
            with _LOCK:
                alerts = _load_alerts()
                for i, a in enumerate(alerts):
                    if a.get("id") == alert_id:
                        alerts[i] = updated
                        break
                _save_alerts(alerts)
            _maybe_push_lifecycle_events_to_telegram(updated, new_events)
        return updated, new_events

    bucket = normalize_market_bucket(alert.get("market"), symbol=alert.get("symbol", ""))
    alert_tf = str(alert.get("timeframe") or ("15m" if bucket == "CRYPTO" else "1h")).strip().lower()
    min_open_ms, min_close_ms_excl = _replay_start_cursor(alert)
    replay_tf_used = alert_tf
    replay_truncated = False
    replay_bars: Optional[List[Dict[str, Any]]] = None
    if bars_override is not None:
        replay_bars = list(bars_override)
        first_tf = str((replay_bars[0].get("timeframe") if replay_bars else "") or "").strip().lower()
        if first_tf:
            replay_tf_used = first_tf
    elif bucket == "CRYPTO":
        replay_start_ms = (min_close_ms_excl + 1) if min_close_ms_excl > 0 else min_open_ms
        replay_bars, replay_tf_used, replay_truncated = fetch_crypto_replay_bars_since(
            alert.get("symbol", ""),
            start_ms=replay_start_ms,
            alert_timeframe=alert_tf,
            max_pages=None,
        )
    else:
        replay_bars = fetch_market_completed_bars_for_replay(
            alert.get("symbol", ""),
            alert_tf,
            alert.get("market", "CRYPTO"),
            limit=100,
            source=alert.get("data_source"),
        )

    if replay_bars is not None:
        if not replay_bars:
            return alert, []
        ordered = sorted(replay_bars, key=lambda b: int(b.get("close_ms") or 0))
        pending_bars = [
            b for b in ordered
            if int(b.get("close_ms") or 0) > min_close_ms_excl
            and (min_open_ms <= 0 or int(b.get("open_ms") or 0) >= min_open_ms)
        ]
        if not pending_bars:
            return alert, []
        updated = alert
        all_new_events: List[Dict[str, Any]] = []
        last_close_ms = int(alert.get("last_checked_bar_close_ms") or 0)
        # Preserve setup-timeframe ATR when replaying finer 1m/5m candles so trailing SL does not over-tighten.
        use_bar_atr = (replay_tf_used == alert_tf)
        for b in pending_bars:
            c_ms = int(b.get("close_ms") or 0)
            bar_ts_iso = datetime.fromtimestamp(c_ms / 1000.0, tz=timezone.utc).isoformat() if c_ms > 0 else None
            updated, nev = evaluate_alert_candle(
                updated,
                high=float(b["high"]),
                low=float(b["low"]),
                close=float(b["close"]),
                atr=(float(b.get("atr") or 0.0) if use_bar_atr else 0.0),
                bar_open=float(b["open"]) if b.get("open") is not None else None,
                ts_iso=bar_ts_iso,
            )
            if c_ms > last_close_ms:
                last_close_ms = c_ms
            if nev:
                all_new_events.extend(nev)
            if updated.get("status") in terminal_statuses:
                break
        if last_close_ms > int(alert.get("last_checked_bar_close_ms") or 0):
            updated["last_checked_bar_close_ms"] = last_close_ms
            updated["replay_tf_used"] = replay_tf_used
            updated["replay_truncated"] = bool(replay_truncated)
            updated["replay_mode"] = (
                f"BINANCE_{replay_tf_used.upper()}_REPLAY_V3" if bucket == "CRYPTO" else "TIMESTAMPED_BARS_V2"
            )
        if all_new_events or updated.get("last_checked_bar_close_ms") != alert.get("last_checked_bar_close_ms"):
            if all_new_events:
                _sync_alert_events_to_engine(updated, all_new_events, is_replay=True)
            if all_new_events and updated.get("status") in terminal_statuses:
                _maybe_log_closed_alert_to_feedback(updated)
                _maybe_auto_import_alert_to_journal(updated)
            with _LOCK:
                alerts = _load_alerts()
                for i, a in enumerate(alerts):
                    if a.get("id") == alert_id:
                        alerts[i] = updated
                        break
                _save_alerts(alerts)
            if all_new_events:
                _maybe_push_lifecycle_events_to_telegram(updated, all_new_events)
        return updated, all_new_events
    return alert, []


def check_all_open_paper_alerts(limit: int = 25) -> Dict[str, Any]:
    """Evaluate all open paper alerts across all 6 market terminals against latest completed bars."""
    with _LOCK:
        open_ids = [
            str(a["id"])
            for a in _load_alerts()
            if a.get("id") and a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT")
        ][: max(1, min(50, int(limit or 25)))]
    checked = 0
    transitioned = 0
    feedback_logged = 0
    for aid in open_ids:
        updated, evs = check_paper_alert(aid)
        if updated is not None:
            checked += 1
            if evs:
                transitioned += 1
            if updated.get("feedback_status") in ("LOGGED_PAPER_FORWARD", "LOGGED_LEGACY_INCOMPLETE"):
                feedback_logged += 1
    return {
        "status": "ok",
        "open_count": len(open_ids),
        "checked": checked,
        "transitioned": transitioned,
        "feedback_logged": feedback_logged,
        "paper_only": True,
    }
