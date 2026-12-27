"""Unit tests for historical OHLCV validation & timeframe resampling."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

from agents.data_ingestion.historical_data import (
    aggregate_ohlcv_timeframe,
    validate_historical_ohlcv,
)


def test_ohlcv_validation_detects_bad_geometry_and_keeps_missing_oi_unavailable():
    t0 = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)
    df = pd.DataFrame([
        {"timestamp": t0, "open": 100, "high": 105, "low": 99, "close": 103, "volume": 1000},
        # Invalid bar: high < open, negative volume
        {"timestamp": t0 + timedelta(hours=1), "open": 103, "high": 101, "low": 98, "close": 102, "volume": -5},
        # Duplicate timestamp
        {"timestamp": t0 + timedelta(hours=1), "open": 102, "high": 106, "low": 101, "close": 104, "volume": 800},
    ])
    res = validate_historical_ohlcv(df, symbol="BTCUSDT", timeframe="1h", source="BINANCE", open_interest_available=False, funding_available=False)
    assert res["ohlc_violations"] == 1
    assert res["invalid_volume_rows"] == 1
    assert res["duplicate_count"] == 1
    assert res["open_interest_status"] == "UNAVAILABLE"
    assert res["funding_status"] == "UNAVAILABLE"
    assert res["exchange_timestamp_ist"] is not None
    assert "+05:30" in res["exchange_timestamp_ist"]
    assert res["data_quality_tag"] == "POOR_DATA_QUALITY"


def test_timeframe_aggregation_preserves_nan_volume_and_ohlc():
    t0 = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
    rows = [
        {"timestamp": t0 + timedelta(minutes=15 * i), "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": float("nan")}
        for i in range(4)
    ]
    agg = aggregate_ohlcv_timeframe(pd.DataFrame(rows), "1h")
    assert len(agg) == 1
    assert agg.iloc[0]["open"] == 100.0
    assert agg.iloc[0]["high"] == 105.0
    assert agg.iloc[0]["low"] == 99.0
    assert agg.iloc[0]["close"] == 104.0
    assert pd.isna(agg.iloc[0]["volume"])  # never fabricates 0 volume
