"""
Vectorized Backtesting Engine.

Runs strategy signals through historical data and computes
performance metrics. Supports realistic next-bar execution (look-ahead bias protection),
conservative same-bar stop/target arbitration, transaction cost modeling (slippage,
brokerage, STT/taxes), and sample-size statistical qualification.
"""

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Optional

import numpy as np
import pandas as pd

from config import settings
from agents.backtester.costs import CostModel, FlatCostModel, build_cost_model_for_market, get_profile
from agents.backtester.execution_simulator import (
    compute_funding_cost_r,
    resolve_execution_scenario,
    simulate_order_fill,
)
from agents.backtester.validation_stats import compute_deflated_sharpe, sample_skew_kurt
from agents.execution.contract_specs import resolve_contract_spec


@dataclass
class TradeResult:
    """A single completed trade."""
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    direction: str  # "LONG" or "SHORT"
    entry_price: float
    exit_price: float
    stop_loss: float
    target: float
    pnl: float  # Price points per unit
    pnl_pct: float  # Percentage gain/loss per share
    points_pnl: float = 0.0
    gross_pnl_inr: float = 0.0
    trade_cost_inr: float = 0.0
    net_pnl_inr: float = 0.0
    shares: int = 1
    exit_reason: str = "END_OF_DATA"  # "TARGET", "STOP_LOSS", "END_OF_DATA"
    # Unified V2 execution-aware accounting fields (backward-compatible defaults)
    planned_entry: float = 0.0
    fees_inr: float = 0.0
    spread_slip_inr: float = 0.0
    funding_inr: float = 0.0
    gross_r: float = 0.0
    fee_r: float = 0.0
    spread_slip_r: float = 0.0
    funding_r: float = 0.0
    cost_r: float = 0.0
    net_r: float = 0.0
    mae_r: float = 0.0
    mfe_r: float = 0.0
    bars_held: int = 1
    fill_status: str = "FILLED"


@dataclass
class BacktestResult:
    """Aggregated backtest performance metrics."""
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    total_pnl: float = 0.0  # Legacy points alias for backward compatibility
    total_pnl_pct: float = 0.0  # Legacy alias
    points_pnl: float = 0.0  # Explicit per-share price points
    gross_return_pct: float = 0.0
    estimated_costs_pct: float = 0.0
    net_return_pct: float = 0.0
    per_trade_cost_pct: float = 0.0
    cost_drag_pct: float = 0.0
    stats_available: bool = False
    min_trades_for_stats: int = 20
    net_pnl_inr: float = 0.0
    expectancy_pct: float = 0.0
    max_drawdown: float = 0.0
    max_drawdown_pct: float = 0.0
    profit_factor: float = 0.0
    profit_factor_exact: Optional[float] = None
    pf_note: str = ""
    sharpe_ratio: float = 0.0
    dsr: Optional[float] = None
    overfit_risk: str = "UNKNOWN"
    n_trials: int = 1
    skewness: float = 0.0
    kurtosis: float = 3.0
    moments_basis: str = "GAUSSIAN_FALLBACK"
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_consecutive_losses: int = 0
    sample_status: str = "INSUFFICIENT_SAMPLE"  # "INSUFFICIENT_SAMPLE" (<30) or "VALID"
    sample_badge: str = "0 trades • Insufficient sample"
    execution_scenario: str = "LEGACY"
    cost_assumptions: dict = field(default_factory=dict)
    monthly_returns: dict = field(default_factory=dict)
    equity_curve: list = field(default_factory=list)
    dd_curve: list = field(default_factory=list)
    trades: list[TradeResult] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"\n{'=' * 50}\n"
            f"  BACKTEST RESULTS ({self.sample_badge})\n"
            f"{'=' * 50}\n"
            f"  Total Trades     : {self.total_trades}\n"
            f"  Win Rate         : {self.win_rate:.1f}%\n"
            f"  Points PnL       : {self.points_pnl:+.2f} pts\n"
            f"  Gross Return %   : {self.gross_return_pct:+.2f}%\n"
            f"  Est. Costs %     : {self.estimated_costs_pct:.2f}%\n"
            f"  Net Return %     : {self.net_return_pct:+.2f}%\n"
            f"  Net Cash PnL     : ₹{self.net_pnl_inr:+.2f}\n"
            f"  Expectancy %     : {self.expectancy_pct:+.2f}%\n"
            f"  Max Drawdown     : {self.max_drawdown:.2f} ({self.max_drawdown_pct:.1f}%)\n"
            f"  Profit Factor    : {self.profit_factor:.2f}\n"
            f"  Sharpe Ratio     : {self.sharpe_ratio:.2f}\n"
            f"  Avg Win %        : {self.avg_win:+.2f}%\n"
            f"  Avg Loss %       : {self.avg_loss:+.2f}%\n"
            f"  Max Consec Losses: {self.max_consecutive_losses}\n"
            f"{'=' * 50}\n"
        )


