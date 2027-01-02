"""Task 3 tests: single backend entry gate, 0.5% cap, cost/15m hard blocks, shadow & news archive."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agents.execution import entry_gate as _eg_orig_mod
from agents.execution.entry_gate import evaluate_entry_gate, get_market_default_risk_pct
from agents.execution import signal_lifecycle as sl_mod
from config import settings

_REAL_READ_LIVE_STATE = _eg_orig_mod.read_live_combined_risk_state


@pytest.fixture(autouse=True)
def _isolate_alerts(monkeypatch):
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda *a, **kw: None)
    sl_mod.reset_lifecycle_memory()
    monkeypatch.setattr(
        "agents.execution.entry_gate.read_live_combined_risk_state",
        lambda: {
            "open_positions_count": 0,
            "max_open_positions": 5,
            "consecutive_losses": 0,
            "max_consecutive_losses": 3,
            "daily_loss_pct": 0.0,
            "daily_loss_limit_pct": 3.0,
            "circuit_breaker_active": False,
        },
    )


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


def test_entry_gate_news_only_blocks_or_downgrades_never_boosts(monkeypatch):
    import agents.execution.dynamic_sl_tp as _dsl

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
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


def test_paper_alerts_track_requires_admin_auth_when_configured(monkeypatch):
    from fastapi.testclient import TestClient
    import agents.execution.dynamic_sl_tp as _dsl
    from config import settings as _cfg
    from server import app

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})

    monkeypatch.setattr(_cfg, "ADMIN_API_KEY", "unit-test-secret-key")
    monkeypatch.setenv("ADMIN_API_KEY", "unit-test-secret-key")
    client = TestClient(app)
    payload = {
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 50000.0,
        "sl": 48000.0,
        "tp1": 54000.0,
        "tp2": 56000.0,
    }
    assert client.post("/api/paper-alerts/track", json=payload).status_code == 401
    assert client.post("/api/paper-alerts/track", json=payload, headers={"X-Admin-Key": "wrong"}).status_code == 403
    ok = client.post("/api/paper-alerts/track", json=payload, headers={"X-Admin-Key": "unit-test-secret-key"})
    assert ok.status_code == 200
    assert ok.json()["status"] == "tracked"


def test_news_archive_supabase_db_backend_roundtrip_and_anti_leakage(tmp_path, monkeypatch):
    """NewsArchiveItem DB backend deduplicates, stores UTC timestamps, and enforces as_of_utc anti-leakage."""
    from datetime import timedelta
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import db.connection as db_conn
    from db.models import Base
    import agents.market_intelligence.news_archive as na_mod

    eng = create_engine(f"sqlite:///{tmp_path / 'news_arch_test.db'}", future=True)
    Base.metadata.create_all(eng)
    TestSession = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    monkeypatch.setattr(db_conn, "SessionLocal", TestSession)
    monkeypatch.setattr(db_conn, "init_db", lambda: Base.metadata.create_all(eng))

    t0 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    t_future = t0 + timedelta(hours=2)
    items = [
        {"headline": "BTC ETF inflows continue", "source": "CoinDesk", "source_url": "https://example.com/1", "published_at_utc": t0.isoformat()},
        {"headline": "Future rumor", "source": "CoinDesk", "source_url": "https://example.com/2", "published_at_utc": t_future.isoformat()},
    ]
    res1 = na_mod.append_news_snapshot(items, market="CRYPTO", symbol="BTCUSDT", fetched_at_utc=t0)
    assert res1["backend"] == "SUPABASE_DB"
    assert res1["status"] == "OK"
    assert res1["written"] == 2

    # Second write deduplicates both rows cleanly
    res2 = na_mod.append_news_snapshot(items, market="CRYPTO", symbol="BTCUSDT", fetched_at_utc=t0)
    assert res2["status"] == "NOOP"
    assert res2["skipped_dup"] == 2

    # as_of_utc = t0 + 30m must return ONLY item 1 (blocks future-published item 2!)
    loaded = na_mod.load_news_archive_as_of(t0 + timedelta(minutes=30), market="CRYPTO", symbol="BTCUSDT")
    assert len(loaded) == 1
    assert loaded[0]["headline"] == "BTC ETF inflows continue"
    assert loaded[0]["published_at_utc"] and loaded[0]["fetched_at_utc"]


def test_reconciliation_exposes_excluded_rows_and_unexplained_residual():
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.performance_calculator import aggregate_trades_pnl
    from agents.analytics.performance_reconciliation import reconcile_equity_state

    trades = [
        {"id": 1, "symbol": "BTC/USDT", "quote_currency": "USDT", "total_pnl": 100.0, "estimated_costs": 20.0, "cost_profile": "CRYPTO_ESTIMATED_REF", "fees_posted_to_capital": False, "exit_time": "2026-12-20T10:00:00+05:30", "status": "CLOSED_TP"},
        {"id": 27, "symbol": "ETH/USDT", "quote_currency": "USDT", "total_pnl": -295.88, "fx_status": "LEGACY_UNCONVERTED", "data_quality": "LEGACY_EXCLUDED", "exclusion_reason": "LEGACY_UNCONVERTED_FX", "exit_time": "2026-11-04T14:13:44+05:30", "status": "CLOSED_MANUAL"},
    ]
    agg = aggregate_trades_pnl(trades)
    led = build_equity_ledger(100_000.0, trades)
    # Persisted = 100000 + 100 - 295.88 - 54.73 unexplained residual
    recon = reconcile_equity_state(
        ledger=led,
        persisted_capital=99_749.39,
        persisted_equity_history=[],
        persisted_daily_pnl={},
        canonical_daily_pnl=agg["daily_pnl"],
        unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        closed_trades=trades,
    )
    assert recon["unexplained_residual_inr"] == -54.73
    assert recon["other_cash_flows"]["unexplained_residual_inr"] == -54.73
    assert len(recon["excluded_legacy_rows"]) == 1
    assert recon["excluded_legacy_rows"][0]["id"] == 27
    assert recon["excluded_legacy_rows"][0]["raw_total_pnl"] == -295.88
    assert recon["excluded_legacy_rows"][0]["exclusion_reason"] == "LEGACY_UNCONVERTED_FX"


def test_entry_gate_fails_closed_when_tracker_unreadable():
    """If either tracker fails to read, entry_gate MUST return NO_TRADE (RISK_STATE_UNAVAILABLE)."""
    def _boom():
        raise RuntimeError("DB offline")

    res = evaluate_entry_gate(
        symbol="BTCUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="1h",
        entry=50000.0,
        sl=48000.0,
        tp1=54000.0,
        risk_state_reader=_boom,
        record_shadow=False,
    )
    assert res["allowed"] is False
    assert res["verdict"] == "NO_TRADE"
    assert res["code"] == "RISK_STATE_UNAVAILABLE"


def test_entry_gate_reads_both_trackers_and_blocks_open_consec_and_daily_loss(monkeypatch):
    from types import SimpleNamespace
    import api.service as api_svc
    import agents.execution.entry_gate as eg_mod
    from agents.execution import signal_lifecycle as sl_m

    today_ist = datetime.now(timezone.utc).astimezone(sl_m._IST).isoformat()
    fake_eng = SimpleNamespace(
        open_trades=[{"id": 1}, {"id": 2}],
        capital=100_000.0,
        initial_capital=100_000.0,
        _daily_pnl={datetime.now(timezone.utc).astimezone(sl_m._IST).strftime("%Y-%m-%d"): -2500.0},
        get_risk_state=lambda: {
            "consecutive_losses": 1,
            "max_consecutive_losses": 3,
            "max_open_positions": 5,
            "daily_loss_limit_pct": 0.03,
            "circuit_breaker_active": False,
        },
    )
    # 3 open alerts + 2 engine open = 5/5 max open; closed alert adds ₹1000 loss -> 3.5% >= 3.0% limit!
    fake_alerts = [
        {"id": "a1", "status": "ACTIVE"},
        {"id": "a2", "status": "PENDING"},
        {"id": "a3", "status": "TP1_HIT"},
        {"id": "c1", "status": "SL_HIT", "entry": 100.0, "original_sl": 95.0, "points_booked": -5.0, "risk_inr": 1000.0, "updated_at": today_ist},
        {"id": "c2", "status": "SL_HIT", "entry": 100.0, "original_sl": 95.0, "points_booked": -5.0, "risk_inr": 0.0, "updated_at": today_ist},
        {"id": "c3", "status": "SL_HIT", "entry": 100.0, "original_sl": 95.0, "points_booked": -5.0, "risk_inr": 0.0, "updated_at": today_ist},
    ]
    monkeypatch.setattr(api_svc, "_get_engine", lambda: fake_eng)
    monkeypatch.setattr(sl_m, "get_runtime_state", lambda k: {"alerts": fake_alerts, "updated_at": today_ist})

    # Call the unpatched real reader against our monkeypatched trackers
    state = _REAL_READ_LIVE_STATE()
    assert state["open_positions_count"] == 5
    assert state["consecutive_losses"] == 3
    assert state["daily_loss_pct"] == pytest.approx(3.5, abs=0.01)

    res = eg_mod.evaluate_entry_gate(
        symbol="BTCUSDT",
        market="CRYPTO",
        timeframe="1h",
        entry=50000.0,
        sl=48000.0,
        tp1=54000.0,
        risk_state_reader=_REAL_READ_LIVE_STATE,
        record_shadow=False,
    )
    assert res["allowed"] is False
    assert res["verdict"] == "NO_TRADE"
    joined = " | ".join(res["reasons"])
    assert "MAX_OPEN_POSITIONS" in joined
    assert "CONSECUTIVE_LOSS_HALT" in joined
    assert "DAILY_LOSS_LIMIT_HIT" in joined


def test_dynamic_sl_tp_preview_calls_entry_gate(monkeypatch):
    from fastapi.testclient import TestClient
    from server import app

    monkeypatch.setattr(
        "agents.execution.entry_gate.read_live_combined_risk_state",
        lambda: (_ for _ in ()).throw(RuntimeError("DB down")),
    )
    client = TestClient(app)
    r = client.post("/api/risk/dynamic-sl-tp", json={
        "market": "CRYPTO",
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entry": 50000.0,
        "timeframe": "1d",
        "highs": [50100.0] * 30,
        "lows": [49000.0] * 30,
        "closes": [49800.0] * 30,
        "include_live_news": False,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["verdict"] == "NO_TRADE"
    assert body["entry_gate"]["code"] == "RISK_STATE_UNAVAILABLE"


def test_crypto_close_always_deducts_cost_and_usdt_fx_sizes_position(tmp_path, monkeypatch):
    """Even if primary cost estimator raises or returns zero, crypto close deducts fallback bps cost; USDT sizing divides capital by FX."""
    from types import SimpleNamespace
    from agents.execution import dynamic_sl_tp as _dsl
    from agents.execution import paper_trading as pt_mod
    from agents.execution.currency import FXRateService

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})

    monkeypatch.setattr(pt_mod, "set_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(pt_mod, "get_runtime_state", lambda *a, **kw: None)
    fx_svc = FXRateService.get_instance()
    fx_svc.set_test_rate("USDT", "INR", 85.0)
    try:
        eng = pt_mod.PaperTradingEngine(initial_capital=100_000.0, log_file=str(tmp_path / "pt_fb.json"))
        eng.trades = []
        eng.open_trades = []
        eng.capital = 100_000.0
        eng.initial_capital = 100_000.0

        # 1. Verify USDT position sizing uses FX rate (85.0), NOT 1:1!
        t = eng.execute("ETH/USDT", "LONG", entry=3000.0, sl=2900.0, tp=3300.0, allow_duplicate_symbol=True)
        assert t is not None
        # At 0.5% risk of ₹100,000 = ₹500 = $5.8824; SL dist = $100 -> qty ≈ 0.0588 (NOT 5.0!)
        assert t.quantity == pytest.approx((100_000.0 * 0.005 / 85.0) / 100.0, abs=0.001)
        assert t.fx_rate_entry == 85.0

        # 2. Force primary cost estimator to return ZERO_COST -> fallback MUST still deduct 20 bps RT!
        import agents.execution.trade_costs as tc_mod
        monkeypatch.setattr(tc_mod, "estimate_trade_costs", lambda **kw: {"profile": "NONE", "total_cost": 0.0})
        eng._close_trade(t, exit_price=3300.0, status="CLOSED_TP")
        expected_fb_native = (3000.0 + 3300.0) * t.quantity * 0.001
        expected_fb_inr = round(expected_fb_native * 85.0, 2)
        assert t.cost_profile == "CRYPTO_ESTIMATED_REF_FALLBACK"
        assert t.estimated_costs == pytest.approx(expected_fb_inr, abs=0.01)
        assert t.estimated_costs > 0.0
        assert t.fees_posted_to_capital is True
        assert round(eng.capital, 2) == round(100_000.0 + t.total_pnl - expected_fb_inr, 2)
    finally:
        fx_svc.clear_test_rates()


def test_drawdown_and_reconciliation_flag_and_exclude_malformed_timestamp_3():
    from agents.analytics.drawdown_analyzer import analyze_drawdown
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.performance_reconciliation import reconcile_equity_state

    raw_curve = [
        {"timestamp": "2026-11-05T15:30:00+05:30", "equity": 100_119.0},
        {"timestamp": "3", "equity": 103_500.66},
        {"timestamp": "3", "equity": 95_689.02},
        {"timestamp": "2026-11-06T00:00:00", "equity": 98_626.13},
    ]
    dd = analyze_drawdown(raw_curve)
    assert dd["excluded_malformed_count"] == 2
    assert [p["raw_timestamp"] for p in dd["excluded_malformed_points"]] == ["3", "3"]
    # Drawdown computed ONLY from 100,119.0 -> 98,626.13 = 1,492.87 (NOT 103,500.66 -> 95,689.02!)
    assert dd["max_drawdown_inr"] == pytest.approx(1492.87, abs=0.01)

    recon = reconcile_equity_state(
        ledger=build_equity_ledger(100_119.0, []),
        persisted_capital=98_626.13,
        persisted_equity_history=raw_curve,
        persisted_daily_pnl={},
        canonical_daily_pnl={},
        unmodeled_cost_trade_ids=[],
        closed_trades=[],
    )
    assert len(recon["malformed_equity_points"]) == 2
    assert any(d["code"] == "MALFORMED_EQUITY_TIMESTAMP" for d in recon["discrepancies"])
    # Raw curve untouched
    assert raw_curve[1]["timestamp"] == "3"


def test_paper_alerts_track_fails_closed_503_in_prod_without_admin_key(monkeypatch):
    from fastapi.testclient import TestClient
    from config import settings as _cfg
    from server import app

    monkeypatch.setattr(_cfg, "ADMIN_API_KEY", "")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("RENDER", "true")
    res = TestClient(app).post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG",
        "timeframe": "1h", "entry": 50000.0, "sl": 48000.0, "tp1": 54000.0,
    })
    assert res.status_code == 503


def test_crypto_1d_vetoed_even_when_holdout_under_30_and_shadow_tracked(tmp_path, monkeypatch):
    """Verify CRYPTO:1d TRENDLINE_BREAKOUT stays vetoed even with holdout N < 30
    and rejected setups are still shadow-tracked outside P&L."""
    import agents.execution.dynamic_sl_tp as dsl
    import agents.execution.entry_gate as eg
    from agents.analytics.gate_ablation import GateAblationTracker

    # Real config/chart_edge_stats.json vetoes CRYPTO:1d (holdout -0.1365R)
    edge_real = dsl.get_chart_backtest_edge("CRYPTO", "1d", "TRENDLINE_BREAKOUT")
    assert edge_real is not None
    assert edge_real["veto_no_trade"] is True

    # Even if holdout_n < 30 and full expectancy >= 0, negative holdout still vetoes
    small_hold_cfg = {
        "min_sample_for_veto": 30,
        "buckets": {
            "CRYPTO:1d": {
                "market": "CRYPTO",
                "timeframe": "1d",
                "strategy": "TRENDLINE_BREAKOUT",
                "n": 50,
                "expectancy_r": 0.05,
                "holdout_n": 18,
                "holdout_expectancy_r": -0.12,
                "veto_no_trade": True,
            }
        },
    }
    monkeypatch.setattr(dsl, "_CHART_EDGE_CFG", small_hold_cfg)
    edge_small = dsl.get_chart_backtest_edge("CRYPTO", "1d", "TRENDLINE_BREAKOUT")
    assert edge_small is not None
    assert edge_small["veto_no_trade"] is True

    shadow_file = str(tmp_path / "shadow_1d.json")
    monkeypatch.setenv("SHADOW_BLOCKED_TRADES_FILE", shadow_file)
    monkeypatch.setattr(eg, "read_live_combined_risk_state", lambda: {
        "open_positions_count": 0, "max_open_positions": 5,
        "consecutive_losses": 0, "max_consecutive_losses": 3,
        "daily_loss_pct": 0.0, "daily_loss_limit_pct": 3.0,
        "circuit_breaker_active": False, "circuit_breaker_reason": "",
    })
    res = eg.evaluate_entry_gate(
        symbol="BTCUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="1d",
        entry=50000.0,
        sl=47000.0,
        tp1=56000.0,
        strategy="TRENDLINE_BREAKOUT",
        record_shadow=True,
    )
    assert res["allowed"] is False
    assert res["verdict"] == "NO_TRADE"
    assert res["code"] == "NEGATIVE_BACKTEST_EDGE"
    assert res["shadow_recorded"] is True
    tracker = GateAblationTracker(storage_file=shadow_file)
    tracker._ensure_loaded()
    assert any(t.symbol == "BTCUSDT" and "NEGATIVE_BACKTEST_EDGE" in t.gate_reason for t in tracker.shadow_trades)


