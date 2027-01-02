"""Tests for Unified Global-First Paper Trading Desk & Alert->Journal Sync."""
from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agents.analytics.manual_journal import (
    import_closed_paper_alerts,
    list_journal_entries,
)
from agents.execution.currency import FXRateService
from agents.execution.signal_lifecycle import (
    _maybe_auto_import_alert_to_journal,
)
from db.models import Base
from server import app


def _make_temp_session_factory(tmp_path):
    db_file = tmp_path / "journal_desk_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)


def test_import_closed_paper_alerts_idempotent_fx_and_honesty(tmp_path, monkeypatch):
    import agents.analytics.manual_journal as mj

    monkeypatch.setattr(mj, "_sync_backup_snapshot", lambda _db: None)
    sf = _make_temp_session_factory(tmp_path)
    fx = FXRateService()
    fx.set_test_rate("USDT", "INR", Decimal("84.50"))
    fx.set_test_rate("USD", "INR", Decimal("84.00"))

    alerts = [
        {
            "id": "a1001",
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "entry": 50000.0,
            "points_booked": 1500.0,
            "quantity": 0.1,
            "status": "TP2_HIT",
            "strategy_variant": "HYBRID_TL",
            "sl_basis": "Swing Low - 0.3 ATR",
            "created_at": "2026-12-26T10:00:00+00:00",
            "updated_at": "2026-12-27T08:00:00+00:00",
        },
        {
            "id": "a1002",
            "symbol": "EUR/USD",
            "market": "FOREX",
            "direction": "SHORT",
            "entry": 1.0800,
            "points_booked": -0.0050,
            "status": "SL_HIT",
            "created_at": "2026-12-27T01:00:00+00:00",
            "updated_at": "2026-12-27T05:00:00+00:00",
        },
        # Must skip cancelled / pending
        {
            "id": "a1003",
            "symbol": "ETHUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "entry": 2000.0,
            "points_booked": 0.0,
            "status": "CANCELLED",
        },
        {
            "id": "a1004",
            "symbol": "SOLUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "entry": 100.0,
            "points_booked": None,
            "status": "ACTIVE",
        },
    ]

    first = import_closed_paper_alerts(alerts, fx_service=fx, session_factory=sf)
    second = import_closed_paper_alerts(alerts, fx_service=fx, session_factory=sf)
    assert first == 2
    assert second == 0  # strictly idempotent on alert:<id>

    res = list_journal_entries(session_factory=sf)
    entries = {e["external_ref"]: e for e in res["entries"]}
    assert set(entries.keys()) == {"alert:a1001", "alert:a1002"}

    btc = entries["alert:a1001"]
    assert btc["source"] == "ALERT_IMPORT"
    assert btc["pnl_inr"] == 12675.0  # 1500 * 0.1 * 84.50
    assert btc["fees_inr"] is None
    assert btc["slippage_inr"] is None
    assert "GROSS_ONLY" in btc["notes"]
    assert "USDT->INR@84.50" in btc["notes"]

    eur = entries["alert:a1002"]
    assert eur["pnl_inr"] == -0.42  # -0.005 * 1.0 * 84.00
    assert eur["direction"] == "SHORT"


def test_auto_import_hook_marks_status_and_fails_safe(tmp_path, monkeypatch):
    import agents.analytics.manual_journal as mj

    monkeypatch.setattr(mj, "_sync_backup_snapshot", lambda _db: None)
    sf = _make_temp_session_factory(tmp_path)
    fx = FXRateService()
    fx.set_test_rate("USDT", "INR", Decimal("85.00"))

    alert = {
        "id": "hook01",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "entry": 50000.0,
        "points_booked": 500.0,
        "status": "MANUAL_EXIT",
        "created_at": "2026-12-27T01:00:00+00:00",
        "updated_at": "2026-12-27T02:00:00+00:00",
    }
    _maybe_auto_import_alert_to_journal(alert, force_journal=True, session_factory=sf, fx_service=fx)
    assert alert["journal_status"] == "IMPORTED"

    # Error isolation: bad session_factory must never raise
    bad_alert = dict(alert, id="hook02", journal_status=None)

    def _boom():
        raise RuntimeError("DB offline")

    _maybe_auto_import_alert_to_journal(bad_alert, force_journal=True, session_factory=_boom, fx_service=fx)
    assert bad_alert["journal_status"] == "ERROR"


