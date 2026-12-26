"""
Unified Data Quality Envelope for TradeAI PRO (NSE, F&O, Crypto, Forex).

Wraps existing `agents.data_ingestion.validator.validate()` without duplicating
its gap/duplicate/spike/freeze checks, and adds:
  - Out-of-order / non-monotonic event detection (measured BEFORE sorting)
  - Exchange vs backend-receipt clock-skew detection
  - Explicit freshness status & `block_trading` stale-data gate
  - Source + timestamp provenance dict
Never generates synthetic candles or fills missing market data.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from agents.data_ingestion.validator import _INTERVAL_MINUTES, validate as _validate_ohlcv


@dataclass
class DataQualityEnvelope:
    symbol: str
    timeframe: str
    source: str
    available: bool
    freshness_status: str  # LIVE | DELAYED | STALE | CORRUPT | UNAVAILABLE
    block_trading: bool
    quality_pct: float
    total_rows: int
    out_of_order_count: int
    duplicate_count: int
    missing_bars_estimate: int
    exchange_timestamp: Optional[str]
    backend_received_at: str
    quote_age_seconds: Optional[float]
    clock_skew_seconds: Optional[float]
    issues: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _to_utc_dt(val: Any) -> Optional[datetime]:
    if val is None or val == "":
        return None
    try:
        ts = pd.Timestamp(val)
        if pd.isna(ts):
            return None
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return ts.tz_convert("UTC").to_pydatetime()
    except Exception:
        return None


def _count_timestamp_anomalies(df: pd.DataFrame, timeframe: str) -> tuple[int, int, int, Optional[datetime]]:
    """Measure out-of-order rows, duplicates, missing bars, and latest timestamp prior to sorting."""
    if df is None or df.empty:
        return 0, 0, 0, None

    ts_series = None
    for col in ("timestamp", "Timestamp", "time", "datetime", "date"):
        if col in df.columns:
            ts_series = pd.to_datetime(df[col], errors="coerce", utc=True)
            break
    if ts_series is None and isinstance(df.index, pd.DatetimeIndex):
        idx = df.index
        if idx.tz is None:
            idx = idx.tz_localize("UTC")
        else:
            idx = idx.tz_convert("UTC")
        ts_series = pd.Series(idx)

    if ts_series is None:
        return 0, 0, 0, None

    valid_ts = ts_series.dropna()
    if valid_ts.empty:
        return 0, 0, 0, None

    dup_count = int(valid_ts.duplicated().sum())
    diffs_raw = valid_ts.diff().dropna()
    out_of_order = int((diffs_raw.dt.total_seconds() < 0).sum())

    # Estimate missing bars on strictly sorted unique timestamps
    uniq = valid_ts.drop_duplicates().sort_values()
    last_dt = uniq.iloc[-1].to_pydatetime()
    expected_min = _INTERVAL_MINUTES.get(str(timeframe).lower())
    missing_est = 0
    if expected_min and len(uniq) >= 2:
        step_sec = expected_min * 60.0
        gap_secs = uniq.diff().dropna().dt.total_seconds()
        # Only count gaps larger than 1.5x expected interval and smaller than a 72h weekend/holiday break
        # for intraday feeds to avoid inflating NSE overnight gaps.
        if expected_min < 1440:
            large_gaps = gap_secs[(gap_secs > step_sec * 1.5) & (gap_secs < 10 * 3600)]
        else:
            large_gaps = gap_secs[gap_secs > step_sec * 4.0]
        for g in large_gaps:
            missing_est += max(0, int(g // step_sec) - 1)

    return out_of_order, dup_count, missing_est, last_dt


def evaluate_ohlcv_quality_envelope(
    df: Optional[pd.DataFrame],
    *,
    symbol: str,
    timeframe: str = "5m",
    source: str = "unknown",
    exchange_ts: Any = None,
    received_ts: Any = None,
    max_live_age_sec: float = 300.0,
    max_stale_age_sec: float = 1800.0,
    max_clock_skew_sec: float = 120.0,
    now_utc: Optional[datetime] = None,
    enforce_live_freshness: bool = True,
) -> tuple[pd.DataFrame, DataQualityEnvelope]:
    """
    Validate an OHLCV DataFrame and emit a unified DataQualityEnvelope.
    Never mutates/synthesizes missing bars; flags `block_trading=True` on
    empty, corrupt, stale, or excessive out-of-order feeds.
    """
    ref_now = _to_utc_dt(now_utc) or datetime.now(timezone.utc)
    recv_dt = _to_utc_dt(received_ts) or ref_now
    exch_dt = _to_utc_dt(exchange_ts)

    if df is None or df.empty:
        return pd.DataFrame(), DataQualityEnvelope(
            symbol=symbol,
            timeframe=timeframe,
            source=source,
            available=False,
            freshness_status="UNAVAILABLE",
            block_trading=True,
            quality_pct=0.0,
            total_rows=0,
            out_of_order_count=0,
            duplicate_count=0,
            missing_bars_estimate=0,
            exchange_timestamp=exch_dt.isoformat() if exch_dt else None,
            backend_received_at=recv_dt.isoformat(),
            quote_age_seconds=None,
            clock_skew_seconds=None,
            issues=[{"check": "empty", "severity": "error", "detail": "No OHLCV rows available.", "affected_rows": 0}],
        )

    out_of_order, dup_count, missing_est, last_bar_dt = _count_timestamp_anomalies(df, timeframe)
    if exch_dt is None:
        exch_dt = last_bar_dt

    # Sort copy chronologically before delegating to existing validator
    work_df = df.copy()
    if out_of_order > 0:
        for col in ("timestamp", "Timestamp", "time", "datetime", "date"):
            if col in work_df.columns:
                work_df[col] = pd.to_datetime(work_df[col], errors="coerce", utc=True)
                work_df = work_df.sort_values(col).reset_index(drop=True)
                break

    cleaned_df, report = _validate_ohlcv(work_df, symbol=symbol, timeframe=timeframe, fix_inplace=True)
    issues = [
        {"check": i.check, "severity": i.severity, "detail": i.detail, "affected_rows": i.affected_rows}
        for i in report.issues
    ]

    if out_of_order > 0:
        issues.append({
            "check": "out_of_order_timestamps",
            "severity": "error" if out_of_order >= max(2, int(len(df) * 0.05)) else "warning",
            "detail": f"{out_of_order} out-of-order candle timestamp(s) detected prior to sorting.",
            "affected_rows": out_of_order,
        })

    age_sec = max(0.0, (ref_now - exch_dt).total_seconds()) if exch_dt is not None else None
    clock_skew_sec = (recv_dt - exch_dt).total_seconds() if (exch_dt is not None and exchange_ts is not None) else None

    if clock_skew_sec is not None and abs(clock_skew_sec) > max_clock_skew_sec and clock_skew_sec < 0:
        issues.append({
            "check": "future_clock_skew",
            "severity": "error",
            "detail": f"Exchange timestamp is {-clock_skew_sec:.1f}s ahead of backend receipt clock.",
            "affected_rows": 1,
        })

    # Determine unified freshness status & trade-blocking verdict
    block_trading = False
    if not report.is_safe:
        freshness = "CORRUPT"
        block_trading = True
    elif age_sec is None:
        freshness = "UNAVAILABLE" if enforce_live_freshness else "DELAYED"
        block_trading = bool(enforce_live_freshness)
    elif enforce_live_freshness and age_sec > max_stale_age_sec:
        freshness = "STALE"
        block_trading = True
    elif age_sec <= max_live_age_sec:
        freshness = "LIVE"
    else:
        freshness = "DELAYED"

    if any(i["check"] == "future_clock_skew" and i["severity"] == "error" for i in issues):
        block_trading = True

    if any(i["check"] == "out_of_order_timestamps" and i["severity"] == "error" for i in issues):
        block_trading = True
        freshness = "CORRUPT"

    return cleaned_df, DataQualityEnvelope(
        symbol=symbol,
        timeframe=timeframe,
        source=source,
        available=True,
        freshness_status=freshness,
        block_trading=block_trading,
        quality_pct=float(report.quality_pct),
        total_rows=int(report.total_rows),
        out_of_order_count=out_of_order,
        duplicate_count=dup_count,
        missing_bars_estimate=missing_est,
        exchange_timestamp=exch_dt.isoformat() if exch_dt else None,
        backend_received_at=recv_dt.isoformat(),
        quote_age_seconds=round(age_sec, 1) if age_sec is not None else None,
        clock_skew_seconds=round(clock_skew_sec, 1) if clock_skew_sec is not None else None,
        issues=issues,
    )
