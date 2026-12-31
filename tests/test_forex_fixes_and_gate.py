"""Offline regression tests for the 6 FOREX/reconciliation/entry_gate/cost fixes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agents.execution.paper_trading import PaperTradingEngine, _today_ist
from agents.execution.trade_costs import estimate_trade_costs
from agents.notifications import telegram_alerts as tg
from db.models import Base, TradeOutcome
from scripts.relabel_trade_outcomes_asset_class import relabel_trade_outcomes


@pytest.fixture()
def _isolated_alerts(monkeypatch):
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.read_lifecycle_risk_snapshot",
        lambda *a, **kw: {
            "open_alerts_count": 0,
            "open_alerts_detail": [],
            "consecutive_losses_today": 0,
            "daily_loss_inr_est": 0.0,
        },
    )


def test_estimate_trade_costs_deducts_spread_and_swap_on_forex_and_commodity():
    fx = estimate_trade_costs(
        entry_price=1.2988,
        exit_price=1.3026,
        quantity=206.272,
        symbol="GBP/USD",
        signal_type="FOREX_SWING_4H",
        include_global_ref=True,
        entry_time="2026-12-05T18:50:18+05:30",
        exit_time="2026-12-09T12:30:00+05:30",
    )
    assert fx["profile"] == "FOREX_ESTIMATED_REF"
    assert fx["nights_held"] == 4
    assert fx["spread_cost"] > 0
    assert fx["swap_cost"] > 0
    assert fx["total_cost"] > fx["buy_cost"] + fx["sell_cost"]

    comm = estimate_trade_costs(
        entry_price=3500.0,
        exit_price=3520.0,
        quantity=2.0,
        symbol="GOLD",
        signal_type="COMMODITY_SWING",
        include_global_ref=True,
        entry_time="2026-12-05T10:00:00+00:00",
        exit_time="2026-12-07T10:00:00+00:00",
    )
    assert comm["profile"] == "COMMODITY_ESTIMATED_REF"
    assert comm["nights_held"] == 2
    assert comm["spread_cost"] > 0
    assert comm["swap_cost"] > 0
    assert comm["total_cost"] > 0


def test_forex_close_logs_asset_class_forex_deducts_cost_and_attributes_exit_date(
    tmp_path, monkeypatch, _isolated_alerts
):
    from agents.execution.currency import FXRateService

    FXRateService.get_instance().set_test_rate("USD", "INR", "90.0")
    logged: list[dict] = []

    class _SpyLogger:
        def log_closed_trade(self, **kw):
            logged.append(kw)
            return 301

    monkeypatch.setattr("agents.execution.paper_trading._get_outcome_logger", lambda: _SpyLogger())
    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", lambda k, default=None: default)
    monkeypatch.setattr("agents.execution.paper_trading.set_runtime_state", lambda k, v: None)

    eng = PaperTradingEngine(initial_capital=100000.0, log_file=str(tmp_path / "pt.json"))
    eng.trades = []
    eng.open_trades = []
    eng.capital = 100000.0
    eng.initial_capital = 100000.0
    t = eng.execute(
        symbol="GBP/USD",
        direction="SHORT",
        entry=1.2988,
        sl=1.3026,
        tp=1.2900,
        signal_type="FOREX_SWING_4H",
        regime="BEARISH",
        timeframe="4h",
    )
    assert t is not None
    # Back-date entry & replay SL exit on 2026-12-09 (past date, NOT today)
    t.entry_time = "2026-12-05T18:50:18+05:30"
    cap_before = eng.capital
    bars = [
        {"timestamp": "2026-12-09T07:00:00+00:00", "open": 1.3000, "high": 1.3030, "low": 1.2990, "close": 1.3028}
    ]
    closed = eng.reconcile_open_trades({"GBP/USD": bars})
    assert len(closed) == 1
    ct = closed[0]

    # 1. Properly labeled FOREX (never mislabeled CRYPTO)
    assert logged and logged[0]["asset_class"] == "FOREX"
    # 2. Spread + swap + fees deducted on capital & net_pnl
    assert ct.estimated_costs > 0
    assert ct.cost_profile == "FOREX_ESTIMATED_REF"
    assert ct.net_pnl == round(ct.total_pnl - ct.estimated_costs, 2)
    assert eng.capital == pytest.approx(cap_before + ct.total_pnl - ct.estimated_costs, abs=0.02)
    # 3. Attributed to actual exit date (2026-12-09), NOT today's daily PnL or consecutive_losses
    today_key = _today_ist()
    assert "2026-12-09" in eng._daily_pnl
    assert eng._daily_pnl["2026-12-09"] < 0
    assert eng._daily_pnl.get(today_key, 0.0) == 0.0
    assert eng._consecutive_losses == 0

    FXRateService.get_instance().clear_test_rates()


def test_telegram_closed_alert_marks_delayed_replay():
    trade = {
        "id": 52,
        "symbol": "GBP/USD",
        "direction": "SHORT",
        "status": "CLOSED_SL",
        "entry_price": 1.2988,
        "exit_price": 1.3026,
        "stop_loss": 1.3026,
        "target": 1.2930,
        "quantity": 206.272,
        "total_pnl": -73.35,
        "estimated_costs": 12.50,
        "net_pnl": -85.85,
        "pnl_pct": -0.29,
        "exit_time": (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
        "delayed_replay": True,
    }
    html_delayed = tg.format_paper_trade_closed_html(trade)
    assert "Delayed replay" in html_delayed
    assert "Est. Fees" in html_delayed

    live_trade = dict(trade, delayed_replay=False)
    html_live = tg.format_paper_trade_closed_html(live_trade)
    assert "Delayed replay" not in html_live


def test_engine_execute_enforces_entry_gate_for_direct_and_daemon_callers(tmp_path, monkeypatch, _isolated_alerts):
    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", lambda k, default=None: default)
    monkeypatch.setattr("agents.execution.paper_trading.set_runtime_state", lambda k, v: None)
    eng = PaperTradingEngine(initial_capital=100000.0, log_file=str(tmp_path / "pt.json"))
    eng.trades = []
    eng.open_trades = []
    eng.capital = 100000.0
    eng.initial_capital = 100000.0

    # 15m disabled by entry_gate -> blocked inside engine.execute() even without router!
    blocked_15m = eng.execute(
        symbol="RELIANCE",
        direction="LONG",
        entry=1400.0,
        sl=1350.0,
        tp=1500.0,
        signal_type="MANUAL",
        timeframe="15m",
    )
    assert blocked_15m is None
    assert "TIMEFRAME_15M_DISABLED" in eng.last_rejection_reason

    # Exits/reconcile are NOT gated by entry_gate
    monkeypatch.setattr(
        "agents.execution.entry_gate.evaluate_entry_gate",
        lambda **kw: {"allowed": True, "code": "OK", "reason": "", "reasons": []},
    )
    opened = eng.execute(
        symbol="RELIANCE",
        direction="LONG",
        entry=1400.0,
        sl=1350.0,
        tp=1500.0,
        signal_type="MANUAL",
        timeframe="1h",
    )
    assert opened is not None
    # Now force entry_gate to block everything — closing the existing trade must still succeed!
    monkeypatch.setattr(
        "agents.execution.entry_gate.evaluate_entry_gate",
        lambda **kw: {"allowed": False, "code": "BLOCKED", "reason": "BLOCKED_ALL", "reasons": ["BLOCKED_ALL"]},
    )
    closed = eng.close_manual(opened.id, exit_price=1450.0)
    assert closed is not None and closed.status == "CLOSED_MANUAL"


def test_paper_trade_endpoint_requires_admin_auth(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.portfolio import router

    monkeypatch.setenv("ADMIN_API_KEY", "unit-test-secret-key")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    resp = client.post(
        "/api/paper/trade",
        json={"symbol": "RELIANCE", "direction": "LONG", "entry": 1400, "stop_loss": 1350, "target": 1500},
    )
    assert resp.status_code in (401, 403)


def test_relabel_script_fixes_forex_mislabel_logs_audit_and_deletes_nothing(tmp_path):
    db_file = tmp_path / "outcomes.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng)
    s = sf()
    s.add_all([
        TradeOutcome(trade_id="pt-52", symbol="GBP/USD", direction="SHORT", signal_type="FOREX_SWING_4H", regime="BEARISH", entry_price=1.2988, exit_price=1.3026, pnl_pct=-0.29, result="LOSS", closed_at="2026-12-09T07:00:00Z", asset_class="CRYPTO"),
        TradeOutcome(trade_id="pt-53", symbol="EUR/USD", direction="SHORT", signal_type="COMBINED", regime="BEARISH", entry_price=1.083, exit_price=1.0861, pnl_pct=-0.29, result="LOSS", closed_at="2026-12-07T08:00:00Z", asset_class="CRYPTO"),
        TradeOutcome(trade_id="pt-57", symbol="BTC/USDT", direction="LONG", signal_type="COMBINED", regime="BULLISH", entry_price=90000, exit_price=91000, pnl_pct=1.1, result="WIN", closed_at="2026-12-07T08:00:00Z", asset_class="CRYPTO"),
        TradeOutcome(trade_id="pt-99", symbol="GOLD", direction="LONG", signal_type="COMMODITY_SWING", regime="BULLISH", entry_price=3500, exit_price=3550, pnl_pct=1.4, result="WIN", closed_at="2026-12-07T08:00:00Z", asset_class="EQUITY"),
    ])
    s.commit()
    s.close()

    audit_file = tmp_path / "audit.jsonl"
    dry = relabel_trade_outcomes(apply=False, audit_path=audit_file, session_factory=sf)
    assert dry["mode"] == "DRY_RUN" and dry["changed"] == 3
    # Dry run must NOT modify DB
    s = sf()
    assert s.query(TradeOutcome).filter_by(trade_id="pt-52").one().asset_class == "CRYPTO"
    s.close()

    applied = relabel_trade_outcomes(apply=True, audit_path=audit_file, session_factory=sf)
    assert applied["mode"] == "APPLY" and applied["changed"] == 3
    s = sf()
    all_rows = {r.trade_id: r.asset_class for r in s.query(TradeOutcome).all()}
    s.close()
    assert len(all_rows) == 4  # nothing deleted!
    assert all_rows == {
        "pt-52": "FOREX",
        "pt-53": "FOREX",
        "pt-57": "CRYPTO",
        "pt-99": "COMMODITY",
    }
    assert len(audit_file.read_text(encoding="utf-8").strip().splitlines()) == 6  # 3 dry + 3 apply logged
    eng.dispose()
