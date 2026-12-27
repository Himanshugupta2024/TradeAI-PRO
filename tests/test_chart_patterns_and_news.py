"""Tests for zero-lookahead chart patterns, MACD/RSI divergence, negation-aware news & TA API."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from agents.market_intelligence.chart_patterns import analyze_technical_confluence, calc_macd
from agents.market_intelligence.news_engine import normalize_and_verify_news
from agents.market_intelligence.news_sentiment import classify_news_item
from server import app


def test_double_bottom_and_support_wick_defenses_flag_short_conflict():
    # Build 60-bar series with clear twin lows (~100) + repeated lower-wick rejections
    o, h, l, c, v = [], [], [], [], []
    for i in range(60):
        base = 104.0
        if i == 20:
            o.append(102.0); h.append(102.5); l.append(99.5); c.append(102.2); v.append(200.0)
        elif i == 30:
            o.append(105.0); h.append(108.5); l.append(104.5); c.append(107.8); v.append(250.0)
        elif i == 42:
            o.append(102.0); h.append(102.5); l.append(99.7); c.append(102.2); v.append(200.0)
        elif i in (50, 54, 57):
            # Repeated hammer/lower-wick defenses above swing low
            o.append(102.6); h.append(103.2); l.append(100.2); c.append(102.9); v.append(130.0)
        else:
            o.append(base); h.append(base + 0.8); l.append(base - 0.8); c.append(base + 0.1); v.append(100.0)

    rep = analyze_technical_confluence(
        opens=o, highs=h, lows=l, closes=c, volumes=v, proposed_direction="SHORT",
    )
    assert rep["status"] == "OK"
    pat_names = {p["pattern"] for p in rep["patterns"]}
    assert "DOUBLE_BOTTOM" in pat_names
    assert rep["support_defenses"] >= 3
    assert rep["counter_pattern_conflict"] is True
    assert any("support defenses" in msg or "DOUBLE_BOTTOM" in msg or "bullish chart pattern" in msg for msg in rep["conflicts"])


def test_macd_and_negation_aware_weighted_news_sentiment():
    rising = [100.0 + i * 0.8 for i in range(50)]
    m = calc_macd(rising)
    assert m["line"] is not None and m["hist"] is not None

    neg = classify_news_item("Bitcoin avoids crash after spot ETF inflows surge", source_reliability=0.85, age_hours=2.0, symbol_matched=True)
    assert neg["sentiment"] == "BULLISH"
    assert neg["impact"] in ("HIGH_IMPACT", "CRITICAL")

    # One fresh CRITICAL bearish headline must outweigh 4 stale/low-impact neutral headlines
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    items = [
        {
            "headline": "RBI announces emergency rate hike after inflation rises",
            "source": "RBI Press Releases",
            "source_url": "https://www.rbi.org.in/1",
            "published_at_utc": "2026-12-27T09:00:00+00:00",
            "source_reliability": 0.98,
        },
        *[
            {
                "headline": f"Quiet market recap note number {i}",
                "source": "Blog",
                "source_url": f"https://example.com/{i}",
                "published_at_utc": "2026-12-27T01:00:00+00:00",
                "source_reliability": 0.4,
            }
            for i in range(4)
        ],
    ]
    norm = normalize_and_verify_news(items, market="NSE_EQUITY", symbol="NIFTY", as_of_utc=now)
    assert norm["aggregate_sentiment"] == "BEARISH"
    assert norm["aggregate_impact"] == "CRITICAL"
    assert "RBI" in norm["items"][0]["source"]


def test_ta_analysis_api_contract(monkeypatch):
    from datetime import timedelta

    t0 = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
    fake_bars = {
        "t": [t0 + timedelta(hours=i) for i in range(80)],
        "o": [100.0 + (i % 5) * 0.1 for i in range(80)],
        "h": [101.2 + (i % 5) * 0.1 for i in range(80)],
        "l": [98.8 + (i % 5) * 0.1 for i in range(80)],
        "c": [100.3 + (i % 5) * 0.1 for i in range(80)],
        "v": [500.0] * 80,
    }
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda sym, tf, lim: fake_bars)
    monkeypatch.setattr("agents.market_intelligence.news_engine.get_market_news_intelligence", lambda **_kw: {
        "status": "OK", "sentiment": "NEUTRAL", "sentiment_score": 0.0, "impact": "LOW_IMPACT",
        "event_risk": {"action": "NORMAL_RISK"}, "source_health": {"Cointelegraph RSS": "OK"},
        "stats": {"fresh_count": 3}, "items": [],
    })
    client = TestClient(app)
    r = client.get("/api/intelligence/ta-analysis?market=CRYPTO&symbol=BTCUSDT&timeframe=1h&direction=SHORT")
    assert r.status_code == 200
    assert "no-store" in r.headers.get("cache-control", "").lower()
    body = r.json()
    assert body["status"] == "OK"
    assert body["ta"]["status"] == "OK"
    assert body["news"]["sentiment"] == "NEUTRAL"
