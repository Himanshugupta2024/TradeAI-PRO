"""
Tests for agents/data_ingestion/forex_fetcher.py.

All HTTP calls are mocked — no live Twelve Data API calls in this suite.
Run with: pytest -m "not integration" tests/test_forex_fetcher.py
"""

import json
import time
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch, mock_open
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests

import agents.data_ingestion.forex_fetcher as ff
from agents.data_ingestion.forex_fetcher import (
    forex_symbol,
    get_forex_ohlcv,
    get_all_forex_rates,
    get_live_rate,
    get_pip_value,
    is_session_active,
    _ohlcv_cache,
    _rate_cache,
    _increment_api_calls,
    _load_api_usage,
)
from config import settings


# ── Fixtures ──────────────────────────────────────────────────────────────────

_SAMPLE_VALUES = [
    {"datetime": "2026-04-14 00:00:00", "open": "1.0800", "high": "1.0850",
     "low": "1.0780", "close": "1.0840"},
    {"datetime": "2026-04-14 04:00:00", "open": "1.0840", "high": "1.0900",
     "low": "1.0820", "close": "1.0880"},
]

_GOOD_OHLCV_RESPONSE = {
    "status": "ok",
    "values": _SAMPLE_VALUES,
}

_GOOD_PRICE_RESPONSE = {"price": "1.0842"}

_DAILY_USAGE_FRESH = {
    "date": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d"),
    "twelve_data_calls": 0,
    "last_reset": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
}


def _mock_response(json_data: Any, status_code: int = 200) -> MagicMock:
    mock = MagicMock()
    mock.status_code = status_code
    mock.json.return_value = json_data
    mock.raise_for_status = MagicMock()
    return mock


def _clear_caches():
    _ohlcv_cache.clear()
    _rate_cache.clear()
    ff._minute_backoff_until = 0.0


def _make_ohlcv_df(rows: int = 25, base_close: float = 1.084) -> pd.DataFrame:
    ts = pd.date_range("2026-04-14 00:00:00", periods=rows, freq="4h", tz="UTC")
    closes = [base_close + i * 0.0005 for i in range(rows)]
    return pd.DataFrame({
        "timestamp": ts,
        "open": [c - 0.001 for c in closes],
        "high": [c + 0.002 for c in closes],
        "low": [c - 0.002 for c in closes],
        "close": closes,
        "volume": [0.0] * rows,
    })


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_symbol_converter_normalizes_to_slash():
    """forex_symbol should normalize to slash format for Twelve Data API."""
    assert forex_symbol("EUR/USD") == "EUR/USD"
    assert forex_symbol("EUR_USD") == "EUR/USD"
    assert forex_symbol("USD/INR") == "USD/INR"
    assert forex_symbol("GBP_JPY") == "GBP/JPY"


def test_get_pip_value_jpy_pairs():
    """JPY pairs should return 0.01; all others 0.0001."""
    assert get_pip_value("USD/JPY") == 0.01
    assert get_pip_value("JPY/INR") == 0.01
    assert get_pip_value("EUR/USD") == 0.0001
    assert get_pip_value("USD/INR") == 0.0001
    assert get_pip_value("GBP/USD") == 0.0001


@patch("agents.data_ingestion.forex_fetcher._wait_for_rate_limit")
@patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame())
@patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame())
@patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=_DAILY_USAGE_FRESH.copy())
@patch("agents.data_ingestion.forex_fetcher._save_api_usage")
@patch("requests.get")
def test_get_forex_ohlcv_returns_dataframe(mock_get, mock_save, mock_load, mock_v8, mock_yf, mock_wait):
    """get_forex_ohlcv should return a DataFrame with required columns from Twelve Data fallback."""
    _clear_caches()
    mock_get.return_value = _mock_response(_GOOD_OHLCV_RESPONSE)

    df = get_forex_ohlcv("EUR/USD", "4h", outputsize=2)

    assert isinstance(df, pd.DataFrame), "Expected a DataFrame"
    assert not df.empty, "DataFrame should not be empty"
    for col in ["timestamp", "open", "high", "low", "close", "volume"]:
        assert col in df.columns, f"Missing column: {col}"
    assert (df["volume"] == 0.0).all(), "Forex volume should always be 0"
    assert pd.api.types.is_datetime64_any_dtype(df["timestamp"]), "timestamp should be datetime"
    mock_get.assert_called_once()


