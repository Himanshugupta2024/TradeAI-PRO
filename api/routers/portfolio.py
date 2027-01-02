"""
TradeAI PRO — Portfolio & Paper Trading Domain Router.
======================================================
Routes:
  - GET /api/trades
  - GET /api/track-record
  - GET /api/paper/scorecard
  - POST /api/paper/resolve
  - POST /api/paper/trade
  - GET /api/paper/open
  - POST /api/paper/close/{trade_id}
  - POST /api/paper/close-bulk
  - POST /api/paper/capital
  - POST /api/paper/reset
  - GET /api/portfolio
  - GET /api/performance
"""

from __future__ import annotations

import os
import sys
import time
import json
import math
import logging
import asyncio
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo
from typing import Optional, List, Dict, Any

import numpy as np
import pandas as pd
from pydantic import BaseModel
from fastapi import APIRouter, Query, HTTPException, Depends, Response
from fastapi.responses import JSONResponse

from config import settings
import api.service as svc
from api.schemas import RiskStateResponse
from api.security import require_admin, get_authenticated_account
from api.data_honesty import price_decimals, mark_trade_pricing
from agents.execution.paper_trading import (
    PaperTradingEngine,
    PaperTrade,
    classify_legacy_trade,
    validate_trade_geometry,
)
from agents.execution.market_control import is_crypto_forex_enabled, is_crypto_research_allowed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["portfolio", "paper"])


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except Exception:
        return float(default)


def _safe_div(num: float, den: float) -> float:
    if den == 0 or den is None:
        return 0.0
    try:
        return float(num) / float(den)
    except Exception:
        return 0.0


async def _get_account_engine(account_id: str, *, force_sync: bool = False):
    """Fetch account engine off the event loop and optionally force-sync from DB."""
    engine = await asyncio.to_thread(svc.get_engine_for_account, account_id)
    if force_sync and engine is not None and callable(getattr(engine, "sync_from_db", None)):
        sync_helper = getattr(svc, "_sync_engine_from_db", None)
        if callable(sync_helper):
            await asyncio.to_thread(sync_helper, engine, force=True)
    return engine


async def _get_default_engine(*, force_sync: bool = False):
    """Fetch default engine off the event loop and optionally force-sync from DB."""
    engine = await asyncio.to_thread(svc._get_engine)
    if force_sync and engine is not None and callable(getattr(engine, "sync_from_db", None)):
        sync_helper = getattr(svc, "_sync_engine_from_db", None)
        if callable(sync_helper):
            await asyncio.to_thread(sync_helper, engine, force=True)
    return engine


