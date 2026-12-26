"""Offline unit tests for Phase 2 Crypto derivatives & Forex event blackout gate."""
from __future__ import annotations

import urllib.error
from datetime import datetime, timedelta, timezone

from agents.data_ingestion.binance_http import (
    is_host_in_cooldown,
    reset_binance_geo_cooldown,
)
from agents.data_ingestion.crypto_derivatives import (
    classify_funding_signal,
    fetch_crypto_derivatives_snapshot,
    normalize_perp_symbol,
    reset_crypto_derivatives_cache,
)
from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout


def test_crypto_derivatives_live_and_funding_signals():
    reset_binance_geo_cooldown()
    reset_crypto_derivatives_cache()

    assert normalize_perp_symbol("btc") == "BTCUSDT"
    assert normalize_perp_symbol("eth/usdt") == "ETHUSDT"
    assert normalize_perp_symbol("INVALID$%") == ""
    assert classify_funding_signal(0.0008) == "LONG_CROWDED_VETO"
    assert classify_funding_signal(-0.0006) == "SHORT_CROWDED_SQUEEZE_WATCH"
    assert classify_funding_signal(0.0001) == "NEUTRAL"
    assert classify_funding_signal(None) == "UNAVAILABLE"

    def fake_fetcher(url: str, timeout: float):
        if "premiumIndex" in url:
            return {
                "symbol": "BTCUSDT",
                "lastFundingRate": "0.00075",
                "markPrice": "95100.0",
                "indexPrice": "95000.0",
                "nextFundingTime": 1766764800000,
            }
        if "openInterest" in url:
            return {"symbol": "BTCUSDT", "openInterest": "12000.5"}
        raise AssertionError(f"Unexpected URL {url}")

    snap = fetch_crypto_derivatives_snapshot("BTC/USDT", fetcher=fake_fetcher, force_refresh=True)
    assert snap["status"] == "live"
    assert snap["oi_mode"] == "LIVE_OI"
    assert snap["funding_signal"] == "LONG_CROWDED_VETO"
    assert snap["basis_pct"] == 0.1053
    assert snap["open_interest_usd"] == round(12000.5 * 95100.0, 2)


def test_crypto_derivatives_geo_block_returns_unavailable_honestly():
    reset_binance_geo_cooldown()
    reset_crypto_derivatives_cache()

    def blocked_fetcher(url: str, timeout: float):
        raise urllib.error.HTTPError(url, 451, "Unavailable For Legal Reasons", hdrs=None, fp=None)

    snap = fetch_crypto_derivatives_snapshot("ETHUSDT", fetcher=blocked_fetcher, force_refresh=True)
    assert snap["status"] == "unavailable"
    assert snap["oi_mode"] == "PRICE_VOLUME_ONLY"
    assert snap["funding_rate"] is None
    assert snap["open_interest_usd"] is None
    assert is_host_in_cooldown("https://fapi.binance.com") is True


def test_forex_event_blackout_gate_honesty():
    now_utc = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

    # Static fallback RSS must NEVER claim CLEAR
    fb = assess_forex_event_blackout(
        "USD/INR",
        news_items=[{"category": "INDIA_MACRO", "title": "RBI keeps focus on inflation", "pub_date": ""}],
        feed_source="FALLBACK",
        now_utc=now_utc,
    )
    assert fb["event_risk"] == "UNAVAILABLE"
    assert fb["paper_only"] is True

    # Live RSS with recent FOMC/RBI headline -> EVENT_RISK_SKIP
    recent_str = (now_utc - timedelta(hours=6)).strftime("%a, %d %b %Y")
    hit = assess_forex_event_blackout(
        "USD/INR",
        news_items=[{"category": "US_FED", "title": "FOMC signals cautious Fed rate outlook", "pub_date": recent_str}],
        feed_source="LIVE",
        now_utc=now_utc,
    )
    assert hit["event_risk"] == "EVENT_RISK_SKIP"
    assert hit["allow_paper_entry"] is False
    assert hit["matched_headlines"][0]["keyword"] == "FOMC"

    # Live RSS with stale headline (>36h) -> CLEAR
    old_str = (now_utc - timedelta(days=5)).strftime("%a, %d %b %Y")
    clr = assess_forex_event_blackout(
        "EUR/USD",
        news_items=[{"category": "US_FED", "title": "FOMC minutes released last week", "pub_date": old_str}],
        feed_source="LIVE",
        now_utc=now_utc,
    )
    assert clr["event_risk"] == "CLEAR"
    assert clr["allow_paper_entry"] is True

    # Live RSS unrelated headline -> CLEAR
    unrel = assess_forex_event_blackout(
        "EUR/GBP",
        news_items=[{"category": "INDIA_MACRO", "title": "RBI holds repo rate steady", "pub_date": recent_str}],
        feed_source="LIVE",
        now_utc=now_utc,
    )
    assert unrel["event_risk"] == "CLEAR"