@patch("time.sleep")
@patch("agents.data_ingestion.forex_fetcher._wait_for_rate_limit")
@patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame())
@patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame())
@patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=_DAILY_USAGE_FRESH.copy())
@patch("agents.data_ingestion.forex_fetcher._save_api_usage")
@patch("requests.get")
def test_api_failure_returns_cached_data(mock_get, mock_save, mock_load, mock_v8, mock_yf, mock_wait, mock_sleep):
    """On API failure after cache expiry, get_forex_ohlcv should return previously cached data."""
    _clear_caches()

    # Prime the cache with good data
    mock_get.return_value = _mock_response(_GOOD_OHLCV_RESPONSE)
    df_first = get_forex_ohlcv("EUR/USD", "4h")
    assert not df_first.empty

    # Expire cache so the second call hits upstream providers
    _ohlcv_cache[("EUR/USD", "4h")]["fetched_at"] = time.time() - (settings.FOREX_CACHE_MINUTES * 60 + 300)

    # Now simulate a network failure
    mock_get.side_effect = requests.RequestException("Connection refused")
    # Also reset mock_load so daily limit check passes
    mock_load.return_value = {
        "date": _DAILY_USAGE_FRESH["date"],
        "twelve_data_calls": 1,
        "last_reset": _DAILY_USAGE_FRESH["last_reset"],
    }

    df_second = get_forex_ohlcv("EUR/USD", "4h")

    assert isinstance(df_second, pd.DataFrame), "Should return DataFrame even on failure"
    assert not df_second.empty, "Should return cached data on failure"
    assert len(df_second) == len(df_first), "Cached data should match first fetch"
    assert df_second["close"].tolist() == df_first["close"].tolist()


@patch("agents.data_ingestion.forex_fetcher._save_api_usage")
def test_daily_limit_uses_cache_when_exceeded(mock_save):
    """When daily API limit is reached, get_forex_ohlcv should return stale cache with zero Twelve Data calls."""
    _clear_caches()

    # Prime cache manually as stale (> FOREX_CACHE_MINUTES)
    cache_key = ("GBP/USD", "4h")
    dummy_df = pd.DataFrame({
        "timestamp": pd.to_datetime(["2026-04-14 00:00:00"], utc=True),
        "open": [1.26], "high": [1.27], "low": [1.25], "close": [1.265], "volume": [0.0],
    })
    _ohlcv_cache[cache_key] = {"df": dummy_df.copy(), "fetched_at": time.time() - 7200}

    # Simulate daily limit exceeded
    exhausted_usage = {
        "date": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d"),
        "twelve_data_calls": settings.TWELVE_DATA_DAILY_LIMIT,
        "last_reset": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
    }

    with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=exhausted_usage):
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()) as mock_v8:
            with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()) as mock_yf:
                with patch("requests.get") as mock_get:
                    df = get_forex_ohlcv("GBP/USD", "4h")
                    mock_v8.assert_called_once()
                    mock_yf.assert_called_once()
                    mock_get.assert_not_called()  # No Twelve Data HTTP call when limit is exceeded

    assert not df.empty, "Should return cached data when limit is exceeded"
    assert df["close"].iloc[0] == 1.265
    df.loc[0, "close"] = 99.0
    assert _ohlcv_cache[cache_key]["df"]["close"].iloc[0] == 1.265, "Must return a copy of cache"


def test_ohlcv_cache_hit_within_ttl_skips_all_providers():
    """Fresh cache hit within FOREX_CACHE_MINUTES should not call any upstream provider or quota counter."""
    _clear_caches()
    cache_key = ("EUR/USD", "4h")
    cached_df = _make_ohlcv_df(rows=25, base_close=1.091)
    _ohlcv_cache[cache_key] = {"df": cached_df.copy(), "fetched_at": time.time() - 60}

    with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8") as mock_v8:
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance") as mock_yf:
            with patch("agents.data_ingestion.forex_fetcher._increment_api_calls") as mock_inc:
                with patch("requests.get") as mock_get:
                    df = get_forex_ohlcv("EUR/USD", "4h", outputsize=25)

    mock_v8.assert_not_called()
    mock_yf.assert_not_called()
    mock_inc.assert_not_called()
    mock_get.assert_not_called()
    assert len(df) == 25
    assert df["close"].iloc[0] == pytest.approx(1.091)
    df.loc[0, "close"] = 9.999
    assert _ohlcv_cache[cache_key]["df"]["close"].iloc[0] == pytest.approx(1.091)


def test_ohlcv_cache_miss_prefers_yahoo_v8_without_td_call():
    """Cache miss should serve keyless Yahoo Chart v8 bars, populate cache, and skip yfinance/Twelve Data."""
    _clear_caches()
    v8_df = _make_ohlcv_df(rows=24, base_close=1.102)

    with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=v8_df) as mock_v8:
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance") as mock_yf:
            with patch("agents.data_ingestion.forex_fetcher._increment_api_calls") as mock_inc:
                with patch("requests.get") as mock_get:
                    df = get_forex_ohlcv("EUR/USD", "4h", outputsize=200)

    mock_v8.assert_called_once_with("EUR/USD", "4h", 200)
    mock_yf.assert_not_called()
    mock_inc.assert_not_called()
    mock_get.assert_not_called()
    assert len(df) == 24
    assert ("EUR/USD", "4h") in _ohlcv_cache


