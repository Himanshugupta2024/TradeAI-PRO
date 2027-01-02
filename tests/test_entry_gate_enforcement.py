"""Regression tests for hard BTC/ETH/SOL cluster risk cap, unified entry_gate wiring, and 429 equity honesty."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from agents.execution.entry_gate import evaluate_entry_gate
from api.security import require_admin
from server import app


def test_crypto_cluster_same_direction_risk_hard_block(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    existing_long = [
        {"symbol": "BTCUSDT", "direction": "LONG", "market": "CRYPTO", "risk_pct": 0.45},
        {"symbol": "ETHUSDT", "direction": "LONG", "market": "CRYPTO", "risk_pct": 0.40},
    ]
    # Adding SOLUSDT LONG at 0.30% -> 1.15% > 1.00% -> HARD NO_TRADE BLOCK
    blocked = evaluate_entry_gate(
        symbol="SOLUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="1h",
        entry=150.0,
        sl=145.0,
        tp1=160.0,
        strategy="MANUAL",
        risk_pct=0.30,
        rr_at_fill=2.0,
        open_positions_count=2,
        open_positions_detail=existing_long,
        max_open_positions=5,
        consecutive_losses=0,
        max_consecutive_losses=3,
        daily_loss_pct=0.0,
        daily_loss_limit_pct=2.0,
        circuit_breaker_active=False,
        read_live_risk_state=False,
        record_shadow=False,
    )
    assert blocked["allowed"] is False
    assert blocked["verdict"] == "NO_TRADE"
    assert blocked["code"] == "CRYPTO_CLUSTER_RISK_CAP"
    assert blocked["crypto_cluster_risk_pct"] == 1.15

    # Opposite direction (SHORT) does NOT sum into LONG cluster
    opp = evaluate_entry_gate(
        symbol="SOLUSDT",
        market="CRYPTO",
        direction="SHORT",
        timeframe="1h",
        entry=150.0,
        sl=155.0,
        tp1=140.0,
        strategy="MANUAL",
        risk_pct=0.30,
        rr_at_fill=2.0,
        open_positions_count=2,
        open_positions_detail=existing_long,
        max_open_positions=5,
        consecutive_losses=0,
        max_consecutive_losses=3,
        daily_loss_pct=0.0,
        daily_loss_limit_pct=2.0,
        circuit_breaker_active=False,
        read_live_risk_state=False,
        record_shadow=False,
    )
    assert opp["allowed"] is True
    assert opp["crypto_cluster_risk_pct"] == 0.30

    # Non-cluster symbol (ADAUSDT) is unaffected
    alt = evaluate_entry_gate(
        symbol="ADAUSDT",
        market="CRYPTO",
        direction="LONG",
        timeframe="1h",
        entry=0.50,
        sl=0.48,
        tp1=0.55,
        strategy="MANUAL",
        risk_pct=0.30,
        rr_at_fill=2.5,
        open_positions_count=2,
        open_positions_detail=existing_long,
        max_open_positions=5,
        consecutive_losses=0,
        max_consecutive_losses=3,
        daily_loss_pct=0.0,
        daily_loss_limit_pct=2.0,
        circuit_breaker_active=False,
        read_live_risk_state=False,
        record_shadow=False,
    )
    assert alt["allowed"] is True
    assert alt["crypto_cluster_risk_pct"] is None


def test_paper_trade_endpoint_enforces_entry_gate(monkeypatch):
    fake_engine = MagicMock()
    fake_engine.capital = 100000.0
    fake_engine.initial_capital = 100000.0
    fake_engine.open_trades = []
    fake_engine._daily_pnl = {}
    fake_engine.get_risk_state.return_value = {
        "max_open_positions": 5,
        "consecutive_losses": 0,
        "max_consecutive_losses": 3,
        "daily_loss_limit_pct": 2.0,
        "circuit_breaker_active": False,
    }
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.read_lifecycle_risk_snapshot",
        lambda: {"open_alerts_count": 0, "open_alerts_detail": [], "consecutive_losses_today": 0, "daily_loss_inr_est": 0.0},
    )

    async def _fake_get_acct(account_id, force_sync=True):
        return fake_engine

    monkeypatch.setattr("api.routers.portfolio._get_account_engine", _fake_get_acct)
    app.dependency_overrides[require_admin] = lambda: "admin"
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/paper/trade",
            json={
                "symbol": "BTCUSDT",
                "direction": "LONG",
                "timeframe": "15m",
                "entry": 50000.0,
                "stop_loss": 48500.0,
                "target": 53000.0,
                "strategy": "TRENDLINE_BREAKOUT",
            },
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["verdict"] == "NO_TRADE"
        assert body["code"] == "TIMEFRAME_15M_DISABLED"
        assert fake_engine.execute.call_count == 0
    finally:
        app.dependency_overrides.pop(require_admin, None)


def test_autonomous_daemon_and_no_fake_100k_equity_flash():
    # Confirm daemon source invokes evaluate_entry_gate before engine.execute
    daemon_src = Path("agents/execution/autonomous_daemon.py").read_text(encoding="utf-8")
    assert daemon_src.index("evaluate_entry_gate(") < daemon_src.index("trade = engine.execute(")

    # Confirm index.html shows honest Loading placeholder instead of hardcoded ₹1,00,000
    html = Path("dashboard/index.html").read_text(encoding="utf-8")
    assert 'id="statCapital">Loading…' in html
    assert 'id="pkCapitalVal">Loading…' in html
    assert "app.js?v=mw_64" in html

    # Confirm app.js never overwrites authoritative equity with /api/paper/open on 429
    js = Path("dashboard/app.js").read_text(encoding="utf-8")
    assert "hasFreshStats ?" in js
    assert "Never substitute initial_capital as live equity" in js