def compute_trade_metrics(
    trades: list[dict[str, Any]],
    *,
    n_trials: int = 1,
    bucket_fn=None,
) -> dict[str, Any]:
    """
    Single authoritative R-multiple performance metric calculator shared by
    Backtest Lab (`evaluate_signal_edge.py`) and Symbol Modal (`Backtester`).
    Never fabricates `inf` or caps Profit Factor arbitrarily.
    """
    n = len(trades)
    if n == 0:
        return {
            "trades": 0, "status": "INSUFFICIENT_SAMPLE", "win_rate_pct": 0.0, "expectancy_r": 0.0,
            "gross_total_r": 0.0, "total_cost_r": 0.0, "total_r": 0.0,
            "avg_cost_r": 0.0, "avg_fee_r": 0.0, "avg_spread_slip_r": 0.0, "avg_funding_r": 0.0,
            "profit_factor": None, "pf_note": "NO_TRADES", "max_dd_r": 0.0, "avg_dd_r": 0.0,
            "sharpe": None, "sortino": None, "calmar": None, "dsr": None, "overfit_risk": "UNKNOWN",
            "n_trials": max(1, int(n_trials)), "skewness": 0.0, "kurtosis": 3.0, "moments_basis": "GAUSSIAN_FALLBACK",
            "avg_hold_bars": 0.0, "max_consec_wins": 0, "max_consec_losses": 0, "exit_dist": {},
            "sl_hit_pct": 0.0, "tp1_hit_pct": 0.0, "tp2_hit_pct": 0.0,
            "avg_time_to_sl": None, "avg_time_to_tp": None, "avg_time_to_tp2": None,
            "avg_mae_r": 0.0, "avg_mfe_r": 0.0,
            "stopped_then_tp_count": 0, "stopped_invalidated_count": 0, "stopped_then_tp_rate_pct": None,
            "by_symbol": {}, "by_regime": {}, "by_timeframe": {},
            "monthly_returns": {}, "equity_curve": [], "dd_curve": [],
        }

    rs = [float(t["net_r"]) for t in trades]
    gross_rs = [float(t.get("gross_r", t["net_r"])) for t in trades]
    cost_rs = [float(t.get("cost_r", gross_rs[i] - rs[i])) for i, t in enumerate(trades)]
    fee_rs = [float(t.get("fee_r", 0.0)) for t in trades]
    ss_rs = [float(t.get("spread_slip_r", 0.0)) for t in trades]
    fund_rs = [float(t.get("funding_r", 0.0)) for t in trades]

    wins = [r for r in rs if r > 0]
    losses = [abs(r) for r in rs if r < 0]
    if losses:
        pf: Optional[float] = round(sum(wins) / sum(losses), 2)
        pf_note = "COMPUTED"
    else:
        pf = None
        pf_note = "NO_LOSSES" if wins else "NO_PNL"

    eq = peak = max_dd = 0.0
    dds: list[float] = []
    cw = cl = mcw = mcl = 0
    exit_dist: dict[str, int] = defaultdict(int)
    sym_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    reg_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tf_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    monthly: dict[str, float] = defaultdict(float)

    sl_times: list[int] = []
    tp1_times: list[int] = []
    tp2_times: list[int] = []
    stopped_then_tp = 0
    stopped_inv = 0

    for t in trades:
        r = float(t["net_r"])
        eq += r
        peak = max(peak, eq)
        dd = peak - eq
        max_dd = max(max_dd, dd)
        dds.append(dd)
        if r > 0:
            cw += 1; cl = 0; mcw = max(mcw, cw)
        else:
            cl += 1; cw = 0; mcl = max(mcl, cl)
        exit_dist[str(t.get("exit_reason", "OTHER"))] += 1
        sym_buckets[str(t.get("symbol", "UNKNOWN"))].append(t)
        reg_buckets[str(t.get("regime", "UNKNOWN"))].append(t)
        tf_buckets[str(t.get("timeframe", "UNKNOWN"))].append(t)
        ts_key = str(t.get("decision_ts") or t.get("entry_time") or "")[:7]
        if len(ts_key) == 7 and ts_key[4] == "-":
            monthly[ts_key] += r
        if t.get("bars_to_sl") is not None:
            sl_times.append(int(t["bars_to_sl"]))
        if t.get("bars_to_tp1") is not None:
            tp1_times.append(int(t["bars_to_tp1"]))
        if t.get("bars_to_tp2") is not None:
            tp2_times.append(int(t["bars_to_tp2"]))
        if t.get("post_sl_outcome") == "STOPPED_OUT_THEN_TARGET_REACHED":
            stopped_then_tp += 1
        elif t.get("post_sl_outcome") == "STOPPED_OUT_AND_TRADE_INVALIDATED":
            stopped_inv += 1

    sl_hits = len(sl_times)
    tp1_hits = len(tp1_times)
    tp2_hits = exit_dist.get("TP2_HIT", 0)
    mean_r = sum(rs) / n
    sd_r = statistics.stdev(rs) if n >= 2 else 0.0
    down_vals = [r for r in rs if r < 0]
    down_sd = math.sqrt(sum(r * r for r in down_vals) / max(1, len(down_vals))) if down_vals else 0.0
    sharpe = (mean_r / sd_r) if sd_r > 0 else 0.0
    sortino = (mean_r / down_sd) if down_sd > 0 else None
    calmar = (eq / max_dd) if max_dd > 0 else None

    moments = sample_skew_kurt(rs)
    dsr_info = compute_deflated_sharpe(
        sharpe,
        n_obs=n,
        n_trials=max(1, int(n_trials)),
        skewness=moments["skewness"],
        kurtosis=moments["kurtosis"],
    )

    eq_pts: list[float] = []
    dd_pts: list[float] = []
    run_eq = run_peak = 0.0
    for r in rs:
        run_eq += r
        run_peak = max(run_peak, run_eq)
        eq_pts.append(round(run_eq, 3))
        dd_pts.append(round(run_peak - run_eq, 3))
    if len(eq_pts) > 120:
        step = len(eq_pts) / 120.0
        idxs = sorted({min(len(eq_pts) - 1, int(i * step)) for i in range(120)} | {len(eq_pts) - 1})
        eq_pts = [eq_pts[i] for i in idxs]
        dd_pts = [dd_pts[i] for i in idxs]

    def _default_bucket(items: list[dict[str, Any]]) -> dict[str, Any]:
        bn = len(items)
        brs = [float(x["net_r"]) for x in items]
        return {
            "trades": bn,
            "win_rate_pct": round(sum(1 for r in brs if r > 0) / bn * 100.0, 1) if bn else 0.0,
            "expectancy_r": round(sum(brs) / bn, 3) if bn else 0.0,
        }

    bfn = bucket_fn or _default_bucket
    return {
        "trades": n,
        "status": "OK" if n >= 30 else "INSUFFICIENT_SAMPLE",
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "expectancy_r": round(mean_r, 3),
        "gross_total_r": round(sum(gross_rs), 2),
        "total_cost_r": round(sum(cost_rs), 2),
        "total_r": round(eq, 2),
        "avg_cost_r": round(sum(cost_rs) / n, 4),
        "avg_fee_r": round(sum(fee_rs) / n, 4),
        "avg_spread_slip_r": round(sum(ss_rs) / n, 4),
        "avg_funding_r": round(sum(fund_rs) / n, 4),
        "profit_factor": pf,
        "pf_note": pf_note,
        "max_dd_r": round(max_dd, 2),
        "avg_dd_r": round(sum(dds) / len(dds), 2),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3) if sortino is not None else None,
        "calmar": round(calmar, 3) if calmar is not None else None,
        "dsr": dsr_info.get("dsr"),
        "overfit_risk": dsr_info.get("overfit_risk"),
        "n_trials": max(1, int(n_trials)),
        "skewness": moments["skewness"],
        "kurtosis": moments["kurtosis"],
        "moments_basis": moments["moments_basis"],
        "avg_hold_bars": round(sum(int(t.get("hold_bars", 1)) for t in trades) / n, 1),
        "max_consec_wins": mcw,
        "max_consec_losses": mcl,
        "exit_dist": dict(exit_dist),
        "sl_hit_pct": round(sl_hits / n * 100.0, 1),
        "tp1_hit_pct": round(tp1_hits / n * 100.0, 1),
        "tp2_hit_pct": round(tp2_hits / n * 100.0, 1),
        "avg_time_to_sl": round(sum(sl_times) / sl_hits, 2) if sl_hits else None,
        "avg_time_to_tp": round(sum(tp1_times) / tp1_hits, 2) if tp1_hits else None,
        "avg_time_to_tp2": round(sum(tp2_times) / len(tp2_times), 2) if tp2_times else None,
        "avg_mae_r": round(sum(float(t.get("mae_r") or 0.0) for t in trades) / n, 3),
        "avg_mfe_r": round(sum(float(t.get("mfe_r") or 0.0) for t in trades) / n, 3),
        "stopped_then_tp_count": stopped_then_tp,
        "stopped_invalidated_count": stopped_inv,
        "stopped_then_tp_rate_pct": round(stopped_then_tp / sl_hits * 100.0, 1) if sl_hits else None,
        "by_symbol": {k: bfn(v) for k, v in sorted(sym_buckets.items())},
        "by_regime": {k: bfn(v) for k, v in sorted(reg_buckets.items())},
        "by_timeframe": {k: bfn(v) for k, v in sorted(tf_buckets.items())},
        "monthly_returns": {k: round(v, 3) for k, v in sorted(monthly.items())},
        "equity_curve": eq_pts,
        "dd_curve": dd_pts,
    }


