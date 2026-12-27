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


def test_head_and_shoulders_volume_confirmation_and_positioning():
    from agents.data_ingestion.crypto_derivatives import classify_positioning
    from agents.market_intelligence.chart_patterns import detect_chart_patterns, _find_confirmed_pivots, calc_atr

    # Inverse Head & Shoulders: LS=98, Head=93, RS=98.2, neckline~103, breakout close=105
    o, h, l, c, v = [], [], [], [], []
    for i in range(60):
        px = 101.0
        if i == 15:
            o.append(100.0); h.append(100.5); l.append(98.0); c.append(99.5)
        elif i == 22:
            o.append(102.0); h.append(103.5); l.append(101.5); c.append(103.0)
        elif i == 30:
            o.append(96.0); h.append(96.5); l.append(93.0); c.append(95.5)
        elif i == 38:
            o.append(102.0); h.append(103.2); l.append(101.5); c.append(102.8)
        elif i == 46:
            o.append(100.0); h.append(100.5); l.append(98.2); c.append(99.8)
        elif i == 59:
            o.append(102.0); h.append(105.5); l.append(101.8); c.append(105.0)
        else:
            o.append(px); h.append(px + 0.7); l.append(px - 0.7); c.append(px + 0.1)
        v.append(50.0 if i == 59 else 100.0)  # weak breakout vol (<0.8x)

    atr = calc_atr(h, l, c, 14)
    p_hi, p_lo = _find_confirmed_pivots(h, l, left=2, right=2, lookback=80)
    pats = detect_chart_patterns(h, l, c, p_hi, p_lo, atr)
    inv_hs = [p for p in pats if p["pattern"] == "INVERSE_HEAD_AND_SHOULDERS"]
    assert inv_hs and inv_hs[0]["target_measured"] > inv_hs[0]["neckline"]

    rep = analyze_technical_confluence(opens=o, highs=h, lows=l, closes=c, volumes=v, proposed_direction="LONG")
    assert rep["volume_analysis"]["confirmation"] == "WEAK_LOW_VOLUME"
    assert any("LOW_VOL_FAKEOUT_RISK" in msg for msg in rep["conflicts"])

    assert classify_positioning(1.9, 1.0, 1.5) == "LONG_CROWDED"
    assert classify_positioning(1.0, 1.3, 1.0) == "TAKER_BUY_DOMINANT"
    assert classify_positioning(None, None, None) == "UNAVAILABLE"


def test_global_cot_codes_pattern_cap_and_htf_alignment():
    from datetime import datetime, timezone
    from agents.data_ingestion.commodity_fetcher import get_global_commodity_session_status
    from agents.macro.cot_fetcher import COTFetcher
    from agents.market_intelligence.chart_patterns import rank_and_cap_patterns

    # Verified CFTC code fix (EUR != CHF, BRENT != WTI)
    assert COTFetcher.SYMBOL_MAP["EUR/USD"] == "099741"
    assert COTFetcher.SYMBOL_MAP["USD/CHF"] == "092741"
    assert "BRENT" not in COTFetcher.SYMBOL_MAP

    # Deduplicate overlapping same-direction reversals & cap at 3
    raw = [
        {"pattern": "DOUBLE_BOTTOM", "bias": "BULLISH", "confirmed": False, "target_measured": 110},
        {"pattern": "INVERSE_HEAD_AND_SHOULDERS", "bias": "BULLISH", "confirmed": True, "target_measured": 115},
        {"pattern": "DOUBLE_TOP", "bias": "BEARISH", "confirmed": False, "target_measured": 90},
        {"pattern": "HEAD_AND_SHOULDERS", "bias": "BEARISH", "confirmed": False, "target_measured": 88},
        {"pattern": "DESCENDING_TRIANGLE", "bias": "BEARISH", "confirmed": False},
        {"pattern": "CONSOLIDATION_RANGE", "bias": "NEUTRAL", "confirmed": False},
    ]
    capped = rank_and_cap_patterns(raw, max_keep=3)
    assert len(capped) == 3
    names = [p["pattern"] for p in capped]
    assert "INVERSE_HEAD_AND_SHOULDERS" in names
    assert "DOUBLE_BOTTOM" not in names  # deduped with confirmed Inv H&S
    assert "HEAD_AND_SHOULDERS" in names
    assert "DOUBLE_TOP" not in names

    # HTF bias alignment check
    up_htf = [100.0 + i * 0.5 for i in range(60)]
    res = analyze_technical_confluence(
        opens=[100.0] * 30, highs=[101.0] * 30, lows=[99.0] * 30, closes=[100.2] * 30,
        proposed_direction="LONG", htf_closes=up_htf,
    )
    assert res["htf_bias"] == "BULLISH"
    assert res["mtf_aligned"] is True

    # Global session helper (Wednesday overlap 14:00 UTC)
    sess = get_global_commodity_session_status(datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc))
    assert sess["session"] == "LONDON_NY_OVERLAP"
    assert sess["is_open"] is True


