"""Unit tests for Phase 3 Unified 7-Step Pre-Trade Gatekeeper (paper-only)."""
from __future__ import annotations

from agents.execution.pretrade_checklist import evaluate_pretrade_checklist


def _base_valid_payload(**overrides):
    data = {
        "symbol": "RELIANCE",
        "market": "FUTURES",
        "direction": "LONG",
        "strategy_mode": "INTRADAY",
        "regime": "BULLISH",
        "htf_trend": "BULLISH",
        "has_ob_zone": True,
        "has_fvg": True,
        "has_liquidity_sweep": False,
        "ltf_structure_event": "BOS",
        "volume_confirmed": True,
        "entry_price": 1300.0,
        "stop_loss": 1290.0,
        "target_price": 1320.0,
        "capital_inr": 100000.0,
        "max_risk_pct": 1.0,
        "estimated_fees_inr": 45.0,
        "estimated_slippage_inr": 15.0,
        "open_positions_count": 1,
        "consecutive_losses_today": 0,
        "quote_fresh": True,
        "event_risk": "NORMAL",
        "oi_mode": "LIVE_OI",
        "setup_tag": "OB_RETEST",
        "habit_tag": "DISCIPLINED",
    }
    data.update(overrides)
    return data


def test_approved_paper_happy_path_and_decimal_sizing():
    res = evaluate_pretrade_checklist(_base_valid_payload())
    assert res["decision"] == "APPROVED_PAPER"
    assert res["paper_only"] is True
    assert res["fail_count"] == 0
    assert res["pass_count"] == 7
    assert res["risk_summary"]["risk_reward"] == 2.0
    assert res["risk_summary"]["max_risk_inr"] == 1000.0
    assert res["risk_summary"]["suggested_qty"] == 100
    assert res["risk_summary"]["estimated_total_cost_inr"] == 60.0


def test_rr_guardrails_and_geometry_block_trade():
    low_rr = evaluate_pretrade_checklist(_base_valid_payload(target_price=1312.0))
    assert low_rr["decision"] == "NO_TRADE"
    assert any("1.5" in r for r in low_rr["blocking_reasons"])

    comb_rr = evaluate_pretrade_checklist(_base_valid_payload(strategy_mode="COMBINED", target_price=1318.0))
    assert comb_rr["decision"] == "NO_TRADE"
    assert any("2.0" in r for r in comb_rr["blocking_reasons"])

    bad_geom = evaluate_pretrade_checklist(_base_valid_payload(stop_loss=1310.0))
    assert bad_geom["decision"] == "NO_TRADE"


def test_account_caps_and_stale_quote_block_trade():
    max_pos = evaluate_pretrade_checklist(_base_valid_payload(open_positions_count=5))
    assert max_pos["decision"] == "NO_TRADE"
    assert any("open positions" in r.lower() for r in max_pos["blocking_reasons"])

    halt = evaluate_pretrade_checklist(_base_valid_payload(consecutive_losses_today=3))
    assert halt["decision"] == "NO_TRADE"
    assert any("halt" in r.lower() for r in halt["blocking_reasons"])

    stale = evaluate_pretrade_checklist(_base_valid_payload(quote_fresh=False))
    assert stale["decision"] == "NO_TRADE"
    assert any("stale" in r.lower() for r in stale["blocking_reasons"])


