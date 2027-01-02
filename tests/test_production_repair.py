"""
TradeAI PRO — Production Repair & Numerical Integrity Test Suite
Verifies all 10 confirmed market-hours production defects, mathematical integrity,
instrument tick size rules, and system data health.
"""

import asyncio
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from dataclasses import asdict
import pandas as pd
import pytest

from agents.analytics.trade_journal import SignalOutcome, TradeJournal
from agents.execution.paper_trading import PaperTradingEngine
from agents.intraday_engine.types import (
    IntradaySignal,
    format_price_by_magnitude,
    get_instrument_tick_size,
    normalize_price_to_tick,
)
from agents.intraday_engine.strategies import strat_orb, _day_session
from agents.market_intelligence.market_data import fetch_fii_dii_flow
from agents.market_intelligence.swing_scanner import (
    _check_52w_high_breakout,
    SwingSetup,
)
from agents.market_intelligence.breakout_scanner import scan_breakouts
from api import service as svc


# ── 1. Feed Health Semantics & Decoupling ───────────────────────────────────

def test_feed_health_semantics():
    """Verify feed status reads durable state and decouples API health from in-memory cache."""
    status = svc._get_feed_status()
    assert "state" in status
    assert "market_snapshot_health" in status
    assert "worker_health" in status
    assert "source" in status
    assert status["market_snapshot_health"] in ("CURRENT", "DELAYED", "STALE", "EOD", "UNAVAILABLE")
    assert status["worker_health"] in ("WORKER_OK", "WORKER_LATE", "WORKER_STALE", "WORKER_FAILED", "NO_RECENT_RUN")


@pytest.mark.asyncio
async def test_health_check_endpoint():
    """Verify /api/health endpoint returns API_UP, DB status, and durable feed metrics."""
    from api.routes import health_check
    res = await health_check()
    assert res["status"] in ("ok", "degraded", "starting")
    assert res["api_health"] in ("API_UP", "API_DEGRADED")
    assert "market_snapshot_health" in res
    assert "worker_health" in res
    assert "feed" in res
    assert "database" in res
    assert res["database"]["connected"] is True


@pytest.mark.asyncio
async def test_ready_check_endpoint(monkeypatch):
    """Verify /api/ready returns ready status for container probes."""
    from api.routes import readiness_check
    import json
    monkeypatch.setitem(svc._loading_status, "ready", True)
    res = await readiness_check()
    if hasattr(res, "body"):
        data = json.loads(res.body.decode("utf-8"))
        assert res.status_code == 200
        assert data.get("ready") is True or data.get("status") == "ready"
    else:
        assert res.get("status") == "ready" or res.get("ready") is True


# ── 2. System Data Health Endpoint ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_system_data_health_endpoint():
    """Verify /api/system/data-health returns consolidated status across all 9 subsystems."""
    from api.routes import get_system_data_health
    res = await get_system_data_health()
    assert "status" in res
    assert res["status"] in ("HEALTHY", "DEGRADED", "UNHEALTHY")
    assert "subsystems" in res
    subs = res["subsystems"]
    expected_subsystems = [
        "nse_snapshot",
        "intraday_scanner",
        "swing_scanner",
        "breakout_scanner",
        "institutional_flow",
        "macro",
        "signal_scorecard",
        "autonomous_worker",
        "websocket",
    ]
    for s in expected_subsystems:
        assert s in subs, f"Subsystem {s} missing from /api/system/data-health"
        assert "status" in subs[s] or "state" in subs[s]


@pytest.mark.asyncio
async def test_system_memory_endpoint():
    """Verify /api/system/memory returns RSS memory, limit, and safety guardrails."""
    from api.routes import get_system_memory_telemetry
    res = await get_system_memory_telemetry()
    assert "status" in res
    assert res["status"] in ("HEALTHY", "WARNING", "CRITICAL")
    assert "rss_mb" in res
    assert res["rss_mb"] > 0.0
    assert res["limit_mb"] == 512.0
    assert "headroom_mb" in res
    assert "usage_pct" in res
    assert "platform" in res
    assert "timestamp" in res