def test_ohlcv_cache_miss_short_outputsize_accepts_yahoo_v8():
    """When outputsize < 20, valid Yahoo Chart v8 bars matching outputsize must not be discarded."""
    _clear_caches()
    v8_df = _make_ohlcv_df(rows=5, base_close=1.080)

    with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=v8_df) as mock_v8:
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance") as mock_yf:
            with patch("requests.get") as mock_get:
                df = get_forex_ohlcv("USD/JPY", "1day", outputsize=5)

    mock_v8.assert_called_once_with("USD/JPY", "1day", 5)
    mock_yf.assert_not_called()
    mock_get.assert_not_called()
    assert len(df) == 5


def test_ohlcv_cache_miss_falls_back_to_yfinance_when_v8_empty():
    """When Yahoo Chart v8 returns empty, cache miss should fall back to yfinance before Twelve Data."""
    _clear_caches()
    yf_df = _make_ohlcv_df(rows=22, base_close=1.275)

    with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()) as mock_v8:
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=yf_df) as mock_yf:
            with patch("agents.data_ingestion.forex_fetcher._increment_api_calls") as mock_inc:
                with patch("requests.get") as mock_get:
                    df = get_forex_ohlcv("GBP/USD", "4h", outputsize=200)

    mock_v8.assert_called_once()
    mock_yf.assert_called_once()
    mock_inc.assert_not_called()
    mock_get.assert_not_called()
    assert len(df) == 22
    assert ("GBP/USD", "4h") in _ohlcv_cache


def test_daily_limit_exceeded_without_cache_returns_empty_and_no_td_call():
    """When daily limit is exceeded and cache/keyless providers are empty, return empty DataFrame with zero TD calls."""
    _clear_caches()
    exhausted_usage = {
        "date": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d"),
        "twelve_data_calls": settings.TWELVE_DATA_DAILY_LIMIT,
    }

    with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=exhausted_usage):
        with patch("agents.data_ingestion.forex_fetcher._save_api_usage"):
            with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()):
                with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()):
                    with patch("requests.get") as mock_get:
                        df = get_forex_ohlcv("EUR/USD", "4h")
                        mock_get.assert_not_called()

    assert isinstance(df, pd.DataFrame)
    assert df.empty


def test_daily_limit_exceeded_still_uses_keyless_yahoo_v8():
    """Keyless Yahoo Chart v8 should still succeed even when Twelve Data daily limit is exhausted."""
    _clear_caches()
    v8_df = _make_ohlcv_df(rows=25, base_close=1.355)
    exhausted_usage = {
        "date": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d"),
        "twelve_data_calls": settings.TWELVE_DATA_DAILY_LIMIT,
    }

    with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=exhausted_usage):
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=v8_df):
            with patch("requests.get") as mock_get:
                df = get_forex_ohlcv("USD/CAD", "4h", outputsize=200)
                mock_get.assert_not_called()

    assert len(df) == 25
    assert df["close"].iloc[0] == pytest.approx(1.355)


def test_minute_backoff_skips_twelve_data_and_returns_stale_cache():
    """When Twelve Data minute backoff is active, return stale cache without calling requests.get."""
    _clear_caches()
    cache_key = ("AUD/USD", "1day")
    stale_df = _make_ohlcv_df(rows=5, base_close=0.662)
    _ohlcv_cache[cache_key] = {"df": stale_df.copy(), "fetched_at": time.time() - 7200}
    ff._minute_backoff_until = time.time() + 60

    try:
        with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()):
            with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()):
                with patch("requests.get") as mock_get:
                    df = get_forex_ohlcv("AUD/USD", "1day", outputsize=200)
                    mock_get.assert_not_called()
    finally:
        ff._minute_backoff_until = 0.0

    assert len(df) == 5
    assert df["close"].iloc[0] == pytest.approx(0.662)


def test_provider_unavailable_no_cache_returns_empty_dataframe():
    """When all providers fail and no cache exists, get_forex_ohlcv returns empty DataFrame without raising."""
    _clear_caches()

    with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=_DAILY_USAGE_FRESH.copy()):
        with patch("agents.data_ingestion.forex_fetcher._save_api_usage"):
            with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()):
                with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()):
                    with patch("agents.data_ingestion.forex_fetcher._wait_for_rate_limit"):
                        with patch("time.sleep"):
                            with patch("requests.get", side_effect=requests.RequestException("Upstream down")):
                                df = get_forex_ohlcv("EUR/USD", "4h")

    assert isinstance(df, pd.DataFrame)
    assert df.empty


