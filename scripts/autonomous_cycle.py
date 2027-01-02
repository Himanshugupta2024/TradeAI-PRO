"""
TradeAI PRO — Production-Grade Zero-Click Autonomous Paper Worker.
==================================================================
Runs a single, deterministic, idempotent cycle of market intelligence,
signal generation, risk-gated paper execution, position management, and
autonomous decision feed updates.

Designed for:
  - GitHub Actions cron runs (every 15-30m during market hours)
  - Supabase Database Webhook / pg_cron triggers
  - Manual execution via CLI or API dispatch
  - Zero-click paper execution (NO real-money broker integration)

Usage:
  python scripts/autonomous_cycle.py [--universe tier1|crypto|nse|all|SYM1,SYM2] [--force-scan] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import logging
import math
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")
from pathlib import Path
from typing import Any, Optional

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from config import settings
from db.connection import init_db, SessionLocal
from db.runtime_state import get_runtime_state, set_runtime_state
from agents.execution.distributed_lock import DistributedLock, DistributedLockManager
from agents.execution.idempotency import (
    generate_signal_id,
    is_signal_already_executed,
    record_autonomous_decision_to_db,
)
from agents.execution.session_guard import (
    is_nse_market_open,
    check_session_gate,
    evaluate_data_freshness,
    get_current_ist_time,
)
from agents.execution.autonomous_daemon import get_autonomous_daemon
from agents.execution.paper_trading import PaperTradingEngine, PaperTrade
from agents.market_intelligence.nse_fetcher import NSE_SYMBOLS, fetch_arbitrary_symbol, fetch_ohlcv
from db.ohlcv_cache import ensure_ohlcv_cache_table
from agents.data_ingestion.binance_fetcher import fetch_historical
from agents.feature_engine.indicators import calculate_indicators
from agents.feature_engine.regime_detector import detect_regime
from agents.feature_engine.trend import classify_trend, propagate_trend_to_ltf
from agents.signal_engine.signal_generator import generate_signals

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("autonomous_cycle")

# Default Tier-1 liquid universes (aligned with NSE_SYMBOLS top 30 equities for broad sector rotation)
TIER1_NSE = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK",
    "SBIN", "BHARTIARTL", "KOTAKBANK", "LT", "ITC",
    "AXISBANK", "HINDUNILVR", "BAJFINANCE", "MARUTI", "TITAN",
    "WIPRO", "TATAMOTORS", "SUNPHARMA", "ULTRACEMCO", "ADANIENT",
    "ADANIPORTS", "TATASTEEL", "JSWSTEEL", "HINDALCO", "COALINDIA",
    "NTPC", "POWERGRID", "ONGC", "TECHM", "HCLTECH",
]
TIER1_CRYPTO = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TradeAI PRO Autonomous Paper Worker (Single Cycle)")
    parser.add_argument(
        "--universe",
        type=str,
        default=getattr(settings, "AUTONOMOUS_DEFAULT_UNIVERSE", "dynamic"),
        help="Asset universe: dynamic (NIFTY 500 3-stage selector), tier1, nse, crypto, all, or comma-separated symbols",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Unique identifier for this run. If omitted, an ID is automatically generated.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=True,
        help="Run exactly one cycle and terminate (default: True).",
    )
    parser.add_argument(
        "--force-scan",
        action="store_true",
        default=False,
        help="Bypass market session hours check (useful for testing or crypto-only runs).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Calculate indicators and signals without executing paper orders.",
    )
    parser.add_argument(
        "--settlement-sweep",
        action="store_true",
        default=False,
        help="Execute official NSE VWAP settlement sweep (15:35-15:55 IST) and persist EOD snapshot.",
    )
    parser.add_argument(
        "--premarket-prep",
        action="store_true",
        default=False,
        help="Execute 08:55 IST pre-market preparation to cache 199-bar base states for live O(1) blending.",
    )
    parser.add_argument(
        "--max-symbols",
        type=int,
        default=35,
        help="Maximum number of symbols to evaluate per cycle.",
    )
    return parser.parse_args()


def resolve_universe(universe_arg: str, max_symbols: int = 35) -> list[str]:
    from agents.execution.market_control import is_crypto_forex_enabled, is_crypto_schedule_active
    import agents.execution.session_guard as sg
    crypto_enabled = is_crypto_forex_enabled()

    u = universe_arg.strip().lower()
    is_nse_open, _ = sg.is_nse_market_open()

    if u == "dynamic":
        try:
            from agents.selector.universe import resolve_dynamic_nse_universe
            dyn_syms, _ = resolve_dynamic_nse_universe()
            symbols = list(dyn_syms[:max_symbols])
        except Exception:
            symbols = list(TIER1_NSE[:max_symbols])
        if crypto_enabled:
            symbols = (list(TIER1_CRYPTO) + symbols) if not is_nse_open else (symbols + list(TIER1_CRYPTO))
        return symbols[:max_symbols]

    if not crypto_enabled:
        # Strict Section 6A policy: Crypto/Forex disabled, zero instruments included
        if u == "crypto":
            return []
        if u in ("tier1", "nse"):
            symbols = list(TIER1_NSE)
        elif u == "all":
            nse_all = list(settings.NSE_SYMBOLS.keys()) if isinstance(settings.NSE_SYMBOLS, dict) else list(settings.NSE_SYMBOLS)
            symbols = list(nse_all[:max_symbols])
        else:
            symbols = [s.strip().upper() for s in universe_arg.split(",") if s.strip() and "/" not in s]
        return [s for s in symbols if "/" not in s][:max_symbols]

    # When crypto is explicitly enabled under section 6A:
    if u == "tier1":
        symbols = (TIER1_CRYPTO + TIER1_NSE) if not is_nse_open else (TIER1_NSE + TIER1_CRYPTO)
    elif u == "nse":
        symbols = list(TIER1_NSE)
    elif u == "crypto":
        symbols = list(TIER1_CRYPTO)
    elif u == "all":
        nse_all = list(settings.NSE_SYMBOLS.keys()) if isinstance(settings.NSE_SYMBOLS, dict) else list(settings.NSE_SYMBOLS)
        crypto_all = list(settings.CRYPTO_SYMBOLS.keys()) if isinstance(settings.CRYPTO_SYMBOLS, dict) else list(settings.CRYPTO_SYMBOLS)
        symbols = (crypto_all[:5] + nse_all[:15]) if not is_nse_open else (nse_all[:15] + crypto_all[:5])
    else:
        symbols = [s.strip().upper() for s in universe_arg.split(",") if s.strip()]

    if not is_nse_open:
        crypto_syms = [s for s in symbols if "/" in s]
        other_syms = [s for s in symbols if "/" not in s]
        symbols = crypto_syms + other_syms

    return symbols[:max_symbols]


def _fetch_nse_df_any(sym: str, period: str, interval: str) -> Optional[pd.DataFrame]:
    """Fetch OHLCV using NSE_SYMBOLS map first, falling back to arbitrary <SYMBOL>.NS for NIFTY 500."""
    df = fetch_ohlcv(sym, period, interval)
    if df is not None and not df.empty:
        return df
    clean = (sym or "").strip().upper()
    if not clean:
        return None
    yf_target = clean if ("." in clean or " " in clean or clean.startswith("^")) else f"{clean}.NS"
    return fetch_arbitrary_symbol(yf_target, period, interval)


def _resolve_nse_yfinance_ticker(sym: str) -> str:
    """Resolve display symbol (e.g. TATAMOTORS) to its canonical yfinance ticker (e.g. TMCV.NS)."""
    return settings.NSE_TICKER_MAP.get(sym) or NSE_SYMBOLS.get(sym) or sym


def _warm_corporate_event_cache(sym: str) -> None:
    """Pre-warm corporate_events cache using mapped ticker so renamed/demerged names avoid 404."""
    if "/" in sym:
        return
    mapped = _resolve_nse_yfinance_ticker(sym)
    if not mapped or not mapped.endswith(".NS") or mapped == f"{sym}.NS":
        return
    try:
        from agents.data_ingestion import corporate_events

        if corporate_events.get_cached_days_to_next_event(sym) is not None:
            return
        days = corporate_events.get_symbol_days_to_next_event(mapped)
        mapped_clean = mapped[:-3].strip().upper()
        cache_map = getattr(corporate_events, "_event_days_cache", None)
        if isinstance(cache_map, dict):
            entry = cache_map.get(mapped_clean)
            if isinstance(entry, dict):
                cache_map[sym.strip().upper()] = dict(entry)
            else:
                cache_map[sym.strip().upper()] = {"days": days, "ts": time.time(), "ttl": 3600}
    except Exception:
        pass


def _extract_candle_dt(df: pd.DataFrame, is_crypto: bool) -> Optional[datetime]:
    """Extract the latest bar timestamp as a timezone-aware datetime."""
    try:
        if df is None or df.empty:
            return None
        c_ts = df["timestamp"].iloc[-1] if "timestamp" in df.columns and len(df["timestamp"]) > 0 else df.index[-1]
        c_bar_dt = None
        if isinstance(c_ts, str):
            c_bar_dt = datetime.fromisoformat(c_ts.replace("Z", "+00:00"))
        elif hasattr(c_ts, "to_pydatetime"):
            c_bar_dt = c_ts.to_pydatetime()
        elif isinstance(c_ts, datetime):
            c_bar_dt = c_ts
        if c_bar_dt is None:
            return None
        if c_bar_dt.tzinfo is None:
            c_bar_dt = c_bar_dt.replace(tzinfo=timezone.utc if is_crypto else _IST)
        return c_bar_dt
    except Exception:
        return None


def _extract_stage_b_fallback_map(dynamic_selection_result: Optional[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index Stage B/C top selections eligible for live entry as HOLD fallback candidates."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(dynamic_selection_result, dict):
        return out
    for item in dynamic_selection_result.get("top_selections") or []:
        if not isinstance(item, dict):
            continue
        if item.get("eligible_for_live_entry") is not True:
            continue
        sym = str(item.get("symbol") or "").strip().upper()
        direction = str(item.get("direction") or "").strip().upper()
        if not sym or direction not in ("LONG", "SHORT"):
            continue
        try:
            entry = float(item.get("entry") or item.get("entry_ref") or item.get("ltp") or 0.0)
            sl = float(item.get("stop_loss") or 0.0)
            tp = float(item.get("target") or 0.0)
            reported_rr = float(item.get("risk_reward") or 0.0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(entry) and math.isfinite(sl) and math.isfinite(tp)):
            continue
        if entry <= 0 or sl <= 0 or tp <= 0:
            continue
        if direction == "LONG" and not (sl < entry < tp):
            continue
        if direction == "SHORT" and not (tp < entry < sl):
            continue
        risk = abs(entry - sl)
        computed_rr = abs(tp - entry) / risk if risk > 0 else 0.0
        if computed_rr < 1.5 or (reported_rr > 0 and reported_rr < 1.5):
            continue
        out[sym] = item
    return out


def _resolve_strategy_name(sig_last: Any, fallback: str = "AUTONOMOUS_V1") -> str:
    """Preserve real signal_type label when present, falling back cleanly."""
    raw = sig_last.get("signal_type") if hasattr(sig_last, "get") else None
    if raw is None:
        return fallback
    if isinstance(raw, float) and math.isnan(raw):
        return fallback
    name = str(raw).strip()
    if not name or name.upper() in ("NONE", "NAN", "NULL", "HOLD"):
        return fallback
    return name


def _normalize_skip_bucket(reason: str) -> str:
    """Collapse variable skip messages into stable per-cycle counter keys."""
    r = str(reason or "").strip()
    if not r:
        return "UNKNOWN"
    u = r.upper()
    if "COOLDOWN" in u:
        return "COOLDOWN"
    if "BELOW_MIN_QS" in u:
        return "BELOW_MIN_QS"
    if "BELOW_MIN_CONF" in u:
        return "BELOW_MIN_CONF"
    if "BELOW_MIN_1.5" in u or "GEOMETRY_RR" in u:
        return "RR_BELOW_MIN"
    if "INVALID_GEOMETRY" in u:
        return "INVALID_GEOMETRY"
    if "LEARNING_SUPPRESSED" in u:
        return "LEARNING_SUPPRESSED"
    if "STAND_DOWN" in u:
        return "POSTURE_STAND_DOWN"
    if "MAX_POSITIONS" in u:
        return "MAX_POSITIONS"
    if "DUPLICATE" in u:
        return "DUPLICATE_SIGNAL"
    if "VOLUME" in u:
        return "VOLUME_GATE"
    if "EMA200" in u:
        return "EMA200_FILTER"
    if "MTF" in u:
        return "MTF_MISMATCH"
    if "CONFLUENCE" in u:
        return "CONFLUENCE_LOW"
    token = u.split()[0].rstrip(":,;—-")
    return token[:48] or "UNKNOWN"


def _bump_skip(skip_reasons: dict[str, int], reason: str) -> None:
    key = _normalize_skip_bucket(reason)
    skip_reasons[key] = int(skip_reasons.get(key, 0)) + 1


def _record_skipped_candidate(
    cand: dict[str, Any],
    *,
    sig_prefix: str,
    run_id: str,
    today_str: str,
    reason: str,
    posture: str,
    daemon: Any,
    engine_inst: Any,
    summary: dict[str, Any],
    computed_qty: float | int = 0,
    action: str = "SKIPPED",
) -> None:
    """Emit a consistent execution-ledger entry for a skipped/rejected candidate."""
    sym = cand["symbol"]
    direction = cand["direction"]
    sig_id = cand.get("signal_id") or generate_signal_id(
        sym, cand["strategy"], direction, cand["candle_time"], today_str
    )
    cand["signal_id"] = sig_id
    record_autonomous_decision_to_db(
        signal_id=f"{sig_prefix}-{sig_id}-{int(time.time())}",
        run_id=run_id,
        symbol=sym,
        action=action,
        direction=direction,
        entry_price=cand.get("entry"),
        stop_loss=cand.get("stop_loss"),
        target_price=cand.get("target"),
        quality_score=cand.get("quant_score"),
        confluence_score=cand.get("confidence"),
        risk_reward=cand.get("risk_reward"),
        market_regime=cand.get("regime"),
        source_freshness=cand.get("data_status"),
        reason=reason,
        meta={
            "symbol": sym,
            "decision": action,
            "reason": reason,
            "posture": posture,
            "computed_qty": computed_qty,
            "capital_available": engine_inst.capital,
        },
    )
    daemon.record_decision(
        action=action,
        symbol=sym,
        direction=direction,
        price=float(cand.get("entry") or 0.0),
        reason=reason,
        qs_score=float(cand.get("quant_score") or 0.0),
        ai_confidence=float(cand.get("confidence") or 0.0),
    )
    summary["decisions_recorded"] += 1


async def run_single_autonomous_cycle(
    universe_arg: str = getattr(settings, "AUTONOMOUS_DEFAULT_UNIVERSE", "dynamic"),
    run_id: Optional[str] = None,
    force_scan: bool = False,
    dry_run: bool = False,
    max_symbols: int = 35,
    settlement_sweep: bool = False,
    premarket_prep: bool = False,
) -> dict[str, Any]:
    """
    Execute one complete autonomous paper trading worker cycle.
    Returns summary dictionary of actions taken.
    """
    t0 = time.perf_counter()
    now_ist = get_current_ist_time()
    today_str = now_ist.date().isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    if not run_id:
        run_id = f"cycle-{now_ist.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"

    logger.info("================================================================================")
    logger.info("🚀 [AutonomousWorker] Starting Cycle: %s (IST: %s)", run_id, now_ist.strftime("%Y-%m-%d %H:%M:%S"))
    logger.info("   Options: universe=%s, force_scan=%s, dry_run=%s, max_symbols=%d, settlement_sweep=%s, premarket_prep=%s",
                universe_arg, force_scan, dry_run, max_symbols, settlement_sweep, premarket_prep)
    logger.info("================================================================================")

    # 1. Initialize Database
    try:
        init_db()
    except Exception as exc:
        logger.error("[AutonomousWorker] Database initialization failed: %s", exc)

    # 1b. Sync latest ML / calibrator model bundle from Supabase runtime_state
    try:
        from api.model_sync import sync_from_db

        sync_res = await asyncio.to_thread(sync_from_db)
        if isinstance(sync_res, dict) and sync_res.get("applied"):
            logger.info("🧠 [AutonomousWorker] Synced model bundle v%s from Supabase", sync_res.get("version"))
    except Exception as msync_exc:
        logger.debug("[AutonomousWorker] Model bundle sync skipped: %s", msync_exc)

    # 2. Acquire Distributed Lock
    lock_mgr = DistributedLockManager(default_duration_sec=660, heartbeat_timeout_sec=180)
    lock_acquired = lock_mgr.acquire(
        job_name="autonomous_paper_worker",
        run_id=run_id,
        duration_sec=660,
        meta={"source": "autonomous_cycle.py", "start_time": now_iso},
    )

    if not lock_acquired:
        logger.warning("⚠️ [AutonomousWorker] SKIP_ALREADY_RUNNING: Another worker holds the active lock. Exiting.")
        return {
            "ok": False,
            "status": "SKIP_ALREADY_RUNNING",
            "run_id": run_id,
            "reason": "Distributed lock held by another active worker",
        }

    summary: dict[str, Any] = {
        "ok": True,
        "run_id": run_id,
        "start_time": now_iso,
        "symbols_scanned": 0,
        "signals_generated": 0,
        "trades_executed": 0,
        "trades_closed": 0,
        "decisions_recorded": 0,
        "skip_reasons": {},
        "errors": [],
    }
    skip_reasons: dict[str, int] = summary["skip_reasons"]

    try:
        # 3. Market Session Awareness & Dynamic 3-Stage Selection
        is_nse_open, nse_reason = is_nse_market_open(now_ist)
        logger.info("[Session] Market Gate Evaluation -> NSE Open: %s (%s)", is_nse_open, nse_reason)

        is_settlement_window = settlement_sweep or (
            now_ist.weekday() < 5 and now_ist.hour == 15 and 35 <= now_ist.minute <= 55
        )
        is_premarket_window = premarket_prep or (
            now_ist.weekday() < 5 and ((now_ist.hour == 8 and now_ist.minute >= 45) or (now_ist.hour == 9 and now_ist.minute < 10))
        )

        daemon = get_autonomous_daemon()
        engine_inst = PaperTradingEngine()
        if hasattr(engine_inst, "tick_cooldowns"):
            prev_cd = dict(getattr(engine_inst, "_cooldowns", {}) or {})
            prev_until = dict(getattr(engine_inst, "_cooldown_until", {}) or {})
            ticked = bool(engine_inst.tick_cooldowns())
            expired_on_load = bool(getattr(engine_inst, "_cooldowns_expired_on_load", False))
            cd_changed = (
                ticked
                or expired_on_load
                or (getattr(engine_inst, "_cooldowns", {}) or {}) != prev_cd
                or (getattr(engine_inst, "_cooldown_until", {}) or {}) != prev_until
            )
            if cd_changed and not dry_run and hasattr(engine_inst, "_save"):
                try:
                    engine_inst._save()
                    if hasattr(engine_inst, "_cooldowns_expired_on_load"):
                        engine_inst._cooldowns_expired_on_load = False
                except Exception as cd_save_err:
                    logger.debug("[Cooldown] Failed to persist updated cooldowns: %s", cd_save_err)
        from agents.execution.market_control import is_crypto_forex_enabled
        crypto_enabled = is_crypto_forex_enabled()

        dynamic_selection_result: Optional[dict[str, Any]] = None
        stage_b_ohlcv: dict[str, dict[str, Any]] = {"5m": {}, "1d": {}}
        stage_b_top_map: dict[str, dict[str, Any]] = {}
        is_dynamic_mode = universe_arg.strip().lower() == "dynamic"

        if is_premarket_window:
            try:
                from agents.selector.baseline_store import build_daily_baselines_async
                from agents.selector.universe import resolve_dynamic_nse_universe

                dyn_syms, dyn_sectors = resolve_dynamic_nse_universe()
                await build_daily_baselines_async(dyn_syms, sector_map=dyn_sectors, force_refresh=True)
            except Exception as bl_exc:
                logger.debug("[PreMarketPrep] Dynamic baseline warm failed (non-fatal): %s", bl_exc)

        if is_dynamic_mode and (is_nse_open or force_scan or is_premarket_window):
            from agents.selector.outcome_tracker import record_daily_selections
            from agents.selector.reselector import DynamicStockSelector

            open_syms = [t.symbol for t in getattr(engine_inst, "open_trades", [])]
            selector = DynamicStockSelector()
            dynamic_selection_result = await selector.select_daily_opportunities(
                open_position_symbols=open_syms,
                now_ist=now_ist,
                force_scan=force_scan,
                force_refresh=force_scan or premarket_prep,
                premarket_override=bool(is_premarket_window and not is_nse_open),
                ohlcv_cache_out=stage_b_ohlcv,
            )
            summary["dynamic_selector"] = {
                "status": dynamic_selection_result.get("status"),
                "phase": dynamic_selection_result.get("phase"),
                "stage_a_count": dynamic_selection_result.get("stage_a_count", 0),
                "stage_b_count": dynamic_selection_result.get("stage_b_count", 0),
                "selected_count": len(dynamic_selection_result.get("top_selections") or []),
                "reselection_action": dynamic_selection_result.get("reselection_action"),
            }
            if dynamic_selection_result.get("top_selections") or dynamic_selection_result.get("swing_rankings"):
                await asyncio.to_thread(record_daily_selections, dynamic_selection_result, run_id=run_id)
            stage_b_top_map = _extract_stage_b_fallback_map(dynamic_selection_result)
            raw_symbols = [
                str(item["symbol"]).upper()
                for item in (dynamic_selection_result.get("top_selections") or [])
                if item.get("symbol")
            ]
            if crypto_enabled:
                raw_symbols.extend(TIER1_CRYPTO)
        else:
            raw_symbols = resolve_universe(universe_arg, max_symbols=max_symbols)

        active_symbols = []

        for sym in raw_symbols:
            is_crypto = "/" in sym
            if is_crypto:
                if crypto_enabled:
                    active_symbols.append(sym)
                else:
                    logger.debug("[Session] Skipping %s: Crypto/Forex disabled under Section 6A policy", sym)
            else:
                if is_nse_open or force_scan:
                    active_symbols.append(sym)
                else:
                    logger.debug("[Session] Skipping %s: NSE Cash market closed (%s)", sym, nse_reason)

        if is_settlement_window:
            logger.info("🏁 [SettlementSweep] Executing official NSE 15:42 IST VWAP settlement sweep...")
            try:
                from agents.market_intelligence.watchlist_analyzer import (
                    analyze_watchlist_symbols,
                    persist_watchlist_eod_snapshot,
                )
                nse_symbols = [s for s in raw_symbols if "/" not in s]
                if nse_symbols:
                    quant_quotes = await analyze_watchlist_symbols(nse_symbols, force_refresh=True)
                    saved = persist_watchlist_eod_snapshot(quant_quotes, settlement_type="OFFICIAL_VWAP_SETTLED")
                    logger.info("💾 [SettlementSweep] Persisted official EOD snapshot for %d symbols (saved: %s)", len(quant_quotes), saved)
                    summary["settlement_sweep"] = {"symbols": len(quant_quotes), "persisted": saved}
            except Exception as sw_exc:
                logger.error("[SettlementSweep] Failed to execute settlement sweep: %s", sw_exc)

            try:
                from agents.selector.outcome_tracker import resolve_open_selection_outcomes_async

                sel_eval = await resolve_open_selection_outcomes_async()
                summary["selector_outcome_eval"] = sel_eval
                logger.info(
                    "📊 [SelectorOutcome] Resolved %s/%s open daily selections (WR=%.1f%%)",
                    sel_eval.get("resolved", 0),
                    sel_eval.get("evaluated", 0),
                    sel_eval.get("win_rate_pct", 0.0),
                )
            except Exception as sel_eval_err:
                logger.debug("[SelectorOutcome] Settlement resolution skipped: %s", sel_eval_err)
        elif is_dynamic_mode and is_nse_open:
            # Resolve any overdue prior-day OPEN dynamic selections once at active cycle start
            try:
                from agents.selector.outcome_tracker import resolve_open_selection_outcomes_async

                sel_eval = await resolve_open_selection_outcomes_async(max_symbols=20)
                if sel_eval.get("resolved", 0) > 0:
                    summary["selector_outcome_eval"] = sel_eval
            except Exception:
                pass

        if is_premarket_window:
            logger.info("🌅 [PreMarketPrep] Executing 08:55 IST pre-market base indicator state & Morning Scan...")
            try:
                from agents.market_intelligence.watchlist_analyzer import (
                    extract_premarket_base_state,
                    persist_premarket_base_state,
                )
                from data.providers.yahoo import YahooProvider

                nse_symbols = [s for s in raw_symbols if "/" not in s]
                if nse_symbols:
                    provider = YahooProvider(timeout=10.0)
                    ohlcv_map = await provider.get_batch_ohlcv(nse_symbols, period="1y", interval="1d")
                    base_states = {}
                    for sym, df in ohlcv_map.items():
                        state = extract_premarket_base_state(df, sym)
                        if state:
                            base_states[sym] = state
                    saved = persist_premarket_base_state(base_states)
                    logger.info("💾 [PreMarketPrep] Persisted base states for %d symbols (saved: %s)", len(base_states), saved)
                    summary["premarket_prep"] = {"symbols": len(base_states), "persisted": saved}
            except Exception as pm_exc:
                logger.error("[PreMarketPrep] Failed to execute pre-market prep: %s", pm_exc)

            try:
                from agents.stock_screener import run_morning_scan_once

                morning_rows = await asyncio.to_thread(run_morning_scan_once)
                logger.info("🌅 [MorningScan] Persisted %d morning scan picks for %s", len(morning_rows), today_str)
                summary["morning_scan"] = {"candidates": len(morning_rows), "trigger": "premarket_prep"}
            except Exception as ms_exc:
                logger.warning("[MorningScan] Pre-market morning scan failed (non-fatal): %s", ms_exc)
        elif is_nse_open and now_ist.hour < 11:
            # Backfill today's MorningScan on the first active morning cycle if the 08:55 IST cron skipped/missed.
            try:
                from db.models import MorningScan

                def _has_today_morning_scan() -> bool:
                    with SessionLocal() as db:
                        return db.query(MorningScan.id).filter(MorningScan.scan_date == now_ist.date()).first() is not None

                if not await asyncio.to_thread(_has_today_morning_scan):
                    from agents.stock_screener import run_morning_scan_once

                    morning_rows = await asyncio.to_thread(run_morning_scan_once)
                    logger.info("🌅 [MorningScan] Backfilled %d morning scan picks for %s", len(morning_rows), today_str)
                    summary["morning_scan"] = {"candidates": len(morning_rows), "trigger": "morning_backfill"}
            except Exception as ms_exc:
                logger.debug("[MorningScan] Morning backfill skipped: %s", ms_exc)

        # Ensure held open paper positions always get price/ATR updates even if rotated off shortlist
        open_hold_symbols: list[str] = []
        if not active_symbols:
            if is_dynamic_mode and dynamic_selection_result and dynamic_selection_result.get("status") == "NO_TRADE" and (is_nse_open or force_scan):
                logger.info("ℹ️ [DynamicSelector] Stage C returned NO_TRADE (0 qualifying setups). No trades forced.")
                record_autonomous_decision_to_db(
                    signal_id=f"notrade-{today_str}-{now_ist.strftime('%H%M')}",
                    run_id=run_id,
                    symbol="NIFTY500",
                    action="NO_TRADE",
                    direction="NEUTRAL",
                    reason="Dynamic Daily Selector returned NO_TRADE: zero candidates cleared quality/R:R/freshness gates.",
                )
                summary["decisions_recorded"] += 1
                summary["status"] = "NO_TRADE"
                summary["reason"] = dynamic_selection_result.get("no_trade_reason") or "NO_QUALIFYING_OPPORTUNITIES"

                # Still manage any open positions under existing risk/trailing/EOD rules
                held_prices: dict[str, Any] = {}
                held_atrs: dict[str, float] = {}
                for t in getattr(engine_inst, "open_trades", []):
                    h_sym = str(t.symbol or "").upper()
                    if not h_sym:
                        continue
                    try:
                        h_df = await asyncio.to_thread(fetch_historical, h_sym, "5m", 3) if "/" in h_sym else await asyncio.to_thread(_fetch_nse_df_any, h_sym, "5d", "5m")
                        if h_df is not None and not h_df.empty:
                            h_ind = calculate_indicators(h_df)
                            h_last = h_ind.iloc[-1]
                            held_prices[h_sym] = {
                                "close": float(h_last.get("close", 0.0)),
                                "high": float(h_last.get("high", 0.0)),
                                "low": float(h_last.get("low", 0.0)),
                                "atr": float(h_last.get("ATR", 0.0)) if pd.notna(h_last.get("ATR")) else 0.0,
                                "rsi": float(h_last.get("RSI", 50.0)) if pd.notna(h_last.get("RSI")) else 50.0,
                            }
                            held_atrs[h_sym] = held_prices[h_sym]["atr"]
                    except Exception:
                        continue
                if held_prices:
                    closed_held = daemon.manage_open_trades(engine_inst, held_prices, held_atrs)
                    summary["trades_closed"] = len(closed_held)
                summary["open_positions"] = len(engine_inst.open_trades)
                return summary

            logger.info("ℹ️ [Session] No eligible symbols for active market hours. Standby status maintained.")
            from db.runtime_state import get_runtime_state
            existing = get_runtime_state("autonomous_feed:v1", []) or []
            if not existing or existing[0].get("action") not in ("MARKET_CLOSED", "SYSTEM_STANDBY"):
                from agents.execution.session_guard import get_next_nse_session
                _, next_desc = get_next_nse_session(now_ist)
                record_autonomous_decision_to_db(
                    signal_id=f"mc-{today_str}",
                    run_id=run_id,
                    symbol="NSE",
                    action="MARKET_CLOSED",
                    direction="NEUTRAL",
                    reason=f"NSE cash market closed ({nse_reason}). Next session: {next_desc}.",
                )
            summary["status"] = "MARKET_CLOSED"
            summary["reason"] = nse_reason
            return summary

        logger.info("[Universe] Active symbols to scan (%d): %s", len(active_symbols), active_symbols)

        # Held open positions outside today's shortlist keep price tracking without triggering duplicate entries
        active_set = {s.strip().upper().replace(".NS", "") for s in active_symbols}
        for t in getattr(engine_inst, "open_trades", []):
            h_clean = str(t.symbol or "").strip().upper().replace(".NS", "")
            if h_clean and "/" not in h_clean and h_clean not in active_set:
                open_hold_symbols.append(h_clean)

        market_prices: dict[str, Any] = {}
        regimes: dict[str, str] = {}
        atr_lookup: dict[str, float] = {}
        symbol_dfs: dict[str, Any] = {}
        candidate_signals: list[dict[str, Any]] = []
        all_scanned_signals: list[dict[str, Any]] = []
        max_bar_dt: datetime | None = None

        # 5. Data Ingestion, Freshness Verification & Feature Computation (bounded concurrency)
        try:
            await asyncio.to_thread(ensure_ohlcv_cache_table)
        except Exception as cache_exc:
            logger.warning("[AutonomousWorker] OHLCV cache pre-init skipped (non-fatal): %s", cache_exc)

        sem = asyncio.Semaphore(4)
        last_hb_ts = time.monotonic()

        def _compute_symbol_signals(
            sym: str,
            raw_df: pd.DataFrame,
            htf_df: Optional[pd.DataFrame],
        ) -> tuple[pd.DataFrame, Any, pd.DataFrame]:
            enriched = calculate_indicators(raw_df)
            if (
                htf_df is not None
                and not htf_df.empty
                and len(htf_df) >= 20
                and "timestamp" in enriched.columns
                and "timestamp" in htf_df.columns
            ):
                htf_enriched = calculate_indicators(htf_df)
                htf_classified = classify_trend(htf_enriched)
                enriched = propagate_trend_to_ltf(enriched, htf_classified)
            else:
                enriched = classify_trend(enriched)
            regime = detect_regime(enriched)
            sig_df = generate_signals(enriched, symbol=sym, regime=regime)
            return enriched, regime, sig_df

        async def _scan_symbol(sym: str) -> dict[str, Any]:
            nonlocal last_hb_ts
            async with sem:
                try:
                    is_crypto = "/" in sym
                    if is_crypto:
                        df = await asyncio.to_thread(fetch_historical, sym, "5m", 3)
                    else:
                        df = stage_b_ohlcv.get("5m", {}).get(sym)
                        if df is None or (hasattr(df, "empty") and df.empty):
                            df = await asyncio.to_thread(_fetch_nse_df_any, sym, "5d", "5m")

                    if df is None or df.empty or len(df) < 15:
                        logger.debug("[Fetch] Insufficient data for %s", sym)
                        return {"symbol": sym, "status": "insufficient"}

                    freshness, age_sec = await asyncio.to_thread(evaluate_data_freshness, df, sym)
                    if freshness in ("STALE", "IMPOSSIBLE_SESSION_TIME") or (freshness == "EOD" and not is_crypto):
                        return {
                            "symbol": sym,
                            "status": "freshness_skip",
                            "freshness": freshness,
                            "age_sec": age_sec,
                        }

                    htf_df = None
                    daily_df = None
                    try:
                        if is_crypto:
                            htf_df = await asyncio.to_thread(fetch_historical, sym, "1h", 30)
                            daily_df = htf_df
                        else:
                            daily_df = stage_b_ohlcv.get("1d", {}).get(sym)
                            if daily_df is None or (hasattr(daily_df, "empty") and daily_df.empty):
                                daily_df = await asyncio.to_thread(_fetch_nse_df_any, sym, "60d", "1d")
                            htf_df = stage_b_ohlcv.get("1h", {}).get(sym)
                            if htf_df is None or (hasattr(htf_df, "empty") and htf_df.empty):
                                htf_df = await asyncio.to_thread(_fetch_nse_df_any, sym, "30d", "1h")
                            if htf_df is None or (hasattr(htf_df, "empty") and htf_df.empty) or len(htf_df) < 20:
                                htf_df = daily_df
                    except Exception:
                        htf_df = daily_df

                    prev_close_val = None
                    try:
                        ref_df = daily_df if daily_df is not None else htf_df
                        if ref_df is not None and not ref_df.empty and "close" in ref_df.columns:
                            if is_crypto:
                                if len(ref_df) >= 25:
                                    prev_close_val = float(ref_df["close"].iloc[-25])
                                elif len(ref_df) >= 2:
                                    prev_close_val = float(ref_df["close"].iloc[-2])
                            elif "timestamp" in ref_df.columns:
                                ref_dates = pd.to_datetime(ref_df["timestamp"]).dt.date
                                prior_rows = ref_df[ref_dates < now_ist.date()]
                                if not prior_rows.empty:
                                    prev_close_val = float(prior_rows["close"].iloc[-1])
                            elif len(ref_df) >= 2:
                                prev_close_val = float(ref_df["close"].iloc[-2])
                    except Exception:
                        prev_close_val = None

                    if not is_crypto:
                        _warm_corporate_event_cache(sym)

                    df, regime, sig_df = await asyncio.to_thread(_compute_symbol_signals, sym, df, htf_df)

                    now_mono = time.monotonic()
                    if now_mono - last_hb_ts >= 30.0:
                        last_hb_ts = now_mono
                        await asyncio.to_thread(
                            lock_mgr.heartbeat, "autonomous_paper_worker", run_id, 660
                        )

                    return {
                        "symbol": sym,
                        "status": "ok",
                        "is_crypto": is_crypto,
                        "df": df,
                        "freshness": freshness,
                        "age_sec": age_sec,
                        "regime": regime,
                        "sig_df": sig_df,
                        "prev_close": prev_close_val,
                    }
                except Exception as sym_err:
                    return {"symbol": sym, "status": "error", "error": str(sym_err)}

        scan_results = await asyncio.gather(*(_scan_symbol(sym) for sym in active_symbols))

        for res in scan_results:
            sym = res["symbol"]
            status = res.get("status")
            if status == "insufficient":
                continue
            if status == "error":
                logger.warning("[Scan] Error scanning %s: %s", sym, res["error"])
                summary["errors"].append({"symbol": sym, "error": res["error"]})
                continue
            if status == "freshness_skip":
                freshness = res["freshness"]
                age_sec = res["age_sec"]
                if freshness == "STALE":
                    _bump_skip(skip_reasons, "STALE_DATA")
                    logger.warning("[Freshness] Symbol %s data is STALE (age: %.1fm). Skipping entry.", sym, age_sec / 60.0)
                    record_autonomous_decision_to_db(
                        signal_id=f"stale-{sym}-{today_str}-{int(time.time())}",
                        run_id=run_id,
                        symbol=sym,
                        action="SKIP_STALE_DATA",
                        direction="HOLD",
                        source_freshness="STALE",
                        reason=f"Market data age is {age_sec/60.0:.1f}m, exceeding 60m threshold",
                    )
                    summary["decisions_recorded"] += 1
                elif freshness == "IMPOSSIBLE_SESSION_TIME":
                    _bump_skip(skip_reasons, "IMPOSSIBLE_SESSION_TIME")
                    logger.warning("[Freshness] Symbol %s has IMPOSSIBLE_SESSION_TIME. Skipping entry.", sym)
                    record_autonomous_decision_to_db(
                        signal_id=f"reject-impossible-{sym}-{today_str}-{int(time.time())}",
                        run_id=run_id,
                        symbol=sym,
                        action="SKIP_IMPOSSIBLE_SESSION_TIME",
                        direction="HOLD",
                        source_freshness="IMPOSSIBLE_SESSION_TIME",
                        reason="Candle timestamp is outside valid NSE market trading session (09:15-15:30 IST)",
                    )
                    summary["decisions_recorded"] += 1
                else:
                    _bump_skip(skip_reasons, "PRIOR_EOD_BAR")
                    logger.debug("[Freshness] Symbol %s returned prior EOD bar during intraday. Skipping entry.", sym)
                continue

            df = res["df"]
            freshness = res["freshness"]
            age_sec = res["age_sec"]
            regime = res["regime"]
            sig_df = res["sig_df"]

            summary["symbols_scanned"] += 1

            is_crypto_sym = bool(res.get("is_crypto"))
            c_bar_dt = _extract_candle_dt(df, is_crypto_sym)
            if c_bar_dt is not None:
                c_bar_utc = c_bar_dt.astimezone(timezone.utc)
                if max_bar_dt is None or c_bar_utc > max_bar_dt.astimezone(timezone.utc):
                    max_bar_dt = c_bar_dt

            regimes[sym] = regime.value
            last = df.iloc[-1]
            close_price = float(last["close"])
            atr_val = float(last.get("ATR_14", 0.0))
            rsi_val = float(last.get("RSI_14", 50.0))
            prev_close_val = res.get("prev_close")
            change_pct_val = None
            if prev_close_val and prev_close_val > 0 and close_price > 0:
                pct_raw = ((close_price - prev_close_val) / prev_close_val) * 100.0
                if is_crypto_sym or abs(pct_raw) <= 20.0:
                    change_pct_val = round(pct_raw, 2)

            price_entry = {
                "close": round(close_price, 2),
                "high": round(float(last["high"]), 2),
                "low": round(float(last["low"]), 2),
                "atr": round(atr_val, 2),
                "rsi": round(rsi_val, 1),
                "regime": regime.value,
                "data_status": freshness,
                "freshness_sec": int(age_sec),
            }
            if prev_close_val and prev_close_val > 0:
                price_entry["prev_close"] = round(float(prev_close_val), 2)
            if change_pct_val is not None:
                price_entry["change_pct"] = change_pct_val
            vol_last = last.get("volume")
            if vol_last is not None and pd.notna(vol_last) and float(vol_last) > 0:
                price_entry["volume"] = float(vol_last)
            market_prices[sym] = price_entry
            atr_lookup[sym] = atr_val
            symbol_dfs[sym] = df

            if sig_df is not None and not sig_df.empty:
                sig_last = sig_df.iloc[-1]
                sig_action = str(sig_last.get("signal", "HOLD")).upper()
                c_time = c_bar_dt.isoformat() if c_bar_dt is not None else now_iso
                try:
                    ev_days = int(sig_last.get("days_to_next_event", 99) or 99)
                except (TypeError, ValueError):
                    ev_days = 99
                if ev_days == 99 and "/" not in sym:
                    try:
                        from agents.data_ingestion.corporate_events import get_symbol_days_to_next_event
                        ev_days = get_symbol_days_to_next_event(_resolve_nse_yfinance_ticker(sym))
                    except Exception:
                        ev_days = 99

                ctx_warn = sig_last.get("context_warning")
                if sig_action in ("LONG", "SHORT", "BUY", "SELL"):
                    norm_dir = "LONG" if sig_action in ("LONG", "BUY") else "SHORT"
                    raw_qs = sig_last.get("quality_score")
                    if raw_qs is None or pd.isna(raw_qs):
                        raw_qs = sig_last.get("quant_score")
                    if raw_qs is None or pd.isna(raw_qs):
                        raw_qs = sig_last.get("confidence", 65.0)
                    quant_score = float(raw_qs)

                    raw_conf = sig_last.get("confidence", 65.0)
                    ai_conf = float(raw_conf) if raw_conf is not None and pd.notna(raw_conf) else 65.0

                    raw_entry = sig_last.get("close", close_price)
                    entry_pr = float(raw_entry) if raw_entry is not None and pd.notna(raw_entry) else close_price

                    raw_sl = sig_last.get("stop_loss")
                    sl_pr = (
                        float(raw_sl)
                        if raw_sl is not None and pd.notna(raw_sl) and math.isfinite(float(raw_sl))
                        else 0.0
                    )

                    raw_tp = sig_last.get("target")
                    tp_pr = (
                        float(raw_tp)
                        if raw_tp is not None and pd.notna(raw_tp) and math.isfinite(float(raw_tp))
                        else 0.0
                    )
                    strategy_name = _resolve_strategy_name(sig_last, fallback="AUTONOMOUS_V1")

                    risk = abs(entry_pr - sl_pr)
                    reward = abs(tp_pr - entry_pr)
                    rr = reward / risk if risk > 0 else 0.0

                    if not ctx_warn:
                        try:
                            from api.service import _get_news_spike_warning
                            ctx_warn = _get_news_spike_warning(sym, cache_only=True)
                        except Exception:
                            ctx_warn = None

                    sig_dict = {
                        "symbol": sym,
                        "signal": norm_dir,
                        "direction": norm_dir,
                        "signal_status": "ACTIVE",
                        "actionable": True,
                        "quant_score": quant_score,
                        "quality_score": quant_score,
                        "confidence": ai_conf,
                        "entry": entry_pr,
                        "close": close_price,
                        "stop_loss": sl_pr,
                        "target": tp_pr,
                        "risk_reward": rr,
                        "atr": atr_val,
                        "rsi": rsi_val,
                        "regime": regime.value,
                        "trend": str(sig_last.get("htf_trend", "NEUTRAL")),
                        "strategy": strategy_name,
                        "candle_time": c_time,
                        "timestamp": c_time,
                        "data_status": freshness,
                        "days_to_next_event": ev_days,
                        "event_risk_active": bool(sig_last.get("event_risk_active", False)),
                        "context_score": float(sig_last.get("context_score", 0.0) or 0.0),
                        "context_warning": ctx_warn,
                        "news_sentiment_24hr": float(sig_last.get("news_sentiment_24hr", 0.0) or 0.0),
                        "news_sentiment_7d": float(sig_last.get("news_sentiment_7d", 0.0) or 0.0),
                        # Calibrated probability provenance, when the signal
                        # pipeline actually carries one. Never derived from
                        # the 0-100 `confidence` heuristic.
                        "p_calibrated": sig_last.get("p_calibrated"),
                        "p_source": sig_last.get("p_source"),
                        "calibration_active": sig_last.get("calibration_active"),
                    }
                    candidate_signals.append(sig_dict)
                    all_scanned_signals.append(sig_dict)
                    summary["signals_generated"] += 1
                elif sig_action == "SKIP":
                    raw_dir = str(sig_last.get("_raw_direction") or sig_last.get("direction") or "HOLD").upper()
                    if raw_dir in ("BUY", "SELL"):
                        raw_dir = "LONG" if raw_dir == "BUY" else "SHORT"
                    elif raw_dir not in ("LONG", "SHORT"):
                        raw_dir = "HOLD"

                    raw_sl = sig_last.get("stop_loss")
                    raw_tp = sig_last.get("target")
                    sl_pr = float(raw_sl) if raw_sl is not None and pd.notna(raw_sl) else None
                    tp_pr = float(raw_tp) if raw_tp is not None and pd.notna(raw_tp) else None
                    entry_pr = float(sig_last.get("close", close_price))
                    if sl_pr is not None and tp_pr is not None and abs(entry_pr - sl_pr) > 0:
                        rr = abs(tp_pr - entry_pr) / abs(entry_pr - sl_pr)
                    else:
                        rr = 0.0

                    skip_reason = str(
                        sig_last.get("skip_reason")
                        or sig_last.get("quality_hard_gate")
                        or sig_last.get("signal_conflict")
                        or "SKIP — Filtered by quality or safety gates"
                    ).strip()
                    _bump_skip(skip_reasons, skip_reason)
                    quant_score = float(
                        sig_last.get("quality_score", sig_last.get("quant_score", 0.0)) or 0.0
                    )
                    ai_conf = float(
                        sig_last.get("confidence", sig_last.get("ai_confidence", 0.0)) or 0.0
                    )

                    all_scanned_signals.append({
                        "symbol": sym,
                        "signal": "SKIP",
                        "direction": raw_dir,
                        "signal_status": "SKIP",
                        "skip_reason": skip_reason,
                        "quality_hard_gate": str(sig_last.get("quality_hard_gate") or ""),
                        "quality_grade": str(sig_last.get("quality_grade") or ""),
                        "signal_conflict": str(sig_last.get("signal_conflict") or ""),
                        "actionable": False,
                        "quant_score": quant_score,
                        "quality_score": quant_score,
                        "confidence": ai_conf,
                        "entry": entry_pr,
                        "close": close_price,
                        "stop_loss": sl_pr,
                        "target": tp_pr,
                        "risk_reward": rr,
                        "atr": atr_val,
                        "rsi": rsi_val,
                        "regime": regime.value,
                        "trend": str(sig_last.get("htf_trend", "NEUTRAL")),
                        "strategy": str(sig_last.get("signal_type", "SKIP")),
                        "candle_time": c_time,
                        "timestamp": c_time,
                        "data_status": freshness,
                        "days_to_next_event": ev_days,
                        "event_risk_active": bool(sig_last.get("event_risk_active", False)),
                        "context_score": float(sig_last.get("context_score", 0.0) or 0.0),
                        "context_warning": ctx_warn,
                    })
                if all_scanned_signals and all_scanned_signals[-1].get("symbol") == sym:
                    if change_pct_val is not None and all_scanned_signals[-1].get("change_pct") is None:
                        all_scanned_signals[-1]["change_pct"] = change_pct_val
                    if prev_close_val and prev_close_val > 0 and all_scanned_signals[-1].get("prev_close") is None:
                        all_scanned_signals[-1]["prev_close"] = round(float(prev_close_val), 2)
                else:
                    sb = stage_b_top_map.get(sym.strip().upper())
                    sb_added = False
                    if sb is not None:
                        sb_dir = str(sb["direction"]).upper()
                        sb_entry = float(sb.get("entry") or sb.get("entry_ref") or close_price)
                        sb_sl = float(sb["stop_loss"])
                        sb_tp = float(sb["target"])
                        sb_risk = abs(sb_entry - sb_sl)
                        sb_rr = (abs(sb_tp - sb_entry) / sb_risk) if sb_risk > 0 else float(sb.get("risk_reward") or 0.0)
                        sb_qs = float(sb.get("quant_score") or sb.get("quality_score") or sb.get("opportunity_score") or 0.0)
                        explicit_conf = sb.get("confidence")
                        if explicit_conf is None:
                            explicit_conf = sb.get("ai_confidence")
                        if explicit_conf is not None:
                            sb_conf = float(explicit_conf)
                        else:
                            raw_ai = sig_last.get("ai_confidence")
                            if raw_ai is not None and pd.notna(raw_ai) and float(raw_ai) > 0:
                                sb_conf = max(0.0, min(100.0, 100.0 - float(raw_ai))) if sb_dir == "SHORT" else float(raw_ai)
                            else:
                                raw_c = sig_last.get("confidence")
                                if raw_c is not None and pd.notna(raw_c) and float(raw_c) > 0:
                                    sb_conf = float(raw_c)
                                else:
                                    sb_conf = float(sb.get("opportunity_score") or 0.0)
                        sb_strat = str(sb.get("strategy_name") or sb.get("strategy") or "STAGE_B_SELECTOR").strip() or "STAGE_B_SELECTOR"
                        sb_snap = sb.get("indicators_snapshot") or {}
                        sb_atr = float(sb_snap.get("atr") or atr_val or 0.0)
                        sb_rsi = float(sb_snap.get("rsi_14") or rsi_val or 50.0)
                        sb_geom_ok = (
                            (sb_dir == "LONG" and sb_sl < sb_entry < sb_tp)
                            or (sb_dir == "SHORT" and sb_tp < sb_entry < sb_sl)
                        )
                        if sb_geom_ok and sb_rr >= 1.5:
                            if not ctx_warn:
                                try:
                                    from api.service import _get_news_spike_warning
                                    ctx_warn = _get_news_spike_warning(sym, cache_only=True)
                                except Exception:
                                    ctx_warn = None
                            sb_sig_dict = {
                                "symbol": sym,
                                "signal": sb_dir,
                                "direction": sb_dir,
                                "signal_status": "ACTIVE",
                                "actionable": True,
                                "fallback_source": "STAGE_B_SELECTOR",
                                "quant_score": sb_qs,
                                "quality_score": sb_qs,
                                "confidence": sb_conf,
                                "entry": sb_entry,
                                "close": close_price,
                                "stop_loss": sb_sl,
                                "target": sb_tp,
                                "risk_reward": sb_rr,
                                "atr": sb_atr,
                                "rsi": sb_rsi,
                                "regime": regime.value,
                                "trend": str(sig_last.get("htf_trend", "NEUTRAL")),
                                "strategy": sb_strat,
                                "candle_time": c_time,
                                "timestamp": c_time,
                                "data_status": freshness,
                                "days_to_next_event": ev_days,
                                "event_risk_active": bool(sig_last.get("event_risk_active", False)),
                                "context_score": float(sig_last.get("context_score", 0.0) or 0.0),
                                "context_warning": ctx_warn,
                                "news_sentiment_24hr": float(sig_last.get("news_sentiment_24hr", 0.0) or 0.0),
                                "news_sentiment_7d": float(sig_last.get("news_sentiment_7d", 0.0) or 0.0),
                                "p_calibrated": sig_last.get("p_calibrated"),
                                "p_source": sig_last.get("p_source"),
                                "calibration_active": sig_last.get("calibration_active"),
                            }
                            candidate_signals.append(sb_sig_dict)
                            all_scanned_signals.append(sb_sig_dict)
                            summary["signals_generated"] += 1
                            sb_added = True
                    if not sb_added:
                        raw_qs = sig_last.get("quality_score")
                        if raw_qs is None or pd.isna(raw_qs):
                            raw_qs = sig_last.get("quant_score", 0.0)
                        raw_conf = sig_last.get("confidence", sig_last.get("ai_confidence", 0.0))
                        try:
                            hold_qs = round(float(raw_qs or 0.0), 1)
                        except (TypeError, ValueError):
                            hold_qs = 0.0
                        try:
                            hold_conf = round(float(raw_conf or 0.0), 1)
                        except (TypeError, ValueError):
                            hold_conf = 0.0
                        all_scanned_signals.append({
                            "symbol": sym,
                            "signal": "HOLD",
                            "direction": "HOLD",
                            "signal_status": "NO_SIGNAL",
                            "actionable": False,
                            "quant_score": hold_qs,
                            "quality_score": hold_qs,
                            "confidence": hold_conf,
                            "ai_confidence": hold_conf,
                            "entry": close_price,
                            "close": close_price,
                            "stop_loss": None,
                            "target": None,
                            "risk_reward": 1.0,
                            "atr": round(atr_val, 2),
                            "rsi": round(rsi_val, 1),
                            "regime": regime.value,
                            "trend": str(sig_last.get("htf_trend", "NEUTRAL")),
                            "strategy": "HOLD",
                            "candle_time": c_time,
                            "timestamp": c_time,
                            "source_candle_time": c_time,
                            "data_status": freshness,
                            "days_to_next_event": ev_days,
                            "event_risk_active": bool(sig_last.get("event_risk_active", False)),
                            "context_score": float(sig_last.get("context_score", 0.0) or 0.0),
                            "context_warning": ctx_warn,
                        })
                if all_scanned_signals and all_scanned_signals[-1].get("symbol") == sym:
                    if change_pct_val is not None and all_scanned_signals[-1].get("change_pct") is None:
                        all_scanned_signals[-1]["change_pct"] = change_pct_val
                    if prev_close_val and prev_close_val > 0 and all_scanned_signals[-1].get("prev_close") is None:
                        all_scanned_signals[-1]["prev_close"] = round(float(prev_close_val), 2)

        # 6. Refresh quotes/ATR for held open positions outside today's shortlist, then manage open trades
        for h_sym in open_hold_symbols:
            if h_sym in market_prices:
                continue
            try:
                h_df = await asyncio.to_thread(_fetch_nse_df_any, h_sym, "5d", "5m")
                if h_df is not None and not h_df.empty:
                    h_ind = calculate_indicators(h_df)
                    h_last = h_ind.iloc[-1]
                    h_atr = float(h_last.get("ATR", 0.0)) if pd.notna(h_last.get("ATR")) else 0.0
                    h_rsi = float(h_last.get("RSI", 50.0)) if pd.notna(h_last.get("RSI")) else 50.0
                    market_prices[h_sym] = {
                        "close": float(h_last.get("close", 0.0)),
                        "high": float(h_last.get("high", 0.0)),
                        "low": float(h_last.get("low", 0.0)),
                        "atr": h_atr,
                        "rsi": h_rsi,
                    }
                    atr_lookup[h_sym] = h_atr
            except Exception:
                continue

        if market_prices:
            closed_trades = daemon.manage_open_trades(engine_inst, market_prices, atr_lookup)
            summary["trades_closed"] = len(closed_trades)

        # 6b. Scheduled Paper Forex 4h Swing Scan (runs at most once per 2 hours when Section 6A active)
        if crypto_enabled and universe_arg.strip().lower() in ("tier1", "crypto", "all", "forex"):
            try:
                from db.runtime_state import get_runtime_state
                prev_fx = await asyncio.to_thread(get_runtime_state, "latest_forex_scan:v1")
                fx_age_sec = 999999.0
                if isinstance(prev_fx, dict) and prev_fx.get("timestamp"):
                    try:
                        prev_fx_dt = datetime.fromisoformat(str(prev_fx["timestamp"]).replace("Z", "+00:00"))
                        fx_age_sec = max(0.0, (datetime.now(timezone.utc) - prev_fx_dt.astimezone(timezone.utc)).total_seconds())
                    except Exception:
                        fx_age_sec = 999999.0
                if fx_age_sec >= 7200.0 or universe_arg.strip().lower() == "forex":
                    from agents.market_intelligence.forex_scanner import scan_all_forex
                    fx_setups = await asyncio.to_thread(scan_all_forex, True)
                    fx_dicts = [s.to_dict() for s in (fx_setups or [])]
                    await asyncio.to_thread(
                        set_runtime_state,
                        "latest_forex_scan:v1",
                        {
                            "timestamp": now_iso,
                            "count": len(fx_dicts),
                            "qualified_count": sum(1 for row in fx_dicts if row.get("status") == "QUALIFIED"),
                            "setups": fx_dicts,
                        },
                    )
                    summary["forex_scanned"] = len(fx_dicts)
                    auto_fx = bool(getattr(settings, "FOREX_AUTO_EXECUTE", True))
                    for fx_row in fx_dicts:
                        fx_sym = str(fx_row.get("symbol") or "").upper()
                        fx_dir = str(fx_row.get("direction") or "").upper()
                        fx_entry = float(fx_row.get("entry") or fx_row.get("current_price") or 0.0)
                        fx_sl = float(fx_row.get("sl") or 0.0)
                        fx_tp = float(fx_row.get("tp1") or 0.0)
                        fx_rr = float(fx_row.get("rr_ratio") or 0.0)
                        fx_score = float(fx_row.get("strength_score") or 0.0)
                        fx_conf = float(fx_row.get("win_probability") or 0.0)
                        fx_ind = fx_row.get("indicators") or {}
                        fx_atr = float(fx_ind.get("atr") or 0.0)
                        fx_rsi = float(fx_ind.get("rsi") or 50.0)
                        if fx_sym and fx_entry > 0:
                            market_prices[fx_sym] = {
                                "close": fx_entry,
                                "high": fx_entry,
                                "low": fx_entry,
                                "atr": fx_atr,
                                "rsi": fx_rsi,
                                "timestamp": now_iso,
                            }
                            atr_lookup[fx_sym] = fx_atr
                        if auto_fx and fx_row.get("status") == "QUALIFIED" and fx_dir in ("LONG", "SHORT") and fx_entry > 0:
                            fx_sig_payload = {
                                "symbol": fx_sym,
                                "signal": fx_dir,
                                "direction": fx_dir,
                                "actionable": True,
                                "quant_score": fx_score,
                                "quality_score": fx_score,
                                "confidence": fx_conf,
                                "entry": fx_entry,
                                "close": fx_entry,
                                "stop_loss": fx_sl,
                                "target": fx_tp,
                                "risk_reward": fx_rr,
                                "atr": fx_atr,
                                "rsi": fx_rsi,
                                "regime": str(fx_row.get("daily_trend") or "TREND"),
                                "strategy": "FOREX_SWING_4H",
                                "candle_time": str(fx_row.get("timestamp_utc") or now_iso),
                                "timestamp": now_iso,
                                "data_status": "LIVE",
                            }
                            candidate_signals.append(fx_sig_payload)
                            all_scanned_signals.append(fx_sig_payload)
            except Exception as fx_exc:
                logger.warning("[AutonomousWorker] Scheduled Paper Forex scan failed (non-fatal): %s", fx_exc)

        # 7. Evaluate Signals with Deterministic Idempotency & Risk Gates
        if candidate_signals and not dry_run:
            posture = "OPEN"
            vetoes = []
            try:
                from agents.macro.risk_gauge import RiskGauge
                gauge = RiskGauge()
                ind = gauge.fetch_risk_indicators()
                posture = getattr(ind, "posture", "OPEN")
                vetoes = getattr(ind, "vetoes", [])
            except Exception as g_exc:
                logger.debug("Could not fetch risk posture: %s", g_exc)

            open_count = len(engine_inst.open_trades)
            bucket_summary = (
                engine_inst.get_slot_buckets_summary()
                if hasattr(engine_inst, "get_slot_buckets_summary")
                else None
            )
            if isinstance(bucket_summary, dict):
                rem_equity = int(bucket_summary["equity"]["remaining"])
                rem_global = int(bucket_summary["global"]["remaining"])
                rem_forex = int(bucket_summary["forex"]["remaining"])
                remaining_slots = rem_equity + rem_global
                logger.info(
                    "[Risk] Open positions: %d (Equity free: %d/%d, Global Crypto/Forex free: %d/%d, Posture: %s)",
                    open_count,
                    rem_equity,
                    bucket_summary["equity"]["max"],
                    rem_global,
                    bucket_summary["global"]["max"],
                    posture,
                )
            else:
                remaining_slots = max(0, daemon.max_positions - open_count)
                rem_equity = remaining_slots
                rem_global = remaining_slots
                rem_forex = remaining_slots
                logger.info("[Risk] Open positions: %d/%d (Slots remaining: %d, Posture: %s)", open_count, daemon.max_positions, remaining_slots, posture)

            if not daemon.enabled:
                logger.info("⏸️ [Autonomous] Daemon disabled — recording SKIPPED ledger entries for %d candidates.", len(candidate_signals))
                for cand in candidate_signals:
                    _bump_skip(skip_reasons, "AUTONOMOUS_DAEMON_DISABLED")
                    _record_skipped_candidate(
                        cand,
                        sig_prefix="disabled",
                        run_id=run_id,
                        today_str=today_str,
                        reason="AUTONOMOUS_DAEMON_DISABLED",
                        posture=posture,
                        daemon=daemon,
                        engine_inst=engine_inst,
                        summary=summary,
                    )
            elif posture == "STAND_DOWN":
                logger.warning("🛑 [Risk] Posture is STAND_DOWN (%s). Blocking all new entries.", vetoes)
                stand_reason = f"POSTURE_STAND_DOWN_VETOES({','.join(vetoes) or 'RISK_OFF'})"
                for cand in candidate_signals:
                    _bump_skip(skip_reasons, stand_reason)
                    _record_skipped_candidate(
                        cand,
                        sig_prefix="veto",
                        run_id=run_id,
                        today_str=today_str,
                        reason=stand_reason,
                        posture=posture,
                        daemon=daemon,
                        engine_inst=engine_inst,
                        summary=summary,
                    )
            elif remaining_slots <= 0:
                logger.info("[Risk] Max positions reached (%d/%d). Recording SKIPPED decisions.", open_count, daemon.max_positions)
                cap_reason = f"MAX_POSITIONS_REACHED ({open_count}/{daemon.max_positions})"
                for cand in candidate_signals:
                    _bump_skip(skip_reasons, cap_reason)
                    _record_skipped_candidate(
                        cand,
                        sig_prefix="maxpos",
                        run_id=run_id,
                        today_str=today_str,
                        reason=cap_reason,
                        posture=posture,
                        daemon=daemon,
                        engine_inst=engine_inst,
                        summary=summary,
                    )
            else:
                # Filter candidates by quality, AI confidence, R:R, and geometry
                qualified: list[dict[str, Any]] = []
                for cand in candidate_signals:
                    sym = cand["symbol"]
                    c_time = cand["candle_time"]
                    strat = cand["strategy"]
                    direction = cand["direction"]

                    # Generate deterministic signal ID
                    sig_id = generate_signal_id(sym, strat, direction, c_time, today_str)
                    cand["signal_id"] = sig_id

                    # Check Idempotency: Already executed in this session?
                    if is_signal_already_executed(sig_id):
                        logger.info("🔁 [Idempotency] SKIP_DUPLICATE_SIGNAL: %s already executed.", sig_id)
                        _bump_skip(skip_reasons, "DUPLICATE_SIGNAL")
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="dup",
                            run_id=run_id,
                            today_str=today_str,
                            reason=f"Identical signal event {sig_id} was already executed in this session",
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                            action="SKIP_DUPLICATE_SIGNAL",
                        )
                        continue

                    eff_min_qs, eff_min_conf = daemon._get_regime_thresholds(cand["regime"])

                    # Consult closed-loop learning policy adjustments (graceful fallback if unavailable)
                    policy_adj: dict[str, Any] = {}
                    try:
                        from agents.analytics.feedback_loop import get_learning_policy_adjustments

                        try:
                            policy_adj = get_learning_policy_adjustments(strat, cand["regime"], direction=direction) or {}
                        except TypeError:
                            policy_adj = get_learning_policy_adjustments(strat, cand["regime"]) or {}
                    except (ImportError, Exception):
                        policy_adj = {}

                    if isinstance(policy_adj, dict) and policy_adj.get("suppress"):
                        learn_reason = f"LEARNING_SUPPRESSED ({policy_adj.get('reason') or 'NEGATIVE_EV'})"
                        _bump_skip(skip_reasons, learn_reason)
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="learn",
                            run_id=run_id,
                            today_str=today_str,
                            reason=learn_reason,
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                        )
                        continue

                    try:
                        raw_pen = (policy_adj or {}).get("penalty")
                        if raw_pen is None:
                            raw_pen = (policy_adj or {}).get("quality_threshold_delta")
                        pol_penalty = float(raw_pen or 0.0)
                    except (TypeError, ValueError):
                        pol_penalty = 0.0
                    if pol_penalty > 0.0:
                        eff_min_qs += pol_penalty
                    try:
                        conf_pen = float((policy_adj or {}).get("confidence_penalty") or 0.0)
                    except (TypeError, ValueError):
                        conf_pen = 0.0
                    if conf_pen > 0.0:
                        eff_min_conf += conf_pen

                    try:
                        pol_tp_scale = (policy_adj or {}).get("tp_scale")
                        tp_scale_f = float(pol_tp_scale) if pol_tp_scale is not None else 1.0
                    except (TypeError, ValueError):
                        tp_scale_f = 1.0
                    if 0.0 < tp_scale_f < 1.0:
                        risk_d = abs(cand["entry"] - cand["stop_loss"])
                        scaled_tp = cand["entry"] + (cand["target"] - cand["entry"]) * tp_scale_f
                        if risk_d > 0 and cand["risk_reward"] >= 1.5 and (abs(scaled_tp - cand["entry"]) / risk_d) < 1.5:
                            scaled_tp = (cand["entry"] + 1.5 * risk_d) if direction == "LONG" else (cand["entry"] - 1.5 * risk_d)
                        if (direction == "LONG" and scaled_tp > cand["entry"]) or (direction == "SHORT" and scaled_tp < cand["entry"]):
                            cand["target"] = scaled_tp
                            if risk_d > 0:
                                cand["risk_reward"] = abs(cand["target"] - cand["entry"]) / risk_d

                    if cand["quant_score"] < eff_min_qs:
                        qs_reason = f"BELOW_MIN_QS ({cand['quant_score']:.1f} < {eff_min_qs:.1f})"
                        _bump_skip(skip_reasons, qs_reason)
                        logger.info(
                            "[Risk] SKIPPED %s %s: %s (conf=%.1f%%, R:R=%.2f, regime=%s)",
                            direction,
                            sym,
                            qs_reason,
                            cand["confidence"],
                            cand["risk_reward"],
                            cand["regime"],
                        )
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="lowqs",
                            run_id=run_id,
                            today_str=today_str,
                            reason=qs_reason,
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                        )
                        continue

                    if cand["confidence"] < eff_min_conf:
                        conf_reason = f"BELOW_MIN_CONF ({cand['confidence']:.1f} < {eff_min_conf:.1f})"
                        _bump_skip(skip_reasons, conf_reason)
                        logger.info(
                            "[Risk] SKIPPED %s %s: %s (QS=%.1f, R:R=%.2f, regime=%s)",
                            direction,
                            sym,
                            conf_reason,
                            cand["quant_score"],
                            cand["risk_reward"],
                            cand["regime"],
                        )
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="lowconf",
                            run_id=run_id,
                            today_str=today_str,
                            reason=conf_reason,
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                        )
                        continue

                    # Minimum R:R check (>= 1.5)
                    if cand["risk_reward"] < 1.5:
                        rr_reason = f"RR_{cand['risk_reward']:.2f}_BELOW_MIN_1.5"
                        _bump_skip(skip_reasons, rr_reason)
                        logger.info(
                            "[Risk] SKIPPED %s %s: %s (QS=%.1f, conf=%.1f%%, regime=%s)",
                            direction,
                            sym,
                            rr_reason,
                            cand["quant_score"],
                            cand["confidence"],
                            cand["regime"],
                        )
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="lowrr",
                            run_id=run_id,
                            today_str=today_str,
                            reason=rr_reason,
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                        )
                        continue

                    # Geometry check
                    if (direction == "LONG" and not (cand["stop_loss"] < cand["entry"] < cand["target"])) or \
                       (direction == "SHORT" and not (cand["target"] < cand["entry"] < cand["stop_loss"])):
                        geom_reason = f"INVALID_GEOMETRY (SL {cand['stop_loss']} Entry {cand['entry']} TP {cand['target']})"
                        _bump_skip(skip_reasons, geom_reason)
                        logger.warning(
                            "[Risk] SKIPPED %s %s: %s (QS=%.1f, conf=%.1f%%)",
                            direction,
                            sym,
                            geom_reason,
                            cand["quant_score"],
                            cand["confidence"],
                        )
                        _record_skipped_candidate(
                            cand,
                            sig_prefix="badgeom",
                            run_id=run_id,
                            today_str=today_str,
                            reason=geom_reason,
                            posture=posture,
                            daemon=daemon,
                            engine_inst=engine_inst,
                            summary=summary,
                        )
                        continue

                    qualified.append(cand)

                # Rank qualified candidates: QS score desc, then confidence desc per slot bucket
                from agents.execution.currency import resolve_instrument_identity

                qualified.sort(key=lambda c: (c["quant_score"], c["confidence"]), reverse=True)
                selected = []
                overflow = []
                eq_used = 0
                global_used = 0
                forex_used = 0
                for cand in qualified:
                    ac, _, _ = resolve_instrument_identity(cand["symbol"])
                    if ac == "EQUITY":
                        if eq_used < rem_equity:
                            selected.append(cand)
                            eq_used += 1
                        else:
                            overflow.append(cand)
                    elif ac == "FOREX":
                        if global_used < rem_global and forex_used < rem_forex:
                            selected.append(cand)
                            global_used += 1
                            forex_used += 1
                        else:
                            overflow.append(cand)
                    else:
                        if global_used < rem_global:
                            selected.append(cand)
                            global_used += 1
                        else:
                            overflow.append(cand)

                for cand in overflow:
                    slot_reason = (
                        f"MAX_POSITIONS_SLOT_RANKED (open {open_count}/{daemon.max_positions}, selected top {remaining_slots})"
                    )
                    _bump_skip(skip_reasons, slot_reason)
                    logger.info("[Risk] SKIPPED %s %s: %s", cand["direction"], cand["symbol"], slot_reason)
                    _record_skipped_candidate(
                        cand,
                        sig_prefix="slotrank",
                        run_id=run_id,
                        today_str=today_str,
                        reason=slot_reason,
                        posture=posture,
                        daemon=daemon,
                        engine_inst=engine_inst,
                        summary=summary,
                    )

                for cand in selected:
                    if cand.get("p_calibrated") is None and cand["symbol"] in symbol_dfs:
                        try:
                            from agents.ai_engine.ensemble import predict_advanced
                            _adv = predict_advanced(symbol_dfs[cand["symbol"]], symbol=cand["symbol"], offline=True)
                            if isinstance(_adv, dict):
                                if _adv.get("calibrated_trade_win_probability") is not None:
                                    cand["calibrated_trade_win_probability"] = _adv.get("calibrated_trade_win_probability")
                                if "calibration_active" in _adv:
                                    cand["calibration_active"] = _adv.get("calibration_active")
                                if _adv.get("p_source"):
                                    cand["p_source"] = _adv.get("p_source")
                        except Exception:
                            pass
                    try:
                        from agents.ai_engine.calibrator import probability_from_signal
                        _p_cal, _p_src = probability_from_signal(cand)
                    except Exception:
                        _p_cal, _p_src = None, "calibrator_unavailable"
                    try:
                        from agents.execution.entry_gate import evaluate_entry_gate
                        from agents.execution.signal_lifecycle import compute_cost_assessment

                        _sym_u = str(cand.get("symbol") or "").upper()
                        _mkt_g = "CRYPTO" if ("USDT" in _sym_u or "/" in _sym_u) else "NSE_EQUITY"
                        _tf_g = str(cand.get("timeframe") or "1h").strip().lower()
                        _cost_g = None
                        try:
                            _cost_g = compute_cost_assessment(
                                symbol=_sym_u,
                                market=_mkt_g,
                                direction=str(cand.get("direction") or "LONG"),
                                entry=float(cand["entry"]),
                                sl=float(cand["stop_loss"]),
                                tp1=float(cand["target"]),
                            )
                        except Exception:
                            _cost_g = None
                        _gate_res = evaluate_entry_gate(
                            symbol=_sym_u,
                            market=_mkt_g,
                            direction=str(cand.get("direction") or "LONG"),
                            timeframe=_tf_g,
                            entry=float(cand["entry"]),
                            sl=float(cand["stop_loss"]),
                            tp1=float(cand["target"]),
                            strategy=str(cand.get("strategy") or ""),
                            regime=str(cand.get("regime") or "UNKNOWN"),
                            cost_assessment=_cost_g,
                            rr_at_fill=float(cand.get("risk_reward")) if cand.get("risk_reward") is not None else None,
                            open_positions_count=len(getattr(engine_inst, "open_trades", []) or []),
                            max_open_positions=int(getattr(engine_inst, "max_positions", 5) or 5),
                            consecutive_losses=int(getattr(engine_inst, "_consecutive_losses", 0) or 0),
                            max_consecutive_losses=int(getattr(engine_inst, "max_consecutive_losses", 3) or 3),
                        )
                        if not _gate_res["allowed"]:
                            _bump_skip(skip_reasons, _gate_res["code"])
                            _all_g_reasons = " | ".join(dict.fromkeys(str(r) for r in (_gate_res.get("reasons") or []) if r)) or _gate_res["reason"]
                            logger.info("[EntryGate] BLOCKED %s %s: %s", cand["direction"], cand["symbol"], _all_g_reasons)
                            _record_skipped_candidate(
                                cand,
                                sig_prefix="entrygate",
                                run_id=run_id,
                                today_str=today_str,
                                reason=_all_g_reasons,
                                posture=posture,
                                daemon=daemon,
                                engine_inst=engine_inst,
                                summary=summary,
                            )
                            continue
                        trade = engine_inst.execute(
                            symbol=cand["symbol"],
                            direction=cand["direction"],
                            entry=cand["entry"],
                            sl=cand["stop_loss"],
                            tp=cand["target"],
                            atr=cand["atr"],
                            signal_type=cand["strategy"],
                            regime=cand["regime"],
                            rsi_at_entry=cand["rsi"],
                            confidence=cand["confidence"],
                            p_calibrated=_p_cal,
                            p_source=_p_src,
                            min_rr=1.5,
                        )
                        if trade:
                            summary["trades_executed"] += 1
                            # Record autonomous decision in PostgreSQL & runtime_state
                            record_autonomous_decision_to_db(
                                signal_id=cand["signal_id"],
                                run_id=run_id,
                                symbol=cand["symbol"],
                                action="AUTO_ENTER",
                                direction=cand["direction"],
                                entry_price=cand["entry"],
                                stop_loss=cand["stop_loss"],
                                target_price=cand["target"],
                                quality_score=cand["quant_score"],
                                confluence_score=cand["confidence"],
                                risk_reward=cand["risk_reward"],
                                market_regime=cand["regime"],
                                source_freshness=cand["data_status"],
                                paper_trade_id=trade.id,
                                reason=f"Top Setup (QS: {cand['quant_score']:.1f}, AI: {cand['confidence']:.1f}%, R:R {cand['risk_reward']:.2f}) passed all risk gates",
                                meta={
                                    "symbol": cand["symbol"],
                                    "decision": "AUTO_ENTER",
                                    "posture": posture,
                                    "computed_qty": trade.quantity,
                                    "capital_available": engine_inst.capital,
                                },
                            )
                            summary["decisions_recorded"] += 1
                            logger.info(
                                "🚀 [Autonomous] AUTO_ENTER: %s %s #%d @ %.2f (QS: %.1f, AI: %.1f%%, R:R: %.2f)",
                                cand["direction"], cand["symbol"], trade.id, cand["entry"],
                                cand["quant_score"], cand["confidence"], cand["risk_reward"],
                            )
                        else:
                            rejection_reason = engine_inst.last_rejection_reason or "RISK_RULES_BLOCKED_ENTRY"
                            _bump_skip(skip_reasons, rejection_reason)
                            computed_qty = getattr(engine_inst, "_last_attempted_qty", 0)
                            _record_skipped_candidate(
                                cand,
                                sig_prefix="rej",
                                run_id=run_id,
                                today_str=today_str,
                                reason=rejection_reason,
                                posture=posture,
                                daemon=daemon,
                                engine_inst=engine_inst,
                                summary=summary,
                                computed_qty=computed_qty,
                            )
                            logger.warning(
                                "⚠️ [Autonomous] SKIPPED: %s %s @ %.2f — reason: %s (posture: %s, qty: %s, cap: %.2f)",
                                cand["direction"], cand["symbol"], cand["entry"], rejection_reason, posture, computed_qty, engine_inst.capital,
                            )
                    except Exception as exec_err:
                        logger.error("[Autonomous] Execution failed for %s: %s", cand["symbol"], exec_err)

        # 8. Check Daily EOD Review (15:45-16:30 IST weekdays)
        daemon.check_daily_eod_review()

        # 9. If no trades executed and no signals matched, record NO_TRADE summary
        if summary["trades_executed"] == 0 and summary["decisions_recorded"] == 0:
            skip_part = ""
            if skip_reasons:
                top_skips = ", ".join(
                    f"{k}:{v}" for k, v in sorted(skip_reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
                )
                skip_part = f" | skips: {top_skips}"
            no_trade_msg = (
                f"Scan complete ({summary['symbols_scanned']} symbols scanned, "
                f"{summary['signals_generated']} raw signals, 0 qualified entries{skip_part})"
            )
            record_autonomous_decision_to_db(
                signal_id=f"nt-{today_str}-{int(time.time())}",
                run_id=run_id,
                symbol="CYCLE",
                action="NO_TRADE",
                direction="NEUTRAL",
                reason=no_trade_msg,
                meta={"skip_reasons": dict(skip_reasons)} if skip_reasons else None,
            )
            try:
                daemon.record_decision(
                    action="NO_TRADE",
                    symbol="CYCLE",
                    direction="NEUTRAL",
                    price=0.0,
                    reason=no_trade_msg,
                    skip_reasons=dict(skip_reasons) if skip_reasons else None,
                )
            except TypeError:
                daemon.record_decision(
                    action="NO_TRADE",
                    symbol="CYCLE",
                    direction="NEUTRAL",
                    price=0.0,
                    reason=no_trade_msg,
                )
            summary["decisions_recorded"] += 1
        elif skip_reasons and not dry_run:
            # Ensure per-cycle skip_reasons summary is always visible in autonomous_feed:v1
            try:
                top_skips = ", ".join(
                    f"{k}:{v}" for k, v in sorted(skip_reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
                )
                record_autonomous_decision_to_db(
                    signal_id=f"skips-{today_str}-{int(time.time())}",
                    run_id=run_id,
                    symbol="CYCLE",
                    action="CYCLE_SUMMARY",
                    direction="NEUTRAL",
                    reason=f"Cycle skip summary ({summary['symbols_scanned']} scanned): {top_skips}",
                    meta={"skip_reasons": dict(skip_reasons)},
                )
            except Exception as _sr_err:
                logger.debug("Cycle skip summary persist skipped: %s", _sr_err)

        # 10. Persist Market Snapshots & IntradayScan to database
        elapsed = time.perf_counter() - t0
        summary["duration_sec"] = round(elapsed, 2)
        summary["open_positions"] = len(engine_inst.open_trades)

        version = int(time.time() * 1000)
        if market_prices:
            snapshot_payload = {
                "version": version,
                "timestamp": now_iso,
                "source": "AUTONOMOUS_WORKER_CYCLE",
                "feed_status": "LIVE",
                "last_bar_at": max_bar_dt.isoformat() if max_bar_dt else None,
                "symbols": list(market_prices.keys()),
                "prices": market_prices,
                "regimes": regimes,
            }
            await asyncio.to_thread(set_runtime_state, "latest_market_snapshot", snapshot_payload)

            try:
                from api.service import _get_sector_for_symbol
            except Exception:
                _get_sector_for_symbol = lambda _s: "Others"

            movers_pool = []
            for m_sym, m_info in market_prices.items():
                if "/" in m_sym or m_sym.startswith(("NIFTY", "BANKNIFTY", "SENSEX")):
                    continue
                m_pct = m_info.get("change_pct")
                m_close = m_info.get("close")
                if m_pct is None or not m_close or abs(float(m_pct)) > 20.0:
                    continue
                m_vol = float(m_info.get("volume") or 0.0)
                movers_pool.append({
                    "symbol": m_sym,
                    "company": m_sym,
                    "sector": _get_sector_for_symbol(m_sym),
                    "ltp": round(float(m_close), 2),
                    "pct_change": round(float(m_pct), 2),
                    "volume_cr": max(round(m_vol * float(m_close) / 1e7, 1) if m_vol > 0 else 0.1, 0.1),
                    "x_factor": 1.0,
                    "oi_change": None,
                })
            if movers_pool:
                avg_abs = sum(abs(r["pct_change"]) for r in movers_pool) / len(movers_pool) or 1.0
                for r in movers_pool:
                    r["x_factor"] = round(abs(r["pct_change"]) / avg_abs, 2)
                gainers = sorted((r for r in movers_pool if r["pct_change"] > 0), key=lambda x: x["pct_change"], reverse=True)[:20]
                losers = sorted((r for r in movers_pool if r["pct_change"] < 0), key=lambda x: x["pct_change"])[:20]
                if gainers or losers:
                    await asyncio.to_thread(
                        set_runtime_state,
                        "movers_snapshot:v1",
                        {
                            "gainers": gainers,
                            "losers": losers,
                            "updated_at": now_iso,
                            "source": "AUTONOMOUS_WORKER_CYCLE",
                        },
                    )
        else:
            logger.info("ℹ️ [AutonomousWorker] 0 market prices collected; preserving existing latest_market_snapshot")

        # 10b. Persist IntradayScan with Scan Freshness Contract for dashboard
        try:
            from db import intraday_store
            scan_duration_ms = int(elapsed * 1000)
            source_last_candle_utc = (
                max_bar_dt.astimezone(timezone.utc).replace(tzinfo=None)
                if max_bar_dt is not None
                else None
            )
            await asyncio.to_thread(
                intraday_store.save_scan,
                candidate_signals,
                symbols_scanned=summary["symbols_scanned"],
                trigger="autonomous_cycle",
                scan_id=f"iscan-{run_id}",
                started_at=datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                completed_at=datetime.now(timezone.utc),
                source_last_candle_at=source_last_candle_utc,
                market_session_date=now_ist.date(),
                provider="yfinance" if any("/" not in s for s in active_symbols) else "binance",
                provider_freshness="15m Delayed",
                symbols_attempted=len(active_symbols),
                symbols_successful=summary["symbols_scanned"],
                symbols_failed=len(summary["errors"]),
                scanner_version="2.0.0",
                scan_duration_ms=scan_duration_ms,
            )
            logger.info("💾 [AutonomousWorker] Persisted IntradayScan to database (%d candidate signals)", len(candidate_signals))
        except Exception as scan_err:
            logger.warning("[AutonomousWorker] Could not persist IntradayScan: %s", scan_err)

        # 10c. Persist latest_signals:v1 for API consumption in lightweight mode
        try:
            persisted_sigs = all_scanned_signals if all_scanned_signals else candidate_signals
            if persisted_sigs:
                signals_payload = {
                    "version": version,
                    "timestamp": now_iso,
                    "count": len(persisted_sigs),
                    "signals": persisted_sigs,
                }
                await asyncio.to_thread(set_runtime_state, "latest_signals:v1", signals_payload)
                await asyncio.to_thread(set_runtime_state, "latest_signals_snapshot", signals_payload)
                logger.info("💾 [AutonomousWorker] Persisted %d signals to latest_signals:v1", len(persisted_sigs))
            else:
                logger.info("ℹ️ [AutonomousWorker] 0 scanned signals (off-hours / skipped); preserving existing latest_signals:v1 snapshot")

            try:
                import api.service as _svc

                if persisted_sigs:
                    _svc._persisted_signals_snapshot = list(persisted_sigs)
                    _svc._persisted_signals_updated_at = now_iso
                _svc._last_refresh = datetime.now(timezone.utc)
                if symbol_dfs:
                    for s_k, s_df in symbol_dfs.items():
                        _svc._market_data[s_k] = s_df
                for idx_sym in ("NIFTY 50", "BANKNIFTY"):
                    if idx_sym not in _svc._market_data:
                        try:
                            idx_df = await asyncio.to_thread(fetch_ohlcv, idx_sym, "5d", "5m")
                            if idx_df is not None and not idx_df.empty:
                                idx_df = classify_trend(calculate_indicators(idx_df))
                                _svc._market_data[idx_sym] = idx_df
                                _svc._regime_cache[idx_sym] = detect_regime(idx_df).value
                        except Exception:
                            pass
                for r_sym, r_val in regimes.items():
                    _svc._regime_cache[r_sym] = r_val
                _svc._refresh_movers_cache()

                overview_payload = await asyncio.to_thread(_svc._compute_overview_intelligence, True)
                if overview_payload and isinstance(overview_payload, dict):
                    if dynamic_selection_result is not None:
                        overview_payload["dynamic_selector"] = dynamic_selection_result
                    else:
                        try:
                            from agents.selector.reselector import load_daily_selection_snapshot
                            cached_sel = load_daily_selection_snapshot()
                            if cached_sel:
                                overview_payload["dynamic_selector"] = cached_sel
                        except Exception:
                            pass
                    await asyncio.to_thread(set_runtime_state, "overview_intelligence:v1", overview_payload)
                    await asyncio.to_thread(set_runtime_state, "latest_overview_intelligence", overview_payload)
                    await asyncio.to_thread(set_runtime_state, "latest_overview_intelligence:v1", overview_payload)
                    logger.info("💾 [AutonomousWorker] Persisted overview intelligence snapshot to overview_intelligence:v1")
                    if getattr(settings, "ORDERBLOCK_ENABLED", True) and (is_nse_open or force_scan):
                        try:
                            from agents.market_intelligence.orderblock_board import build_live_orderblock_board
                            ob_board = await asyncio.wait_for(
                                build_live_orderblock_board(force_refresh=force_scan, now_ist=now_ist),
                                timeout=20.0,
                            )
                            summary["orderblock"] = {
                                "total_scanned": ob_board.get("total_scanned", 0),
                                "bullish": ob_board.get("bullish_count", 0),
                                "bearish": ob_board.get("bearish_count", 0),
                                "choppy": ob_board.get("choppy_count", 0),
                            }
                        except Exception as ob_err:
                            logger.debug("[AutonomousWorker] OrderBlock board refresh skipped (non-fatal): %s", ob_err)
            except Exception as ov_err:
                logger.warning("[AutonomousWorker] Could not persist overview snapshot: %s", ov_err)
        except Exception as sig_err:
            logger.warning("[AutonomousWorker] Could not persist latest_signals:v1: %s", sig_err)

        # Persist latest worker cycle status for watchdog
        status_payload = {
            "run_id": run_id,
            "timestamp": now_iso,
            "status": "COMPLETED",
            "symbols_scanned": summary["symbols_scanned"],
            "signals_generated": summary["signals_generated"],
            "trades_executed": summary["trades_executed"],
            "trades_closed": summary["trades_closed"],
            "open_positions": summary["open_positions"],
            "duration_sec": summary["duration_sec"],
            "skip_reasons": dict(skip_reasons),
            "errors_count": len(summary["errors"]),
        }
        await asyncio.to_thread(set_runtime_state, "autonomous_worker:latest_status", status_payload)

        logger.info(
            "✅ [AutonomousWorker] Cycle '%s' completed in %.2fs. Scanned: %d, Signals: %d, Executed: %d, Open: %d",
            run_id, elapsed, summary["symbols_scanned"], summary["signals_generated"],
            summary["trades_executed"], summary["open_positions"],
        )

        return summary

    finally:
        # 11. Release Distributed Lock
        lock_mgr.release(
            job_name="autonomous_paper_worker",
            run_id=run_id,
            status="COMPLETED",
            meta={"duration_sec": round(time.perf_counter() - t0, 2)},
        )
        gc.collect()


def main():
    args = parse_args()
    result = asyncio.run(
        run_single_autonomous_cycle(
            universe_arg=args.universe,
            run_id=args.run_id,
            force_scan=args.force_scan,
            dry_run=args.dry_run,
            max_symbols=args.max_symbols,
            settlement_sweep=args.settlement_sweep,
            premarket_prep=args.premarket_prep,
        )
    )
    print("\n--- AUTONOMOUS CYCLE SUMMARY ---")
    print(json.dumps(result, indent=2))
    sys.exit(0 if result.get("ok", True) else 1)


if __name__ == "__main__":
    main()
