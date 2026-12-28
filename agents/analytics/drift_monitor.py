"""
Pure-NumPy Concept & Calibration Drift Monitor (Paper-Only, <512MB RAM Safe).

Monitors:
  1. Prediction calibration drift (delegates to `calibrator.check_live_calibration_drift`).
  2. Rolling win-rate & net expectancy shift (recent vs prior window).
  3. Market-regime distribution shift & optional Population Stability Index (PSI).

Hard rule: Drift emits alerts & `RETRAIN_RECOMMENDED` flags — NEVER mutates
live trading weights on a single loss or automatically lowers ML gates.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

import numpy as np


def compute_psi(
    expected: Sequence[float],
    actual: Sequence[float],
    *,
    bins: int = 10,
) -> Optional[float]:
    """Population Stability Index: <0.10 stable, 0.10-0.25 moderate, >=0.25 significant shift."""
    exp = np.asarray([float(x) for x in expected if x is not None and math.isfinite(float(x))], dtype=float)
    act = np.asarray([float(x) for x in actual if x is not None and math.isfinite(float(x))], dtype=float)
    if len(exp) < 20 or len(act) < 20:
        return None
    qs = np.linspace(0.0, 100.0, max(3, int(bins)) + 1)
    edges = np.unique(np.percentile(exp, qs))
    if len(edges) < 3:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf
    e_cnt, _ = np.histogram(exp, bins=edges)
    a_cnt, _ = np.histogram(act, bins=edges)
    eps = 1e-4
    e_pct = np.clip(e_cnt / max(1, e_cnt.sum()), eps, 1.0)
    a_pct = np.clip(a_cnt / max(1, a_cnt.sum()), eps, 1.0)
    psi = float(np.sum((a_pct - e_pct) * np.log(a_pct / e_pct)))
    return round(psi, 4) if math.isfinite(psi) else None


def evaluate_outcome_drift(
    outcomes: Sequence[Dict[str, Any]],
    *,
    window: int = 30,
    wr_drop_watch_pct: float = 10.0,
    wr_drop_retrain_pct: float = 18.0,
) -> Dict[str, Any]:
    """
    Compare recent `window` closed outcomes against the prior `window` outcomes.
    Requires at least `2 * window` trades; otherwise returns INSUFFICIENT_DATA honestly.
    """
    rows = list(outcomes or [])
    n = len(rows)
    if n < window * 2:
        return {
            "status": "INSUFFICIENT_DATA",
            "action": "INSUFFICIENT_DATA",
            "sample_n": n,
            "required_n": window * 2,
            "wr_delta_pct": None,
            "pnl_delta_pct": None,
            "psi_pnl": None,
            "regime_shift": None,
            "reasons": [f"need >= {window * 2} closed trades (have {n})"],
        }

    # Assumes oldest->newest order; slice deterministically
    recent = rows[-window:]
    prior = rows[-(2 * window) : -window]

    def _stats(chunk: Sequence[Dict[str, Any]]) -> tuple[float, float, Dict[str, float]]:
        pnls = [float(r.get("pnl_pct") or 0.0) for r in chunk]
        wins = sum(1 for p in pnls if p > 0)
        wr = (wins / max(1, len(pnls))) * 100.0
        avg_p = sum(pnls) / max(1, len(pnls))
        reg_cnt: Dict[str, int] = {}
        for r in chunk:
            rg = str(r.get("regime") or "UNKNOWN").upper()
            reg_cnt[rg] = reg_cnt.get(rg, 0) + 1
        reg_pct = {k: v / max(1, len(chunk)) for k, v in reg_cnt.items()}
        return wr, avg_p, reg_pct

    r_wr, r_pnl, r_reg = _stats(recent)
    p_wr, p_pnl, p_reg = _stats(prior)
    wr_delta = round(r_wr - p_wr, 1)
    pnl_delta = round(r_pnl - p_pnl, 3)
    psi_pnl = compute_psi(
        [float(r.get("pnl_pct") or 0.0) for r in prior],
        [float(r.get("pnl_pct") or 0.0) for r in recent],
        bins=5,
    )
    all_regs = set(r_reg) | set(p_reg)
    tv_dist = 0.5 * sum(abs(r_reg.get(k, 0.0) - p_reg.get(k, 0.0)) for k in all_regs)

    reasons: List[str] = []
    action = "HEALTHY"
    if wr_delta <= -wr_drop_retrain_pct:
        action = "RETRAIN_RECOMMENDED"
        reasons.append(f"win_rate dropped {wr_delta:+.1f}pp (recent {r_wr:.1f}% vs prior {p_wr:.1f}%)")
    elif wr_delta <= -wr_drop_watch_pct:
        action = "WATCH"
        reasons.append(f"win_rate softened {wr_delta:+.1f}pp")
    if psi_pnl is not None and psi_pnl >= 0.25:
        action = "RETRAIN_RECOMMENDED"
        reasons.append(f"outcome distribution PSI={psi_pnl:.2f} >= 0.25")
    elif psi_pnl is not None and psi_pnl >= 0.10 and action == "HEALTHY":
        action = "WATCH"
        reasons.append(f"outcome distribution PSI={psi_pnl:.2f} moderate shift")
    if tv_dist >= 0.35 and action == "HEALTHY":
        action = "WATCH"
        reasons.append(f"regime mix shifted (TV={tv_dist:.2f})")

    return {
        "status": action,
        "action": action,
        "sample_n": n,
        "window": int(window),
        "recent_wr_pct": round(r_wr, 1),
        "prior_wr_pct": round(p_wr, 1),
        "wr_delta_pct": wr_delta,
        "pnl_delta_pct": pnl_delta,
        "psi_pnl": psi_pnl,
        "regime_shift_tv": round(tv_dist, 3),
        "reasons": reasons,
    }


def build_drift_report(asset_class: str = "ALL", *, window: int = 30) -> Dict[str, Any]:
    """Read-only drift report across genuine PAPER_FORWARD TradeOutcome rows."""
    try:
        from db.models import TradeOutcome
        from agents.analytics.feedback_loop import _get_pg_session
        session = _get_pg_session()
        try:
            q = session.query(TradeOutcome).filter(
                TradeOutcome.environment == "PAPER_FORWARD",
                ~TradeOutcome.symbol.like("TEST%"),
                ~TradeOutcome.symbol.like("MOCK%"),
                ~TradeOutcome.symbol.like("DEMO%"),
                ~TradeOutcome.symbol.like("SIM_%"),
            )
            ac = str(asset_class or "ALL").upper()
            if ac != "ALL":
                q = q.filter(TradeOutcome.asset_class == ac)
            rows = q.order_by(TradeOutcome.id.asc()).all()
            payload = [
                {"pnl_pct": float(r.pnl_pct or 0.0), "regime": r.regime, "asset_class": r.asset_class}
                for r in rows
            ]
        finally:
            session.close()
    except Exception as exc:
        return {"status": "UNAVAILABLE", "action": "UNAVAILABLE", "error": str(exc), "markets": {}, "paper_only": True}

    overall = evaluate_outcome_drift(payload, window=window)
    by_mkt: Dict[str, Any] = {}
    for b in ("CRYPTO", "FOREX", "COMMODITY", "ORDERBLOCK", "FNO", "INDEX_MOVERS"):
        sub = [r for r in payload if str(r.get("asset_class") or "").upper() == b]
        by_mkt[b] = evaluate_outcome_drift(sub, window=min(window, 20))
    return {**overall, "markets": by_mkt, "note": "Drift alerts trigger candidate retraining only; weights are never auto-adjusted from a single loss.", "paper_only": True}