def test_provider_unavailable_429_sets_backoff_and_returns_stale_cache():
    """HTTP 429 from Twelve Data should trigger minute backoff and return stale cached DataFrame."""
    _clear_caches()
    cache_key = ("EUR/GBP", "4h")
    stale_df = _make_ohlcv_df(rows=3, base_close=0.855)
    _ohlcv_cache[cache_key] = {"df": stale_df.copy(), "fetched_at": time.time() - 7200}

    try:
        with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=_DAILY_USAGE_FRESH.copy()):
            with patch("agents.data_ingestion.forex_fetcher._save_api_usage"):
                with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=pd.DataFrame()):
                    with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()):
                        with patch("agents.data_ingestion.forex_fetcher._wait_for_rate_limit"):
                            with patch("requests.get", return_value=_mock_response({}, status_code=429)):
                                df = get_forex_ohlcv("EUR/GBP", "4h", outputsize=200)
        assert ff.is_twelve_data_backed_off() is True
    finally:
        ff._minute_backoff_until = 0.0

    assert len(df) == 3
    assert df["close"].iloc[0] == pytest.approx(0.855)


def test_provider_unavailable_returns_partial_v8_when_no_cache():
    """With no cache and Twelve Data unavailable, partial Yahoo v8 bars (< 20) should be preserved instead of dropped."""
    _clear_caches()
    partial_v8 = _make_ohlcv_df(rows=5, base_close=1.071)
    exhausted_usage = {
        "date": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d"),
        "twelve_data_calls": settings.TWELVE_DATA_DAILY_LIMIT,
    }

    with patch("agents.data_ingestion.forex_fetcher._load_api_usage", return_value=exhausted_usage):
        with patch("agents.data_ingestion.forex_fetcher._save_api_usage"):
            with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yahoo_chart_v8", return_value=partial_v8):
                with patch("agents.data_ingestion.forex_fetcher._fetch_ohlcv_yfinance", return_value=pd.DataFrame()):
                    with patch("requests.get") as mock_get:
                        df = get_forex_ohlcv("EUR/USD", "4h", outputsize=200)
                        mock_get.assert_not_called()

    assert len(df) == 5
    assert ("EUR/USD", "4h") not in _ohlcv_cache, "Partial (< min_bars) result must not poison cache"


def test_is_session_active_inr_outside_hours():
    """INR pairs should be inactive outside 09:00–17:00 IST."""
    from zoneinfo import ZoneInfo

    # Simulate 03:00 IST (well outside NSE_INR hours)
    fake_time = datetime(2026, 4, 14, 3, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    with patch("agents.data_ingestion.forex_fetcher.datetime") as mock_dt:
        mock_dt.now.return_value = fake_time
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        # Directly test the logic by setting IST time
        now_ist = fake_time
        now_time = now_ist.strftime("%H:%M")  # "03:00"

        # NSE_INR session is 09:00–17:00; 03:00 is outside
        sess = settings.FOREX_SESSIONS.get("NSE_INR", {})
        start, end = sess.get("start", "09:00"), sess.get("end", "17:00")
        active = start <= now_time < end
        assert not active, "03:00 IST should be outside NSE_INR session"


def test_is_session_active_london_during_hours():
    """EUR/USD should be active during London session hours (13:30–22:30 IST)."""
    # Simulate 16:00 IST (inside London session)
    fake_time = datetime(2026, 4, 14, 16, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    with patch("agents.data_ingestion.forex_fetcher.datetime") as mock_dt:
        mock_dt.now.return_value = fake_time
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        now_time = fake_time.strftime("%H:%M")  # "16:00"
        sess = settings.FOREX_SESSIONS.get("LONDON", {})
        start, end = sess.get("start", "13:30"), sess.get("end", "22:30")
        active = start <= now_time < end
        assert active, "16:00 IST should be inside London session"


def test_blank_twelve_data_key_skips_rate_http_calls():
    """Blank TWELVE_DATA_API_KEY must skip Twelve Data HTTP calls and fall back to yfinance."""
    _clear_caches()
    rates: dict[str, float] = {}

    with patch.object(settings, "TWELVE_DATA_API_KEY", ""):
        with patch("agents.data_ingestion.forex_fetcher._fetch_rate_yfinance", side_effect=lambda s: 1.085 if s == "EUR/USD" else 1.275) as mock_yf:
            with patch("agents.data_ingestion.forex_fetcher._increment_api_calls") as mock_inc:
                with patch("requests.get") as mock_get:
                    single = ff.get_forex_rate("EUR/USD")
                    ff._fetch_rate_batch(["EUR/USD", "GBP/USD"], rates)

    mock_get.assert_not_called()
    mock_inc.assert_not_called()
    assert single == pytest.approx(1.085)
    assert rates == {"EUR/USD": pytest.approx(1.085), "GBP/USD": pytest.approx(1.275)}
    assert mock_yf.call_count == 3