@router.get("/api/trades")
async def get_trades(
    limit: int = Query(50, le=100),
    include_legacy: bool = Query(True, description="Include LEGACY_EXCLUDED quarantined historical rows"),
    account_id: str = Depends(get_authenticated_account),
):
    """Get recent trade history from real paper trading engine (newest first)."""
    engine = await _get_account_engine(account_id)
    raw_history = await asyncio.to_thread(engine.get_history, limit)
    enriched = []
    for t in raw_history:
        d = dict(t)
        dq, dq_reason = classify_legacy_trade(d)
        d["data_quality"] = dq
        if dq_reason:
            d["exclusion_reason"] = dq_reason
        if not include_legacy and dq == "LEGACY_EXCLUDED":
            continue
        init_sl = float(d.get("initial_stop_loss") or d.get("stop_raw") or 0.0)
        if init_sl > 0:
            d["initial_stop_loss"] = init_sl
        d["trailing_stop_active"] = bool(init_sl > 0 and abs(float(d.get("stop_loss") or 0.0) - init_sl) > 1e-4)
        exit_t = d.get("exit_time")
        entry_t = d.get("entry_time")
        d.setdefault("timestamp", exit_t or entry_t or "")
        d.setdefault("exit_reason", d.get("status") or "")

        # Calculate human-readable duration
        duration_human = "—"
        if entry_t and exit_t:
            try:
                t0 = datetime.fromisoformat(str(entry_t).replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(str(exit_t).replace("Z", "+00:00"))
                diff_sec = max(0.0, (t1 - t0).total_seconds())
                if diff_sec < 60:
                    duration_human = f"{int(diff_sec)}s"
                elif diff_sec < 3600:
                    duration_human = f"{int(diff_sec // 60)}m"
                elif diff_sec < 86400:
                    h = int(diff_sec // 3600)
                    m = int((diff_sec % 3600) // 60)
                    duration_human = f"{h}h {m}m" if m > 0 else f"{h}h"
                else:
                    days = int(diff_sec // 86400)
                    h = int((diff_sec % 86400) // 3600)
                    duration_human = f"{days}d {h}h" if h > 0 else f"{days}d"
            except Exception:
                duration_human = "—"
        d["duration_human"] = duration_human
        enriched.append(d)

    # Return newest trades first
    return {"trades": list(reversed(enriched))}

@router.get("/api/track-record")

async def get_track_record(limit: int = Query(1000, le=2000)):

    """Public, unfiltered PAPER_FORWARD record — unified with canonical Performance engine."""

    from api.track_record import build_track_record

    try:

        engine = await _get_default_engine()

        history = await asyncio.to_thread(engine.get_history, limit)

        record = build_track_record(
            history,
            initial_capital=getattr(engine, "initial_capital", None),
            persisted_capital=getattr(engine, "capital", None),
            persisted_equity_history=engine.get_equity_curve() if hasattr(engine, "get_equity_curve") else None,
            persisted_daily_pnl=getattr(engine, "_daily_pnl", None),
        )

        record["status"] = "ok"

        return record

    except Exception as exc:

        logger.error("Track record unavailable: %s", exc)

        fallback = build_track_record([], initial_capital=None)

        fallback["status"] = "unavailable"

        fallback["error"] = str(exc)

        return fallback


@router.get("/api/track-record/export", dependencies=[Depends(require_admin)])
async def export_track_record(format: str = Query("json", pattern="^(json|csv)$"), limit: int = Query(1000, le=2000)):
    """Admin-only export of verified PAPER_FORWARD closed trade records (CSV or JSON)."""
    import csv
    import io
    from fastapi.responses import PlainTextResponse
    from api.track_record import build_track_record

    engine = await _get_default_engine()
    history = await asyncio.to_thread(engine.get_history, limit)
    record = build_track_record(
        history,
        initial_capital=getattr(engine, "initial_capital", None),
        persisted_capital=getattr(engine, "capital", None),
        persisted_equity_history=engine.get_equity_curve() if hasattr(engine, "get_equity_curve") else None,
        persisted_daily_pnl=getattr(engine, "_daily_pnl", None),
    )
    if format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["# PAPER_TRADING_ONLY", "calculation_version=" + str(record.get("calculation_version")), "reconciliation=" + str(record.get("reconciliation_status"))])
        cols = ["trade_id", "signal_id", "symbol", "market", "direction", "strategy", "entry_time", "exit_time", "quantity", "entry_price", "exit_price", "gross_pnl", "estimated_costs", "net_pnl", "cost_basis", "classification", "data_source"]
        writer.writerow(cols)
        for tr in record.get("trades", []):
            writer.writerow([tr.get(c, "") for c in cols])
        return PlainTextResponse(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="tradeai_paper_track_record.csv"',
                "Cache-Control": "private, no-cache, no-store, must-revalidate",
            },
        )
    return JSONResponse(
        content=record,
        headers={"Cache-Control": "private, no-cache, no-store, must-revalidate"},
    )

@router.get("/api/risk/state", response_model=RiskStateResponse)
async def get_risk_state():

    """Get current execution risk state (heat, drawdown, circuit breaker)."""

    engine = await _get_default_engine()

    return await asyncio.to_thread(engine.get_risk_state)

@router.get("/api/ai/weights")

async def get_ai_weight_state():

    """Expose dynamic ensemble weight state for monitoring and debugging."""

    try:

        from agents.ai_engine.ensemble import get_dynamic_weight_state

        return get_dynamic_weight_state()

    except Exception as exc:

        logger.error("AI weight state error: %s", exc)

        return JSONResponse(status_code=500, content={"error": str(exc)})

@router.post("/api/risk/reset-circuit", dependencies=[Depends(require_admin)])

async def reset_risk_circuit(rebase_capital: bool = Query(False)):

    """Manually reset circuit breaker and consecutive-loss pause.

    Use rebase_capital=true to set current capital as new drawdown baseline.

    """

    engine = await _get_default_engine(force_sync=True)

    state = await asyncio.to_thread(engine.reset_circuit_breaker, rebase_capital=rebase_capital)

    return {"ok": True, "risk": state}

@router.get("/api/paper/scorecard")

async def get_paper_scorecard():

    """Return summary scorecard for the paper trading banner in the dashboard."""

    try:

        engine = await _get_default_engine()

        stats = await asyncio.to_thread(engine.get_stats)

        open_cnt = len(engine.open_trades)

        total_closed = stats.get("total_trades", 0)

        win_rate = stats.get("win_rate")

        if total_closed >= 30 and win_rate is not None and win_rate >= 55.0:

            unlock_level = "green"

            validated = True

            msg = "Strategy validated (WR ≥ 55% over 30+ trades)"

        elif total_closed >= 15 and win_rate is not None and win_rate >= 50.0:

            unlock_level = "orange"

            validated = False

            msg = f"Good progress ({total_closed}/30 trades, WR: {win_rate:.1f}%)"

        elif total_closed >= 10 and win_rate is not None and win_rate < 45.0:

            unlock_level = "red"

            validated = False

            msg = f"Low win rate ({win_rate:.1f}% over {total_closed} trades)"

        else:

            unlock_level = "grey"

            validated = False

            msg = f"Building sample ({total_closed}/30 paper trades)"

        return {

            "enabled": True,

            "total_trades": total_closed,

            "open_trades": open_cnt,

            "win_rate_pct": win_rate if total_closed > 0 else None,

            "unlock_level": unlock_level,

            "unlock_message": msg,

            "validated": validated,

            "capital": stats.get("capital", 0),

            "total_pnl": stats.get("total_pnl", 0),

        }

    except Exception as exc:

        logger.error("Paper scorecard endpoint error: %s", exc)

        return {

            "enabled": True,

            "total_trades": 0,

            "open_trades": 0,

            "win_rate_pct": None,

            "unlock_level": "grey",

            "unlock_message": "Initializing paper trading...",

            "validated": False,

        }

@router.post("/api/paper/resolve", dependencies=[Depends(require_admin)])

async def resolve_paper_trades():

    """Resolve open paper trades against latest cached prices."""

    try:

        engine = await _get_default_engine(force_sync=True)

        prices = {}

        for sym, d in list(svc._market_data.items()):

            if isinstance(d, dict) and "close" in d:

                close_v = _safe_float(d.get("close"), 0.0)
                if close_v > 0 and math.isfinite(close_v):
                    high_v = _safe_float(d.get("high"), close_v)
                    low_v = _safe_float(d.get("low"), close_v)
                    prices[sym] = {
                        "high": high_v if high_v > 0 and math.isfinite(high_v) else close_v,
                        "low": low_v if low_v > 0 and math.isfinite(low_v) else close_v,
                        "close": close_v,
                    }

            elif hasattr(d, "iloc") and not d.empty and "close" in d.columns:

                last_row = d.iloc[-1]
                close_v = _safe_float(last_row.get("close"), 0.0)
                if close_v > 0 and math.isfinite(close_v):
                    high_v = _safe_float(last_row.get("high"), close_v) if "high" in d.columns else close_v
                    low_v = _safe_float(last_row.get("low"), close_v) if "low" in d.columns else close_v
                    prices[sym] = {
                        "high": high_v if high_v > 0 and math.isfinite(high_v) else close_v,
                        "low": low_v if low_v > 0 and math.isfinite(low_v) else close_v,
                        "close": close_v,
                    }

        closed = await asyncio.to_thread(engine.update_prices, prices)

        return {

            "ok": True,

            "resolved": len(closed) if closed else 0,

            "remaining_open": len(engine.open_trades),

        }

    except Exception as exc:

        logger.error("Resolve paper trades error: %s", exc)

        return {"ok": False, "resolved": 0, "remaining_open": 0, "error": str(exc)}

@router.post("/api/paper/trade", dependencies=[Depends(require_admin)])

async def place_paper_trade_endpoint(payload: dict, account_id: str = Depends(get_authenticated_account)):

    """Manually place a paper trade from the dashboard."""

    symbol = str(payload.get("symbol") or "").strip().upper()

    direction = str(payload.get("direction") or "LONG").strip().upper()

    try:

        entry = float(payload.get("entry") or 0.0)

        stop_loss = float(payload.get("stop_loss") or 0.0)

        target = float(payload.get("target") or 0.0)

        atr = float(payload.get("atr") or 0.0)

    except (ValueError, TypeError):

        return JSONResponse(

            status_code=400,

            content={"error": "Invalid numerical values for entry, stop_loss, or target."},

        )

    strategy = str(payload.get("strategy") or "MANUAL")

    regime = str(payload.get("regime") or "TRENDING")

    confidence = float(payload.get("confidence") or payload.get("ai_confidence") or 0.0)

    rsi_at_entry = float(payload.get("rsi") or payload.get("rsi_at_entry") or 0.0)

    volume_above_avg = bool(payload.get("volume_above_avg", False))

    min_rr = float(payload.get("min_rr") or 0.0) if payload.get("min_rr") else None

    if not symbol or entry <= 0 or stop_loss <= 0 or target <= 0:
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid trade details: symbol, entry, stop_loss, and target must be > 0."},
        )

    if abs(entry - stop_loss) < 1e-4 or abs(entry - target) < 1e-4:
        return JSONResponse(
            status_code=400,
            content={"error": "Degenerate trade geometry: entry, stop_loss, and target must be distinct levels."},
        )

    norm_dir = "LONG" if direction in ("LONG", "BUY") else ("SHORT" if direction in ("SHORT", "SELL") else None)

    if not norm_dir:

        return JSONResponse(

            status_code=400,

            content={"error": f"Invalid trade direction '{direction}'. Must be LONG or SHORT."},

        )

    if norm_dir == "LONG":

        if not (stop_loss < entry < target):

            return JSONResponse(

                status_code=400,

                content={

                    "error": f"Invalid trade geometry for LONG: stop_loss ({stop_loss}) must be below entry ({entry}), and target ({target}) must be above entry."

                },

            )

    else:

        if not (target < entry < stop_loss):

            return JSONResponse(

                status_code=400,

                content={

                    "error": f"Invalid trade geometry for SHORT: target ({target}) must be below entry ({entry}), and stop_loss ({stop_loss}) must be above entry."

                },

            )

    direction = norm_dir

    engine = await _get_account_engine(account_id, force_sync=True)

    # Explicit zero-capital safeguard before running entry gate (preserves clear rejection reason).
    if float(getattr(engine, "capital", 0.0) or 0.0) <= 0.0:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Insufficient capital to open a new paper trade (capital <= 0).",
                "verdict": "NO_TRADE",
                "code": "INSUFFICIENT_CAPITAL",
                "risk_state": engine.get_risk_state(),
            },
        )

    # Enforce unified fail-closed entry gate (15m block, negative-edge veto, fill R:R, BTC/ETH/SOL >1% cluster cap, combined risk)
    from agents.execution.entry_gate import evaluate_entry_gate, read_live_combined_risk_state
    from agents.execution.currency import resolve_instrument_identity

    _ac_raw, _, _ = resolve_instrument_identity(symbol)
    _mkt_map = {"EQUITY": "NSE", "CRYPTO": "CRYPTO", "FOREX": "FOREX", "COMMODITY": "COMMODITY", "FUTURES": "FUTURES"}
    _gate_mkt = _mkt_map.get(str(_ac_raw or "").upper(), str(payload.get("market") or "NSE").upper())
    _gate_tf = str(payload.get("timeframe") or "1h").strip().lower()
    _risk_unit = abs(entry - stop_loss)
    _rr_gross = (abs(target - entry) / _risk_unit) if _risk_unit > 0 else 0.0

    def _acct_risk_reader() -> dict:
        from agents.execution.signal_lifecycle import read_lifecycle_risk_snapshot
        from agents.execution.runtime_controls import effective_float, effective_int
        from config import settings as _cfg

        base_rs = engine.get_risk_state()
        if not isinstance(base_rs, dict):
            raise RuntimeError("engine.get_risk_state() non-dict")
        lc = read_lifecycle_risk_snapshot()
        open_list = list(getattr(engine, "open_trades", []) or [])
        cap_v = float(getattr(engine, "capital", 0.0) or getattr(engine, "initial_capital", 0.0) or 0.0)
        if cap_v <= 0:
            raise RuntimeError(f"engine.capital non-positive ({cap_v})")
        detail = []
        for t in open_list:
            t_sym = str(getattr(t, "symbol", "") or "").upper()
            t_dir = str(getattr(t, "direction", "LONG") or "LONG").upper()
            t_ac = str(getattr(t, "asset_class", "") or "").upper()
            t_en = float(getattr(t, "entry_price", 0.0) or 0.0)
            t_sl = float(getattr(t, "stop_loss", 0.0) or 0.0)
            t_qty = float(getattr(t, "quantity", 0.0) or 0.0)
            t_fx = float(getattr(t, "fx_rate_entry", 1.0) or 1.0)
            if t_fx <= 0 or t_ac == "EQUITY":
                t_fx = 1.0
            t_rp = round((abs(t_en - t_sl) * t_qty * t_fx / cap_v) * 100.0, 4) if (t_en > 0 and t_sl > 0 and t_qty > 0) else None
            if t_sym:
                detail.append({"symbol": t_sym, "direction": t_dir, "market": t_ac, "risk_pct": t_rp})
        for ad in (lc.get("open_alerts_detail") or []):
            if isinstance(ad, dict) and ad.get("symbol"):
                detail.append(dict(ad))

        today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
        dmap = getattr(engine, "_daily_pnl", {}) if isinstance(getattr(engine, "_daily_pnl", None), dict) else {}
        eng_loss = abs(min(0.0, float(dmap.get(today_ist, 0.0) or 0.0)))
        alt_loss = max(0.0, float(lc.get("daily_loss_inr_est") or 0.0))
        raw_lim = base_rs.get("daily_loss_limit_pct")
        if raw_lim is not None and float(raw_lim) > 0:
            lim_f = float(raw_lim)
            dl_lim_pct = lim_f * 100.0 if lim_f < 1.0 else lim_f
        else:
            dl_lim_pct = float(effective_float("DAILY_LOSS_LIMIT_PCT", float(getattr(_cfg, "DAILY_LOSS_LIMIT_PCT", 3.0) or 3.0)))

        return {
            "open_positions_count": len(open_list) + int(lc.get("open_alerts_count") or 0),
            "open_positions_detail": detail,
            "max_open_positions": int(base_rs.get("max_open_positions") or effective_int("PAPER_MAX_OPEN_GLOBAL", 5) or 5),
            "consecutive_losses": max(int(base_rs.get("consecutive_losses") or 0), int(lc.get("consecutive_losses_today") or 0)),
            "max_consecutive_losses": int(base_rs.get("max_consecutive_losses") or effective_int("MAX_CONSECUTIVE_LOSSES", 3) or 3),
            "daily_loss_pct": round(((eng_loss + alt_loss) / cap_v) * 100.0, 4),
            "daily_loss_limit_pct": round(dl_lim_pct, 4),
            "circuit_breaker_active": bool(base_rs.get("circuit_breaker_active", False)),
            "circuit_breaker_reason": str(base_rs.get("circuit_breaker_reason") or ""),
        }

    gate = await asyncio.to_thread(
        evaluate_entry_gate,
        symbol=symbol,
        market=_gate_mkt,
        direction=direction,
        timeframe=_gate_tf,
        entry=entry,
        sl=stop_loss,
        tp1=target,
        strategy=strategy,
        regime=regime,
        rr_at_fill=_rr_gross,
        read_live_risk_state=True,
        risk_state_reader=_acct_risk_reader,
    )
    if not gate["allowed"]:
        all_reasons = list(dict.fromkeys(str(r) for r in (gate.get("reasons") or []) if r))
        err_msg = " | ".join(all_reasons) if all_reasons else gate["reason"]
        return JSONResponse(
            status_code=400,
            content={
                "error": err_msg,
                "verdict": gate["verdict"],
                "code": gate["code"],
                "reasons": gate["reasons"],
                "crypto_cluster_risk_pct": gate.get("crypto_cluster_risk_pct"),
                "risk_state": engine.get_risk_state(),
            },
        )

    trade = engine.execute(

        symbol=symbol,

        direction=direction,

        entry=entry,

        sl=stop_loss,

        tp=target,

        atr=atr,

        signal_type=strategy,

        regime=regime,

        rsi_at_entry=rsi_at_entry,

        volume_above_avg=volume_above_avg,

        confidence=confidence,

        min_rr=min_rr,

        timeframe=_gate_tf,

    )

    if not trade:

        risk = engine.get_risk_state()

        reason = getattr(engine, "last_rejection_reason", None) or "Trade blocked by Risk Manager"

        if reason == "Trade blocked by Risk Manager":

            if risk.get("circuit_breaker_active"):

                reason = f"Circuit Breaker active ({risk.get('circuit_breaker_reason') or 'drawdown limit'})"

            elif int(risk.get("consecutive_losses", 0)) >= int(risk.get("max_consecutive_losses", 3)):

                reason = f"Max consecutive losses reached ({risk.get('consecutive_losses')}/{risk.get('max_consecutive_losses')}) - trading paused for today"

            elif float(risk.get("portfolio_heat_pct", 0)) > float(risk.get("portfolio_heat_max", 0.06)):

                reason = f"Portfolio heat ({round(float(risk.get('portfolio_heat_pct', 0))*100, 1)}%) exceeds max ({round(float(risk.get('portfolio_heat_max', 0.06))*100, 1)}%)"

            elif symbol in getattr(engine, "_cooldowns", {}) and engine._cooldowns[symbol] > 0:

                reason = f"{symbol} is in cooldown ({engine._cooldowns[symbol]} candles remaining)"

        return JSONResponse(

            status_code=400,

            content={

                "error": reason,

                "risk_state": risk,

            },

        )

    trade_dict = trade.__dict__ if hasattr(trade, "__dict__") else dict(trade)

    try:
        from agents.notifications.telegram_alerts import send_trade_opened_alert

        en_f = float(trade_dict.get("entry_price") or trade_dict.get("entry") or 0)
        sl_f = float(trade_dict.get("stop_loss") or trade_dict.get("sl") or 0)
        tp_f = float(trade_dict.get("target") or trade_dict.get("tp") or 0)
        rk = abs(en_f - sl_f)
        rr = round(abs(tp_f - en_f) / rk, 2) if rk > 0 and tp_f > 0 else None
        snap_alert = {
            "id": str(trade_dict.get("id") or ""),
            "symbol": str(trade_dict.get("symbol") or ""),
            "market": str(trade_dict.get("asset_class") or ""),
            "direction": str(trade_dict.get("direction") or "LONG").upper(),
            "timeframe": str(trade_dict.get("timeframe") or "1h"),
            "status": "ACTIVE",
            "entry": en_f,
            "original_sl": sl_f,
            "current_sl": sl_f,
            "tp1": tp_f,
            "tp2": tp_f,
            "rr_tp1": rr,
            "strategy_variant": str(trade_dict.get("signal_type") or "PAPER_DESK"),
            "regime_at_entry": str(trade_dict.get("regime") or "UNKNOWN"),
            "created_at": str(trade_dict.get("entry_time") or ""),
        }
        asyncio.create_task(asyncio.to_thread(send_trade_opened_alert, snap_alert))
    except Exception:
        pass

    stats = engine.get_stats()

    return {

        "status": "ok",

        "trade": trade_dict,

        "stats": stats,

        "open_trades_count": len(engine.get_open_trades()),

    }