# ── 3. Instrument Tick Size & Precision Normalization ───────────────────────

def test_instrument_tick_sizes():
    """Verify exchange-standard tick sizes for NSE equities, FX, BTC, ETH, and small crypto."""
    assert get_instrument_tick_size("RELIANCE") == 0.05
    assert get_instrument_tick_size("TCS.NS") == 0.05
    assert get_instrument_tick_size("EUR/USD") == 0.0001
    assert get_instrument_tick_size("USD/JPY") == 0.001
    assert get_instrument_tick_size("USD/INR") == 0.0025
    assert get_instrument_tick_size("BTCUSDT") == 0.10
    assert get_instrument_tick_size("ETHUSDT") == 0.01
    assert get_instrument_tick_size("DOGEUSDT") == 0.00001


def test_normalize_price_to_tick_directions():
    """Verify tick normalization behavior for ROUND, FLOOR, and CEIL."""
    # NSE Equity (0.05 tick)
    assert normalize_price_to_tick("RELIANCE", 2450.02, "ROUND") == 2450.00
    assert normalize_price_to_tick("RELIANCE", 2450.02, "CEIL") == 2450.05
    assert normalize_price_to_tick("RELIANCE", 2450.04, "FLOOR") == 2450.00

    # Forex EUR/USD (0.0001 tick)
    assert normalize_price_to_tick("EUR/USD", 1.08346, "ROUND") == 1.0835
    assert normalize_price_to_tick("EUR/USD", 1.08346, "FLOOR") == 1.0834
    assert normalize_price_to_tick("EUR/USD", 1.08341, "CEIL") == 1.0835

    # Crypto DOGE (0.00001 tick)
    assert normalize_price_to_tick("DOGEUSDT", 0.071234, "ROUND") == 0.07123
    assert normalize_price_to_tick("DOGEUSDT", 0.071239, "FLOOR") == 0.07123
    assert normalize_price_to_tick("DOGEUSDT", 0.071231, "CEIL") == 0.07124


def test_short_paper_trade_geometry_and_raw_preservation(monkeypatch):
    """Verify PaperTradingEngine validates SHORT geometry and preserves raw vs final values."""
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    engine = PaperTradingEngine(initial_capital=500000.0)
    engine.trades = []
    engine._cooldowns.clear()
    engine.capital = 500000.0
    engine.balance = 500000.0
    engine.initial_capital = 500000.0
    engine.reset_circuit_breaker()

    trade = engine.execute(
        symbol="DOGEUSDT",
        direction="SHORT",
        entry=0.07123,
        sl=0.07431,
        tp=0.06402,
        confidence=75.0,
        allow_duplicate_symbol=True,
    )
    assert trade is not None, "Paper trade execution failed"
    assert trade.direction == "SHORT"
    assert trade.entry_price == 0.07123
    assert trade.stop_loss == 0.07431
    assert trade.target == 0.06402
    assert trade.entry_raw == 0.07123
    assert trade.stop_raw == 0.07431
    assert trade.target_raw == 0.06402

    # Verify invalid SHORT geometry (SL < Entry) is strictly rejected with SKIP_INVALID_GEOMETRY
    trade_invalid = engine.execute(
        symbol="DOGEUSDT",
        direction="SHORT",
        entry=0.0712,
        sl=0.0680,  # Invalid: SL < Entry for a SHORT
        tp=0.0640,
        allow_duplicate_symbol=True,
    )
    assert trade_invalid is None
    assert "SKIP_INVALID_GEOMETRY" in engine.last_rejection_reason


# ── 4. Breakout 52-Week High Lookback Excludes Current Bar ──────────────────

