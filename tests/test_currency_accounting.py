import uuid
"""
Multi-Currency Accounting & Deterministic Test Suite.

Verifies:
1. Deterministic fixture:
   INR P&L of +300 plus USDT P&L of +10 at a test rate of 84 INR/USDT
   aggregates to exactly +1,140 INR before any separately specified costs.
2. Short position currency conversion.
3. Multi-currency exposure bounds and margin calculations.
4. Legacy trade hydration and migration idempotence.
5. Missing FX rate rejection policy (never falls back to 1.0).
"""

import pytest
from decimal import Decimal
from agents.execution.currency import (
    FXRateService,
    resolve_instrument_identity,
    quantize_inr,
    quantize_native,
    to_decimal,
    MissingFXRateError,
)
from agents.execution.paper_trading import PaperTradingEngine, PaperTrade


def test_instrument_identity_resolution():
    """Verify USDT is preserved as USDT, INR as INR, USD as USD."""
    ac, qc, bc = resolve_instrument_identity("BTC/USDT")
    assert ac == "CRYPTO"
    assert qc == "USDT"
    assert bc == "INR"

    ac, qc, bc = resolve_instrument_identity("DOGEUSDT")
    assert ac == "CRYPTO"
    assert qc == "USDT"
    assert bc == "INR"

    ac, qc, bc = resolve_instrument_identity("RELIANCE")
    assert ac == "EQUITY"
    assert qc == "INR"
    assert bc == "INR"

    ac, qc, bc = resolve_instrument_identity("EUR/USD")
    assert ac == "FOREX"
    assert qc == "USD"
    assert bc == "INR"

    ac, qc, bc = resolve_instrument_identity("USD/INR")
    assert ac == "FOREX"
    assert qc == "INR"
    assert bc == "INR"


def test_deterministic_multi_currency_fixture():
    """
    DETERMINISTIC FIXTURE TEST:
    INR P&L of +300 plus USDT P&L of +10 at a test rate of 84 INR/USDT
    must aggregate to exactly +1,140 INR.
    """
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()
    # Inject exact deterministic rate
    fx_svc.set_test_rate("USDT", "INR", 84.0)

    engine = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine.capital = 100000.0
    engine.initial_capital = 100000.0

    # 1. Closed INR trade with +300 INR PnL
    t_inr = PaperTrade(
        id=1,
        symbol="IRCTC",
        direction="LONG",
        entry_price=400.0,
        stop_loss=380.0,
        target=450.0,
        entry_time="2026-11-05T10:00:00+05:30",
        quantity=10.0,
        initial_quantity=10.0,
        status="CLOSED_TP",
        exit_price=430.0,
        exit_time="2026-11-05T11:00:00+05:30",
        quote_currency="INR",
        base_currency="INR",
        fx_rate_entry=1.0,
        fx_rate_exit=1.0,
        total_pnl_native=300.0,
        total_pnl=300.0,  # Base INR
    )

    # 2. Closed USDT crypto trade with +10.0 USDT PnL
    t_usdt = PaperTrade(
        id=2,
        symbol="BTC/USDT",
        direction="LONG",
        entry_price=60000.0,
        stop_loss=58000.0,
        target=65000.0,
        entry_time="2026-11-05T10:15:00+05:30",
        quantity=0.01,
        initial_quantity=0.01,
        status="CLOSED_TP",
        exit_price=61000.0,
        exit_time="2026-11-05T11:15:00+05:30",
        quote_currency="USDT",
        base_currency="INR",
        fx_rate_entry=84.0,
        fx_rate_exit=84.0,
        total_pnl_native=10.0,  # 10 USDT
        total_pnl=840.0,        # 10 USDT * 84 = 840 INR
    )

    engine.trades = [t_inr, t_usdt]

    stats = engine.get_stats()
    assert stats["total_trades"] == 2
    assert stats["winning_trades"] == 2
    assert stats["losing_trades"] == 0

    # Strict assertion for deterministic aggregated total: 300 + (10 * 84) = 1,140 INR
    expected_total_pnl = 1140.0
    assert stats["total_pnl"] == expected_total_pnl, f"Expected {expected_total_pnl}, got {stats['total_pnl']}"

    # Clean up test rates
    fx_svc.clear_test_rates()


