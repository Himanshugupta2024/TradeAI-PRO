"""Backtester package exports (lazy PEP 562 to prevent cold circular imports)."""
from __future__ import annotations

from importlib import import_module

_EXPORTS = {
    "Backtester": ("agents.backtester.engine", "Backtester"),
    "BacktestResult": ("agents.backtester.engine", "BacktestResult"),
    "TradeResult": ("agents.backtester.engine", "TradeResult"),
    "run_walk_forward": ("agents.backtester.walk_forward", "run_walk_forward"),
    "generate_windows": ("agents.backtester.walk_forward", "generate_windows"),
    "DELIVERY": ("agents.backtester.costs", "DELIVERY"),
    "INTRADAY": ("agents.backtester.costs", "INTRADAY"),
    "PROFILES": ("agents.backtester.costs", "PROFILES"),
    "CostModel": ("agents.backtester.costs", "CostModel"),
    "CostProfile": ("agents.backtester.costs", "CostProfile"),
    "FlatCostModel": ("agents.backtester.costs", "FlatCostModel"),
    "get_profile": ("agents.backtester.costs", "get_profile"),
    "PortfolioBacktester": ("agents.backtester.portfolio", "PortfolioBacktester"),
    "PortfolioResult": ("agents.backtester.portfolio", "PortfolioResult"),
    "PortfolioTrade": ("agents.backtester.portfolio", "PortfolioTrade"),
    "portfolio_trades_from_backtest": ("agents.backtester.portfolio", "portfolio_trades_from_backtest"),
}

__all__ = list(_EXPORTS.keys())


def __getattr__(name: str):
    if name in _EXPORTS:
        mod_name, attr_name = _EXPORTS[name]
        val = getattr(import_module(mod_name), attr_name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
