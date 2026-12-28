"""
Shadow Account Replay (Counterfactual Discipline & Habit-Leak Diagnostic).

Inspired by HKUDS/Vibe-Trading `/journal` + `/shadow` replay pattern.
Strictly read-only diagnostic — never modifies trades or claims guaranteed future edge.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


_HIGH_COST_R = 0.20
_CLOSED_ALERT_STATUSES = frozenset({"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"})


def build_shadow_replay_report(
    journal_entries: Optional[List[Dict[str, Any]]] = None,
    paper_alerts: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Compare actual closed paper/journal outcomes against disciplined filter rules:
      - Skip `cost_R > 0.20` setups
      - Skip `15m` timeframe entries
      - Skip entries flagged `EVENT_RISK_SKIP`
    Reports exact realized deltas and mistake/habit leak attribution.
    """
    j_rows = list(journal_entries or [])
    p_rows = list(paper_alerts or [])

    # 1. Closed Paper Lifecycle alerts (R-unit analysis)
    actual_r = 0.0
    disciplined_r = 0.0
    actual_n = 0
    disciplined_n = 0
    filtered_cost_r = 0.0
    filtered_cost_n = 0
    filtered_15m_r = 0.0
    filtered_15m_n = 0
    filtered_event_r = 0.0
    filtered_event_n = 0
    liq_count = 0

    for a in p_rows:
        st = str(a.get("status") or "").upper()
        if st not in _CLOSED_ALERT_STATUSES:
            continue
        r_val = a.get("r_multiple")
        if r_val is None:
            pts = a.get("points_booked")
            entry = float(a.get("entry") or 0.0)
            orig_sl = float(a.get("original_sl") or 0.0)
            risk = abs(entry - orig_sl)
            if pts is None or risk <= 0:
                continue
            r_val = float(pts) / risk
        else:
            r_val = float(r_val)

        actual_n += 1
        actual_r += r_val
        if st == "LIQUIDATED":
            liq_count += 1

        entry = float(a.get("entry") or 0.0)
        orig_sl = float(a.get("original_sl") or 0.0)
        risk = abs(entry - orig_sl)
        be_off = float(a.get("cost_be_offset") or 0.0)
        cost_r = (be_off / risk) if (risk > 0 and be_off > 0) else 0.0
        tf = str(a.get("timeframe") or "1h").lower()
        ev_risk = str(a.get("event_risk") or "").upper()

        violated = False
        if cost_r > _HIGH_COST_R:
            filtered_cost_n += 1
            filtered_cost_r += r_val
            violated = True
        if tf == "15m":
            filtered_15m_n += 1
            filtered_15m_r += r_val
            violated = True
        if ev_risk == "EVENT_RISK_SKIP":
            filtered_event_n += 1
            filtered_event_r += r_val
            violated = True

        if not violated:
            disciplined_n += 1
            disciplined_r += r_val

    # 2. Manual journal INR habit/mistake attribution
    by_mistake: Dict[str, Dict[str, Any]] = {}
    by_habit: Dict[str, Dict[str, Any]] = {}
    total_journal_pnl = 0.0
    total_journal_fees = 0.0
    j_count = 0
    for e in j_rows:
        pnl = float(e.get("net_pnl_inr") if e.get("net_pnl_inr") is not None else (e.get("pnl_inr") or 0.0))
        fees = float(e.get("fees_inr") or 0.0) + float(e.get("slippage_inr") or 0.0)
        total_journal_pnl += pnl
        total_journal_fees += fees
        j_count += 1
        mk = str(e.get("mistake_tag") or "NONE").upper()
        hb = str(e.get("habit_tag") or "DISCIPLINED").upper()
        mb = by_mistake.setdefault(mk, {"trades": 0, "net_pnl_inr": 0.0})
        mb["trades"] += 1
        mb["net_pnl_inr"] = round(mb["net_pnl_inr"] + pnl, 2)
        hbb = by_habit.setdefault(hb, {"trades": 0, "net_pnl_inr": 0.0})
        hbb["trades"] += 1
        hbb["net_pnl_inr"] = round(hbb["net_pnl_inr"] + pnl, 2)

    mistake_list = sorted(
        [{"tag": k, **v} for k, v in by_mistake.items() if k != "NONE"],
        key=lambda x: x["net_pnl_inr"],
    )
    habit_list = sorted(
        [{"tag": k, **v} for k, v in by_habit.items()],
        key=lambda x: x["net_pnl_inr"],
    )

    return {
        "status": "OK" if (actual_n > 0 or j_count > 0) else "EMPTY",
        "paper_alerts_replay": {
            "actual_trades": actual_n,
            "actual_net_r": round(actual_r, 2),
            "disciplined_trades": disciplined_n,
            "disciplined_net_r": round(disciplined_r, 2),
            "delta_r_saved": round(disciplined_r - actual_r, 2),
            "liquidated_count": liq_count,
            "rules_filtered": {
                "high_cost_r": {"trades": filtered_cost_n, "net_r": round(filtered_cost_r, 2), "threshold": _HIGH_COST_R},
                "tf_15m": {"trades": filtered_15m_n, "net_r": round(filtered_15m_r, 2)},
                "event_risk_skip": {"trades": filtered_event_n, "net_r": round(filtered_event_r, 2)},
            },
        },
        "journal_habits": {
            "trades": j_count,
            "net_pnl_inr": round(total_journal_pnl, 2),
            "total_costs_inr": round(total_journal_fees, 2),
            "mistake_leaks": mistake_list[:6],
            "by_habit": habit_list[:6],
        },
        "note": "Counterfactual paper diagnostic — not guaranteed future edge.",
        "paper_only": True,
    }