def test_short_usdt_trade_execution_and_closure(monkeypatch):
    """Verify short crypto trade sizing, PnL calculation, and base currency capital update."""
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()
    fx_svc.set_test_rate("USDT", "INR", 85.0)

    engine = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine._cooldowns.clear()
    engine.capital = 100000.0
    engine.initial_capital = 100000.0

    # Short trade on ETH/USDT: Entry 3000, SL 3100, TP 2800
    trade = engine.execute(
        symbol="ETH/USDT",
        direction="SHORT",
        entry=3000.0,
        sl=3100.0,
        tp=2800.0,
        confidence=70.0,
        allow_duplicate_symbol=True,
    )

    assert trade is not None
    assert trade.quote_currency == "USDT"
    assert trade.base_currency == "INR"
    assert trade.fx_rate_entry == 85.0

    # Close trade at target 2800 (+200 USDT per unit)
    qty = trade.quantity
    engine._close_trade(trade, exit_price=2800.0, status="CLOSED_TP")

    expected_native_pnl = (3000.0 - 2800.0) * qty
    expected_base_pnl = round(expected_native_pnl * 85.0, 2)
    # Independent fee math: 10 bps/side (20 bps RT Binance Spot taker) on entry+exit notional * exit FX
    indep_fee_native = (3000.0 * qty * 0.001) + (2800.0 * qty * 0.001)
    expected_fee_inr = round(indep_fee_native * 85.0, 2)

    assert round(trade.total_pnl_native, 2) == round(expected_native_pnl, 2)
    assert round(trade.total_pnl, 2) == expected_base_pnl
    assert round(trade.estimated_costs, 2) == expected_fee_inr
    assert trade.fees_posted_to_capital is True
    assert round(engine.capital, 2) == round(100000.0 + expected_base_pnl - expected_fee_inr, 2)

    fx_svc.clear_test_rates()


def test_missing_fx_rate_error_handling():
    """Verify that unsupported/missing FX rates raise MissingFXRateError and do not default to 1.0."""
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()

    # Querying a fictional currency pair must fail, not silently return 1.0
    with pytest.raises(MissingFXRateError):
        fx_svc.get_fx_rate("XYZ_COIN", "INR")


def test_changing_fx_rate_between_entry_and_exit(monkeypatch):
    """
    Verify changing FX rate:
    Entry FX = 84.0 INR/USDT, Exit FX = 86.0 INR/USDT.
    Exit PnL in base currency must convert using the exit FX rate (86.0).
    """
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()
    fx_svc.set_test_rate("USDT", "INR", 84.0)

    engine = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine._cooldowns.clear()
    engine.capital = 100000.0

    trade = engine.execute(
        symbol="BTC/USDT",
        direction="LONG",
        entry=60000.0,
        sl=58000.0,
        tp=65000.0,
        confidence=75.0,
        allow_duplicate_symbol=True,
    )
    assert trade is not None
    assert trade.fx_rate_entry == 84.0

    # Rate changes to 86.0 before exit
    fx_svc.set_test_rate("USDT", "INR", 86.0)

    # Exit at target 65000 (+5000 USDT/BTC)
    qty = trade.quantity
    engine._close_trade(trade, exit_price=65000.0, status="CLOSED_TP")

    expected_native_pnl = 5000.0 * qty
    expected_base_pnl = round(expected_native_pnl * 86.0, 2)
    # Independent fee math: 10 bps/side on entry+exit notional * exit FX (86.0)
    indep_fee_native = (60000.0 * qty * 0.001) + (65000.0 * qty * 0.001)
    expected_fee_inr = round(indep_fee_native * 86.0, 2)

    assert trade.fx_rate_exit == 86.0
    assert round(trade.total_pnl_native, 4) == round(expected_native_pnl, 4)
    assert round(trade.total_pnl, 2) == expected_base_pnl
    assert round(trade.estimated_costs, 2) == expected_fee_inr
    assert trade.fees_posted_to_capital is True
    assert round(engine.capital, 2) == round(100000.0 + expected_base_pnl - expected_fee_inr, 2)

    fx_svc.clear_test_rates()


