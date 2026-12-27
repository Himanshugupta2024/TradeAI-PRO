"""
Portfolio-Level Risk & Correlated Exposure Intelligence (Paper-Only, Decimal INR).

Prevents 5 individually small trades from stacking into 1 large correlated bet:
  - Total open risk % ("portfolio heat") cap (`<= 2.5%` equity at risk to SL).
  - Same-cluster, same-direction position cap (`<= 2` in CRYPTO, NSE_BANK, METALS, ENERGY, FX).
  - Rolling return correlation guard (`corr >= 0.70` same-direction -> 50% haircut
    or block if 2+ correlated positions already open).
  - Equity drawdown throttle (`>= 5%` DD halves risk; `>= 10%` DD halts new entries).
  - Decimal INR margin sufficiency check.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from agents.execution.currency import quantize_inr, to_decimal

MAX_PORTFOLIO_HEAT_PCT = Decimal("2.5")
MAX_CLUSTER_SAME_DIR = 2
HIGH_CORR_THRESHOLD = 0.70
DD_THROTTLE_PCT = 5.0
DD_HALT_PCT = 10.0

_CLUSTER_MAP = {
    "HDFCBANK": "NSE_BANK",
    "ICICIBANK": "NSE_BANK",
    "SBIN": "NSE_BANK",
    "AXISBANK": "NSE_BANK",
    "KOTAKBANK": "NSE_BANK",
    "BANKNIFTY": "NSE_BANK",
    "NIFTY": "NSE_INDEX",
    "GC=F": "METALS",
    "SI=F": "METALS",
    "GOLD": "METALS",
    "SILVER": "METALS",
    "CL=F": "ENERGY",
    "BZ=F": "ENERGY",
    "NG=F": "ENERGY",
}


def resolve_risk_cluster(symbol: str, market: str = "") -> str:
    """Map a symbol into its correlated risk cluster."""
    sym = str(symbol or "").strip().upper().replace(".NS", "").replace("/", "")
    if sym in _CLUSTER_MAP:
        return _CLUSTER_MAP[sym]
    mkt = str(market or "").strip().upper()
    if mkt == "CRYPTO" or sym.endswith("USDT") or sym.endswith("FDUSD"):
        return "CRYPTO"
    if mkt == "FOREX" or (len(sym) == 6 and sym.isalpha() and any(c in sym for c in ("USD", "EUR", "GBP", "JPY"))):
        return "FOREX"
    if mkt == "COMMODITY":
        return "COMMODITY"
    return "NSE_EQUITY"


def evaluate_portfolio_risk(
    *,
    symbol: str,
    market: str,
    direction: str,
    candidate_risk_pct: float = 0.5,
    capital_inr: float = 100000.0,
    required_margin_inr: float = 0.0,
    available_margin_inr: Optional[float] = None,
    open_positions: Sequence[Dict[str, Any]] = (),
    correlation_matrix: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
    drawdown_pct: float = 0.0,
    max_heat_pct: float = float(MAX_PORTFOLIO_HEAT_PCT),
    max_cluster_same_dir: int = MAX_CLUSTER_SAME_DIR,
) -> Dict[str, Any]:
    """Evaluate a candidate paper trade against simultaneous portfolio exposure."""
    cand_sym = str(symbol or "").strip().upper().replace(".NS", "").replace("/", "")
    cand_dir = str(direction or "").strip().upper()
    if cand_dir in ("BUY", "BULLISH"):
        cand_dir = "LONG"
    elif cand_dir in ("SELL", "BEARISH"):
        cand_dir = "SHORT"

    cand_cluster = resolve_risk_cluster(cand_sym, market)
    cand_risk = to_decimal(max(0.0, float(candidate_risk_pct or 0.0)))
    cap_dec = quantize_inr(to_decimal(capital_inr or 0))
    req_margin = quantize_inr(to_decimal(required_margin_inr or 0))
    heat_cap = to_decimal(max_heat_pct)

    blockers: List[str] = []
    warnings: List[str] = []
    size_multiplier = 1.0

    # 1. Drawdown throttle / halt
    dd = max(0.0, float(drawdown_pct or 0.0))
    if dd >= DD_HALT_PCT:
        blockers.append(f"DRAWDOWN_HALT: Account drawdown {dd:.2f}% >= {DD_HALT_PCT:.1f}% halt.")
        size_multiplier = 0.0
    elif dd >= DD_THROTTLE_PCT:
        size_multiplier *= 0.5
        warnings.append(f"DRAWDOWN_THROTTLE: Drawdown {dd:.2f}% >= {DD_THROTTLE_PCT:.1f}% — risk halved.")

    # 2. Existing open exposure, cluster concentration, & correlation
    open_heat = Decimal("0")
    same_cluster_same_dir = 0
    corr_hits: List[str] = []

    for pos in open_positions or ():
        if not isinstance(pos, dict):
            continue
        p_sym = str(pos.get("symbol") or "").strip().upper().replace(".NS", "").replace("/", "")
        p_mkt = str(pos.get("market") or "").strip().upper()
        p_dir = str(pos.get("direction") or "").strip().upper()
        if p_dir in ("BUY", "BULLISH"):
            p_dir = "LONG"
        elif p_dir in ("SELL", "BEARISH"):
            p_dir = "SHORT"
        p_risk = to_decimal(max(0.0, float(pos.get("risk_pct") if pos.get("risk_pct") is not None else 0.5)))
        open_heat += p_risk

        p_cluster = resolve_risk_cluster(p_sym, p_mkt)
        if cand_dir in ("LONG", "SHORT") and p_dir == cand_dir:
            if p_cluster == cand_cluster:
                same_cluster_same_dir += 1
            if correlation_matrix and p_sym and p_sym != cand_sym:
                row = correlation_matrix.get(cand_sym) or correlation_matrix.get(p_sym) or {}
                c_val = row.get(p_sym) if cand_sym in correlation_matrix else row.get(cand_sym)
                if c_val is not None and float(c_val) >= HIGH_CORR_THRESHOLD:
                    corr_hits.append(f"{p_sym} (r={float(c_val):.2f})")

    if same_cluster_same_dir >= max_cluster_same_dir:
        blockers.append(
            f"CORRELATED_EXPOSURE_LIMIT: {same_cluster_same_dir} open {cand_dir} position(s) already in cluster {cand_cluster} (max {max_cluster_same_dir})."
        )
    if len(corr_hits) >= 2:
        blockers.append(
            f"CORRELATED_EXPOSURE_LIMIT: High correlation (r >= {HIGH_CORR_THRESHOLD:.2f}) with {len(corr_hits)} open same-direction trades: {', '.join(corr_hits)}."
        )
    elif len(corr_hits) == 1:
        size_multiplier *= 0.5
        warnings.append(
            f"CORRELATION_HAIRCUT: {cand_sym} correlates with open {cand_dir} {corr_hits[0]} — risk halved."
        )

    eff_cand_risk = cand_risk * to_decimal(size_multiplier)
    projected_heat = open_heat + eff_cand_risk
    if projected_heat > heat_cap + Decimal("1e-9"):
        blockers.append(
            f"PORTFOLIO_HEAT_EXCEEDED: Projected open risk {float(projected_heat):.2f}% > cap {float(heat_cap):.2f}% (open {float(open_heat):.2f}% + candidate {float(eff_cand_risk):.2f}%)."
        )

    # 3. Margin sufficiency check (strict Decimal INR)
    if available_margin_inr is not None and req_margin > Decimal("0"):
        avail_dec = quantize_inr(to_decimal(available_margin_inr))
        if req_margin > avail_dec:
            blockers.append(
                f"INSUFFICIENT_MARGIN: Required ₹{req_margin} exceeds available ₹{avail_dec}."
            )

    allowed = len(blockers) == 0
    return {
        "allowed": allowed,
        "decision": "OK" if allowed else "NO_TRADE",
        "cluster": cand_cluster,
        "open_heat_pct": round(float(open_heat), 3),
        "projected_heat_pct": round(float(projected_heat), 3),
        "max_heat_pct": round(float(heat_cap), 3),
        "same_cluster_same_dir_count": same_cluster_same_dir,
        "correlated_positions": corr_hits,
        "effective_risk_pct": round(float(eff_cand_risk), 4) if allowed else 0.0,
        "size_multiplier": round(size_multiplier, 3) if allowed else 0.0,
        "capital_inr": float(cap_dec),
        "blockers": blockers,
        "warnings": warnings,
        "paper_only": True,
    }