def test_paper_desk_endpoint_fx_multicurrency_and_auth_preserved(monkeypatch):
    import api.routers.portfolio as port_mod

    fx_svc = FXRateService.get_instance()
    fx_svc.set_test_rate("USD", "INR", Decimal("84.00"))
    try:
        async def _fake_portfolio(account_id="default"):
            return {
                "open_positions": [
                    {
                        "id": 7,
                        "symbol": "BTC/USDT",
                        "direction": "LONG",
                        "entry_price": 50000.0,
                        "current_price": 51000.0,
                        "stop_loss": 49000.0,
                        "target": 53000.0,
                        "quantity": 0.01,
                        "unrealized_pnl": 840.0,
                        "r_multiple": 1.0,
                        "heat_contribution_pct": 12.5,
                        "sl_distance_pct": 2.0,
                        "time_in_trade_human": "2h",
                    }
                ],
                "total_open": 1,
                "total_unrealized_pnl": 840.0,
                "total_portfolio_value": 100840.0,
                "total_open_risk": 840.0,
                "valuation_status": "COMPLETE",
                "unpriced_quotes_count": 0,
                "risk_metrics": {"sharpe_ratio": 1.2, "sortino_ratio": 1.5, "profit_factor": 1.8},
                "drawdown": {"current_drawdown_pct": 0.0, "max_drawdown_pct": 1.2, "duration_label": "0d"},
                "concentration_warnings": [],
                "pnl_attribution": {"today_realized_pnl": 500.0, "by_signal_type": [], "by_regime": []},
            }

        async def _fake_trades(limit=50, include_legacy=True, account_id="default"):
            return [{"id": 1, "symbol": "EUR/USD", "direction": "SHORT", "pnl_inr": 420.0, "exit_time": "2026-12-27T04:00:00+00:00"}]

        from types import SimpleNamespace

        fake_engine = SimpleNamespace(
            initial_capital=100000.0,
            capital=100000.0,
            capital_events=[],
            _daily_pnl={},
            get_stats=lambda: {"initial_capital": 100000.0, "capital": 100000.0, "total_pnl": 0.0},
            get_risk_state=lambda: {"max_open_positions": 5, "max_consecutive_losses": 3},
            get_history=lambda limit=1000: [],
            get_equity_curve=lambda: [{"timestamp": "2026-12-27T00:00:00+05:30", "equity": 100000.0}],
        )

        async def _fake_engine(account_id="default"):
            return fake_engine

        monkeypatch.setattr(port_mod, "get_portfolio", _fake_portfolio)
        monkeypatch.setattr(port_mod, "get_trades", _fake_trades)
        monkeypatch.setattr(port_mod, "_get_account_engine", _fake_engine)

        client = TestClient(app)
        r = client.get("/api/paper/desk?limit=20")
        assert r.status_code == 200
        assert "no-store" in r.headers.get("cache-control", "").lower()
        body = r.json()
        assert body["paper_only"] is True
        assert body["fx"]["usd_inr_rate"] == 84.0
        assert body["fx"]["is_stale"] is False
        assert body["equity"]["total_equity_inr"] == 100840.0
        assert body["equity"]["equity_usd"] == 1200.48  # 100840 / 84.00
        assert body["equity"]["unrealized_usd"] == 10.0  # 840 / 84.00
        assert body["risk_state"]["max_positions"] == 5
        assert body["risk_state"]["max_consecutive_losses"] == 3
        assert body["pnl_attribution"]["today_realized_pnl"] == 500.0

        ot = body["open_trades"][0]
        assert ot["market_bucket"] == "CRYPTO"
        assert ot["quote_currency"] == "USDT"
        assert ot["live_stream_symbol"] == "btcusdt"
        assert ot["native_unrealized_pnl"] == 10.0
        assert ot["unrealized_pnl_inr"] == 840.0
        assert ot["unrealized_pnl_usd"] == 10.0

        assert body["closed_history"][0]["market_bucket"] == "FOREX"
        assert body["closed_history"][0]["record_kind"] == "TRADE"

        # Auth hardening MUST stay intact on mutations when ADMIN_API_KEY is configured
        from config import settings as cfg

        monkeypatch.setattr(cfg, "ADMIN_API_KEY", "test-admin-secret")
        monkeypatch.setenv("ADMIN_API_KEY", "test-admin-secret")
        r_unauth_trade = client.post("/api/paper/trade", json={"symbol": "BTCUSDT", "entry": 100, "stop_loss": 90, "target": 120})
        assert r_unauth_trade.status_code in (401, 403)
        r_unauth_imp = client.post("/api/journal/import-paper")
        assert r_unauth_imp.status_code in (401, 403)
    finally:
        fx_svc.clear_test_rates()


