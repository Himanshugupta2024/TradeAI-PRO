"""Unit tests for Phase 1 foundation: CVD mask, unified regime, cross-market, news archive."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from agents.data_ingestion.crypto_orderflow import (
    classify_cvd_divergence,
    fetch_crypto_orderflow_snapshot,
    reset_crypto_orderflow_cache,
)
from agents.feature_engine.regime_engine import (
    evaluate_unified_regime,
    evaluate_unified_regime_from_df,
    is_strategy_allowed_in_regime,
)
from agents.market_intelligence.cross_market import compute_cross_market_context
from agents.market_intelligence.news_archive import (
    append_news_snapshot,
    load_news_archive_as_of,
)


def test_cvd_divergence_and_availability_mask():
    reset_crypto_orderflow_cache()
    assert classify_cvd_divergence(100.0, -50.0) == "SPOT_LED_BUY"
    assert classify_cvd_divergence(-50.0, 120.0) == "PERP_LED_BUY"
    assert classify_cvd_divergence(-150.0, 40.0) == "SPOT_LED_SELL"
    assert classify_cvd_divergence(50.0, 80.0) == "ALIGNED_BUY"
    assert classify_cvd_divergence(-50.0, -80.0) == "ALIGNED_SELL"
    assert classify_cvd_divergence(0.0, 0.0) == "NEUTRAL"
    assert classify_cvd_divergence(None, 10.0) == "UNAVAILABLE"

    spot_trades = [{"p": "100", "q": "2", "m": False, "T": 1700000000000 + i} for i in range(6)]
    part = fetch_crypto_orderflow_snapshot(
        "BTCUSDT",
        spot_fetcher=lambda p, t: spot_trades,
        perp_fetcher=lambda p, t: None,
    )
    assert part["perp"] is None
    assert part["availability_mask"]["spot"] is True
    assert part["availability_mask"]["perp"] is False
    assert part["availability_mask"]["cvd"] is False
    assert part["availability_mask"]["liquidation_zones"] is False


def test_unified_regime_strategy_routing():
    # Insufficient bars -> UNKNOWN, no trade
    unk = evaluate_unified_regime([100.0] * 5, [101.0] * 5, [99.0] * 5)
    assert unk["regime"] == "UNKNOWN"
    assert unk["no_trade_required"] is True
    assert unk["breakout_allowed"] is False

    # Tight sideways chop -> CHOPPY blocks all strategies
    chop_c = [100.0 + (0.05 if i % 2 == 0 else -0.05) for i in range(60)]
    chop_h = [x + 0.15 for x in chop_c]
    chop_l = [x - 0.15 for x in chop_c]
    chop = evaluate_unified_regime(chop_c, chop_h, chop_l)
    assert chop["regime"] in ("CHOPPY", "LOW_VOLATILITY")
    assert chop["breakout_allowed"] is False

    # Event blackout overrides everything
    ev = evaluate_unified_regime(chop_c, chop_h, chop_l, event_risk_action="EVENT_BLACKOUT")
    assert ev["regime"] == "EVENT_DRIVEN"
    assert ev["allowed_strategies"] == []
    assert ev["size_multiplier"] == 0.0

    # Clear uptrend allows trend/volume breakout strategies
    tr_c = [100.0 * (1.008 ** i) for i in range(65)]
    tr_h = [x * 1.004 for x in tr_c]
    tr_l = [x * 0.996 for x in tr_c]
    df = pd.DataFrame({"close": tr_c, "high": tr_h, "low": tr_l, "volume": [1000.0] * 65})
    tr = evaluate_unified_regime_from_df(df)
    assert tr["regime"] in ("TRENDING", "BREAKOUT")
    assert tr["trend_dir"] == "BULLISH"
    assert is_strategy_allowed_in_regime("VOLUME_BREAKOUT_1D", tr) is True


def test_cross_market_context_returns_none_when_short_and_real_corr_when_long():
    short_map = {
        "BTCUSDT": pd.Series([100.0, 102.0, 101.0]),
        "ETHUSDT": pd.Series([10.0, 10.2, 10.1]),
    }
    res_short = compute_cross_market_context("ETHUSDT", short_map, market="CRYPTO", min_periods=20)
    assert res_short["status"] == "DATA_UNAVAILABLE"
    assert res_short["correlations"]["BTCUSDT"] is None
    assert res_short["relative_strength"] is None

    idx = pd.date_range("2026-01-01", periods=35, freq="D", tz="UTC")
    btc = pd.Series([100.0 * (1.01 ** i) for i in range(35)], index=idx)
    eth = pd.Series([10.0 * (1.015 ** i if i % 2 == 0 else 1.012 ** i) for i in range(35)], index=idx)
    res_ok = compute_cross_market_context("ETHUSDT", {"BTCUSDT": btc, "ETHUSDT": eth}, market="CRYPTO", min_periods=20)
    assert res_ok["status"] == "OK"
    assert res_ok["anchor_symbol"] == "BTCUSDT"
    assert res_ok["correlations"]["BTCUSDT"] is not None
    assert res_ok["relative_strength"]["rs_spread_pct"] > 0


def test_news_archive_strict_point_in_time_and_dedupe(tmp_path: Path):
    arch = tmp_path / "news_archive.jsonl"
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    items = [
        {
            "headline": "BTC ETF sees steady inflows",
            "source": "CoinDesk",
            "source_url": "https://example.com/1",
            "published_at_utc": (t0 - timedelta(hours=2)).isoformat(),
            "sentiment": "BULLISH",
        },
        {
            "headline": "BTC ETF sees steady inflows",
            "source": "CoinDesk",
            "source_url": "https://example.com/1",
            "published_at_utc": (t0 - timedelta(hours=2)).isoformat(),
            "sentiment": "BULLISH",
        },
        {
            "headline": "Future CPI shock headline",
            "source": "Reuters",
            "source_url": "https://example.com/2",
            "published_at_utc": (t0 + timedelta(hours=3)).isoformat(),
            "sentiment": "BEARISH",
        },
    ]
    w1 = append_news_snapshot(items, market="CRYPTO", symbol="BTCUSDT", fetched_at_utc=t0, archive_path=arch)
    assert w1["status"] == "OK"
    assert w1["written"] == 2
    assert w1["skipped_dup"] == 1

    # Replay at t0 must exclude future CPI item
    pit = load_news_archive_as_of(t0, market="CRYPTO", archive_path=arch)
    assert len(pit) == 1
    assert pit[0]["headline"] == "BTC ETF sees steady inflows"

    # Replay strictly before fetch time must return empty (no lookahead!)
    early = load_news_archive_as_of(t0 - timedelta(minutes=1), market="CRYPTO", archive_path=arch)
    assert early == []
