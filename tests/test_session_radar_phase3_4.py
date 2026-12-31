"""Phase 3 & 4 offline tests: market intelligence metadata, CRITICAL event blackout,
strict Net-R:R / cost-R gate, portfolio risk limits, per-market caps, deterministic signal_id & INR sizing."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agents.market_intelligence import session_radar as sr
from agents.notifications import telegram_alerts as tg
from config import settings


@pytest.fixture(autouse=True)
def _clean_radar(monkeypatch):
    mem: dict = {}
    sr.reset_session_radar_state()
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: mem.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: mem.__setitem__(k, v))
    monkeypatch.setattr("agents.execution.signal_lifecycle.count_today_radar_consecutive_losses", lambda now_utc=None: 0)
    monkeypatch.setattr(tg, "send_session_radar_batch", lambda *a, **kw: {"sent": 0, "skipped_dedup": 0, "errors": []})
    yield mem


def test_phase3_enriches_real_market_intel_without_fabricating_missing():
    mkt_open = {"is_open": True, "status": "PEAK", "event_risk": {"status": "CLEAR"}}
    raw = [
        {
            "symbol": "ETHUSDT",
            "exec_tf": "1h",
            "status": "ok",
            "decision": "APPROVED_PAPER",
            "ltp": 2000.0,
            "regime_unified": {"regime": "TRENDING"},
            "htf": {"htf_trend": "BULLISH"},
            "h1": {"trend": "BULLISH"},
            "mtf_conflict": {"hard_conflict": False},
            "ltf_15m": {
                "market_structure": "BULLISH_BOS",
                "volume_ratio": 1.65,
                "vwap": 1980.0,
                "active_setup": {"direction": "BULLISH", "entry": 2000.0, "sl": 1940.0, "tp1": 2120.0, "tp2": 2180.0, "atr": 40.0},
            },
            "checklist": {"risk_summary": {"risk_reward": 2.0, "atr": 40.0}, "blocking_reasons": []},
            "data_quality": {"freshness_status": "LIVE", "block_trading": False},
        },
        {
            "symbol": "SOLUSDT",
            "exec_tf": "1h",
            "status": "ok",
            "decision": "APPROVED_PAPER",
            "ltp": 100.0,
            "ltf_15m": {
                "active_setup": {"direction": "BULLISH", "entry": 100.0, "sl": 97.0, "tp1": 106.0},
            },
            "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
            "data_quality": {"freshness_status": "LIVE", "block_trading": False},
        },
    ]
    top, blocked = sr._normalize_mtf_rows("CRYPTO", raw, mkt_open, "Binance Spot")
    assert blocked == []
    eth, sol = top[0], top[1]
    assert eth["strategy_version"] == sr.STRATEGY_VERSION
    assert eth["regime"] == "TRENDING"
    assert eth["atr"] == 40.0
    assert eth["atr_pct"] == 2.0
    assert eth["rel_volume"] == 1.65
    assert eth["vwap_context"] == "ABOVE_VWAP"
    assert eth["mtf_confluence"]["htf_1d"] == "BULLISH"
    assert eth["mtf_confluence"]["market_structure"] == "BULLISH_BOS"
    assert eth["mtf_confluence"]["hard_conflict"] is False

    # Missing fields stay honestly None / UNKNOWN — never fabricated!
    assert sol["regime"] == "UNKNOWN"
    assert sol["atr"] is None
    assert sol["rel_volume"] is None
    assert sol["vwap_context"] is None


def test_phase3_critical_event_triggers_hard_blackout_when_strict(monkeypatch):
    now = datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc)
    fake_ev = SimpleNamespace(
        impact="CRITICAL",
        markets=["CRYPTO", "FOREX"],
        timestamp_utc=(now + timedelta(minutes=10)).isoformat(),
        pre_window_min=30,
        post_window_min=30,
        title="FOMC Rate Decision",
    )
    monkeypatch.setattr(
        "agents.market_intelligence.economic_calendar.get_cached_live_events",
        lambda: ([fake_ev], "CACHE"),
    )
    monkeypatch.setattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", True)
    ev = sr._match_cached_event_caution("CRYPTO", now)
    assert ev["status"] == "EVENT_BLACKOUT"

    top, blocked = sr._normalize_mtf_rows(
        "CRYPTO",
        [{
            "symbol": "ETHUSDT", "exec_tf": "1h", "status": "ok", "decision": "APPROVED_PAPER", "ltp": 2000.0,
            "ltf_15m": {"active_setup": {"direction": "BULLISH", "entry": 2000.0, "sl": 1940.0, "tp1": 2120.0}},
            "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
            "data_quality": {"freshness_status": "LIVE"},
        }],
        {"is_open": True, "status": "PEAK", "event_risk": ev},
        "Binance Spot",
    )
    assert top == []
    assert "EVENT_BLACKOUT" in blocked[0]["badges"]
    assert any("EVENT_BLACKOUT" in r for r in blocked[0]["reason_codes"])

    # Switching flag off downgrades back to EVENT_CAUTION
    monkeypatch.setattr(settings, "SESSION_RADAR_EVENT_BLACKOUT_STRICT", False)
    assert sr._match_cached_event_caution("CRYPTO", now)["status"] == "EVENT_CAUTION"


def test_phase4_strict_cost_gate_blocks_avax_style_tight_stop(monkeypatch):
    # AVAX-like real example: gross R:R 1.77x, tight ~0.6% SL -> 34 bps eats >0.20R -> net R:R < 1.50x
    mkt_open = {"is_open": True, "status": "PEAK", "event_risk": {"status": "CLEAR"}}
    monkeypatch.setattr(settings, "SESSION_RADAR_STRICT_COST_GATE", True)
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_COST_R", 0.20)
    raw = [{
        "symbol": "AVAXUSDT",
        "exec_tf": "4h",
        "status": "ok",
        "decision": "APPROVED_PAPER",
        "ltp": 10.0,
        "ltf_15m": {"active_setup": {"direction": "SHORT", "entry": 10.0, "sl": 10.10, "tp1": 9.823}},
        "checklist": {"risk_summary": {"risk_reward": 1.77}, "blocking_reasons": []},
        "data_quality": {"freshness_status": "LIVE"},
    }]
    top, blocked = sr._normalize_mtf_rows("CRYPTO", raw, mkt_open, "Binance Spot")
    assert top == []
    assert "HIGH_COST" in blocked[0]["badges"]
    assert blocked[0]["cost_r"] is not None and blocked[0]["cost_r"] > 0.20
    assert blocked[0]["net_rr"] is not None and blocked[0]["net_rr"] < 1.50
    assert any("COST_R_EXCEEDS_MAX" in r for r in blocked[0]["reason_codes"])

    # Warn-only mode allows it through while still exposing honest cost_r / net_rr
    monkeypatch.setattr(settings, "SESSION_RADAR_STRICT_COST_GATE", False)
    top2, _ = sr._normalize_mtf_rows("CRYPTO", raw, mkt_open, "Binance Spot")
    assert len(top2) == 1
    assert top2[0]["cost_r"] > 0.20


def test_phase4_portfolio_risk_cluster_heat_per_market_and_deterministic_id(monkeypatch):
    tracked = []
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m: True)
    monkeypatch.setattr("agents.execution.signal_lifecycle.track_paper_signal", lambda p: tracked.append(dict(p)) or {"id": f"id-{len(tracked)}"})
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_OPEN_CRYPTO", 3)
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_OPEN_PER_MARKET_DIR", 5)  # isolate cluster cap test!
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_CLUSTER_SAME_DIR", 2)
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_HEAT_PCT", 2.5)
    monkeypatch.setattr(settings, "SESSION_RADAR_RISK_PCT_PER_TRADE", 0.5)
    monkeypatch.setattr(settings, "PAPER_CAPITAL_SOURCE_OF_TRUTH", "CONFIG")
    monkeypatch.setattr(settings, "PAPER_TRADING_CAPITAL", 100000.0)
    monkeypatch.setattr(sr, "_resolve_fx_to_inr", lambda ccy: 1.0 if ccy == "INR" else 85.0)

    # 2 open CRYPTO LONG -> 3rd CRYPTO LONG blocked by CORRELATED_EXPOSURE_LIMIT!
    open_alerts = [
        {"id": "c1", "market": "CRYPTO", "symbol": "BTCUSDT", "direction": "LONG", "status": "ACTIVE", "risk_pct": 0.5},
        {"id": "c2", "market": "CRYPTO", "symbol": "ETHUSDT", "direction": "LONG", "status": "ACTIVE", "risk_pct": 0.5},
    ]
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": list(open_alerts)})

    out = sr.dispatch_session_radar_side_effects({
        "scanned_at_utc": "2026-12-30T14:00:00+00:00",
        "risk_gate": {"daily_halt_active": False, "consecutive_losses": 0, "max_consecutive_losses": 3, "drawdown_pct": 0.0},
        "top_setups": [
            {"market": "CRYPTO", "symbol": "SOLUSDT", "direction": "LONG", "timeframe": "1h", "verdict": "APPROVED_PAPER", "entry": 100.0, "sl": 95.0, "tp1": 112.0, "regime": "TRENDING", "atr": 2.5, "quality_score": 78.0},
            {"market": "FOREX", "symbol": "EUR/USD", "direction": "SHORT", "timeframe": "4h", "verdict": "APPROVED_PAPER", "entry": 1.08, "sl": 1.085, "tp1": 1.07, "regime": "RANGING", "atr": 0.002, "quality_score": 75.0, "data_source_ts": "2026-12-30T12:00:00Z"},
        ],
    }, auto_track=True, send_telegram=False, max_open_global=10)

    assert out["auto_tracked"] == 1
    assert any("CORRELATED_EXPOSURE_LIMIT" in s for s in out["skipped_track"])
    fx_payload = tracked[0]
    assert fx_payload["symbol"] == "EUR/USD"
    assert fx_payload["signal_id"].startswith("sig-EUR-USD-")
    assert fx_payload["strategy_version"] == sr.STRATEGY_VERSION
    assert fx_payload["regime_at_entry"] == "RANGING"
    assert fx_payload["atr"] == 0.002
    assert fx_payload["quality_score"] == 75.0
    assert fx_payload["risk_inr"] == 500.0  # 0.5% of ₹100,000 exact Decimal INR
    assert fx_payload["suggested_qty"] == pytest.approx(500.0 / (0.005 * 85.0), rel=1e-3)
    assert out["portfolio_exposure"]["open_heat_pct"] == 1.5

    # Heat cap test: 2.2% open + 0.5% candidate > 2.5% -> blocked!
    open_heat = [
        {"id": "h1", "market": "FOREX", "symbol": "GBP/USD", "direction": "LONG", "status": "ACTIVE", "risk_pct": 1.1},
        {"id": "h2", "market": "COMMODITY", "symbol": "GOLD", "direction": "LONG", "status": "ACTIVE", "risk_pct": 1.1},
    ]
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": list(open_heat)})
    tracked.clear()
    out_heat = sr.dispatch_session_radar_side_effects({
        "scanned_at_utc": "2026-12-30T14:00:00+00:00",
        "risk_gate": {"daily_halt_active": False, "consecutive_losses": 0, "max_consecutive_losses": 3, "drawdown_pct": 0.0},
        "top_setups": [
            {"market": "CRYPTO", "symbol": "BTCUSDT", "direction": "SHORT", "timeframe": "4h", "verdict": "APPROVED_PAPER", "entry": 50000.0, "sl": 51000.0, "tp1": 47500.0},
        ],
    }, auto_track=True, send_telegram=False, max_open_global=10)
    assert out_heat["auto_tracked"] == 0
    assert any("PORTFOLIO_HEAT_EXCEEDED" in s for s in out_heat["skipped_track"])

    # Drawdown halt (>=10%) blocks entry cleanly
    tracked.clear()
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": []})
    out_dd = sr.dispatch_session_radar_side_effects({
        "scanned_at_utc": "2026-12-30T14:00:00+00:00",
        "risk_gate": {"daily_halt_active": False, "consecutive_losses": 0, "max_consecutive_losses": 3, "drawdown_pct": 10.5},
        "top_setups": [
            {"market": "CRYPTO", "symbol": "BTCUSDT", "direction": "SHORT", "timeframe": "4h", "verdict": "APPROVED_PAPER", "entry": 50000.0, "sl": 51000.0, "tp1": 47500.0},
        ],
    }, auto_track=True, send_telegram=False, max_open_global=10)
    assert out_dd["auto_tracked"] == 0
    assert any("DRAWDOWN_HALT" in s for s in out_dd["skipped_track"])


def test_multicurrency_paper_risk_sizing_and_blocker_code_cleanup(monkeypatch):
    # Live ETHUSDT regression: ₹2,500 risk on $36.23 SL @ 85 USDT/INR must be ~0.8118 ETH, NOT 69.0036!
    qty_eth, risk_eth = sr._compute_paper_risk_sizing(
        1562.55, 1526.32, capital_inr=500000.0, risk_pct=0.5,
        market="CRYPTO", symbol="ETHUSDT", fx_rate_to_inr=85.0,
    )
    assert risk_eth == 2500.0
    assert qty_eth == pytest.approx(0.8118, abs=1e-3)

    # NSE uses INR identity (1.0)
    qty_nse, risk_nse = sr._compute_paper_risk_sizing(
        1300.0, 1275.0, capital_inr=500000.0, risk_pct=0.5,
        market="NSE", symbol="RELIANCE",
    )
    assert risk_nse == 2500.0 and qty_nse == 100.0

    # Unavailable FX returns None instead of dividing INR directly by USD distance
    monkeypatch.setattr(sr, "_resolve_fx_to_inr", lambda _ccy: None)
    qty_na, risk_na = sr._compute_paper_risk_sizing(
        1562.55, 1526.32, capital_inr=500000.0, risk_pct=0.5,
        market="CRYPTO", symbol="ETHUSDT",
    )
    assert risk_na == 2500.0 and qty_na is None

    # Blocker code cleanup strips Step N (...) / MTF Discipline Gate / SKIP prefixes
    counts = sr._count_blocker_codes([
        {"reason_codes": [
            "Step 5 (Risk, R:R & Costs): NET_RR_BELOW_MIN: net R:R 1.2x < 1.5x",
            "Step 2 (HTF Structure (1D / 4H)): MTF_HARD_CONFLICT: 1D BEARISH vs 4H BULLISH",
            "Step 6 (Execution): EVENT_BLACKOUT: FOMC",
            "MTF Discipline Gate: COST_R_EXCEEDS_MAX: 0.27R > 0.20R",
        ]}
    ])
    assert counts == {
        "NET_RR_BELOW_MIN": 1,
        "MTF_HARD_CONFLICT": 1,
        "EVENT_BLACKOUT": 1,
        "COST_R_EXCEEDS_MAX": 1,
    }
