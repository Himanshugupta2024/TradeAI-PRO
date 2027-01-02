"""Focused unit & API tests for direction_guard, SL accuracy, OB sync, and lifecycle transitions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from agents.execution.direction_guard import make_signal_id, validate_trade_plan
from agents.execution.dynamic_sl_tp import (
    analyze_regime_details,
    build_dynamic_sl_tp_plan,
    default_max_signal_age_sec,
)
from agents.execution.signal_lifecycle import (
    evaluate_alert_candle,
    reset_lifecycle_memory,
    track_paper_signal,
)
from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup
from server import app


def test_direction_guard_long_short_geometry_and_mismatch():
    # Valid LONG & SHORT
    ok_long = validate_trade_plan(
        "LONG", 49408.67, 49219.06, 49763.89, 49891.02, 50062.64,
        signal_direction="LONG", current_price=49410.0,
        last_candle_ts="2026-12-27T00:00:00+00:00", symbol="BTCUSDT", timeframe="15m",
    )
    assert ok_long["valid"] is True
    assert ok_long["status"] == "OK"
    assert ok_long["signal_id"] == make_signal_id(
        "BTCUSDT", "15m", "LONG", 49408.67, 49219.06, 49763.89, "2026-12-27T00:00:00+00:00"
    )

    ok_short = validate_trade_plan(
        "SHORT", 100.0, 105.0, 92.0, 88.0, 82.0,
        signal_direction="BEARISH", current_price=99.5, symbol="SOLUSDT", timeframe="15m",
    )
    assert ok_short["valid"] is True
    assert ok_short["direction"] == "SHORT"

    # Screenshot bug: SHORT label paired with LONG geometry -> INVALID_TRADE_PLAN
    mismatch = validate_trade_plan(
        "SHORT", 49408.67, 49219.06, 49763.89, 49891.02, 50062.64,
        signal_direction="SHORT", symbol="BTCUSDT", timeframe="15m",
    )
    assert mismatch["valid"] is False
    assert mismatch["status"] == "INVALID_TRADE_PLAN"

    # Label says SHORT while geometry is LONG (direction arg = LONG, signal_direction = SHORT)
    label_mismatch = validate_trade_plan(
        "LONG", 49408.67, 49219.06, 49763.89, 49891.02, 50062.64,
        signal_direction="SHORT", symbol="BTCUSDT", timeframe="15m",
    )
    assert label_mismatch["valid"] is False
    assert label_mismatch["status"] == "INVALID_TRADE_PLAN"

    # Bad TP ordering (TP2 <= TP1 for LONG)
    bad_tp = validate_trade_plan("LONG", 100.0, 95.0, 110.0, 109.0, 115.0)
    assert bad_tp["valid"] is False
    assert bad_tp["status"] == "INVALID_TRADE_PLAN"

    # Live price below LONG SL -> SL_HIT (screenshot: 49185.88 < 49219.06)
    sl_breached = validate_trade_plan(
        "LONG", 49408.67, 49219.06, 49763.89, 49891.02, 50062.64,
        current_price=49185.88, symbol="BTCUSDT", timeframe="15m",
    )
    assert sl_breached["valid"] is False
    assert sl_breached["status"] == "SL_HIT"

    # Expired signal candle
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    expired = validate_trade_plan(
        "LONG", 100.0, 95.0, 110.0, last_candle_ts=old_ts, max_age_sec=900,
    )
    assert expired["valid"] is False
    assert expired["status"] == "EXPIRED"


def test_dynamic_plan_sl_hit_mismatch_caps_and_decisions():
    # Direction mismatch -> INVALID_TRADE_PLAN (never APPROVED_PAPER)
    mis = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", signal_direction="SHORT",
        entry=50000.0, atr_override=1200.0, regime_override="TRENDING", fx_rate_to_inr=85.0,
    )
    assert mis["verdict"] == "NO_TRADE"
    assert mis["signal_decision"] == "INVALID_TRADE_PLAN"
    assert mis["invalidation_reason"]

    # Breached live price -> SL_HIT
    hit = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=49408.67, ob_low=49250.0, atr_override=100.0, current_price=49185.88,
        mode="STRUCTURE_ONLY", regime_override="TRENDING", fx_rate_to_inr=85.0,
        enforce_net_rr_gate=False,
    )
    assert hit["verdict"] == "NO_TRADE"
    assert hit["signal_decision"] == "SL_HIT"

    # Wide structural stop exceeding max_sl_atr -> NO_TRADE: STOP_DISTANCE_TOO_LARGE
    wide = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY", symbol="RELIANCE", direction="LONG",
        entry=100.0, ob_low=90.0, atr_override=2.0, max_sl_atr=3.0,
        mode="HYBRID", regime_override="TRENDING", enforce_net_rr_gate=False,
    )
    assert wide["verdict"] == "NO_TRADE"
    assert wide["block_reason"] == "STOP_DISTANCE_TOO_LARGE"
    assert wide["signal_decision"] == "NO_TRADE"
    assert "STOP_DISTANCE_TOO_LARGE" in wide["explanation"]
    assert wide["sl_atr_distance"] > 3.0

    # Entry extended > 1.0x ATR -> WAIT_FOR_PULLBACK
    ext = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=50000.0, atr_override=1200.0, current_price=51800.0,
        max_entry_ext_atr=1.0, regime_override="TRENDING", fx_rate_to_inr=85.0,
    )
    assert ext["verdict"] == "NO_TRADE"
    assert ext["signal_decision"] == "WAIT_FOR_PULLBACK"
    assert ext["entry_extension_atr"] == 1.5

    # Retest flag -> WAIT_FOR_RETEST
    ret = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=50000.0, atr_override=1200.0, current_price=50100.0,
        require_retest=True, regime_override="TRENDING", fx_rate_to_inr=85.0,
    )
    assert ret["verdict"] == "NO_TRADE"
    assert ret["signal_decision"] == "WAIT_FOR_RETEST"

    # Choppy regime -> CHOPPY_MARKET
    chop = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=50000.0, atr_override=1200.0, regime_override="CHOPPY", fx_rate_to_inr=85.0,
    )
    assert chop["verdict"] == "NO_TRADE"
    assert chop["block_reason"] == "CHOPPY_MARKET"
    assert "CHOPPY_MARKET" in chop["explanation"]

    # Transparency fields on valid SELL_SETUP (intraday MIS or F&O; overnight NSE cash SHORT is futures only!)
    cash_short = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY", symbol="TCS", direction="SHORT",
        entry=100.0, ob_high=103.5, atr_override=2.0,
        last_candle_ts="2026-12-27T01:00:00+00:00",
        regime_override="TRENDING", enforce_net_rr_gate=False,
    )
    assert cash_short["verdict"] == "NO_TRADE"
    assert cash_short["block_reason"] == "FUTURES_ONLY"
    assert cash_short["trade_eligibility"] == "futures only"

    sell = build_dynamic_sl_tp_plan(
        market="INDEX_FUTURES", symbol="NIFTYFUT", direction="SHORT",
        entry=100.0, ob_high=103.5, atr_override=2.0,
        last_candle_ts="2026-12-27T01:00:00+00:00",
        regime_override="TRENDING", enforce_net_rr_gate=False,
        actual_fill_price=100.0,
    )
    assert sell["verdict"] == "APPROVED_PAPER"
    assert sell["signal_decision"] == "SELL_SETUP"
    for field in (
        "sl_pct_distance", "sl_atr_distance", "structural_ref", "atr_buffer",
        "applied_adjustment", "signal_id", "calculated_at", "last_candle_ts",
        "signal_decision", "invalidation_reason",
    ):
        assert field in sell
    assert sell["structural_ref"].startswith("OB_HIGH:")
    assert sell["atr_buffer"] > 0


def test_tiny_ob_noise_floor_recalculates_qty_to_preserve_risk():
    raw_struct = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY", symbol="INFY", direction="LONG",
        entry=1000.0, ob_low=997.0, atr_override=10.0,
        capital_inr=100000.0, risk_pct=0.5, mode="STRUCTURE_ONLY",
        regime_override="UNKNOWN", enforce_net_rr_gate=False,
        rules_override={"force_hybrid_stop_mode": False},
    )
    floored = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY", symbol="INFY", direction="LONG",
        entry=1000.0, ob_low=997.0, atr_override=10.0,
        capital_inr=100000.0, risk_pct=0.5, mode="HYBRID",
        regime_override="UNKNOWN", enforce_net_rr_gate=False,
    )
    assert floored["noise_floor_applied"] is True
    assert "NOISE_FLOOR" in floored["applied_adjustment"]
    assert floored["risk_per_unit"] > raw_struct["risk_per_unit"]
    assert floored["verdict"] == "NO_TRADE"
    assert floored["sizing"]["qty"] == 0.0
    assert raw_struct["sizing"]["qty"] == 0.0
    assert floored["sizing"]["theoretical_qty"] < raw_struct["sizing"]["theoretical_qty"]
    assert floored["sizing"]["theoretical_qty"] * floored["risk_per_unit"] <= floored["sizing"]["risk_amount_inr"] + 1e-6


def test_breakout_regime_detected_without_lookahead():
    # 24 calm bars inside 99..101 then bar 25 breaks cleanly above 101 with high volume
    closes = [100.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(24)] + [102.5]
    highs = [100.8] * 24 + [102.7]
    lows = [99.2] * 24 + [100.0]
    vols = [1000.0] * 24 + [2000.0]
    det = analyze_regime_details(closes, highs, lows, volumes=vols)
    assert det["regime"] == "BREAKOUT"


def test_orderblock_engine_syncs_signal_id_and_rejects_countertrend_fallback():
    start = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
    rows = []
    px = 100.0
    for i in range(16):
        o = px
        c = px + (0.25 if i % 2 == 0 else -0.25)
        rows.append({"timestamp": start + timedelta(minutes=5 * i), "open": o, "high": max(o, c) + 0.15, "low": min(o, c) - 0.15, "close": c, "volume": 10000.0})
        px = c
    rows.append({"timestamp": start + timedelta(minutes=5 * 16), "open": 100.1, "high": 100.2, "low": 99.6, "close": 99.7, "volume": 18000.0})
    rows.append({"timestamp": start + timedelta(minutes=5 * 17), "open": 99.7, "high": 102.2, "low": 99.65, "close": 102.0, "volume": 50000.0})
    rows.append({"timestamp": start + timedelta(minutes=5 * 18), "open": 102.0, "high": 103.0, "low": 101.8, "close": 102.6, "volume": 20000.0})
    df = pd.DataFrame(rows)

    res = analyze_orderblock_setup("RELIANCE", df, preferred_direction="BULLISH", drop_incomplete=False)
    assert res["status"] == "CONFIRMED"
    setup = res["active_setup"]
    assert setup["signal_id"] == setup["dynamic_plan"]["signal_id"]
    assert setup["trade_direction"] == setup["dynamic_plan"]["direction"] == "LONG"

    # Requesting BEARISH when only a BULLISH OB exists must NOT fall back to the opposing OB
    res_bear = analyze_orderblock_setup("RELIANCE", df, preferred_direction="BEARISH", drop_incomplete=False)
    assert res_bear["status"] == "NO_SETUP"
    assert res_bear["active_setup"] is None


def test_lifecycle_sl_breach_and_expired_transitions(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda _k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda _k, _v: None)

    # Already-breached current_price rejected at tracking time
    with pytest.raises(ValueError, match="SL_HIT"):
        track_paper_signal({
            "symbol": "BTCUSDT", "direction": "LONG",
            "entry": 49408.67, "sl": 49219.06, "tp1": 49763.89, "tp2": 49891.02,
            "current_price": 49185.88,
        })

    # Active alert transitions to SL_HIT via current_price even if candle low > SL
    al = track_paper_signal({
        "symbol": "BTCUSDT", "direction": "LONG",
        "entry": 100.0, "sl": 96.0, "tp1": 108.0, "tp2": 112.0,
        "trigger_immediately": True,
        "expires_at": "2026-12-27T02:00:00+00:00",
    })
    al, evs = evaluate_alert_candle(
        al, high=101.0, low=98.0, close=99.0, current_price=95.5,
        ts_iso="2026-12-27T03:00:00+00:00",
    )
    assert al["status"] == "SL_HIT"  # SL_HIT takes priority over EXPIRED
    assert evs[-1]["type"] == "SL_HIT"

    # Re-evaluating terminal SL_HIT alert is a no-op (idempotent)
    al2, evs2 = evaluate_alert_candle(
        al, high=115.0, low=90.0, close=114.0, ts_iso="2026-12-27T04:00:00+00:00"
    )
    assert al2["status"] == "SL_HIT"
    assert evs2 == []

    # Pending alert past expires_at transitions to EXPIRED
    pend = track_paper_signal({
        "symbol": "ETHUSDT", "direction": "LONG",
        "entry": 2000.0, "sl": 1950.0, "tp1": 2100.0, "tp2": 2200.0,
        "expires_at": "2026-12-27T01:00:00+00:00",
    })
    pend, exp_evs = evaluate_alert_candle(
        pend, high=2050.0, low=2010.0, close=2030.0, ts_iso="2026-12-27T01:05:00+00:00"
    )
    assert pend["status"] == "EXPIRED"
    assert pend["remaining_pct"] == 0
    assert exp_evs[-1]["type"] == "EXPIRED"


def test_checklist_dynamic_sl_tp_api_accepts_new_fields_no_store():
    client = TestClient(app)
    resp = client.post("/api/risk/dynamic-sl-tp", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "entry": 50000.0,
        "atr_override": 1200.0,
        "current_price": 51800.0,
        "last_candle_ts": "2026-12-27T01:00:00+00:00",
        "max_sl_atr": 3.5,
        "max_entry_ext_atr": 1.0,
        "require_retest": False,
        "regime_override": "TRENDING",
    })
    assert resp.status_code == 200
    cc = resp.headers.get("cache-control", "").lower()
    assert "private" in cc and "no-store" in cc
    body = resp.json()
    assert body["signal_decision"] == "WAIT_FOR_PULLBACK"
    assert body["last_candle_ts"] == "2026-12-27T01:00:00+00:00"
    assert body["signal_id"]
    assert body["sizing"]["qty"] == 0.0  # WAIT_FOR_PULLBACK is not APPROVED_PAPER
    assert body["sizing"]["theoretical_qty"] > 0
    assert body["paper_only"] is True


def test_signal_age_ttl_expiry_blocks_stale_plans_and_obs():
    assert default_max_signal_age_sec("5m") == 1200.0
    assert default_max_signal_age_sec("15m") == 2700.0
    assert default_max_signal_age_sec("1h") == 10800.0
    assert default_max_signal_age_sec("4h") == 43200.0
    assert default_max_signal_age_sec("1d") == 345600.0
    assert default_max_signal_age_sec("unknown_tf") == 10800.0

    ref_now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    stale_ts = (ref_now - timedelta(days=56)).isoformat()
    fresh_ts = (ref_now - timedelta(minutes=30)).isoformat()

    stale = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=50000.0, atr_override=1200.0, regime_override="TRENDING",
        timeframe="1h", last_candle_ts=stale_ts, enforce_expiry=True,
        now_utc=ref_now, fx_rate_to_inr=85.0,
    )
    assert stale["verdict"] == "NO_TRADE"
    assert stale["block_reason"] == "EXPIRED"
    assert stale["signal_decision"] == "EXPIRED"
    assert stale["max_age_sec"] == 10800.0
    assert stale["sizing"]["qty"] == 0.0
    assert stale["sizing"]["theoretical_qty"] > 0

    fresh = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG",
        entry=50000.0, atr_override=1200.0, regime_override="TRENDING",
        timeframe="1h", last_candle_ts=fresh_ts, enforce_expiry=True,
        now_utc=ref_now, fx_rate_to_inr=85.0,
    )
    assert fresh["verdict"] == "APPROVED_PAPER"
    assert fresh["max_age_sec"] == 10800.0
    assert fresh["sizing"]["qty"] > 0

    # OB engine enforces TTL automatically when now_utc is supplied
    start = datetime(2026, 10, 31, 4, 0, tzinfo=timezone.utc)
    rows = []
    px = 100.0
    for i in range(16):
        o = px
        c = px + (0.25 if i % 2 == 0 else -0.25)
        rows.append({"timestamp": start + timedelta(minutes=5 * i), "open": o, "high": max(o, c) + 0.15, "low": min(o, c) - 0.15, "close": c, "volume": 10000.0})
        px = c
    rows.append({"timestamp": start + timedelta(minutes=5 * 16), "open": 100.1, "high": 100.2, "low": 99.6, "close": 99.7, "volume": 18000.0})
    rows.append({"timestamp": start + timedelta(minutes=5 * 17), "open": 99.7, "high": 102.2, "low": 99.65, "close": 102.0, "volume": 50000.0})
    rows.append({"timestamp": start + timedelta(minutes=5 * 18), "open": 102.0, "high": 103.0, "low": 101.8, "close": 102.6, "volume": 20000.0})
    df_old = pd.DataFrame(rows)

    res_replay = analyze_orderblock_setup("RELIANCE", df_old, preferred_direction="BULLISH", drop_incomplete=False)
    assert res_replay["status"] == "CONFIRMED"

    res_live_stale = analyze_orderblock_setup(
        "RELIANCE", df_old, preferred_direction="BULLISH", drop_incomplete=False, now_utc=ref_now,
    )
    assert res_live_stale["status"] == "NO_SETUP"
    assert res_live_stale["reason"] == "EXPIRED"
    assert res_live_stale["active_setup"] is None