def test_breakout_52w_high_lookback_excludes_current_bar():
    """Verify 52W high baseline excludes current candle to prevent self-comparison."""
    dates = pd.date_range(start="2025-01-01", periods=260, freq="B")
    highs = [100.0 + (i % 20) for i in range(259)] + [135.0]
    lows = [h - 5.0 for h in highs]
    closes = [h - 1.0 for h in highs]
    opens = [l + 1.0 for l in lows]
    volumes = [500000.0] * 260

    df = pd.DataFrame({
        "timestamp": dates,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": volumes,
        "ATR_14": [2.0] * 260,
        "RSI_14": [65.0] * 260,
        "EMA_20": [115.0] * 260,
        "EMA_50": [105.0] * 260,
    })

    breakouts = scan_breakouts(df, "RELIANCE")
    types = [b.breakout_type for b in breakouts]
    assert "52W_HIGH" in types, "Expected 52W_HIGH breakout signal"

    # Test non-breakout: close is 110.0 (below prior high 119.0)
    df.iloc[-1, df.columns.get_loc("close")] = 110.0
    df.iloc[-1, df.columns.get_loc("high")] = 112.0
    breakouts_fail = scan_breakouts(df, "RELIANCE")
    types_fail = [b.breakout_type for b in breakouts_fail]
    assert "52W_HIGH" not in types_fail, "Should not trigger 52W_HIGH when close < prior 52W high"


# ── 5. Prior Session EOD Bar Leakage & Market Session Date ──────────────────

def test_session_prior_eod_candle_leakage_during_market_hours():
    """Verify that during market hours, if today's bars haven't arrived, prior EOD bar is rejected."""
    _IST = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(_IST)

    yesterday = now_ist.date() - timedelta(days=1)
    base_ts = datetime(yesterday.year, yesterday.month, yesterday.day, 14, 0, tzinfo=_IST)
    ts_list = [base_ts + timedelta(minutes=5 * i) for i in range(15)]

    df = pd.DataFrame({
        "timestamp": ts_list,
        "open": [100.0] * 15,
        "high": [101.0] * 15,
        "low": [99.0] * 15,
        "close": [100.5] * 15,
        "volume": [10000.0] * 15,
    })

    today_df, latest_row, prev_df = _day_session(df)
    from agents.intraday_engine.session import evaluate_market_session
    session = evaluate_market_session(now_ist)
    if session.is_trading_active:
        assert today_df.empty, "Yesterday's EOD bar must not be treated as today's active session"
        assert latest_row is None


# ── 6. Institutional Trade Flow Naming & Date Formatting ───────────────────

def test_institutional_flow_naming_and_formatting(monkeypatch):
    """Verify residual category is renamed to Estimated Other / Residual and has unit disclosures."""
    import json
    import agents.market_intelligence.market_data as md

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps([
                {
                    "category": "FII/FPI",
                    "date": "03-Dec-2026",
                    "buyValue": "12000.0",
                    "sellValue": "10500.0",
                    "netValue": "1500.0",
                },
                {
                    "category": "DII",
                    "date": "03-Dec-2026",
                    "buyValue": "9000.0",
                    "sellValue": "8000.0",
                    "netValue": "1000.0",
                },
            ]).encode("utf-8")

    monkeypatch.setattr(md, "_tradeflow_cache", None)
    monkeypatch.setattr(md, "_tradeflow_fetched_at", 0.0)
    monkeypatch.setattr(md.urllib.request, "urlopen", lambda *a, **kw: _FakeResp())
    monkeypatch.setattr(md, "_fetch_fo_flow", lambda *a, **kw: {})
    monkeypatch.setattr(md, "_fetch_usdinr_change_pct", lambda: 0.0)
    monkeypatch.setattr(md, "_save_tf_history", lambda *a, **kw: None)

    flow = fetch_fii_dii_flow()
    assert "flows" in flow
    cat_names = [c["category"] for c in flow["flows"]]
    assert "Estimated Other / Residual" in cat_names
    assert "Retail" not in cat_names, "'Retail' label should be replaced with 'Estimated Other / Residual'"
    assert "Crores" in flow.get("units", "")
    assert "Data Date:" in flow.get("display_date", "")


# ── 7. Scorecard Mathematical Audit ─────────────────────────────────────────