@router.get("/api/paper/open")
async def get_open_paper_trades_endpoint(account_id: str = Depends(get_authenticated_account)):
    """Get all currently open paper trades with unified live pricing and valuation."""
    from api.valuation import resolve_open_trades_valuation
    engine = await _get_account_engine(account_id)
    val = await resolve_open_trades_valuation(engine, svc, refresh_stale=True)
    trades = [mark_trade_pricing(t) for t in val["open_trades"]]
    summary = dict(val["summary"])
    from api.trade_hygiene import is_zombie

    zombie_count = 0
    for t in trades:
        zombie, reason = is_zombie(t)
        t["zombie"] = bool(zombie)
        t["zombie_reason"] = reason
        if zombie:
            zombie_count += 1
    if zombie_count:
        summary["zombie_positions"] = zombie_count
    unpriced = sum(1 for t in trades if not t.get("priced", True))
    if unpriced:
        summary["unpriced_positions"] = unpriced
    return {"open_trades": trades, "summary": summary}

@router.post("/api/paper/close/{trade_id}", dependencies=[Depends(require_admin)])

async def close_paper_trade_endpoint(trade_id: int, payload: dict | None = None, account_id: str = Depends(get_authenticated_account)):

    """Manually close an open paper trade at exit price."""

    engine = await _get_account_engine(account_id, force_sync=True)

    payload = payload or {}

    exit_price = float((payload.get("exit_price") if isinstance(payload, dict) else getattr(payload, "exit_price", 0.0)) or 0.0)

    if exit_price <= 0:

        for t in engine.open_trades:

            if t.id == trade_id:

                d = svc._market_data.get(t.symbol)

                if isinstance(d, dict) and "close" in d:

                    exit_price = float(d["close"])

                elif hasattr(d, "iloc") and not d.empty and "close" in d.columns:

                    exit_price = float(d["close"].iloc[-1])

                else:

                    exit_price = float(t.entry_price)

                break

    trade = await asyncio.to_thread(engine.close_manual, trade_id=trade_id, exit_price=exit_price)

    if not trade:

        return JSONResponse(

            status_code=404,

            content={"error": f"Open trade #{trade_id} not found"},

        )

    trade_dict = trade.__dict__ if hasattr(trade, "__dict__") else dict(trade)

    stats = await asyncio.to_thread(engine.get_stats)
    return {"status": "closed", "trade": trade_dict, "stats": stats}

