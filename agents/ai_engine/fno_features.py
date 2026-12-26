"""
TradeAI Pro — Scale-Free Derivatives (F&O) Feature Engineering Module.
Extracts normalized, scale-free options and futures features for ML models:
OI walls distance (in ATR units), PCR, basis percentage & z-score, implied moves,
IV percentile, IV skew, and OI-price quadrants.

STRICT CONTRACT:
All features are invariant to absolute rupee price levels to eliminate data drift.
All outputs are strictly sanitized against NaNs and infs.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

# List of the 12 canonical scale-free F&O feature names
FNO_FEATURE_NAMES: List[str] = [
    "fno_dist_to_ce_wall_atr",
    "fno_dist_to_pe_wall_atr",
    "fno_pcr_oi",
    "fno_pcr_change_5d",
    "fno_implied_move_pct",
    "fno_basis_pct",
    "fno_basis_z",
    "fno_iv_rank",
    "fno_iv_skew",
    "fno_oi_quadrant",
    "fno_rollover_pct",
    "fno_vix_regime",
]


def _safe_float(value: Any, default: float) -> float:
    """Convert numeric input safely, guarding None, strings, NaN, and inf."""
    if value is None:
        return default
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def extract_scale_free_fno_features(
    symbol: str,
    spot: float,
    atr: float,
    fno_telemetry: Optional[Dict[str, Any]] = None,
    future_price: Optional[float] = None,
    vix: Optional[float] = None,
) -> Dict[str, float]:
    """
    Extract 12 normalized scale-free derivative features for a symbol.
    Falls back gracefully to safe neutral defaults when F&O data is missing.
    """
    s_raw = _safe_float(spot, 0.0)
    s = s_raw if s_raw > 0 else 100.0
    a_raw = _safe_float(atr, 0.0)
    a = a_raw if a_raw > 0 else (s * 0.015)
    telemetry = fno_telemetry or {}

    # 1. Distances to OI walls in ATR units (scale-free)
    ce_wall = _safe_float(telemetry.get("ce_wall"), 0.0)
    if ce_wall > 0:
        dist_ce_atr = float(np.clip((ce_wall - s) / a, -5.0, 10.0))
    else:
        dist_ce_atr = 2.0  # neutral expectation (~2 ATR above)

    pe_wall = _safe_float(telemetry.get("pe_wall"), 0.0)
    if pe_wall > 0:
        dist_pe_atr = float(np.clip((s - pe_wall) / a, -5.0, 10.0))
    else:
        dist_pe_atr = 2.0  # neutral expectation (~2 ATR below)

    # 2. Put-Call Ratio (OI)
    raw_pcr = _safe_float(telemetry.get("pcr_oi"), 0.0)
    if raw_pcr > 0:
        pcr_oi = float(np.clip(raw_pcr, 0.2, 3.5))
    else:
        pcr_oi = 1.0  # neutral balanced PCR

    pcr_change_5d = float(np.clip(_safe_float(telemetry.get("pcr_change_5d"), 0.0), -1.0, 1.0))

    # 3. Market-Priced Expected Move % (from ATM straddle or ATR fallback)
    raw_implied_move = _safe_float(telemetry.get("implied_move_5d_pct"), 0.0)
    if raw_implied_move > 0:
        implied_move_pct = float(np.clip(raw_implied_move, 0.5, 20.0))
    else:
        implied_move_pct = float(np.clip((a / s) * math.sqrt(5.0) * 100.0, 0.5, 20.0))

    # 4. Futures Basis % and Z-Score (0.0 neutral vector imputation; see provenance helper)
    fut_val = _safe_float(future_price, 0.0)
    if fut_val > 0:
        basis_pct = float(np.clip(((fut_val - s) / s) * 100.0, -5.0, 5.0))
    else:
        basis_pct = 0.0  # unbiased missing-value mask for ML vector only (never claim 0.15% live basis)

    basis_z = float(np.clip(_safe_float(telemetry.get("basis_z"), 0.0), -3.0, 3.0))

    # 5. IV Rank / Percentile [0.0, 1.0]
    iv_rank = float(np.clip(_safe_float(telemetry.get("iv_rank"), 0.50), 0.0, 1.0))

    # 6. IV Skew: (PE_IV - CE_IV) / ATM_IV
    iv_skew = float(np.clip(_safe_float(telemetry.get("iv_skew"), 0.0), -1.0, 1.0))

    # 7. OI-Price Quadrant
    # +1.0 = Long Buildup, -1.0 = Short Buildup, -0.5 = Long Unwinding, +0.5 = Short Covering
    quadrant_str = str(telemetry.get("oi_quadrant", "NEUTRAL")).upper()
    if "LONG_BUILDUP" in quadrant_str:
        oi_quadrant = 1.0
    elif "SHORT_BUILDUP" in quadrant_str:
        oi_quadrant = -1.0
    elif "SHORT_COVERING" in quadrant_str:
        oi_quadrant = 0.5
    elif "LONG_UNWINDING" in quadrant_str:
        oi_quadrant = -0.5
    else:
        oi_quadrant = 0.0

    # 8. Expiry Rollover % (0.0 neutral vector imputation; see provenance helper)
    rollover_pct = float(np.clip(_safe_float(telemetry.get("rollover_pct"), 0.0), 0.0, 1.0))

    # 9. India VIX Regime
    # <13.0 = 0.0 (Low Vol), 13.0 - 18.0 = 0.5 (Normal Vol), >18.0 = 1.0 (Elevated Vol)
    vix_in = _safe_float(vix, 0.0)
    vix_val = vix_in if vix_in > 0 else _safe_float(telemetry.get("vix"), 14.5)
    if vix_val <= 0:
        vix_val = 14.5
    if vix_val < 13.0:
        vix_regime = 0.0
    elif vix_val <= 18.0:
        vix_regime = 0.5
    else:
        vix_regime = 1.0

    return {
        "fno_dist_to_ce_wall_atr": round(dist_ce_atr, 4),
        "fno_dist_to_pe_wall_atr": round(dist_pe_atr, 4),
        "fno_pcr_oi": round(pcr_oi, 4),
        "fno_pcr_change_5d": round(pcr_change_5d, 4),
        "fno_implied_move_pct": round(implied_move_pct, 4),
        "fno_basis_pct": round(basis_pct, 4),
        "fno_basis_z": round(basis_z, 4),
        "fno_iv_rank": round(iv_rank, 4),
        "fno_iv_skew": round(iv_skew, 4),
        "fno_oi_quadrant": round(oi_quadrant, 4),
        "fno_rollover_pct": round(rollover_pct, 4),
        "fno_vix_regime": round(vix_regime, 4),
    }


def extract_fno_feature_provenance(
    spot: float,
    fno_telemetry: Optional[Dict[str, Any]] = None,
    future_price: Optional[float] = None,
    vix: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Honest provenance companion to `extract_scale_free_fno_features`.
    Returns None (never fabricated defaults) for unavailable live F&O fields so
    UI cards and pre-trade gates can distinguish measured values from ML masks.
    """
    telemetry = fno_telemetry or {}
    s_raw = _safe_float(spot, 0.0)
    fut_val = _safe_float(future_price, 0.0)
    has_basis = s_raw > 0 and fut_val > 0
    raw_roll = telemetry.get("rollover_pct")
    roll_val = _safe_float(raw_roll, -1.0)
    has_rollover = raw_roll is not None and 0.0 <= roll_val <= 1.0
    raw_pcr = _safe_float(telemetry.get("pcr_oi"), 0.0)
    has_pcr = raw_pcr > 0
    vix_in = _safe_float(vix, 0.0)
    vix_tel = _safe_float(telemetry.get("vix"), 0.0)
    has_vix = vix_in > 0 or vix_tel > 0

    return {
        "basis_pct": round(((fut_val - s_raw) / s_raw) * 100.0, 4) if has_basis else None,
        "basis_source": "live" if has_basis else "unavailable",
        "rollover_pct": round(roll_val, 4) if has_rollover else None,
        "rollover_source": "live" if has_rollover else "unavailable",
        "pcr_oi": round(raw_pcr, 4) if has_pcr else None,
        "pcr_source": "live" if has_pcr else "unavailable",
        "vix": round(vix_in if vix_in > 0 else vix_tel, 4) if has_vix else None,
        "vix_source": "live" if has_vix else "unavailable",
        "oi_mode": "LIVE_OI" if has_pcr else "PRICE_VOLUME_ONLY",
    }