def test_index_html_preserves_legacy_portfolio_hooks_and_loads_paper_desk():
    from pathlib import Path

    html = Path("dashboard/index.html").read_text(encoding="utf-8")
    for hook in [
        'id="portfolioTab"',
        'id="positionsTable"',
        'id="positionsBody"',
        'id="historyTable"',
        'id="historyBody"',
        'id="historyTradeCount"',
        'id="portOpenCount"',
        'id="portUnrealized"',
        'id="portSharpeVal"',
        'id="portSortinoVal"',
        'id="portProfitFactorVal"',
        'id="portCurrentDrawdownVal"',
        'id="portMaxDrawdownVal"',
        'id="portDrawdownDurationVal"',
        'id="portDrawdownBar"',
        'id="portConcentrationWarn"',
        'id="portAttribTotal"',
        'id="portAttribSignalBars"',
        'id="portAttribRegimeBars"',
        'paper_desk.js?v=10',
        'data-pd-mkt="ALERTS"',
        'Return (Net)',
        'id="pdOrderTicket"',
        'id="pdAlertsBody"',
        'id="pdLearningGrid"',
    ]:
        assert hook in html, f"Missing DOM hook: {hook}"
    assert "Paper Alerts work without a key" not in html


def test_fx_rate_service_yahoo_chart_v8_primary(monkeypatch):
    import httpx
    import db.runtime_state as rs

    monkeypatch.setattr(rs, "get_runtime_state", lambda *_a, **_kw: {})

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 84.725},
                            "indicators": {"quote": [{"close": [84.71, 84.725]}]},
                        }
                    ]
                }
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: _FakeResp())
    svc_fx = FXRateService()
    rec = svc_fx.get_fx_rate("USD", "INR")
    assert rec.rate == Decimal("84.725")
    assert rec.source == "YAHOO_CHART_V8_DELAYED"
    assert rec.is_stale is False


def test_paper_desk_fx_risk_sector_and_stale_rebase_drawdown(monkeypatch):
    """Non-INR open risk converts to INR, DOGEUSDT maps to Crypto, and orphaned pre-rebase peak does not fake 50% DD."""
    from agents.execution.currency import FXRateService
    from api.routers import portfolio as pf

    fx_svc = FXRateService.get_instance()
    fx_svc.set_test_rate("USDT", "INR", Decimal("85.00"))
    fx_svc.set_test_rate("USD", "INR", Decimal("85.00"))

    class _FakeEngine:
        initial_capital = 500000.0
        capital = 500000.0
        _consecutive_losses = 0
        _circuit_breaker_active = False
        _circuit_breaker_reason = ""

        def get_open_trades(self):
            return [
                {
                    "id": 1,
                    "symbol": "DOGEUSDT",
                    "direction": "SHORT",
                    "quantity": 20645.630146,
                    "initial_quantity": 20645.630146,
                    "entry_price": 0.07123,
                    "stop_loss": 0.07431,
                    "target": 0.065,
                    "quote_currency": "USDT",
                    "entry_time": "2026-12-07T18:55:40+05:30",
                }
            ]

        def get_history(self, limit=2000):
            return []

        def get_stats(self):
            return {"initial_capital": 500000.0, "capital": 500000.0, "total_pnl": 0.0}

        def get_risk_state(self):
            return {"consecutive_losses": 0, "circuit_breaker_active": False, "circuit_breaker_reason": ""}

        def get_equity_curve(self):
            return [{"timestamp": "2026-12-07T18:55:40+05:30", "equity": 1000000.0}]

        def get_portfolio_heat_pct(self):
            return 0.0108

    async def _fake_eng(_account_id="default"):
        return _FakeEngine()

    async def _fake_val(engine, svc, refresh_stale=True):
        return {
            "open_trades": [dict(t, current_price=0.07123, unrealized_pnl=0.0, priced=False, pnl_status="UNPRICED") for t in engine.get_open_trades()],
            "summary": {"total_equity": 500000.0, "unrealized_pnl": 0.0, "valuation_status": "PARTIAL", "unpriced_quotes_count": 1},
        }

    monkeypatch.setattr(pf, "_get_account_engine", _fake_eng)
    monkeypatch.setattr("api.valuation.resolve_open_trades_valuation", _fake_val)

    try:
        client = TestClient(app)
        resp = client.get("/api/paper/desk?limit=10")
        assert resp.status_code == 200
        d = resp.json()
        assert d["drawdown"]["current_drawdown_pct"] == 0.0
        assert d["drawdown"]["max_drawdown_pct"] == 0.0
        assert d["equity"]["open_risk_usd"] == pytest.approx(63.59, abs=0.05)
        assert d["equity"]["open_risk_inr"] == pytest.approx(5405.03, abs=2.0)
        assert d["open_trades"][0]["sector"] == "Crypto"
        assert d["open_trades"][0]["current_price"] == pytest.approx(0.07123, abs=1e-5)
    finally:
        fx_svc.clear_test_rates()