@router.post("/api/paper/close-bulk", dependencies=[Depends(require_admin)])
async def close_paper_trades_bulk(payload: dict | None = None, account_id: str = Depends(get_authenticated_account)):
    """Close a group of open paper trades at the last known price.

    Modes: ``intraday`` (default), ``zombie``, ``all``, ``ids``.
    Requires ``{"confirm": true}``; ``dry_run`` previews without closing.
    """
    from api.trade_hygiene import select_bulk_targets

    payload = payload or {}
    if not bool(payload.get("confirm")):
        return JSONResponse(status_code=400, content={"error": "confirm:true required"})

    mode = str(payload.get("mode") or "intraday").lower()
    dry_run = bool(payload.get("dry_run"))
    engine = await _get_account_engine(account_id, force_sync=True)
    targets = select_bulk_targets(engine.open_trades, mode=mode, ids=payload.get("ids"))

    closed: list[dict] = []
    total_pnl = 0.0

    for trade in targets:
        symbol = str(getattr(trade, "symbol", "") or "")
        data = svc._market_data.get(symbol)
        exit_price = 0.0
        if isinstance(data, dict) and data.get("close"):
            exit_price = float(data["close"])
        elif hasattr(data, "iloc") and not data.empty and "close" in data.columns:
            exit_price = float(data["close"].iloc[-1])
        if exit_price <= 0:
            exit_price = float(getattr(trade, "entry_price", 0.0) or 0.0)

        if dry_run:
            closed.append({
                "id": getattr(trade, "id", None),
                "symbol": symbol,
                "exit_price": round(exit_price, 4),
            })
            continue

        result = await asyncio.to_thread(engine.close_manual, trade_id=getattr(trade, "id", 0), exit_price=exit_price)
        if result is None:
            continue
        pnl = float(getattr(result, "total_pnl", 0.0) or 0.0)
        total_pnl += pnl
        closed.append({
            "id": getattr(result, "id", None),
            "symbol": getattr(result, "symbol", symbol),
            "exit_price": round(float(getattr(result, "exit_price", exit_price) or exit_price), 4),
            "pnl": round(pnl, 2),
        })

    return {
        "status": "ok",
        "mode": mode,
        "dry_run": dry_run,
        "matched": len(targets),
        "closed": len(closed),
        "total_pnl": round(total_pnl, 2),
        "trades": closed,
    }

@router.post("/api/paper/capital", dependencies=[Depends(require_admin)])
async def set_paper_capital_endpoint(payload: dict | None = None, account_id: str = Depends(get_authenticated_account)):
    """Reconfigure self-learning paper capital and reset portfolio baseline."""
    payload = payload or {}
    capital = float(payload.get("capital") or 100000.0)
    clear_trades = bool(payload.get("clear_trades", False))
    engine = await _get_account_engine(account_id, force_sync=True)
    new_stats = engine.reset_account(new_capital=capital, clear_trades=clear_trades)
    return {
        "status": "ok",
        "message": f"Self-learning capital set to ₹{capital:,.2f}",
        "stats": new_stats,
    }

@router.post("/api/paper/reset", dependencies=[Depends(require_admin)])
async def reset_paper_trading_endpoint(capital: float = Query(100000.0, ge=1000.0), account_id: str = Depends(get_authenticated_account)):
    """Reset paper trading portfolio and self-learning state."""
    engine = await _get_account_engine(account_id, force_sync=True)
    new_stats = engine.reset_account(new_capital=capital, clear_trades=True)
    return {
        "status": "ok",
        "message": f"Paper trading account reset with ₹{capital:,.2f} initial capital",
        "stats": new_stats,
    }

# ── Autonomous Daemon & Decision Feed endpoints ──────────────────────────────

_last_manual_cycle_dispatch_time: float = 0.0

# ── Autonomous status snapshot cache & single-flight lock ─────────────────────
_AUTONOMOUS_STATUS_CACHE: Optional[Dict[str, Any]] = None
_AUTONOMOUS_STATUS_CACHE_TS: float = 0.0
_AUTONOMOUS_STATUS_LOCK: Optional[asyncio.Lock] = None
_AUTONOMOUS_STATUS_TTL_SEC: float = 10.0


def _get_autonomous_status_lock() -> asyncio.Lock:
    global _AUTONOMOUS_STATUS_LOCK
    if _AUTONOMOUS_STATUS_LOCK is None:
        _AUTONOMOUS_STATUS_LOCK = asyncio.Lock()
    return _AUTONOMOUS_STATUS_LOCK


def invalidate_autonomous_status_cache() -> None:
    """Invalidate server-side snapshot cache on control-state mutations."""
    global _AUTONOMOUS_STATUS_CACHE, _AUTONOMOUS_STATUS_CACHE_TS
    _AUTONOMOUS_STATUS_CACHE = None
    _AUTONOMOUS_STATUS_CACHE_TS = 0.0


@router.get("/api/portfolio")