def test_market_specific_gates_crypto_forex_futures_honesty():
    # Crypto crowded funding vetoes LONG
    c_veto = evaluate_pretrade_checklist(
        _base_valid_payload(market="CRYPTO", symbol="BTCUSDT", funding_signal="LONG_CROWDED_VETO")
    )
    assert c_veto["decision"] == "NO_TRADE"
    assert any("funding" in r.lower() for r in c_veto["blocking_reasons"])

    # Forex live event blackout vetoes entry
    fx_skip = evaluate_pretrade_checklist(
        _base_valid_payload(market="FOREX", symbol="USD/INR", event_risk="EVENT_RISK_SKIP")
    )
    assert fx_skip["decision"] == "NO_TRADE"
    assert any("EVENT_RISK_SKIP" in r for r in fx_skip["blocking_reasons"])

    # Forex unavailable RSS warns honestly (never fake PASS on step 6)
    fx_unavail = evaluate_pretrade_checklist(
        _base_valid_payload(market="FOREX", symbol="USD/INR", event_risk="UNAVAILABLE")
    )
    assert fx_unavail["decision"] == "APPROVED_PAPER"
    step6_fx = next(s for s in fx_unavail["steps"] if s["step"] == 6)
    assert step6_fx["status"] == "WARN"

    # Futures PRICE_VOLUME_ONLY warns honestly (never fake PASS for OI)
    fut_pv = evaluate_pretrade_checklist(_base_valid_payload(oi_mode="PRICE_VOLUME_ONLY"))
    step6_fut = next(s for s in fut_pv["steps"] if s["step"] == 6)
    assert step6_fut["status"] == "WARN"
    assert "PRICE_VOLUME_ONLY" in step6_fut["detail"]

    # High-risk corporate event blocks Futures entry
    fut_ev = evaluate_pretrade_checklist(_base_valid_payload(event_risk="HIGH_RISK"))
    assert fut_ev["decision"] == "NO_TRADE"


def test_checklist_hydration_uses_real_paper_engine_api_and_fails_closed():
    from unittest.mock import patch
    from api.routers.checklist import _hydrate_engine_risk_state
    from agents.ai_engine.fno_features import (
        FNO_FEATURE_NAMES,
        extract_fno_feature_provenance,
        extract_scale_free_fno_features,
    )

    class _FakeEngine:
        def get_open_trades(self):
            return [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}, {"id": 5}]

        def get_risk_state(self):
            return {
                "consecutive_losses": 3,
                "circuit_breaker_active": True,
                "circuit_breaker_reason": "drawdown 10.5% >= 10.0%",
            }

    payload = _base_valid_payload(
        open_positions_count=None,
        consecutive_losses_today=None,
        circuit_breaker_active=None,
    )
    with patch("api.routers.checklist.svc._get_engine", return_value=_FakeEngine()):
        _hydrate_engine_risk_state(payload)
    assert payload["open_positions_count"] == 5
    assert payload["consecutive_losses_today"] == 3
    assert payload["circuit_breaker_active"] is True
    verdict = evaluate_pretrade_checklist(payload)
    assert verdict["decision"] == "NO_TRADE"
    assert any("circuit breaker" in r.lower() for r in verdict["blocking_reasons"])

    # Fail-closed when engine throws
    bad_payload = _base_valid_payload(
        open_positions_count=None,
        consecutive_losses_today=None,
        circuit_breaker_active=None,
    )
    with patch("api.routers.checklist.svc._get_engine", side_effect=RuntimeError("db down")):
        _hydrate_engine_risk_state(bad_payload)
    assert evaluate_pretrade_checklist(bad_payload)["decision"] == "NO_TRADE"

    # F&O honesty check: unbiased 0.0 in ML vector + explicit unavailable in provenance
    feats = extract_scale_free_fno_features("NEWSTOCK", spot=1000.0, atr=15.0)
    assert set(feats.keys()) == set(FNO_FEATURE_NAMES)
    assert feats["fno_basis_pct"] == 0.0
    assert feats["fno_rollover_pct"] == 0.0
    prov = extract_fno_feature_provenance(spot=1000.0)
    assert prov["basis_pct"] is None and prov["basis_source"] == "unavailable"
    assert prov["rollover_pct"] is None and prov["rollover_source"] == "unavailable"
    assert prov["oi_mode"] == "PRICE_VOLUME_ONLY"


def test_crypto_fractional_sizing_in_step_5():
    # BTC in INR: entry 4200000, SL 4192000 (risk 8000/BTC), capital 500000 -> 1% cap = 5000 INR -> 0.625 BTC
    res = evaluate_pretrade_checklist(_base_valid_payload(
        symbol="BTCUSDT",
        market="CRYPTO",
        entry_price=4200000.0,
        stop_loss=4192000.0,
        target_price=4216000.0,
        capital_inr=500000.0,
        max_risk_pct=1.0,
        funding_signal="NEUTRAL",
    ))
    assert res["decision"] == "APPROVED_PAPER"
    assert res["risk_summary"]["suggested_qty"] == 0.625
    step5 = next(s for s in res["steps"] if s["step"] == 5)
    assert step5["status"] == "PASS"


