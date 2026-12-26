"""
Historical Tail-Risk Analytics (VaR / CVaR) for Forex Pairs.

Pure numpy/pandas calculation using cached OHLCV closes — zero paid APIs.
Returns None whenever fewer than `min_periods` return observations exist.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import numpy as np
import pandas as pd


def compute_historical_var_cvar(
    close_series: pd.Series,
    *,
    confidence: float = 0.95,
    min_periods: int = 30,
    window_label: str = "1d",
) -> Optional[Dict[str, Any]]:
    """
    Compute historical Value-at-Risk (VaR) and Conditional VaR / Expected Shortfall
    expressed as positive loss percentages (e.g. var_pct=0.62 => -0.62% tail move).
    """
    if close_series is None:
        return None
    s = pd.to_numeric(close_series, errors="coerce").dropna()
    if len(s) < min_periods + 1:
        return None
    rets = s.pct_change().replace([np.inf, -np.inf], np.nan).dropna().to_numpy(dtype=float)
    if len(rets) < min_periods:
        return None

    alpha = max(0.01, min(0.25, 1.0 - float(confidence)))
    q = float(np.quantile(rets, alpha))
    tail = rets[rets <= q]
    cvar = float(np.mean(tail)) if len(tail) > 0 else q
    return {
        "confidence_pct": round(float(confidence) * 100.0, 1),
        "var_pct": round(abs(min(0.0, q)) * 100.0, 3),
        "cvar_pct": round(abs(min(0.0, cvar)) * 100.0, 3),
        "observations": int(len(rets)),
        "window": window_label,
        "source": "HISTORICAL_OHLCV",
    }
