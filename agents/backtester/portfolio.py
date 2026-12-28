"""
Multi-Asset Portfolio-Level Backtesting Engine (Strict Paper-Only, INR Base).

Replays candidate trades across NSE, Crypto, Forex, Gold/Silver/Commodities,
and Index Futures chronologically through one shared INR account:
  - One INR cash balance shared across all markets
  - Strict Decimal INR conversion via `agents.execution.currency.quantize_inr`
    (never defaults missing FX rate for non-INR pairs to 1.0)
  - Risk-based position sizing with `max_positions=5` default (matching AGENTS.md)
  - Optional correlation / FUSED-regime exposure guard via `risk_xray.py`
  - Combined fees + spread/slippage + funding accounting
  - JSON-safe `profit_factor=None` when zero losing trades (never `inf`)
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional

import numpy as np
import pandas as pd

from agents.backtester.costs import CostModel, get_profile
from agents.execution.contract_specs import quantize_qty_to_step
from agents.execution.currency import quantize_inr, to_decimal


@dataclass
class PortfolioTrade:
    """A candidate round trip, usually produced by a per-symbol backtest."""

    symbol: str
    direction: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry_price: float
    exit_price: float
    stop_loss: float
    sector: str = "UNKNOWN"
    exit_reason: str = ""
    # Multi-asset V2 optional fields (backward compatible)
    market: str = "NSE_EQUITY"
    quote_currency: str = "INR"
    fx_rate_to_inr: Optional[float] = None  # None on non-INR => skip honestly
    qty_step: float = 1.0
    fees_inr_override: Optional[float] = None
    spread_slip_inr: float = 0.0
    funding_inr: float = 0.0
    gross_r: float = 0.0
    cost_r: float = 0.0
    net_r: float = 0.0

    @property
    def is_long(self) -> bool:
        return str(self.direction).upper() == "LONG"


@dataclass
class PortfolioResult:
    initial_capital: float = 0.0
    final_equity: float = 0.0
    total_return_pct: float = 0.0
    cagr_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    sharpe: float = 0.0
    sortino: Optional[float] = None
    calmar: Optional[float] = None
    profit_factor: float = 0.0
    profit_factor_exact: Optional[float] = None
    pf_note: str = ""
    win_rate: float = 0.0
    expectancy_inr: float = 0.0
    total_candidates: int = 0
    taken_trades: int = 0
    skipped_max_positions: int = 0
    skipped_sector_cap: int = 0
    skipped_capital: int = 0
    skipped_already_open: int = 0
    skipped_missing_fx: int = 0
    skipped_corr_regime: int = 0
    skipped_open_risk_cap: int = 0
    skipped_circuit_breaker: int = 0
    total_fees_inr: float = 0.0
    total_spread_slip_inr: float = 0.0
    total_funding_inr: float = 0.0
    avg_exposure_pct: float = 0.0
    avg_open_positions: float = 0.0
    correlation_regime: dict = field(default_factory=dict)
    by_market: dict = field(default_factory=dict)
    monthly_returns_inr: dict = field(default_factory=dict)
    equity_curve: list = field(default_factory=list)
    dd_curve: list = field(default_factory=list)
    trades: list = field(default_factory=list)
    cost_model: dict = field(default_factory=dict)

    def summary(self) -> str:
        pf_txt = f"{self.profit_factor_exact:.2f}" if self.profit_factor_exact is not None else "N/A"
        skipped = (
            self.skipped_max_positions
            + self.skipped_sector_cap
            + self.skipped_capital
            + self.skipped_already_open
            + self.skipped_missing_fx
            + self.skipped_corr_regime
            + self.skipped_open_risk_cap
            + self.skipped_circuit_breaker
        )
        return (
            f"\n{'=' * 56}\n"
            f"  PORTFOLIO BACKTEST (INR BASE · PAPER ONLY)\n"
            f"{'=' * 56}\n"
            f"  Candidates       : {self.total_candidates}\n"
            f"  Taken / skipped  : {self.taken_trades} / {skipped}\n"
            f"  Final equity     : ₹{self.final_equity:,.0f}\n"
            f"  Total return     : {self.total_return_pct:+.2f}%\n"
            f"  CAGR             : {self.cagr_pct:+.2f}%\n"
            f"  Max drawdown     : {self.max_drawdown_pct:.1f}%\n"
            f"  Sharpe           : {self.sharpe:.2f}\n"
            f"  Win rate         : {self.win_rate:.1f}%\n"
            f"  Profit factor    : {pf_txt}\n"
            f"  Avg exposure     : {self.avg_exposure_pct:.1f}%\n"
            f"  Fees/Slip/Fund   : ₹{self.total_fees_inr:.0f} / ₹{self.total_spread_slip_inr:.0f} / ₹{self.total_funding_inr:.0f}\n"
            f"{'=' * 56}\n"
        )


class PortfolioBacktester:
    """Replay single- or multi-asset candidate trades through one shared INR account."""

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        max_positions: int = 5,
        risk_per_trade_pct: float = 0.75,
        max_position_pct: float = 20.0,
        sector_cap_pct: float = 35.0,
        max_total_open_risk_pct: float = 3.0,
        max_consecutive_losses: int = 0,  # 0 disables CB for legacy unit tests; set 3 in live-parity API runs
        cost_model: Optional[CostModel] = None,
        cost_profile: str = "delivery",
        asset_returns_df: Optional[pd.DataFrame] = None,
        block_on_fused_regime: bool = False,
        fused_max_positions: int = 2,
    ):
        self.initial_capital = float(initial_capital)
        self.max_positions = max(1, int(max_positions))
        self.risk_per_trade_pct = float(risk_per_trade_pct) / 100.0
        self.max_position_pct = float(max_position_pct) / 100.0
        self.sector_cap_pct = float(sector_cap_pct) / 100.0
        self.max_total_open_risk_pct = float(max_total_open_risk_pct) / 100.0
        self.max_consecutive_losses = max(0, int(max_consecutive_losses))
        self.cost_model = cost_model or CostModel(get_profile(cost_profile))
        self.asset_returns_df = asset_returns_df
        self.block_on_fused_regime = bool(block_on_fused_regime)
        self.fused_max_positions = max(1, int(fused_max_positions))

    @staticmethod
    def _resolve_fx_rate(trade: PortfolioTrade) -> Optional[float]:
        curr = str(trade.quote_currency or "INR").strip().upper()
        if curr == "INR":
            return 1.0
        if trade.fx_rate_to_inr is not None and float(trade.fx_rate_to_inr) > 0:
            return float(trade.fx_rate_to_inr)
        return None  # Honest skip: never assume 1.0 for USD/USDT/JPY quotes

    def run(self, trades: Iterable[PortfolioTrade]) -> PortfolioResult:
        corr_info: Dict[str, Any] = {"available": False, "state": "UNAVAILABLE"}
        if self.asset_returns_df is not None and not self.asset_returns_df.empty and self.asset_returns_df.shape[1] >= 2:
            try:
                from agents.analytics.risk_xray import compute_correlation_regime
                corr_info = compute_correlation_regime(self.asset_returns_df)
            except Exception:
                corr_info = {"available": False, "state": "UNAVAILABLE"}

        result = PortfolioResult(
            initial_capital=self.initial_capital,
            final_equity=self.initial_capital,
            cost_model=dict(self.cost_model.summary()),
            correlation_regime=corr_info,
        )

        valid = [t for t in trades if self._is_valid(t)]
        result.total_candidates = len(valid)
        if not valid:
            return result

        events = []
        for idx, trade in enumerate(valid):
            events.append((pd.Timestamp(trade.entry_time), 1, idx))
            events.append((pd.Timestamp(trade.exit_time), 0, idx))
        events.sort(key=lambda item: (item[0], item[1]))

        cash = float(quantize_inr(self.initial_capital))
        open_positions: dict[str, dict] = {}
        equity_points: list[tuple[pd.Timestamp, float]] = [(events[0][0], cash)]
        exposure_samples: list[float] = []
        pos_count_samples: list[int] = []
        closed_net: list[float] = []
        wins = 0
        consec_losses = 0
        daily_losses_key = None
        market_buckets: dict[str, list[float]] = defaultdict(list)
        monthly_inr: dict[str, float] = defaultdict(float)

        def reserved() -> float:
            return sum(p["notional_inr"] for p in open_positions.values())

        def open_risk_inr() -> float:
            return sum(p["risk_inr"] for p in open_positions.values())

        def equity() -> float:
            return cash + reserved()

        eff_max_pos = (
            min(self.max_positions, self.fused_max_positions)
            if (self.block_on_fused_regime and corr_info.get("state") == "FUSED")
            else self.max_positions
        )

        for timestamp, kind, idx in events:
            trade = valid[idx]

            if kind == 0:  # exit
                position = open_positions.pop(trade.symbol, None)
                if position is None:
                    continue
                fx = position["fx"]
                qty = position["qty"]
                entry_notional_inr = position["notional_inr"]
                exit_notional_inr = float(quantize_inr(abs(float(trade.exit_price)) * qty * fx))
                gross_dec = (
                    to_decimal(exit_notional_inr) - to_decimal(entry_notional_inr)
                    if trade.is_long
                    else to_decimal(entry_notional_inr) - to_decimal(exit_notional_inr)
                )
                gross = float(quantize_inr(gross_dec))

                if trade.fees_inr_override is not None:
                    fee_cost = float(quantize_inr(max(0.0, float(trade.fees_inr_override))))
                else:
                    fee_cost = float(quantize_inr(self.cost_model.trade_cost(entry_notional_inr, exit_notional_inr, trade.direction)))
                fund_cost = float(quantize_inr(float(trade.funding_inr or 0.0)))
                ss_cost = float(quantize_inr(float(trade.spread_slip_inr or 0.0)))
                net = float(quantize_inr(to_decimal(gross) - to_decimal(fee_cost) - to_decimal(fund_cost)))

                if trade.is_long:
                    cash += exit_notional_inr
                else:
                    cash += (2.0 * entry_notional_inr) - exit_notional_inr
                cash -= (fee_cost + fund_cost)

                result.total_fees_inr = round(result.total_fees_inr + fee_cost, 2)
                result.total_spread_slip_inr = round(result.total_spread_slip_inr + ss_cost, 2)
                result.total_funding_inr = round(result.total_funding_inr + fund_cost, 2)

                closed_net.append(net)
                market_buckets[str(trade.market or "NSE_EQUITY")].append(net)
                m_key = timestamp.strftime("%Y-%m") if hasattr(timestamp, "strftime") else str(timestamp)[:7]
                monthly_inr[m_key] += net

                if net > 0:
                    wins += 1
                    consec_losses = 0
                else:
                    consec_losses += 1
                    daily_losses_key = timestamp.date() if hasattr(timestamp, "date") else None

                result.trades.append(
                    {
                        "symbol": trade.symbol,
                        "market": trade.market,
                        "direction": trade.direction,
                        "sector": trade.sector,
                        "quote_currency": trade.quote_currency,
                        "fx_rate_to_inr": fx,
                        "entry_time": trade.entry_time,
                        "exit_time": trade.exit_time,
                        "shares": qty,
                        "entry_price": float(trade.entry_price),
                        "exit_price": float(trade.exit_price),
                        "gross_pnl": gross,
                        "costs": round(fee_cost + fund_cost, 2),
                        "fees_inr": fee_cost,
                        "spread_slip_inr": ss_cost,
                        "funding_inr": fund_cost,
                        "net_pnl": net,
                        "exit_reason": trade.exit_reason,
                    }
                )
                eq_now = equity()
                equity_points.append((timestamp, eq_now))
                exposure_samples.append(0.0 if eq_now <= 0 else reserved() / eq_now)
                pos_count_samples.append(len(open_positions))
                continue

            # Reset consecutive loss breaker on next calendar day
            if self.max_consecutive_losses > 0 and daily_losses_key is not None and hasattr(timestamp, "date"):
                if timestamp.date() != daily_losses_key:
                    consec_losses = 0
                    daily_losses_key = None

            # entry guards
            if trade.symbol in open_positions:
                result.skipped_already_open += 1
                continue
            if self.max_consecutive_losses > 0 and consec_losses >= self.max_consecutive_losses:
                result.skipped_circuit_breaker += 1
                continue
            if len(open_positions) >= eff_max_pos:
                if eff_max_pos < self.max_positions:
                    result.skipped_corr_regime += 1
                else:
                    result.skipped_max_positions += 1
                continue

            fx = self._resolve_fx_rate(trade)
            if fx is None:
                result.skipped_missing_fx += 1
                continue

            entry_price = float(trade.entry_price)
            stop = float(trade.stop_loss)
            if entry_price <= 0 or not np.isfinite(entry_price):
                result.skipped_capital += 1
                continue

            eq = equity()
            entry_inr = entry_price * fx
            risk_per_unit_inr = abs(entry_price - stop) * fx
            if risk_per_unit_inr <= 0:
                risk_per_unit_inr = entry_inr * 0.005

            max_risk_budget = eq * self.risk_per_trade_pct
            rem_open_risk = max(0.0, eq * self.max_total_open_risk_pct - open_risk_inr())
            if self.max_total_open_risk_pct > 0 and rem_open_risk <= 0:
                result.skipped_open_risk_cap += 1
                continue
            eff_risk_budget = min(max_risk_budget, rem_open_risk) if self.max_total_open_risk_pct > 0 else max_risk_budget

            raw_qty = min(
                eff_risk_budget / risk_per_unit_inr,
                (eq * self.max_position_pct) / entry_inr,
                cash / entry_inr,
            )
            step = max(1e-8, float(trade.qty_step or 1.0))
            if step >= 1.0:
                qty = float(int(raw_qty))
            else:
                qty = float(quantize_qty_to_step(raw_qty, to_decimal(step)))
            if qty <= 0 or (qty * entry_inr) < 1.0:
                result.skipped_capital += 1
                continue

            notional_inr = float(quantize_inr(qty * entry_inr))
            sector_notional = sum(
                p["notional_inr"] for p in open_positions.values() if p["sector"] == trade.sector
            )
            if sector_notional + notional_inr > eq * self.sector_cap_pct:
                result.skipped_sector_cap += 1
                continue

            cash -= notional_inr
            open_positions[trade.symbol] = {
                "qty": qty,
                "notional_inr": notional_inr,
                "risk_inr": qty * risk_per_unit_inr,
                "sector": trade.sector,
                "direction": trade.direction,
                "fx": fx,
            }
            result.taken_trades += 1
            exposure_samples.append(0.0 if eq <= 0 else reserved() / eq)
            pos_count_samples.append(len(open_positions))

        result.final_equity = float(quantize_inr(equity()))
        result.total_return_pct = round(
            ((result.final_equity - self.initial_capital) / self.initial_capital) * 100.0, 2
        )
        result.equity_curve = [(ts.isoformat(), round(value, 2)) for ts, value in equity_points]
        result.monthly_returns_inr = {k: round(v, 2) for k, v in sorted(monthly_inr.items())}
        result.by_market = {
            mkt: {
                "trades": len(vals),
                "net_pnl_inr": round(sum(vals), 2),
                "win_rate_pct": round(sum(1 for x in vals if x > 0) / len(vals) * 100.0, 1) if vals else 0.0,
            }
            for mkt, vals in sorted(market_buckets.items())
        }

        self._compute_metrics(result, closed_net, wins, equity_points, exposure_samples, pos_count_samples)
        return result

    @staticmethod
    def _is_valid(trade: PortfolioTrade) -> bool:
        try:
            if pd.isna(trade.entry_time) or pd.isna(trade.exit_time):
                return False
            if pd.Timestamp(trade.exit_time) < pd.Timestamp(trade.entry_time):
                return False
            if not np.isfinite(float(trade.entry_price)) or float(trade.entry_price) <= 0:
                return False
            if not np.isfinite(float(trade.exit_price)) or float(trade.exit_price) <= 0:
                return False
            return True
        except (TypeError, ValueError):
            return False

    def _compute_metrics(
        self,
        result: PortfolioResult,
        closed_net: list[float],
        wins: int,
        equity_points: list[tuple[pd.Timestamp, float]],
        exposure_samples: list[float],
        pos_count_samples: list[int],
    ) -> None:
        if closed_net:
            result.win_rate = round((wins / len(closed_net)) * 100.0, 1)
            result.expectancy_inr = round(sum(closed_net) / len(closed_net), 2)

        gross_profit = sum(p for p in closed_net if p > 0)
        gross_loss = abs(sum(p for p in closed_net if p <= 0))
        if gross_loss > 0:
            pf_val = round(gross_profit / gross_loss, 2)
            result.profit_factor = pf_val
            result.profit_factor_exact = pf_val
            result.pf_note = "COMPUTED"
        else:
            result.profit_factor = 0.0
            result.profit_factor_exact = None
            result.pf_note = "NO_LOSSES" if gross_profit > 0 else "NO_PNL"

        if exposure_samples:
            result.avg_exposure_pct = round(float(np.mean(exposure_samples)) * 100.0, 1)
        if pos_count_samples:
            result.avg_open_positions = round(float(np.mean(pos_count_samples)), 2)

        if len(equity_points) >= 2:
            values = np.array([v for _, v in equity_points], dtype=float)
            peak = np.maximum.accumulate(values)
            drawdown = (peak - values) / np.where(peak > 0, peak, 1.0)
            result.max_drawdown_pct = round(float(drawdown.max()) * 100.0, 2)
            result.dd_curve = [round(float(d) * 100.0, 2) for d in drawdown]

            series = pd.Series(
                values,
                index=pd.DatetimeIndex([ts for ts, _ in equity_points]),
            )
            daily = series.resample("1D").last().dropna()
            if len(daily) > 2:
                returns = daily.pct_change().dropna()
                std = returns.std(ddof=1)
                if std and std > 0:
                    result.sharpe = round(float(returns.mean() / std * np.sqrt(252)), 2)
                down = returns[returns < 0]
                if len(down) >= 2:
                    d_std = float(np.sqrt(np.mean(down ** 2)))
                    if d_std > 0:
                        result.sortino = round(float(returns.mean() / d_std * np.sqrt(252)), 2)

        if equity_points:
            start = equity_points[0][0]
            end = equity_points[-1][0]
            days = max((end - start).days, 1)
            years = max(days / 365.25, 1.0 / 365.25)
            if self.initial_capital > 0 and result.final_equity > 0:
                result.cagr_pct = round(
                    ((result.final_equity / self.initial_capital) ** (1.0 / years) - 1.0) * 100.0,
                    2,
                )
        if result.max_drawdown_pct > 0:
            result.calmar = round(result.cagr_pct / result.max_drawdown_pct, 2)


def portfolio_trades_from_backtest(
    symbol: str,
    backtest_result,
    sector: str = "UNKNOWN",
    *,
    market: str = "NSE_EQUITY",
    quote_currency: str = "INR",
    fx_rate_to_inr: Optional[float] = None,
    qty_step: float = 1.0,
) -> list[PortfolioTrade]:
    """Convert one symbol's ``BacktestResult`` into portfolio candidates."""
    trades = []
    for trade in getattr(backtest_result, "trades", []) or []:
        trades.append(
            PortfolioTrade(
                symbol=symbol,
                direction=trade.direction,
                entry_time=trade.entry_time,
                exit_time=trade.exit_time,
                entry_price=float(trade.entry_price),
                exit_price=float(trade.exit_price),
                stop_loss=float(trade.stop_loss),
                sector=sector,
                exit_reason=trade.exit_reason,
                market=market,
                quote_currency=quote_currency,
                fx_rate_to_inr=fx_rate_to_inr,
                qty_step=qty_step,
                gross_r=float(getattr(trade, "gross_r", 0.0)),
                cost_r=float(getattr(trade, "cost_r", 0.0)),
                net_r=float(getattr(trade, "net_r", 0.0)),
            )
        )
    return trades
