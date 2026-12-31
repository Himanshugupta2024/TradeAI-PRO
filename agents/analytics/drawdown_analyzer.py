"""
Drawdown Analyzer over Authoritative Equity Ledger Curve.

Never computes drawdown from raw unreconciled capital-seed cliffs or malformed
equity timestamps (e.g. legacy literal `'3'`). Raw points are preserved intact
by callers and explicitly flagged in `excluded_malformed_points`.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List


def is_valid_equity_timestamp(raw_ts: Any, *, allow_empty_seed: bool = False) -> bool:
    """Return True iff `raw_ts` is a parseable ISO-8601 date/datetime string (or allowed empty seed)."""
    s = str(raw_ts or "").strip()
    if not s:
        return bool(allow_empty_seed)
    if len(s) < 10:
        return False
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return True
    except (TypeError, ValueError):
        return False


def analyze_drawdown(ledger_curve: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute peak-to-trough drawdown, excluding malformed-timestamp points while flagging them."""
    if not ledger_curve:
        return {
            "max_drawdown_inr": 0.0,
            "max_drawdown_pct": 0.0,
            "current_drawdown_inr": 0.0,
            "current_drawdown_pct": 0.0,
            "avg_drawdown_pct": 0.0,
            "peak_equity": 0.0,
            "peak_timestamp": "",
            "trough_timestamp": "",
            "longest_dd_trades": 0,
            "excluded_malformed_count": 0,
            "excluded_malformed_points": [],
            "underwater_curve": [],
        }

    valid_points: List[Dict[str, Any]] = []
    malformed_points: List[Dict[str, Any]] = []
    for idx, point in enumerate(ledger_curve):
        raw_ts = point.get("timestamp") if "timestamp" in point else point.get("time")
        ev = str(point.get("event_type", "") or "")
        is_seed = (idx == 0 and ev == "INITIAL_CAPITAL")
        if is_valid_equity_timestamp(raw_ts, allow_empty_seed=is_seed):
            valid_points.append(point)
        else:
            malformed_points.append({
                "index": idx,
                "raw_timestamp": raw_ts,
                "equity": round(float(point.get("equity", 0.0) or 0.0), 2),
                "reason": "MALFORMED_TIMESTAMP",
            })

    if not valid_points:
        return {
            "max_drawdown_inr": 0.0,
            "max_drawdown_pct": 0.0,
            "current_drawdown_inr": 0.0,
            "current_drawdown_pct": 0.0,
            "avg_drawdown_pct": 0.0,
            "peak_equity": 0.0,
            "peak_timestamp": "",
            "trough_timestamp": "",
            "longest_dd_trades": 0,
            "excluded_malformed_count": len(malformed_points),
            "excluded_malformed_points": malformed_points,
            "underwater_curve": [],
        }

    first_ts = valid_points[0].get("timestamp") if "timestamp" in valid_points[0] else valid_points[0].get("time")
    peak = float(valid_points[0].get("equity", 0.0) or 0.0)
    peak_ts = str(first_ts or "")
    max_dd_inr = 0.0
    max_dd_pct = 0.0
    best_peak_ts = peak_ts
    best_trough_ts = peak_ts
    cur_dd_len = 0
    longest_dd_len = 0
    dd_pcts: List[float] = []
    underwater: List[Dict[str, Any]] = []

    for point in valid_points:
        eq = float(point.get("equity", 0.0) or 0.0)
        ts = str((point.get("timestamp") if "timestamp" in point else point.get("time")) or "")
        ev = str(point.get("event_type", "") or "")

        if eq >= peak:
            peak = eq
            peak_ts = ts
            cur_dd_len = 0
            dd_inr = 0.0
            dd_pct = 0.0
        else:
            dd_inr = peak - eq
            dd_pct = (dd_inr / peak) * 100.0 if peak > 0 else 0.0
            if ev == "TRADE_CLOSE":
                cur_dd_len += 1
                if cur_dd_len > longest_dd_len:
                    longest_dd_len = cur_dd_len
            if dd_inr > max_dd_inr:
                max_dd_inr = dd_inr
                best_peak_ts = peak_ts
                best_trough_ts = ts
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

        dd_pcts.append(round(dd_pct, 4))
        underwater.append({
            "timestamp": ts,
            "equity": round(eq, 2),
            "peak_equity": round(peak, 2),
            "drawdown_inr": round(dd_inr, 2),
            "drawdown_pct": round(-dd_pct, 4) if dd_pct > 0 else 0.0,
        })

    last = underwater[-1]
    nonzero_dds = [x for x in dd_pcts if x > 0]
    avg_dd_pct = sum(nonzero_dds) / len(nonzero_dds) if nonzero_dds else 0.0

    return {
        "max_drawdown_inr": round(max_dd_inr, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "current_drawdown_inr": round(last["drawdown_inr"], 2),
        "current_drawdown_pct": round(abs(last["drawdown_pct"]), 2),
        "avg_drawdown_pct": round(avg_dd_pct, 2),
        "peak_equity": round(peak, 2),
        "peak_timestamp": best_peak_ts,
        "trough_timestamp": best_trough_ts,
        "longest_dd_trades": longest_dd_len,
        "excluded_malformed_count": len(malformed_points),
        "excluded_malformed_points": malformed_points,
        "underwater_curve": underwater,
    }
