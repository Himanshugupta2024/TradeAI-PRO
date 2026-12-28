"""
Unified Signal & Execution Scorecard Engine (Paper-Trading Only).

Separates PRE-TRADE setup quality from POST-TRADE execution discipline.
Strict invariants:
  - Profitability != Decision Quality:
      * A winning trade with rule violations scores LOW on execution discipline.
      * A losing trade that respected SL, sizing, and rules scores HIGH.
  - Never labels a quality score as a win probability (`is_win_probability=False`).
  - Uses canonical Net P&L from `performance_calculator.compute_trade_pnl`.
  - Strictly separates `PAPER_FORWARD` outcomes from `HISTORICAL_REPLAY`.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from agents.analytics.performance_calculator import (
    CALCULATION_VERSION,
    compute_trade_pnl,
    infer_trade_market,
)

_PRE_TRADE_WEIGHTS = {
    "structure": 12,
    "trend_alignment": 12,
    "entry_quality": 10,
    "momentum": 8,
    "volume_confirmation": 8,
    "volatility_suitability": 8,
    "risk_reward": 14,
    "mtf_alignment": 10,
    "liquidity": 6,
    "news_event_risk": 6,
    "data_quality": 6,
}


def _grade(score: float) -> str:
    if score >= 80:
        return "A"
    if score >= 65:
        return "B"
    if score >= 50:
        return "C"
    return "D"


def _clamp01(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    if f > 1.0:
        f = f / 100.0
    return max(0.0, min(1.0, f))


def score_pre_trade(setup: Dict[str, Any]) -> Dict[str, Any]:
    """Explainable 0-100 Pre-Trade quality score. Never a win probability."""
    factors = setup.get("factors") if isinstance(setup.get("factors"), dict) else setup
    scores: Dict[str, Optional[float]] = {}
    positives: List[str] = []
    negatives: List[str] = []
    missing: List[str] = []

    weighted_sum = 0.0
    available_weight = 0.0

    for name, w in _PRE_TRADE_WEIGHTS.items():
        val = _clamp01(factors.get(name))
        if val is None:
            scores[name] = None
            missing.append(name)
            continue
        pts = round(val * 100.0, 1)
        scores[name] = pts
        weighted_sum += val * w
        available_weight += w
        if pts >= 70.0:
            positives.append(f"{name}: {pts:.0f}/100")
        elif pts < 45.0:
            negatives.append(f"{name}: {pts:.0f}/100")

    overall = round((weighted_sum / available_weight) * 100.0, 1) if available_weight > 0 else None
    coverage_pct = round((available_weight / sum(_PRE_TRADE_WEIGHTS.values())) * 100.0, 1)

    if overall is None or coverage_pct < 35.0:
        eligibility = "INSUFFICIENT_DATA"
    elif factors.get("news_blackout") or factors.get("verdict") == "NO_TRADE":
        eligibility = "BLOCKED"
    elif overall >= 65.0:
        eligibility = "ELIGIBLE"
    elif overall >= 50.0:
        eligibility = "WATCHLIST"
    else:
        eligibility = "REJECT"

    return {
        "score_type": "PRE_TRADE_QUALITY",
        "is_win_probability": False,
        "overall_score": overall,
        "grade": _grade(overall) if overall is not None else "N/A",
        "coverage_pct": coverage_pct,
        "factor_scores": scores,
        "positive_factors": positives,
        "negative_factors": negatives,
        "missing_data": missing,
        "eligibility": eligibility,
        "explanation": (
            f"Weighted quality across {len(_PRE_TRADE_WEIGHTS) - len(missing)}/{len(_PRE_TRADE_WEIGHTS)} factors "
            f"(coverage {coverage_pct:.0f}%). Quality score measures setup completeness, NOT win probability."
        ),
    }


def score_post_trade(trade: Dict[str, Any], journal_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate execution discipline independently of trade profitability."""
    b = compute_trade_pnl(trade)
    meta = journal_meta if isinstance(journal_meta, dict) else {}
    post = meta.get("post_trade_review") if isinstance(meta.get("post_trade_review"), dict) else {}

    score = 100.0
    positives: List[str] = []
    violations: List[str] = []

    # 1. Stop-loss discipline
    sl_resp = post.get("sl_respected")
    if sl_resp is False:
        score -= 30.0
        violations.append("SL_NOT_RESPECTED")
    elif sl_resp is True:
        positives.append("SL respected")

    # 2. Entry execution quality
    entry_ok = post.get("entry_ok")
    if entry_ok is False:
        score -= 20.0
        violations.append("POOR_ENTRY_EXECUTION")
    elif entry_ok is True:
        positives.append("Entry followed plan")

    # 3. Position sizing discipline
    sizing_ok = post.get("sizing_ok")
    if sizing_ok is False:
        score -= 20.0
        violations.append("OVERSIZED_OR_INVALID_SIZE")
    elif sizing_ok is True:
        positives.append("Sizing within risk limit")

    # 4. Target / partial-exit discipline
    targets_ok = post.get("targets_followed")
    if targets_ok is False:
        score -= 15.0
        violations.append("TARGET_DISCIPLINE_BROKEN")
    elif targets_ok is True:
        positives.append("Targets followed")

    # 5. Mistake tag penalty (from Journal)
    mistake = str(meta.get("mistake_tag") or trade.get("mistake_tag") or "NONE").strip().upper()
    if mistake not in ("NONE", ""):
        score -= 20.0
        violations.append(f"MISTAKE:{mistake}")

    # 6. Check raw stop/geometry integrity if available
    sl_px = trade.get("initial_stop_loss") or trade.get("stop_loss")
    entry_px = trade.get("entry_price")
    direction = str(trade.get("direction") or "").upper()
    if sl_px is not None and entry_px is not None:
        try:
            sl_f, e_f = float(sl_px), float(entry_px)
            if e_f > 0 and sl_f > 0:
                bad_geom = (direction == "LONG" and sl_f >= e_f) or (direction == "SHORT" and sl_f <= e_f)
                if bad_geom:
                    score -= 25.0
                    violations.append("INVALID_STOP_GEOMETRY")
        except (TypeError, ValueError):
            pass
    else:
        violations.append("MISSING_STOP_METADATA")
        score -= 5.0

    # 7. Actual Net R (if risk is computable)
    realized_r = meta.get("realized_r")
    if realized_r is None:
        try:
            e_f = float(trade.get("entry_price") or 0.0)
            s_f = float(trade.get("initial_stop_loss") or trade.get("stop_loss") or 0.0)
            q_f = float(trade.get("initial_quantity") or trade.get("quantity") or 0.0)
            risk_inr = abs(e_f - s_f) * q_f
            if risk_inr > 1e-6 and b.quote_currency == "INR":
                realized_r = round(b.net_pnl_inr / risk_inr, 2)
        except (TypeError, ValueError):
            realized_r = None

    final_score = round(max(0.0, min(100.0, score)), 1)
    is_disciplined = final_score >= 70.0 and not any(v.startswith("MISTAKE:") or v == "SL_NOT_RESPECTED" for v in violations)

    if b.classification == "WIN":
        quadrant = "DISCIPLINED_WIN" if is_disciplined else "UNDISCIPLINED_WIN"
    elif b.classification == "LOSS":
        quadrant = "DISCIPLINED_LOSS" if is_disciplined else "UNDISCIPLINED_LOSS"
    else:
        quadrant = "DISCIPLINED_BE" if is_disciplined else "UNDISCIPLINED_BE"

    return {
        "score_type": "POST_TRADE_DISCIPLINE",
        "is_win_probability": False,
        "trade_id": b.trade_id,
        "signal_id": str(meta.get("signal_id") or trade.get("signal_id") or ""),
        "symbol": b.symbol,
        "market": infer_trade_market(trade),
        "strategy": b.strategy,
        "direction": direction or "UNKNOWN",
        "regime": str(meta.get("regime") or trade.get("regime") or "UNKNOWN").upper(),
        "exit_date_ist": b.exit_date_ist,
        "execution_score": final_score,
        "execution_grade": _grade(final_score),
        "is_disciplined": is_disciplined,
        "net_pnl_inr": b.net_pnl_inr,
        "classification": b.classification,
        "cost_basis": b.cost_basis,
        "realized_net_r": realized_r,
        "quadrant": quadrant,
        "positive_factors": positives,
        "rule_violations": violations,
    }