def test_fx_scale_invariant_no_false_consolidation_range():
    # Normal trending EUR/USD 1h bars (~0.07% ATR, ~0.8% 20-bar span < old 1.25% hardcoded floor)
    o = [1.0700 + i * 0.00045 for i in range(40)]
    h = [x + 0.0006 for x in o]
    l = [x - 0.0004 for x in o]
    c = [x + 0.0004 for x in o]
    res = analyze_technical_confluence(opens=o, highs=h, lows=l, closes=c, proposed_direction="LONG")
    assert all(p["pattern"] != "CONSOLIDATION_RANGE" for p in res["patterns"])
    assert res["counter_pattern_conflict"] is False


def test_book_candles_hanging_man_soldiers_crows_spinning_top():
    from agents.market_intelligence.chart_patterns import detect_candle_patterns

    # Three White Soldiers (strong rising green bars, tiny upper wicks)
    o_w = [100.0] * 5 + [100.0, 102.0, 104.2]
    c_w = [100.0] * 5 + [102.5, 104.8, 107.2]
    h_w = [100.5] * 5 + [102.7, 105.0, 107.4]
    l_w = [99.5] * 5 + [99.8, 101.8, 104.0]
    pats_w, _, _ = detect_candle_patterns(o_w, h_w, l_w, c_w, atr=2.0)
    assert any(p["pattern"] == "THREE_WHITE_SOLDIERS" for p in pats_w)

    # Three Black Crows (mirror)
    o_b = [110.0] * 5 + [110.0, 107.8, 105.5]
    c_b = [110.0] * 5 + [107.2, 104.8, 102.2]
    h_b = [110.5] * 5 + [110.2, 108.0, 105.7]
    l_b = [109.5] * 5 + [107.0, 104.6, 102.0]
    pats_b, _, _ = detect_candle_patterns(o_b, h_b, l_b, c_b, atr=2.0)
    assert any(p["pattern"] == "THREE_BLACK_CROWS" for p in pats_b)

    # Hanging Man after uptrend vs Hammer after downtrend (mutually exclusive)
    o_up = [100.0 + i * 0.8 for i in range(24)] + [120.0]
    c_up = [x + 0.5 for x in o_up[:-1]] + [120.4]
    h_up = [x + 0.6 for x in o_up[:-1]] + [120.5]
    l_up = [x - 0.3 for x in o_up[:-1]] + [116.5]
    pats_hm, _, _ = detect_candle_patterns(o_up, h_up, l_up, c_up, atr=1.5)
    assert any(p["pattern"] == "HANGING_MAN" for p in pats_hm)
    assert all(p["pattern"] != "HAMMER_BULL_REJECTION" for p in pats_hm)

    o_dn = [120.0 - i * 0.8 for i in range(24)] + [100.0]
    c_dn = [x - 0.5 for x in o_dn[:-1]] + [100.4]
    h_dn = [x + 0.3 for x in o_dn[:-1]] + [100.5]
    l_dn = [x - 0.6 for x in o_dn[:-1]] + [96.5]
    pats_hr, _, _ = detect_candle_patterns(o_dn, h_dn, l_dn, c_dn, atr=1.5)
    assert any(p["pattern"] == "HAMMER_BULL_REJECTION" for p in pats_hr)
    assert all(p["pattern"] != "HANGING_MAN" for p in pats_hr)

    # Spinning Top (body ~22% of range, balanced wicks >=25%) disjoint from Doji
    o_st = [100.0] * 5 + [100.0]
    c_st = [100.0] * 5 + [100.44]
    h_st = [100.5] * 5 + [101.2]
    l_st = [99.5] * 5 + [99.2]
    pats_st, _, _ = detect_candle_patterns(o_st, h_st, l_st, c_st, atr=1.0)
    assert any(p["pattern"] == "SPINNING_TOP" for p in pats_st)
    assert all(p["pattern"] != "DOJI_INDECISION" for p in pats_st)


