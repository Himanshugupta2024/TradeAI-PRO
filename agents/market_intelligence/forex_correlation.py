"""
Forex Pair Correlation & DXY Beta Helper (Paper-Only Research).

Computes rolling return correlations from supplied OHLCV close series.
Returns None whenever overlapping returns are insufficient (< min_periods) —
never fabricates static correlation matrices.
"""
from __future__ import annotations

from typing import Dict, Optional

import pandas as pd


def compute_pair_correlation_matrix(
    close_series_by_pair: Dict[str, pd.Series],
    *,
    min_periods: int = 15,
) -> Dict[str, Dict[str, Optional[float]]]:
    """Compute pairwise Pearson return correlations across Forex pairs."""
    if not close_series_by_pair:
        return {}
    df = pd.DataFrame({
        str(pair).upper(): pd.to_numeric(s, errors="coerce")
        for pair, s in close_series_by_pair.items()
        if s is not None and len(s) >= 2
    })
    if df.empty or df.shape[1] == 0:
        return {}
    rets = df.pct_change().dropna(how="all")
    corr = rets.corr(min_periods=min_periods)
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for p1 in corr.index:
        row: Dict[str, Optional[float]] = {}
        for p2 in corr.columns:
            val = corr.loc[p1, p2]
            row[p2] = round(float(val), 3) if pd.notna(val) else None
        out[p1] = row
    return out


def compute_dxy_beta(
    pair_closes: pd.Series,
    dxy_closes: pd.Series,
    *,
    min_periods: int = 15,
) -> Optional[Dict[str, float]]:
    """Compute rolling correlation and beta of a currency pair relative to DXY."""
    if pair_closes is None or dxy_closes is None:
        return None
    aligned = pd.concat(
        [pd.to_numeric(pair_closes, errors="coerce"), pd.to_numeric(dxy_closes, errors="coerce")],
        axis=1,
        join="inner",
    ).dropna()
    if len(aligned) < min_periods + 1:
        return None
    rets = aligned.pct_change().dropna()
    if len(rets) < min_periods:
        return None
    var_dxy = float(rets.iloc[:, 1].var())
    if var_dxy <= 0:
        return None
    cov = float(rets.iloc[:, 0].cov(rets.iloc[:, 1]))
    corr = float(rets.iloc[:, 0].corr(rets.iloc[:, 1]))
    return {
        "beta_to_dxy": round(cov / var_dxy, 3),
        "corr_to_dxy": round(corr, 3),
        "observations": int(len(rets)),
    }
