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

from agents.execution.currency import to_decimal
from agents.execution.trailing_sl import TrailingStopManager
from db.runtime_state import get_runtime_state, set_runtime_state

logger = logging.getLogger(__name__)

STATE_KEY = "paper_signal_lifecycle:v1"
MAX_ALERTS = 50
MIN_RR_TP1 = Decimal("1.5")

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
        if t2_d < t1_d:
            raise ValueError("LONG geometry requires TP2 >= TP1.")
    elif direction == "SHORT":
        if not (t1_d < e_d < s_d):
            raise ValueError("SHORT geometry requires TP1 < Entry < SL.")
        t2_d = to_decimal(tp2) if (tp2 is not None and float(tp2) > 0) else max(Decimal("0.000001"), e_d - risk * Decimal("3"))
        if t2_d > t1_d:
            raise ValueError("SHORT geometry requires TP2 <= TP1.")
    else:
        raise ValueError("Direction must be LONG or SHORT.")

    rr1 = (abs(t1_d - e_d) / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rr2 = (abs(t2_d - e_d) / risk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rr1 < MIN_RR_TP1:
        raise ValueError(f"TP1 Risk:Reward {rr1}x is below minimum {MIN_RR_TP1}x guardrail.")
    return t2_d, rr1, rr2, risk


def track_paper_signal(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Register a validated paper setup into the TP1/TP2 + trailing-SL lifecycle tracker."""
    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("Symbol is required.")
    market = str(payload.get("market") or "CRYPTO").strip().upper()
    direction = str(payload.get("direction") or "LONG").strip().upper()
    timeframe = str(payload.get("timeframe") or "15m").strip().lower()
    entry = float(payload["entry"])
    sl = float(payload["sl"])
    tp1 = float(payload["tp1"])
    tp2_raw = payload.get("tp2")
    atr = float(payload["atr"]) if payload.get("atr") is not None else 0.0

    t2_d, rr1, rr2, _ = _validate_geometry(direction, entry, sl, tp1, float(tp2_raw) if tp2_raw else None)

    now = _now_iso()
    alert_id = uuid.uuid4().hex[:10]
    alert: Dict[str, Any] = {
        "id": alert_id,
        "symbol": symbol,
        "market": market,
        "direction": direction,
        "timeframe": timeframe,
        "entry": entry,
        "original_sl": sl,
        "current_sl": sl,
        "tp1": tp1,
        "tp2": float(t2_d),
        "atr": max(0.0, atr),
        "rr_tp1": float(rr1),
        "rr_tp2": float(rr2),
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
    ts_iso: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Advance one alert against a candle with conservative SL-first ordering.
    Returns `(updated_alert, newly_added_events)`.
    """
    st = str(alert.get("status") or "PENDING")
    if st in ("TP2_HIT", "SL_HIT", "BE_TRAIL_EXIT"):
        return alert, []

    ts = ts_iso or _now_iso()
    d = str(alert.get("direction") or "LONG").upper()
    entry = float(alert["entry"])
    cur_sl = float(alert["current_sl"])
    tp1 = float(alert["tp1"])
    tp2 = float(alert["tp2"])
    use_atr = float(atr if (atr is not None and atr > 0) else (alert.get("atr") or 0.0))
    sym = str(alert.get("symbol") or "")
    new_events: List[Dict[str, Any]] = []

    def _emit(ev_type: str, px: float, msg: str) -> None:
        ev = {"type": ev_type, "price": px, "message": msg, "timestamp": ts}
        alert.setdefault("events", []).append(ev)
        new_events.append(ev)

    def _pts(exit_px: float) -> float:
        delta = (to_decimal(exit_px) - to_decimal(entry)) if d == "LONG" else (to_decimal(entry) - to_decimal(exit_px))
        return float(delta.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP))

    if st == "PENDING":
        if low <= entry <= high:
            alert["status"] = "ACTIVE"
            st = "ACTIVE"
            _emit("ENTRY_TRIGGERED", entry, f"{sym} {d} Entry triggered @ {_fmt_px(entry)} (paper)")

    if st == "ACTIVE":
        sl_hit = (low <= cur_sl) if d == "LONG" else (high >= cur_sl)
        tp2_hit = (high >= tp2) if d == "LONG" else (low <= tp2)
        tp1_hit = (high >= tp1) if d == "LONG" else (low <= tp1)

        # Conservative SL-first resolution on same-candle overlap
        if sl_hit:
            alert["status"] = "SL_HIT"
            alert["points_booked"] = _pts(cur_sl)
            _emit("SL_HIT", cur_sl, f"{sym} SL hit @ {_fmt_px(cur_sl)} ({alert['points_booked']:+} pts, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["points_booked"] = _pts(tp2)
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif tp1_hit:
            alert["status"] = "TP1_HIT"
            # Move SL to breakeven — never loosens
            new_sl = max(cur_sl, entry) if d == "LONG" else min(cur_sl, entry)
            alert["current_sl"] = new_sl
            alert["breakeven_active"] = True
            alert["points_booked"] = _pts(tp1)
            _emit("TP1_HIT", tp1, f"{sym} TP1 hit @ {_fmt_px(tp1)}! SL moved to breakeven {_fmt_px(new_sl)} — keep trailing.")

    elif st == "TP1_HIT":
        sl_hit = (low <= cur_sl) if d == "LONG" else (high >= cur_sl)
        tp2_hit = (high >= tp2) if d == "LONG" else (low <= tp2)
        if sl_hit:
            alert["status"] = "BE_TRAIL_EXIT"
            alert["points_booked"] = _pts(cur_sl)
            _emit("BE_TRAIL_EXIT", cur_sl, f"{sym} trailing/BE SL hit @ {_fmt_px(cur_sl)} ({alert['points_booked']:+} pts locked, paper)")
        elif tp2_hit:
            alert["status"] = "TP2_HIT"
            alert["points_booked"] = _pts(tp2)
            _emit("TP2_HIT", tp2, f"{sym} TP2 hit @ {_fmt_px(tp2)} (+{_fmt_px(abs(alert['points_booked']))} pts booked, paper)")
        elif use_atr > 0:
            # Optional ATR trail tighten using existing TrailingStopManager rules
            tsm = TrailingStopManager(state_file="__lifecycle_ephemeral__.json")
            tsm._states = {}
            tsm._save_state = lambda: None  # keep ephemeral in-memory only
            tsm.register(1, d, entry=entry, sl=cur_sl, atr=use_atr)
            trailed = tsm.update(1, d, current_high=high, current_low=low, atr=use_atr, target=tp2)
            if trailed is not None:
                tightened = max(cur_sl, trailed) if d == "LONG" else min(cur_sl, trailed)
                if (d == "LONG" and tightened > cur_sl) or (d == "SHORT" and tightened < cur_sl):
                    alert["current_sl"] = round(float(tightened), 6)
                    _emit("SL_TRAILED", alert["current_sl"], f"{sym} SL trailed to {_fmt_px(alert['current_sl'])} (paper)")

    if new_events:
        alert["updated_at"] = ts
    return alert, new_events


def list_paper_alerts(limit: int = 25) -> Dict[str, Any]:
    with _LOCK:
        alerts = _load_alerts()
    sliced = alerts[: max(1, min(50, int(limit or 25)))]
    active_cnt = sum(1 for a in alerts if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT"))
    pending_cnt = sum(1 for a in alerts if a.get("status") == "PENDING")
    tp1_cnt = sum(1 for a in alerts if a.get("status") == "TP1_HIT")
    tp2_cnt = sum(1 for a in alerts if a.get("status") == "TP2_HIT")
    sl_cnt = sum(1 for a in alerts if a.get("status") == "SL_HIT")
    be_cnt = sum(1 for a in alerts if a.get("status") == "BE_TRAIL_EXIT")
    closed_cnt = tp2_cnt + sl_cnt + be_cnt
    net_pts = Decimal("0")
    for a in alerts:
        if a.get("points_booked") is not None and a.get("status") in ("TP1_HIT", "TP2_HIT", "SL_HIT", "BE_TRAIL_EXIT"):
            net_pts += to_decimal(a["points_booked"])
    return {
        "status": "ok",
        "total": len(alerts),
        "active_count": active_cnt,
        "stats": {
            "active": active_cnt,
            "pending": pending_cnt,
            "tp1_open": tp1_cnt,
            "tp2_hit": tp2_cnt,
            "sl_hit": sl_cnt,
            "be_exit": be_cnt,
            "closed": closed_cnt,
            "net_points_booked": float(net_pts.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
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
    """Remove finalized alerts (TP2_HIT, SL_HIT, BE_TRAIL_EXIT) while keeping active ones."""
    closed = {"TP2_HIT", "SL_HIT", "BE_TRAIL_EXIT"}
    with _LOCK:
        alerts = _load_alerts()
        kept = [a for a in alerts if a.get("status") not in closed]
        removed = len(alerts) - len(kept)
        if removed:
            _save_alerts(kept)
    return removed


def get_paper_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        for a in _load_alerts():
            if a.get("id") == alert_id:
                return a
    return None


def fetch_latest_crypto_bar(symbol: str) -> Optional[Tuple[float, float, float, float]]:
    """Fetch latest Binance Spot 5m bar `(high, low, close, atr_approx)` — keyless."""
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    sym = str(symbol or "").upper().replace("/", "")
    if not sym.endswith("USDT"):
        sym = f"{sym}USDT"
    try:
        raw = fetch_binance_spot_json(f"/api/v3/klines?symbol={sym}&interval=5m&limit=16", timeout=5.0, log=logger, context_label="lifecycle")
        if not isinstance(raw, list) or len(raw) < 2:
            return None
        ranges = [float(r[2]) - float(r[3]) for r in raw[:-1] if len(r) >= 5]
        atr = (sum(ranges) / len(ranges)) if ranges else 0.0
        last = raw[-1]
        return float(last[2]), float(last[3]), float(last[4]), float(atr)
    except Exception as exc:
        logger.debug("[SignalLifecycle] Binance bar fetch failed for %s: %s", sym, exc)
        return None


def check_paper_alert(
    alert_id: str,
    *,
    bar_override: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetch latest candle (or use override) and persist any lifecycle transitions."""
    with _LOCK:
        alerts = _load_alerts()
        target_idx = next((i for i, a in enumerate(alerts) if a.get("id") == alert_id), None)
        if target_idx is None:
            return None, []
        alert = dict(alerts[target_idx])
        alert["events"] = list(alert.get("events") or [])

    bar = bar_override if bar_override is not None else fetch_latest_crypto_bar(alert.get("symbol", ""))
    if bar is None:
        return alert, []

    h, l, c, atr = bar
    updated, new_events = evaluate_alert_candle(alert, high=h, low=l, close=c, atr=atr)
    if new_events:
        with _LOCK:
            alerts = _load_alerts()
            for i, a in enumerate(alerts):
                if a.get("id") == alert_id:
                    alerts[i] = updated
                    break
            _save_alerts(alerts)
    return updated, new_events