async def get_portfolio(account_id: str = Depends(get_authenticated_account)):

    """Get open positions and unrealized P&L from real trading engine."""

    from collections import defaultdict

    ist_tz = timezone(timedelta(hours=5, minutes=30))

    def _safe_float(v, default=0.0) -> float:

        try:

            return float(v)

        except Exception:

            return float(default)

    def _safe_div(num: float, den: float) -> float:

        if den == 0:

            return 0.0

        return float(num) / float(den)

    def _total_trade_pnl(trade: dict) -> float:
        if trade.get("cost_profile") and trade.get("cost_profile") != "UNAVAILABLE":
            net = _safe_float(trade.get("net_pnl"))
            if abs(net) > 1e-9:
                return net
        for key in ("total_pnl", "pnl_inr", "realized_pnl"):
            val = trade.get(key)
            if val is not None and abs(_safe_float(val)) > 1e-9:
                return _safe_float(val)
        if trade.get("net_pnl") is not None and abs(_safe_float(trade.get("net_pnl"))) > 1e-9:
            return _safe_float(trade.get("net_pnl"))
        total = trade.get("total_pnl")
        if total is not None:
            return _safe_float(total, 0.0)
        return _safe_float(trade.get("pnl"), 0.0) * _safe_float(
            trade.get("quantity"), 1.0
        )

    def _parse_iso_dt(raw: str | None):

        if not raw:

            return None

        s = str(raw).strip()

        if not s:

            return None

        if s.endswith("Z"):

            s = s[:-1] + "+00:00"

        try:

            dt = datetime.fromisoformat(s)

            if dt.tzinfo is None:

                dt = dt.replace(tzinfo=ist_tz)

            return dt.astimezone(ist_tz)

        except Exception:

            return None

    def _norm_direction(raw: str) -> str:

        d = str(raw or "").upper()

        if d == "BUY":

            return "LONG"

        if d == "SELL":

            return "SHORT"

        return d or "LONG"

    def _sector_for_symbol(symbol: str) -> str:
        sym = str(symbol or "")
        try:
            from agents.execution.currency import resolve_instrument_identity
            ac, _, _ = resolve_instrument_identity(sym)
            if ac == "CRYPTO":
                return "Crypto"
            if ac == "FOREX":
                return "Forex"
            if ac == "COMMODITY":
                return "Commodity"
        except Exception:
            pass
        if sym.upper().endswith("/USDT") or sym.upper().endswith("USDT"):
            return "Crypto"
        base = sym.replace(".NS", "")
        if base in getattr(settings, "NSE_SECTOR_MAP", {}):
            return settings.NSE_SECTOR_MAP.get(base, "Others")
        try:
            return svc._get_sector_for_symbol(base)
        except Exception:
            return "Others"

    engine = await _get_account_engine(account_id)
    from api.valuation import resolve_open_trades_valuation
    val = await resolve_open_trades_valuation(engine, svc, refresh_stale=True)
    open_trades = val.get("open_trades", [])
    val_summary = val.get("summary", {})

    closed_trades = engine.get_history(limit=2000)
    inr_closed_trades = [
        t for t in closed_trades
        if not (t.get("fx_status") == "LEGACY_UNCONVERTED" and (t.get("quote_currency") or ("USDT" if "/" in str(t.get("symbol", "")) else "INR")) != "INR")
    ]

    now_ist = datetime.now(tz=ist_tz)

    total_unrealized = _safe_float(val_summary.get("unrealized_pnl"), 0.0)

    total_open_risk = 0.0

    enriched_open = []

    sector_exposure: dict[str, float] = defaultdict(float)

    from agents.execution.currency import (
        FXRateService,
        quantize_inr,
        resolve_instrument_identity,
    )

    needed_fx_quotes: set[str] = set()
    trade_quote_meta: list[tuple[str, float]] = []
    for t in open_trades:
        _, auto_quote, _ = resolve_instrument_identity(t.get("symbol", ""))
        quote_curr = str(t.get("quote_currency") or auto_quote or "INR").upper()
        stored_fx = _safe_float(t.get("fx_rate_entry") or t.get("fx_rate_at_entry") or t.get("entry_fx_rate"), 0.0)
        if not math.isfinite(stored_fx):
            stored_fx = 0.0
        trade_quote_meta.append((quote_curr, stored_fx))
        if quote_curr != "INR" and stored_fx <= 0:
            needed_fx_quotes.add(quote_curr)

    def _resolve_fx_map(quotes: set[str]) -> dict[str, float]:
        resolved: dict[str, float] = {}
        svc_fx = FXRateService.get_instance()
        for qc in quotes:
            try:
                fx_rec = svc_fx.get_fx_rate(qc, "INR", allow_stale=True)
                rate_val = float(fx_rec.rate)
                resolved[qc] = (
                    rate_val
                    if (math.isfinite(rate_val) and rate_val > 0)
                    else (85.0 if qc in ("USD", "USDT") else 1.0)
                )
            except Exception as exc:
                logger.debug("[Portfolio] FX lookup fallback for %s->INR: %s", qc, exc)
                resolved[qc] = 85.0 if qc in ("USD", "USDT") else 1.0
        return resolved

    live_fx_map = await asyncio.to_thread(_resolve_fx_map, needed_fx_quotes) if needed_fx_quotes else {}

    for t, (quote_curr, stored_fx) in zip(open_trades, trade_quote_meta):

        symbol = t["symbol"]

        direction = _norm_direction(t.get("direction", "LONG"))

        entry = _safe_float(t.get("entry_price"), 0.0)

        stop_loss = _safe_float(t.get("stop_loss"), entry)

        quantity = _safe_float(t.get("quantity"), 0.0)

        initial_qty = _safe_float(t.get("initial_quantity"), quantity)

        current_close = _safe_float(t.get("current_price"), entry)

        unrealized = _safe_float(t.get("unrealized_pnl"), 0.0)

        if quote_curr == "INR":
            fx_to_inr = 1.0
        elif stored_fx > 0:
            fx_to_inr = stored_fx
        else:
            fx_to_inr = live_fx_map.get(quote_curr, 85.0 if quote_curr in ("USD", "USDT") else 1.0)

        initial_risk_native = abs(entry - stop_loss) * max(initial_qty, 0.0)
        open_risk_native = abs(entry - stop_loss) * max(quantity, 0.0)
        initial_risk = float(quantize_inr(initial_risk_native * fx_to_inr))
        open_risk = float(quantize_inr(open_risk_native * fx_to_inr))

        total_open_risk += open_risk

        r_multiple = _safe_div(unrealized, initial_risk)

        if current_close > 0:

            if direction == "LONG":

                sl_dist_pct = (

                    _safe_div((current_close - stop_loss), current_close) * 100

                )

            else:

                sl_dist_pct = (

                    _safe_div((stop_loss - current_close), current_close) * 100

                )

        else:

            sl_dist_pct = 0.0

        entry_dt = _parse_iso_dt(t.get("entry_time"))

        hours_in_trade = 0.0

        if entry_dt is not None:

            hours_in_trade = max((now_ist - entry_dt).total_seconds() / 3600.0, 0.0)

        if hours_in_trade >= 24:

            time_human = f"{hours_in_trade / 24.0:.1f}d"

        elif hours_in_trade > 0:

            time_human = f"{hours_in_trade:.1f}h"

        else:

            time_human = "—"

        sector = _sector_for_symbol(symbol)

        sector_exposure[sector] += open_risk

        row = dict(t)

        row["direction"] = direction

        px_dec = 2 if abs(current_close) >= 10 else 6
        row["current_price"] = round(current_close, px_dec)

        row["unrealized_pnl"] = round(unrealized, 2)

        row["initial_risk"] = round(initial_risk, 2)

        row["open_risk"] = round(open_risk, 2)

        row["open_risk_native"] = round(open_risk_native, 4 if quote_curr != "INR" else 2)

        row["quote_currency"] = quote_curr

        row["r_multiple"] = round(r_multiple, 3)

        row["sl_distance_pct"] = round(sl_dist_pct, 3)

        row["time_in_trade_hours"] = round(hours_in_trade, 2)

        row["time_in_trade_human"] = time_human

        row["sector"] = sector

        enriched_open.append(row)

    for row in enriched_open:

        row["heat_contribution_pct"] = round(

            _safe_div(row.get("open_risk", 0.0), total_open_risk) * 100.0, 2

        )

    # Risk-adjusted performance metrics from closed INR trades
    returns = np.array(
        [_safe_float(t.get("pnl_pct"), 0.0) / 100.0 for t in inr_closed_trades], dtype=float
    )

    rf_daily = 0.065 / 252.0

    if len(returns) >= 2:

        excess = returns - rf_daily

        std = float(np.std(excess, ddof=1))

        sharpe = float(np.mean(excess) / std * np.sqrt(252.0)) if std > 0 else 0.0

        downside = excess[excess < 0]

        downside_std = float(np.std(downside, ddof=1)) if len(downside) >= 2 else 0.0

        if downside_std > 0:

            sortino = float(np.mean(excess) / downside_std * np.sqrt(252.0))

        else:

            sortino = None if float(np.mean(excess)) >= 0 else 0.0

    else:

        sharpe = 0.0

        sortino = 0.0

    gross_profit = sum(
        _total_trade_pnl(t) for t in inr_closed_trades if _total_trade_pnl(t) > 0
    )

    gross_loss = abs(
        sum(_total_trade_pnl(t) for t in inr_closed_trades if _total_trade_pnl(t) < 0)
    )

    if gross_loss > 0:

        profit_factor = round(gross_profit / gross_loss, 3)

    elif gross_profit > 0:

        profit_factor = None

    else:

        profit_factor = 0.0

    # Drawdown tracker using realized equity curve + current unrealized

    equity_curve = engine.get_equity_curve()

    curve_points: list[tuple[datetime | None, float]] = []

    curve_values: list[float] = []

    for p in equity_curve:

        val = _safe_float((p or {}).get("equity"), np.nan)

        if not np.isfinite(val):

            continue

        ts = _parse_iso_dt((p or {}).get("timestamp"))

        curve_points.append((ts, val))

        curve_values.append(val)

    current_value = _safe_float(
        val_summary.get("total_equity"),
        _safe_float(getattr(engine, "capital", 0.0), 0.0) + float(total_unrealized),
    )

    base_initial_cap = _safe_float(getattr(engine, "initial_capital", 0.0), 0.0)
    stale_pre_rebase_baseline = (
        not inr_closed_trades
        and len(curve_values) == 1
        and base_initial_cap > 0
        and abs(curve_values[0] - base_initial_cap) > 1.0
    )
    series = [base_initial_cap] if stale_pre_rebase_baseline else list(curve_values)

    series.append(current_value)

    running_peak = -np.inf

    max_drawdown_pct = 0.0

    for val in series:

        running_peak = max(running_peak, val)

        if running_peak > 0:

            dd = (running_peak - val) / running_peak * 100.0

            max_drawdown_pct = max(max_drawdown_pct, dd)

    peak_value = max(series) if series else max(current_value, 1.0)

    current_drawdown_pct = (

        (peak_value - current_value) / peak_value * 100.0 if peak_value > 0 else 0.0

    )

    drawdown_days = 0.0

    if current_drawdown_pct > 1e-9:

        last_peak_ts = None

        for ts, val in curve_points:

            if peak_value > 0 and abs(val - peak_value) <= max(1e-6, peak_value * 1e-8):

                if ts is not None and (last_peak_ts is None or ts > last_peak_ts):

                    last_peak_ts = ts

        if last_peak_ts is not None:

            drawdown_days = max((now_ist - last_peak_ts).total_seconds() / 86400.0, 0.0)

    if drawdown_days >= 1:

        drawdown_label = f"{drawdown_days:.1f}d"

    elif drawdown_days > 0:

        drawdown_label = f"{drawdown_days * 24.0:.1f}h"

    else:

        drawdown_label = "0d"

    # Concentration warning from sector risk contribution

    concentration_warnings: list[str] = []

    concentration_by_sector = []

    for sec, exposure in sorted(

        sector_exposure.items(), key=lambda kv: kv[1], reverse=True

    ):

        pct = _safe_div(exposure, total_open_risk) * 100.0

        concentration_by_sector.append(

            {

                "sector": sec,

                "open_risk": round(exposure, 2),

                "risk_share_pct": round(pct, 2),

            }

        )

        if total_open_risk > 0 and pct >= 40.0:

            concentration_warnings.append(

                f"HIGH CONCENTRATION: {sec} = {pct:.0f}% of open risk"

            )

    heat_pct = round(engine.get_portfolio_heat_pct() * 100.0, 2)

    caution_level = (

        "HIGH" if concentration_warnings else ("MEDIUM" if heat_pct >= 40 else "LOW")

    )

    caution_message = (

        concentration_warnings[0]

        if concentration_warnings

        else (

            "Portfolio heat elevated — monitor position clustering."

            if heat_pct >= 40

            else ""

        )

    )

    # Today's realized attribution by signal type and regime

    today_ist = now_ist.date()

    sig_attr: dict[str, float] = defaultdict(float)

    reg_attr: dict[str, float] = defaultdict(float)

    total_today_realized = 0.0

    trades_today = 0

    for t in inr_closed_trades:

        exit_dt = _parse_iso_dt(t.get("exit_time"))

        if exit_dt is None or exit_dt.date() != today_ist:

            continue

        pnl_val = _total_trade_pnl(t)

        total_today_realized += pnl_val

        trades_today += 1

        sig = str(t.get("signal_type") or "COMBINED").upper()

        reg = str(t.get("regime") or "UNKNOWN").upper()

        sig_attr[sig] += pnl_val

        reg_attr[reg] += pnl_val

    def _attr_rows(d: dict[str, float]) -> list[dict]:

        rows = []

        for k, pnl_val in sorted(d.items(), key=lambda kv: abs(kv[1]), reverse=True):

            rows.append(

                {

                    "key": k,

                    "pnl": round(pnl_val, 2),

                    "pct_of_total": round(

                        _safe_div(pnl_val, total_today_realized) * 100.0, 2

                    )

                    if abs(total_today_realized) > 1e-9

                    else 0.0,

                    "trades": sum(

                        1

                        for t in inr_closed_trades

                        if str(

                            t.get("signal_type")

                            if d is sig_attr

                            else t.get("regime") or ""

                        ).upper()

                        == k

                        and (_parse_iso_dt(t.get("exit_time")) or now_ist).date()

                        == today_ist

                    ),

                }

            )

        return rows

    closed_count = engine.get_stats().get("total_trades", 0)

    return {

        "open_positions": enriched_open,

        "total_open": len(enriched_open),

        "total_unrealized_pnl": round(total_unrealized, 2),

        "total_portfolio_value": round(current_value, 2),

        "total_open_risk": round(total_open_risk, 2),

        "total_closed": closed_count,

        # A missing quote silently zeroes unrealized P&L and drops total value to
        # cash. Publish the verdict so the UI can say PARTIAL instead of showing a
        # phantom loss.
        "valuation_status": val_summary.get("valuation_status", "UNKNOWN"),

        "unpriced_quotes_count": int(val_summary.get("unpriced_quotes_count", 0) or 0),

        "stale_quotes_count": int(val_summary.get("stale_quotes_count", 0) or 0),

        "risk_metrics": {

            "sharpe_ratio": round(sharpe, 3),

            "sortino_ratio": None if sortino is None else round(sortino, 3),

            "profit_factor": profit_factor,

            "risk_free_rate_annual": 0.065,

        },

        "drawdown": {

            "current_drawdown_pct": round(max(current_drawdown_pct, 0.0), 3),

            "max_drawdown_pct": round(max(max_drawdown_pct, 0.0), 3),

            "duration_days": round(drawdown_days, 3),

            "duration_label": drawdown_label,

            "peak_value": round(peak_value, 2),

            "current_value": round(current_value, 2),

        },

        "concentration_warnings": concentration_warnings,

        "concentration_by_sector": concentration_by_sector,

        "portfolio_caution": {

            "caution_level": caution_level,

            "caution_message": caution_message,

            "heat_pct": heat_pct,

        },

        "pnl_attribution": {

            "today_realized_pnl": round(total_today_realized, 2),

            "today_trade_count": trades_today,

            "by_signal_type": _attr_rows(sig_attr),

            "by_regime": _attr_rows(reg_attr),

        },

    }

