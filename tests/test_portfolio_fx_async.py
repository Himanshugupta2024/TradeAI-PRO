"""Async & deduplication regression tests for FX lookups in api/routers/portfolio.py."""
from __future__ import annotations

import asyncio
import math
import time
from decimal import Decimal

import pytest
from fastapi import Response

import api.routers.portfolio as pf
from agents.execution.currency import FXRateRecord, FXRateService


class _FakeEngine:
    initial_capital = 500000.0
    capital = 500000.0
    _consecutive_losses = 0
    _circuit_breaker_active = False
    _circuit_breaker_reason = ""

    def __init__(self, open_trades: list[dict]):
        self._open_trades = open_trades

    def get_open_trades(self):
        return list(self._open_trades)

    def get_history(self, limit=2000):
        return []

    def get_stats(self):
        return {"total_trades": 0, "initial_capital": 500000.0, "capital": 500000.0, "total_pnl": 0.0}

    def get_risk_state(self):
        return {"consecutive_losses": 0, "circuit_breaker_active": False, "circuit_breaker_reason": ""}

    def get_equity_curve(self):
        return []

    def get_portfolio_heat_pct(self):
        return 0.02


def _install_fake_deps(monkeypatch, trades: list[dict]):
    engine = _FakeEngine(trades)

    async def _fake_eng(_account_id="default"):
        return engine

    async def _fake_val(eng, _svc, refresh_stale=True):
        return {
            "open_trades": [
                dict(t, current_price=t["entry_price"], unrealized_pnl=0.0, priced=True, pnl_status="LIVE")
                for t in eng.get_open_trades()
            ],
            "summary": {
                "total_equity": 500000.0,
                "unrealized_pnl": 0.0,
                "valuation_status": "COMPLETE",
                "unpriced_quotes_count": 0,
            },
        }

    monkeypatch.setattr(pf, "_get_account_engine", _fake_eng)
    monkeypatch.setattr("api.valuation.resolve_open_trades_valuation", _fake_val)


@pytest.mark.asyncio
async def test_get_portfolio_event_loop_stays_responsive_during_slow_fx_lookup(monkeypatch):
    """Slow FX cache miss in get_portfolio must run off the event loop via asyncio.to_thread."""
    trades = [
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "quantity": 0.1,
            "initial_quantity": 0.1,
            "entry_price": 50000.0,
            "stop_loss": 49000.0,
            "target": 52000.0,
            "entry_time": "2026-12-27T01:00:00+00:00",
        }
    ]
    _install_fake_deps(monkeypatch, trades)
    fx_svc = FXRateService.get_instance()
    events: list[tuple[str, float]] = []

    def _slow_fx(from_curr, to_curr="INR", allow_stale=True, max_staleness_sec=3600.0):
        time.sleep(0.25)
        events.append(("fx_done", time.perf_counter()))
        return FXRateRecord(
            from_currency=from_curr,
            to_currency=to_curr,
            rate=Decimal("84.00"),
            source="SLOW_STUB",
            timestamp="2026-12-27T01:00:00+00:00",
            is_stale=False,
        )

    monkeypatch.setattr(fx_svc, "get_fx_rate", _slow_fx)

    async def _concurrent_ticker():
        await asyncio.sleep(0.02)
        events.append(("ticker_done", time.perf_counter()))

    port_task = asyncio.create_task(pf.get_portfolio(account_id="default"))
    tick_task = asyncio.create_task(_concurrent_ticker())
    res, _ = await asyncio.gather(port_task, tick_task)

    order = [name for name, _ in events]
    assert order == ["ticker_done", "fx_done"], f"Event loop was blocked by FX lookup: {events}"
    assert res["total_open"] == 1
    assert res["total_open_risk"] == pytest.approx(8400.0, abs=0.01)  # 100 USDT * 84.00


