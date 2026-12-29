"""
Regression tests for Crypto, Forex, and Futures/F&O hardening fixes.

Designed to run offline with zero network calls and cleanly handle environments
without optional httpx/TestClient dependencies.
"""
from __future__ import annotations

import math
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

_IST = ZoneInfo("Asia/Kolkata")


# ── Crypto ───────────────────────────────────────────────────────────────────

def test_binance_ws_rotates_vision_mirror_first():
    from agents.data_ingestion.binance_ws import WS_BASE_URLS, BinanceWebSocket

    assert WS_BASE_URLS[0] == "wss://data-stream.binance.vision"
    assert "wss://stream.binance.com:9443" in WS_BASE_URLS

    ws = BinanceWebSocket(symbols=["BTC/USDT"], timeframes=["5m"])
    u0 = ws._build_stream_url(WS_BASE_URLS[0])
    u1 = ws._build_stream_url(WS_BASE_URLS[1])
    assert u0.startswith("wss://data-stream.binance.vision/stream?streams=btcusdt@kline_5m")
    assert u1.startswith("wss://stream.binance.com:9443/stream?streams=btcusdt@kline_5m")


def test_crypto_sentiment_error_backoff_and_stale_cache():
    import agents.ai_engine.crypto_sentiment as cs

    orig = dict(cs._cache)
    try:
        cs._cache.update({"data": None, "fetched_at": 0.0, "error_until": 0.0})
        with patch("requests.get", side_effect=OSError("offline")) as mock_get:
            r1 = cs.get_fear_greed_index()
            r2 = cs.get_fear_greed_index()
            assert r1["source"] == "unavailable"
            assert r2["source"] == "unavailable"
            # Second call within 60s error backoff must NOT hit network again
            assert mock_get.call_count == 1

        # Stale cached value is served during outage backoff
        cs._cache.update({
            "data": cs._interpret(20, "Extreme Fear", source="api"),
            "fetched_at": 0.0,
            "error_until": 0.0,
        })
        with patch("requests.get", side_effect=OSError("timeout")):
            stale = cs.get_fear_greed_index()
            assert stale["source"] == "cache"
            assert stale["value"] == 20
    finally:
        cs._cache.clear()
        cs._cache.update(orig)


# ── Forex ────────────────────────────────────────────────────────────────────

def test_forex_weekend_session_alignment():
    import agents.data_ingestion.forex_fetcher as ff

    sat = datetime(2026, 12, 26, 16, 0, tzinfo=_IST)  # Saturday
    sun_day = datetime(2026, 12, 27, 16, 0, tzinfo=_IST)  # Sunday pre-open
    sun_late = datetime(2026, 12, 27, 23, 30, tzinfo=_IST)  # Sunday after 23:00 IST

    for fake_dt, expected_fx, expected_inr in (
        (sat, False, False),
        (sun_day, False, False),
        (sun_late, True, False),
    ):
        with patch("agents.data_ingestion.forex_fetcher.datetime") as mock_dt:
            mock_dt.now.return_value = fake_dt
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            fx_open, _ = ff.is_session_active("EUR/USD")
            inr_open, _ = ff.is_session_active("USD/INR")
            assert fx_open is expected_fx, f"EUR/USD mismatch at {fake_dt}"
            assert inr_open is expected_inr, f"USD/INR mismatch at {fake_dt}"


def test_forex_rates_source_and_no_empty_strength_cache():
    import agents.data_ingestion.forex_fetcher as ff

    orig_rate_cache = dict(ff._rate_cache)
    orig_cs = dict(ff._currency_strength_cache)
    try:
        ff._rate_cache.clear()
        ff._currency_strength_cache.clear()
        ff._currency_strength_cache.update({"data": None, "fetched_at": 0.0})

        with patch("agents.data_ingestion.forex_fetcher._fetch_rates_yfinance_batch", return_value={"EUR/USD": 1.09, "USD/INR": 86.5}), \
             patch("agents.data_ingestion.forex_fetcher.is_twelve_data_backed_off", return_value=True):
            rates = ff.get_all_forex_rates()
            assert rates["EUR/USD"] == 1.09
            assert ff.get_last_rates_source() == "yfinance"

        # Empty yfinance download must NOT poison _currency_strength_cache with all-zeros
        empty_df = pd.DataFrame()
        with patch("yfinance.download", return_value=empty_df):
            ff.compute_currency_strengths()
        assert ff._currency_strength_cache["data"] is None
    finally:
        ff._rate_cache.clear()
        ff._rate_cache.update(orig_rate_cache)
        ff._currency_strength_cache.clear()
        ff._currency_strength_cache.update(orig_cs)