@router.get("/api/performance")
async def get_performance():
    """Get canonical Net-of-Costs trading performance, equity ledger, drawdown, and sample quality."""
    from agents.analytics.performance_calculator import aggregate_trades_pnl
    from agents.analytics.equity_ledger import build_equity_ledger
    from agents.analytics.drawdown_analyzer import analyze_drawdown
    from agents.analytics.sample_quality import evaluate_sample_quality
    from agents.analytics.performance_reconciliation import reconcile_equity_state

    engine = await _get_default_engine()
    stats = await asyncio.to_thread(engine.get_stats)
    portfolio = await get_portfolio(account_id="default")
    closed_trades = engine.get_history(limit=1000)
    persisted_equity = engine.get_equity_curve()
    unrealized_inr = float(portfolio.get("total_unrealized_pnl", stats.get("unrealized_pnl", 0.0)) or 0.0)

    agg = aggregate_trades_pnl(closed_trades, open_unrealized_inr=unrealized_inr)
    ledger = build_equity_ledger(
        initial_capital=engine.initial_capital,
        closed_trades=closed_trades,
        capital_events=getattr(engine, "capital_events", None),
        unrealized_pnl=unrealized_inr,
    )
    dd_info = analyze_drawdown(ledger["curve"])
    sq = evaluate_sample_quality(
        net_pnls=agg["net_pnls"],
        win_pnls=agg["win_pnls"],
        loss_pnls=agg["loss_pnls"],
        daily_pnl_map=agg["daily_pnl"],
        initial_capital=engine.initial_capital,
        unmodeled_cost_count=len(agg["unmodeled_cost_trade_ids"]),
    )
    recon = reconcile_equity_state(
        ledger=ledger,
        persisted_capital=engine.capital,
        persisted_equity_history=persisted_equity,
        persisted_daily_pnl=getattr(engine, "_daily_pnl", {}) or {},
        canonical_daily_pnl=agg["daily_pnl"],
        unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        closed_trades=closed_trades,
    )

    initial = ledger["initial_capital"]
    auth_equity = ledger["ledger_equity"]
    total_return_pct = round(((auth_equity - initial) / initial) * 100.0, 2) if initial else 0.0

    return {
        "accounting_basis": agg["accounting_basis"],
        "metrics": {
            "total_trades": agg["eligible_count"],
            "winning_trades": agg["wins"],
            "losing_trades": agg["losses"],
            "breakeven_trades": agg["breakevens"],
            "eligible_trades": agg["eligible_count"],
            "excluded_legacy_trades": agg["excluded_count"],
            "win_rate": round(sq["win_rate_pct"], 1) if sq["win_rate_pct"] is not None else 0.0,
            "gross_pnl": agg["gross_pnl"],
            "total_fees": agg["total_fees"],
            "total_funding": agg["total_funding"],
            "total_other_costs": agg["total_other_costs"],
            "total_costs": agg["total_costs"],
            "net_pnl": agg["net_realized_pnl"],
            "total_pnl": agg["net_realized_pnl"],
            "unrealized_pnl": agg["unrealized_pnl"],
            "total_return_pct": total_return_pct,
            "avg_pnl": sq["net_expectancy_inr"],
            "avg_win": sq["avg_win_inr"],
            "avg_loss": sq["avg_loss_inr"],
            "median_trade_pnl": sq["median_trade_pnl_inr"],
            "best_trade": sq["best_trade_inr"],
            "worst_trade": sq["worst_trade_inr"],
            "sharpe_ratio": sq["sharpe_ratio"],
            "sortino_ratio": sq["sortino_ratio"],
            "sharpe_basis": sq["sharpe_basis"],
            "return_observations_count": sq["return_observations_count"],
            "max_drawdown": dd_info["max_drawdown_inr"],
            "max_drawdown_pct": dd_info["max_drawdown_pct"],
            "profit_factor": sq["profit_factor"],
            "capital": auth_equity,
            "cash_capital": ledger["cash_equity"],
            "persisted_capital": round(float(engine.capital), 2),
            "initial_capital": initial,
            "daily_pnl": stats.get("daily_pnl", 0.0),
            "sample_status": sq["sample_status"],
            "cost_coverage": agg["cost_coverage"],
            "unconverted_legacy_trades": stats.get("unconverted_legacy_trades", []),
        },
        "status": {
            "feed": svc._get_feed_status(),
            "symbols_loaded": len(svc._market_data),
            "signals_cached": len(svc._signal_cache) or len(getattr(svc, "_persisted_signals_snapshot", None) or []),
        },
        "equity_curve": ledger["curve"],
        "persisted_equity_curve": persisted_equity,
        "equity_reconciliation": recon,
        "drawdown": dd_info,
        "sample_quality": sq,
        "cost_summary": {
            "gross_pnl": agg["gross_pnl"],
            "total_fees": agg["total_fees"],
            "total_funding": agg["total_funding"],
            "total_other_costs": agg["total_other_costs"],
            "total_costs": agg["total_costs"],
            "net_realized_pnl": agg["net_realized_pnl"],
            "cost_coverage": agg["cost_coverage"],
            "unmodeled_cost_trade_ids": agg["unmodeled_cost_trade_ids"],
        },
        "trade_distribution": {
            "wins": agg["wins"],
            "losses": agg["losses"],
            "breakevens": agg["breakevens"],
        },
        "unconverted_legacy_trades": stats.get("unconverted_legacy_trades", []),
        "monthly_pnl": agg["monthly_pnl"],
        "exit_reasons": agg["exit_reasons"],
        "symbol_breakdown": agg["symbol_breakdown"][:10],
        "strategy_breakdown": agg["strategy_breakdown"],
        "recent_trades": list(reversed(closed_trades[-50:])),
    }