def test_paper_desk_market_focus_alerts_200_liquidated_and_net_return_pct(monkeypatch):
    from api.routers import portfolio as pf

    seen_limits = []

    def _fake_list_alerts(limit=50):
        seen_limits.append(limit)
        return {
            "alerts": [
                {"id": "liq1", "symbol": "SOLUSDT", "market": "CRYPTO", "status": "LIQUIDATED", "strategy_variant": "SESSION_RADAR"},
                {"id": "act1", "symbol": "BTCUSDT", "market": "CRYPTO", "status": "ACTIVE", "strategy_variant": "SESSION_RADAR"},
            ],
            "stats": {},
        }

    class _FakeEng:
        initial_capital = 100000.0
        capital = 99996.17

        def get_open_trades(self):
            return []

        def get_history(self, limit=1000):
            return [
                {
                    "id": 1,
                    "symbol": "HINDALCO",
                    "direction": "LONG",
                    "quantity": 2,
                    "entry_price": 908.60,
                    "exit_price": 909.35,
                    "total_pnl": 1.50,
                    "estimated_costs": 5.33,
                    "net_pnl": -3.83,
                    "pnl_pct": 0.08,
                    "cost_profile": "NSE_INTRADAY",
                    "exit_time": "2026-12-31T15:32:00+05:30",
                    "status": "CLOSED_EOD_SQUAREOFF",
                }
            ]

        def get_stats(self):
            return {"total_trades": 1, "capital": 99996.17, "initial_capital": 100000.0}

        def get_risk_state(self):
            return {}

        def get_equity_curve(self):
            return [{"timestamp": "2026-12-31T15:32:00+05:30", "equity": 99996.17}]

        def get_portfolio_heat_pct(self):
            return 0.0

    async def _fake_eng(_account_id="default"):
        return _FakeEng()

    async def _fake_val(engine, svc, refresh_stale=True):
        return {"open_trades": [], "summary": {"total_equity": 99996.17, "unrealized_pnl": 0.0, "valuation_status": "LIVE"}}

    monkeypatch.setattr(pf, "_get_account_engine", _fake_eng)
    monkeypatch.setattr("api.valuation.resolve_open_trades_valuation", _fake_val)
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", _fake_list_alerts)
    monkeypatch.setattr(
        "agents.execution.market_control.get_market_focus_state",
        lambda: {"active_focus": "crypto", "nse_enabled": False, "crypto_enabled": True, "forex_enabled": True, "commodity_enabled": True},
    )

    client = TestClient(app)
    res = client.get("/api/paper/desk?limit=10")
    assert res.status_code == 200
    d = res.json()
    assert seen_limits[0] == 200
    assert d["market_focus"]["nse_enabled"] is False
    closed_ids = [a["id"] for a in d["paper_alerts"]["closed"]]
    assert "liq1" in closed_ids
    row = d["closed_history"][0]
    assert row["gross_pnl_pct"] == 0.08
    assert row["net_pnl_pct"] < 0  # -3.83 / (908.60 * 2) * 100 = -0.2108%
    assert row["return_basis"] == "NET"

