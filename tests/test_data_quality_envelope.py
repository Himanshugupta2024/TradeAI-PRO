"""Unit tests for Phase B Unified Data Quality Envelope & Macro Gate honesty."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd

from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope
from agents.market_intelligence.global_macro_fetcher import GlobalMacroFetcher


def _make_df(timestamps, close_base=100.0):
    rows = []
    for i, ts in enumerate(timestamps):
        px = close_base + i * 0.2
        rows.append({"timestamp": ts, "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.1, "volume": 1000.0})
    return pd.DataFrame(rows)


def test_envelope_clean_live_feed():
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    ts = [now - timedelta(minutes=5 * k) for k in range(10, 0, -1)]
    df = _make_df(ts)
    cleaned, env = evaluate_ohlcv_quality_envelope(
        df, symbol="BTCUSDT", timeframe="5m", source="binance_spot", now_utc=now, received_ts=now
    )
    assert env.available is True
    assert env.freshness_status == "LIVE"
    assert env.block_trading is False
    assert env.out_of_order_count == 0
    assert env.duplicate_count == 0
    assert len(cleaned) == 10


def test_envelope_detects_out_of_order_duplicates_and_stale_data():
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    t0 = now - timedelta(hours=2)
    ts = [
        t0,
        t0 + timedelta(minutes=10),
        t0 + timedelta(minutes=5),   # out of order
        t0 + timedelta(minutes=15),
        t0 + timedelta(minutes=10),  # out of order + duplicate
        t0 + timedelta(minutes=30),  # missing bars
    ]
    df = _make_df(ts)
    _, env = evaluate_ohlcv_quality_envelope(
        df, symbol="RELIANCE", timeframe="5m", source="yahoo", now_utc=now, max_stale_age_sec=1800.0
    )
    assert env.out_of_order_count == 2
    assert env.duplicate_count == 1
    assert env.missing_bars_estimate >= 1
    assert env.block_trading is True


def test_envelope_empty_and_future_clock_skew_block_trading():
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    _, env_empty = evaluate_ohlcv_quality_envelope(pd.DataFrame(), symbol="USD/INR", timeframe="1h", source="twelvedata", now_utc=now)
    assert env_empty.available is False
    assert env_empty.freshness_status == "UNAVAILABLE"
    assert env_empty.block_trading is True

    ts = [now - timedelta(minutes=5 * k) for k in range(5, 0, -1)]
    _, env_skew = evaluate_ohlcv_quality_envelope(
        _make_df(ts),
        symbol="ETHUSDT",
        timeframe="5m",
        source="binance",
        exchange_ts=now + timedelta(minutes=10),
        received_ts=now,
        now_utc=now,
        max_clock_skew_sec=120.0,
    )
    assert env_skew.block_trading is True
    assert any(i["check"] == "future_clock_skew" for i in env_skew.issues)


def test_macro_sector_gate_never_blocks_on_fallback_data():
    fetcher = GlobalMacroFetcher()
    fb = fetcher._build_fallback_intel()
    fb.brent_crude.price = 99.0  # Simulate high fallback default
    with patch.object(fetcher, "get_intelligence", return_value=fb):
        allowed, reason = fetcher.evaluate_macro_sector_gate("ASIANPAINT", "LONG")
    assert allowed is True
    assert reason is None
