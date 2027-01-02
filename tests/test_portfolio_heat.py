"""Risk hardening tests: portfolio heat, correlation sizing, and circuit breaker."""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.execution.paper_trading import PaperTradingEngine
from config import settings


def _engine() -> tuple[PaperTradingEngine, str]:
    tf = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
    tf.close()
    return PaperTradingEngine(initial_capital=100000, log_file=tf.name), tf.name


def test_blocks_trade_when_portfolio_heat_exceeds_limit(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    monkeypatch.setattr(settings, "RISK_PER_TRADE_PCT", 0.5)
    monkeypatch.setattr(settings, "MAX_RISK_PER_TRADE_PCT", 0.5)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_HEAT_PCT", 0.008)
    monkeypatch.setattr(settings, "MAX_POSITION_LEVERAGE", 5.0)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_LEVERAGE", 5.0)

    engine, path = _engine()
    try:
        # First trade uses ~0.5% risk and should pass.
        t1 = engine.execute("BTC/USDT", "LONG", 100, 99, 103)
        assert t1 is not None

        # Second equivalent trade would push total projected heat to ~1.0% (> 0.8%) and be blocked.
        t2 = engine.execute("RELIANCE", "LONG", 100, 99, 103)
        assert t2 is None

        assert 0.004 <= engine.get_portfolio_heat_pct() <= 0.006
    finally:
        os.unlink(path)


def test_halves_position_size_for_correlated_open_trade(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    monkeypatch.setattr(settings, "RISK_PER_TRADE_PCT", 0.5)
    monkeypatch.setattr(settings, "MAX_RISK_PER_TRADE_PCT", 0.5)
    monkeypatch.setattr(settings, "CORRELATION_GROUPS", [["BTCUSDT", "ETHUSDT"]])
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_HEAT_PCT", 0.10)
    monkeypatch.setattr(settings, "MAX_POSITION_LEVERAGE", 5.0)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_LEVERAGE", 5.0)

    engine, path = _engine()
    try:
        t1 = engine.execute("BTC/USDT", "LONG", 100, 99, 103)
        assert t1 is not None
        assert t1.quantity > 0

        # Correlated symbol should size down by 50%.
        t2 = engine.execute("ETH/USDT", "LONG", 100, 99, 103)
        assert t2 is not None
        assert t2.quantity == round(t1.quantity * 0.5, 6)
    finally:
        os.unlink(path)


def test_circuit_breaker_blocks_and_can_be_rebased(monkeypatch):
    monkeypatch.setattr(settings, "CIRCUIT_BREAKER_THRESHOLD", 0.12)
    engine, path = _engine()
    try:
        engine.initial_capital = 100000
        engine.capital = 87000  # 13% drawdown (> 12% limit)
        engine._update_circuit_breaker_state()

        # Drawdown > 12% should trip the breaker and block new trades
        trade = engine.execute("TCS", "LONG", 100, 99, 103)
        assert trade is None

        # Admin reset re-bases initial capital to current capital and unblocks
        engine.reset_circuit_breaker(rebase_capital=True)
        assert engine.initial_capital == 87000

        # Now trade should be accepted
        trade = engine.execute("TCS", "LONG", 100, 99, 103)
        assert trade is not None
    finally:
        os.unlink(path)


def test_blocks_second_trade_in_same_sector(monkeypatch):
    monkeypatch.setattr(settings, "SWING_MAX_SECTOR_CONCENTRATION", 1)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_HEAT_PCT", 0.10)
    monkeypatch.setattr(settings, "MAX_POSITION_LEVERAGE", 5.0)
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_LEVERAGE", 5.0)

    engine, path = _engine()
    try:
        # First banking trade (HDFCBANK) should execute
        t1 = engine.execute("HDFCBANK", "LONG", 100, 99, 103)
        assert t1 is not None

        # Second banking trade (ICICIBANK) must be blocked by sector limit
        t2 = engine.execute("ICICIBANK", "LONG", 100, 99, 103)
        assert t2 is None
        assert "Sector concentration limit reached for Banking" in engine.last_rejection_reason

        # Trade from another sector (TCS -> IT) should pass
        t3 = engine.execute("TCS", "LONG", 100, 99, 103)
        assert t3 is not None
    finally:
        os.unlink(path)