def _classify_desk_market(symbol: str, asset_hint: str = "") -> str:
    hint = str(asset_hint or "").strip().upper()
    sym = str(symbol or "").strip().upper()
    if hint in ("CRYPTO", "FOREX", "COMMODITY"):
        return hint
    if hint in ("ORDERBLOCK", "FNO", "INDEX_MOVERS", "NSE", "NSE_EQUITY", "EQUITY"):
        return "NSE"
    if any(sym.startswith(r) or r in sym for r in ("GC=F", "SI=F", "CL=F", "BZ=F", "NG=F", "HG=F", "XAU", "XAG", "GOLD", "SILVER", "CRUDE", "BRENT", "NATGAS", "NATURALGAS", "COPPER")):
        return "COMMODITY"
    from agents.execution.currency import resolve_instrument_identity

    ac, _, _ = resolve_instrument_identity(sym)
    if ac in ("CRYPTO", "FOREX"):
        return ac
    return "NSE"


def _binance_stream_sym(symbol: str, bucket: str) -> Optional[str]:
    if bucket != "CRYPTO":
        return None
    clean = str(symbol or "").upper().replace("/", "").replace("-", "").replace("_", "")
    if not clean:
        return None
    if clean.endswith("USDT"):
        return clean.lower()
    if clean.endswith("USD") and len(clean) > 3:
        return f"{clean[:-3]}USDT".lower()
    return f"{clean}usdt"