def test_missing_fx_on_close_safely_falls_back_without_trapping_position(monkeypatch):
    """
    Verify that if the live FX service is unavailable during trade exit,
    the open trade is not trapped and closes safely using entry rate fallback.
    """
    from dataclasses import asdict
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()
    fx_svc.set_test_rate("USDT", "INR", 84.5)

    engine = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine._cooldowns.clear()
    engine.capital = 100000.0

    trade = engine.execute(
        symbol="SOL/USDT",
        direction="LONG",
        entry=150.0,
        sl=140.0,
        tp=180.0,
        confidence=70.0,
        allow_duplicate_symbol=True,
    )
    assert trade is not None
    assert trade.fx_rate_entry == 84.5

    # Simulate FX outage by forcing get_fx_rate to raise MissingFXRateError
    def mock_get_fx_rate(*args, **kwargs):
        raise MissingFXRateError("Simulated FX provider outage during close")

    monkeypatch.setattr(fx_svc, "get_fx_rate", mock_get_fx_rate)

    # Close must succeed and use entry rate fallback
    engine._close_trade(trade, exit_price=160.0, status="CLOSED_TP")
    assert trade.status == "CLOSED_TP"
    assert trade.fx_rate_exit == 84.5
    assert trade.fx_rate_source == "ENTRY_RATE_FALLBACK"

    fx_svc.clear_test_rates()


def test_repeated_payload_hydration_is_strictly_idempotent():
    """
    Verify that reloading engine state from payload multiple times
    is strictly idempotent and never causes double-conversion or capital drift.
    """
    from dataclasses import asdict
    engine = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine.capital = 105432.50
    engine.initial_capital = 100000.0

    trade = PaperTrade(
        id=101,
        symbol="BTC/USDT",
        direction="LONG",
        entry_price=60000.0,
        stop_loss=58000.0,
        target=65000.0,
        entry_time="2026-11-05T10:00:00+05:30",
        quantity=0.01,
        initial_quantity=0.01,
        status="CLOSED_TP",
        exit_price=62000.0,
        exit_time="2026-11-05T11:00:00+05:30",
        quote_currency="USDT",
        base_currency="INR",
        fx_rate_entry=84.0,
        fx_rate_exit=84.0,
        total_pnl_native=20.0,
        total_pnl=1680.0,
    )
    engine.trades = [trade]

    # Construct payload dict matching _save format
    saved_payload = {
        "capital": engine.capital,
        "initial_capital": engine.initial_capital,
        "trades": [asdict(t) for t in engine.trades],
    }
    initial_cap = saved_payload["capital"]
    initial_trade_pnl = saved_payload["trades"][0]["total_pnl"]

    # Hydrate 5 times in succession
    for _ in range(5):
        engine2 = PaperTradingEngine(state_key=f"test_currency_{uuid.uuid4().hex[:8]}", log_file=None)
        engine2.trades = []
        engine2.open_trades = []
        engine2._load_from_payload(saved_payload)
        assert engine2.capital == initial_cap
        assert engine2.trades[0].total_pnl == initial_trade_pnl
        assert engine2.trades[0].total_pnl_native == 20.0
        assert engine2.trades[0].quote_currency == "USDT"


