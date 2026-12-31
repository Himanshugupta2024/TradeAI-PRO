"""
Shadow Account Replay (Counterfactual Discipline & Habit-Leak Diagnostic).

Inspired by HKUDS/Vibe-Trading `/journal` + `/shadow` replay pattern.
Strictly read-only diagnostic — never modifies trades or claims guaranteed future edge.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from config.market_rules import get_shadow_divergence_rules

_RULES = get_shadow_divergence_rules()
_HIGH_COST_R = float(_RULES.get("max_cost_r", 0.20))
_CLOSED_ALERT_STATUSES = frozenset({"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"})


def _parse_iso_sec(raw: Any) -> Optional[float]:
    if raw is None or not str(raw).strip():
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _tf_seconds(tf: str) -> int:
    return {
        "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
        "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
    }.get(str(tf or "1h").lower(), 3600)


def build_first_divergence_report(
    paper_alerts: Optional[List[Dict[str, Any]]] = None,
    closed_trades: Optional[List[Dict[str, Any]]] = None,
    rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Causal first-divergence auditor (inspired by Vibe-Trading Shadow Account).

    Separates R-unit `paper_alerts` from INR `closed_trades` so units never mix.
    Missing timestamps/levels are reported honestly as `INSUFFICIENT_EVIDENCE`.
    """
    eff_rules = dict(rules) if isinstance(rules, dict) else get_shadow_divergence_rules()
    max_cost_r = float(eff_rules.get("max_cost_r", 0.20))
    slip_gap_r = float(eff_rules.get("slippage_gap_r", 0.05))
    delay_bars = int(eff_rules.get("fill_delay_bars", 2))

    alert_counts: Dict[str, Dict[str, Any]] = {}
    alert_items: List[Dict[str, Any]] = []
    for a in (paper_alerts or []):
        if not isinstance(a, dict):
            continue
        st = str(a.get("status") or "").upper()
        if st not in _CLOSED_ALERT_STATUSES:
            continue
        entry = float(a.get("entry") or 0.0)
        orig_sl = float(a.get("original_sl") or 0.0)
        risk = abs(entry - orig_sl)
        pts = a.get("points_booked")
        gross_r = a.get("r_multiple")
        if gross_r is None and pts is not None and risk > 0:
            gross_r = float(pts) / risk
        gross_r_f = float(gross_r) if gross_r is not None else None
        net_r_raw = a.get("net_r_multiple")
        if net_r_raw is None:
            net_r_raw = a.get("est_net_r")
        net_r_f = float(net_r_raw) if net_r_raw is not None else None
        be_off = float(a.get("cost_be_offset") or 0.0)
        cost_r = float(a.get("full_cost_r")) if isinstance(a.get("full_cost_r"), (int, float)) else ((be_off / risk) if (risk > 0 and be_off > 0) else None)

        evs = a.get("events") if isinstance(a.get("events"), list) else []
        created_sec = _parse_iso_sec(a.get("created_at"))
        entry_ev_sec = next(
            (_parse_iso_sec(e.get("timestamp")) for e in evs if isinstance(e, dict) and str(e.get("type") or "").upper() == "ENTRY_TRIGGERED"),
            None,
        )
        same_bar_sl = any(
            isinstance(e, dict) and "SAME_BAR" in str(e.get("message") or "").upper()
            for e in evs
        )
        tf_s = _tf_seconds(a.get("timeframe", "1h"))

        tag = "MATCHED_RULES"
        delta_r = 0.0
        if gross_r_f is None and cost_r is None and created_sec is None:
            tag = "INSUFFICIENT_EVIDENCE"
        elif cost_r is not None and cost_r > max_cost_r:
            tag = "COST_DRAG_OVER_CAP"
            delta_r = round(-float(cost_r), 4)
        elif gross_r_f is not None and net_r_f is not None and (gross_r_f - net_r_f) > slip_gap_r:
            tag = "SLIPPAGE_OR_SPREAD_GAP"
            delta_r = round(net_r_f - gross_r_f, 4)
        elif created_sec is not None and entry_ev_sec is not None and (entry_ev_sec - created_sec) > (delay_bars * tf_s):
            tag = "TIME_WINDOW_DELAY"
            delta_r = 0.0
        elif same_bar_sl:
            tag = "SAME_BAR_SL_FIRST"
            delta_r = round(gross_r_f or 0.0, 4)
        elif st == "MANUAL_EXIT":
            tag = "EARLY_EXIT_OR_MANUAL"
            delta_r = round(gross_r_f or 0.0, 4)
        elif gross_r_f is None:
            tag = "INSUFFICIENT_EVIDENCE"

        bucket = alert_counts.setdefault(tag, {"count": 0, "delta_r": 0.0})
        bucket["count"] += 1
        bucket["delta_r"] = round(bucket["delta_r"] + delta_r, 4)
        alert_items.append({
            "id": str(a.get("id") or "")[:12],
            "symbol": str(a.get("symbol") or "").upper(),
            "status": st,
            "first_divergence": tag,
            "gross_r": round(gross_r_f, 4) if gross_r_f is not None else None,
            "net_r": round(net_r_f, 4) if net_r_f is not None else None,
            "delta_r": delta_r,
        })

    # INR ledger closed trades (strictly separate from R-unit paper_alerts)
    ledger_counts: Dict[str, Dict[str, Any]] = {}
    for t in (closed_trades or []):
        if not isinstance(t, dict):
            continue
        reason = str(t.get("exit_reason") or t.get("status") or "").upper()
        gross_p = t.get("gross_pnl")
        if gross_p is None:
            gross_p = t.get("total_pnl")
        net_p = t.get("net_pnl")
        if net_p is None:
            net_p = t.get("pnl_inr")
        costs_p = float(t.get("estimated_costs") or t.get("total_cost") or 0.0)
        tag = "MATCHED_RULES"
        delta_inr = 0.0
        if gross_p is None and net_p is None:
            tag = "INSUFFICIENT_EVIDENCE"
        elif gross_p is not None and net_p is not None and (float(gross_p) - float(net_p)) > max(1.0, abs(float(costs_p)) * 1.15) and costs_p > 0:
            tag = "SLIPPAGE_OR_SPREAD_GAP"
            delta_inr = round(float(net_p) - float(gross_p), 2)
        elif reason in ("MANUAL_EXIT", "CLOSED_EOD_SQUAREOFF"):
            tag = "EARLY_EXIT_OR_MANUAL"
            delta_inr = round(float(net_p if net_p is not None else (gross_p or 0.0)), 2)
        elif str(t.get("data_quality") or "").upper() == "GROSS_ONLY_UNMODELED":
            tag = "INSUFFICIENT_EVIDENCE"
        b = ledger_counts.setdefault(tag, {"count": 0, "delta_inr": 0.0})
        b["count"] += 1
        b["delta_inr"] = round(b["delta_inr"] + delta_inr, 2)

    return {
        "rules_source": eff_rules.get("schema_version", "builtin_defaults"),
        "paper_alerts": {
            "total": len(alert_items),
            "by_cause": alert_counts,
            "recent_items": alert_items[:20],
        },
        "ledger_trades": {
            "total": sum(v["count"] for v in ledger_counts.values()),
            "by_cause": ledger_counts,
        },
        "summary": {
            "alerts_analyzed": len(alert_items),
            "ledger_analyzed": sum(v["count"] for v in ledger_counts.values()),
            "total_delta_r": round(sum(v["delta_r"] for v in alert_counts.values()), 4),
            "total_ledger_delta_inr": round(sum(v["delta_inr"] for v in ledger_counts.values()), 2),
        },
        "paper_only": True,
    }


def build_shadow_replay_report(
    journal_entries: Optional[List[Dict[str, Any]]] = None,
    paper_alerts: Optional[List[Dict[str, Any]]] = None,
    closed_trades: Optional[List[Dict[str, Any]]] = None,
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
        "first_divergence": build_first_divergence_report(paper_alerts=p_rows, closed_trades=closed_trades),
        "note": "Counterfactual paper diagnostic — not guaranteed future edge.",
        "paper_only": True,
    }