@router.get("/api/paper/desk")
async def get_paper_desk(
    response: Response,
    limit: int = Query(50, ge=1, le=100),
    account_id: str = Depends(get_authenticated_account),
):
    """Unified Global-First Paper Trading Desk snapshot (read-only, paper-only, zero cache)."""
    from decimal import Decimal, ROUND_HALF_UP
    from agents.execution.currency import (
        FXRateService,
        quantize_inr,
        resolve_instrument_identity,
        to_decimal,
    )

    response.headers["Cache-Control"] = "private, no-store, must-revalidate"

    portfolio = await get_portfolio(account_id=account_id)
    trades_res = await get_trades(limit=limit, include_legacy=True, account_id=account_id)
    engine = await _get_account_engine(account_id)

    def _build_extras() -> dict:
        fx_rate = Decimal("85.0")
        fx_meta = {
            "usd_inr_rate": 85.0,
            "source": "CONFIG_FALLBACK_DEFAULT",
            "is_stale": True,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            fx_rec = FXRateService.get_instance().get_fx_rate("USD", "INR", allow_stale=True)
            if fx_rec.rate > 0:
                fx_rate = fx_rec.rate
                fx_meta = {
                    "usd_inr_rate": float(fx_rec.rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
                    "source": fx_rec.source,
                    "is_stale": bool(fx_rec.is_stale),
                    "timestamp": fx_rec.timestamp,
                }
        except Exception as exc:
            logger.debug("[PaperDesk] FX fetch fallback: %s", exc)

        def _usd(inr_val: Any) -> float:
            if fx_rate <= 0:
                return 0.0
            return float((to_decimal(inr_val) / fx_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        from agents.analytics.equity_ledger import build_equity_ledger
        from agents.analytics.performance_calculator import aggregate_trades_pnl
        from agents.analytics.performance_reconciliation import reconcile_equity_state

        stats_raw = engine.get_stats() if hasattr(engine, "get_stats") else {}
        risk_raw = engine.get_risk_state() if hasattr(engine, "get_risk_state") else {}
        all_closed_for_ledger = engine.get_history(limit=1000) if hasattr(engine, "get_history") else []
        unrealized_d = quantize_inr(portfolio.get("total_unrealized_pnl", 0.0))
        agg_desk = aggregate_trades_pnl(all_closed_for_ledger, open_unrealized_inr=float(unrealized_d))
        ledger_desk = build_equity_ledger(
            initial_capital=getattr(engine, "initial_capital", stats_raw.get("initial_capital", 100000.0)),
            closed_trades=all_closed_for_ledger,
            capital_events=getattr(engine, "capital_events", None),
            unrealized_pnl=float(unrealized_d),
        )
        recon_desk = reconcile_equity_state(
            ledger=ledger_desk,
            persisted_capital=getattr(engine, "capital", 100000.0),
            persisted_equity_history=engine.get_equity_curve() if hasattr(engine, "get_equity_curve") else [],
            persisted_daily_pnl=getattr(engine, "_daily_pnl", {}) or {},
            canonical_daily_pnl=agg_desk["daily_pnl"],
            unmodeled_cost_trade_ids=agg_desk["unmodeled_cost_trade_ids"],
            closed_trades=all_closed_for_ledger,
        )

        base_cap_d = quantize_inr(ledger_desk["initial_capital"])
        cash_cap_d = quantize_inr(ledger_desk["cash_equity"])
        total_eq_d = quantize_inr(ledger_desk["ledger_equity"])
        realized_d = quantize_inr(ledger_desk["net_realized_pnl"])
        persisted_cap_d = quantize_inr(getattr(engine, "capital", stats_raw.get("capital", 100000.0)))
        open_risk_d = quantize_inr(portfolio.get("total_open_risk", 0.0))

        heat_pct = 0.0
        try:
            heat_pct = round(float(engine.get_portfolio_heat_pct()) * 100.0, 2)
        except Exception:
            heat_pct = 0.0

        open_trades_enriched = []
        for row in (portfolio.get("open_positions") or []):
            r = dict(row)
            sym = str(r.get("symbol") or "").upper()
            bucket = _classify_desk_market(sym, r.get("market") or r.get("asset_class") or "")
            _, auto_quote, _ = resolve_instrument_identity(sym)
            quote_curr = str(r.get("quote_currency") or ("USD" if bucket == "COMMODITY" else auto_quote)).upper()
            entry_px = _safe_float(r.get("entry_price"), 0.0)
            cur_px = _safe_float(r.get("current_price"), entry_px)
            qty = _safe_float(r.get("quantity"), 0.0)
            direction = str(r.get("direction") or "LONG").upper()
            native_pnl = (cur_px - entry_px) * qty if direction in ("LONG", "BUY") else (entry_px - cur_px) * qty
            if quote_curr == "INR" and r.get("unrealized_pnl") is not None:
                native_pnl = _safe_float(r.get("unrealized_pnl"), native_pnl)
            r["market_bucket"] = bucket
            r["quote_currency"] = quote_curr
            r["native_entry"] = entry_px
            r["native_sl"] = _safe_float(r.get("stop_loss"), 0.0)
            r["native_tp"] = _safe_float(r.get("target"), 0.0)
            r["native_current"] = cur_px
            r["native_unrealized_pnl"] = round(native_pnl, 4 if quote_curr != "INR" else 2)
            r["unrealized_pnl_inr"] = float(quantize_inr(r.get("unrealized_pnl", 0.0)))
            r["unrealized_pnl_usd"] = _usd(r.get("unrealized_pnl", 0.0))
            r["live_stream_symbol"] = _binance_stream_sym(sym, bucket)
            open_trades_enriched.append(r)

        alerts_active = []
        alerts_closed = []
        alerts_stats = {}
        try:
            from agents.execution.signal_lifecycle import list_paper_alerts

            al_res = list_paper_alerts(limit=200)
            alerts_stats = al_res.get("stats") or {}
            closed_set = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "CANCELLED", "EXPIRED"}
            for a in (al_res.get("alerts") or []):
                ac = dict(a)
                bkt = _classify_desk_market(ac.get("symbol", ""), ac.get("market", ""))
                ac["market_bucket"] = bkt
                ac["live_stream_symbol"] = _binance_stream_sym(ac.get("symbol", ""), bkt)
                if ac.get("paper_trade_id") is None:
                    ac.setdefault("paper_trade_id", None)
                if not ac.get("engine_sync_status"):
                    ac["engine_sync_status"] = (
                        "LINKED_OPEN" if ac.get("paper_trade_id") is not None else "LEGACY_UNLINKED"
                    )
                ac.setdefault("capital_source", None)
                if ac.get("status") in closed_set:
                    alerts_closed.append(ac)
                else:
                    alerts_active.append(ac)
        except Exception as exc:
            logger.debug("[PaperDesk] paper_alerts unavailable: %s", exc)

        market_focus = {
            "nse_enabled": True,
            "crypto_enabled": True,
            "forex_enabled": True,
            "commodity_enabled": True,
        }
        try:
            from agents.execution.market_control import get_market_focus_state

            mf = get_market_focus_state()
            if isinstance(mf, dict):
                market_focus = {
                    "active_focus": mf.get("active_focus", "all"),
                    "nse_enabled": bool(mf.get("nse_enabled", True)),
                    "crypto_enabled": bool(mf.get("crypto_enabled", True)),
                    "forex_enabled": bool(mf.get("forex_enabled", True)),
                    "commodity_enabled": bool(mf.get("commodity_enabled", True)),
                }
        except Exception as exc:
            logger.debug("[PaperDesk] market_focus read skipped: %s", exc)

        learning_summary = {"status": "unavailable", "markets": [], "ml_gate": {"approved": False}}
        try:
            from agents.analytics.feedback_loop import get_multi_market_learning_status

            ls = get_multi_market_learning_status()
            learning_summary = {
                "status": ls.get("status", "ok"),
                "unlock_min_trades": ls.get("unlock_min_trades", 30),
                "total_paper_forward_trades": ls.get("total_paper_forward_trades", 0),
                "ml_gate": ls.get("ml_gate") or {"approved": False},
                "markets": ls.get("markets") or [],
            }
        except Exception as exc:
            logger.debug("[PaperDesk] learning_summary unavailable: %s", exc)

        closed_hist = []
        for t in (trades_res if isinstance(trades_res, list) else (trades_res.get("trades") or [])):
            td = dict(t)
            td["market_bucket"] = _classify_desk_market(td.get("symbol", ""), td.get("market") or td.get("asset_class") or "")
            td["record_kind"] = "TRADE"
            gross_pct = _safe_float(td.get("pnl_pct"), 0.0) if td.get("pnl_pct") is not None else None
            entry_v = _safe_float(td.get("entry_price"), 0.0)
            qty_v = _safe_float(td.get("quantity"), 0.0)
            fx_e = _safe_float(td.get("fx_rate_entry") or td.get("fx_rate_at_entry") or 1.0, 1.0)
            if td["market_bucket"] == "NSE" or fx_e <= 0:
                fx_e = 1.0
            notional_inr = entry_v * qty_v * fx_e
            net_v = td.get("net_pnl")
            if net_v is None and td.get("pnl_inr") is not None:
                net_v = td.get("pnl_inr")
            td["gross_pnl_pct"] = round(gross_pct, 4) if gross_pct is not None else None
            if net_v is not None and notional_inr > 1e-6:
                td["net_pnl_pct"] = round((_safe_float(net_v, 0.0) / notional_inr) * 100.0, 4)
                td["return_basis"] = "NET"
            else:
                td["net_pnl_pct"] = td["gross_pnl_pct"]
                td["return_basis"] = "GROSS_FALLBACK"
            closed_hist.append(td)

        return {
            "status": "ok",
            "paper_only": True,
            "account_id": account_id,
            "market_focus": market_focus,
            "fx": fx_meta,
            "equity": {
                "initial_capital_inr": float(base_cap_d),
                "cash_capital_inr": float(cash_cap_d),
                "persisted_gross_capital_inr": float(persisted_cap_d),
                "total_equity_inr": float(total_eq_d),
                "unrealized_pnl_inr": float(unrealized_d),
                "realized_pnl_inr": float(realized_d),
                "deposits_inr": float(quantize_inr(ledger_desk["deposits"])),
                "withdrawals_inr": float(quantize_inr(ledger_desk["withdrawals"])),
                "open_risk_inr": float(open_risk_d),
                "capital_usd": _usd(cash_cap_d),
                "equity_usd": _usd(total_eq_d),
                "unrealized_usd": _usd(unrealized_d),
                "realized_usd": _usd(realized_d),
                "open_risk_usd": _usd(open_risk_d),
                "accounting_basis": "AUTHORITATIVE_NET_LEDGER",
                "reconciliation_status": recon_desk["status"],
                "reconciliation_delta_inr": recon_desk["cash_delta_inr"],
                "other_cash_flows": recon_desk["other_cash_flows"],
            },
            "risk_state": {
                "open_positions_count": len(open_trades_enriched),
                "max_positions": 5,
                "consecutive_losses_today": int(risk_raw.get("consecutive_losses", getattr(engine, "_consecutive_losses", 0)) or 0),
                "max_consecutive_losses": 3,
                "circuit_breaker_active": bool(risk_raw.get("circuit_breaker_active", getattr(engine, "_circuit_breaker_active", False))),
                "circuit_breaker_reason": str(risk_raw.get("circuit_breaker_reason", getattr(engine, "_circuit_breaker_reason", "")) or ""),
                "heat_pct": heat_pct,
                "valuation_status": portfolio.get("valuation_status", "UNKNOWN"),
                "unpriced_quotes_count": portfolio.get("unpriced_quotes_count", 0),
            },
            "risk_metrics": portfolio.get("risk_metrics") or {},
            "drawdown": portfolio.get("drawdown") or {},
            "concentration_warnings": portfolio.get("concentration_warnings") or [],
            "pnl_attribution_today": portfolio.get("pnl_attribution") or {},
            "pnl_attribution": portfolio.get("pnl_attribution") or {},
            "open_trades": open_trades_enriched,
            "paper_alerts": {
                "active": alerts_active,
                "closed": alerts_closed,
                "stats": alerts_stats,
            },
            "closed_history": closed_hist,
            "total_closed_trades": int(portfolio.get("total_closed", len(all_closed_for_ledger)) or 0),
            "closed_history_limit": int(limit),
            "learning_summary": learning_summary,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    return await asyncio.to_thread(_build_extras)