def test_backfill_classifies_forward_legacy_and_quarantined():
    """
    Drives backfill_closed_paper_trades() against the isolated test database.

    This replaces a check that opened the developer's real `trading.db` by
    relative path and asserted a snapshot of one machine's rows (`>= 9`
    PAPER_FORWARD, `>= 3` LEGACY_INCOMPLETE). That version skipped silently
    whenever the file was absent, so CI was green without checking anything,
    and on the machine that did have data it asserted recorded history rather
    than the classification contract. Measured history stays in the repo as
    evidence; the rule belongs in a test.
    """
    from agents.analytics.feedback_loop import backfill_closed_paper_trades
    from db.connection import SessionLocal
    from db.models import TradeOutcome

    prefix = "ZZBACKFILL"

    def _row(trade_pk, symbol, *, regime="TRENDING", confidence=72.0,
             exit_time="2026-11-13T09:30:00+05:30"):
        return {
            "id": trade_pk,
            "symbol": symbol,
            "direction": "LONG",
            "signal_type": "BREAKOUT",
            "regime": regime,
            "confidence": confidence,
            "entry_price": 100.0,
            "exit_price": 102.0,
            "pnl_pct": 2.0,
            "exit_time": exit_time,
            "status": "CLOSED_TARGET",
            "total_pnl": 200.0,
            "quantity": 1.0,
        }

    complete = _row(990001, f"{prefix}_ONE")
    duplicate_of_complete = _row(990001, f"{prefix}_ONE")
    incomplete = _row(990002, f"{prefix}_TWO", regime="UNKNOWN",
                      confidence=0.0, exit_time=None)
    mock = _row(990003, f"MOCK_{prefix}")

    try:
        stats = backfill_closed_paper_trades(
            [complete, duplicate_of_complete, incomplete, mock]
        )
        assert stats["total_evaluated"] == 4, stats
        assert stats["genuine_forward"] == 1, stats
        assert stats["legacy_incomplete"] == 1, stats
        assert stats["quarantined_test"] == 1, stats
        assert stats["already_exists"] == 1, stats

        session = SessionLocal()
        try:
            stored = (
                session.query(TradeOutcome)
                .filter(TradeOutcome.symbol.like(f"{prefix}%"))
                .all()
            )
            # The mock symbol never reaches the table.
            assert len(stored) == 2, [r.symbol for r in stored]
            assert sorted(r.environment for r in stored) == [
                "LEGACY_INCOMPLETE",
                "PAPER_FORWARD",
            ]
            assert len({r.trade_id for r in stored}) == len(stored)

            # A re-run is idempotent, and the audit dict says so instead of
            # reporting every row as a fresh insert.
            stats_again = backfill_closed_paper_trades([complete, incomplete])
            assert stats_again["already_exists"] == 2, stats_again
            assert stats_again["genuine_forward"] == 0, stats_again
            assert stats_again["legacy_incomplete"] == 0, stats_again
            assert (
                session.query(TradeOutcome)
                .filter(TradeOutcome.symbol.like(f"{prefix}%"))
                .count()
                == 2
            )
        finally:
            session.close()
    finally:
        session = SessionLocal()
        try:
            session.query(TradeOutcome).filter(
                TradeOutcome.symbol.like(f"{prefix}%")
            ).delete(synchronize_session=False)
            session.commit()
        finally:
            session.close()