def _iso_week(date_str: str) -> str:
    if not date_str or len(date_str) < 10:
        return "UNKNOWN"
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
        iso = dt.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    except Exception:
        return "UNKNOWN"


def _group_evals(evals: List[Dict[str, Any]], key_fn) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ev in evals:
        buckets[str(key_fn(ev) or "UNKNOWN")].append(ev)
    rows = []
    for k, items in buckets.items():
        n = len(items)
        avg_sc = round(sum(x["execution_score"] for x in items) / n, 1)
        net_sum = round(sum(x["net_pnl_inr"] for x in items), 2)
        wins = sum(1 for x in items if x["classification"] == "WIN")
        disc = sum(1 for x in items if x["is_disciplined"])
        rows.append({
            "key": k,
            "trades": n,
            "avg_execution_score": avg_sc,
            "discipline_rate_pct": round((disc / n) * 100.0, 1),
            "wins": wins,
            "win_rate_pct": round((wins / n) * 100.0, 1),
            "net_pnl_inr": net_sum,
        })
    rows.sort(key=lambda r: r["key"])
    return rows


def build_scorecard_v2(
    closed_trades: Iterable[Dict[str, Any]],
    journal_entries: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build PAPER_FORWARD Scorecard v2 strictly separate from historical replay."""
    journal_by_ref: Dict[str, Dict[str, Any]] = {}
    for je in journal_entries or []:
        ref = str(je.get("external_ref") or "").strip()
        if ref.startswith("paper:"):
            journal_by_ref[ref.split(":", 1)[1]] = je
        elif je.get("trade_id"):
            journal_by_ref[str(je["trade_id"])] = je

    evals: List[Dict[str, Any]] = []
    for t in closed_trades or []:
        if not isinstance(t, dict):
            continue
        if str(t.get("status") or "").upper() in ("OPEN", "PENDING"):
            continue
        b = compute_trade_pnl(t)
        if b.classification == "EXCLUDED":
            continue
        tid = str(t.get("id") or t.get("trade_id") or "")
        evals.append(score_post_trade(t, journal_by_ref.get(tid)))

    n = len(evals)
    quad_counts = {
        "DISCIPLINED_WIN": sum(1 for e in evals if e["quadrant"] == "DISCIPLINED_WIN"),
        "DISCIPLINED_LOSS": sum(1 for e in evals if e["quadrant"] == "DISCIPLINED_LOSS"),
        "UNDISCIPLINED_WIN": sum(1 for e in evals if e["quadrant"] == "UNDISCIPLINED_WIN"),
        "UNDISCIPLINED_LOSS": sum(1 for e in evals if e["quadrant"] == "UNDISCIPLINED_LOSS"),
    }

    return {
        "calculation_version": CALCULATION_VERSION,
        "data_stream": "PAPER_FORWARD",
        "historical_replay_included": False,
        "is_win_probability": False,
        "sample_status": (
            "INSUFFICIENT_SAMPLE" if n < 30
            else "LOW_CONFIDENCE" if n < 100
            else "PROVISIONAL" if n < 250
            else "BETTER_VALIDATION_SAMPLE"
        ),
        "total_trades": n,
        "avg_execution_score": round(sum(e["execution_score"] for e in evals) / n, 1) if n else None,
        "discipline_rate_pct": round((sum(1 for e in evals if e["is_disciplined"]) / n) * 100.0, 1) if n else None,
        "net_pnl_inr": round(sum(e["net_pnl_inr"] for e in evals), 2),
        "discipline_vs_pnl_matrix": quad_counts,
        "by_day": _group_evals(evals, lambda e: e["exit_date_ist"]),
        "by_week": _group_evals(evals, lambda e: _iso_week(e["exit_date_ist"])),
        "by_month": _group_evals(evals, lambda e: (e["exit_date_ist"] or "")[:7]),
        "by_strategy": _group_evals(evals, lambda e: e["strategy"]),
        "by_symbol": _group_evals(evals, lambda e: e["symbol"]),
        "by_market": _group_evals(evals, lambda e: e["market"]),
        "by_regime": _group_evals(evals, lambda e: e["regime"]),
        "by_direction": _group_evals(evals, lambda e: e["direction"]),
        "evaluations": list(reversed(evals[-50:])),
        "note": "Execution quality scores evaluate discipline vs plan, never win probability.",
        "as_of": datetime.now(timezone.utc).isoformat(),
    }
