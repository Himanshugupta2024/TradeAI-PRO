"""Task 3 tests: single backend entry gate, 0.5% cap, cost/15m hard blocks, shadow & news archive."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agents.execution.entry_gate import evaluate_entry_gate, get_market_default_risk_pct
from agents.execution import signal_lifecycle as sl_mod
from config import settings


@pytest.fixture(autouse=True)
def _isolate_alerts(monkeypatch):
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda *a, **kw: None)
    sl_mod.reset_lifecycle_memory()


def test_single_config_source_defaults_to_half_percent():
    assert get_market_default_risk_pct("CRYPTO") == 0.5
    assert get_market_default_risk_pct("NSE_EQUITY") == 0.5
    assert get_market_default_risk_pct("FOREX") == 0.5
    assert get_market_default_risk_pct("COMMODITY") == 0.5
    # Verify code defaults in config/settings.py align when env vars are unset
    import os
    if "RISK_PER_TRADE_PCT" not in os.environ:
        assert settings.RISK_PER_TRADE_PCT == 0.5
    if "MAX_RISK_PER_TRADE_PCT" not in os.environ:
        assert settings.MAX_RISK_PER_TRADE_PCT == 0.5
    if "INTRADAY_RISK_PER_TRADE_PCT" not in os.environ:
        assert settings.INTRADAY_RISK_PER_TRADE_PCT == 0.5
    if "SWING_RISK_PER_TRADE_PCT" not in os.environ:
        assert settings.SWING_RISK_PER_TRADE_PCT == 0.005


def test_track_paper_signal_blocks_high_cost_by_default():
    """Fixes legacy `enforce_cost_r_gate` key bug: must read `cost_filter_enabled=true`."""
    # Ultra-tight 0.4% SL on Crypto: ~34 bps RT cost => cost_r ~0.85R >> 0.20R limit
    with pytest.raises(ValueError) as exc:
        sl_mod.track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "1h",
            "entry": 50000.0,
            "sl": 49800.0,
            "tp1": 50400.0,
            "tp2": 50600.0,
        })
    msg = str(exc.value).upper()
    assert any(k in msg for k in ("HIGH_COST", "LOW_NET_RR", "NEGATIVE_NET_REWARD", "COST", "FILL_RR"))


def test_track_paper_signal_hard_blocks_15m_by_default():
    """15m signals must be hard-rejected when `disable_15m_signals=true`."""
    with pytest.raises(ValueError, match="TIMEFRAME_15M_DISABLED"):
        sl_mod.track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "15m",
            "entry": 50000.0,
            "sl": 48000.0,
            "tp1": 54000.0,
            "tp2": 56000.0,
        })


def test_entry_gate_blocks_negative_backtest_edge():
    res = evaluate_entry_gate(
        symbol="BTCUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="4h",
        entry=50000.0,
        sl=48000.0,
        tp1=54000.0,
        strategy="TRENDLINE_BREAKOUT",
        record_shadow=False,
    )
    assert res["allowed"] is False
    assert res["code"] == "NEGATIVE_BACKTEST_EDGE"
    assert res["backtest_edge"] is not None
    assert res["backtest_edge"]["veto_no_trade"] is True


def test_entry_gate_news_only_blocks_or_downgrades_never_boosts():
    blk = evaluate_entry_gate(
        symbol="BTCUSDT", market="CRYPTO", timeframe="1h",
        entry=50000.0, sl=48000.0, tp1=54000.0,
        news_status="EVENT_BLACKOUT", record_shadow=False,
    )
    assert blk["allowed"] is False
    assert blk["news_action"] == "BLOCK"

    fail_closed = evaluate_entry_gate(
        symbol="BTCUSDT", market="CRYPTO", timeframe="1h",
        entry=50000.0, sl=48000.0, tp1=54000.0,
        news_status="DATA_UNAVAILABLE", news_available=False,
        require_news_feed=True, record_shadow=False,
    )
    assert fail_closed["allowed"] is False
    assert fail_closed["code"] == "NEWS_FEED_UNAVAILABLE"

    downgrade = evaluate_entry_gate(
        symbol="BTCUSDT", market="CRYPTO", timeframe="1h",
        entry=50000.0, sl=48000.0, tp1=54000.0,
        news_status="REDUCED_RISK", record_shadow=False,
    )
    assert downgrade["allowed"] is True
    assert downgrade["news_action"] == "DOWNGRADE"
    assert downgrade["risk_pct_cap"] == 0.25  # halved from 0.50%, never raised

    over_risk = evaluate_entry_gate(
        symbol="BTCUSDT", market="CRYPTO", timeframe="1h",
        entry=50000.0, sl=48000.0, tp1=54000.0,
        risk_pct=1.0, record_shadow=False,
    )
    assert over_risk["allowed"] is False
    assert over_risk["code"] == "RISK_EXCEEDS_MAX"


def test_entry_gate_records_rejected_setup_to_shadow_outside_pnl(monkeypatch):
    captured = []

    class _FakeTracker:
        def record_blocked_candidate(self, **kwargs):
            captured.append(kwargs)
            return kwargs

    import agents.analytics.gate_ablation as ga_mod
    monkeypatch.setattr(ga_mod, "GateAblationTracker", _FakeTracker)

    res = evaluate_entry_gate(
        symbol="ETHUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="15m",
        entry=3000.0,
        sl=2850.0,
        tp1=3300.0,
        regime="RANGING",
        record_shadow=True,
    )
    assert res["allowed"] is False
    assert res["shadow_recorded"] is True
    assert len(captured) == 1
    assert captured[0]["gate_reason"] == "TIMEFRAME_15M_DISABLED"
    assert captured[0]["symbol"] == "ETHUSDT"


def test_news_engine_archives_headlines_and_calendar_events(tmp_path, monkeypatch):
    import agents.market_intelligence.news_engine as ne_mod
    import agents.market_intelligence.news_archive as na_mod

    arch_file = tmp_path / "news_archive.jsonl"
    monkeypatch.setattr(na_mod, "DEFAULT_ARCHIVE_PATH", arch_file)

    now_iso = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        ne_mod,
        "fetch_public_rss_news",
        lambda market, symbol: (
            [{
                "title": "Bitcoin spot ETF inflows steady",
                "link": "https://example.com/btc-etf",
                "source": "CoinDesk",
                "pub_date": now_iso,
            }],
            {"RSS": "OK"},
        ),
    )
    monkeypatch.setattr(
        ne_mod,
        "evaluate_event_risk_window",
        lambda **kw: {
            "status": "NORMAL_RISK",
            "action": "NORMAL_RISK",
            "calendar_source": "LIVE_PUBLIC_CALENDAR",
            "upcoming_events": [{
                "title": "US CPI Release",
                "source": "Biquote",
                "event_time_utc": now_iso,
                "impact": "HIGH",
            }],
        },
    )

    out = ne_mod.get_market_news_intelligence(market="CRYPTO", symbol="BTCUSDT", force_refresh=True)
    assert out["stats"]["archive_status"] == "OK"
    lines = [json.loads(ln) for ln in arch_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    assert all(r.get("published_at_utc") and r.get("fetched_at_utc") for r in lines)
    assert {r["event_type"] for r in lines} == {"HEADLINE", "CALENDAR_EVENT"}
