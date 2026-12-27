"""Tests for Step-1 rule switches, unified backtest cost model, and Step-2 random baseline."""
from __future__ import annotations

import pytest

from agents.execution.contract_specs import compute_roundtrip_cost_breakdown
from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan, get_rule_switches
from scripts.evaluate_signal_edge import _run_random_baseline_1000, _summarize_step2_bucket


def test_default_rule_switches_enabled():
    sw = get_rule_switches()
    assert sw["cost_filter_enabled"] is True
    assert sw["max_cost_r"] == pytest.approx(0.2)
    assert sw["use_backtest_cost_model"] is True
    assert sw["disable_15m_signals"] is True
    assert sw["nse_cash_no_overnight_short"] is True
    assert sw["enforce_fill_rr_gate"] is True
    assert sw["min_fill_rr"] == pytest.approx(1.5)
    assert sw["disable_quality_score_gating"] is True
    assert sw["force_hybrid_stop_mode"] is True


def test_unified_backtest_cost_model_matches_planner():
    bd = compute_roundtrip_cost_breakdown("BTCUSDT", market_hint="CRYPTO")
    assert bd["fee_bps_rt"] == pytest.approx(20.0)
    assert bd["spread_bps_rt"] == pytest.approx(4.0)
    assert bd["slippage_bps_rt"] == pytest.approx(10.0)
    assert bd["total_bps_rt"] == pytest.approx(34.0)

    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="1h",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert plan["sizing"]["estimated_roundtrip_bps"] == pytest.approx(34.0)
    assert "BACKTEST_MATCH" in plan["cost_model"]


def test_cost_r_filter_blocks_above_0_2():
    # Entry=50000, cost=34bps -> 170 pts RT. ATR=400 -> 1.8x=720 -> cost_R=170/720=0.236 > 0.2 -> NO_TRADE!
    blocked = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=400.0,
        timeframe="1h",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert blocked["verdict"] == "NO_TRADE"
    assert blocked["block_reason"] == "COST_R_EXCEEDS_MAX"
    assert blocked["cost_r"] > 0.2

    # Same setup with switch off passes cost_R check
    old_ok = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=400.0,
        timeframe="1h",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
        rules_override={"cost_filter_enabled": False, "enforce_fill_rr_gate": False},
        enforce_net_rr_gate=False,
    )
    assert old_ok["block_reason"] != "COST_R_EXCEEDS_MAX"


def test_15m_signals_disabled_by_switch():
    blocked = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="15m",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert blocked["verdict"] == "NO_TRADE"
    assert blocked["block_reason"] == "TIMEFRAME_15M_DISABLED"
    assert blocked["sizing"]["qty"] == 0.0
    assert blocked["sizing"]["theoretical_qty"] > 0
    assert blocked["sizing"]["qty_withheld_reason"] == "TIMEFRAME_15M_DISABLED"

    allowed = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=1200.0,
        timeframe="15m",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
        rules_override={"disable_15m_signals": False},
    )
    assert allowed["verdict"] == "APPROVED_PAPER"


def test_nse_cash_no_overnight_short_futures_only():
    blocked = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="RELIANCE.NS",
        direction="SHORT",
        entry=1500.0,
        atr_override=40.0,
        timeframe="1d",
        strategy_mode="SWING",
        regime_override="TRENDING",
    )
    assert blocked["verdict"] == "NO_TRADE"
    assert blocked["block_reason"] == "FUTURES_ONLY"
    assert blocked["trade_eligibility"] == "futures only"
    assert blocked["futures_only"] is True

    # Old switch allows research comparison
    old_ok = build_dynamic_sl_tp_plan(
        market="NSE_EQUITY",
        symbol="RELIANCE.NS",
        direction="SHORT",
        entry=1500.0,
        atr_override=40.0,
        timeframe="1d",
        strategy_mode="SWING",
        regime_override="TRENDING",
        rules_override={"nse_cash_no_overnight_short": False},
    )
    assert old_ok["block_reason"] != "FUTURES_ONLY"


def test_fill_rr_below_1_5_blocked():
    # Planned entry=50000, ATR=900 (min 1.8x=1620 -> SL=48380), front-run TP1=~52500 (~1.54R >= 1.50),
    # worse fill at 50150 -> reward=2350 / risk=1770 = 1.33R < 1.50 -> FILL_RR_BELOW_MIN!
    blocked = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        ob_low=48700.0,
        atr_override=900.0,
        sr_resistances=[52635.0],
        timeframe="1h",
        regime_override="TRENDING",
        actual_fill_price=50150.0,
        fx_rate_to_inr=85.0,
        enforce_net_rr_gate=False,
    )
    assert blocked["verdict"] == "NO_TRADE"
    assert blocked["rr1"] >= 1.5
    assert blocked["rr_at_fill"] < 1.5
    assert blocked["block_reason"] == "FILL_RR_BELOW_MIN"


def test_quality_score_marked_not_validated_and_structure_only_forced_hybrid():
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        ob_low=49500.0,
        atr_override=1200.0,
        mode="STRUCTURE_ONLY",
        timeframe="1h",
        regime_override="TRENDING",
        fx_rate_to_inr=85.0,
    )
    assert plan["mode"] == "HYBRID"
    assert plan["mode_forced_hybrid"] is True
    assert plan["quality_score"]["label"] == "not validated"
    assert plan["quality_score"]["status"] == "not validated"
    assert plan["quality_score"]["validated"] is False


def test_step2_random_baseline_and_bucket_summary():
    trades = [
        {"gross_r": 2.0, "cost_r": 0.1, "net_r": 1.9, "rand_long_net_r": 1.9, "rand_short_net_r": -1.1},
        {"gross_r": 2.0, "cost_r": 0.1, "net_r": 1.9, "rand_long_net_r": 1.9, "rand_short_net_r": -1.1},
        {"gross_r": 2.0, "cost_r": 0.1, "net_r": 1.9, "rand_long_net_r": 1.9, "rand_short_net_r": -1.1},
        {"gross_r": 2.0, "cost_r": 0.1, "net_r": 1.9, "rand_long_net_r": 1.9, "rand_short_net_r": -1.1},
    ]
    s = _summarize_step2_bucket(trades)
    assert s["trades"] == 4
    assert s["win_rate_pct"] == 100.0
    assert s["gross_r_avg"] == pytest.approx(2.0)
    assert s["cost_r_avg"] == pytest.approx(0.1)
    assert s["net_r_avg"] == pytest.approx(1.9)

    rnd = _run_random_baseline_1000(trades, n_runs=1000, seed=42)
    assert rnd["runs"] == 1000
    assert rnd["beat_pct"] > 90.0