def test_trade_journal_scorecard_mathematical_integrity():
    """Verify Scorecard calculates resolved_win_rate strictly on resolved trades."""
    journal = TradeJournal()
    scorecard = journal.get_scorecard()

    if scorecard["total_signals"] == 0:
        # Clean CI/standalone DB has no prior closed trades; seed in-memory sample
        # so the scorecard math invariant holds independent of test execution order.
        journal._loaded = True
        journal._records = [
            SignalOutcome(
                symbol="RELIANCE",
                timestamp="2026-12-01T10:00:00+05:30",
                signal="LONG",
                quality_score=80,
                quality_grade="A",
                regime="TRENDING",
                hour_ist=10,
                confidence=80.0,
                data_quality=100.0,
                outcome=1,
                realized_r=2.0,
            ),
            SignalOutcome(
                symbol="TCS",
                timestamp="2026-12-01T11:00:00+05:30",
                signal="LONG",
                quality_score=75,
                quality_grade="B",
                regime="TRENDING",
                hour_ist=11,
                confidence=75.0,
                data_quality=100.0,
                outcome=-1,
                false_reason="NO_FOLLOW_THROUGH",
                realized_r=-1.0,
            ),
            SignalOutcome(
                symbol="INFY",
                timestamp="2026-12-01T12:00:00+05:30",
                signal="LONG",
                quality_score=70,
                quality_grade="B",
                regime="RANGING",
                hour_ist=12,
                confidence=70.0,
                data_quality=100.0,
                outcome=0,
                realized_r=0.0,
            ),
        ]
        scorecard = journal.get_scorecard()

    total = scorecard["total_signals"]
    resolved = scorecard["resolved"]
    wins = scorecard["wins"]
    losses = scorecard["losses"]
    timeouts = scorecard["timeouts"]

    assert total > 0
    assert resolved == wins + losses, "Resolved must equal wins + losses"
    assert timeouts >= 0
    if resolved > 0:
        expected_wr = round(wins / resolved, 4)
        assert scorecard["resolved_win_rate"] == expected_wr
        assert scorecard["overall_win_rate"] == expected_wr
        assert scorecard["resolution_rate"] == round(resolved / total, 4)
    else:
        assert scorecard["resolved_win_rate"] == 0.0

    assert "sample_status" in scorecard
    if resolved < 30:
        assert "INSUFFICIENT RESOLVED SAMPLE" in scorecard["sample_status"]


# ── 8. Swing Confluence Framing (No Unproven Win Probabilities) ────────────

def test_swingspectrum_setup_strength_framing():
    """Verify SwingSetup provides setup_strength_display and qualitative confluence grade."""
    setup = SwingSetup(
        symbol="INFY",
        pattern="Pullback in Trend",
        direction="LONG",
        strength=85,
        entry_zone=1500.0,
        stop_loss=1470.0,
        target_1=1530.0,
        target_2=1560.0,
        risk_reward=2.0,
        timeframe="1D",
        description="Daily trend pullback",
        indicators={"RSI": 55.0},
    )
    assert setup.setup_strength_display == "Setup Strength: 85/100"
    assert setup.confluence_grade == "High Confluence"
    assert not hasattr(setup, "calibrated_win_rate_pct"), "Empirically unproven percentage must be removed"
    d = asdict(setup)
    assert d["setup_strength_display"] == "Setup Strength: 85/100"
    assert d["confluence_grade"] == "High Confluence"


# ── 9. Screener Opportunities & Breakouts Fallback with Coverage ───────────

@pytest.mark.asyncio
async def test_screener_opportunities_endpoint():
    """Verify /api/screener/opportunities returns a valid list of opportunities."""
    from api.routes import get_screener_opportunities
    res = await get_screener_opportunities()
    assert "opportunities" in res
    assert isinstance(res["opportunities"], list)