class Backtester:
    """
    Unified backtester with conservative execution, realistic transaction costs,
    optional ContractSpec scenario fills (`OPTIMISTIC` / `BASE` / `STRESS`),
    and look-ahead bias prevention.
    """

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        slippage_pct: Optional[float] = None,
        cost_bps: Optional[float] = None,
        risk_per_trade_pct: float = 2.0,
        min_sample_size: int = 30,
        max_consecutive_losses: int = settings.MAX_CONSECUTIVE_LOSSES,
        daily_loss_limit_pct: float = settings.DAILY_LOSS_LIMIT_PCT,
        cost_profile: str = "delivery",
        cost_model: Optional[CostModel] = None,
        execution_scenario: Optional[str] = None,
        symbol: str = "",
        market: str = "NSE_EQUITY",
        n_trials: int = 1,
    ):
        self.initial_capital = initial_capital
        self.symbol = str(symbol or "")
        self.market = str(market or "NSE_EQUITY").upper()
        self.n_trials = max(1, int(n_trials or 1))
        self.execution_scenario = (
            resolve_execution_scenario(execution_scenario).name if execution_scenario else None
        )
        self.contract_spec = resolve_contract_spec(self.symbol, market_hint=self.market) if self.execution_scenario else None
        self.cost_provenance: dict[str, Any] = {}

        if self.execution_scenario and cost_model is None:
            built_model, prov = build_cost_model_for_market(
                self.symbol,
                self.market,
                scenario=self.execution_scenario,
                cost_profile=cost_profile,
                cost_bps_override=cost_bps,
            )
            self.cost_model = built_model
            self.cost_provenance = prov
            profile_slip_pct = built_model.slippage_pct * 100.0
        else:
            profile = get_profile(cost_profile)
            if cost_model is not None:
                self.cost_model = cost_model
                profile_slip_pct = cost_model.slippage_pct * 100.0
            elif cost_bps is not None:
                self.cost_model = FlatCostModel(cost_bps)
                profile_slip_pct = 0.05
            else:
                self.cost_model = CostModel(profile)
                profile_slip_pct = profile.slippage_bps_per_side / 100.0

        slip_pct = profile_slip_pct if slippage_pct is None else slippage_pct
        self.slippage_pct = slip_pct / 100.0  # percent → decimal
        self.cost_bps = self.cost_model.profile.roundtrip_bps()
        self.cost_pct = self.cost_bps / 10_000.0
        self.risk_per_trade_pct = risk_per_trade_pct / 100.0
        self.min_sample_size = min_sample_size
        self.max_consecutive_losses = max_consecutive_losses
        self.daily_loss_limit_pct = daily_loss_limit_pct / 100.0

    @staticmethod
    def _resolve_exit_price(
        open_px: float,
        level: float,
        direction: str,
        is_stop: bool,
        slippage_pct: float,
    ) -> float:
        """Apply realistic opening-gap fill semantics + adverse slippage."""
        if direction == "LONG":
            base = min(open_px, level) if is_stop else max(open_px, level)
            return base * (1 - slippage_pct)
        base = max(open_px, level) if is_stop else min(open_px, level)
        return base * (1 + slippage_pct)

    def _record_closed_trade(
        self,
        *,
        trades: list[TradeResult],
        entry_time,
        exit_time,
        direction: str,
        entry_price: float,
        exit_price: float,
        sl: float,
        tp: float,
        shares: int,
        exit_reason: str,
        planned_entry: float = 0.0,
        raw_exit_price: float = 0.0,
        mae_price: float = 0.0,
        mfe_price: float = 0.0,
        bars_held: int = 1,
        fill_status: str = "FILLED",
    ) -> float:
        pts = (exit_price - entry_price) if direction == "LONG" else (entry_price - exit_price)
        pnl_pct = (pts / entry_price) * 100.0 if entry_price else 0.0
        gross_inr = pts * shares
        costs_inr = self.cost_model.trade_cost(entry_price * shares, exit_price * shares, direction)
        net_inr = gross_inr - costs_inr
        p_in = planned_entry if planned_entry > 0 else entry_price
        p_out = raw_exit_price if raw_exit_price > 0 else exit_price
        risk = max(abs(p_in - sl), p_in * 0.0025, 1e-8)
        raw_pts = (p_out - p_in) if direction == "LONG" else (p_in - p_out)
        spread_slip_inr = (raw_pts - pts) * shares
        gross_r = raw_pts / risk
        fee_r = (costs_inr / max(shares, 1)) / risk
        spread_slip_r = (raw_pts - pts) / risk
        funding_r = 0.0
        if self.contract_spec is not None and self.contract_spec.funding_interval_hours > 0:
            funding_r, _ = compute_funding_cost_r(
                direction=direction,
                entry_fill=entry_price,
                risk=risk,
                hold_hours=0.0,
                funding_interval_hours=self.contract_spec.funding_interval_hours,
                funding_rate_per_interval=None,
            )
        cost_r = fee_r + spread_slip_r + funding_r
        net_r = gross_r - cost_r
        trades.append(TradeResult(
            entry_time=entry_time,
            exit_time=exit_time,
            direction=direction,
            entry_price=entry_price,
            exit_price=exit_price,
            stop_loss=sl,
            target=tp,
            pnl=pts,
            pnl_pct=pnl_pct,
            points_pnl=pts,
            gross_pnl_inr=gross_inr,
            trade_cost_inr=costs_inr,
            net_pnl_inr=net_inr,
            shares=shares,
            exit_reason=exit_reason,
            planned_entry=p_in,
            fees_inr=costs_inr,
            spread_slip_inr=spread_slip_inr,
            funding_inr=0.0,
            gross_r=gross_r,
            fee_r=fee_r,
            spread_slip_r=spread_slip_r,
            funding_r=funding_r,
            cost_r=cost_r,
            net_r=net_r,
            mae_r=round(mae_price / risk, 4) if mae_price > 0 else 0.0,
            mfe_r=round(mfe_price / risk, 4) if mfe_price > 0 else 0.0,
            bars_held=max(1, int(bars_held)),
            fill_status=fill_status,
        ))
        return net_inr

    def run(self, df: pd.DataFrame) -> BacktestResult:
        """
        Run backtest on a DataFrame that has signal columns.

        Expected columns:
            - timestamp, open, high, low, close, volume
            - signal: "LONG", "SHORT", or "HOLD" / NaN
            - stop_loss: price level
            - target: price level

        Execution Model:
            - Next-bar execution: If signal is generated at bar i close, order executes
              at bar i+1 OPEN price + slippage. Prevents look-ahead close bias.
            - Conservative same-bar TP/SL: If a bar's High touches TP and Low touches SL,
              STOP LOSS is assumed hit first.
            - Realistic costs: Slippage on entry & exit + exchange/brokerage/STT costs.
        """
        if df.empty or "signal" not in df.columns:
            return BacktestResult()

        trades: list[TradeResult] = []
        capital = self.initial_capital
        consecutive_losses = 0
        daily_pnl = 0.0
        current_date = None
        in_trade = False
        pending_signal = None  # (signal_type, sl, tp)
        entry_price = 0.0
        planned_entry_px = 0.0
        entry_bar_idx = 0
        max_adv_px = 0.0
        max_fav_px = 0.0
        fill_status = "FILLED"
        sl = 0.0
        tp = 0.0
        direction = ""
        entry_time = None
        shares = 1

        n_rows = len(df)
        for i in range(n_rows):
            row = df.iloc[i]
            row_date = row["timestamp"].date() if hasattr(row["timestamp"], "date") else None

            # Reset daily PnL counter on new day
            if row_date != current_date:
                current_date = row_date
                daily_pnl = 0.0

            # ── If we have a pending entry from previous candle close, execute on current OPEN ──
            if pending_signal and not in_trade:
                sig_type, sig_sl, sig_tp = pending_signal
                pending_signal = None

                open_px = float(row.get("open", row["close"]))
                row_vol = float(row.get("volume")) if ("volume" in row and not pd.isna(row.get("volume"))) else None
                planned_entry_px = open_px
                entry_bar_idx = i
                max_adv_px = 0.0
                max_fav_px = 0.0

                if self.execution_scenario and self.contract_spec is not None:
                    # Skip entry if open already gapped past stop loss
                    if (sig_type == "LONG" and open_px <= sig_sl) or (sig_type == "SHORT" and open_px >= sig_sl):
                        continue
                    risk_amt = capital * self.risk_per_trade_pct
                    risk_per_share = max(abs(open_px - sig_sl), open_px * 0.005)
                    max_shares_capital = max(1, int((capital * 0.25) / max(open_px, 1.0)))
                    raw_shares = min(max(1, int(risk_amt / risk_per_share)), max_shares_capital)
                    sim_in = simulate_order_fill(
                        sig_type, open_px,
                        symbol=self.symbol, market=self.market, spec=self.contract_spec,
                        scenario=self.execution_scenario, is_entry=True, order_type="MARKET",
                        quantity=float(raw_shares), bar_open=open_px,
                        bar_high=float(row["high"]), bar_low=float(row["low"]), bar_volume=row_vol,
                    )
                    if not sim_in["filled"]:
                        continue
                    entry_price = float(sim_in["fill_price"])
                    shares = max(1, int(sim_in["filled_qty"])) if sim_in["filled_qty"] >= 1 else raw_shares
                    fill_status = sim_in["fill_status"]
                else:
                    entry_price = open_px * (1 + self.slippage_pct if sig_type == "LONG" else 1 - self.slippage_pct)
                    risk_amt = capital * self.risk_per_trade_pct
                    risk_per_share = max(abs(entry_price - sig_sl), entry_price * 0.005)
                    max_shares_capital = max(1, int((capital * 0.25) / max(entry_price, 1.0)))
                    shares = min(max(1, int(risk_amt / risk_per_share)), max_shares_capital)
                    fill_status = "FILLED"

                sl = sig_sl
                tp = sig_tp
                direction = sig_type
                entry_time = row["timestamp"]
                in_trade = True

            # ── Check if we're in an active trade ──
            if in_trade:
                bar_open = float(row.get("open", row["close"]))
                bar_high = float(row["high"])
                bar_low = float(row["low"])
                row_vol = float(row.get("volume")) if ("volume" in row and not pd.isna(row.get("volume"))) else None
                is_entry_bar = (i == entry_bar_idx)

                def _exit_px(level: float, is_stop: bool) -> tuple[float, float]:
                    raw_exit = (
                        (min(bar_open, level) if (is_stop and not is_entry_bar) else (max(bar_open, level) if (not is_stop and not is_entry_bar) else level))
                        if direction == "LONG"
                        else (max(bar_open, level) if (is_stop and not is_entry_bar) else (min(bar_open, level) if (not is_stop and not is_entry_bar) else level))
                    )
                    if self.execution_scenario and self.contract_spec is not None:
                        sim_out = simulate_order_fill(
                            direction, raw_exit,
                            symbol=self.symbol, market=self.market, spec=self.contract_spec,
                            scenario=self.execution_scenario, is_entry=False,
                            order_type="STOP_MARKET" if is_stop else "MARKET",
                            quantity=float(shares), bar_open=bar_open,
                            bar_high=bar_high, bar_low=bar_low, bar_volume=row_vol,
                        )
                        return float(sim_out["fill_price"]) or raw_exit, raw_exit
                    return self._resolve_exit_price(bar_open, level, direction, is_stop, self.slippage_pct), raw_exit

                if direction == "LONG":
                    sl_hit = ((not is_entry_bar) and bar_open <= sl) or (bar_low <= sl)
                    tp_hit = ((not is_entry_bar) and bar_open >= tp) or (bar_high >= tp)

                    if sl_hit:
                        max_adv_px = max(max_adv_px, max(0.0, planned_entry_px - (bar_open if (not is_entry_bar and bar_open <= sl) else sl)))
                        exit_price, raw_exit = _exit_px(sl, True)
                        net_inr = self._record_closed_trade(
                            trades=trades, entry_time=entry_time, exit_time=row["timestamp"],
                            direction=direction, entry_price=entry_price, exit_price=exit_price,
                            sl=sl, tp=tp, shares=shares, exit_reason="STOP_LOSS",
                            planned_entry=planned_entry_px, raw_exit_price=raw_exit,
                            mae_price=max_adv_px, mfe_price=max_fav_px,
                            bars_held=max(1, i - entry_bar_idx), fill_status=fill_status,
                        )
                        capital += net_inr
                        daily_pnl += net_inr
                        consecutive_losses += 1
                        in_trade = False
                        continue

                    max_adv_px = max(max_adv_px, max(0.0, planned_entry_px - bar_low))
                    max_fav_px = max(max_fav_px, max(0.0, bar_high - planned_entry_px))
                    if tp_hit:
                        exit_price, raw_exit = _exit_px(tp, False)
                        net_inr = self._record_closed_trade(
                            trades=trades, entry_time=entry_time, exit_time=row["timestamp"],
                            direction=direction, entry_price=entry_price, exit_price=exit_price,
                            sl=sl, tp=tp, shares=shares, exit_reason="TARGET",
                            planned_entry=planned_entry_px, raw_exit_price=raw_exit,
                            mae_price=max_adv_px, mfe_price=max_fav_px,
                            bars_held=max(1, i - entry_bar_idx), fill_status=fill_status,
                        )
                        capital += net_inr
                        daily_pnl += net_inr
                        consecutive_losses = 0
                        in_trade = False
                        continue

                elif direction == "SHORT":
                    sl_hit = ((not is_entry_bar) and bar_open >= sl) or (bar_high >= sl)
                    tp_hit = ((not is_entry_bar) and bar_open <= tp) or (bar_low <= tp)

                    if sl_hit:
                        max_adv_px = max(max_adv_px, max(0.0, (bar_open if (not is_entry_bar and bar_open >= sl) else sl) - planned_entry_px))
                        exit_price, raw_exit = _exit_px(sl, True)
                        net_inr = self._record_closed_trade(
                            trades=trades, entry_time=entry_time, exit_time=row["timestamp"],
                            direction=direction, entry_price=entry_price, exit_price=exit_price,
                            sl=sl, tp=tp, shares=shares, exit_reason="STOP_LOSS",
                            planned_entry=planned_entry_px, raw_exit_price=raw_exit,
                            mae_price=max_adv_px, mfe_price=max_fav_px,
                            bars_held=max(1, i - entry_bar_idx), fill_status=fill_status,
                        )
                        capital += net_inr
                        daily_pnl += net_inr
                        consecutive_losses += 1
                        in_trade = False
                        continue

                    max_adv_px = max(max_adv_px, max(0.0, bar_high - planned_entry_px))
                    max_fav_px = max(max_fav_px, max(0.0, planned_entry_px - bar_low))
                    if tp_hit:
                        exit_price, raw_exit = _exit_px(tp, False)
                        net_inr = self._record_closed_trade(
                            trades=trades, entry_time=entry_time, exit_time=row["timestamp"],
                            direction=direction, entry_price=entry_price, exit_price=exit_price,
                            sl=sl, tp=tp, shares=shares, exit_reason="TARGET",
                            planned_entry=planned_entry_px, raw_exit_price=raw_exit,
                            mae_price=max_adv_px, mfe_price=max_fav_px,
                            bars_held=max(1, i - entry_bar_idx), fill_status=fill_status,
                        )
                        capital += net_inr
                        daily_pnl += net_inr
                        consecutive_losses = 0
                        in_trade = False
                        continue

                # Still in trade, continue to next bar
                continue

            # ── Check for new signal at current candle close ──
            signal = row.get("signal")
            if signal not in ("LONG", "SHORT"):
                continue

            # Circuit breaker checks
            if consecutive_losses >= self.max_consecutive_losses:
                continue

            if abs(daily_pnl / max(capital, 1)) >= self.daily_loss_limit_pct:
                continue

            row_sl = row.get("stop_loss")
            row_tp = row.get("target")
            if pd.isna(row_sl) or pd.isna(row_tp):
                continue

            # Schedule entry for NEXT bar's OPEN (look-ahead bias protection)
            if i + 1 < n_rows:
                pending_signal = (signal, float(row_sl), float(row_tp))
            else:
                # If this is the absolute last bar in dataset, execute at close with slippage
                entry_price = row["close"] * (1 + self.slippage_pct if signal == "LONG" else 1 - self.slippage_pct)
                planned_entry_px = float(row["close"])
                entry_bar_idx = i
                max_adv_px = 0.0
                max_fav_px = 0.0
                fill_status = "FILLED"
                sl = float(row_sl)
                tp = float(row_tp)
                direction = signal
                entry_time = row["timestamp"]
                shares = 1
                in_trade = True

        # Close any open trade at end of data
        if in_trade:
            last_row = df.iloc[-1]
            exit_price = float(last_row["close"])
            net_inr = self._record_closed_trade(
                trades=trades, entry_time=entry_time, exit_time=last_row["timestamp"],
                direction=direction, entry_price=entry_price, exit_price=exit_price,
                sl=sl, tp=tp, shares=shares, exit_reason="END_OF_DATA",
                planned_entry=planned_entry_px, raw_exit_price=exit_price,
                mae_price=max_adv_px, mfe_price=max_fav_px,
                bars_held=max(1, (n_rows - 1) - entry_bar_idx), fill_status=fill_status,
            )
            capital += net_inr

        return self._compute_metrics(trades, capital, n_trials=self.n_trials)

    def _compute_metrics(self, trades: list[TradeResult], final_capital: float, n_trials: Optional[int] = None) -> BacktestResult:
        """Compute all performance metrics from a list of trade results."""
        eff_trials = max(1, int(n_trials if n_trials is not None else self.n_trials))
        cost_info = dict(self.cost_model.summary())
        cost_info["slippage_pct"] = round(self.slippage_pct * 100.0, 3)
        cost_info["roundtrip_cost_pct"] = round(
            (self.cost_model.profile.roundtrip_bps() / 100.0) + (self.slippage_pct * 200.0),
            3,
        )
        if self.cost_provenance:
            cost_info.update(self.cost_provenance)

        result = BacktestResult(
            trades=trades,
            cost_assumptions=cost_info,
            execution_scenario=self.execution_scenario or "LEGACY",
            n_trials=eff_trials,
        )

        if not trades:
            result.sample_badge = "0 trades • Insufficient sample"
            return result

        result.total_trades = len(trades)
        pnls = [t.pnl for t in trades]
        pnl_pcts = [t.pnl_pct for t in trades]
        net_inrs = [t.net_pnl_inr for t in trades]
        gross_inrs = [t.gross_pnl_inr for t in trades]
        cost_inrs = [t.trade_cost_inr for t in trades]

        # Count winners strictly on net PnL (after brokerage, STT, GST, slippage)
        net_pcts = [
            (t.net_pnl_inr / (t.entry_price * max(t.shares, 1))) * 100.0 if t.entry_price > 0 else t.pnl_pct
            for t in trades
        ]
        net_wins = [n for n in net_inrs if n > 0]
        net_losses = [n for n in net_inrs if n <= 0]
        win_pcts = [pct for pct, n in zip(net_pcts, net_inrs) if n > 0]
        loss_pcts = [pct for pct, n in zip(net_pcts, net_inrs) if n <= 0]

        result.winning_trades = len(net_wins)
        result.losing_trades = len(net_losses)
        result.win_rate = round((result.winning_trades / result.total_trades) * 100.0, 1)

        # Explicit points vs INR cash vs percentages
        result.points_pnl = round(sum(pnls), 2)
        result.total_pnl = result.points_pnl  # Backward-compatible alias
        result.total_pnl_pct = round(sum(pnl_pcts), 2)

        result.net_pnl_inr = round(sum(net_inrs), 2)
        total_gross_inr = sum(gross_inrs)
        total_costs_inr = sum(cost_inrs)
        result.gross_return_pct = round((total_gross_inr / self.initial_capital) * 100.0, 2)
        result.estimated_costs_pct = round((total_costs_inr / self.initial_capital) * 100.0, 2)
        result.net_return_pct = round(result.gross_return_pct - result.estimated_costs_pct, 2)

        trade_count = max(result.total_trades, 1)
        result.per_trade_cost_pct = round(result.estimated_costs_pct / trade_count, 2)
        if result.gross_return_pct > 0:
            result.cost_drag_pct = round((result.estimated_costs_pct / abs(result.gross_return_pct)) * 100.0, 1)
        else:
            result.cost_drag_pct = 0.0

        result.stats_available = bool(result.total_trades >= 20)
        result.min_trades_for_stats = 20

        result.avg_win = float(np.mean(win_pcts)) if win_pcts else 0.0
        result.avg_loss = float(np.mean(loss_pcts)) if loss_pcts else 0.0

        # Net Expectancy % per trade = (Win Rate * Avg Net Win) - (Loss Rate * |Avg Net Loss|)
        win_prob = result.winning_trades / result.total_trades
        loss_prob = result.losing_trades / result.total_trades
        result.expectancy_pct = round((win_prob * result.avg_win) - (loss_prob * abs(result.avg_loss)), 2)

        # Net Profit Factor = gross net profits / gross net losses (JSON-safe without inf or fake cap)
        gross_profit = sum(net_wins) if net_wins else 0.0
        gross_loss = abs(sum(net_losses)) if net_losses else 0.0
        if gross_loss > 0:
            pf_exact = round(gross_profit / gross_loss, 2)
            result.profit_factor = pf_exact
            result.profit_factor_exact = pf_exact
            result.pf_note = "COMPUTED"
        else:
            result.profit_factor = 0.0
            result.profit_factor_exact = None
            result.pf_note = "NO_LOSSES" if gross_profit > 0 else "NO_PNL"

        # R-based shared diagnostics (DSR, skewness, kurtosis, monthly returns)
        r_rows = [
            {
                "decision_ts": str(t.entry_time),
                "net_r": t.net_r,
                "gross_r": t.gross_r,
                "cost_r": t.cost_r,
                "fee_r": t.fee_r,
                "spread_slip_r": t.spread_slip_r,
                "funding_r": t.funding_r,
                "mae_r": t.mae_r,
                "mfe_r": t.mfe_r,
                "hold_bars": t.bars_held,
                "exit_reason": t.exit_reason,
                "symbol": self.symbol or "SYMBOL",
            }
            for t in trades
        ]
        r_metrics = compute_trade_metrics(r_rows, n_trials=eff_trials)
        result.dsr = r_metrics["dsr"]
        result.overfit_risk = r_metrics["overfit_risk"]
        result.skewness = r_metrics["skewness"]
        result.kurtosis = r_metrics["kurtosis"]
        result.moments_basis = r_metrics["moments_basis"]
        result.monthly_returns = r_metrics["monthly_returns"]
        result.equity_curve = r_metrics["equity_curve"]
        result.dd_curve = r_metrics["dd_curve"]

        # Max Drawdown (from portfolio equity curve)
        equity = [self.initial_capital]
        for trade_net in net_inrs:
            equity.append(equity[-1] + trade_net)
        equity = np.array(equity)
        peak = np.maximum.accumulate(equity)
        drawdown = peak - equity
        result.max_drawdown = float(round(drawdown.max(), 2))
        result.max_drawdown_pct = float(round((drawdown / peak).max() * 100.0, 1)) if peak.max() > 0 else 0.0

        # Holding-period-adjusted Sharpe Ratio (uses net trade returns & actual avg trade duration)
        if len(net_pcts) > 1:
            returns = np.array(net_pcts) / 100.0
            mean_ret = np.mean(returns)
            std_ret = np.std(returns, ddof=1)
            hold_days = []
            for t in trades:
                try:
                    dt_s = (pd.Timestamp(t.exit_time) - pd.Timestamp(t.entry_time)).total_seconds()
                    if dt_s > 0:
                        hold_days.append(max(1.0, dt_s / 86400.0))
                except Exception:
                    pass
            avg_hold = float(np.mean(hold_days)) if hold_days else 1.0
            periods_per_year = min(252.0, max(12.0, 252.0 / max(avg_hold, 1.0)))
            result.sharpe_ratio = round(float((mean_ret / std_ret) * np.sqrt(periods_per_year)), 2) if std_ret > 0 else 0.0
        else:
            result.sharpe_ratio = 0.0

        # Max consecutive losses (net-basis)
        max_consec = 0
        current_consec = 0
        for n_inr in net_inrs:
            if n_inr <= 0:
                current_consec += 1
                max_consec = max(max_consec, current_consec)
            else:
                current_consec = 0
        result.max_consecutive_losses = max_consec

        # Sample size qualification
        if result.total_trades < self.min_sample_size:
            result.sample_status = "INSUFFICIENT_SAMPLE"
            result.sample_badge = f"{result.total_trades} trades • Exploratory only"
        else:
            result.sample_status = "VALID"
            result.sample_badge = f"{result.total_trades} trades • Statistically significant"

        return result
