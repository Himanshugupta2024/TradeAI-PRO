"""Phase 0 P&L accuracy, FX integrity, gap-fill, and invariant proof tests."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from agents.analytics.drawdown_analyzer import analyze_drawdown
from agents.analytics.equity_ledger import build_equity_ledger
from agents.analytics.performance_calculator import aggregate_trades_pnl, compute_trade_pnl
from agents.analytics.sample_quality import _wilson_ci_95
from agents.execution import paper_trading as pt_mod
from agents.execution.currency import FXRateService
from agents.execution.paper_trading import PaperTrade, PaperTradingEngine
from agents.execution.signal_lifecycle import evaluate_alert_candle


def _make_isolated_engine(tmp_path, monkeypatch, initial_capital=100_000.0):
    monkeypatch.setattr(pt_mod, "set_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(pt_mod, "get_runtime_state", lambda *a, **kw: None)
    eng = PaperTradingEngine(
        initial_capital=initial_capital,
        log_file=str(tmp_path / "paper_state.json"),
        account_id="phase0_test",
    )
    eng.trailing_manager.state_file = str(tmp_path / "trailing_phase0_test.json")
    eng.trades = []
    eng.open_trades = []
    eng.capital = initial_capital
    eng.initial_capital = initial_capital
    eng.equity_history = []
    eng._daily_pnl = {}
    return eng


def test_hand_calculated_invariants_win_loss_partial_and_gap():
    """Prove per-trade cost equation, total cost equation, and capital+PnL==equity."""
    trades = [
        # 1. NSE WIN: +200 gross, -10 fees => +190 net
        {"id": 1, "symbol": "RELIANCE", "quote_currency": "INR", "total_pnl": 200.0, "estimated_costs": 10.0, "cost_profile": "intraday", "exit_time": "2026-12-20T10:00:00+05:30", "status": "CLOSED_TP"},
        # 2. Crypto LOSS converted USD->INR: -850 gross, -50 fees => -900 net
        {"id": 2, "symbol": "BTC/USDT", "quote_currency": "USDT", "total_pnl": -850.0, "estimated_costs": 50.0, "cost_profile": "CRYPTO_ESTIMATED_REF", "exit_time": "2026-12-21T08:30:00+05:30", "status": "CLOSED_SL"},
        # 3. Partial exit (2 legs: +150 then -50 = +100 gross), -20 fees => +80 net
        {"id": 3, "symbol": "INFY", "quote_currency": "INR", "total_pnl": 100.0, "realized_pnl": 150.0, "estimated_costs": 20.0, "cost_profile": "intraday", "exit_time": "2026-12-22T15:00:00+05:30", "status": "CLOSED_SL"},
        # 4. Gap-down stop: -100 gross, -10 fees => -110 net
        {"id": 4, "symbol": "TCS", "quote_currency": "INR", "total_pnl": -100.0, "estimated_costs": 10.0, "cost_profile": "intraday", "exit_time": "2026-12-23T09:15:00+05:30", "status": "CLOSED_SL"},
    ]
    for t in trades:
        b = compute_trade_pnl(t)
        assert round(b.gross_pnl_inr - b.total_costs_inr, 2) == round(b.net_pnl_inr, 2)

    agg = aggregate_trades_pnl(trades, open_unrealized_inr=-260.0)
    assert agg["gross_pnl"] == -650.0
    assert agg["total_costs"] == 90.0
    assert agg["net_realized_pnl"] == -740.0
    assert round(agg["gross_pnl"] - agg["total_costs"], 2) == agg["net_realized_pnl"]

    led = build_equity_ledger(100_000.0, trades, unrealized_pnl=-260.0)
    assert led["cash_equity"] == 99_260.0
    assert led["ledger_equity"] == 99_000.0
    assert round(led["initial_capital"] + led["net_realized_pnl"] + led["unrealized_pnl"], 2) == led["ledger_equity"]
    # OPEN_MTM uses IST (+05:30), matching trade timestamps
    assert led["curve"][-1]["event_type"] == "OPEN_MTM"
    assert led["curve"][-1]["timestamp"].endswith("+05:30")

    dd = analyze_drawdown(led["curve"])
    assert dd["max_drawdown_inr"] == 1190.0
    assert dd["max_drawdown_pct"] == 1.19

    # Wilson 95% CI at 15/30 (50%) must show wide uncertainty (~±17 pts)
    assert _wilson_ci_95(15, 30) == [33.2, 66.8]


def test_open_trades_with_mtm_converts_usd_to_inr(tmp_path, monkeypatch):
    eng = _make_isolated_engine(tmp_path, monkeypatch)
    t = PaperTrade(
        id=1, symbol="BTC/USDT", direction="LONG",
        entry_price=50_000.0, stop_loss=49_000.0, target=52_000.0,
        quantity=0.1, initial_quantity=0.1, entry_time="2026-12-30T10:00:00+05:30",
        quote_currency="USDT", base_currency="INR", fx_rate_entry=84.0,
    )
    eng.trades.append(t)
    eng.open_trades.append(t)

    fx_svc = FXRateService.get_instance()
    monkeypatch.setattr(
        fx_svc, "get_fx_rate",
        lambda q, b: SimpleNamespace(rate=85.0, source="TEST", timestamp="2026-12-30T10:05:00+05:30"),
    )
    rows = eng.get_open_trades({"BTC/USDT": {"close": 50_100.0}})
    assert len(rows) == 1
    # Native gain: (50100 - 50000) * 0.1 = +10.0 USDT -> INR: +850.0 (not +10.0!)
    assert rows[0]["unrealized_pnl_native"] == 10.0
    assert rows[0]["unrealized_pnl"] == 850.0
    assert rows[0]["fx_rate_mtm"] == 85.0


def test_partial_exit_preserves_leg1_fx_rate_and_uses_initial_sl_for_r(tmp_path, monkeypatch):
    eng = _make_isolated_engine(tmp_path, monkeypatch)
    fx_val = {"rate": 84.0}
    fx_svc = FXRateService.get_instance()
    monkeypatch.setattr(
        fx_svc, "get_fx_rate",
        lambda q, b: SimpleNamespace(rate=fx_val["rate"], source="TEST", timestamp="2026-12-30T12:00:00+05:30"),
    )
    t = PaperTrade(
        id=2, symbol="ETH/USDT", direction="LONG",
        entry_price=2000.0, stop_loss=1950.0, target=2200.0,
        partial_target=2100.0, quantity=2.0, initial_quantity=2.0,
        entry_time="2026-12-30T10:00:00+05:30",
        quote_currency="USDT", base_currency="INR", fx_rate_entry=84.0,
        stop_raw=0.0, initial_stop_loss=1900.0,  # risk_per_unit MUST be 100.0, not moved SL 50.0!
    )
    eng.trades.append(t)
    eng.open_trades.append(t)

    # Leg 1: partial exit of 50% (qty 1.0) gaps open at 2120 -> +120 USDT * 84 = +10,080 INR
    assert eng._maybe_take_partial_profit(t, high=2130.0, low=2090.0, atr=10.0, bar_open=2120.0) is True
    assert t.partial_exit_price == 2120.0
    assert t.fx_rate_partial == 84.0
    assert t.realized_pnl == 10_080.0

    # FX moves to 90 INR/USDT before Leg 2 closes at 2050 (qty 1.0) -> +50 USDT * 90 = +4,500 INR
    fx_val["rate"] = 90.0
    t.stop_loss = 2000.0  # moved stop (must NOT distort mfe_r/mae_r)
    eng._close_trade(t, exit_price=2050.0, status="CLOSED_TP", exit_time="2026-12-30T14:00:00+05:30")

    # Hand check: leg 1 stayed locked at 10,080 + leg 2 4,500 = 14,580 INR (NOT 170 * 90 = 15,300!)
    assert t.total_pnl == 14_580.0
    assert t.estimated_costs > 0.0
    assert t.fees_posted_to_capital is True
    assert t.net_pnl == round(14_580.0 - t.estimated_costs, 2)
    assert eng.capital == round(100_000.0 + 14_580.0 - t.estimated_costs, 2)
    # mfe_r uses initial_stop_loss=1900 (risk=100), not moved SL 2000 -> (2050-2000)/100 = 0.5R
    assert t.mfe_r == 0.5


def test_signal_lifecycle_gap_through_stop_fills_at_open():
    alert = {
        "id": "gap-1", "symbol": "BTCUSDT", "market": "CRYPTO",
        "direction": "LONG", "timeframe": "1h", "status": "ACTIVE",
        "entry": 100.0, "original_sl": 95.0, "current_sl": 95.0,
        "tp1": 110.0, "tp2": 115.0, "events": [],
    }
    # Long gaps open at 90 (below SL 95) -> must fill at 90.0, booking -10.0 pts (not -5.0!)
    upd, evs = evaluate_alert_candle(alert, high=94.0, low=88.0, close=92.0, bar_open=90.0)
    assert upd["status"] == "SL_HIT"
    assert upd["points_booked"] == -10.0
    assert evs[-1]["price"] == 90.0
    assert "[gap]" in evs[-1]["message"]

    short_alert = {
        "id": "gap-2", "symbol": "BTCUSDT", "market": "CRYPTO",
        "direction": "SHORT", "timeframe": "1h", "status": "ACTIVE",
        "entry": 100.0, "original_sl": 105.0, "current_sl": 105.0,
        "tp1": 90.0, "tp2": 85.0, "events": [],
    }
    upd_s, evs_s = evaluate_alert_candle(short_alert, high=112.0, low=106.0, close=108.0, bar_open=110.0)
    assert upd_s["status"] == "SL_HIT"
    assert upd_s["points_booked"] == -10.0
    assert evs_s[-1]["price"] == 110.0


def test_accounting_identity_with_cash_flows_legacy_and_reconciliation():
    """Verify starting + deposits - withdrawals + net_realized + unrealized == equity and gap decomposition."""
    from agents.analytics.performance_reconciliation import reconcile_equity_state

    trades = [
        # New close: fees already posted to persisted capital
        {
            "id": 1, "symbol": "RELIANCE", "quote_currency": "INR",
            "total_pnl": 200.0, "estimated_costs": 10.0, "cost_profile": "intraday",
            "fees_posted_to_capital": True,
            "exit_time": "2026-12-20T10:00:00+05:30", "status": "CLOSED_TP",
        },
        # Legacy close: fees NOT posted to persisted capital (+50 drift)
        {
            "id": 2, "symbol": "BTC/USDT", "quote_currency": "USDT",
            "total_pnl": -850.0, "estimated_costs": 50.0, "cost_profile": "CRYPTO_ESTIMATED_REF",
            "fees_posted_to_capital": False,
            "exit_time": "2026-12-21T08:30:00+05:30", "status": "CLOSED_SL",
        },
        # Legacy unconverted row: excluded from eligible net P&L, still explains persisted cash drift
        {
            "id": 27, "symbol": "ETH/USDT", "quote_currency": "USDT",
            "total_pnl": -295.88, "estimated_costs": 0.0,
            "fx_status": "LEGACY_UNCONVERTED", "data_quality": "LEGACY_EXCLUDED",
            "exit_time": "2026-11-05T15:30:00+05:30", "status": "CLOSED_SL",
        },
    ]
    cap_events = [
        {"type": "DEPOSIT", "timestamp": "2026-12-19T09:00:00+05:30", "amount": 5000.0, "note": "top-up"},
        {"type": "WITHDRAWAL", "timestamp": "2026-12-22T09:00:00+05:30", "amount": 2000.0, "note": "payout"},
        {"type": "REBASE", "timestamp": "2026-12-23T09:00:00+05:30", "amount": 9999.0, "note": "audit only"},
    ]
    unrealized_inr = 1122.19
    agg = aggregate_trades_pnl(trades, open_unrealized_inr=unrealized_inr)
    led = build_equity_ledger(
        initial_capital=100_000.0,
        closed_trades=trades,
        capital_events=cap_events,
        unrealized_pnl=unrealized_inr,
    )

    # Core accounting identity: initial + deposits - withdrawals + net_realized + unrealized == equity
    lhs = round(
        led["initial_capital"]
        + led["deposits"]
        - led["withdrawals"]
        + led["net_realized_pnl"]
        + led["unrealized_pnl"],
        2,
    )
    assert lhs == led["ledger_equity"]
    assert led["deposits"] == 5000.0
    assert led["withdrawals"] == 2000.0
    assert led["net_realized_pnl"] == -710.0  # (200 - 10) + (-850 - 50)
    assert led["cash_equity"] == 102_290.0    # 100000 + 5000 - 2000 - 710
    assert led["ledger_equity"] == 103_412.19

    # Persisted capital has trade #1 net (+190), trade #2 gross (-850), legacy #27 (-295.88), +123.45 unlogged drift
    persisted_capital = round(100_000.0 + 5000.0 - 2000.0 + 190.0 - 850.0 - 295.88 + 123.45, 2)
    recon = reconcile_equity_state(
        ledger=led,
        persisted_capital=persisted_capital,
        persisted_equity_history=[{"timestamp": "2026-12-19T09:00:00+05:30", "equity": 100_000.0}],
        persisted_daily_pnl={},
        canonical_daily_pnl=agg["daily_pnl"],
        unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        closed_trades=trades,
    )
    ocf = recon["other_cash_flows"]
    assert ocf["deposits"] == 5000.0
    assert ocf["withdrawals"] == 2000.0
    assert ocf["unposted_legacy_costs"] == 50.0
    assert ocf["legacy_excluded_gross_pnl"] == -295.88
    assert ocf["unlogged_capital_drift"] == 123.45
    assert ocf["reconciles_to_persisted_delta"] is True
    assert round(50.0 - 295.88 + 123.45, 2) == recon["cash_delta_inr"]


def test_partial_exit_costs_computed_per_leg(tmp_path, monkeypatch):
    """Partial exit trade must cost leg 1 at (partial_exit_price, partial_qty * fx_partial) + leg 2 at (exit_price, rem_qty * fx_exit)."""
    from agents.execution.currency import quantize_inr, to_decimal
    from agents.execution.trade_costs import estimate_trade_costs

    eng = _make_isolated_engine(tmp_path, monkeypatch)
    fx_val = {"rate": 84.0}
    fx_svc = FXRateService.get_instance()
    monkeypatch.setattr(
        fx_svc, "get_fx_rate",
        lambda q, b: SimpleNamespace(rate=fx_val["rate"], source="TEST", timestamp="2026-12-30T12:00:00+05:30"),
    )
    t = PaperTrade(
        id=10, symbol="ETH/USDT", direction="LONG",
        entry_price=2000.0, stop_loss=1900.0, target=2600.0,
        partial_target=2100.0, quantity=2.0, initial_quantity=2.0,
        entry_time="2026-12-30T10:00:00+05:30",
        quote_currency="USDT", base_currency="INR", fx_rate_entry=84.0,
        stop_raw=1900.0, initial_stop_loss=1900.0,
    )
    eng.trades.append(t)
    eng.open_trades.append(t)

    assert eng._maybe_take_partial_profit(t, high=2110.0, low=2080.0, atr=10.0, bar_open=2095.0) is True
    assert t.partial_exit_price == 2100.0
    assert t.partial_closed_qty == 1.0
    assert t.fx_rate_partial == 84.0

    fx_val["rate"] = 90.0
    eng._close_trade(t, exit_price=2500.0, status="CLOSED_TP", exit_time="2026-12-30T15:00:00+05:30")

    c1 = estimate_trade_costs(entry_price=2000.0, exit_price=2100.0, quantity=1.0, symbol="ETH/USDT", include_crypto_ref=True)
    c2 = estimate_trade_costs(entry_price=2000.0, exit_price=2500.0, quantity=1.0, symbol="ETH/USDT", include_crypto_ref=True)
    expected_per_leg = float(quantize_inr(
        quantize_inr(to_decimal(c1["total_cost"]) * to_decimal(84.0))
        + quantize_inr(to_decimal(c2["total_cost"]) * to_decimal(90.0))
    ))
    single_leg_wrong = estimate_trade_costs(entry_price=2000.0, exit_price=2500.0, quantity=2.0, symbol="ETH/USDT", include_crypto_ref=True)
    single_leg_wrong_inr = float(quantize_inr(to_decimal(single_leg_wrong["total_cost"]) * to_decimal(90.0)))

    assert t.estimated_costs == expected_per_leg
    assert t.estimated_costs != single_leg_wrong_inr
    assert t.net_pnl == round(t.total_pnl - t.estimated_costs, 2)
    assert t.fees_posted_to_capital is True
    assert eng.capital == round(100_000.0 + t.total_pnl - expected_per_leg, 2)


def test_capital_events_recorded_on_reset_and_rebase(tmp_path, monkeypatch):
    eng = _make_isolated_engine(tmp_path, monkeypatch, initial_capital=100_000.0)
    eng.capital = 98_500.0

    eng.reset_account(new_capital=120_000.0, clear_trades=False)
    assert len(eng.capital_events) == 1
    assert eng.capital_events[-1]["type"] == "RESET_REBASE"
    assert eng.capital_events[-1]["amount"] == 21_500.0
    assert eng.capital_events[-1]["prev_capital"] == 98_500.0
    assert eng.capital_events[-1]["new_capital"] == 120_000.0

    eng.capital = 115_000.0
    eng.reset_circuit_breaker(rebase_capital=True)
    assert len(eng.capital_events) == 2
    assert eng.capital_events[-1]["type"] == "REBASE"
    assert eng.capital_events[-1]["prev_initial_capital"] == 120_000.0
    assert eng.capital_events[-1]["new_initial_capital"] == 115_000.0


def test_cross_endpoint_accounting_parity_with_open_fx_position(tmp_path, monkeypatch):
    """/api/stats, /api/portfolio, /api/performance, /api/performance/reconciliation, and /api/paper/desk must agree on Net equity and FX unrealized."""
    import asyncio
    from fastapi import Response
    import api.service as api_service
    from api.routers import market as market_router
    from api.routers import performance as perf_router
    from api.routers import portfolio as portfolio_router

    eng = _make_isolated_engine(tmp_path, monkeypatch, initial_capital=100_000.0)
    closed_inr = PaperTrade(
        id=1, symbol="RELIANCE", direction="LONG",
        entry_price=1000.0, stop_loss=950.0, target=1200.0,
        quantity=1.0, initial_quantity=1.0, exit_price=1200.0,
        entry_time="2026-12-20T09:30:00+05:30", exit_time="2026-12-20T15:00:00+05:30",
        status="CLOSED_TP", total_pnl=200.0, estimated_costs=10.0,
        cost_profile="intraday", net_pnl=190.0, fees_posted_to_capital=True,
        quote_currency="INR", base_currency="INR", fx_rate_entry=1.0,
    )
    closed_crypto_legacy = PaperTrade(
        id=2, symbol="BTC/USDT", direction="LONG",
        entry_price=50000.0, stop_loss=49000.0, target=52000.0,
        quantity=0.01, initial_quantity=0.01, exit_price=49000.0,
        entry_time="2026-12-21T09:30:00+05:30", exit_time="2026-12-21T15:00:00+05:30",
        status="CLOSED_SL", total_pnl=-850.0, estimated_costs=50.0,
        cost_profile="CRYPTO_ESTIMATED_REF", net_pnl=-900.0, fees_posted_to_capital=False,
        quote_currency="USDT", base_currency="INR", fx_rate_entry=85.0,
    )
    open_inr = PaperTrade(
        id=3, symbol="SYRMA", direction="LONG",
        entry_price=500.0, stop_loss=480.0, target=550.0,
        quantity=1.0, initial_quantity=1.0,
        entry_time="2026-12-30T10:00:00+05:30", status="OPEN",
        quote_currency="INR", base_currency="INR", fx_rate_entry=1.0,
    )
    open_fx = PaperTrade(
        id=4, symbol="GBP/USD", direction="LONG",
        entry_price=1.25, stop_loss=1.20, target=1.35,
        quantity=100.0, initial_quantity=100.0,
        entry_time="2026-12-30T10:00:00+05:30", status="OPEN",
        quote_currency="USD", base_currency="INR", fx_rate_entry=84.0,
    )
    eng.trades = [closed_inr, closed_crypto_legacy, open_inr, open_fx]
    eng.open_trades = [open_inr, open_fx]
    eng.capital = 99_340.0  # 100000 + 190 - 850 (trade #2 fee=50 not posted)
    eng.equity_history = [{"timestamp": "2026-12-20T09:00:00+05:30", "equity": 100_000.0}]

    now_iso = datetime.now(timezone.utc).isoformat()
    fake_svc = SimpleNamespace(
        _market_data={
            "SYRMA": {"close": 507.20, "high": 508.0, "low": 500.0, "timestamp": now_iso},
            "GBP/USD": {"close": 1.30, "high": 1.31, "low": 1.25, "timestamp": now_iso},
        },
        _get_engine=lambda: eng,
        _get_feed_status=lambda: {"status": "TEST"},
        _signal_cache={},
    )
    fx_svc = FXRateService.get_instance()
    monkeypatch.setattr(
        fx_svc, "get_fx_rate",
        lambda q, b: SimpleNamespace(rate=84.0 if q in ("USD", "USDT") else 1.0, source="TEST", timestamp=now_iso),
    )
    monkeypatch.setattr(api_service, "_get_engine", lambda: eng)
    monkeypatch.setattr(market_router, "svc", fake_svc)
    monkeypatch.setattr(portfolio_router, "svc", fake_svc)

    async def _fake_get_default_engine():
        return eng

    async def _fake_get_account_engine(account_id="default"):
        return eng

    monkeypatch.setattr(portfolio_router, "_get_default_engine", _fake_get_default_engine)
    monkeypatch.setattr(portfolio_router, "_get_account_engine", _fake_get_account_engine)
    monkeypatch.setattr(perf_router, "_get_default_engine", _fake_get_default_engine)

    # Expected: SYRMA +7.20 INR + GBP/USD (0.05 * 100 * 84 = +420.00 INR) => +427.20 INR unrealized
    expected_unrealized = 427.20
    expected_realized = -710.0  # (200 - 10) + (-850 - 50)
    expected_cash = 99_290.0    # 100000 - 710
    expected_equity = 99_717.20 # 99290 + 427.20

    async def _run_all():
        stats_res = await market_router.get_stats()
        port_res = await portfolio_router.get_portfolio(account_id="default")
        perf_res = await portfolio_router.get_performance()
        recon_res = await perf_router.get_performance_reconciliation(response=Response())
        desk_res = await portfolio_router.get_paper_desk(response=Response(), limit=50, account_id="default")
        return stats_res, port_res, perf_res, recon_res, desk_res

    stats_res, port_res, perf_res, recon_res, desk_res = asyncio.run(_run_all())

    assert stats_res["unrealized_pnl"] == expected_unrealized
    assert stats_res["cash_capital"] == expected_cash
    assert stats_res["total_equity"] == expected_equity

    assert port_res["total_unrealized_pnl"] == expected_unrealized
    assert port_res["total_portfolio_value"] == expected_equity

    assert perf_res["metrics"]["unrealized_pnl"] == expected_unrealized
    assert perf_res["metrics"]["net_pnl"] == expected_realized
    assert perf_res["metrics"]["cash_capital"] == expected_cash
    assert perf_res["metrics"]["capital"] == expected_equity

    assert recon_res["cost_summary"]["unrealized_pnl"] == expected_unrealized
    assert recon_res["reconciliation"]["authoritative_cash_equity"] == expected_cash
    assert recon_res["reconciliation"]["authoritative_total_equity"] == expected_equity
    assert recon_res["reconciliation"]["other_cash_flows"]["unposted_legacy_costs"] == 50.0
    assert recon_res["reconciliation"]["cash_delta_inr"] == 50.0

    assert desk_res["equity"]["unrealized_pnl_inr"] == expected_unrealized
    assert desk_res["equity"]["realized_pnl_inr"] == expected_realized
    assert desk_res["equity"]["cash_capital_inr"] == expected_cash
    assert desk_res["equity"]["total_equity_inr"] == expected_equity
    assert desk_res["equity"]["accounting_basis"] == "AUTHORITATIVE_NET_LEDGER"
    assert desk_res["equity"]["other_cash_flows"]["unposted_legacy_costs"] == 50.0
