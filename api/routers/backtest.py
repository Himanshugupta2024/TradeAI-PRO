"""
TradeAI PRO — Unified, Protected Backtest Lab V2 Router (Strict Paper-Only).

Endpoints:
  - GET  /api/intelligence/backtest-results            (legacy snapshot compat + latest run pointer)
  - POST /api/intelligence/backtest/run                (single-symbol V2 simulation, sync or async job)
  - POST /api/intelligence/backtest/portfolio          (multi-asset INR-base portfolio backtest)
  - GET  /api/intelligence/backtest/runs               (paginated run history)
  - GET  /api/intelligence/backtest/runs/{run_id}      (full snapshot + trade-level log)
  - GET  /api/intelligence/backtest/compare?a=..&b=..  (config + metric delta diff)
  - GET  /api/intelligence/backtest/jobs/{job_id}      (background job status)
  - POST /api/intelligence/backtest/jobs/{job_id}/cancel

Security & Render Free 512MB RAM Protection:
  - Hybrid gate: `BACKTEST_REQUIRE_ADMIN=true` enforces strict `require_admin`.
    When `false` (default), unauthenticated callers get tight limits (`6/min`,
    `bars <= 2000`, `<= 4` portfolio symbols, `45s` timeout); valid admin keys
    get higher research limits (`20/min`, `bars <= 5000`, `<= 8` symbols).
  - Global `asyncio.Semaphore(2)` caps concurrent backtest simulations (`429 BACKTEST_BUSY`).
  - Cooperative `threading.Event` cancellation + bounded job registry (`max 20`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator

from api.security import get_authenticated_account, require_admin

logger = logging.getLogger(__name__)
router = APIRouter(tags=["backtest"])

_NO_STORE = "private, no-cache, no-store, must-revalidate"
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._/\-\^]{1,20}$")
_CONCURRENCY_SEM: Optional[asyncio.Semaphore] = None
_RATE_BUCKETS: Dict[str, List[float]] = {}
_RATE_LOCK = threading.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_MAX_JOBS = 20
_ALL_VARIANTS = ("RAW_TL", "V2_FILTERED", "V2_OB_CONF", "V3_DYNAMIC_SLTP", "V3_NO_EARLY_CUT")


def _get_sem() -> asyncio.Semaphore:
    global _CONCURRENCY_SEM
    if _CONCURRENCY_SEM is None:
        _CONCURRENCY_SEM = asyncio.Semaphore(max(1, int(os.getenv("BACKTEST_MAX_CONCURRENCY", "2"))))
    return _CONCURRENCY_SEM


def _is_admin_caller(request: Request) -> bool:
    require_flag = os.getenv("BACKTEST_REQUIRE_ADMIN", "false").strip().lower() in ("1", "true", "yes")
    x_admin = request.headers.get("X-Admin-Key")
    x_api = request.headers.get("X-API-Key")
    auth = request.headers.get("Authorization")
    if require_flag:
        require_admin(x_admin_key=x_admin, x_api_key=x_api, authorization=auth)
        return True
    if not (x_admin or x_api or (auth and auth.lower().startswith("bearer "))):
        return False
    try:
        return bool(require_admin(x_admin_key=x_admin, x_api_key=x_api, authorization=auth))
    except HTTPException:
        return False


def _enforce_rate_limit(request: Request, is_admin: bool) -> None:
    limit = int(
        os.getenv("BACKTEST_ADMIN_RATE_LIMIT_PER_MIN", "20")
        if is_admin
        else os.getenv("BACKTEST_PUBLIC_RATE_LIMIT_PER_MIN", "6")
    )
    if limit <= 0:
        return
    ip = (
        request.headers.get("cf-connecting-ip")
        or (request.client.host if request.client else "unknown")
    )
    key = f"{'adm' if is_admin else 'pub'}:{ip}"
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = [t for t in _RATE_BUCKETS.get(key, []) if now - t < 60.0]
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=429,
                detail={
                    "status": "RATE_LIMITED",
                    "message": f"Backtest rate limit exceeded ({limit}/min). Retry shortly.",
                },
                headers={"Retry-After": "60", "Cache-Control": _NO_STORE},
            )
        bucket.append(now)
        _RATE_BUCKETS[key] = bucket
        if len(_RATE_BUCKETS) > 512:
            _RATE_BUCKETS.clear()


def _prune_jobs() -> None:
    if len(_JOBS) <= _MAX_JOBS:
        return
    ordered = sorted(_JOBS.items(), key=lambda kv: kv[1].get("created_ts", 0.0))
    for k, _ in ordered[: len(_JOBS) - _MAX_JOBS]:
        _JOBS.pop(k, None)


class BacktestRunRequest(BaseModel):
    market: str = "CRYPTO"          # CRYPTO | NSE_EQUITY | FOREX | COMMODITY
    symbol: str = "BTCUSDT"
    timeframe: str = "1h"           # 15m | 1h | 4h | 1d
    bars: int = Field(default=500, ge=60, le=5000)
    variant: str = "ALL"            # ALL | RAW_TL | V2_FILTERED | V2_OB_CONF | V3_DYNAMIC_SLTP | V3_NO_EARLY_CUT
    execution_scenario: Literal["OPTIMISTIC", "BASE", "STRESS"] = "BASE"
    entry_timing: Literal["next_open", "signal_close"] = "next_open"
    cost_bps_rt: Optional[float] = Field(default=None, ge=0.0, le=200.0)
    capital_inr: float = Field(default=100_000.0, ge=1000.0, le=100_000_000.0)
    risk_per_trade_pct: float = Field(default=0.75, ge=0.1, le=5.0)
    max_hold: int = Field(default=24, ge=4, le=100)
    n_trials_override: Optional[int] = Field(default=None, ge=1, le=10000)
    persist: bool = True
    async_job: bool = False

    @field_validator("symbol")
    @classmethod
    def _check_symbol(cls, v: str) -> str:
        clean = str(v or "").strip().upper()
        if not clean or not _SYMBOL_RE.match(clean):
            raise ValueError("Invalid symbol format (1-20 alphanumeric/._-/^ chars).")
        return clean


class PortfolioAssetSpec(BaseModel):
    market: str = "CRYPTO"
    symbol: str
    timeframe: str = "1h"
    sector: Optional[str] = None

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        clean = str(v or "").strip().upper()
        if not clean or not _SYMBOL_RE.match(clean):
            raise ValueError("Invalid symbol format.")
        return clean


class PortfolioBacktestRequest(BaseModel):
    assets: List[PortfolioAssetSpec] = Field(min_length=1, max_length=8)
    variant: str = "V3_DYNAMIC_SLTP"
    execution_scenario: Literal["OPTIMISTIC", "BASE", "STRESS"] = "BASE"
    bars: int = Field(default=600, ge=100, le=3000)
    max_hold: int = Field(default=24, ge=4, le=100)
    initial_capital_inr: float = Field(default=100_000.0, ge=5000.0, le=100_000_000.0)
    max_positions: int = Field(default=5, ge=1, le=10)
    risk_per_trade_pct: float = Field(default=0.75, ge=0.1, le=2.0)
    max_position_pct: float = Field(default=20.0, ge=5.0, le=100.0)
    sector_cap_pct: float = Field(default=35.0, ge=10.0, le=100.0)
    max_total_open_risk_pct: float = Field(default=3.0, ge=0.5, le=10.0)
    block_on_fused_regime: bool = True
    persist: bool = True


def _resolve_default_cost_bps(mkt: str, symbol: str) -> Tuple[float, Dict[str, Any]]:
    from agents.backtester.costs import build_cost_model_for_market
    _, prov = build_cost_model_for_market(symbol, mkt, scenario="BASE")
    return float(prov.get("fee_bps_rt", 20.0)), prov


def _run_on_demand_backtest_sync(
    req: BacktestRunRequest,
    *,
    is_admin: bool = False,
    account_id: str = "default",
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    from agents.backtester.costs import build_cost_model_for_market
    from agents.backtester.repository import (
        compute_params_hash,
        count_research_trials,
        get_build_sha,
        save_backtest_run,
    )
    from agents.backtester.validation_stats import resolve_trial_count
    from agents.data_ingestion.historical_data import fetch_historical_bars_for_backtest
    from agents.execution.dynamic_sl_tp import normalize_market
    from scripts import evaluate_signal_edge as ese

    mkt = normalize_market(req.market)
    if mkt == "INDEX_FUTURES":
        mkt = "NSE_EQUITY"
    tf = str(req.timeframe or "1h").strip().lower()
    max_bars_allowed = 5000 if is_admin else 2000
    bars_cap = max(60, min(max_bars_allowed, int(req.bars or 500)))
    max_hold = max(4, min(100, int(req.max_hold or 24)))
    scenario = str(req.execution_scenario or "BASE").upper()

    # Pass evaluate_signal_edge fetch hooks so existing unit tests monkeypatching `_fetch_binance` / `_fetch_yahoo_chart` stay compatible
    def _binance_hook(sym: str, interval: str, limit: int):
        return ese._fetch_binance(sym, interval, limit)

    def _yahoo_hook(sym: str, rng: str, interval: str, max_bars: int):
        return ese._fetch_yahoo_chart(sym, rng, interval, max_bars)

    loaded = fetch_historical_bars_for_backtest(
        symbol=req.symbol,
        market=mkt,
        requested_tf=tf,
        target_bars=bars_cap,
        max_bars=max_bars_allowed,
        binance_fetcher=_binance_hook,
        yahoo_fetcher=_yahoo_hook,
        use_cache=True,
    )

    if loaded["status"] in ("TIMEFRAME_UNAVAILABLE", "DATA_UNAVAILABLE"):
        return {
            "status": loaded["status"],
            "market": mkt,
            "symbol": loaded.get("symbol", req.symbol),
            "requested_timeframe": tf,
            "effective_timeframe": loaded.get("effective_timeframe"),
            "aggregation_applied": loaded.get("aggregation_applied", False),
            "source": loaded.get("source", "UNKNOWN"),
            "message": loaded.get("message", "Historical data unavailable."),
            "paper_only": True,
        }

    bars_data = loaded["bars"]
    resolved_sym = loaded["symbol"]
    effective_tf = loaded["effective_timeframe"]
    source = loaded["source"]
    dq = loaded["data_quality"]
    data_hash = loaded["data_hash"]

    _, cost_prov = build_cost_model_for_market(
        resolved_sym,
        mkt,
        scenario=scenario,
        cost_profile="intraday" if effective_tf == "15m" else "delivery",
        cost_bps_override=req.cost_bps_rt,
    )
    eff_cost_bps = float(req.cost_bps_rt) if req.cost_bps_rt is not None else float(cost_prov.get("fee_bps_rt", 20.0))
    cost_pct = eff_cost_bps / 100.0

    req_var = str(req.variant or "ALL").strip().upper()
    run_variants = _ALL_VARIANTS if req_var == "ALL" else ((req_var,) if req_var in _ALL_VARIANTS else _ALL_VARIANTS)

    # Single authoritative trial accounting across summary + purged splits
    prior_trials = count_research_trials(mkt)
    trial_info = resolve_trial_count(
        variants_in_run=len(_ALL_VARIANTS),
        param_combos=1,
        recorded_prior_trials=prior_trials,
        explicit_override=req.n_trials_override,
    )
    n_trials = int(trial_info["n_trials"])

    results: Dict[str, Any] = {}
    trades_by_var: Dict[str, List[Dict[str, Any]]] = {}
    for var in run_variants:
        if cancel_event is not None and cancel_event.is_set():
            return {"status": "CANCELLED", "symbol": resolved_sym, "market": mkt, "paper_only": True}
        tr = ese._simulate_variant(
            bars_data,
            var,
            cost_pct=cost_pct,
            market=mkt,
            symbol=resolved_sym,
            timeframe=effective_tf,
            max_hold=max_hold,
            use_realistic_fills=True,
            execution_scenario=scenario,
            entry_timing=req.entry_timing,
            cost_bps_rt_override=req.cost_bps_rt,
        )
        trades_by_var[var] = tr
        s = ese._summarize(tr, n_trials=n_trials)
        s["splits"] = ese._chronological_splits(tr, n_trials=n_trials, purge_bars=max_hold)
        results[var] = s

    primary_var = "V3_DYNAMIC_SLTP" if "V3_DYNAMIC_SLTP" in trades_by_var else run_variants[0]
    def _trim_trade(t: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "decision_ts": t.get("decision_ts"),
            "entry_ts": t.get("entry_ts"),
            "exit_ts": t.get("exit_ts"),
            "direction": t.get("direction"),
            "regime": t.get("regime"),
            "hold_bars": t.get("hold_bars"),
            "exit_reason": t.get("exit_reason"),
            "fill_status": t.get("fill_status", "FILLED"),
            "planned_entry": round(float(t.get("planned_entry", t.get("entry", 0.0))), 6),
            "entry_fill": round(float(t.get("fill", 0.0)), 6),
            "exit_fill": round(float(t.get("exit_fill", 0.0)), 6),
            "fees_bps_rt": t.get("fees_bps_rt"),
            "slippage_spread_bps_rt": t.get("slippage_spread_bps_rt"),
            "funding_status": t.get("funding_status"),
            "gross_r": round(float(t.get("gross_r", t.get("net_r", 0.0))), 3),
            "cost_r": round(float(t.get("cost_r", 0.0)), 3),
            "net_r": round(float(t.get("net_r", 0.0)), 3),
            "mae_r": round(float(t.get("mae_r", 0.0)), 3),
            "mfe_r": round(float(t.get("mfe_r", 0.0)), 3),
        }

    recent_by_var = {v: [_trim_trade(t) for t in trades_by_var[v][-50:]] for v in run_variants}
    run_params = {
        "variant": req_var,
        "execution_scenario": scenario,
        "entry_timing": req.entry_timing,
        "cost_bps_rt": req.cost_bps_rt,
        "max_hold": max_hold,
        "bars_cap": bars_cap,
        "capital_inr": req.capital_inr,
        "risk_per_trade_pct": req.risk_per_trade_pct,
    }
    params_hash = compute_params_hash(run_params)
    build_sha = get_build_sha()

    out_status = "POOR_DATA_QUALITY" if loaded["status"] == "POOR_DATA_QUALITY" else "OK"
    persisted_info: Dict[str, Any] = {"persisted": False, "run_id": f"bt_tmp_{uuid.uuid4().hex[:8]}"}
    if req.persist:
        persisted_info = save_backtest_run(
            {
                "account_id": account_id,
                "run_kind": "SINGLE",
                "market": mkt,
                "exchange": source,
                "symbol": resolved_sym,
                "requested_tf": tf,
                "effective_tf": effective_tf,
                "date_start": bars_data["t"][0].isoformat(),
                "date_end": bars_data["t"][-1].isoformat(),
                "bars_loaded": len(bars_data["c"]),
                "source": source,
                "data_hash": data_hash,
                "dq_score": dq.get("quality_pct"),
                "dq_tag": dq.get("data_quality_tag"),
                "exec_scenario": scenario,
                "cost_model": cost_prov,
                "params": run_params,
                "params_hash": params_hash,
                "code_sha": build_sha,
                "strategy_version": "signal_edge_v2",
                "model_version": "rule_only",
                "n_trials": n_trials,
                "trial_source": trial_info["trial_source"],
                "status": out_status,
                "rejection_reason": "Low OHLCV data quality" if out_status == "POOR_DATA_QUALITY" else None,
                "metrics": results,
                "splits": {v: results[v]["splits"] for v in run_variants},
            },
            trades_by_var,
        )

    return {
        "status": out_status,
        "run_id": persisted_info["run_id"],
        "persisted": persisted_info.get("persisted", False),
        "storage_error": persisted_info.get("storage_error"),
        "market": mkt,
        "symbol": resolved_sym,
        "timeframe": effective_tf,
        "requested_timeframe": tf,
        "effective_timeframe": effective_tf,
        "aggregation_applied": loaded.get("aggregation_applied", False),
        "dropped_incomplete_buckets": loaded.get("dropped_incomplete_buckets", 0),
        "timezone_basis": loaded.get("timezone_basis", "UTC"),
        "bars_loaded": len(bars_data["c"]),
        "date_start": bars_data["t"][0].isoformat(),
        "date_end": bars_data["t"][-1].isoformat(),
        "source": source,
        "data_hash": data_hash,
        "code_sha": build_sha,
        "params_hash": params_hash,
        "execution_scenario": scenario,
        "entry_timing": req.entry_timing,
        "cost_bps_rt": eff_cost_bps,
        "cost_provenance": cost_prov,
        "n_trials": n_trials,
        "trial_source": trial_info["trial_source"],
        "trial_breakdown": trial_info,
        "max_hold": max_hold,
        "data_quality": dq,
        "primary_variant": primary_var,
        "results": results,
        "recent_trades_by_variant": recent_by_var,
        "recent_trades": recent_by_var.get(primary_var, []),
        "disclaimer": "Walk-forward paper simulation (next-open, SL-first, gap-through open fills, estimated spreads where live quotes unavailable). Not proof of future returns.",
        "paper_only": True,
    }


def _run_portfolio_backtest_sync(
    req: PortfolioBacktestRequest,
    *,
    is_admin: bool = False,
    account_id: str = "default",
) -> Dict[str, Any]:
    from agents.backtester.portfolio import PortfolioBacktester, PortfolioTrade
    from agents.backtester.repository import get_build_sha, save_backtest_run
    from agents.data_ingestion.historical_data import fetch_historical_bars_for_backtest
    from agents.execution.contract_specs import resolve_contract_spec
    from agents.execution.currency import FXRateService, resolve_instrument_identity
    from agents.execution.dynamic_sl_tp import normalize_market
    from scripts import evaluate_signal_edge as ese

    max_syms = 8 if is_admin else 4
    assets = req.assets[:max_syms]
    fx_svc = FXRateService.get_instance()
    candidates: List[PortfolioTrade] = []
    returns_map: Dict[str, pd.Series] = {}
    asset_reports: List[Dict[str, Any]] = []
    scenario = str(req.execution_scenario or "BASE").upper()

    for asset in assets:
        mkt = normalize_market(asset.market)
        if mkt == "INDEX_FUTURES":
            mkt = "NSE_EQUITY"
        loaded = fetch_historical_bars_for_backtest(
            symbol=asset.symbol,
            market=mkt,
            requested_tf=asset.timeframe,
            target_bars=min(req.bars, 2000),
            max_bars=2500 if is_admin else 1500,
            use_cache=True,
        )
        if loaded["status"] not in ("OK", "POOR_DATA_QUALITY"):
            asset_reports.append({"symbol": asset.symbol, "market": mkt, "status": loaded["status"], "message": loaded.get("message")})
            continue
        bars_data = loaded["bars"]
        sym_res = loaded["symbol"]
        eff_tf = loaded["effective_timeframe"]
        # Record date-normalized daily returns so Crypto (UTC 00:00) & NSE (IST) align cleanly
        idx_ts = pd.to_datetime(bars_data["t"], utc=True)
        daily_close = pd.Series(bars_data["c"], index=idx_ts).resample("1D").last().dropna()
        daily_close.index = daily_close.index.tz_convert("UTC").normalize()
        returns_map[sym_res] = daily_close.pct_change().dropna()

        # Resolve FX to INR honestly (never invent 1.0 for non-INR quotes)
        _, quote_curr, _ = resolve_instrument_identity(sym_res)
        if mkt == "FOREX":
            quote_curr = "INR" if sym_res.replace("=X", "").endswith("INR") else ("JPY" if sym_res.replace("=X", "").endswith("JPY") else ("CAD" if sym_res.replace("=X", "").endswith("CAD") else "USD"))
        elif mkt == "COMMODITY":
            quote_curr = "USD"
        elif mkt == "CRYPTO":
            quote_curr = "USDT"
        else:
            quote_curr = "INR"

        fx_rate: Optional[float] = None
        fx_source = "IDENTITY"
        if quote_curr == "INR":
            fx_rate = 1.0
        else:
            try:
                rec = fx_svc.get_fx_rate(quote_curr, "INR", allow_stale=True)
                fx_rate = float(rec.rate)
                fx_source = rec.source
            except Exception:
                fx_rate = None
                fx_source = "FX_UNAVAILABLE"

        spec = resolve_contract_spec(sym_res, market_hint=mkt)
        cost_bps, _ = _resolve_default_cost_bps(mkt, sym_res)
        var = req.variant if req.variant in _ALL_VARIANTS else "V3_DYNAMIC_SLTP"
        tr_list = ese._simulate_variant(
            bars_data,
            var,
            cost_pct=cost_bps / 100.0,
            market=mkt,
            symbol=sym_res,
            timeframe=eff_tf,
            max_hold=req.max_hold,
            use_realistic_fills=True,
            execution_scenario=scenario,
            entry_timing="next_open",
        )
        asset_reports.append({
            "symbol": sym_res,
            "market": mkt,
            "status": loaded["status"],
            "effective_tf": eff_tf,
            "bars": loaded["bars_loaded"],
            "candidates": len(tr_list),
            "quote_currency": quote_curr,
            "fx_rate_to_inr": fx_rate,
            "fx_source": fx_source,
        })
        for t in tr_list:
            e_fill = float(t.get("fill") or t.get("entry") or 0.0)
            x_fill = float(t.get("exit_fill") or 0.0)
            if e_fill <= 0 or x_fill <= 0:
                continue
            candidates.append(
                PortfolioTrade(
                    symbol=sym_res,
                    direction=str(t.get("direction") or "LONG"),
                    entry_time=pd.Timestamp(t.get("entry_ts") or t.get("decision_ts")),
                    exit_time=pd.Timestamp(t.get("exit_ts") or t.get("decision_ts")),
                    entry_price=e_fill,
                    exit_price=x_fill,
                    stop_loss=float(t.get("sl") or e_fill * 0.99),
                    sector=asset.sector or mkt,
                    exit_reason=str(t.get("exit_reason") or ""),
                    market=mkt,
                    quote_currency=quote_curr,
                    fx_rate_to_inr=fx_rate,
                    qty_step=float(spec.qty_step),
                    gross_r=float(t.get("gross_r", 0.0)),
                    cost_r=float(t.get("cost_r", 0.0)),
                    net_r=float(t.get("net_r", 0.0)),
                )
            )

    returns_df = pd.DataFrame(returns_map).dropna(how="any") if len(returns_map) >= 2 else None
    pbt = PortfolioBacktester(
        initial_capital=req.initial_capital_inr,
        max_positions=req.max_positions,
        risk_per_trade_pct=req.risk_per_trade_pct,
        max_position_pct=req.max_position_pct,
        sector_cap_pct=req.sector_cap_pct,
        max_total_open_risk_pct=req.max_total_open_risk_pct,
        max_consecutive_losses=3,
        asset_returns_df=returns_df,
        block_on_fused_regime=req.block_on_fused_regime,
    )
    res = pbt.run(candidates)

    metrics = {
        "initial_capital": res.initial_capital,
        "final_equity": res.final_equity,
        "total_return_pct": res.total_return_pct,
        "cagr_pct": res.cagr_pct,
        "max_drawdown_pct": res.max_drawdown_pct,
        "sharpe": res.sharpe,
        "sortino": res.sortino,
        "calmar": res.calmar,
        "profit_factor": res.profit_factor_exact,
        "pf_note": res.pf_note,
        "win_rate": res.win_rate,
        "expectancy_inr": res.expectancy_inr,
        "total_candidates": res.total_candidates,
        "taken_trades": res.taken_trades,
        "skipped": {
            "max_positions": res.skipped_max_positions,
            "sector_cap": res.skipped_sector_cap,
            "capital": res.skipped_capital,
            "already_open": res.skipped_already_open,
            "missing_fx": res.skipped_missing_fx,
            "corr_regime": res.skipped_corr_regime,
            "open_risk_cap": res.skipped_open_risk_cap,
            "circuit_breaker": res.skipped_circuit_breaker,
        },
        "total_fees_inr": res.total_fees_inr,
        "total_spread_slip_inr": res.total_spread_slip_inr,
        "total_funding_inr": res.total_funding_inr,
        "avg_exposure_pct": res.avg_exposure_pct,
        "avg_open_positions": res.avg_open_positions,
        "correlation_regime": res.correlation_regime,
        "by_market": res.by_market,
        "monthly_returns_inr": res.monthly_returns_inr,
        "equity_curve": res.equity_curve[-120:],
        "dd_curve": res.dd_curve[-120:],
    }

    persisted_info = {"persisted": False, "run_id": f"pf_tmp_{uuid.uuid4().hex[:8]}"}
    if req.persist:
        persisted_info = save_backtest_run(
            {
                "account_id": account_id,
                "run_kind": "PORTFOLIO",
                "market": "MULTI",
                "symbol": ",".join(a.symbol for a in assets)[:120],
                "requested_tf": assets[0].timeframe,
                "effective_tf": assets[0].timeframe,
                "bars_loaded": req.bars,
                "source": "MULTI_PROVIDER",
                "exec_scenario": scenario,
                "params": req.model_dump(),
                "code_sha": get_build_sha(),
                "strategy_version": "portfolio_v2",
                "status": "OK",
                "metrics": metrics,
            },
            {"PORTFOLIO": res.trades[-200:]},
        )

    return {
        "status": "OK",
        "run_id": persisted_info["run_id"],
        "persisted": persisted_info.get("persisted", False),
        "exec_scenario": scenario,
        "assets": asset_reports,
        "metrics": metrics,
        "recent_trades": res.trades[-50:],
        "paper_only": True,
    }


@router.get("/api/intelligence/backtest-results")
async def get_latest_backtest_results_route(response: Response):
    """Return latest persisted walk-forward benchmark JSON (file first, then DB runtime_state; never fabricated)."""
    from db.runtime_state import get_runtime_state

    report_path = Path(__file__).resolve().parents[2] / "reports" / "signal_edge_latest.json"
    if report_path.exists():
        try:
            from agents.analytics.run_card import build_run_card_from_benchmark

            data = json.loads(report_path.read_text(encoding="utf-8"))
            response.headers["Cache-Control"] = "public, max-age=120"
            rc = build_run_card_from_benchmark(data, storage="file")
            return {"status": "OK", "storage": "file", "legacy_exec_model": "close_flat_bps", "run_card": rc, **data}
        except Exception as exc:
            logger.debug("[BacktestAPI] file read failed: %s", exc)

    try:
        from agents.analytics.run_card import build_run_card_from_benchmark

        stored = await asyncio.to_thread(get_runtime_state, "backtest_results:v1")
        if isinstance(stored, dict) and isinstance(stored.get("markets"), dict) and stored["markets"]:
            response.headers["Cache-Control"] = "public, max-age=120"
            rc = build_run_card_from_benchmark(stored, storage="runtime_state")
            return {"status": "OK", "storage": "runtime_state", "legacy_exec_model": "close_flat_bps", "run_card": rc, **stored}
    except Exception as exc:
        logger.debug("[BacktestAPI] runtime_state read failed: %s", exc)

    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "DATA_UNAVAILABLE",
        "message": "No persisted benchmark run found in reports/signal_edge_latest.json or runtime_state.",
        "markets": {},
        "paper_only": True,
    }


@router.post("/api/intelligence/backtest/run")
async def run_on_demand_backtest_route(
    req: BacktestRunRequest,
    request: Request,
    response: Response,
    account_id: str = Depends(get_authenticated_account),
):
    response.headers["Cache-Control"] = _NO_STORE
    is_admin = _is_admin_caller(request)
    _enforce_rate_limit(request, is_admin)

    if req.async_job:
        job_id = f"job_{uuid.uuid4().hex[:10]}"
        cancel_ev = threading.Event()
        with _JOBS_LOCK:
            _JOBS[job_id] = {
                "job_id": job_id,
                "status": "QUEUED",
                "created_ts": time.time(),
                "cancel_event": cancel_ev,
                "result": None,
                "error": None,
            }
            _prune_jobs()

        async def _runner():
            sem = _get_sem()
            async with sem:
                with _JOBS_LOCK:
                    if _JOBS.get(job_id, {}).get("status") == "CANCELLED":
                        return
                    _JOBS[job_id]["status"] = "RUNNING"
                try:
                    res = await asyncio.wait_for(
                        asyncio.to_thread(_run_on_demand_backtest_sync, req, is_admin=is_admin, account_id=account_id, cancel_event=cancel_ev),
                        timeout=60.0 if is_admin else 45.0,
                    )
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = res.get("status", "OK")
                        _JOBS[job_id]["result"] = res
                except Exception as exc:
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = "FAILED"
                        _JOBS[job_id]["error"] = str(exc)[:200]

        asyncio.create_task(_runner())
        return {"status": "QUEUED", "job_id": job_id, "paper_only": True}

    sem = _get_sem()
    if sem.locked():
        raise HTTPException(
            status_code=429,
            detail={"status": "BACKTEST_BUSY", "message": "Max concurrent backtests running. Retry in a few seconds."},
            headers={"Retry-After": "5", "Cache-Control": _NO_STORE},
        )
    async with sem:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_run_on_demand_backtest_sync, req, is_admin=is_admin, account_id=account_id),
                timeout=60.0 if is_admin else 45.0,
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=504,
                detail={"status": "BACKTEST_TIMEOUT", "message": "Backtest exceeded time limit. Reduce bars or try 1d/1h."},
                headers={"Cache-Control": _NO_STORE},
            )


@router.post("/api/intelligence/backtest/portfolio")
async def run_portfolio_backtest_route(
    req: PortfolioBacktestRequest,
    request: Request,
    response: Response,
    account_id: str = Depends(get_authenticated_account),
):
    response.headers["Cache-Control"] = _NO_STORE
    is_admin = _is_admin_caller(request)
    _enforce_rate_limit(request, is_admin)

    sem = _get_sem()
    if sem.locked():
        raise HTTPException(
            status_code=429,
            detail={"status": "BACKTEST_BUSY", "message": "Max concurrent backtests running."},
            headers={"Retry-After": "5", "Cache-Control": _NO_STORE},
        )
    async with sem:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_run_portfolio_backtest_sync, req, is_admin=is_admin, account_id=account_id),
                timeout=60.0 if is_admin else 45.0,
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=504,
                detail={"status": "BACKTEST_TIMEOUT", "message": "Portfolio backtest timed out. Reduce symbols or bars."},
                headers={"Cache-Control": _NO_STORE},
            )


@router.get("/api/intelligence/backtest/runs")
async def list_backtest_runs_route(
    response: Response,
    limit: int = Query(default=30, ge=1, le=100),
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    account_id: str = Depends(get_authenticated_account),
):
    from agents.backtester.repository import list_backtest_runs
    response.headers["Cache-Control"] = _NO_STORE
    runs = await asyncio.to_thread(list_backtest_runs, limit=limit, market=market, symbol=symbol, account_id=account_id)
    return {"status": "OK", "count": len(runs), "runs": runs, "paper_only": True}


@router.get("/api/intelligence/backtest/runs/{run_id}")
async def get_backtest_run_route(
    run_id: str,
    response: Response,
    variant: Optional[str] = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
):
    from agents.backtester.repository import get_backtest_run
    response.headers["Cache-Control"] = _NO_STORE
    data = await asyncio.to_thread(get_backtest_run, run_id, include_trades=True, variant=variant, offset=offset, limit=limit)
    if not data:
        raise HTTPException(status_code=404, detail={"status": "NOT_FOUND", "message": f"Run '{run_id}' not found."})
    from agents.analytics.run_card import build_run_card_from_backtest_run

    return {**data, "run_card": build_run_card_from_backtest_run(data)}


@router.get("/api/intelligence/backtest/compare")
async def compare_backtest_runs_route(
    response: Response,
    a: str = Query(..., min_length=3, max_length=64),
    b: str = Query(..., min_length=3, max_length=64),
):
    from agents.backtester.repository import compare_backtest_runs
    response.headers["Cache-Control"] = _NO_STORE
    diff = await asyncio.to_thread(compare_backtest_runs, a, b)
    if not diff:
        raise HTTPException(status_code=404, detail={"status": "NOT_FOUND", "message": "One or both run IDs not found."})
    return {"status": "OK", **diff}


@router.get("/api/intelligence/backtest/jobs/{job_id}")
async def get_backtest_job_route(job_id: str, response: Response):
    response.headers["Cache-Control"] = _NO_STORE
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail={"status": "NOT_FOUND", "message": f"Job '{job_id}' not found."})
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "error": job.get("error"),
            "result": job.get("result"),
            "paper_only": True,
        }


@router.post("/api/intelligence/backtest/jobs/{job_id}/cancel")
async def cancel_backtest_job_route(job_id: str, request: Request, response: Response):
    response.headers["Cache-Control"] = _NO_STORE
    is_admin = _is_admin_caller(request)
    _enforce_rate_limit(request, is_admin)
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail={"status": "NOT_FOUND", "message": f"Job '{job_id}' not found."})
        ev = job.get("cancel_event")
        if ev is not None:
            ev.set()
        if job["status"] in ("QUEUED", "RUNNING"):
            job["status"] = "CANCELLED"
        return {"job_id": job_id, "status": job["status"], "paper_only": True}