@pytest.mark.asyncio
async def test_get_portfolio_batches_unique_non_inr_fx_lookups_once(monkeypatch):
    """Repeated non-INR quote currencies share one batched FX lookup; INR & stored_fx skip lookup."""
    trades = [
        {"id": 1, "symbol": "BTCUSDT", "direction": "LONG", "quantity": 0.1, "initial_quantity": 0.1, "entry_price": 50000.0, "stop_loss": 49000.0, "target": 52000.0},
        {"id": 2, "symbol": "ETHUSDT", "direction": "LONG", "quantity": 1.0, "initial_quantity": 1.0, "entry_price": 2000.0, "stop_loss": 1950.0, "target": 2150.0},
        {"id": 3, "symbol": "SOL/USDT", "direction": "SHORT", "quantity": 5.0, "initial_quantity": 5.0, "entry_price": 100.0, "stop_loss": 104.0, "target": 90.0},
        {"id": 4, "symbol": "EUR/USD", "direction": "LONG", "quantity": 1000.0, "initial_quantity": 1000.0, "entry_price": 1.08, "stop_loss": 1.07, "target": 1.10, "fx_rate_at_entry": 83.5},
        {"id": 5, "symbol": "RELIANCE.NS", "direction": "LONG", "quantity": 2.0, "initial_quantity": 2.0, "entry_price": 1300.0, "stop_loss": 1250.0, "target": 1400.0},
    ]
    _install_fake_deps(monkeypatch, trades)
    fx_svc = FXRateService.get_instance()
    calls: list[tuple[str, str]] = []

    def _counting_fx(from_curr, to_curr="INR", allow_stale=True, max_staleness_sec=3600.0):
        calls.append((from_curr, to_curr))
        return FXRateRecord(
            from_currency=from_curr,
            to_currency=to_curr,
            rate=Decimal("84.00"),
            source="COUNTING_STUB",
            timestamp="2026-12-27T01:00:00+00:00",
            is_stale=False,
        )

    monkeypatch.setattr(fx_svc, "get_fx_rate", _counting_fx)
    res = await pf.get_portfolio(account_id="default")

    assert calls == [("USDT", "INR")], f"Expected single deduplicated USDT lookup, got {calls}"
    by_sym = {r["symbol"]: r for r in res["open_positions"]}
    assert by_sym["BTCUSDT"]["quote_currency"] == "USDT"
    assert by_sym["BTCUSDT"]["open_risk_native"] == pytest.approx(100.0, abs=1e-4)
    assert by_sym["BTCUSDT"]["open_risk"] == pytest.approx(8400.0, abs=0.01)
    assert by_sym["BTCUSDT"]["sector"] == "Crypto"
    assert by_sym["ETHUSDT"]["open_risk"] == pytest.approx(4200.0, abs=0.01)
    assert by_sym["SOL/USDT"]["open_risk"] == pytest.approx(1680.0, abs=0.01)
    assert by_sym["EUR/USD"]["open_risk"] == pytest.approx(835.0, abs=0.01)  # 10 * 83.5 stored_fx
    assert by_sym["EUR/USD"]["sector"] == "Crypto" or by_sym["EUR/USD"]["sector"] == "Forex"
    assert by_sym["RELIANCE.NS"]["quote_currency"] == "INR"
    assert by_sym["RELIANCE.NS"]["open_risk"] == pytest.approx(100.0, abs=0.01)
    assert res["total_open_risk"] == pytest.approx(8400.0 + 4200.0 + 1680.0 + 835.0 + 100.0, abs=0.01)


