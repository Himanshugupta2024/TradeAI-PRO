"""
Drawdown Analyzer over Authoritative Equity Ledger Curve.

Never computes drawdown from raw unreconciled capital-seed cliffs.
"""
from __future__ import annotations

from typing import Any, Dict, List


def analyze_drawdown(ledger_curve: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute peak-to-trough drawdown, current drawdown, duration, and underwater series."""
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
            "underwater_curve": [],
        }

    peak = float(ledger_curve[0].get("equity", 0.0) or 0.0)
    peak_ts = str(ledger_curve[0].get("timestamp", "") or "")
    max_dd_inr = 0.0
    max_dd_pct = 0.0
    best_peak_ts = peak_ts
    best_trough_ts = peak_ts
    cur_dd_len = 0
    longest_dd_len = 0
    dd_pcts: List[float] = []
    underwater: List[Dict[str, Any]] = []

    for point in ledger_curve:
        eq = float(point.get("equity", 0.0) or 0.0)
        ts = str(point.get("timestamp", "") or "")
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
        "underwater_curve": underwater,
    }