def test_section_6_independent_deterministic_fixture():
    """
    Independent deterministic fixture specified in Release Verification Prompt Section 6:
    Base capital: INR 100,000
    Rate: 84.50 INR / USDT (zero fees)

    Position 1: LONG USDT instrument
      Entry: 100, Stop: 95, Qty: 2
      Native risk: (100 - 95) * 2 = 10 USDT
      INR risk: 10 * 84.50 = 845.00 INR
      Heat: 845 / 100,000 = 0.8450% (0.00845)

    Position 2: SHORT USDT instrument
      Entry: 100, Stop: 105, Qty: 3
      Native risk: (105 - 100) * 3 = 15 USDT
      INR risk: 15 * 84.50 = 1,267.50 INR
      Heat: 1,267.50 / 100,000 = 1.2675% (0.012675)

    Combined heat: 0.8450% + 1.2675% = 2.1125% (0.021125)

    Adding another LONG USDT qty 1 at entry 100, stop 95:
      Adds 1 * 5 * 84.50 = 422.50 INR risk.
      Projected heat: (845 + 1267.50 + 422.50) / 100,000 = 2,535 / 100,000 = 2.5350% (0.02535)

    Execution / Closure of Pos 1 (qty 2):
      Leg 1: Partial close qty 1 at 110 -> (110 - 100) * 1 = 10 USDT = 845.00 INR
      Leg 2: Final close remaining qty 1 at 105 -> (105 - 100) * 1 = 5 USDT = 422.50 INR
      Gross realized profit: 15 USDT = INR 1,267.50
      Final capital: 100,000 + 1,267.50 = INR 101,267.50
      Repeated close or repeated hydration does not double book.
    """
    fx_svc = FXRateService.get_instance()
    fx_svc.clear_test_rates()
    fx_svc.set_test_rate("USDT", "INR", 84.5)

    engine = PaperTradingEngine(
        initial_capital=100000.0,
        state_key=f"test_section_6_{uuid.uuid4().hex[:8]}",
        log_file=None,
    )
    engine.trades = []
    engine.open_trades = []
    engine.capital = 100000.0

    t1 = PaperTrade(
        id=1, symbol="BTC/USDT", direction="LONG",
        entry_price=100.0, stop_loss=95.0, target=120.0,
        entry_time="2026-11-05T10:00:00+05:30", quantity=2.0, initial_quantity=2.0,
        quote_currency="USDT", base_currency="INR", fx_rate_entry=84.5,
        partial_target=110.0,
    )

    t2 = PaperTrade(
        id=2, symbol="ETH/USDT", direction="SHORT",
        entry_price=100.0, stop_loss=105.0, target=80.0,
        entry_time="2026-11-05T10:05:00+05:30", quantity=3.0, initial_quantity=3.0,
        quote_currency="USDT", base_currency="INR", fx_rate_entry=84.5,
    )

    engine.open_trades = [t1]
    heat_1 = engine.get_portfolio_heat_pct()
    assert round(heat_1, 6) == 0.00845

    engine.open_trades = [t1, t2]
    heat_combined = engine.get_portfolio_heat_pct()
    assert round(heat_combined, 6) == 0.021125

    # Projected heat adding LONG USDT qty 1, entry 100, stop 95
    proj_heat = engine._projected_portfolio_heat_pct(entry=100.0, stop_loss=95.0, qty=1.0, fx_rate=84.5)
    assert round(proj_heat, 6) == 0.02535

    # Closure: Leg 1 partial close qty 1 at 110
    engine.trades = [t1, t2]
    res_partial = engine._maybe_take_partial_profit(t1, high=111.0, low=100.0, atr=1.0)
    assert res_partial is True
    assert t1.quantity == 1.0
    assert t1.realized_pnl_native == 10.0
    assert t1.realized_pnl == 845.0
    assert engine.capital == 100845.0

    # Closure: Leg 2 close remaining qty 1 at 105
    engine._close_trade(t1, exit_price=105.0, status="CLOSED_TP")
    # Independent per-leg fee math: 10 bps/side on leg1 (100+110)*1*84.5 + leg2 (100+105)*1*84.5
    fee_leg1_inr = round(((100.0 + 110.0) * 1.0 * 0.001) * 84.5, 2)
    fee_leg2_inr = round(((100.0 + 105.0) * 1.0 * 0.001) * 84.5, 2)
    expected_total_fee = round(fee_leg1_inr + fee_leg2_inr, 2)
    assert t1.total_pnl_native == 15.0
    assert t1.total_pnl == 1267.50
    assert round(t1.estimated_costs, 2) == expected_total_fee
    assert t1.fees_posted_to_capital is True
    assert engine.capital == round(101267.50 - expected_total_fee, 2)

    # Idempotency check: repeated close attempt does not double book
    engine._close_trade(t1, exit_price=105.0, status="CLOSED_TP")
    assert engine.capital == round(101267.50 - expected_total_fee, 2)
