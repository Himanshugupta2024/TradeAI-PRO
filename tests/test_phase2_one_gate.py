"""Phase 2 regression tests: One Gate (MANUAL backtest veto, cluster cap, combined rejection reasons)."""
from __future__ import annotations

from pathlib import Path

import pytest

from agents.execution import entry_gate as eg
from agents.execution import signal_lifecycle as sl_mod
from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan
from agents.execution.paper_trading import PaperTradingEngine

ROOT = Path(__file__).resolve().parents[1]


def _clean_risk_state():
    return {
        "open_positions_count": 0,
        "open_positions_detail": [],
        "max_open_positions": 5,
        "consecutive_losses": 0,
        "max_consecutive_losses": 3,
        "daily_loss_pct": 0.0,
        "daily_loss_limit_pct": 3.0,
        "circuit_breaker_active": False,
        "circuit_breaker_reason": "",
    }


def test_manual_calculator_btc_1h_1_8pct_stop_obeys_backtest_veto(monkeypatch):
    """Item 7: A custom BTCUSDT 1h LONG with 1.8% stop (cost_R=0.189R <= 0.20R) MUST be vetoed."""
    monkeypatch.setattr(eg, "read_live_combined_risk_state", _clean_risk_state)
    res = eg.evaluate_entry_gate(
        symbol="BTCUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="1h",
        entry=50000.0,
        sl=49100.0,  # 1.8% stop -> 34 bps / 180 bps = 0.189R <= 0.20R
        tp1=51800.0,
        strategy="MANUAL",
        risk_pct=0.5,
        rr_at_fill=1.9,
        cost_assessment={"cost_status": "OK", "full_cost_r": 0.189, "cost_warnings": []},
        record_shadow=False,
    )
    assert res["allowed"] is False
    assert res["verdict"] == "NO_TRADE"
    assert res["code"] == "NEGATIVE_BACKTEST_EDGE"
    assert res["backtest_edge"] is not None
    assert res["backtest_edge"]["veto_no_trade"] is True


def test_track_paper_signal_blocks_manual_btc_1h_backtest_veto(monkeypatch):
    """Item 7: track_paper_signal() must also block MANUAL BTCUSDT 1h with 1.8% stop."""
    store: dict = {}
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda k: store.get(k))
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(eg, "read_live_combined_risk_state", _clean_risk_state)

    with pytest.raises(ValueError, match="NEGATIVE_BACKTEST_EDGE"):
        sl_mod.track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "1h",
            "entry": 50000.0,
            "sl": 49100.0,
            "tp1": 51800.0,
            "tp2": 52700.0,
            "strategy_variant": "MANUAL",
            "record_shadow": False,
        })


def test_engine_execute_preserves_all_rejection_reasons(tmp_path, monkeypatch):
    """Item 9: engine.execute() must keep ALL rejection reasons, not only reasons[0]."""
    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", lambda k, default=None: default)
    monkeypatch.setattr("agents.execution.paper_trading.set_runtime_state", lambda k, v: None)
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.read_lifecycle_risk_snapshot",
        lambda *a, **kw: {
            "open_alerts_count": 0,
            "open_alerts_detail": [],
            "consecutive_losses_today": 0,
            "daily_loss_inr_est": 0.0,
        },
    )
    eng = PaperTradingEngine(initial_capital=100000.0, log_file=str(tmp_path / "pt.json"))
    eng.trades = []
    eng.open_trades = []
    eng.capital = 100000.0
    eng.initial_capital = 100000.0

    # 15m Crypto triggers BOTH TIMEFRAME_15M_DISABLED and NEGATIVE_BACKTEST_EDGE
    res = eng.execute(
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        sl=48000.0,
        tp=54000.0,
        signal_type="MANUAL",
        timeframe="15m",
    )
    assert res is None
    assert "TIMEFRAME_15M_DISABLED" in eng.last_rejection_reason
    assert "NEGATIVE_BACKTEST_EDGE" in eng.last_rejection_reason


def test_portfolio_paper_trade_returns_all_rejection_reasons_in_error(monkeypatch):
    """Item 9: POST /api/paper/trade error string must include ALL rejection reasons."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import portfolio as pf_mod

    monkeypatch.setenv("ADMIN_API_KEY", "unit-test-secret-key")
    monkeypatch.setattr(
        eg,
        "evaluate_entry_gate",
        lambda **kw: {
            "allowed": False,
            "verdict": "NO_TRADE",
            "code": "TIMEFRAME_15M_DISABLED",
            "reason": "TIMEFRAME_15M_DISABLED: 15m off",
            "reasons": [
                "TIMEFRAME_15M_DISABLED: 15m off",
                "NEGATIVE_BACKTEST_EDGE: CRYPTO:15m vetoed",
            ],
            "crypto_cluster_risk_pct": None,
        },
    )
    app = FastAPI()
    app.include_router(pf_mod.router)
    client = TestClient(app)
    resp = client.post(
        "/api/paper/trade",
        headers={"X-Admin-Key": "unit-test-secret-key"},
        json={
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "15m",
            "entry": 50000.0,
            "stop_loss": 48000.0,
            "target": 54000.0,
        },
    )
    assert resp.status_code == 400
    body = resp.json()
    assert "TIMEFRAME_15M_DISABLED" in body["error"]
    assert "NEGATIVE_BACKTEST_EDGE" in body["error"]
    assert len(body["reasons"]) == 2


def test_dynamic_sl_tp_shows_all_blockers_in_explanation_and_invalidation():
    """Item 9: dynamic_sl_tp must surface ALL blockers together, not just blockers[0]."""
    plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="BTCUSDT",
        direction="LONG",
        entry=50000.0,
        atr_override=200.0,  # tight stop -> triggers COST_R_EXCEEDS_MAX too
        timeframe="15m",     # triggers TIMEFRAME_15M_DISABLED + NEGATIVE_BACKTEST_EDGE
    )
    assert plan["verdict"] == "NO_TRADE"
    assert len(plan["blockers"]) >= 2
    for b in plan["blockers"]:
        assert b in plan["invalidation_reason"]
        assert b in plan["explanation"]


def test_paper_desk_and_app_js_join_all_reasons():
    pd_src = (ROOT / "dashboard" / "paper_desk.js").read_text(encoding="utf-8")
    assert "data.reasons.join" in pd_src
    app_src = (ROOT / "dashboard" / "app.js").read_text(encoding="utf-8")
    assert "data.reasons.join" in app_src


def test_normalize_market_maps_orderblock_and_index_movers_to_nse_equity():
    from agents.execution.dynamic_sl_tp import normalize_market

    assert normalize_market("ORDERBLOCK") == "NSE_EQUITY"
    assert normalize_market("INDEX_MOVERS") == "NSE_EQUITY"
    assert normalize_market("CRYPTO") == "CRYPTO"
