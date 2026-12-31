"""
Performance & Equity Reconciliation Engine (Read-Only, Zero Silent Overwrites).

Compares persisted PaperTradingEngine state (`capital`, `equity_history`, `_daily_pnl`)
against the authoritative Net Equity Ledger reconstructed from `initial_capital` +
closed trades (Net of modeled costs) + optional capital events + open MTM.

Unexplained differences are flagged explicitly as `UNRECONCILED_EQUITY`.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List

_RECON_TOL_INR = 1.0  # ₹1 tolerance for legacy rounding


def reconcile_equity_state(
    ledger: Dict[str, Any],
    persisted_capital: float,
    persisted_equity_history: Iterable[Dict[str, Any]],
    persisted_daily_pnl: Dict[str, float],
    canonical_daily_pnl: Dict[str, float],
    unmodeled_cost_trade_ids: List[Any],
    closed_trades: Iterable[Any] | None = None,
) -> Dict[str, Any]:
    """Return structured reconciliation report without mutating persisted DB records."""
    history = [p for p in (persisted_equity_history or []) if isinstance(p, dict)]
    discrepancies: List[Dict[str, Any]] = []

    init_cap = float(ledger.get("initial_capital", 0.0) or 0.0)
    expected_cash = float(ledger.get("cash_equity", init_cap) or init_cap)
    total_costs = float(ledger.get("total_costs", 0.0) or 0.0)
    obs_cap = float(persisted_capital or 0.0)
    deposits = float(ledger.get("deposits", 0.0) or 0.0)
    withdrawals = float(ledger.get("withdrawals", 0.0) or 0.0)

    # Decompose any gap between persisted cash and authoritative Net cash ledger explicitly.
    # Never hide unexplained residual inside `other_cash_flows`.
    unposted_legacy_costs = 0.0
    legacy_excluded_gross_pnl = 0.0
    excluded_legacy_rows: List[Dict[str, Any]] = []
    if closed_trades is not None:
        from agents.analytics.performance_calculator import compute_trade_pnl

        for t in closed_trades:
            b = compute_trade_pnl(t)
            if b.classification == "EXCLUDED":
                is_d = isinstance(t, dict)
                raw_tp = t.get("total_pnl", 0.0) if is_d else getattr(t, "total_pnl", 0.0)
                try:
                    raw_tp_f = float(raw_tp or 0.0)
                except (TypeError, ValueError):
                    raw_tp_f = 0.0
                legacy_excluded_gross_pnl += raw_tp_f
                excluded_legacy_rows.append({
                    "id": t.get("id") if is_d else getattr(t, "id", None),
                    "symbol": b.symbol,
                    "direction": str((t.get("direction") if is_d else getattr(t, "direction", "")) or "").upper(),
                    "quote_currency": b.quote_currency,
                    "fx_status": str((t.get("fx_status") if is_d else getattr(t, "fx_status", "")) or "ACTIVE"),
                    "exclusion_reason": str((t.get("exclusion_reason") if is_d else getattr(t, "exclusion_reason", "")) or "LEGACY_EXCLUDED"),
                    "exit_time": b.exit_time,
                    "raw_total_pnl": round(raw_tp_f, 2),
                })
                continue
            posted = bool(t.get("fees_posted_to_capital", False)) if isinstance(t, dict) else bool(getattr(t, "fees_posted_to_capital", False))
            if not posted:
                unposted_legacy_costs += float(b.total_costs_inr or 0.0)
    else:
        unposted_legacy_costs = total_costs

    unposted_legacy_costs = round(unposted_legacy_costs, 2)
    legacy_excluded_gross_pnl = round(legacy_excluded_gross_pnl, 2)

    # 1. Seed capital mismatch (e.g., equity_history[0] = ₹10L vs initial_capital = ₹5L)
    if history:
        seed_eq = float(history[0].get("equity", 0.0) or 0.0)
        seed_delta = round(seed_eq - init_cap, 2)
        if abs(seed_delta) > _RECON_TOL_INR:
            discrepancies.append({
                "code": "SEED_CAPITAL_MISMATCH",
                "severity": "HIGH",
                "expected": round(init_cap, 2),
                "observed": round(seed_eq, 2),
                "delta_inr": seed_delta,
                "timestamp": str(history[0].get("timestamp", "")),
                "explanation": (
                    f"Persisted equity_history[0] is ₹{seed_eq:,.2f} while initial_capital is "
                    f"₹{init_cap:,.2f} (unlogged capital change of ₹{seed_delta:,.2f}). "
                    "Raw history preserved verbatim."
                ),
            })

    # 2. Persisted cash vs authoritative Net Equity (explicitly separates residual from real cash flows)
    cash_delta = round(obs_cap - expected_cash, 2)
    unexplained_residual_inr = round(cash_delta - unposted_legacy_costs - legacy_excluded_gross_pnl, 2)
    other_cash_flows = {
        "deposits": round(deposits, 2),
        "withdrawals": round(withdrawals, 2),
        "unposted_legacy_costs": unposted_legacy_costs,
        "legacy_excluded_gross_pnl": legacy_excluded_gross_pnl,
        "unlogged_capital_drift": unexplained_residual_inr,
        "unexplained_residual_inr": unexplained_residual_inr,
        "reconciles_to_persisted_delta": abs((unposted_legacy_costs + legacy_excluded_gross_pnl + unexplained_residual_inr) - cash_delta) <= 0.02,
    }
    if abs(cash_delta) > _RECON_TOL_INR:
        is_unposted_costs = unposted_legacy_costs > 0 and abs(cash_delta - unposted_legacy_costs) <= _RECON_TOL_INR
        discrepancies.append({
            "code": "UNPOSTED_TRADING_COSTS" if is_unposted_costs else "CASH_LEDGER_DRIFT",
            "severity": "HIGH",
            "expected": round(expected_cash, 2),
            "observed": round(obs_cap, 2),
            "delta_inr": cash_delta,
            "explanation": (
                f"Persisted capital (₹{obs_cap:,.2f}) equals Gross P&L cash without deducting "
                f"₹{unposted_legacy_costs:,.2f} in modeled trading costs."
                if is_unposted_costs
                else f"Persisted capital (₹{obs_cap:,.2f}) differs from authoritative Net cash ledger "
                     f"(₹{expected_cash:,.2f}) by ₹{cash_delta:,.2f} "
                     f"(unposted fees ₹{unposted_legacy_costs:+,.2f} + excluded legacy ₹{legacy_excluded_gross_pnl:+,.2f} "
                     f"+ unexplained residual ₹{unexplained_residual_inr:+,.2f})."
            ),
        })

    # 3. Persisted daily_pnl date bucketing mismatch (e.g., Dec 8 close bucketed on Dec 28)
    pers_days = {str(k): round(float(v), 2) for k, v in (persisted_daily_pnl or {}).items() if abs(float(v or 0)) > 1e-6}
    canon_days = {str(k): round(float(v), 2) for k, v in (canonical_daily_pnl or {}).items() if abs(float(v or 0)) > 1e-6}
    if pers_days and set(pers_days.keys()) != set(canon_days.keys()):
        discrepancies.append({
            "code": "DAILY_PNL_DATE_MISMATCH",
            "severity": "MEDIUM",
            "expected": canon_days,
            "observed": pers_days,
            "delta_inr": round(sum(pers_days.values()) - sum(canon_days.values()), 2),
            "explanation": (
                "Persisted _daily_pnl dates do not match actual IST exit_time dates of closed trades; "
                "canonical analytics recomputes daily buckets from trade exit_time."
            ),
        })

    # 4. Flag malformed timestamps in persisted equity history (e.g. literal '3'); keep raw data verbatim
    from agents.analytics.drawdown_analyzer import is_valid_equity_timestamp

    malformed_equity_points: List[Dict[str, Any]] = []
    for idx, pt in enumerate(history):
        raw_ts = pt.get("timestamp") if "timestamp" in pt else pt.get("time")
        if not is_valid_equity_timestamp(raw_ts, allow_empty_seed=False):
            malformed_equity_points.append({
                "index": idx,
                "raw_timestamp": raw_ts,
                "equity": round(float(pt.get("equity", 0.0) or 0.0), 2),
                "reason": "MALFORMED_TIMESTAMP",
            })
    if malformed_equity_points:
        discrepancies.append({
            "code": "MALFORMED_EQUITY_TIMESTAMP",
            "severity": "MEDIUM",
            "count": len(malformed_equity_points),
            "points": malformed_equity_points,
            "explanation": (
                f"{len(malformed_equity_points)} persisted equity history point(s) have malformed timestamps "
                f"(e.g. {[p['raw_timestamp'] for p in malformed_equity_points[:3]]}); raw data preserved verbatim "
                "and excluded from drawdown calculations."
            ),
        })

    # 5. Unmodeled cost coverage warning (DOGEUSDT cost_profile='NONE')
    if unmodeled_cost_trade_ids:
        discrepancies.append({
            "code": "PARTIAL_UNMODELED_COSTS",
            "severity": "INFO",
            "trade_ids": list(unmodeled_cost_trade_ids),
            "delta_inr": None,
            "explanation": (
                f"{len(unmodeled_cost_trade_ids)} trade(s) have no modeled fee/cost profile "
                "(flagged GROSS_ONLY_UNMODELED; retroactive fees are never fabricated)."
            ),
        })

    blocking = [d for d in discrepancies if d["severity"] == "HIGH"]
    status = "UNRECONCILED_EQUITY" if blocking else "RECONCILED"
    return {
        "status": status,
        "reconciled": len(blocking) == 0,
        "persisted_capital": round(obs_cap, 2),
        "authoritative_cash_equity": round(expected_cash, 2),
        "authoritative_total_equity": round(float(ledger.get("ledger_equity", expected_cash)), 2),
        "cash_delta_inr": cash_delta,
        "unexplained_residual_inr": unexplained_residual_inr,
        "excluded_legacy_rows": excluded_legacy_rows,
        "malformed_equity_points": malformed_equity_points,
        "other_cash_flows": other_cash_flows,
        "discrepancies_count": len(discrepancies),
        "discrepancies": discrepancies,
        "persisted_history_rows": len(history),
    }
