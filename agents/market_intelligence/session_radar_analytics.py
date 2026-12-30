"""
TradeAI PRO — Session Radar Performance Lab Analytics (Read-Only, Paper-Only).
==============================================================================
Computes honest risk-adjusted metrics, breakdowns, rejection attribution, and
chronological walk-forward split over tracked `SESSION_RADAR` alerts without
fabricating curves, probabilities, or deleting legacy unreliable records.
"""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence

from agents.analytics.sample_quality import classify_sample_tier


def _safe_float(val: Any) -> Optional[float]:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return n


def _safe_pf(wins: Decimal, losses: Decimal) -> Optional[float]:
    if losses <= 0:
        return None
    return float((wins / losses).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _max_dd_r(series: List[float]) -> float:
    cum = 0.0
    peak = 0.0
    mdd = 0.0
    for val in series:
        cum += val
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > mdd:
            mdd = dd
    return round(mdd, 2)


def _summarize_group(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "win_rate_pct": None,
            "net_win_rate_pct": None,
            "profit_factor": None,
            "net_profit_factor": None,
            "avg_r": None,
            "expectancy_r_gross": None,
            "expectancy_r_fee_net": None,
            "expectancy_r_full_net": None,
            "max_drawdown_r": 0.0,
            "sample_tier": classify_sample_tier(0),
            "sample_ok": False,
        }
    g_vals = [float(r["gross_r"]) for r in rows]
    f_vals = [float(r["fee_net_r"]) for r in rows if r["fee_net_r"] is not None]
    fn_vals = [float(r["full_net_r"]) for r in rows if r["full_net_r"] is not None]

    g_wins = sum(1 for v in g_vals if v > 0)
    g_win_sum = sum((Decimal(str(v)) for v in g_vals if v > 0), Decimal("0"))
    g_loss_sum = sum((Decimal(str(abs(v))) for v in g_vals if v < 0), Decimal("0"))

    fn_wins = sum(1 for v in fn_vals if v > 0)
    fn_win_sum = sum((Decimal(str(v)) for v in fn_vals if v > 0), Decimal("0"))
    fn_loss_sum = sum((Decimal(str(abs(v))) for v in fn_vals if v < 0), Decimal("0"))

    avg_g = round(sum(g_vals) / n, 3)
    avg_f = round(sum(f_vals) / len(f_vals), 3) if f_vals else None
    avg_fn = round(sum(fn_vals) / len(fn_vals), 3) if fn_vals else None

    return {
        "trades": n,
        "win_rate_pct": round((g_wins / n) * 100.0, 1),
        "net_win_rate_pct": round((fn_wins / len(fn_vals)) * 100.0, 1) if fn_vals else None,
        "profit_factor": _safe_pf(g_win_sum, g_loss_sum),
        "net_profit_factor": _safe_pf(fn_win_sum, fn_loss_sum) if fn_vals else None,
        "avg_r": avg_g,
        "expectancy_r_gross": avg_g,
        "expectancy_r_fee_net": avg_f,
        "expectancy_r_full_net": avg_fn,
        "max_drawdown_r": _max_dd_r(fn_vals if len(fn_vals) == n else g_vals),
        "sample_tier": classify_sample_tier(n),
        "sample_ok": n >= 30,
    }


def _breakdown(rows: List[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        k = str(r.get(key) or "UNKNOWN").upper()
        buckets.setdefault(k, []).append(r)
    return {k: _summarize_group(v) for k, v in sorted(buckets.items())}


def build_session_radar_analytics(
    alerts: Sequence[Dict[str, Any]],
    *,
    audit_entries: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute read-only Session Radar analytics over reliable closed alerts + scan audit trail."""
    closed_final = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT"}
    radar_total = 0
    open_count = 0
    expired_count = 0
    cancelled_count = 0
    excluded_unreliable = 0
    usable_rows: List[Dict[str, Any]] = []

    for a in alerts or ():
        if not isinstance(a, dict):
            continue
        if str(a.get("strategy_variant") or "").strip().upper() != "SESSION_RADAR":
            continue
        radar_total += 1
        st = str(a.get("status") or "").strip().upper()
        if st in ("PENDING", "ACTIVE", "TP1_HIT"):
            open_count += 1
            continue
        if st == "EXPIRED":
            expired_count += 1
            continue
        if st == "CANCELLED":
            cancelled_count += 1
            continue
        if st not in closed_final:
            continue
        if a.get("result_reliable") is False:
            excluded_unreliable += 1
            continue

        entry = _safe_float(a.get("entry"))
        orig_sl = _safe_float(a.get("original_sl") or a.get("current_sl"))
        pts = _safe_float(a.get("points_booked"))
        if entry is None or orig_sl is None or pts is None:
            continue
        risk = abs(entry - orig_sl)
        if risk <= 0:
            continue
        gross_r = pts / risk
        cost_r = _safe_float(a.get("cost_r"))
        full_cost_r = _safe_float(a.get("full_cost_r"))
        usable_rows.append({
            "created_at": str(a.get("created_at") or a.get("updated_at") or ""),
            "market": str(a.get("market") or "UNKNOWN").upper(),
            "timeframe": str(a.get("timeframe") or "UNKNOWN").lower(),
            "session_status": str(a.get("session_status") or "UNKNOWN").upper(),
            "regime": str(a.get("regime_at_entry") or "UNKNOWN").upper(),
            "strategy_version": str(a.get("strategy_version") or "sr-v1-legacy"),
            "gross_r": gross_r,
            "fee_net_r": (gross_r - cost_r) if cost_r is not None else None,
            "full_net_r": (gross_r - full_cost_r) if full_cost_r is not None else None,
        })

    usable_rows.sort(key=lambda r: r["created_at"])
    overall = _summarize_group(usable_rows)

    # Rejection attribution from scan audit trail
    blocker_counter: Counter[str] = Counter()
    for ent in audit_entries or ():
        if not isinstance(ent, dict):
            continue
        bc = ent.get("blocker_counts")
        if isinstance(bc, dict):
            for code, cnt in bc.items():
                try:
                    blocker_counter[str(code)] += int(cnt or 0)
                except (TypeError, ValueError):
                    continue
    top_blockers = [
        {"reason": code, "count": cnt}
        for code, cnt in blocker_counter.most_common(12)
    ]

    # Honest chronological walk-forward split (70% in-sample / 30% out-of-sample)
    if len(usable_rows) < 30:
        walk_forward: Dict[str, Any] = {
            "status": "INSUFFICIENT_SAMPLE",
            "required": 30,
            "available": len(usable_rows),
            "in_sample": None,
            "out_of_sample": None,
        }
    else:
        split_idx = int(len(usable_rows) * 0.7)
        walk_forward = {
            "status": "OK",
            "split_ratio": "70/30",
            "in_sample": _summarize_group(usable_rows[:split_idx]),
            "out_of_sample": _summarize_group(usable_rows[split_idx:]),
        }

    return {
        "status": "ok",
        "paper_only": True,
        "score_is_calibrated_probability": False,
        "total_alerts_scanned": len(alerts or ()),
        "radar_alerts_count": radar_total,
        "open_count": open_count,
        "expired_count": expired_count,
        "cancelled_count": cancelled_count,
        "excluded_unreliable_legacy_count": excluded_unreliable,
        "overall": overall,
        "by_market": _breakdown(usable_rows, "market"),
        "by_timeframe": _breakdown(usable_rows, "timeframe"),
        "by_session": _breakdown(usable_rows, "session_status"),
        "by_regime": _breakdown(usable_rows, "regime"),
        "by_strategy_version": _breakdown(usable_rows, "strategy_version"),
        "top_blockers": top_blockers,
        "walk_forward": walk_forward,
    }
