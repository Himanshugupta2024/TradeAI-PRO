"""Historical Data Quality Validator & Timeframe Resampler (Zero Synthetic Fill).

Reuses `agents.data_ingestion.data_quality_envelope.evaluate_ohlcv_quality_envelope`
and adds strict OHLC geometry validation, invalid-volume flagging, UTC internal /
IST presentation normalization, and leak-free lower-to-higher timeframe aggregation.
Missing OI, volume, or funding data stays `None` / `UNAVAILABLE` (never `0`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope

_IST = timezone(timedelta(hours=5, minutes=30))
SUPPORTED_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")
_PANDAS_RULES = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1D",
    "1w": "1W-FRI",
}


def validate_historical_ohlcv(
    df: Optional[pd.DataFrame],
    *,
    symbol: str,
    timeframe: str = "1h",
    source: str = "unknown",
    open_interest_available: bool = False,
    funding_available: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Validate OHLCV integrity, ordering, duplicates, volume, and missing derivatives."""
    _, env_obj = evaluate_ohlcv_quality_envelope(
        df,
        symbol=symbol,
        timeframe=timeframe,
        source=source,
        now_utc=now_utc,
    )
    env = env_obj.to_dict()

    ohlc_violations = 0
    invalid_volume_rows = 0
    if df is not None and not df.empty:
        cols = {c.lower(): c for c in df.columns}
        if all(k in cols for k in ("open", "high", "low", "close")):
            o = pd.to_numeric(df[cols["open"]], errors="coerce")
            h = pd.to_numeric(df[cols["high"]], errors="coerce")
            l = pd.to_numeric(df[cols["low"]], errors="coerce")
            c = pd.to_numeric(df[cols["close"]], errors="coerce")
            bad = (
                o.isna() | h.isna() | l.isna() | c.isna()
                | (o <= 0) | (h <= 0) | (l <= 0) | (c <= 0)
                | (h < pd.concat([o, c], axis=1).max(axis=1))
                | (l > pd.concat([o, c], axis=1).min(axis=1))
                | (h < l)
            )
            ohlc_violations = int(bad.sum())
        if "volume" in cols:
            v = pd.to_numeric(df[cols["volume"]], errors="coerce")
            invalid_volume_rows = int((v.isna() | (v < 0)).sum())

    ist_last = None
    if env.get("exchange_timestamp"):
        try:
            dt_u = datetime.fromisoformat(str(env["exchange_timestamp"]).replace("Z", "+00:00"))
            ist_last = dt_u.astimezone(_IST).isoformat()
        except Exception:
            ist_last = None

    env.update({
        "ohlc_violations": ohlc_violations,
        "invalid_volume_rows": invalid_volume_rows,
        "exchange_timestamp_ist": ist_last,
        "open_interest_status": "AVAILABLE" if open_interest_available else "UNAVAILABLE",
        "funding_status": "AVAILABLE" if funding_available else "UNAVAILABLE",
        "data_quality_tag": (
            "POOR_DATA_QUALITY"
            if (not env["available"] or ohlc_violations > 0 or env["quality_pct"] < 80.0)
            else "OK"
        ),
    })
    return env


def aggregate_ohlcv_timeframe(df: pd.DataFrame, target_tf: str) -> pd.DataFrame:
    """
    Aggregate validated lower-timeframe OHLCV DataFrame to higher timeframe in UTC.
    Preserves NaN/missing volumes honestly instead of fabricating values.
    """
    tf = str(target_tf or "").strip().lower()
    if tf not in _PANDAS_RULES:
        raise ValueError(f"Unsupported timeframe '{target_tf}'. Allowed: {', '.join(SUPPORTED_TIMEFRAMES)}")
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    cols = {c.lower(): c for c in df.columns}
    work = pd.DataFrame({
        "timestamp": pd.to_datetime(df[cols["timestamp"]], errors="coerce", utc=True),
        "open": pd.to_numeric(df[cols["open"]], errors="coerce"),
        "high": pd.to_numeric(df[cols["high"]], errors="coerce"),
        "low": pd.to_numeric(df[cols["low"]], errors="coerce"),
        "close": pd.to_numeric(df[cols["close"]], errors="coerce"),
        "volume": pd.to_numeric(df[cols["volume"]], errors="coerce") if "volume" in cols else pd.Series([float("nan")] * len(df)),
    }).dropna(subset=["timestamp", "open", "high", "low", "close"]).sort_values("timestamp").drop_duplicates(subset=["timestamp"])

    rule = _PANDAS_RULES[tf]
    res = work.set_index("timestamp").resample(rule, label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": lambda s: s.sum() if s.notna().any() else float("nan"),
    }).dropna(subset=["open", "high", "low", "close"]).reset_index()
    return res
