"""Unit & leakage-prevention tests for the zero-cost News & Event Intelligence Engine."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from agents.market_intelligence.economic_calendar import evaluate_event_risk_window
from agents.market_intelligence.news_engine import (
    get_market_news_intelligence,
    normalize_and_verify_news,
)
from server import app


def test_dedup_invalid_stale_and_future_leak_blocking():
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    raw = [
        {
            "headline": "Bitcoin surges past resistance on ETF inflow",
            "source": "CoinDesk RSS",
            "source_url": "https://www.coindesk.com/a",
            "published_at_utc": (now - timedelta(hours=2)).isoformat(),
            "source_reliability": 0.85,
        },
        # Duplicate headline
        {
            "headline": "Bitcoin surges past resistance on ETF inflow!",
            "source": "Mirror RSS",
            "source_url": "https://example.com/dup",
            "published_at_utc": (now - timedelta(hours=1)).isoformat(),
        },
        # Invalid URL
        {
            "headline": "Fake missing URL",
            "source": "Unknown",
            "source_url": "ftp://bad",
            "published_at_utc": (now - timedelta(hours=1)).isoformat(),
        },
        # Stale headline (> 72h)
        {
            "headline": "Old Bitcoin crash news from last week",
            "source": "CoinDesk RSS",
            "source_url": "https://www.coindesk.com/old",
            "published_at_utc": (now - timedelta(hours=120)).isoformat(),
        },
        # FUTURE headline (must NEVER leak when as_of_utc == now!)
        {
            "headline": "Future Bitcoin hack exploit",
            "source": "CoinDesk RSS",
            "source_url": "https://www.coindesk.com/future",
            "published_at_utc": (now + timedelta(hours=3)).isoformat(),
        },
    ]
    res = normalize_and_verify_news(raw, market="CRYPTO", symbol="BTCUSDT", as_of_utc=now)
    assert res["count"] == 2  # 1 fresh + 1 stale
    assert res["fresh_count"] == 1
    assert res["dedup_skipped"] == 1
    assert res["invalid_skipped"] == 1
    assert res["future_leak_blocked"] == 1
    assert res["aggregate_sentiment"] == "BULLISH"
    assert all("hack" not in it["headline"].lower() for it in res["items"])


def test_conflicting_headlines_produce_mixed_sentiment():
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    raw = [
        {"headline": "Bitcoin rally surge on strong inflow", "source": "CoinDesk", "source_url": "https://example.com/1", "published_at_utc": now.isoformat()},
        {"headline": "Exchange outage and selloff fears pressure Bitcoin", "source": "Fed Press", "source_url": "https://example.com/2", "published_at_utc": now.isoformat()},
    ]
    res = normalize_and_verify_news(raw, market="CRYPTO", symbol="BTCUSDT", as_of_utc=now)
    assert res["aggregate_sentiment"] == "MIXED"


def test_scheduled_event_blackout_and_provider_unavailable():
    now = datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc)
    events = [
        {
            "event_id": "fomc-1",
            "title": "FOMC Rate Decision",
            "impact": "CRITICAL",
            "timestamp_utc": (now + timedelta(minutes=20)).isoformat(),
            "currencies": ["USD"],
            "markets": ["FOREX", "CRYPTO"],
            "source": "Federal Reserve",
        }
    ]
    ev_res = evaluate_event_risk_window(market="CRYPTO", symbol="BTCUSDT", as_of_utc=now, events=events)
    assert ev_res["action"] == "EVENT_BLACKOUT"
    assert ev_res["event_type"] == "SCHEDULED"

    # Unavailable when neither calendar nor news exists
    unavail = evaluate_event_risk_window(market="CRYPTO", symbol="BTCUSDT", as_of_utc=now, events=[], news_available=False)
    assert unavail["action"] == "NORMAL_RISK"  # caller passed explicit []

    # Full engine offline override
    full = get_market_news_intelligence(market="CRYPTO", symbol="BTCUSDT", as_of_utc=now, raw_items_override=[], events_override=[])
    assert full["sentiment"] == "UNKNOWN"


def test_market_news_and_events_api_routes(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(
        "agents.market_intelligence.news_engine.fetch_public_rss_news",
        lambda **kw: ([], {"CoinDesk RSS": "UNAVAILABLE"}),
    )
    monkeypatch.setattr(
        "agents.market_intelligence.economic_calendar.fetch_live_economic_events",
        lambda **kw: ([], "DATA_UNAVAILABLE"),
    )
    r_news = client.get("/api/intelligence/news?market=CRYPTO&symbol=BTCUSDT&force=true")
    assert r_news.status_code == 200
    assert r_news.json()["status"] == "DATA_UNAVAILABLE"
    assert "no-store" in r_news.headers.get("cache-control", "").lower()

    r_ev = client.get("/api/intelligence/events?market=CRYPTO&symbol=BTCUSDT")
    assert r_ev.status_code == 200
    assert r_ev.json()["paper_only"] is True


def test_fluff_filter_easing_pressure_and_fomc_minutes():
    from agents.market_intelligence.news_sentiment import classify_news_item

    now = datetime(2027, 1, 2, 14, 0, tzinfo=timezone.utc)
    raw = [
        {
            "headline": "Her Late Mother Kept 24 Gold Coins in a Box of Christmas Ornaments",
            "source": "Yahoo Finance Gold",
            "source_url": "https://finance.yahoo.com/a",
            "published_at_utc": now.isoformat(),
        },
        {
            "headline": "Could $5,000 in Avalanche or Solana Become $25,000 by 2030?",
            "source": "Yahoo Finance BTC",
            "source_url": "https://finance.yahoo.com/b",
            "published_at_utc": now.isoformat(),
        },
        {
            "headline": "Minutes of the Federal Open Market Committee, December 8-9, 2026",
            "source": "Federal Reserve Press",
            "source_url": "https://www.federalreserve.gov/m",
            "published_at_utc": now.isoformat(),
        },
    ]
    res = normalize_and_verify_news(raw, market="GLOBAL", as_of_utc=now)
    assert res["noise_filtered"] == 2
    assert res["count"] == 1
    assert res["items"][0]["impact"] == "CRITICAL"

    relief = classify_news_item("Bitcoin ETF Selling Falls 75%. Is a Relief Coming?")
    assert relief["sentiment"] != "BEARISH"