@pytest.mark.asyncio
async def test_get_portfolio_skips_fx_lookup_when_inr_or_stored_fx(monkeypatch):
    """When all trades are INR or carry valid stored FX, FXRateService.get_fx_rate is never called."""
    trades = [
        {"id": 1, "symbol": "TCS.NS", "direction": "LONG", "quantity": 1.0, "initial_quantity": 1.0, "entry_price": 4000.0, "stop_loss": 3900.0, "target": 4200.0},
        {"id": 2, "symbol": "BTCUSDT", "direction": "LONG", "quantity": 0.01, "initial_quantity": 0.01, "entry_price": 50000.0, "stop_loss": 49000.0, "target": 52000.0, "fx_rate_at_entry": 84.25},
    ]
    _install_fake_deps(monkeypatch, trades)
    fx_svc = FXRateService.get_instance()

    def _must_not_call(*_a, **_kw):
        raise AssertionError("FXRateService.get_fx_rate should not be called")

    monkeypatch.setattr(fx_svc, "get_fx_rate", _must_not_call)
    res = await pf.get_portfolio(account_id="default")

    assert res["total_open"] == 2
    assert res["total_open_risk"] == pytest.approx(100.0 + 842.5, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_fx",
    [
        RuntimeError("network down"),
        Decimal("0"),
        Decimal("-10"),
        Decimal("NaN"),
        Decimal("Infinity"),
    ],
)
async def test_get_portfolio_degrades_gracefully_on_fx_error_and_invalid_rates(monkeypatch, bad_fx):
    """FX lookup failures or non-finite/non-positive rates degrade to 85.0 fallback for USDT without crashing."""
    trades = [
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "quantity": 0.1,
            "initial_quantity": 0.1,
            "entry_price": 50000.0,
            "stop_loss": 49000.0,
            "target": 52000.0,
            "fx_rate_at_entry": float("nan"),  # Must trigger live lookup rather than skipping
        }
    ]
    _install_fake_deps(monkeypatch, trades)
    fx_svc = FXRateService.get_instance()
    called = []

    def _bad_fx(from_curr, to_curr="INR", allow_stale=True, max_staleness_sec=3600.0):
        called.append(from_curr)
        if isinstance(bad_fx, Exception):
            raise bad_fx
        return FXRateRecord(
            from_currency=from_curr,
            to_currency=to_curr,
            rate=bad_fx,
            source="BAD_STUB",
            timestamp="2026-12-27T01:00:00+00:00",
            is_stale=True,
        )

    monkeypatch.setattr(fx_svc, "get_fx_rate", _bad_fx)
    res = await pf.get_portfolio(account_id="default")

    assert called == ["USDT"], "NaN stored_fx must trigger live FX lookup"
    risk = res["open_positions"][0]["open_risk"]
    assert math.isfinite(risk)
    assert risk == pytest.approx(8500.0, abs=0.01)  # 100 USDT * 85.0 fallback


@pytest.mark.asyncio
async def test_get_paper_desk_event_loop_stays_responsive_during_slow_fx_lookup(monkeypatch):
    """get_paper_desk must also keep the event loop responsive during a slow USD/INR FX lookup."""
    trades = [
        {"id": 1, "symbol": "TCS.NS", "direction": "LONG", "quantity": 1.0, "initial_quantity": 1.0, "entry_price": 4000.0, "stop_loss": 3900.0, "target": 4200.0},
    ]
    _install_fake_deps(monkeypatch, trades)
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.list_paper_alerts",
        lambda limit=50: {"alerts": [], "stats": {}},
    )
    monkeypatch.setattr(
        "agents.analytics.feedback_loop.get_multi_market_learning_status",
        lambda: {"status": "ok", "unlock_min_trades": 30, "total_paper_forward_trades": 0, "ml_gate": {"approved": False}, "markets": []},
    )
    fx_svc = FXRateService.get_instance()
    events: list[tuple[str, float]] = []

    def _slow_fx(from_curr, to_curr="INR", allow_stale=True, max_staleness_sec=3600.0):
        time.sleep(0.25)
        events.append(("fx_done", time.perf_counter()))
        return FXRateRecord(
            from_currency=from_curr,
            to_currency=to_curr,
            rate=Decimal("84.50"),
            source="SLOW_STUB",
            timestamp="2026-12-27T01:00:00+00:00",
            is_stale=False,
        )

    monkeypatch.setattr(fx_svc, "get_fx_rate", _slow_fx)

    async def _concurrent_ticker():
        await asyncio.sleep(0.02)
        events.append(("ticker_done", time.perf_counter()))

    resp = Response()
    desk_task = asyncio.create_task(pf.get_paper_desk(response=resp, limit=20, account_id="default"))
    tick_task = asyncio.create_task(_concurrent_ticker())
    desk, _ = await asyncio.gather(desk_task, tick_task)

    assert [name for name, _ in events] == ["ticker_done", "fx_done"], f"Event loop blocked: {events}"
    assert desk["paper_only"] is True
    assert desk["fx"]["usd_inr_rate"] == 84.5
    assert "no-store" in resp.headers.get("cache-control", "").lower()