def test_forex_scanner_honest_spread_and_nan_safe_divergence():
    from agents.market_intelligence.forex_scanner import scan_forex_setup

    timestamps = pd.date_range("2026-01-01", periods=80, freq="4h", tz="UTC")
    closes = [1.08 + i * 0.0002 for i in range(80)]
    df_4h = pd.DataFrame({
        "timestamp": timestamps,
        "open": [c - 0.0004 for c in closes],
        "high": [c + 0.001 for c in closes],
        "low": [c - 0.001 for c in closes],
        "close": closes,
        "volume": [0.0] * 80,
    })
    d_ts = pd.date_range("2025-11-01", periods=60, freq="1D", tz="UTC")
    d_closes = [1.05 + i * 0.001 for i in range(60)]
    df_1d = pd.DataFrame({
        "timestamp": d_ts,
        "open": [c - 0.0005 for c in d_closes],
        "high": [c + 0.002 for c in d_closes],
        "low": [c - 0.002 for c in d_closes],
        "close": d_closes,
        "volume": [0.0] * 60,
    })

    with patch("agents.market_intelligence.forex_scanner.is_session_active", return_value=(True, "LONDON")):
        setup = scan_forex_setup("EUR/USD", df_4h, df_1d, return_skipped=True)
    assert setup is not None
    assert setup.indicators["spread_status"] == "ESTIMATED_MODEL"
    assert setup.indicators["spread_bps_est"] > 0
    assert not math.isnan(setup.indicators["adx"])


def test_forex_position_sizing_multi_currency_pip_values():
    import agents.data_ingestion.forex_fetcher as ff
    from agents.execution.position_sizing import calculate_forex_position

    orig = dict(ff._rate_cache)
    try:
        ff._rate_cache.clear()
        ff._rate_cache.update({
            "USD/INR": {"rate": 88.0, "fetched_at": 1e12},
            "JPY/INR": {"rate": 0.58, "fetched_at": 1e12},
            "GBP/INR": {"rate": 112.0, "fetched_at": 1e12},
        })
        eur_usd = calculate_forex_position("EUR/USD", entry=1.0840, sl=1.0800, account_balance=500_000, risk_pct=0.01)
        usd_jpy = calculate_forex_position("USD/JPY", entry=152.40, sl=152.00, account_balance=500_000, risk_pct=0.01)
        usd_inr = calculate_forex_position("USD/INR", entry=88.00, sl=87.60, account_balance=500_000, risk_pct=0.01)

        assert 0.01 <= eur_usd["lot_size"] <= 1.0
        assert 0.01 <= usd_jpy["lot_size"] <= 1.0
        # 1 pip USD/JPY (~580 INR) < 1 pip EUR/USD (~880 INR), so USD/JPY gets larger lot size for equal SL pips
        assert usd_jpy["lot_size"] > eur_usd["lot_size"]
        assert usd_inr["lot_size"] > 0.01
    finally:
        ff._rate_cache.clear()
        ff._rate_cache.update(orig)


# ── Futures & F&O ────────────────────────────────────────────────────────────

def test_option_chain_zero_oi_and_prev_oi_guards():
    from feed.option_chain import OptionChain

    chain = OptionChain("NIFTY")
    chain.update_by_strike(24000.0, "pe", ltp=20.0, oi=10000, volume=500)
    chain.update_by_strike(24000.0, "pe", ltp=22.0, oi=12500, volume=600)
    chain.update_by_strike(24100.0, "pe", ltp=30.0, oi=8000, volume=400)
    chain.update_by_strike(24200.0, "pe", ltp=40.0, oi=4000, volume=200)

    # Zero CE OI everywhere -> ce_wall must be None and pcr_oi must be None (not 24500.0!)
    ce_wall, pe_wall = chain.get_walls()
    assert ce_wall is None
    assert pe_wall == 24000.0
    assert chain.strikes[24000.0]["pe"]["prev_oi"] == 10000
    assert chain.strikes[24000.0]["pe"]["oi"] == 12500

    pcr = chain.get_pcr()
    assert pcr["pcr_oi"] is None
    assert pcr["pcr_volume"] is None

    empty_chain = OptionChain("EMPTY")
    for k in (100.0, 200.0, 300.0):
        empty_chain.register_strike(k, "ce", str(k))
    assert empty_chain.get_max_pain() is None
    assert empty_chain.get_walls() == (None, None)
    assert empty_chain.get_pcr()["pcr_oi"] == 0.0


