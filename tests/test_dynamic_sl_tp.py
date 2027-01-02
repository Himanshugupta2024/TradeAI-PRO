"""Unit & API contract tests for the Hybrid Dynamic SL/TP Engine."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agents.execution.dynamic_sl_tp import (
    build_dynamic_sl_tp_plan,
    nudge_off_round_number,
)
from agents.execution.signal_lifecycle import (
    evaluate_alert_candle,
    reset_lifecycle_memory,
    track_paper_signal,
)
from agents.execution.trailing_sl import TrailingStopManager
from server import app


def _trend_bars(start: float = 100.0, step: float = 0.6, count: int = 40):
    h, l, c = [], [], []
    px = start
    for i in range(count):
        px += step if i % 4 != 3 else -step * 0.4
        c.append(round(px, 4))
        h.append(round(px + 1.0, 4))
        l.append(round(px - 1.0, 4))
    return h, l, c


def test_long_nse_exact_decimal_sizing_and_structure():
    h, l, c = _trend_bars(96.0, 0.2, 35)
    plan = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="RELIANCE",
        direction="LONG",
        entry=100.0,
        highs=h,
        lows=l,
        closes=c,
        atr_override=2.0,
        ob_low=96.5,
        ob_high=98.0,
        capital_inr=100000.0,
        risk_pct=0.5,
        mode="STRUCTURE_ONLY",
        regime_override="RANGING",
        enforce_net_rr_gate=False,
        actual_fill_price=100.0,
    )
    # In RANGING, verify exact geometry & OB - 0.25*ATR = 96.0
    assert plan["sl"] == 96.0
    assert plan["verdict"] == "APPROVED_PAPER"
    assert plan["tp1"] < plan["tp2"] < plan["tp3"]
    assert plan["rr1"] >= 1.5
    assert plan["quality_score"]["is_win_probability"] is False
    assert "OB low - 0.25×ATR" in plan["sl_basis"]

    # Explicit base formula check with UNKNOWN regime (exact sizing ₹100,000 * 0.5% / ₹4 = 125)
    plan_base = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="RELIANCE",
        direction="LONG",
        entry=100.0,
        atr_override=2.0,
        ob_low=96.5,
        capital_inr=100000.0,
        risk_pct=0.5,
        mode="STRUCTURE_ONLY",
        regime_override="UNKNOWN",
        enforce_net_rr_gate=False,
    )
    assert plan_base["sl"] == 96.0
    assert plan_base["sizing"]["risk_amount_inr"] == 500.0
    assert plan_base["verdict"] == "NO_TRADE"
    assert plan_base["block_reason"] == "FILL_RR_BELOW_MIN"
    assert plan_base["sizing"]["qty"] == 0.0
    assert plan_base["sizing"]["theoretical_qty"] == 125.0

    # Net-of-cost gate MUST reject tight opposing target (1.53R gross -> < 1.50R net after NSE statutory costs)
    plan_net_veto = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="RELIANCE",
        direction="LONG",
        entry=100.0,
        atr_override=2.0,
        ob_low=96.5,
        sr_resistances=[106.4],  # front-run 106.16 -> 1.54R gross -> ~1.40R net (< 1.50R)
        capital_inr=100000.0,
        risk_pct=0.5,
        mode="STRUCTURE_ONLY",
        regime_override="TRENDING",
        enforce_net_rr_gate=True,
        actual_fill_price=100.0,
    )
    assert plan_net_veto["verdict"] == "NO_TRADE"
    assert plan_net_veto["block_reason"] in ("FILL_RR_BELOW_MIN", "NET_RR_BELOW_MIN")


def test_news_event_blackout_and_reduced_risk_never_widens_sl(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    base = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=50000.0,
        atr_override=500.0, mode="ATR_ONLY", regime_override="TRENDING", fx_rate_to_inr=85.0,
    )
    reduced = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=50000.0,
        atr_override=500.0, mode="ATR_ONLY", regime_override="TRENDING", fx_rate_to_inr=85.0,
        news_context={"status": "OK", "sentiment": "BEARISH", "event_risk": {"action": "REDUCED_RISK"}},
    )
    assert reduced["sl"] == base["sl"]  # Never widens SL on news!
    assert reduced["sizing"]["effective_risk_pct"] < base["sizing"]["effective_risk_pct"]

    blackout = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=50000.0,
        atr_override=500.0, mode="ATR_ONLY", regime_override="TRENDING", fx_rate_to_inr=85.0,
        news_context={"status": "OK", "sentiment": "BEARISH", "event_risk": {"action": "EVENT_BLACKOUT"}},
    )
    assert blackout["verdict"] == "NO_TRADE"
    assert blackout["regime"] == "EVENT_DRIVEN"
    assert blackout["block_reason"] == "NEWS_EVENT_BLACKOUT"


def test_lifecycle_idempotent_duplicate_events_and_golden_fixture(monkeypatch):
    import json
    from pathlib import Path
    from agents.execution import dynamic_sl_tp as _dsl

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda _k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda _k, _v: None)

    al = track_paper_signal({
        "symbol": "BTCUSDT", "direction": "LONG", "entry": 100.0, "sl": 96.0, "tp1": 108.0,
        "tp2": 116.0, "scaled_out_pct": 50, "trigger_immediately": True,
    })
    al, _ = evaluate_alert_candle(al, high=109.0, low=101.0, close=108.5, ts_iso="2026-12-27T01:00:00+00:00")
    cnt1 = len(al["events"])
    pts1 = al["points_booked"]
    # Replaying identical candle/timestamp must NOT double-book or append duplicate event
    al, evs2 = evaluate_alert_candle(al, high=109.0, low=101.0, close=108.5, ts_iso="2026-12-27T01:00:00+00:00")
    assert len(al["events"]) == cnt1
    assert al["points_booked"] == pts1
    assert evs2 == []

    # Golden parity fixture check (Python side)
    fx_path = Path(__file__).resolve().parent / "fixtures" / "dynamic_sl_tp_golden.json"
    golden = json.loads(fx_path.read_text(encoding="utf-8"))
    for case in golden["cases"]:
        if case.get("type") == "round_nudge":
            _, nudged = nudge_off_round_number(case["sl"], case["direction"], case["atr"], case["ref_price"])
            assert nudged is case["expected_nudged"]


def test_tiny_ob_noise_floor_prevents_absurd_rr(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=300.0,
        ob_low=49970.0,  # tiny 30-pt OB candle vs 300-pt ATR
        sr_resistances=[51000.0],
        mode="HYBRID",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert plan["noise_floor_applied"] is True
    assert abs(50000.0 - plan["sl"]) >= 300.0 * 1.5 - 1e-6
    assert plan["rr1"] < 5.0


def test_opposing_resistance_front_run_blocks_low_rr():
    plan = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="TCS",
        direction="LONG",
        entry=100.0,
        atr_override=2.0,
        ob_low=96.5,
        sr_resistances=[105.0],  # front-run < 105 gives < 1.5R against ₹4 risk
        mode="STRUCTURE_ONLY",
        regime_override="TRENDING",
    )
    assert plan["verdict"] == "NO_TRADE"
    assert plan["block_reason"] == "OPPOSING_LEVEL_TOO_CLOSE"


def test_round_number_anti_stop_hunt_nudge():
    nudged, did = nudge_off_round_number(50000.0, "LONG", atr=300.0, ref_price=50800.0)
    assert did is True
    assert nudged < 50000.0

    nudged_s, did_s = nudge_off_round_number(2000.0, "SHORT", atr=15.0, ref_price=1980.0)
    assert did_s is True
    assert nudged_s > 2000.0


def test_crypto_leverage_liquidation_veto(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1000.0,  # 2% ATR -> 1.5x ATR = 3% SL
        leverage=50.0,        # approx liq ~1.8% -> 3% SL blows liquidation!
        mode="ATR_ONLY",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert plan["verdict"] == "NO_TRADE"
    assert plan["block_reason"] == "LIQUIDATION_PROXIMITY_FAIL"


def test_crypto_india_vda_post_tax_breakeven_and_fx_guard(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=500.0,
        mode="ATR_ONLY",  # 1.8x ATR SL -> 2.0R TP1
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert plan["tax_notes"]["regime"] == "INDIA_VDA"
    # At 1:2 R:R and 31.2% tax: 1 / (1 + 2 * 0.688) = 42.1%
    assert plan["rr1"] == 2.0
    assert plan["tax_notes"]["breakeven_win_rate_post_tax_pct"] == 42.1
    assert plan["sizing"]["qty"] > 0

    # Without FX rate, crypto sizing must NOT divide INR by USDT blindly
    no_fx = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=500.0,
        mode="ATR_ONLY",
        regime_override="TRENDING",
        fx_rate_to_inr=None,
    )
    # Either real FXService resolved it or qty is safely 0 with warning
    if no_fx["sizing"]["qty"] == 0:
        assert any("FX rate unavailable" in w for w in no_fx["warnings"])


def test_trailing_sl_uses_true_entry_and_ema20_mode(monkeypatch):
    monkeypatch.setattr("agents.execution.trailing_sl.get_runtime_state", lambda _k: None)
    monkeypatch.setattr("agents.execution.trailing_sl.set_runtime_state", lambda _k, _v: True)
    mgr = TrailingStopManager(trailing_atr_mult=2.0, breakeven_atr_threshold=1.0, state_file="test_dyn_tsm.json")
    mgr._states.clear()

    # Structure SL is 5 ATR away (NOT 2.0 * ATR!); old formula would compute wrong breakeven 95 != 100
    mgr.register(trade_id=77, direction="LONG", entry=100.0, sl=85.0, atr=3.0, trail_mode="EMA20")
    sl_after = mgr.update(77, "LONG", current_high=104.0, current_low=100.0, atr=3.0, ema20=102.5)
    assert sl_after == 102.5
    assert mgr._states[77].breakeven_triggered is True
    # Lower EMA20 must never loosen SL
    sl_keep = mgr.update(77, "LONG", current_high=104.0, current_low=101.0, atr=3.0, ema20=99.0)
    assert sl_keep == 102.5


def test_signal_lifecycle_50pct_scale_out_blended_points(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda _k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda _k, _v: None)

    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entry": 100.0,
        "sl": 96.0,
        "tp1": 108.0,  # 2.0R (+8 pts)
        "tp2": 116.0,  # 4.0R (+16 pts)
        "tp3": 124.0,
        "scaled_out_pct": 50,
        "sl_mode": "STRUCTURE",
        "cost_be_offset": 0.0,
        "trigger_immediately": True,
    })
    al, _ = evaluate_alert_candle(al, high=109.0, low=101.0, close=108.5)
    assert al["status"] == "TP1_HIT"
    assert al["remaining_pct"] == 50
    assert al["points_booked"] == 4.0  # 50% of +8
    # cost_be_offset=0.0 auto-fills Crypto default 20 bps BE offset (+0.20) -> blended 0.5*8 + 0.5*0.2 = 4.1
    al, _ = evaluate_alert_candle(al, high=104.0, low=99.5, close=100.0)
    assert al["status"] == "BE_TRAIL_EXIT"
    assert al["remaining_pct"] == 0
    assert al["cost_be_offset"] == pytest.approx(0.2, abs=0.001)
    assert al["points_booked"] == pytest.approx(4.1, abs=0.001)


def test_dynamic_sl_tp_api_endpoint_no_store(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    client = TestClient(app)
    resp = client.post("/api/risk/dynamic-sl-tp", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "entry": 50000.0,
        "atr_override": 1200.0,  # 2.4% ATR -> wide enough to clear 38 bps crypto spot net R:R
        "capital_inr": 100000.0,
        "risk_pct": 0.5,
        "mode": "HYBRID",
        "regime_override": "TRENDING",
    })
    assert resp.status_code == 200
    cc = resp.headers.get("cache-control", "").lower()
    assert "private" in cc and "no-store" in cc
    body = resp.json()
    assert body["paper_only"] is True
    assert body["verdict"] == "APPROVED_PAPER"
    assert body["tax_notes"]["regime"] == "INDIA_VDA"
    assert body["tp1"] < body["tp2"] < body["tp3"]


def test_stop_too_tight_for_fees_and_true_be_offset(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    # BTC at 50,000 with tiny 15m OB stop (0.16% = 80 pts): legacy fee-floor blocks with STOP_TOO_TIGHT_FOR_FEES
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        ob_low=49920.0,
        atr_override=40.0,
        mode="STRUCTURE_ONLY",
        timeframe="1h",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
        enforce_net_rr_gate=True,
        rules_override={"cost_filter_enabled": False, "force_hybrid_stop_mode": False},
    )
    assert plan["verdict"] == "NO_TRADE"
    assert plan["block_reason"] == "STOP_TOO_TIGHT_FOR_FEES"
    assert plan["scale_out_plan"]["true_be_offset"] > 0
    assert plan["scale_out_plan"]["fee_drag_r"] > 1.0


def test_signal_lifecycle_auto_true_be_offset_from_profile(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda _k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda _k, _v: None)

    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 100.0,
        "sl": 96.0,
        "tp1": 108.0,
        "tp2": 116.0,
        "scaled_out_pct": 50,
        "trigger_immediately": True,
    })
    assert al["cost_be_offset"] == pytest.approx(0.2)  # 20 bps CRYPTO roundtrip default
    assert al["setup_tf"] == "1h"
    al, _ = evaluate_alert_candle(al, high=109.0, low=101.0, close=108.5)
    assert al["current_sl"] == pytest.approx(100.2)
    al, _ = evaluate_alert_candle(al, high=104.0, low=99.5, close=100.0)
    assert al["status"] == "BE_TRAIL_EXIT"
    assert al["points_booked"] == pytest.approx(4.1)  # 50% * +8 + 50% * +0.2


def test_orderblock_engine_respects_timeframe_and_news_context():
    import pandas as pd
    from datetime import datetime, timedelta, timezone
    from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup

    t0 = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
    rows = []
    px = 50000.0
    for i in range(40):
        ts = t0 + timedelta(minutes=15 * i)
        if i == 30:
            rows.append((ts, px, px + 50.0, px - 120.0, px - 80.0, 100.0))
        elif i == 31:
            rows.append((ts, px - 80.0, px + 420.0, px - 90.0, px + 390.0, 600.0))
            px += 390.0
        else:
            rows.append((ts, px, px + 60.0, px - 60.0, px + 10.0, 100.0))
            px += 10.0
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    # Last bar opened 10 min ago -> must be dropped on 15m (900s), NOT kept as if 5m (300s)!
    now_ref = df["timestamp"].iloc[-1].to_pydatetime() + timedelta(minutes=10)
    res = analyze_orderblock_setup(
        "BTCUSDT",
        df,
        timeframe="15m",
        drop_incomplete=True,
        now_utc=now_ref,
        news_context={"status": "OK", "sentiment": "BEARISH", "event_risk": {"action": "EVENT_BLACKOUT"}},
    )
    assert res["timeframe"] == "15m"
    assert res["completed_bars"] <= 39
    if res["active_setup"] is not None:
        assert res["active_setup"]["timeframe"] == "15m"
        assert res["active_setup"]["dynamic_plan"]["news_context"]["event_risk_action"] == "EVENT_BLACKOUT"
        assert res["active_setup"]["dynamic_plan"]["verdict"] == "NO_TRADE"


def test_news_engine_cache_eviction_and_fail_open(monkeypatch):
    import agents.market_intelligence.news_engine as ne

    def _boom(**_kw):
        raise RuntimeError("RSS down")

    monkeypatch.setattr(ne, "fetch_public_rss_news", _boom)
    monkeypatch.setattr(
        "agents.market_intelligence.economic_calendar.fetch_live_economic_events",
        lambda **_kw: ([], "DATA_UNAVAILABLE"),
    )
    monkeypatch.setattr(ne, "_NEWS_CACHE", {})
    res = ne.get_market_news_intelligence(market="CRYPTO", symbol="BTCUSDT", force_refresh=True)
    assert res["status"] == "DATA_UNAVAILABLE"
    assert res["event_risk"]["action"] == "DATA_UNAVAILABLE"
    assert "RSS_ERROR" in res["source_health"]


def test_evaluate_signal_edge_ob_retest_zero_lookahead():
    from datetime import datetime, timedelta, timezone
    from scripts.evaluate_signal_edge import _simulate_variant

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    px = 50000.0
    for i in range(280):
        if i == 219:
            rows.append((px, px + 50.0, px - 250.0, px - 200.0, 100.0))
        elif i == 220:
            rows.append((px - 200.0, px + 800.0, px - 220.0, px + 700.0, 500.0))
            px += 700.0
        elif i == 222:
            rows.append((px, px + 50.0, 49850.0, px - 100.0, 200.0))
        else:
            rows.append((px, px + 180.0, px - 180.0, px + 15.0, 120.0))
            px += 15.0
    bars = {
        "t": [t0 + timedelta(hours=i) for i in range(len(rows))],
        "o": [r[0] for r in rows],
        "h": [r[1] for r in rows],
        "l": [r[2] for r in rows],
        "c": [r[3] for r in rows],
        "v": [r[4] for r in rows],
    }
    mutated = {k: list(v) for k, v in bars.items()}
    for i in range(260, 280):
        mutated["h"][i] = 90000.0
        mutated["l"][i] = 10000.0
        mutated["c"][i] = 85000.0

    for var in ("OB_RETEST_ATR", "OB_RETEST_HYBRID"):
        t1 = [tr for tr in _simulate_variant(bars, var, cost_pct=0.20, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", max_hold=24) if tr["idx"] <= 225]
        t2 = [tr for tr in _simulate_variant(mutated, var, cost_pct=0.20, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", max_hold=24) if tr["idx"] <= 225]
        assert t1 == t2


def test_dynamic_sl_tp_flags_counter_trend_ema50_and_barrier_warnings():
    """LONG entry in a steady downtrend must expose trend_context + EMA50 barrier warnings."""
    closes = [120.0 - i * 0.35 for i in range(60)]  # ends at ~99.35 below EMA20 & EMA50
    highs = [c + 0.6 for c in closes]
    lows = [c - 0.6 for c in closes]
    entry = closes[-1]
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="SOLUSDT",
        direction="LONG",
        entry=entry,
        highs=highs,
        lows=lows,
        closes=closes,
        timeframe="4h",
        current_price=entry,
        capital_inr=100000.0,
        risk_pct=0.5,
    )
    tc = plan["trend_context"]
    assert tc["ema50"] is not None and tc["ema50"] > entry
    assert tc["trend_stack"] == "BEARISH_STACK"
    assert tc["counter_trend_ema50"] is True
    assert any("COUNTER_TREND_EMA50" in w for w in plan["warnings"])
    assert any("HTF_4H_STACK_CONFLICT" in w for w in plan["warnings"])


def test_dynamic_sl_tp_maker_vs_taker_comparison_and_mode():
    """Default TAKER keeps strict cost; MAKER_LIMIT (8 bps) discloses fill uncertainty."""
    # Steady gentle move -> tight ATR so 20 bps taker drags net R:R while 8 bps maker clears
    closes = [48000.0 + (i % 4) * 40.0 for i in range(60)]
    highs = [c + 120.0 for c in closes]
    lows = [c - 120.0 for c in closes]
    entry = closes[-1]
    taker = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=entry,
        highs=highs,
        lows=lows,
        closes=closes,
        timeframe="1h",
        current_price=entry,
    )
    comp = taker["execution_cost_comparison"]
    assert taker["execution_mode"] == "TAKER"
    assert comp["maker_rt_bps"] == 8.0
    assert comp["maker_net_rr1"] >= comp["taker_net_rr1"]
    assert comp["saved_r_with_maker"] >= 0.0

    maker = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=entry,
        highs=highs,
        lows=lows,
        closes=closes,
        timeframe="1h",
        current_price=entry,
        execution_mode="MAKER_LIMIT",
    )
    assert maker["execution_mode"] == "MAKER_LIMIT"
    assert maker["sizing"]["estimated_roundtrip_bps"] == 8.0
    assert maker["cost_model"] == "CRYPTO_MAKER_LIMIT_EST"
    assert any("MAKER_LIMIT (8.0 bps RT)" in w for w in maker["warnings"])
    assert maker["net_rr_tp1"] >= taker["net_rr_tp1"]


def test_negative_backtest_edge_veto_and_fail_closed_news_gate():
    """CRYPTO 4h negative replay vetoes to NO_TRADE; missing news feed blocks fail-closed."""
    vetoed = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="4h",
        mode="HYBRID",
        regime_override="TRENDING",
        strategy="TRENDLINE_BREAKOUT",
        fx_rate_to_inr=85.0,
    )
    assert vetoed["verdict"] == "NO_TRADE"
    assert vetoed["block_reason"] == "NEGATIVE_BACKTEST_EDGE"
    assert vetoed["backtest_edge"]["n"] == 301
    assert vetoed["backtest_edge"]["expectancy_r"] == pytest.approx(-0.1718, abs=0.001)
    assert vetoed["backtest_edge"]["veto_no_trade"] is True

    daily_vetoed = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="1d",
        mode="HYBRID",
        regime_override="TRENDING",
        strategy="TRENDLINE_BREAKOUT",
        fx_rate_to_inr=85.0,
    )
    assert daily_vetoed["backtest_edge"]["veto_no_trade"] is True
    assert daily_vetoed["backtest_edge"]["expectancy_r"] == pytest.approx(0.0314, abs=0.001)
    assert daily_vetoed["backtest_edge"]["holdout_expectancy_r"] == pytest.approx(-0.1365, abs=0.001)
    assert daily_vetoed["verdict"] == "NO_TRADE"
    assert daily_vetoed["block_reason"] == "NEGATIVE_BACKTEST_EDGE"

    # Fail-closed when require_news_feed=True and news/calendar feed is unavailable
    for bad_ctx in (
        None,
        {"status": "DATA_UNAVAILABLE", "sentiment": "UNKNOWN", "event_risk": {"action": "DATA_UNAVAILABLE", "calendar_source": "DATA_UNAVAILABLE"}},
        {"status": "OK", "sentiment": "NEUTRAL", "event_risk": {"action": "CLEAR", "calendar_source": "DATA_UNAVAILABLE"}},
    ):
        blocked = build_dynamic_sl_tp_plan(
            market="CRYPTO",
            symbol="BTCUSDT",
            direction="LONG",
            entry=50000.0,
            atr_override=1200.0,
            timeframe="1d",
            mode="HYBRID",
            regime_override="TRENDING",
            strategy="NON_VETOED_UNIT_CHECK",
            news_context=bad_ctx,
            require_news_feed=True,
            fx_rate_to_inr=85.0,
        )
        assert blocked["verdict"] == "NO_TRADE"
        assert blocked["block_reason"] == "NEWS_FEED_UNAVAILABLE"

    clear_ok = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="1d",
        mode="HYBRID",
        regime_override="TRENDING",
        strategy="NON_VETOED_UNIT_CHECK",
        news_context={"status": "OK", "sentiment": "NEUTRAL", "event_risk": {"action": "CLEAR", "calendar_source": "LIVE_PUBLIC_CALENDAR (FF)"}},
        require_news_feed=True,
        fx_rate_to_inr=85.0,
    )
    assert clear_ok["verdict"] == "APPROVED_PAPER"

    client = TestClient(app)
    resp = client.get("/api/intelligence/chart-edge")
    assert resp.status_code == 200
    body = resp.json()
    assert body["buckets"]["CRYPTO:4h"]["veto_no_trade"] is True
    assert body["buckets"]["CRYPTO:4h"]["total_cost_bps_rt"] == 34.0
    assert body["buckets"]["CRYPTO:1d"]["veto_no_trade"] is True
    assert body["buckets"]["CRYPTO:1d"]["holdout_expectancy_r"] == pytest.approx(-0.1365, abs=0.001)
