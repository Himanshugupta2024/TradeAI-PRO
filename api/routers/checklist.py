"""
Unified 7-Step Pre-Trade Checklist & NO_TRADE Gatekeeper API Route.

Read-only paper-trading safety check; never places broker or paper orders.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from api import service as svc

logger = logging.getLogger(__name__)
router = APIRouter(tags=["checklist"])


class ChecklistEvaluateRequest(BaseModel):
    symbol: str
    market: str = "FUTURES"          # FUTURES | NSE | CRYPTO | FOREX
    direction: str = "LONG"          # LONG | SHORT
    strategy_mode: str = "INTRADAY"  # INTRADAY | SWING | COMBINED
    regime: Optional[str] = "UNKNOWN"
    htf_trend: Optional[str] = "UNKNOWN"
    has_ob_zone: bool = False
    has_fvg: bool = False
    has_liquidity_sweep: bool = False
    ltf_structure_event: Optional[str] = "NONE"  # NONE | BOS | CHoCH
    volume_confirmed: bool = False
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    target_price: Optional[float] = None
    capital_inr: Optional[float] = 0.0
    max_risk_pct: Optional[float] = 1.0
    estimated_fees_inr: Optional[float] = 0.0
    estimated_slippage_inr: Optional[float] = 0.0
    open_positions_count: Optional[int] = None
    consecutive_losses_today: Optional[int] = None
    circuit_breaker_active: Optional[bool] = None
    circuit_breaker_reason: Optional[str] = None
    quote_fresh: Optional[bool] = None
    funding_signal: Optional[str] = None
    event_risk: Optional[str] = None
    oi_mode: Optional[str] = None
    setup_tag: Optional[str] = ""
    habit_tag: Optional[str] = ""
    auto_enrich: bool = False


def _hydrate_engine_risk_state(payload: dict) -> dict:
    """Populate open positions, consecutive losses, and circuit-breaker state from PaperTradingEngine."""
    needs_engine = (
        payload.get("open_positions_count") is None
        or payload.get("consecutive_losses_today") is None
        or payload.get("circuit_breaker_active") is None
    )
    if not needs_engine:
        return payload

    try:
        engine = svc._get_engine()
        if payload.get("open_positions_count") is None:
            if hasattr(engine, "get_open_trades"):
                open_pos = engine.get_open_trades()
            else:
                open_pos = getattr(engine, "open_trades", [])
            payload["open_positions_count"] = len(open_pos or [])

        risk_state = engine.get_risk_state() if hasattr(engine, "get_risk_state") else {}
        if not isinstance(risk_state, dict):
            risk_state = {}

        if payload.get("consecutive_losses_today") is None:
            consec = risk_state.get("consecutive_losses")
            if consec is None:
                consec = getattr(engine, "_consecutive_losses", 0)
            payload["consecutive_losses_today"] = int(consec or 0)

        if payload.get("circuit_breaker_active") is None:
            cb_active = risk_state.get("circuit_breaker_active")
            if cb_active is None:
                cb_active = getattr(engine, "_circuit_breaker_active", False)
            payload["circuit_breaker_active"] = bool(cb_active)
            payload["circuit_breaker_reason"] = str(
                risk_state.get("circuit_breaker_reason")
                or getattr(engine, "_circuit_breaker_reason", "")
                or ""
            )
    except Exception as exc:
        logger.warning("[Checklist] Paper engine risk state unavailable (fail-closed): %s", exc)
        payload["risk_state_unavailable"] = True
        payload.setdefault("open_positions_count", 0)
        payload.setdefault("consecutive_losses_today", 0)
        payload.setdefault("circuit_breaker_active", False)
    return payload


@router.post("/api/checklist/evaluate")
async def evaluate_checklist_route(req: ChecklistEvaluateRequest, response: Response):
    from agents.execution.pretrade_checklist import evaluate_pretrade_checklist

    response.headers["Cache-Control"] = "private, no-store, must-revalidate"
    payload = req.model_dump()

    def _hydrate_and_eval():
        _hydrate_engine_risk_state(payload)

        if payload.get("auto_enrich"):
            mkt = str(payload.get("market") or "FUTURES").upper()
            sym = str(payload.get("symbol") or "").upper()
            if mkt == "CRYPTO" and not payload.get("funding_signal"):
                try:
                    from agents.data_ingestion.crypto_derivatives import fetch_crypto_derivatives_snapshot
                    d = fetch_crypto_derivatives_snapshot(sym)
                    payload["funding_signal"] = d.get("funding_signal")
                    payload["oi_mode"] = d.get("oi_mode")
                except Exception as exc:
                    logger.debug("[Checklist] Crypto enrichment skipped: %s", exc)
            elif mkt == "FOREX" and not payload.get("event_risk"):
                try:
                    from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout
                    ev = assess_forex_event_blackout(sym)
                    payload["event_risk"] = ev.get("event_risk")
                except Exception as exc:
                    logger.debug("[Checklist] Forex enrichment skipped: %s", exc)

        verdict = evaluate_pretrade_checklist(payload)
        try:
            from agents.execution.contract_specs import (
                estimate_market_all_in_costs,
                resolve_contract_spec,
                simulate_realistic_fill,
            )
            mkt_hint = str(payload.get("market") or "FUTURES").upper()
            spec = resolve_contract_spec(str(payload.get("symbol") or ""), market_hint=mkt_hint)
            rs = verdict.setdefault("risk_summary", {})
            rs["contract_spec"] = {
                "market": spec.market,
                "tick_size": str(spec.tick_size),
                "lot_size": str(spec.lot_size),
                "qty_step": str(spec.qty_step),
                "spec_source": spec.spec_source,
            }
            ep = payload.get("entry_price")
            tp = payload.get("target_price")
            qty = int(rs.get("suggested_qty") or 0)
            if ep and float(ep) > 0:
                sim_fill = simulate_realistic_fill(
                    str(payload.get("direction") or "LONG"),
                    float(ep),
                    spec=spec,
                    is_entry=True,
                )
                sl_in = payload.get("stop_loss")
                if sl_in and tp and float(sl_in) > 0 and float(tp) > 0:
                    fill_px = float(sim_fill.get("fill_price") or 0.0)
                    d_u = str(payload.get("direction") or "LONG").upper()
                    r_fill = (fill_px - float(sl_in)) if d_u == "LONG" else (float(sl_in) - fill_px)
                    rw_fill = (float(tp) - fill_px) if d_u == "LONG" else (fill_px - float(tp))
                    rr_fill = round(rw_fill / r_fill, 2) if r_fill > 0 else 0.0
                    sim_fill["rr_at_fill"] = rr_fill
                    min_req = 2.0 if str(payload.get("strategy_mode") or "INTRADAY").upper() == "COMBINED" else 1.5
                    if rr_fill + 1e-9 < min_req:
                        rs["fill_rr_below_min"] = True
                        msg = f"FILL_RR_BELOW_MIN: R:R at simulated fill {fill_px} is {rr_fill:.2f}x (< {min_req:.1f}x)."
                        verdict.setdefault("blockers", []).append(msg)
                        verdict["verdict"] = "NO_TRADE"
                        verdict["trade_allowed"] = False
                rs["simulated_entry_fill"] = sim_fill
            if ep and tp and qty > 0:
                rs["all_in_cost_estimate"] = estimate_market_all_in_costs(
                    symbol=str(payload.get("symbol") or ""),
                    direction=str(payload.get("direction") or "LONG"),
                    entry_price=float(ep),
                    exit_price=float(tp),
                    quantity=qty,
                    signal_type=str(payload.get("strategy_mode") or "INTRADAY"),
                    market_hint=mkt_hint,
                )
        except Exception as exc:
            logger.debug("[Checklist] Contract spec enrichment skipped: %s", exc)
        return verdict

    return await asyncio.to_thread(_hydrate_and_eval)


@router.get("/api/analytics/quant-validation")
async def get_quant_validation(
    response: Response,
    n_trials: int = 1,
    confidence_threshold: float = 65.0,
):
    """
    Live Deflated Sharpe Ratio (DSR), Probabilistic Sharpe Ratio (PSR), and
    false-positive attribution computed from closed paper-trade history.
    """
    response.headers["Cache-Control"] = "private, no-store, must-revalidate"

    def _compute():
        from agents.backtester.validation_stats import (
            analyze_false_positives,
            compute_deflated_sharpe,
        )
        history = []
        sharpe = 0.0
        try:
            engine = svc._get_engine()
            history = engine.get_history(limit=500) if hasattr(engine, "get_history") else []
            stats = engine.get_stats() if hasattr(engine, "get_stats") else {}
            sharpe = float((stats or {}).get("sharpe_ratio") or 0.0)
        except Exception as exc:
            logger.warning("[QuantValidation] Engine history unavailable: %s", exc)
            return {
                "status": "unavailable",
                "reason": "PAPER_ENGINE_UNAVAILABLE",
                "deflated_sharpe": None,
                "false_positives": None,
            }

        dsr = compute_deflated_sharpe(
            sharpe,
            n_obs=len(history),
            n_trials=max(1, min(10000, int(n_trials or 1))),
        )
        fp = analyze_false_positives(
            history,
            confidence_threshold=max(0.0, min(100.0, float(confidence_threshold))),
        )
        return {
            "status": "ok",
            "trades_analyzed": len(history),
            "deflated_sharpe": dsr,
            "false_positives": fp,
            "paper_only": True,
        }

    return await asyncio.to_thread(_compute)


class TrackPaperAlertRequest(BaseModel):
    symbol: str
    market: str = "CRYPTO"
    direction: str = "LONG"
    timeframe: str = "1h"
    entry: float
    sl: float
    tp1: float
    tp2: Optional[float] = None
    tp3: Optional[float] = None
    atr: Optional[float] = 0.0
    scaled_out_pct: Optional[int] = 0
    sl_mode: Optional[str] = "ATR"
    sl_basis: Optional[str] = ""
    cost_be_offset: Optional[float] = 0.0
    strategy_variant: Optional[str] = "MANUAL"
    regime_at_entry: Optional[str] = "UNKNOWN"
    quality_score: Optional[float] = None
    auto_log_feedback: bool = True
    trigger_immediately: bool = False
    leverage: Optional[float] = 1.0
    margin_mode: Optional[str] = "ISOLATED"


class DynamicSlTpRequest(BaseModel):
    symbol: str
    market: str = "CRYPTO"
    direction: str = "LONG"
    entry: float
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    volumes: list[float] = []
    atr_override: Optional[float] = None
    ob_low: Optional[float] = None
    ob_high: Optional[float] = None
    sr_supports: list[float] = []
    sr_resistances: list[float] = []
    liquidity_levels: list[float] = []
    pdh: Optional[float] = None
    pdl: Optional[float] = None
    pwh: Optional[float] = None
    pwl: Optional[float] = None
    vwap: Optional[float] = None
    htf_trend: Optional[str] = None
    capital_inr: float = 100000.0
    risk_pct: float = 0.5
    leverage: float = 1.0
    strategy_mode: str = "INTRADAY"
    min_rr: Optional[float] = None
    mode: str = "HYBRID"
    trail_mode: str = "ATR"
    scale_out_tp1_pct: int = 50
    regime_override: Optional[str] = None
    event_risk: Optional[str] = None
    enforce_net_rr_gate: bool = True
    include_live_news: bool = False
    timeframe: str = "1h"
    signal_direction: Optional[str] = None
    current_price: Optional[float] = None
    last_candle_ts: Optional[str] = None
    max_sl_atr: Optional[float] = None
    max_entry_ext_atr: Optional[float] = 1.0
    require_retest: bool = False
    execution_mode: str = "TAKER"


@router.post("/api/risk/dynamic-sl-tp")
async def compute_dynamic_sl_tp_route(req: DynamicSlTpRequest, response: Response):
    """Read-only, paper-only Hybrid Dynamic SL/TP + Decimal sizing + tax BE% calculator."""
    from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan
    from agents.market_intelligence.news_engine import get_market_news_intelligence

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    news_ctx = None
    if req.include_live_news:
        news_ctx = await asyncio.to_thread(get_market_news_intelligence, market=req.market, symbol=req.symbol)
    return await asyncio.to_thread(
        build_dynamic_sl_tp_plan,
        market=req.market,
        symbol=req.symbol,
        direction=req.direction,
        entry=req.entry,
        highs=req.highs,
        lows=req.lows,
        closes=req.closes,
        volumes=req.volumes,
        atr_override=req.atr_override,
        ob_low=req.ob_low,
        ob_high=req.ob_high,
        sr_supports=req.sr_supports,
        sr_resistances=req.sr_resistances,
        liquidity_levels=req.liquidity_levels,
        pdh=req.pdh,
        pdl=req.pdl,
        pwh=req.pwh,
        pwl=req.pwl,
        vwap=req.vwap,
        htf_trend=req.htf_trend,
        capital_inr=req.capital_inr,
        risk_pct=req.risk_pct,
        leverage=req.leverage,
        strategy_mode=req.strategy_mode,
        min_rr=req.min_rr,
        mode=req.mode,
        trail_mode=req.trail_mode,
        scale_out_tp1_pct=req.scale_out_tp1_pct,
        regime_override=req.regime_override,
        event_risk=req.event_risk,
        news_context=news_ctx,
        enforce_net_rr_gate=req.enforce_net_rr_gate,
        timeframe=req.timeframe,
        signal_direction=req.signal_direction,
        current_price=req.current_price,
        last_candle_ts=req.last_candle_ts,
        max_sl_atr=req.max_sl_atr,
        max_entry_ext_atr=req.max_entry_ext_atr,
        require_retest=req.require_retest,
        execution_mode=req.execution_mode,
    )


@router.get("/api/intelligence/news")
async def get_unified_market_news_route(
    response: Response,
    market: str = "CRYPTO",
    symbol: str = "",
    force: bool = False,
):
    """Read-only verified free-RSS news + deterministic sentiment + asset mapping."""
    from agents.market_intelligence.news_engine import get_market_news_intelligence

    response.headers["Cache-Control"] = "public, max-age=60"
    data = await asyncio.to_thread(get_market_news_intelligence, market=market, symbol=symbol, force_refresh=force)
    if data.get("status") == "DATA_UNAVAILABLE":
        response.headers["Cache-Control"] = "no-store"
    return data


@router.get("/api/intelligence/events")
async def get_unified_market_events_route(
    response: Response,
    market: str = "CRYPTO",
    symbol: str = "",
):
    """Read-only scheduled & breaking event risk window assessment (zero fabricated dates)."""
    from agents.market_intelligence.economic_calendar import evaluate_event_risk_window
    from agents.market_intelligence.news_engine import get_market_news_intelligence

    response.headers["Cache-Control"] = "public, max-age=60"
    news = await asyncio.to_thread(get_market_news_intelligence, market=market, symbol=symbol, force_refresh=False)
    res = news.get("event_risk") or evaluate_event_risk_window(market=market, symbol=symbol)
    if res.get("action") == "DATA_UNAVAILABLE":
        response.headers["Cache-Control"] = "no-store"
    return res


@router.get("/api/intelligence/regime")
async def get_unified_market_regime_route(
    response: Response,
    symbol: str = "BTCUSDT",
    market: str = "CRYPTO",
    timeframe: str = "1h",
):
    """Read-only multi-factor regime analysis (ADX14, ATR percentile, BB width, EMA slope)."""
    from agents.execution.dynamic_sl_tp import analyze_regime_details, normalize_market
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    mkt = normalize_market(market)
    response.headers["Cache-Control"] = "public, max-age=60"
    if mkt == "CRYPTO":
        sym_b = symbol.upper().replace("/", "")
        if not sym_b.endswith("USDT"):
            sym_b = f"{sym_b}USDT"
        try:
            raw = await asyncio.to_thread(
                fetch_binance_spot_json,
                f"/api/v3/klines?symbol={sym_b}&interval={timeframe}&limit=100",
                timeout=6.0,
                log=logger,
                context_label="regime",
            )
            if isinstance(raw, list) and len(raw) >= 25:
                h = [float(r[2]) for r in raw]
                l = [float(r[3]) for r in raw]
                c = [float(r[4]) for r in raw]
                v = [float(r[5]) for r in raw]
                details = analyze_regime_details(c, h, l, volumes=v)
                return {"status": "OK", "symbol": sym_b, "market": mkt, "timeframe": timeframe, "source": "BINANCE_SPOT", **details, "paper_only": True}
        except Exception as exc:
            logger.debug("[RegimeAPI] crypto fetch failed: %s", exc)
    elif mkt in ("FOREX", "COMMODITY"):
        try:
            from agents.data_ingestion.forex_fetcher import _fetch_ohlcv_yahoo_chart_v8

            yf_map = {"GOLD": "GC=F", "SILVER": "SI=F", "CRUDEOIL": "CL=F", "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F"}
            sym_q = yf_map.get(symbol.upper(), symbol.upper())
            iv = "1day" if timeframe.lower() in ("1d", "1day") else timeframe.lower()
            df = await asyncio.to_thread(_fetch_ohlcv_yahoo_chart_v8, sym_q, iv, 120)
            if df is not None and not df.empty and len(df) >= 25:
                h = [float(x) for x in df["high"].tolist()]
                l = [float(x) for x in df["low"].tolist()]
                c = [float(x) for x in df["close"].tolist()]
                v = [float(x) for x in df["volume"].tolist()] if "volume" in df.columns else []
                details = analyze_regime_details(c, h, l, volumes=v)
                return {"status": "OK", "symbol": sym_q, "market": mkt, "timeframe": timeframe, "source": "YAHOO_CHART_V8", **details, "paper_only": True}
        except Exception as exc:
            logger.debug("[RegimeAPI] yahoo regime fetch failed: %s", exc)
    response.headers["Cache-Control"] = "no-store"
    return {"status": "DATA_UNAVAILABLE", "symbol": symbol.upper(), "market": mkt, "regime": "UNKNOWN", "paper_only": True}


@router.get("/api/intelligence/backtest-results")
async def get_latest_backtest_results_route(response: Response):
    """Return latest persisted walk-forward benchmark JSON (file first, then DB runtime_state; never fabricated)."""
    import json
    from pathlib import Path
    from db.runtime_state import get_runtime_state

    report_path = Path(__file__).resolve().parents[2] / "reports" / "signal_edge_latest.json"
    if report_path.exists():
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
            response.headers["Cache-Control"] = "public, max-age=120"
            return {"status": "OK", "storage": "file", **data}
        except Exception as exc:
            logger.debug("[BacktestAPI] file read failed: %s", exc)

    try:
        stored = await asyncio.to_thread(get_runtime_state, "backtest_results:v1")
        if isinstance(stored, dict) and isinstance(stored.get("markets"), dict) and stored["markets"]:
            response.headers["Cache-Control"] = "public, max-age=120"
            return {"status": "OK", "storage": "runtime_state", **stored}
    except Exception as exc:
        logger.debug("[BacktestAPI] runtime_state read failed: %s", exc)

    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "DATA_UNAVAILABLE",
        "message": "No persisted benchmark run found in reports/signal_edge_latest.json or runtime_state.",
        "markets": {},
        "paper_only": True,
    }


class BacktestRunRequest(BaseModel):
    market: str = "CRYPTO"          # CRYPTO | NSE_EQUITY | FOREX | COMMODITY
    symbol: str = "BTCUSDT"
    timeframe: str = "1h"           # 15m | 1h | 4h | 1d
    bars: int = 500
    variant: str = "ALL"            # ALL | RAW_TL | V2_FILTERED | V2_OB_CONF | V3_DYNAMIC_SLTP | V3_NO_EARLY_CUT
    cost_bps_rt: Optional[float] = None
    max_hold: int = 24


def _run_on_demand_backtest_sync(req: BacktestRunRequest) -> dict:
    """Run zero-lookahead walk-forward backtest synchronously (runs off event loop via asyncio.to_thread)."""
    import pandas as pd
    from agents.data_ingestion.historical_data import validate_historical_ohlcv
    from agents.execution.dynamic_sl_tp import normalize_market
    from scripts.evaluate_signal_edge import (
        _chronological_splits,
        _fetch_binance,
        _fetch_yahoo_chart,
        _simulate_variant,
        _summarize,
    )

    mkt = normalize_market(req.market)
    if mkt == "INDEX_FUTURES":
        mkt = "NSE_EQUITY"
    tf = str(req.timeframe or "1h").strip().lower()
    if tf not in ("15m", "1h", "4h", "1d"):
        tf = "1h"
    bars_cap = max(100, min(1000, int(req.bars or 500)))
    max_hold = max(4, min(100, int(req.max_hold or 24)))
    sym_raw = str(req.symbol or "").strip().upper()
    if not sym_raw:
        return {"status": "ERROR", "message": "Symbol is required.", "paper_only": True}

    default_cost_bps = {"CRYPTO": 20.0, "NSE_EQUITY": 39.0, "FOREX": 3.0, "COMMODITY": 8.0}
    cost_bps = max(0.0, min(200.0, float(req.cost_bps_rt))) if req.cost_bps_rt is not None else default_cost_bps.get(mkt, 20.0)
    cost_pct = cost_bps / 100.0

    # Resolve symbol & fetch real historical OHLCV (zero synthetic bars)
    bars_data = None
    source = "UNKNOWN"
    resolved_sym = sym_raw
    if mkt == "CRYPTO":
        resolved_sym = sym_raw.replace("/", "")
        if not resolved_sym.endswith("USDT"):
            resolved_sym = f"{resolved_sym}USDT"
        source = "BINANCE_SPOT"
        bars_data = _fetch_binance(resolved_sym, tf, bars_cap)
    elif mkt == "FOREX":
        clean_fx = sym_raw.replace("/", "").replace("_", "")
        resolved_sym = clean_fx if clean_fx.endswith("=X") else f"{clean_fx}=X"
        rng = "2y" if tf == "1d" else ("1mo" if tf == "15m" else "60d")
        yf_tf = "1h" if tf == "4h" else tf
        source = "YAHOO_CHART_V8"
        bars_data = _fetch_yahoo_chart(resolved_sym, rng, yf_tf, bars_cap)
    elif mkt == "COMMODITY":
        comm_map = {
            "GOLD": "GC=F", "XAU/USD": "GC=F", "XAUUSD": "GC=F",
            "SILVER": "SI=F", "XAG/USD": "SI=F", "XAGUSD": "SI=F",
            "CRUDEOIL": "CL=F", "WTI": "CL=F", "BRENT": "BZ=F",
            "NATURALGAS": "NG=F", "COPPER": "HG=F",
        }
        resolved_sym = comm_map.get(sym_raw, sym_raw)
        rng = "2y" if tf == "1d" else ("1mo" if tf == "15m" else "60d")
        yf_tf = "1h" if tf == "4h" else tf
        source = "YAHOO_CHART_V8"
        bars_data = _fetch_yahoo_chart(resolved_sym, rng, yf_tf, bars_cap)
    else:  # NSE_EQUITY
        resolved_sym = sym_raw if sym_raw.endswith((".NS", ".BO")) or sym_raw.startswith("^") else f"{sym_raw}.NS"
        rng = "5y" if tf == "1d" else ("1mo" if tf == "15m" else "60d")
        yf_tf = "1h" if tf == "4h" else tf
        source = "YAHOO_CHART_V8"
        bars_data = _fetch_yahoo_chart(resolved_sym, rng, yf_tf, bars_cap)

    if not bars_data or len(bars_data.get("c") or []) < 60:
        return {
            "status": "DATA_UNAVAILABLE",
            "market": mkt,
            "symbol": resolved_sym,
            "timeframe": tf,
            "source": source,
            "message": f"Insufficient real historical bars for {resolved_sym} ({tf}) from {source} (need >= 60 bars).",
            "paper_only": True,
        }

    # Optional 4h aggregation note if Yahoo returned 1h bars
    effective_tf = ("1h" if (mkt != "CRYPTO" and tf == "4h") else tf)
    df_val = pd.DataFrame({
        "timestamp": bars_data["t"],
        "open": bars_data["o"],
        "high": bars_data["h"],
        "low": bars_data["l"],
        "close": bars_data["c"],
        "volume": bars_data["v"],
    })
    dq = validate_historical_ohlcv(df_val, symbol=resolved_sym, timeframe=effective_tf, source=source)

    all_variants = ("RAW_TL", "V2_FILTERED", "V2_OB_CONF", "V3_DYNAMIC_SLTP", "V3_NO_EARLY_CUT")
    req_var = str(req.variant or "ALL").strip().upper()
    run_variants = all_variants if req_var == "ALL" else ((req_var,) if req_var in all_variants else all_variants)

    results = {}
    trades_by_var = {}
    for var in run_variants:
        tr = _simulate_variant(
            bars_data,
            var,
            cost_pct=cost_pct,
            market=mkt,
            symbol=resolved_sym,
            max_hold=max_hold,
        )
        trades_by_var[var] = tr
        s = _summarize(tr, n_trials=len(all_variants))
        s["splits"] = _chronological_splits(tr)
        results[var] = s

    primary_var = "V3_DYNAMIC_SLTP" if "V3_DYNAMIC_SLTP" in trades_by_var else run_variants[0]
    recent_trades = [
        {
            "decision_ts": t["decision_ts"],
            "direction": t["direction"],
            "regime": t["regime"],
            "hold_bars": t["hold_bars"],
            "exit_reason": t["exit_reason"],
            "net_r": round(float(t["net_r"]), 3),
        }
        for t in trades_by_var.get(primary_var, [])[-50:]
    ]

    return {
        "status": "OK",
        "market": mkt,
        "symbol": resolved_sym,
        "timeframe": effective_tf,
        "requested_timeframe": tf,
        "bars_loaded": len(bars_data["c"]),
        "date_start": bars_data["t"][0].isoformat(),
        "date_end": bars_data["t"][-1].isoformat(),
        "source": source,
        "cost_bps_rt": cost_bps,
        "max_hold": max_hold,
        "data_quality": {
            "quality_pct": dq.get("quality_pct"),
            "data_quality_tag": dq.get("data_quality_tag"),
            "ohlc_violations": dq.get("ohlc_violations"),
            "duplicate_count": dq.get("duplicate_count"),
            "open_interest_status": dq.get("open_interest_status"),
        },
        "primary_variant": primary_var,
        "results": results,
        "recent_trades_by_variant": {
            v: [
                {
                    "decision_ts": t["decision_ts"],
                    "direction": t["direction"],
                    "regime": t["regime"],
                    "hold_bars": t["hold_bars"],
                    "exit_reason": t["exit_reason"],
                    "net_r": round(float(t["net_r"]), 3),
                }
                for t in trades_by_var[v][-50:]
            ]
            for v in run_variants
        },
        "recent_trades": recent_trades,
        "disclaimer": "Historical walk-forward paper simulation with gap-through SL & SL-first collisions. Not a guarantee of future returns.",
        "paper_only": True,
    }


@router.post("/api/intelligence/backtest/run")
async def run_on_demand_backtest_route(req: BacktestRunRequest, response: Response):
    """Run an on-demand zero-lookahead walk-forward backtest on real historical OHLCV."""
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(_run_on_demand_backtest_sync, req)


@router.get("/api/paper-alerts")
async def get_paper_alerts_route(response: Response, limit: int = 25):
    """List tracked paper signal alerts & TP1/TP2/SL lifecycle timelines."""
    from agents.execution.signal_lifecycle import list_paper_alerts

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(list_paper_alerts, limit)


def _enrich_alert_metadata_from_bars(payload: dict) -> dict:
    """Populate real deterministic `regime_at_entry` + `quality_score` from completed bars when missing."""
    import os

    out = dict(payload)
    reg_raw = str(out.get("regime_at_entry") or "UNKNOWN").strip().upper()
    qs_raw = out.get("quality_score")
    needs_reg = reg_raw in ("", "UNKNOWN", "NONE")
    needs_qs = qs_raw is None or (isinstance(qs_raw, (int, float)) and float(qs_raw) <= 0.0)
    if not (needs_reg or needs_qs):
        out.setdefault("metadata_source", "CLIENT")
        return out
    if os.getenv("PYTEST_CURRENT_TEST"):
        return out

    mkt = str(out.get("market") or "CRYPTO").strip().upper()
    sym = str(out.get("symbol") or "").strip().upper()
    tf = str(out.get("timeframe") or "1h").strip().lower()
    direction = str(out.get("direction") or "LONG").strip().upper()
    if not sym:
        return out
    try:
        from agents.execution.dynamic_sl_tp import analyze_regime_details
        from agents.market_intelligence.chart_patterns import analyze_technical_confluence
        from scripts.evaluate_signal_edge import _drop_forming_bars, _fetch_binance, _fetch_yahoo_chart

        bars = None
        if mkt == "CRYPTO":
            b_sym = sym.replace("/", "")
            if not b_sym.endswith("USDT"):
                b_sym = f"{b_sym}USDT"
            b_tf = tf if tf in ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"
            bars = _fetch_binance(b_sym, b_tf, 120)
        elif mkt == "FOREX":
            c = sym.replace("/", "").replace("_", "")
            yf_sym = f"{c}=X" if len(c) == 6 and not c.endswith("=X") else sym
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            bars = _fetch_yahoo_chart(yf_sym, "60d" if yf_tf != "1d" else "1y", yf_tf, 120)
        elif mkt == "COMMODITY":
            yf_map = {"GOLD": "GC=F", "SILVER": "SI=F", "CRUDEOIL": "CL=F", "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F"}
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            bars = _fetch_yahoo_chart(yf_map.get(sym, sym), "60d" if yf_tf != "1d" else "1y", yf_tf, 120)
        if not bars or len(bars.get("c") or []) < 25:
            return out
        bars, _ = _drop_forming_bars(bars, tf)
        if len(bars.get("c") or []) < 25:
            return out

        if needs_reg:
            reg_info = analyze_regime_details(
                closes=bars["c"],
                highs=bars["h"],
                lows=bars["l"],
                volumes=bars.get("v") or (),
            )
            reg_name = str(reg_info.get("regime") or "").strip().upper()
            if reg_name and reg_name != "UNKNOWN":
                out["regime_at_entry"] = reg_name
        if needs_qs:
            ta = analyze_technical_confluence(
                opens=bars["o"], highs=bars["h"], lows=bars["l"], closes=bars["c"],
                volumes=bars.get("v") or (), proposed_direction=direction,
            )
            if ta.get("status") == "OK":
                b_sc = int(ta.get("bull_score") or 0)
                s_sc = int(ta.get("bear_score") or 0)
                diff = (b_sc - s_sc) if direction == "LONG" else (s_sc - b_sc)
                out["quality_score"] = float(max(10, min(95, 50 + diff * 6)))
        out["metadata_source"] = "AUTO_ENRICHED_BARS"
    except Exception as exc:
        logger.debug("[PaperAlerts] Auto metadata enrich skipped for %s: %s", sym, exc)
    return out


@router.post("/api/paper-alerts/track")
async def track_paper_alert_route(req: TrackPaperAlertRequest, response: Response):
    """Register a validated paper setup (min R:R >= 1.5x, strict geometry)."""
    from agents.execution.signal_lifecycle import format_signal_card_text, track_paper_signal

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    payload = await asyncio.to_thread(_enrich_alert_metadata_from_bars, req.model_dump())
    try:
        alert = await asyncio.to_thread(track_paper_signal, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "tracked", "alert": alert, "card_text": format_signal_card_text(alert), "paper_only": True}


@router.get("/api/intelligence/ta-analysis")
async def get_ta_analysis_route(
    response: Response,
    market: str = "CRYPTO",
    symbol: str = "BTCUSDT",
    timeframe: str = "1h",
    direction: str = "",
):
    """Unified zero-lookahead TA, chart-pattern, MACD/RSI-divergence & live RSS news analysis."""
    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"

    def _run():
        from agents.market_intelligence.chart_patterns import analyze_technical_confluence
        from agents.market_intelligence.news_engine import get_market_news_intelligence
        from scripts.evaluate_signal_edge import _drop_forming_bars, _fetch_binance, _fetch_yahoo_chart

        mkt_u = str(market or "CRYPTO").strip().upper()
        sym_u = str(symbol or "BTCUSDT").strip().upper()
        tf = str(timeframe or "1h").strip().lower()
        bars = None
        src = "DATA_UNAVAILABLE"

        if mkt_u == "CRYPTO":
            b_sym = sym_u.replace("/", "")
            if not b_sym.endswith("USDT"):
                b_sym = f"{b_sym}USDT"
            b_tf = tf if tf in ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"
            bars = _fetch_binance(b_sym, b_tf, 260)
            src = "BINANCE_SPOT_COMPLETED"
        else:
            yf_sym = sym_u
            if mkt_u == "FOREX":
                c = sym_u.replace("/", "").replace("_", "")
                yf_sym = f"{c}=X" if len(c) == 6 and not c.endswith("=X") else sym_u
            elif mkt_u == "COMMODITY":
                yf_map = {"GOLD": "GC=F", "SILVER": "SI=F", "CRUDEOIL": "CL=F", "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F"}
                yf_sym = yf_map.get(sym_u, sym_u)
            elif mkt_u in ("NSE_EQUITY", "ORDERBLOCK", "FNO", "INDEX_MOVERS"):
                idx_map = {"NIFTY": "^NSEI", "NIFTY50": "^NSEI", "BANKNIFTY": "^NSEBANK", "SENSEX": "^BSESN"}
                clean = sym_u.replace("FUT", "").strip()
                yf_sym = idx_map.get(clean, sym_u if (sym_u.startswith("^") or sym_u.endswith(".NS")) else f"{clean}.NS")
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            yf_rng = "60d" if yf_tf != "1d" else "2y"
            bars = _fetch_yahoo_chart(yf_sym, yf_rng, yf_tf, 260)
            src = f"YAHOO_CHART_V8_DELAYED ({yf_sym})"

        if bars:
            bars, dropped = _drop_forming_bars(bars, tf)
        else:
            dropped = 0

        if not bars or len(bars.get("c") or []) < 20:
            ta = {
                "status": "DATA_UNAVAILABLE",
                "ta_bias": "UNKNOWN",
                "htf_bias": "UNKNOWN",
                "mtf_aligned": None,
                "patterns": [],
                "all_patterns_count": 0,
                "candle_patterns": [],
                "divergences": [],
                "conflicts": [],
                "bullish_evidence": [],
                "bearish_evidence": [],
                "paper_only": True,
            }
        else:
            htf_closes = []
            try:
                if mkt_u == "CRYPTO" and tf in ("5m", "15m", "30m", "1h"):
                    hb = _fetch_binance(b_sym, "4h", 90)
                    if hb:
                        hb, _ = _drop_forming_bars(hb, "4h")
                        htf_closes = hb.get("c") or []
                elif mkt_u != "CRYPTO" and tf in ("5m", "15m", "30m", "1h", "4h"):
                    hb = _fetch_yahoo_chart(yf_sym, "1y", "1d", 120)
                    if hb:
                        hb, _ = _drop_forming_bars(hb, "1d")
                        htf_closes = hb.get("c") or []
            except Exception:
                htf_closes = []

            ta = analyze_technical_confluence(
                opens=bars["o"],
                highs=bars["h"],
                lows=bars["l"],
                closes=bars["c"],
                volumes=bars["v"],
                proposed_direction=direction,
                htf_closes=htf_closes,
            )
            ta["source"] = src
            ta["forming_bars_dropped"] = dropped
            ta["last_completed_bar_ts"] = bars["t"][-1].isoformat() if bars.get("t") else None

        news = get_market_news_intelligence(market=mkt_u, symbol=sym_u)
        derivatives = None
        if mkt_u == "CRYPTO":
            try:
                from agents.data_ingestion.crypto_derivatives import fetch_crypto_derivatives_snapshot

                derivatives = fetch_crypto_derivatives_snapshot(sym_u)
            except Exception as d_exc:
                logger.debug("[TAAnalysis] Crypto derivatives skipped for %s: %s", sym_u, d_exc)

        cot_positioning = None
        global_session = None
        spot_gold_paxg = None
        if mkt_u in ("FOREX", "COMMODITY"):
            try:
                from agents.macro.cot_fetcher import get_cached_cot_summary

                cot_positioning = get_cached_cot_summary(sym_u, allow_live_refresh=True)
            except Exception:
                cot_positioning = {"status": "UNAVAILABLE"}
        if mkt_u == "COMMODITY":
            try:
                from agents.data_ingestion.commodity_fetcher import get_global_commodity_session_status

                global_session = get_global_commodity_session_status()
            except Exception:
                global_session = None
            if sym_u in ("GOLD", "GC=F", "XAUUSD", "XAU/USD"):
                try:
                    pb = _fetch_binance("PAXGUSDT", "1h", 30)
                    if pb and pb.get("c"):
                        pb, _ = _drop_forming_bars(pb, "1h")
                        if pb.get("c"):
                            spot_gold_paxg = {
                                "symbol": "PAXGUSDT",
                                "price": round(float(pb["c"][-1]), 2),
                                "volume_1h": round(float(pb["v"][-1]), 2),
                                "source": "BINANCE_SPOT_PAXG_PROXY (not COMEX/MCX)",
                                "as_of_utc": pb["t"][-1].isoformat(),
                            }
                except Exception:
                    spot_gold_paxg = None
        return {
            "status": "OK" if ta.get("status") == "OK" else "DEGRADED",
            "market": mkt_u,
            "symbol": sym_u,
            "timeframe": tf,
            "ta": ta,
            "derivatives": derivatives,
            "cot_positioning": cot_positioning,
            "global_session": global_session,
            "spot_gold_paxg": spot_gold_paxg,
            "news": {
                "status": news.get("status"),
                "sentiment": news.get("sentiment"),
                "sentiment_score": news.get("sentiment_score"),
                "impact": news.get("impact"),
                "event_risk": news.get("event_risk"),
                "source_health": news.get("source_health"),
                "fresh_count": (news.get("stats") or {}).get("fresh_count", 0),
                "top_items": (news.get("items") or [])[:6],
            },
            "paper_only": True,
        }

    return await asyncio.to_thread(_run)


@router.get("/api/intelligence/learning-status")
async def get_learning_status_route(response: Response):
    """Per-market self-learning status across all 6 market terminals (honest, paper-only)."""
    from agents.analytics.feedback_loop import get_multi_market_learning_status

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(get_multi_market_learning_status)


@router.post("/api/paper-alerts/check-all")
async def check_all_paper_alerts_route(response: Response, limit: int = 25):
    """Evaluate all open tracked paper alerts across all 6 markets and log closed outcomes."""
    from agents.execution.signal_lifecycle import check_all_open_paper_alerts

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    return await asyncio.to_thread(check_all_open_paper_alerts, limit)


@router.post("/api/paper-alerts/{alert_id}/check")
async def check_paper_alert_route(alert_id: str, response: Response):
    """Evaluate a tracked alert against the latest Binance 5m bar (SL-first)."""
    from agents.execution.signal_lifecycle import check_paper_alert, format_signal_card_text

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    updated, new_events = await asyncio.to_thread(check_paper_alert, alert_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    return {
        "status": "ok",
        "alert": updated,
        "new_events": new_events,
        "card_text": format_signal_card_text(updated),
        "paper_only": True,
    }


class ClosePaperAlertRequest(BaseModel):
    exit_price: Optional[float] = None
    reason: str = "MANUAL_EXIT"


@router.post("/api/paper-alerts/{alert_id}/close")
async def close_paper_alert_route(alert_id: str, req: ClosePaperAlertRequest, response: Response):
    """Cancel a PENDING alert or close an ACTIVE/TP1_HIT paper alert manually (paper-only)."""
    from agents.execution.signal_lifecycle import format_signal_card_text, manual_close_paper_alert

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    updated, code = await asyncio.to_thread(
        manual_close_paper_alert,
        alert_id,
        exit_price=req.exit_price,
        reason=req.reason,
    )
    if code == "NOT_FOUND" or updated is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    if code != "OK":
        raise HTTPException(status_code=400, detail=f"Cannot close alert ({code}).")
    return {
        "status": updated["status"],
        "alert": updated,
        "card_text": format_signal_card_text(updated),
        "paper_only": True,
    }


@router.post("/api/paper-alerts/{alert_id}/breakeven")
async def breakeven_paper_alert_route(alert_id: str, response: Response):
    """Tighten SL on an ACTIVE/TP1_HIT paper alert to fee-adjusted breakeven (never loosens)."""
    from agents.execution.signal_lifecycle import format_signal_card_text, move_alert_sl_to_breakeven

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    updated, code = await asyncio.to_thread(move_alert_sl_to_breakeven, alert_id)
    if code == "NOT_FOUND" or updated is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    if code not in ("OK", "ALREADY_AT_OR_BETTER_THAN_BE"):
        raise HTTPException(status_code=400, detail=f"Cannot move SL to BE ({code}).")
    return {
        "status": code,
        "alert": updated,
        "card_text": format_signal_card_text(updated),
        "paper_only": True,
    }


@router.post("/api/paper-alerts/{alert_id}/send-telegram")
async def send_paper_alert_telegram_route(alert_id: str, response: Response):
    """Optionally push a tracked paper signal card via the free Telegram Bot API."""
    from agents.execution.signal_lifecycle import format_signal_card_text, get_paper_alert
    from agents.notifications.telegram_alerts import send_paper_lifecycle_text

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    alert = await asyncio.to_thread(get_paper_alert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    card_text = format_signal_card_text(alert)
    res = await asyncio.to_thread(send_paper_lifecycle_text, alert["symbol"], alert["status"], card_text)
    return {**res, "alert_id": alert_id, "card_text": card_text, "paper_only": True}


@router.delete("/api/paper-alerts/{alert_id}")
async def delete_paper_alert_route(alert_id: str, response: Response):
    """Delete a single tracked paper alert."""
    from agents.execution.signal_lifecycle import delete_paper_alert

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    removed = await asyncio.to_thread(delete_paper_alert, alert_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Paper alert not found.")
    return {"status": "deleted", "alert_id": alert_id, "paper_only": True}


@router.delete("/api/paper-alerts")
async def clear_closed_paper_alerts_route(response: Response):
    """Clear only finalized (TP2_HIT / SL_HIT / BE_TRAIL_EXIT) alerts; keeps active ones."""
    from agents.execution.signal_lifecycle import clear_closed_paper_alerts

    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
    removed_count = await asyncio.to_thread(clear_closed_paper_alerts)
    return {"status": "ok", "removed_count": removed_count, "paper_only": True}

