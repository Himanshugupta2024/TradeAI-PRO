"""Unit tests for Phase 1-6 signal edge, precision, correlation cap & FX weighting."""
from agents.execution.position_sizing import check_cluster_correlation_cap, regime_adjusted_risk_pct
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.execution.signal_lifecycle import list_paper_alerts, reset_lifecycle_memory, track_paper_signal
from agents.market_intelligence.orderblock_engine import _round_px


def test_orderblock_dynamic_price_precision():
    assert _round_px(3.08124) == 3.0812
    assert _round_px(0.049234) == 0.04923
    assert _round_px(0.000123456) == 0.00012346
    assert _round_px(49357.456) == 49357.46


def test_pretrade_checklist_blank_capital_fails_closed():
    res = evaluate_pretrade_checklist({
        "market": "CRYPTO",
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "regime": "BULLISH",
        "htf_trend": "BULLISH",
        "has_ob_zone": True,
        "has_fvg": True,
        "ltf_structure_event": "BOS",
        "volume_confirmed": True,
        "capital_inr": 0,
        "entry_price": 50000,
        "stop_loss": 49000,
        "target_price": 52500,
        "quote_fresh": True,
    })
    assert res["decision"] == "NO_TRADE"
    assert any("Capital" in r for r in res["blocking_reasons"])


def test_pretrade_checklist_net_rr_rejects_fee_eaten_setup():
    res = evaluate_pretrade_checklist({
        "market": "NSE",
        "symbol": "RELIANCE",
        "direction": "LONG",
        "regime": "BULLISH",
        "htf_trend": "BULLISH",
        "has_ob_zone": True,
        "has_fvg": True,
        "ltf_structure_event": "BOS",
        "volume_confirmed": True,
        "capital_inr": 100000,
        "max_risk_pct": 1.0,
        "entry_price": 1000,
        "stop_loss": 990,
        "target_price": 1016,  # Gross R:R = 1.6x
        "estimated_fees_inr": 300,  # Eats reward below net 1.5x
        "estimated_slippage_inr": 100,
        "quote_fresh": True,
    })
    assert res["decision"] == "NO_TRADE"
    assert any("Net R:R" in r for r in res["blocking_reasons"])


def test_regime_sizing_and_correlation_cluster_cap():
    assert regime_adjusted_risk_pct(1.0, "CHOPPY") == 0.0
    assert regime_adjusted_risk_pct(1.0, "EVENT_BLACKOUT") == 0.0
    assert regime_adjusted_risk_pct(1.0, "RANGING") == 0.75
    assert regime_adjusted_risk_pct(1.0, "HIGH_VOLATILITY") == 0.5
    assert regime_adjusted_risk_pct(1.0, "TRENDING") == 1.25

    open_pos = [
        {"symbol": "BTCUSDT", "direction": "LONG", "risk_pct": 1.0},
        {"symbol": "ETHUSDT", "direction": "LONG", "risk_pct": 1.0},
    ]
    blocked = check_cluster_correlation_cap("SOLUSDT", "LONG", 0.75, open_pos, max_cluster_risk_pct=2.0)
    assert blocked["allowed"] is False
    assert blocked["cluster"] == "CRYPTO_MAJORS"

    hedge_ok = check_cluster_correlation_cap("SOLUSDT", "SHORT", 0.75, open_pos, max_cluster_risk_pct=2.0)
    assert hedge_ok["allowed"] is True


def test_signal_lifecycle_strategy_attribution_scorecard(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()
    track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "entry": 100,
        "sl": 95,
        "tp1": 110,
        "tp2": 116,
        "strategy_variant": "V2_FILTERED",
        "regime_at_entry": "TRENDING",
    })
    out = list_paper_alerts(10)
    assert "by_strategy" in out["stats"]
    assert out["alerts"][0]["strategy_variant"] == "V2_FILTERED"
    assert out["alerts"][0]["regime_at_entry"] == "TRENDING"
