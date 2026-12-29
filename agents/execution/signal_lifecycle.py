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
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from agents.execution.contract_specs import resolve_contract_spec, simulate_realistic_fill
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
MAX_ALERTS = 50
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
    """Format a compact Screenshot 3/4 style text card for copy or optional Telegram push."""
    d = str(alert.get("direction") or "LONG").upper()
    emoji = "🟢" if d == "LONG" else "🔴"
    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    status = str(alert.get("status") or "PENDING")
    lines = [
        f"{emoji} {sym} {d} (PAPER · {status})",
        f"Entry: {_fmt_px(float(alert['entry']))}",
        f"TP1:   {_fmt_px(float(alert['tp1']))} (1:{alert.get('rr_tp1', '—')})",
        f"TP2:   {_fmt_px(float(alert['tp2']))} (1:{alert.get('rr_tp2', '—')})",
        f"SL:    {_fmt_px(float(alert['current_sl']))}",
    ]
    if alert.get("points_booked") is not None:
        pts = float(alert["points_booked"])
        sign = "+" if pts >= 0 else ""
        lines.append(f"Result: {sign}{_fmt_px(pts)} pts (paper)")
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
    if raw_be_off is not None and raw_be_off != "":
        cost_be_offset = max(0.0, float(raw_be_off))
    else:
        try:
            from agents.execution.dynamic_sl_tp import MARKET_PROFILES, normalize_market
            prof = MARKET_PROFILES[normalize_market(market)]
            cost_be_offset = round(entry * float(prof.roundtrip_cost_bps or 0.0) / 10000.0, 8) if entry > 0 else 0.0
        except Exception:
            cost_be_offset = 0.0

    t2_d, rr1, rr2, _ = _validate_geometry(direction, entry, sl, tp1, float(tp2_raw) if tp2_raw else None)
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
    sim_fill = simulate_realistic_fill(direction, entry, spec=spec, is_entry=True)
    fill_px = float(sim_fill.get("fill_price") or entry)
    risk_fill = (fill_px - sl) if direction == "LONG" else (sl - fill_px)
    reward_fill = (tp1 - fill_px) if direction == "LONG" else (fill_px - tp1)
    rr_at_fill = round(reward_fill / risk_fill, 2) if risk_fill > 0 else 0.0
    if payload.get("current_price") is not None:
        cp_guard = validate_trade_plan(
            direction, entry, sl, tp1, float(t2_d),
            current_price=payload.get("current_price"),
            symbol=symbol, timeframe=timeframe,
        )
        if not cp_guard["valid"]:
            raise ValueError(f"{cp_guard['status']}: {cp_guard['reason']}")
    from agents.execution.dynamic_sl_tp import get_rule_switches

    rules = get_rule_switches()
    min_fill_rr = float(rules.get("min_fill_rr", float(MIN_RR_TP1)))
    if bool(rules.get("enforce_fill_rr_gate", True)) and rr_at_fill + 1e-9 < min_fill_rr:
        raise ValueError(
            f"FILL_RR_BELOW_MIN: R:R at simulated fill {_fmt_px(fill_px)} is {rr_at_fill:.2f}x (< {min_fill_rr:.2f}x minimum after slippage/spread)."
        )
    tp3_val: Optional[float] = None
    if tp3_raw is not None and float(tp3_raw) > 0:
        cand_tp3 = float(tp3_raw)
        if (direction == "LONG" and cand_tp3 >= float(t2_d)) or (direction == "SHORT" and cand_tp3 <= float(t2_d)):
            tp3_val = cand_tp3

    now = _now_iso()
    alert_id = uuid.uuid4().hex[:10]
    sig_id = str(payload.get("signal_id") or "").strip() or make_signal_id(
        symbol, timeframe, direction, entry, sl, tp1, payload.get("last_candle_ts") or ""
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
        "entry": entry,
        "entry_fill_price": fill_px,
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
        "regime_at_entry": regime_at_entry,
        "quality_score": quality_score,
        "net_rr_at_entry": net_rr_at_entry,
        "auto_log_feedback": auto_log_feedback,
        "feedback_logged_id": None,
        "feedback_status": "PENDING_CLOSE",
        "scaled_out_pct": scaled_out_pct,
        "remaining_pct": 100,
        "realized_tp1_pts": None,
        "sl_mode": sl_mode,
        "sl_basis": sl_basis,
        "cost_be_offset": cost_be_offset,
        "leverage": liq_info["leverage"],
        "margin_mode": liq_info["margin_mode"],
        "mmr": liq_info["mmr"],
        "est_liq_price": liq_info["est_liq_price"],
        "max_safe_leverage": liq_info["max_safe_leverage"],
        "liq_status": liq_info["liq_status"],
        "fee_pct_on_margin": liq_info["fee_pct_on_margin"],
        "expires_at": payload.get("expires_at"),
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
        for existing in alerts:
            if str(existing.get("status") or "") not in open_statuses:
                continue
            if str(existing.get("symbol") or "").strip().upper() != symbol:
                continue
            if str(existing.get("direction") or "").strip().upper() != direction:
                continue
            if str(existing.get("timeframe") or "").strip().lower() != timeframe:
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
                raise ValueError(
                    f"DUPLICATE_OPEN_ALERT: {symbol} {direction} ({timeframe}) already open "
                    f"@ {_fmt_px(ex_entry)} / SL {_fmt_px(ex_sl)} (id {existing.get('id')}, status {existing.get('status')})."
                )
        alerts.insert(0, alert)
        _save_alerts(alerts)
    return alert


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

    def _emit(ev_type: str, px: float, msg: str) -> None:
        # Idempotency guard: skip exact duplicate (type, price, timestamp) events
        for existing in (alert.get("events") or []):
            if existing.get("type") == ev_type and existing.get("timestamp") == ts and float(existing.get("price") or 0) == float(px):
                return
        ev = {"type": ev_type, "price": px, "message": msg, "timestamp": ts}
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

    if st == "PENDING":
        if eff_low <= entry <= eff_high:
            alert["status"] = "ACTIVE"
            st = "ACTIVE"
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
            _emit("LIQUIDATED", est_liq, f"{sym} LIQUIDATED @ approx {_fmt_px(est_liq)} ({alert.get('leverage', 1):g}x ISO, {alert['points_booked']:+} pts, paper)")
        elif sl_hit:
            alert["status"] = "SL_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(cur_sl)
            _emit("SL_HIT", cur_sl, f"{sym} SL hit @ {_fmt_px(cur_sl)} ({alert['points_booked']:+} pts, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(tp2)
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif tp1_hit:
            alert["status"] = "TP1_HIT"
            # Move SL to true breakeven (+ optional cost offset), never loosens
            target_be = (entry + be_offset) if d == "LONG" else max(0.000001, entry - be_offset)
            new_sl = max(cur_sl, target_be) if d == "LONG" else min(cur_sl, target_be)
            alert["current_sl"] = new_sl
            alert["breakeven_active"] = True
            tp1_pts = _pts(tp1)
            if scale_pct > 0:
                alert["realized_tp1_pts"] = tp1_pts
                alert["remaining_pct"] = 100 - scale_pct
                booked = float((to_decimal(tp1_pts) * to_decimal(scale_pct) / Decimal("100")).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))
                alert["points_booked"] = booked
                _emit("TP1_HIT", tp1, f"{sym} TP1 hit @ {_fmt_px(tp1)}! Scaled {scale_pct}% (+{_fmt_px(booked)} pts), SL → BE {_fmt_px(new_sl)}.")
            else:
                alert["points_booked"] = tp1_pts
                _emit("TP1_HIT", tp1, f"{sym} TP1 hit @ {_fmt_px(tp1)}! SL moved to breakeven {_fmt_px(new_sl)} — keep trailing.")
        elif is_expired:
            alert["status"] = "EXPIRED"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _pts(float(close))
            _emit("EXPIRED", float(close), f"{sym} {d} active alert expired @ {_fmt_px(float(close))} ({alert['points_booked']:+} pts, paper)")

    elif st == "TP1_HIT":
        sl_hit = (eff_low <= cur_sl) if d == "LONG" else (eff_high >= cur_sl)
        tp2_hit = (eff_high >= tp2) if d == "LONG" else (eff_low <= tp2)
        if sl_hit:
            alert["status"] = "BE_TRAIL_EXIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _blended_pts(cur_sl)
            _emit("BE_TRAIL_EXIT", cur_sl, f"{sym} trailing/BE SL hit @ {_fmt_px(cur_sl)} ({alert['points_booked']:+} pts locked, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _blended_pts(tp2)
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif is_expired:
            alert["status"] = "EXPIRED"
            alert["remaining_pct"] = 0
            alert["points_booked"] = _blended_pts(float(close))
            _emit("EXPIRED", float(close), f"{sym} {d} TP1 runner expired @ {_fmt_px(float(close))} ({alert['points_booked']:+} pts, paper)")
        elif use_atr > 0 or ema20 is not None or swing_stop is not None:
            tsm = TrailingStopManager.__new__(TrailingStopManager)
            tsm.trailing_atr_mult = 2.0
            tsm.breakeven_threshold = 1.0
            tsm._states = {}
            tsm._state_file = "__lifecycle_ephemeral__.json"
            tsm._state_key = "trailing_sl_state:__lifecycle_ephemeral__.json"
            tsm._save_state = lambda: None  # keep ephemeral in-memory only
            tsm.register(1, d, entry=entry, sl=cur_sl, atr=use_atr, trail_mode=sl_mode)
            trailed = tsm.update(1, d, current_high=high, current_low=low, atr=use_atr, target=tp2, ema20=ema20, swing_stop=swing_stop)
            if trailed is not None:
                tightened = max(cur_sl, trailed) if d == "LONG" else min(cur_sl, trailed)
                if (d == "LONG" and tightened > cur_sl) or (d == "SHORT" and tightened < cur_sl):
                    alert["current_sl"] = round(float(tightened), 6)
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
    total_cost_r_dec = Decimal("0")
    net_cost_samples = 0
    high_cost_trades = 0
    cost_sources_seen: set[str] = set()
    r_samples = 0
    wins_all = 0
    losses_all = 0
    gross_win_r_all = Decimal("0")
    gross_loss_r_all = Decimal("0")
    net_win_r_all = Decimal("0")
    net_loss_r_all = Decimal("0")
    total_fee_drag_r = 0.0
    fee_drag_samples = 0
    by_strategy: Dict[str, Dict[str, Any]] = {}
    enriched: List[Dict[str, Any]] = []
    for raw_a in alerts:
        a = dict(raw_a)
        risk_a = abs(float(a.get("entry") or 0) - float(a.get("original_sl") or 0))
        be_off_a = float(a.get("cost_be_offset") or 0.0)
        if risk_a > 0 and be_off_a > 0:
            total_fee_drag_r += be_off_a / risk_a
            fee_drag_samples += 1
        cost_r_d, cost_src, rt_bps = _resolve_alert_cost_r(a)
        a["cost_r"] = round(float(cost_r_d), 3) if cost_r_d is not None else None
        a["cost_source"] = cost_src
        a["cost_bps_used"] = rt_bps
        a["high_cost_flag"] = bool(cost_r_d is not None and cost_r_d > Decimal("0.2"))
        r_mult_val: Optional[float] = None
        net_r_row: Optional[float] = None
        if a.get("points_booked") is not None and a.get("status") in ({"TP1_HIT"} | closed_final):
            net_pts += to_decimal(a["points_booked"])
            if risk_a > 0:
                r_exact = to_decimal(a["points_booked"]) / to_decimal(risk_a)
                r_dec = r_exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                r_mult_val = float(r_dec)
                if cost_r_d is not None:
                    net_r_row = float((r_exact - cost_r_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        a["r_multiple"] = r_mult_val
        a["gross_r"] = r_mult_val
        a["net_r_after_cost"] = net_r_row
        enriched.append(a)
        if a.get("status") in closed_final and a.get("points_booked") is not None and risk_a > 0:
            r_d = to_decimal(a["points_booked"]) / to_decimal(risk_a)
            net_r += r_d
            r_samples += 1
            if cost_r_d is not None:
                nr_d = r_d - cost_r_d
                net_r_after_cost += nr_d
                total_cost_r_dec += cost_r_d
                net_cost_samples += 1
                cost_sources_seen.add(cost_src)
                if cost_r_d > Decimal("0.2"):
                    high_cost_trades += 1
                if nr_d > 0:
                    net_win_r_all += nr_d
                elif nr_d < 0:
                    net_loss_r_all += abs(nr_d)
            pts = float(a.get("points_booked") or 0)
            if pts > 0:
                wins_all += 1
                gross_win_r_all += r_d
            elif pts < 0:
                losses_all += 1
                gross_loss_r_all += abs(r_d)
            key = str(a.get("strategy_variant") or "MANUAL").upper()
            bucket = by_strategy.setdefault(key, {"trades": 0, "wins": 0, "losses": 0, "sum_r": 0.0, "gross_win_r": 0.0, "gross_loss_r": 0.0})
            r_f = float(r_d)
            bucket["trades"] += 1
            bucket["sum_r"] += r_f
            if pts > 0:
                bucket["wins"] += 1
                bucket["gross_win_r"] += r_f
            elif pts < 0:
                bucket["losses"] += 1
                bucket["gross_loss_r"] += abs(r_f)

    sliced = enriched[: max(1, min(50, int(limit or 25)))]
    scorecard: Dict[str, Dict[str, Any]] = {}
    for key, b in by_strategy.items():
        n_tr = b["trades"]
        pf = (b["gross_win_r"] / b["gross_loss_r"]) if b["gross_loss_r"] > 0 else None
        scorecard[key] = {
            "trades": n_tr,
            "wins": b["wins"],
            "losses": b["losses"],
            "win_rate_pct": round((b["wins"] / n_tr) * 100.0, 1) if n_tr else 0.0,
            "avg_r": round(b["sum_r"] / n_tr, 3) if n_tr else 0.0,
            "profit_factor": round(pf, 2) if pf is not None else None,
            "sample_ok": n_tr >= 30,
        }
    pf_all = float((gross_win_r_all / gross_loss_r_all).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if gross_loss_r_all > 0 else None
    net_pf_all = float((net_win_r_all / net_loss_r_all).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_loss_r_all > 0 else None
    gross_r_out = float(net_r.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if r_samples else None
    cost_model_label = (
        "RECORDED_OFFSET" if cost_sources_seen == {"RECORDED_OFFSET"}
        else ("MARKET_DEFAULT" if cost_sources_seen == {"MARKET_DEFAULT"} else ("MIXED" if cost_sources_seen else "UNAVAILABLE"))
    )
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
            "manual_exit": manual_cnt,
            "cancelled": cancel_cnt,
            "expired": exp_cnt,
            "closed": closed_cnt,
            "closed_r_trades": r_samples,
            "net_r_booked": gross_r_out,
            "gross_r_booked": gross_r_out,
            "total_cost_r": float(total_cost_r_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "avg_cost_r": float((total_cost_r_dec / to_decimal(net_cost_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "net_r_after_cost_booked": float(net_r_after_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "avg_net_r_after_cost": float((net_r_after_cost / to_decimal(net_cost_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if net_cost_samples else None,
            "high_cost_trades": high_cost_trades,
            "cost_model_source": cost_model_label,
            "avg_r": float((net_r / to_decimal(r_samples)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if r_samples else None,
            "win_rate_pct": round((wins_all / r_samples) * 100.0, 1) if r_samples else None,
            "profit_factor": pf_all,
            "net_profit_factor": net_pf_all,
            "net_points_booked": float(net_pts.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            "avg_fee_drag_r": round(total_fee_drag_r / fee_drag_samples, 3) if fee_drag_samples else None,
            "by_strategy": scorecard,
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
    if st == "PENDING":
        alert["status"] = "CANCELLED"
        alert["remaining_pct"] = 0
        alert["points_booked"] = 0.0
        alert["updated_at"] = ts
        alert["events"].append({
            "type": "CANCELLED",
            "price": float(alert["entry"]),
            "message": f"{sym} {d} pending setup cancelled before entry (paper).",
            "timestamp": ts,
        })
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
        alert["events"].append({
            "type": "MANUAL_EXIT",
            "price": px,
            "message": f"{sym} {d} closed manually @ {_fmt_px(px)} ({pts:+} pts, {clean_reason}, paper).",
            "timestamp": ts,
        })
        _maybe_log_closed_alert_to_feedback(alert)
        _maybe_auto_import_alert_to_journal(alert)

    with _LOCK:
        alerts = _load_alerts()
        for i, a in enumerate(alerts):
            if a.get("id") == alert_id:
                alerts[i] = alert
                break
        _save_alerts(alerts)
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
    alert["events"].append({
        "type": "SL_MOVED_BE",
        "price": alert["current_sl"],
        "message": f"{alert.get('symbol', '')} SL moved manually to fee-adjusted BE {_fmt_px(alert['current_sl'])} (paper).",
        "timestamp": ts,
    })
    with _LOCK:
        alerts = _load_alerts()
        for i, a in enumerate(alerts):
            if a.get("id") == alert_id:
                alerts[i] = alert
                break
        _save_alerts(alerts)
    return alert, "OK"


def get_paper_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        for a in _load_alerts():
            if a.get("id") == alert_id:
                return a
    return None


def fetch_crypto_completed_bars_for_replay(
    symbol: str,
    timeframe: str = "15m",
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Fetch chronological COMPLETED Binance Spot bars for missed-bar replay (keyless).

    Always drops the trailing still-forming candle and enforces `close_ms <= now_ms`.
    Returns `[]` on error (never fabricates bars).
    """
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    sym = str(symbol or "").upper().replace("/", "").replace("-", "").strip()
    if not sym.endswith("USDT"):
        sym = f"{sym}USDT"
    tf = str(timeframe or "15m").strip().lower()
    if tf not in ("1m", "5m", "15m", "30m", "1h", "4h", "1d"):
        tf = "15m"
    req_limit = min(max(int(limit) + 1, 3), 200)
    try:
        raw = fetch_binance_spot_json(
            f"/api/v3/klines?symbol={sym}&interval={tf}&limit={req_limit}",
            timeout=6.0,
            log=logger,
            context_label="lifecycle_replay",
        )
        if not isinstance(raw, list) or len(raw) < 2:
            return []
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        closed = raw[:-1]  # always drop trailing forming bar
        parsed: List[Dict[str, Any]] = []
        trs: List[float] = []
        prev_c: Optional[float] = None
        for row in closed:
            if not isinstance(row, (list, tuple)) or len(row) < 7:
                continue
            try:
                open_ms = int(row[0])
                hi = float(row[2])
                lo = float(row[3])
                cl = float(row[4])
                close_ms = int(row[6])
            except (TypeError, ValueError):
                continue
            if close_ms > now_ms or hi < lo or cl <= 0:
                continue
            if prev_c is not None:
                trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
            prev_c = cl
            atr_val = (sum(trs[-14:]) / min(len(trs), 14)) if trs else 0.0
            parsed.append({
                "open_ms": open_ms,
                "close_ms": close_ms,
                "high": hi,
                "low": lo,
                "close": cl,
                "atr": float(atr_val),
            })
        return parsed
    except Exception as exc:
        logger.debug("[SignalLifecycle] Binance replay fetch failed for %s (%s): %s", sym, tf, exc)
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
) -> Optional[Tuple[float, float, float, float]]:
    """Fetch latest COMPLETED OHLC+ATR bar for any of the 6 market terminals (keyless, zero mock)."""
    bucket = normalize_market_bucket(market, symbol=symbol)
    if bucket == "CRYPTO":
        return fetch_latest_crypto_bar(symbol, timeframe)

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


def _maybe_log_closed_alert_to_feedback(alert: Dict[str, Any]) -> None:
    """Persist closed paper alert outcome to TradeOutcomeLogger, bucketed by market terminal."""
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
        h, l, c, atr = bar_override
        updated, new_events = evaluate_alert_candle(alert, high=h, low=l, close=c, atr=atr)
        if new_events:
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
    replay_bars: Optional[List[Dict[str, Any]]] = None
    if bars_override is not None:
        replay_bars = list(bars_override)
    elif bucket == "CRYPTO":
        replay_bars = fetch_crypto_completed_bars_for_replay(
            alert.get("symbol", ""),
            alert.get("timeframe", "15m"),
            limit=100,
        )

    if replay_bars is not None:
        if not replay_bars:
            return alert, []
        min_open_ms, min_close_ms_excl = _replay_start_cursor(alert)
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
        for b in pending_bars:
            c_ms = int(b.get("close_ms") or 0)
            bar_ts_iso = datetime.fromtimestamp(c_ms / 1000.0, tz=timezone.utc).isoformat() if c_ms > 0 else None
            updated, nev = evaluate_alert_candle(
                updated,
                high=float(b["high"]),
                low=float(b["low"]),
                close=float(b["close"]),
                atr=float(b.get("atr") or 0.0),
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
        if all_new_events or updated.get("last_checked_bar_close_ms") != alert.get("last_checked_bar_close_ms"):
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

    bar = fetch_latest_market_bar(
        alert.get("symbol", ""),
        alert.get("timeframe", "5m"),
        alert.get("market", "CRYPTO"),
    )
    if bar is None:
        return alert, []

    h, l, c, atr = bar
    updated, new_events = evaluate_alert_candle(alert, high=h, low=l, close=c, atr=atr)
    if new_events:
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
