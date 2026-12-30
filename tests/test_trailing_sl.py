"""
Tests for Trailing Stop-Loss Manager.
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from agents.execution.trailing_sl import TrailingStopManager, TrailingState


class TestTrailingStopManager:
    def _manager(self):
        return TrailingStopManager(trailing_atr_mult=2.0, breakeven_atr_threshold=1.0)

    def test_register_and_get(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="BUY", entry=100, sl=95, atr=5)
        sl = tsm.get_sl(1)
        assert sl == 95  # Initial SL unchanged

    def test_sl_tightens_on_price_increase_buy(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="BUY", entry=100, sl=90, atr=5)

        # Price moves up significantly
        new_sl = tsm.update(1, "BUY", current_high=120, current_low=115, atr=5)
        # Trailing SL = 120 - (2.0 * 5) = 110 — should be tighter than 90
        assert new_sl is not None
        assert new_sl > 90

    def test_sl_never_loosens_buy(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="BUY", entry=100, sl=90, atr=5)

        # Price goes up
        sl1 = tsm.update(1, "BUY", current_high=120, current_low=115, atr=5)
        # Price comes back down
        sl2 = tsm.update(1, "BUY", current_high=105, current_low=100, atr=5)

        # SL should never decrease
        assert sl2 >= sl1

    def test_sl_tightens_on_price_decrease_sell(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="SELL", entry=100, sl=110, atr=5)

        # Price moves down significantly
        new_sl = tsm.update(1, "SELL", current_high=85, current_low=80, atr=5)
        # Trailing SL = 80 + (2.0 * 5) = 90 — should be tighter than 110
        assert new_sl is not None
        assert new_sl < 110

    def test_sl_never_loosens_sell(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="SELL", entry=100, sl=110, atr=5)

        sl1 = tsm.update(1, "SELL", current_high=85, current_low=80, atr=5)
        sl2 = tsm.update(1, "SELL", current_high=105, current_low=100, atr=5)

        assert sl2 <= sl1

    def test_remove_trade(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="BUY", entry=100, sl=90, atr=5)
        tsm.remove(1)
        assert tsm.get_sl(1) is None

    def test_unregistered_trade_returns_none(self):
        tsm = self._manager()
        result = tsm.update(999, "BUY", current_high=100, current_low=90, atr=5)
        assert result is None

    def test_multiple_trades_independent(self):
        tsm = self._manager()
        tsm.register(trade_id=1, direction="BUY", entry=100, sl=90, atr=5)
        tsm.register(trade_id=2, direction="SELL", entry=200, sl=210, atr=10)

        tsm.update(1, "BUY", current_high=120, current_low=115, atr=5)
        tsm.update(2, "SELL", current_high=185, current_low=180, atr=10)

        sl1 = tsm.get_sl(1)
        sl2 = tsm.get_sl(2)

        assert sl1 > 90   # BUY tightened
        assert sl2 < 210  # SELL tightened

    def test_no_premature_tightening_before_breakeven_long_and_short(self):
        """Replicates live #263 (MFE=0) and #256 (MFE=0.15R): wider SL stays intact until >= 1 ATR profit."""
        tsm = self._manager()
        # LONG: entry 100, wide SL 90 (10 pts = 3.33 ATR), atr=3 -> 2*ATR=6 would choke to 94 on tick 1 without BE gate!
        tsm.register(trade_id=10, direction="LONG", entry=100.0, sl=90.0, atr=3.0)
        assert tsm.update(10, "LONG", current_high=100.0, current_low=99.5, atr=3.0) == 90.0
        assert tsm.update(10, "LONG", current_high=101.5, current_low=99.0, atr=3.0) == 90.0  # +0.5 ATR < 1.0
        # Once profit >= 1.0 ATR (103.5), BE triggers and SL tightens to >= 100.0
        assert tsm.update(10, "LONG", current_high=103.5, current_low=101.0, atr=3.0) >= 100.0

        # SHORT: entry 150, wide SL 160, atr=3 -> MFE=0.15R must NOT tighten to 156
        tsm.register(trade_id=11, direction="SHORT", entry=150.0, sl=160.0, atr=3.0)
        assert tsm.update(11, "SHORT", current_high=151.0, current_low=148.5, atr=3.0) == 160.0
        assert tsm.update(11, "SHORT", current_high=149.0, current_low=146.5, atr=3.0) <= 150.0

    def test_was_stop_trailed_distinguishes_closed_sl_vs_closed_trail(self):
        from types import SimpleNamespace
        from agents.execution.paper_trading import PaperTradingEngine

        unmoved_long = SimpleNamespace(direction="LONG", initial_stop_loss=1075.6, stop_raw=1075.6, stop_loss=1075.6)
        moved_long = SimpleNamespace(direction="LONG", initial_stop_loss=1075.6, stop_raw=1075.6, stop_loss=1080.0)
        unmoved_short = SimpleNamespace(direction="SHORT", initial_stop_loss=151.1, stop_raw=151.1, stop_loss=151.1)
        moved_short = SimpleNamespace(direction="SHORT", initial_stop_loss=151.1, stop_raw=151.1, stop_loss=149.99)
        assert PaperTradingEngine._was_stop_trailed(unmoved_long) is False
        assert PaperTradingEngine._was_stop_trailed(moved_long) is True
        assert PaperTradingEngine._was_stop_trailed(unmoved_short) is False
        assert PaperTradingEngine._was_stop_trailed(moved_short) is True


def test_trailing_sl_tighten_short_and_clamp_before_target(monkeypatch):
    """tighten_to must work for SHORT and trailing SL must never cross target."""
    import uuid
    from agents.execution import trailing_sl

    monkeypatch.setattr(trailing_sl, "get_runtime_state", lambda _k: None)
    monkeypatch.setattr(trailing_sl, "set_runtime_state", lambda _k, _v: True)
    mgr = trailing_sl.TrailingStopManager(state_file=f"test_trail_{uuid.uuid4().hex[:8]}.json")
    mgr._states.clear()

    # SHORT trade: entry 100, SL 105, TP 90
    mgr.register(trade_id=901, direction="SHORT", entry=100.0, sl=105.0, atr=2.0)
    mgr.tighten_to(901, 99.0, direction="SHORT")
    assert mgr.get_sl(901) == 99.0
    # Looser SL (higher for SHORT) must be ignored
    mgr.tighten_to(901, 102.0, direction="SHORT")
    assert mgr.get_sl(901) == 99.0

    # Even on extreme favorable move for SHORT (low=70), SL must never trail below target (90)
    new_sl = mgr.update(trade_id=901, direction="SHORT", current_high=95.0, current_low=70.0, atr=2.0, target=90.0)
    assert new_sl > 90.0

    # LONG trade: entry 100, SL 95, TP 110 — SL must never trail above target (110)
    mgr.register(trade_id=902, direction="LONG", entry=100.0, sl=95.0, atr=2.0)
    new_long_sl = mgr.update(trade_id=902, direction="LONG", current_high=150.0, current_low=100.0, atr=2.0, target=110.0)
    assert new_long_sl < 110.0