@pytest.mark.asyncio
async def test_breakouts_endpoint_coverage(monkeypatch):
    """Verify /api/breakouts returns structured diagnostic status and coverage metrics."""
    from api import service as svc_mod
    from api.routers import swing as swing_router
    from api.routes import get_breakouts

    dates = pd.date_range("2026-10-01", periods=30, freq="B")
    close = [1500.0 + i * 2.0 for i in range(30)]
    close[-1] = 1600.0
    sample_df = pd.DataFrame({
        "timestamp": dates,
        "open": [c - 2.0 for c in close],
        "high": [c + 5.0 for c in close],
        "low": [c - 5.0 for c in close],
        "close": close,
        "volume": [1_500_000.0] * 30,
    })

    monkeypatch.setattr(svc_mod, "_daily_data_cache", {})
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: None)
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: None)
    monkeypatch.setattr(svc_mod, "get_dynamic_priority_symbols", lambda syms: list(syms)[:2])
    monkeypatch.setattr(swing_router, "fetch_ohlcv", lambda sym, p, i: sample_df.copy())

    res = await get_breakouts(min_strength=30)
    assert "all" in res
    assert "total_breakouts" in res
    assert "status" in res
    assert res["status"] in ("READY", "OK", "ZERO_RESULTS", "DATA_UNAVAILABLE", "ERROR")
    assert "coverage" in res
    cov = res["coverage"]
    assert "configured_universe" in cov
    assert "attempted" in cov
    assert "successful" in cov
    assert "skipped" in cov


@pytest.mark.asyncio
async def test_breakouts_rejects_stale_snapshot(monkeypatch):
    """Verify /api/breakouts ignores >12h old latest_breakouts snapshot and rescans fresh bars."""
    from api import service as svc_mod
    from api.routers import swing as swing_router

    monkeypatch.setattr(svc_mod, "_daily_data_cache", {})
    stale_snap = {
        "all": [{"symbol": "ICICIBANK", "ltp": 1498.5, "timestamp": "2026-11-05T09:55:50"}],
        "total_breakouts": 1,
        "updated_at": "2026-11-05T09:55:50",
        "status": "READY",
    }
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: stale_snap if k == "latest_breakouts" else default)
    saved = {}
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: saved.update({k: v}))

    dates = pd.date_range("2026-11-01", periods=25, freq="B")
    close = [1600.0 + i for i in range(25)]
    close[-1] = 1700.0
    sample_df = pd.DataFrame({
        "timestamp": dates,
        "open": close,
        "high": [c + 5.0 for c in close],
        "low": [c - 5.0 for c in close],
        "close": close,
        "volume": [2_000_000.0] * 25,
    })
    monkeypatch.setattr(swing_router, "fetch_ohlcv", lambda sym, p, i: sample_df.copy() if sym == "ICICIBANK" else None)
    monkeypatch.setattr(swing_router, "breakout_scan_all", lambda data, min_strength=30: {
        "all": [{"symbol": "ICICIBANK", "ltp": 1700.0}],
        "total_breakouts": 1,
    })

    res = await swing_router.get_breakouts(min_strength=30)
    assert res.get("source") != "DURABLE_SNAPSHOT"
    assert res["all"][0]["ltp"] == 1700.0
    assert "latest_breakouts" in saved


def test_movers_persisted_signals_volume_honesty(monkeypatch):
    """Verify lightweight movers hydrate volume from snapshot and avoid fake 0.1 Cr values."""
    from api import service as svc_mod

    monkeypatch.setattr(svc_mod, "_persisted_signals_snapshot", [
        {"symbol": "TATAMOTORS", "ltp": 433.8, "change_pct": 5.05, "volume": 0},
        {"symbol": "INFY", "ltp": 1500.0, "change_pct": 1.8, "volume": 0},
    ])
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: {
        "prices": {"TATAMOTORS": {"close": 433.8, "volume": 10_000_000}}
    } if k == "latest_market_snapshot" else default)

    movers = svc_mod._compute_gainers_losers_from_persisted_signals("gainers")
    by_sym = {m["symbol"]: m for m in movers}
    assert by_sym["TATAMOTORS"]["volume_cr"] == round(10_000_000 * 433.8 / 1e7, 1)
    assert by_sym["INFY"]["volume_cr"] is None


# ── 10. Macro Heatmap Resilience ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_macro_heatmap_endpoint():
    """Verify /api/edge/macro-heatmap returns asset class scores and doesn't fail."""
    from api.routes import get_edge_macro_heatmap
    res = await get_edge_macro_heatmap(force_refresh=False)
    assert "heatmap" in res
    assert isinstance(res["heatmap"], dict)