def test_book_chart_patterns_dedupe_fomo_and_no_lookahead():
    from agents.market_intelligence.chart_patterns import (
        detect_chart_patterns,
        rank_and_cap_patterns,
    )

    # 1. Bullish Rectangle breakout: 14-bar pole up -> 21-bar tight horizontal box -> breakout close
    o = [90.0 + i * 0.5 for i in range(14)]
    c = [90.4 + i * 0.5 for i in range(14)]
    h = [x + 0.3 for x in c]
    l = [x - 0.3 for x in o]
    for i in range(21):
        val = 100.0 if (i % 4 in (0, 1)) else 97.5
        o.append(val)
        c.append(val + (0.2 if i % 2 == 0 else -0.2))
        h.append(100.3 if i % 4 == 0 else 99.1)
        l.append(97.2 if i % 4 == 2 else 98.4)
    o.append(100.0); c.append(102.2); h.append(102.4); l.append(99.9)
    pats_rect = detect_chart_patterns(h, l, c, [], [], atr=1.5)
    assert any(p["pattern"] == "BULLISH_RECTANGLE" and p["confirmed"] for p in pats_rect)

    # 2. Triple Bottom (confirmed) + Double Bottom (forming) dedupe cap
    capped = rank_and_cap_patterns([
        {"pattern": "TRIPLE_BOTTOM", "bias": "BULLISH", "confirmed": True, "target_measured": 120.0},
        {"pattern": "DOUBLE_BOTTOM", "bias": "BULLISH", "confirmed": False, "target_measured": 115.0},
        {"pattern": "BULLISH_RECTANGLE", "bias": "BULLISH", "confirmed": True, "target_measured": 118.0},
    ])
    names = [p["pattern"] for p in capped]
    assert "TRIPLE_BOTTOM" in names and "DOUBLE_BOTTOM" not in names and "BULLISH_RECTANGLE" in names

    # 3. Triple Top & Symmetrical Triangle on deterministic pivots (>=20 bars)
    p_hi_tt = [(4, 110.0), (10, 110.2), (16, 109.9)]
    p_lo_tt = [(7, 104.0), (13, 104.2)]
    hs_t = [108.0] * 22; ls_t = [106.5] * 22; cs_t = [107.0] * 21 + [102.5]
    ls_t[7] = 104.0; ls_t[13] = 104.2
    pats_tt = detect_chart_patterns(hs_t, ls_t, cs_t, p_hi_tt, p_lo_tt, atr=2.0)
    assert any(p["pattern"] == "TRIPLE_TOP" and p["confirmed"] for p in pats_tt)

    p_hi_sym = [(4, 112.0), (14, 108.0)]
    p_lo_sym = [(6, 98.0), (16, 102.0)]
    pats_sym = detect_chart_patterns([106.0] * 22, [103.0] * 22, [104.0] * 21 + [109.0], p_hi_sym, p_lo_sym, atr=1.5)
    assert any(p["pattern"] == "SYMMETRICAL_TRIANGLE" and p["confirmed"] and p["bias"] == "BULLISH" for p in pats_sym)

    # 4. FOMO extension warning (> 2.5 ATR above EMA50) + zero-lookahead check
    o_f = [100.0] * 55 + [101.0, 103.0, 106.0, 110.0, 114.0]
    h_f = [x + 0.8 for x in o_f]
    l_f = [x - 0.5 for x in o_f]
    c_f = [x + 0.5 for x in o_f]
    r1 = analyze_technical_confluence(opens=o_f, highs=h_f, lows=l_f, closes=c_f, proposed_direction="LONG")
    assert r1["fomo_extension"]["state"] == "EXTENDED_UP"
    assert any("FOMO_EXTENDED_ENTRY" in x for x in r1["conflicts"])
    # Mutating future bars appended after index t must not alter index t output
    r2 = analyze_technical_confluence(opens=o_f[:50], highs=h_f[:50], lows=l_f[:50], closes=c_f[:50], proposed_direction="LONG")
    assert r2["fomo_extension"]["state"] == "NORMAL"
