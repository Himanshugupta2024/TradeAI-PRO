"""
Shared Cross-Market Correlation & Relative-Strength Context Engine (Paper-Only).

Generalizes `forex_correlation.py` across Crypto, Commodities, Forex, and NSE
using strictly supplied historical close series. Returns `None` / `DATA_UNAVAILABLE`
whenever overlapping returns are shorter than `min_periods` — zero static guesses.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

from agents.market_intelligence.forex_correlation import (
    compute_dxy_beta,
    compute_pair_correlation_matrix,
)

DEFAULT_ANCHORS_BY_MARKET: Dict[str, List[str]] = {
    "CRYPTO": ["BTCUSDT", "ETHUSDT"],
    "COMMODITY": ["GC=F", "SI=F", "DX-Y.NYB"],
    "FOREX": ["DX-Y.NYB", "EURUSD=X"],
    "NSE_EQUITY": ["^NSEI", "^NSEBANK"],
    "INDEX_FUTURES": ["^NSEI", "^NSEBANK"],
}


def compute_relative_strength(
    target_closes: pd.Series,
    benchmark_closes: pd.Series,
    *,
    lookback: int = 20,
) -> Optional[Dict[str, float]]:
    """Compute rolling relative return spread (`target_ret - bench_ret`) in pct."""
    if target_closes is None or benchmark_closes is None:
        return None
    aligned = pd.concat(
        [pd.to_numeric(target_closes, errors="coerce"), pd.to_numeric(benchmark_closes, errors="coerce")],
        axis=1,
        join="inner",
    ).dropna()
    if len(aligned) < lookback + 1:
        return None
    t0, t1 = float(aligned.iloc[-(lookback + 1), 0]), float(aligned.iloc[-1, 0])
    b0, b1 = float(aligned.iloc[-(lookback + 1), 1]), float(aligned.iloc[-1, 1])
    if t0 <= 0 or b0 <= 0:
        return None
    t_ret = (t1 / t0 - 1.0) * 100.0
    b_ret = (b1 / b0 - 1.0) * 100.0
    return {
        "target_ret_pct": round(t_ret, 3),
        "benchmark_ret_pct": round(b_ret, 3),
        "rs_spread_pct": round(t_ret - b_ret, 3),
        "lookback_bars": int(lookback),
    }


def _norm_sym(sym: str) -> str:
    return str(sym or "").strip().upper().replace("/", "")


def compute_cross_market_context(
    target_symbol: str,
    close_series_map: Dict[str, pd.Series],
    *,
    market: str = "CRYPTO",
    min_periods: int = 20,
    rs_lookback: int = 20,
) -> Dict[str, Any]:
    """
    Build contextual cross-market correlations, DXY beta (when supplied),
    and relative strength vs market anchor. Missing series stay `None`.
    """
    mkt = str(market or "CRYPTO").strip().upper()
    tgt = _norm_sym(target_symbol)
    norm_map: Dict[str, pd.Series] = {}
    for k, s in (close_series_map or {}).items():
        nk = _norm_sym(k)
        if nk and s is not None and len(s) >= 2:
            norm_map[nk] = s

    if tgt not in norm_map or len(norm_map) < 2:
        return {
            "symbol": tgt,
            "market": mkt,
            "status": "DATA_UNAVAILABLE",
            "correlations": {},
            "dxy_beta": None,
            "relative_strength": None,
            "anchor_symbol": None,
            "observations_required": int(min_periods),
        }

    corr_mat = compute_pair_correlation_matrix(norm_map, min_periods=min_periods)
    target_corrs: Dict[str, Optional[float]] = {
        k: v for k, v in (corr_mat.get(tgt) or {}).items() if k != tgt
    }

    anchors = [_norm_sym(a) for a in DEFAULT_ANCHORS_BY_MARKET.get(mkt, []) if _norm_sym(a) != tgt]
    anchor_sym = next((a for a in anchors if a in norm_map), None)
    if anchor_sym is None:
        anchor_sym = next((k for k in norm_map if k != tgt), None)

    rs = (
        compute_relative_strength(norm_map[tgt], norm_map[anchor_sym], lookback=rs_lookback)
        if anchor_sym is not None
        else None
    )

    dxy_key = next((k for k in ("DX-Y.NYB", "DXY", "USDX") if k in norm_map and k != tgt), None)
    dxy_info = (
        compute_dxy_beta(norm_map[tgt], norm_map[dxy_key], min_periods=min_periods)
        if dxy_key is not None
        else None
    )

    has_any_corr = any(v is not None for v in target_corrs.values())
    status = "OK" if (has_any_corr or rs is not None or dxy_info is not None) else "DATA_UNAVAILABLE"

    return {
        "symbol": tgt,
        "market": mkt,
        "status": status,
        "anchor_symbol": anchor_sym,
        "correlations": target_corrs,
        "dxy_beta": dxy_info,
        "relative_strength": rs,
        "observations_required": int(min_periods),
    }
