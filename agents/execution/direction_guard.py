"""Shared direction, geometry, breach, and expiry guard for paper trade plans."""
from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional


def normalize_direction(value: Any) -> str:
    """Map direction aliases to LONG or SHORT, else empty string."""
    u = str(value or "").strip().upper()
    if u in ("LONG", "BUY", "BULLISH"):
        return "LONG"
    if u in ("SHORT", "SELL", "BEARISH"):
        return "SHORT"
    return ""


def _pos_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if (math.isfinite(f) and f > 0.0) else None


def _fmt_hash_num(value: float) -> str:
    return f"{float(value):.8f}".rstrip("0").rstrip(".") or "0"


def make_signal_id(
    symbol: Any,
    timeframe: Any,
    direction: Any,
    entry: float,
    sl: float,
    tp1: float,
    candle_ts: Any = "",
) -> str:
    """Deterministic 16-hex SHA-256 id from symbol|tf|dir|entry|sl|tp1|candle_ts."""
    raw = "|".join([
        str(symbol or "").strip().upper(),
        str(timeframe or "").strip().lower(),
        normalize_direction(direction),
        _fmt_hash_num(entry),
        _fmt_hash_num(sl),
        _fmt_hash_num(tp1),
        str(candle_ts or "").strip(),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_iso_ts(value: Any) -> Optional[datetime]:
    """Parse datetime, ISO string, or epoch seconds/ms into UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value) or value <= 0:
            return None
        sec = value / 1000.0 if value > 1e11 else float(value)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def validate_trade_plan(
    direction: Any,
    entry: Any,
    sl: Any,
    tp1: Any,
    tp2: Any = None,
    tp3: Any = None,
    *,
    signal_direction: Any = None,
    current_price: Any = None,
    last_candle_ts: Any = None,
    max_age_sec: Optional[float] = None,
    now_utc: Optional[datetime] = None,
    min_rr: float = 0.0,
    symbol: str = "",
    timeframe: str = "",
) -> Dict[str, Any]:
    """Validate direction alignment, strict TP/SL ordering, positive R:R, SL breach, and expiry."""
    dir_u = normalize_direction(direction)
    if not dir_u:
        return {
            "valid": False,
            "status": "INVALID_TRADE_PLAN",
            "direction": "",
            "reason": f"Invalid direction: {direction!r}. Expected LONG or SHORT.",
            "rr1": None,
            "signal_id": "",
        }

    if signal_direction is not None and str(signal_direction).strip() != "":
        sig_u = normalize_direction(signal_direction)
        if not sig_u or sig_u != dir_u:
            return {
                "valid": False,
                "status": "INVALID_TRADE_PLAN",
                "direction": dir_u,
                "reason": f"Direction mismatch: signal={sig_u or signal_direction} vs plan={dir_u}.",
                "rr1": None,
                "signal_id": "",
            }

    e = _pos_float(entry)
    s = _pos_float(sl)
    t1 = _pos_float(tp1)
    if e is None or s is None or t1 is None:
        return {
            "valid": False,
            "status": "INVALID_TRADE_PLAN",
            "direction": dir_u,
            "reason": "Entry, SL, and TP1 must be finite positive numbers.",
            "rr1": None,
            "signal_id": "",
        }

    t2 = None
    if tp2 is not None and tp2 != "":
        t2 = _pos_float(tp2)
        if t2 is None:
            return {
                "valid": False,
                "status": "INVALID_TRADE_PLAN",
                "direction": dir_u,
                "reason": "TP2 must be a finite positive number.",
                "rr1": None,
                "signal_id": "",
            }

    t3 = None
    if tp3 is not None and tp3 != "":
        t3 = _pos_float(tp3)
        if t3 is None:
            return {
                "valid": False,
                "status": "INVALID_TRADE_PLAN",
                "direction": dir_u,
                "reason": "TP3 must be a finite positive number.",
                "rr1": None,
                "signal_id": "",
            }

    sig_id = make_signal_id(symbol, timeframe, dir_u, e, s, t1, last_candle_ts or "")

    def _fail(status: str, reason: str, rr_val: Optional[float] = None) -> Dict[str, Any]:
        return {
            "valid": False,
            "status": status,
            "direction": dir_u,
            "reason": reason,
            "rr1": rr_val,
            "signal_id": sig_id,
        }

    if dir_u == "LONG":
        if not (s < e < t1):
            return _fail("INVALID_TRADE_PLAN", f"LONG geometry requires SL < Entry < TP1 (got SL={s}, Entry={e}, TP1={t1}).")
        if t2 is not None and not (t1 < t2):
            return _fail("INVALID_TRADE_PLAN", f"LONG geometry requires TP1 < TP2 (got TP1={t1}, TP2={t2}).")
        prev_tp = t2 if t2 is not None else t1
        if t3 is not None and not (prev_tp < t3):
            return _fail("INVALID_TRADE_PLAN", f"LONG geometry requires TP3 > {prev_tp} (got TP3={t3}).")
    else:
        if not (t1 < e < s):
            return _fail("INVALID_TRADE_PLAN", f"SHORT geometry requires TP1 < Entry < SL (got TP1={t1}, Entry={e}, SL={s}).")
        if t2 is not None and not (t2 < t1):
            return _fail("INVALID_TRADE_PLAN", f"SHORT geometry requires TP2 < TP1 (got TP2={t2}, TP1={t1}).")
        prev_tp = t2 if t2 is not None else t1
        if t3 is not None and not (t3 < prev_tp):
            return _fail("INVALID_TRADE_PLAN", f"SHORT geometry requires TP3 < {prev_tp} (got TP3={t3}).")

    risk = abs(e - s)
    reward = abs(t1 - e)
    if risk <= 0.0 or reward <= 0.0:
        return _fail("INVALID_TRADE_PLAN", "Risk and reward must be positive.")

    rr_exact = reward / risk
    rr1 = round(rr_exact, 2)
    if min_rr > 0.0 and rr_exact + 1e-4 < float(min_rr):
        rr_txt = f"{rr_exact:.3f}" if rr1 >= round(float(min_rr), 2) else f"{rr1:.2f}"
        return _fail("INVALID_TRADE_PLAN", f"TP1 Risk:Reward {rr_txt}x is below minimum {float(min_rr):.2f}x.", rr1)

    if current_price is not None and current_price != "":
        cp = _pos_float(current_price)
        if cp is None:
            return _fail("INVALID_TRADE_PLAN", f"Invalid current_price: {current_price!r}.", rr1)
        if (dir_u == "LONG" and cp <= s) or (dir_u == "SHORT" and cp >= s):
            return _fail("SL_HIT", f"Current price {cp} already breached {dir_u} SL {s}.", rr1)

    if max_age_sec is not None and max_age_sec > 0 and last_candle_ts is not None:
        candle_dt = parse_iso_ts(last_candle_ts)
        if candle_dt is not None:
            ref_dt = parse_iso_ts(now_utc) or datetime.now(timezone.utc)
            age_sec = (ref_dt - candle_dt).total_seconds()
            if age_sec > float(max_age_sec):
                return _fail("EXPIRED", f"Signal candle age {int(age_sec)}s exceeds max {int(max_age_sec)}s.", rr1)

    return {
        "valid": True,
        "status": "OK",
        "direction": dir_u,
        "reason": None,
        "rr1": rr1,
        "signal_id": sig_id,
    }