def test_fno_iv_bisection_fallback_and_scaled_implied_move():
    from feed.fno_analytics import FNOAnalyticsEngine, bs_price, calculate_implied_volatility

    # Deep-OTM option with very low initial vega where Newton struggles -> bisection recovers IV accurately
    spot, strike, t, r, sigma = 2500.0, 3400.0, 15.0 / 365.0, 0.068, 0.45
    price = bs_price(spot, strike, t, r, sigma, is_call=True)
    recovered = calculate_implied_volatility(price, spot, strike, t, r, is_call=True)
    assert recovered is not None
    assert abs(recovered - sigma) < 0.01

    # Also test standard ATM round-trip and arbitrage-violating prices
    atm_price = bs_price(2500.0, 2500.0, t, r, 0.24, is_call=False)
    atm_iv = calculate_implied_volatility(atm_price, 2500.0, 2500.0, t, r, is_call=False)
    assert atm_iv is not None and abs(atm_iv - 0.24) < 0.002

    # Arbitrage-violating price returns None (never a garbage clamped sigma)
    assert calculate_implied_volatility(spot + 100.0, spot, strike, t, r, is_call=True) is None
    assert calculate_implied_volatility(10.0, 2500.0, 2000.0, t, r, is_call=True) is None

    engine = FNOAnalyticsEngine()
    ch = engine.get_or_create_chain("RELIANCE")
    ch.update_by_strike(2500.0, "ce", ltp=30.0, oi=10000)
    ch.update_by_strike(2500.0, "pe", ltp=30.0, oi=10000)
    res = engine.compute_symbol_analytics("RELIANCE", spot=2500.0, days_to_expiry=5.0)
    assert res["implied_move_expiry_pct"] == 2.40
    assert res["implied_move_1d_scaled_pct"] == pytest.approx(2.40 / math.sqrt(5.0), abs=0.02)


def test_derivatives_oi_cache_isolated_per_index():
    import asyncio
    import agents.data_ingestion.derivatives_oi as doi

    orig = dict(doi._oi_cache_by_symbol)
    try:
        doi._oi_cache_by_symbol.clear()

        def _fake_fetch(idx):
            return {"index_symbol": idx, "pcr": 1.3 if "BANK" in idx else 0.9, "status": "ok"}

        with patch("agents.data_ingestion.derivatives_oi._fetch_derivatives_sync", side_effect=_fake_fetch):
            r1 = asyncio.run(doi.get_derivatives_intelligence("NIFTY"))
            r2 = asyncio.run(doi.get_derivatives_intelligence("BANKNIFTY"))
            assert r1["index_symbol"] == "NIFTY"
            assert r2["index_symbol"] == "BANKNIFTY"
            assert r1["pcr"] != r2["pcr"]
    finally:
        doi._oi_cache_by_symbol.clear()
        doi._oi_cache_by_symbol.update(orig)


def test_fno_features_safe_against_none_nan_inf():
    from agents.ai_engine.fno_features import FNO_FEATURE_NAMES, extract_scale_free_fno_features

    dirty = {
        "ce_wall": None,
        "pe_wall": float("nan"),
        "pcr_oi": float("inf"),
        "pcr_change_5d": None,
        "implied_move_5d_pct": "bad",
        "basis_z": None,
        "iv_rank": float("nan"),
        "iv_skew": None,
        "oi_quadrant": "LONG_BUILDUP",
        "rollover_pct": None,
        "vix": None,
    }
    feats = extract_scale_free_fno_features("INFY", spot=1500.0, atr=float("nan"), fno_telemetry=dirty, future_price=None, vix=None)
    assert set(feats.keys()) == set(FNO_FEATURE_NAMES)
    assert feats["fno_oi_quadrant"] == 1.0
    for k, v in feats.items():
        assert math.isfinite(v), f"Non-finite feature {k}: {v}"
