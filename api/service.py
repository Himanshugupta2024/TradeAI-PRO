"""Shared state, background tasks, and domain helpers for the trading API."""

import asyncio
import json
import logging
import math
import os
import sys
import threading
import time
import weakref

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT_DIR)

from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")

import numpy as np
import pandas as pd
from fastapi import WebSocket

from agents.ai_engine.ensemble import get_dynamic_weight_state
from agents.ai_engine.fallback_predictor import predict_batch
from agents.backtester.engine import Backtester
from agents.execution.paper_trading import PaperTradingEngine
from agents.feature_engine.indicators import calculate_indicators
from agents.feature_engine.mtf_scorer import calculate_mtf_score
from agents.feature_engine.regime_detector import MarketRegime, detect_regime
from agents.feature_engine.trend import classify_trend, propagate_trend_to_ltf
from agents.market_intelligence.breakout_scanner import (
    scan_all_symbols as breakout_scan_all,
)
from agents.market_intelligence.index_mover import (
    calculate_index_movers,
)
from agents.market_intelligence.market_data import fetch_fii_dii_flow
from agents.market_intelligence.swing_scanner import (
    scan_all_symbols as swing_scan_all,
)
from agents.signal_engine.signal_generator import generate_signals
from config import settings

try:
    from agents.alerts.telegram_bot import send_signal_alert as _tg_signal_alert
except ImportError:
    _tg_signal_alert = None  # type: ignore

# Signal win rate tracker + new Telegram alerts (non-blocking, safe)
try:
    from agents.analytics.signal_tracker import log_signal, score_outcomes
    from agents.notifications.telegram_alerts import send_signal_alert as _tg_new_alert
    from agents.notifications.telegram_alerts import send_whale_alert

    _TRACKER_ENABLED = True
except ImportError:
    log_signal = score_outcomes = _tg_new_alert = send_whale_alert = None  # type: ignore
    _TRACKER_ENABLED = False

# Swing scan persistence (SQLite via SQLAlchemy). Import defensively so a DB
# failure never prevents the service from booting — all call sites wrap these
# in try/except and degrade gracefully when the store is unavailable.
try:
    from db import swing_store as _swing_store

    _SWING_STORE_ENABLED = True
except Exception as _swing_store_exc:  # pragma: no cover — import-time safety net
    _swing_store = None  # type: ignore[assignment]
    _SWING_STORE_ENABLED = False
    logging.getLogger(__name__).warning(
        "db.swing_store unavailable — swing persistence disabled: %s",
        _swing_store_exc,
    )

from agents.analytics.trade_journal import get_journal
from api.data_honesty import price_decimals, classify_quote_state
from agents.data_ingestion.context_fetcher import build_context_fetcher
from agents.data_ingestion.validator import validate as validate_ohlcv
from agents.market_intelligence.nse_fetcher import (
    NSE_SYMBOLS,
    fetch_arbitrary_symbol,
    fetch_nse_gainers_losers,
    fetch_ohlcv,
    fetch_sector_performance,
    search_symbols,
    validate_nse_symbol,
)
from agents.stock_screener import (
    opportunity_stocks,
    start_morning_scan_task,
    start_screener_task,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_SERVER_START_TIME = time.time()

# ── Real data stores ──────────────────────────────────────
_market_data: dict[str, pd.DataFrame] = {}
_signal_cache: dict[str, pd.DataFrame] = {}
_regime_cache: dict[str, str] = {}
_last_refresh: datetime = datetime.min

# Daily data cache for swing scanner & breakout scanner
_daily_data_cache: dict[str, pd.DataFrame] = {}

# Pre-computed swing scanner results (updated during background refresh)
_swing_cache: dict = {
    "setups": [],
    "total_found": 0,
    "symbols_scanned": 0,
    "real_data": False,
    "updated_at": None,
    "market_context": None,
}

# Prevents concurrent refresh cycles from producing inconsistent partial snapshots
_refresh_lock: asyncio.Lock | None = None

# Guard: track the last calendar date on which swing scan results were persisted
# to DB. Periodic refreshes (every 60s) must not create a new SwingScan row on
# every cycle — one save per day is enough. Manual / nightly triggers always
# bypass this guard via trigger="manual" or trigger="nightly_*".
_last_swing_persist_date: date | None = None


def _get_refresh_lock() -> asyncio.Lock:
    global _refresh_lock
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    return _refresh_lock


def _get_providers_telemetry() -> dict:
    """Return health and latency telemetry from MarketDataRouter and providers."""
    try:
        from data.router import get_default_router
        status = get_default_router().get_health_status()
        try:
            from data.providers.gdelt import get_gdelt_provider
            gdelt = get_gdelt_provider()
            status["gdelt"] = {
                "active": True,
                "cached_symbols": len(gdelt._cache),
            }
        except Exception:
            pass
        return status
    except Exception as exc:
        logger.debug("Failed to get providers telemetry: %s", exc)
        return {}


# Paper trading engine (loads real trade data from paper_trades.json)
_engine: PaperTradingEngine | None = None

# WebSocket clients for real-time updates
_ws_clients: list[WebSocket] = []

# ── Symbols to track ─────────────────────────────────────
# Priority symbols loaded first (indices + top stocks), rest loaded progressively
_ALL_NSE_SYMBOLS = list(NSE_SYMBOLS.keys())
NSE_SYMBOL_LIMIT = max(1, int(os.getenv("NSE_SYMBOL_LIMIT", "16")))
_TRACKED_NSE_SYMBOLS = _ALL_NSE_SYMBOLS[:NSE_SYMBOL_LIMIT]
_PRIORITY_COUNT = min(8, len(_TRACKED_NSE_SYMBOLS))
_PRIORITY_SYMBOLS = _TRACKED_NSE_SYMBOLS[:_PRIORITY_COUNT]  # Fast initial load
_REMAINING_SYMBOLS = _TRACKED_NSE_SYMBOLS[
    _PRIORITY_COUNT:
]  # Loaded in background after priority
TOP_NSE_SYMBOLS = _TRACKED_NSE_SYMBOLS


def get_dynamic_priority_symbols(
    base_symbols: list[str] | None = None,
    *,
    max_extra: int = 20,
) -> list[str]:
    """
    Merge dynamic NIFTY 500 shortlist symbols (Intraday, Swing, Stage B) ahead of
    tracked baseline NSE symbols so non-Tier-1 movers flow into scans & refresh.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    try:
        from db.runtime_state import get_runtime_state

        snap = get_runtime_state("daily_selection:v1")
        if isinstance(snap, dict):
            extra_count = 0
            for key in ("intraday_rankings", "swing_rankings", "top_selections", "stage_b_preview"):
                for item in snap.get(key) or []:
                    if not isinstance(item, dict) or not item.get("symbol"):
                        continue
                    clean = str(item["symbol"]).strip().upper().replace(".NS", "")
                    if not clean or "/" in clean or clean in seen:
                        continue
                    seen.add(clean)
                    ordered.append(clean)
                    extra_count += 1
                    if extra_count >= max_extra:
                        break
                if extra_count >= max_extra:
                    break
    except Exception:
        pass

    for raw in base_symbols or TOP_NSE_SYMBOLS:
        clean = str(raw or "").strip().upper()
        if clean and clean not in seen:
            seen.add(clean)
            ordered.append(clean)
    return ordered

# Track loading progress for health endpoint
_loading_status = {
    "phase": "starting",
    "loaded": 0,
    "total": len(TOP_NSE_SYMBOLS),
    "ready": False,
}


def get_loading_status() -> dict:
    """Single source of truth for loading status across /api/health and /api/nse/dashboard."""
    loaded = len(_market_data)
    total = max(len(TOP_NSE_SYMBOLS), loaded)
    return {
        **_loading_status,
        "loaded": min(loaded, total),
        "total": total,
    }

# Previous signal state per symbol — used to detect NEW signals for Telegram alerts
_prev_signal_cache: dict[str, str] = {}

# Data quality scores per symbol (updated each refresh cycle)
_data_quality_cache: dict[str, float] = {}

# Feed heartbeat status for dashboard/API consumers.
_last_feed_update: datetime = datetime.min


def _utc_iso(dt: datetime | None = None) -> str:
    """Serialize *dt* (or current UTC clock) as timezone-aware UTC ISO-8601."""
    if dt is None:
        return datetime.now(timezone.utc).isoformat()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()
# Throttle SwingSpectrum SQLite outcome evaluation (yFinance budget).
_last_swing_outcome_eval_monotonic: float = 0.0

# Precomputed snapshots for fast dashboard responses
_movers_cache: dict[str, object] = {"gainers": [], "losers": [], "updated_at": None}
_market_mood_cache: dict[str, object] = {
    "score": 50,
    "mood": "NEUTRAL",
    "updated_at": None,
}
_lazy_bootstrap_started = False
# Fast-boot snapshot for instant dashboard delivery before first refresh cycle completes
_persisted_signals_snapshot: list[dict] = []
_persisted_signals_updated_at: str | None = None

# Regime hysteresis: (confirmed_regime, tentative_regime, consecutive_count)
_regime_hysteresis: dict[str, tuple[str, str, int]] = {}

# HTF daily candle cache — refreshed at most once every 6 hours (data barely changes intraday)
_htf_daily_cache: dict = {"dfs": {}, "ts": 0.0}
_HTF_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours

# Data Brain V3 context caches — populated at end of each refresh cycle
_vix_context: dict = {"status": "pending"}
_flow_context: dict = {"status": "pending"}
_breadth_context: dict = {"status": "pending"}
_derivatives_context: dict = {"status": "unavailable", "reason": "no free OI source"}


@dataclass
class AppState:
    """Encapsulated runtime application state for TradeAI PRO services."""
    market_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    signal_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    regime_cache: dict[str, str] = field(default_factory=dict)
    last_refresh: datetime = field(default_factory=lambda: datetime.min)
    daily_data_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    swing_cache: dict = field(default_factory=dict)
    refresh_lock: asyncio.Lock | None = None
    last_swing_persist_date: date | None = None
    engine: PaperTradingEngine | None = None
    ws_clients: list[WebSocket] = field(default_factory=list)
    loading_status: dict = field(default_factory=dict)
    prev_signal_cache: dict[str, str] = field(default_factory=dict)
    data_quality_cache: dict[str, float] = field(default_factory=dict)
    last_feed_update: datetime = field(default_factory=lambda: datetime.min)
    last_swing_outcome_eval_monotonic: float = 0.0
    movers_cache: dict[str, object] = field(default_factory=dict)
    market_mood_cache: dict[str, object] = field(default_factory=dict)
    lazy_bootstrap_started: bool = False
    persisted_signals_snapshot: list[dict] = field(default_factory=list)
    persisted_signals_updated_at: str | None = None
    regime_hysteresis: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    retrain_jobs: dict = field(default_factory=dict)


_app_state: AppState | None = None


def get_app_state() -> AppState:
    """Return the global AppState singleton, lazily initialized."""
    global _app_state
    if _app_state is None:
        _app_state = AppState(
            market_data=_market_data,
            signal_cache=_signal_cache,
            regime_cache=_regime_cache,
            last_refresh=_last_refresh,
            daily_data_cache=_daily_data_cache,
            swing_cache=_swing_cache,
            refresh_lock=_refresh_lock,
            last_swing_persist_date=_last_swing_persist_date,
            engine=_engine,
            ws_clients=_ws_clients,
            loading_status=_loading_status,
            prev_signal_cache=_prev_signal_cache,
            data_quality_cache=_data_quality_cache,
            last_feed_update=_last_feed_update,
            last_swing_outcome_eval_monotonic=_last_swing_outcome_eval_monotonic,
            movers_cache=_movers_cache,
            market_mood_cache=_market_mood_cache,
            lazy_bootstrap_started=_lazy_bootstrap_started,
            persisted_signals_snapshot=_persisted_signals_snapshot,
            persisted_signals_updated_at=_persisted_signals_updated_at,
            regime_hysteresis=_regime_hysteresis,
            retrain_jobs=_retrain_jobs,
        )
    return _app_state

REGIME_HYSTERESIS_MIN = 3  # Must see new regime N times before switching
MAX_NSE_CONCURRENCY = int(os.getenv("MAX_NSE_CONCURRENCY", "3"))
SYMBOL_FETCH_TIMEOUT_SECONDS = float(
    getattr(settings, "NSE_SYMBOL_TIMEOUT_SECONDS", 150.0)
)
REFRESH_INTERVAL_SECONDS = max(
    10, int(getattr(settings, "REFRESH_INTERVAL_SEC", 60) or 60)
)
REFRESH_CYCLE_TIMEOUT_SECONDS = max(
    30, int(getattr(settings, "REFRESH_CYCLE_TIMEOUT_SEC", 120) or 120)
)
BACKGROUND_READY_WAIT_SECONDS = max(
    30, int(getattr(settings, "BACKGROUND_READY_WAIT_SEC", 180) or 180)
)
SWING_OUTCOME_TASK_INTERVAL_SECONDS = max(
    30,
    int(getattr(settings, "SWING_OUTCOME_TASK_CHECK_SEC", 60) or 60),
)


def _force_free_memory() -> None:
    """Force Python gc and Linux glibc malloc_trim to return unmapped heap pages to OS."""
    try:
        import gc
        gc.collect()
        if hasattr(sys, "platform") and sys.platform.startswith("linux"):
            import ctypes
            try:
                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception:
                pass
    except Exception:
        pass

# ── Phase 3 / 4: delta tracking + opportunity timeline ───────────────────────
# Snapshot of last intelligence payload for delta computation
_last_intelligence_snapshot: dict = {
    "signals": {},  # symbol → {signal, confidence, quality_score}
    "mood_score": None,
    "captured_at": None,
}
# Phase 4: first-seen timestamps for actionable setups (symbol → ISO timestamp)
_setup_first_seen: dict[str, str] = {}


def _build_swing_symbol_universe(default_symbols: list[str]) -> list[str]:
    """Return validated swing scan universe with required symbols always included."""
    watchlist = list(getattr(settings, "SWING_WATCHLIST", []))
    must_include = ["OLAELEC", "COALINDIA", "PRECWIRE", "TATASTEEL"]
    merged = list(dict.fromkeys([*watchlist, *must_include]))
    valid = [s for s in merged if s in NSE_SYMBOLS]
    return valid or default_symbols


def _build_swing_market_context() -> dict[str, object]:
    """
    Benchmark trend/regime for swing LONG/SHORT gating.
    Uses the same cache keys as the live 5m pipeline (htf_trend on the index).
    """
    ix = getattr(settings, "SWING_INDEX_SYMBOL", "NIFTY 50") or "NIFTY 50"
    regime = str(_regime_cache.get(ix) or "").upper() or "UNKNOWN"
    trend = "NEUTRAL"
    choppy_threshold = float(
        getattr(settings, "SWING_CHOPPY_ATR_RATIO_THRESHOLD", 0.7) or 0.7
    )
    atr_ratio: float | None = None
    atr_today: float | None = None
    atr_20d_avg: float | None = None
    atr_source = "none"

    df = _signal_cache.get(ix)
    if df is None:
        df = _market_data.get(ix)
    if df is not None and not df.empty:
        try:
            htf = str(df.iloc[-1].get("htf_trend", "") or "").upper()
            if "BULLISH" in htf:
                trend = "BULLISH"
            elif "BEARISH" in htf:
                trend = "BEARISH"
        except Exception:
            pass

    # Detect low-volatility/choppy benchmark sessions via ATR compression.
    atr_df = _daily_data_cache.get(ix)
    if atr_df is not None and not atr_df.empty:
        atr_source = "daily_cache"
    else:
        atr_df = df
        atr_source = "signal_cache"

    if atr_df is not None and not atr_df.empty and "ATR_14" in atr_df.columns:
        try:
            atr_series = pd.to_numeric(atr_df["ATR_14"], errors="coerce").dropna()
            if len(atr_series) >= 5:
                atr_today = float(atr_series.iloc[-1])
                atr_20d_avg = float(atr_series.tail(min(20, len(atr_series))).mean())
                if atr_20d_avg > 0:
                    atr_ratio = atr_today / atr_20d_avg
                    if atr_ratio < choppy_threshold:
                        trend = "CHOPPY"
        except Exception:
            pass

    return {
        "index_symbol": ix,
        "index_regime": regime,
        "index_trend": trend,
        "index_atr_ratio": round(atr_ratio, 4) if atr_ratio is not None else None,
        "index_atr_today": round(atr_today, 4) if atr_today is not None else None,
        "index_atr_20d_avg": round(atr_20d_avg, 4) if atr_20d_avg is not None else None,
        "index_choppy_atr_threshold": choppy_threshold,
        "index_atr_source": atr_source,
    }


async def _persist_swing_scan(
    setups: list[dict],
    market_context: dict | None,
    *,
    symbols_scanned: int,
    trigger: str,
) -> int | None:
    """Save a scan snapshot to SQLite without blocking the event loop.

    Always returns the scan_id on success, or None on any failure. Errors are
    logged at WARNING level but never propagated — persistence is best-effort
    and must never take down the live refresh loop.

    Once-per-day guard: periodic refreshes (trigger="periodic") will only
    write a new SwingScan row once per calendar day. Manual and nightly
    triggers always persist immediately, regardless of the guard.
    """
    global _last_swing_persist_date

    if not _SWING_STORE_ENABLED or _swing_store is None:
        return None

    today = date.today()
    _periodic_triggers = {"periodic"}  # triggers subject to the once-per-day gate

    if trigger in _periodic_triggers and _last_swing_persist_date == today:
        logger.debug(
            "Swing persist skipped — already saved today (%s) for trigger=%s.",
            today,
            trigger,
        )
        return None

    try:
        scan_id = await asyncio.to_thread(
            _swing_store.save_scan,
            setups,
            market_context,
            symbols_scanned=symbols_scanned,
            trigger=trigger,
        )
        if scan_id is not None:
            _last_swing_persist_date = today
            logger.info(
                "Swing scan persisted: scan_id=%s setups=%d trigger=%s date=%s",
                scan_id,
                len(setups or []),
                trigger,
                today,
            )
        return scan_id
    except Exception as exc:
        logger.warning("Swing scan persistence failed (non-fatal): %s", exc)
        return None


async def _hydrate_signals_cache_from_db() -> bool:
    """On startup, load the latest persisted signals snapshot from DB so /api/signals/all is instant."""
    global _persisted_signals_snapshot, _persisted_signals_updated_at
    try:
        from db.runtime_state import get_runtime_state
        data_v1 = await asyncio.to_thread(get_runtime_state, "latest_signals:v1")
        data_snap = await asyncio.to_thread(get_runtime_state, "latest_signals_snapshot")

        sigs_v1 = data_v1.get("signals", []) if isinstance(data_v1, dict) else []
        sigs_snap = data_snap.get("signals", []) if isinstance(data_snap, dict) else []

        merged_signals = {}
        for s in sigs_snap:
            if isinstance(s, dict) and s.get("symbol"):
                merged_signals[s["symbol"].upper().replace(".NS", "")] = s
        for s in sigs_v1:
            if isinstance(s, dict) and s.get("symbol"):
                k = s["symbol"].upper().replace(".NS", "")
                if k not in merged_signals or len(s.keys()) > len(merged_signals[k].keys()):
                    merged_signals[k] = s

        if len(merged_signals) < 10:
            snap_mkt = await asyncio.to_thread(get_runtime_state, "latest_market_snapshot")
            if snap_mkt and isinstance(snap_mkt, dict) and "prices" in snap_mkt:
                mkt_prices = snap_mkt["prices"]
                for sym, p_info in mkt_prices.items():
                    clean_s = sym.upper().replace(".NS", "")
                    if clean_s not in merged_signals and isinstance(p_info, dict) and p_info.get("close") is not None:
                        merged_signals[clean_s] = {
                            "symbol": clean_s,
                            "signal": "HOLD",
                            "direction": "HOLD",
                            "signal_status": "NO_SIGNAL",
                            "actionable": False,
                            "close": float(p_info["close"]),
                            "entry": float(p_info["close"]),
                            "change_pct": float(p_info.get("change_pct", 0.0)),
                            "rsi": float(p_info.get("rsi", 50.0)),
                            "regime": p_info.get("regime", "TRENDING"),
                            "trend": "NEUTRAL",
                            "confidence": 0.0,
                            "timestamp": snap_mkt.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                            "source": "market_snapshot_fallback",
                        }

        if merged_signals:
            _persisted_signals_snapshot = list(merged_signals.values())
            _persisted_signals_updated_at = (
                (data_v1.get("timestamp") if isinstance(data_v1, dict) else None)
                or (data_snap.get("updated_at") if isinstance(data_snap, dict) else None)
                or (data_snap.get("timestamp") if isinstance(data_snap, dict) else None)
                or None
            )

            # Session check: if hydrated snapshot is from a previous calendar day, expire signals
            from zoneinfo import ZoneInfo
            _IST_tz = ZoneInfo("Asia/Kolkata")
            now_ist = datetime.now(_IST_tz)
            snap_date = None
            if _persisted_signals_updated_at:
                try:
                    s_dt = datetime.fromisoformat(_persisted_signals_updated_at)
                    snap_date = s_dt.date()
                except Exception:
                    pass

            if snap_date and snap_date < now_ist.date():
                logger.info(
                    "Hydrated DB snapshot is from previous session (%s vs today %s) — marking signals as historical",
                    snap_date,
                    now_ist.date(),
                )
                for s in _persisted_signals_snapshot:
                    if isinstance(s, dict):
                        s["actionable"] = False
                        s["signal_status"] = "EXPIRED_PREVIOUS_SESSION"
                        s["stale"] = True

            # Calibrate closing prices and delivery metrics from official NSE Bhavcopy
            from agents.execution.market_control import is_market_enabled
            if is_market_enabled("NSE"):
                try:
                    from agents.data_ingestion.nse_bhavcopy import get_latest_nse_bhavcopy
                    bhav_df, _ = await asyncio.to_thread(get_latest_nse_bhavcopy)
                    if bhav_df is not None and not bhav_df.empty:
                        for s in _persisted_signals_snapshot:
                            if isinstance(s, dict):
                                sym = str(s.get("symbol", "")).upper().replace(".NS", "")
                                if sym in bhav_df.index:
                                    b_row = bhav_df.loc[sym]
                                    if hasattr(b_row, "iloc"):
                                        b_row = b_row.iloc[0] if len(b_row.shape) > 1 else b_row
                                    official_close = float(b_row.get("close") or 0.0)
                                    prev_bhav = float(b_row.get("prev_close") or 0.0)
                                    if official_close > 0:
                                        s["close"] = official_close
                                        s["ltp"] = official_close
                                        if prev_bhav > 0 and s.get("change_pct") is None:
                                            s["prev_close"] = round(prev_bhav, 2)
                                            s["change_pct"] = round(((official_close - prev_bhav) / prev_bhav) * 100.0, 2)
                                        elif prev_bhav > 0 and not s.get("prev_close"):
                                            s["prev_close"] = round(prev_bhav, 2)
                                        s["delivery_pct"] = float(b_row.get("delivery_pct") or 0.0)
                                        s["delivery_qty"] = float(b_row.get("delivery_qty") or 0.0)
                                        s["source"] = "NSE_BHAVCOPY_EOD"
                                        s["data_delay_minutes"] = 0
                        logger.info("Calibrated signals snapshot with official NSE Bhavcopy settlement")
                except Exception as exc:
                    logger.debug("NSE Bhavcopy calibration deferred: %s", exc)
            else:
                logger.info("NSE disabled in Admin -> skipping NSE Bhavcopy calibration.")

            _refresh_movers_cache()
            logger.info("Hydrated %d signals from DB snapshot on startup", len(_persisted_signals_snapshot))
            return True
    except Exception as e:
        logger.warning("Failed to hydrate signals snapshot from DB: %s", e)
    return False


async def _hydrate_context_v3_from_db() -> bool:
    """Hydrate _vix_context, _flow_context, _derivatives_context, and _breadth_context from DB on startup."""
    global _vix_context, _flow_context, _derivatives_context, _breadth_context
    try:
        from db.runtime_state import get_runtime_state
        snap = await asyncio.to_thread(get_runtime_state, "data_brain_v3_context:v1")
        if snap and isinstance(snap, dict):
            if isinstance(snap.get("vix"), dict) and snap["vix"]:
                _vix_context.clear()
                _vix_context.update(snap["vix"])
            if isinstance(snap.get("flow"), dict) and snap["flow"]:
                _flow_context.clear()
                _flow_context.update(snap["flow"])
            if isinstance(snap.get("derivatives"), dict) and snap["derivatives"]:
                _derivatives_context.clear()
                _derivatives_context.update(snap["derivatives"])
            if isinstance(snap.get("breadth"), dict) and snap["breadth"]:
                _breadth_context.clear()
                _breadth_context.update(snap["breadth"])
            logger.info("Restored Data Brain V3 context snapshot from Supabase on startup.")
            return True
    except Exception as exc:
        logger.debug("Data Brain V3 context hydration skipped: %s", exc)
    return False


async def _hydrate_swing_cache_from_db() -> bool:
    """On startup, seed _swing_cache from the best available source.
    Picks the MOST RECENT scan (comparing scan_date first), breaking ties by setups count.
    Returns True if hydration placed setups into the cache, False otherwise.
    """
    global _swing_cache

    best_source = None
    best_setups = []
    best_meta = {}
    best_date = ""

    # Source 1: Nightly scan JSON (usually has the full 500-stock scan)
    try:
        import json as _json

        json_path = os.path.join(
            os.path.dirname(__file__), "..", "data", "swing_shortlist_latest.json"
        )
        json_path = os.path.abspath(json_path)
        if os.path.exists(json_path):
            with open(json_path, "r", encoding="utf-8") as f:
                raw = _json.load(f)
            shortlist = raw.get("shortlist") or raw.get("raw_setups") or []
            json_date = str(raw.get("scan_date") or raw.get("scan_timestamp") or "")[:10]
            if shortlist:
                best_source = "json"
                best_setups = shortlist
                best_date = json_date
                best_meta = {
                    "total_found": raw.get("setups_found", len(shortlist)),
                    "symbols_scanned": raw.get("symbols_scanned", 0),
                    "updated_at": raw.get("scan_timestamp") or raw.get("scan_date"),
                    "scan_date": json_date,
                }
    except Exception as exc:
        logger.warning("Swing hydration JSON read failed: %s", exc)

    # Source 2: DB persisted scan
    if _SWING_STORE_ENABLED and _swing_store is not None:
        try:
            latest = await asyncio.to_thread(_swing_store.load_latest_scan)
            if latest:
                db_setups = latest.get("setups") or []
                db_date = str(latest.get("scan_date") or latest.get("scan_time") or "")[:10]
                take_db = False
                if not best_setups:
                    take_db = True
                elif db_date > best_date:
                    take_db = True
                elif db_date == best_date and len(db_setups) > len(best_setups):
                    take_db = True

                if take_db and db_setups:
                    best_source = "db"
                    best_setups = db_setups
                    best_date = db_date
                    best_meta = {
                        "total_found": int(
                            latest.get("total_setups") or len(db_setups)
                        ),
                        "symbols_scanned": int(latest.get("symbols_scanned") or 0),
                        "updated_at": latest.get("scan_time") or latest.get("scan_date"),
                        "market_context": latest.get("market_context"),
                        "scan_date": db_date,
                    }
        except Exception as exc:
            logger.warning("Swing hydration DB read failed: %s", exc)

    if not best_setups:
        logger.info("Swing cache hydration: no prior scan found — starting cold.")
        return False

    max_setups = max(1, int(getattr(settings, "SWING_MAX_SETUPS_RETURN", 100) or 100))
    _swing_cache["setups"] = best_setups[:max_setups]
    _swing_cache["total_found"] = best_meta.get("total_found", len(best_setups))
    _swing_cache["symbols_scanned"] = best_meta.get("symbols_scanned", 0)
    _swing_cache["real_data"] = True
    _swing_cache["updated_at"] = best_meta.get("updated_at")
    _swing_cache["scan_date"] = best_meta.get("scan_date")
    _swing_cache["market_context"] = best_meta.get("market_context")
    _swing_cache[f"hydrated_from_{best_source}"] = True
    logger.info(
        "Swing cache hydrated from %s: %d setups (scanned=%s).",
        best_source.upper(),
        len(_swing_cache["setups"]),
        _swing_cache["symbols_scanned"],
    )
    return True


async def _recompute_swing_cache(
    timeout_sec: float = 120.0, trigger: str = "periodic"
) -> bool:
    """Compute swing setups from current daily cache and store the latest snapshot.

    Args:
        timeout_sec: Hard ceiling on the pattern-scan worker (seconds).
        trigger: Audit label persisted with the scan — "manual" / "periodic" /
            "startup" / "cron" / any short string. Controls only the DB row,
            not behavior.
    """
    global _swing_cache
    if not _daily_data_cache:
        logger.debug("Swing cache recompute skipped — daily data cache is empty.")
        return False
    try:
        ctx = _build_swing_market_context()
        logger.info(
            "Swing scan starting: %d symbols | index_trend=%s | index_regime=%s",
            len(_daily_data_cache),
            ctx.get("index_trend"),
            ctx.get("index_regime"),
        )

        def _run_scan() -> list[dict]:
            return swing_scan_all(dict(_daily_data_cache), market_context=ctx)

        raw_setups = await asyncio.wait_for(
            asyncio.to_thread(_run_scan),
            timeout=timeout_sec,
        )
        # Enrich each setup with current live price from the 5m pipeline
        for setup in raw_setups:
            sym = setup.get("symbol", "")
            df_live = _market_data.get(sym)
            if df_live is not None and not df_live.empty:
                try:
                    ltp = float(df_live.iloc[-1]["close"])
                    entry = float(setup.get("entry_zone", 0))
                    setup["current_price"] = round(ltp, 2)
                    if entry > 0:
                        setup["price_vs_entry_pct"] = round(
                            (ltp - entry) / entry * 100, 2
                        )
                    else:
                        setup["price_vs_entry_pct"] = 0.0
                except Exception:
                    setup["current_price"] = None
                    setup["price_vs_entry_pct"] = None
            else:
                setup["current_price"] = None
                setup["price_vs_entry_pct"] = None

        max_setups = max(
            1, int(getattr(settings, "SWING_MAX_SETUPS_RETURN", 100) or 100)
        )

        # Guard: don't overwrite nightly scan (many setups) with periodic (few)
        existing_count = len(_swing_cache.get("setups") or [])
        is_nightly = (
            _swing_cache.get("hydrated_from_json")
            or _swing_cache.get("last_scan_source") == "nightly_auto"
        )
        if is_nightly and len(raw_setups) < existing_count and trigger == "periodic":
            logger.info(
                "Swing periodic recompute has %d setups vs %d from nightly — keeping nightly data.",
                len(raw_setups),
                existing_count,
            )
            return True

        _swing_cache["setups"] = raw_setups[:max_setups]
        _swing_cache["total_found"] = len(raw_setups)
        _swing_cache["symbols_scanned"] = len(_daily_data_cache)
        _swing_cache["real_data"] = True  # Always mark real after a completed scan
        _swing_cache["updated_at"] = _utc_iso()
        _swing_cache["market_context"] = ctx
        logger.info(
            "Swing cache updated: %d setups from %d symbols (trend=%s).",
            len(raw_setups),
            len(_daily_data_cache),
            ctx.get("index_trend"),
        )
        if len(raw_setups) == 0:
            logger.warning(
                "Swing scan found 0 setups — possible causes: "
                "regime gate blocking LONGs (trend=%s), strict R:R gate (%.1f), "
                "or insufficient pattern conditions met.",
                ctx.get("index_trend"),
                getattr(settings, "SWING_MIN_RISK_REWARD", 1.8),
            )

        # Persist snapshot (best-effort, never raises). We persist the FULL
        # raw_setups list (not the UI-truncated one) so the outcome tracker
        # and stats endpoint have the complete picture.
        try:
            await _persist_swing_scan(
                raw_setups,
                ctx,
                symbols_scanned=len(_daily_data_cache),
                trigger=trigger,
            )
        except Exception as exc:
            logger.warning("Swing persist call raised (non-fatal): %s", exc)

        return True
    except asyncio.TimeoutError:
        logger.warning(
            "Swing scan timed out after %.0fs — marking real_data=True with empty setups.",
            timeout_sec,
        )
        # Even on timeout, mark as real so UI stops showing "warming up"
        _swing_cache["real_data"] = True
        _swing_cache["symbols_scanned"] = len(_daily_data_cache)
        _swing_cache["updated_at"] = _utc_iso()
        _swing_cache["market_context"] = _build_swing_market_context()
        return False
    except Exception as exc:
        logger.error("Swing scan failed: %s", exc, exc_info=True)
        _swing_cache["real_data"] = True  # Avoid permanent "warming up" on error
        _swing_cache["symbols_scanned"] = len(_daily_data_cache)
        _swing_cache["updated_at"] = _utc_iso()
        return False


def _get_feed_status() -> dict[str, object]:
    """
    Decoupled feed status sourced from durable state (Supabase runtime_state / intraday_store)
    with fallback to local in-memory timestamp when running monolithically.
    """
    now_utc = datetime.now(timezone.utc)
    try:
        from agents.intraday_engine.session import evaluate_market_session
        session = evaluate_market_session()
        is_mkt_open = session.is_trading_active
    except Exception:
        is_mkt_open = is_market_open()

    # 1. Try durable latest_market_snapshot from runtime_state
    snapshot = None
    worker_status = None
    try:
        from db.runtime_state import get_runtime_state
        snapshot = get_runtime_state("latest_market_snapshot")
        worker_status = get_runtime_state("autonomous_worker:latest_status")
    except Exception as exc:
        logger.debug("Failed reading durable feed state: %s", exc)

    # 2. Extract timestamp from durable snapshot or fallback to local in-memory
    snap_dt: datetime | None = None
    source = "NONE"
    if snapshot and isinstance(snapshot, dict) and snapshot.get("timestamp"):
        try:
            raw_ts = snapshot["timestamp"]
            if isinstance(raw_ts, str):
                snap_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if snap_dt.tzinfo is None:
                    snap_dt = snap_dt.replace(tzinfo=timezone.utc)
            source = str(snapshot.get("source", "WORKER_DB"))
        except Exception:
            snap_dt = None

    if snap_dt is None:
        # Fallback to intraday_store latest scan
        try:
            import db.intraday_store as ids
            latest_scan = ids.load_latest_scan()
            if latest_scan and latest_scan.get("scan_time"):
                st = latest_scan["scan_time"]
                if isinstance(st, str):
                    snap_dt = datetime.fromisoformat(st.replace("Z", "+00:00"))
                    if snap_dt.tzinfo is None:
                        snap_dt = snap_dt.replace(tzinfo=timezone.utc)
                source = "INTRADAY_STORE"
        except Exception:
            pass

    if _last_feed_update != datetime.min:
        lfu = _last_feed_update
        if lfu.tzinfo is None:
            lfu = lfu.replace(tzinfo=timezone.utc)
        if snap_dt is None or lfu > snap_dt:
            snap_dt = lfu
            source = "LIVE_TICK"

    if snap_dt is None:
        return {
            "state": "OFFLINE",
            "market_snapshot_health": "UNAVAILABLE",
            "worker_health": "NO_RECENT_RUN",
            "last_update": None,
            "age_seconds": None,
            "last_bar_at": None,
            "bar_age_seconds": None,
            "bar_date_label": None,
            "source": "NONE",
            "mode": "15m Delayed Public Feed",
            "is_market_open": is_mkt_open,
        }

    age = max((now_utc - snap_dt).total_seconds(), 0.0)

    # Determine snapshot health
    if is_mkt_open:
        if age <= 300:
            snapshot_health = "CURRENT"
            state = "LIVE"
        elif age <= 1800:
            snapshot_health = "DELAYED"
            state = "DELAYED"
        else:
            snapshot_health = "STALE"
            state = "STALE"
    else:
        snapshot_health = "EOD"
        state = "EOD"

    # Determine worker health
    worker_health = "NO_RECENT_RUN"
    if worker_status and isinstance(worker_status, dict):
        w_ts_str = worker_status.get("timestamp")
        w_status_code = str(worker_status.get("status", "")).upper()
        if w_ts_str:
            try:
                w_dt = datetime.fromisoformat(w_ts_str.replace("Z", "+00:00"))
                if w_dt.tzinfo is None:
                    w_dt = w_dt.replace(tzinfo=timezone.utc)
                w_age = max((now_utc - w_dt).total_seconds(), 0.0)
                if w_status_code in ("FAILED", "ERROR"):
                    worker_health = "WORKER_FAILED"
                elif is_mkt_open:
                    if w_age <= 2700:
                        worker_health = "WORKER_OK"
                    elif w_age <= 5400:
                        worker_health = "WORKER_LATE"
                    else:
                        worker_health = "WORKER_STALE"
                else:
                    # Off-hours: a worker that has not run for a day is expected,
                    # not broken. Reporting WORKER_STALE here contradicted the
                    # health tier, which correctly says STANDBY_OFF_HOURS.
                    if w_age <= 86400:
                        worker_health = "WORKER_OK"
                    else:
                        worker_health = "NO_RECENT_RUN"
            except Exception:
                worker_health = "NO_RECENT_RUN"

    # Newest bar time extraction
    bar_raw = None
    if snapshot and isinstance(snapshot, dict):
        bar_raw = (
            snapshot.get("last_bar_at")
            or snapshot.get("last_bar")
            or snapshot.get("latest_bar_timestamp")
        )
    if not bar_raw:
        try:
            from db.runtime_state import get_runtime_state
            probe = get_runtime_state("last_bar_probe:v1")
            if isinstance(probe, dict):
                bar_raw = probe.get("last_bar_at")
        except Exception:
            pass
    if not bar_raw and _market_data:
        try:
            candidates = []
            for df in _market_data.values():
                if isinstance(df, pd.DataFrame) and not df.empty:
                    ts_cand = df["timestamp"].iloc[-1] if "timestamp" in df.columns and len(df["timestamp"]) > 0 else df.index[-1]
                    if not isinstance(ts_cand, (int, float)):
                        candidates.append(ts_cand)
            if candidates:
                bar_raw = max(candidates)
        except Exception:
            pass

    bar_dt: datetime | None = None
    bar_age_seconds: float | None = None
    if bar_raw is not None:
        try:
            if isinstance(bar_raw, str):
                bar_dt = datetime.fromisoformat(bar_raw.replace("Z", "+00:00"))
            elif hasattr(bar_raw, "to_pydatetime"):
                bar_dt = bar_raw.to_pydatetime()
            elif isinstance(bar_raw, datetime):
                bar_dt = bar_raw
            if bar_dt is not None:
                if bar_dt.tzinfo is None:
                    bar_dt = bar_dt.replace(tzinfo=_IST)
                bar_age_seconds = max((now_utc - bar_dt).total_seconds(), 0.0)
        except Exception:
            bar_dt = None
            bar_age_seconds = None

    now_ist = datetime.now(_IST)
    is_opening_window = bool(is_mkt_open and now_ist.hour == 9 and 15 <= now_ist.minute <= 30)

    # Derive actual provider source, mode, and data delay dynamically from telemetry & bar age
    if not is_mkt_open:
        derived_source = "NSE_BHAVCOPY_EOD"
        derived_mode = "Official EOD Settlement (NSE Bhavcopy)"
        derived_delay = 0
    else:
        feed_url = os.environ.get("FEED_SERVICE_URL", "").strip()
        is_shoonya_active = False
        if feed_url:
            try:
                from data.router import get_default_router
                router_status = get_default_router().get_health_status()
                shoonya_stat = router_status.get("shoonya_feed", {})
                if shoonya_stat.get("healthy"):
                    # Shoonya is active if bar is within rolling 5m window (<= 360s)
                    # OR during opening window (09:15-09:30 IST) where 1st candle is actively building
                    if (bar_age_seconds is not None and bar_age_seconds <= 360.0) or is_opening_window:
                        is_shoonya_active = True
            except Exception:
                pass

        if is_shoonya_active:
            derived_source = "SHOONYA_LIVE"
            derived_mode = "Real-Time Direct Feed (Shoonya Live)"
            derived_delay = 0
        else:
            is_tv_active = False
            try:
                from data.router import get_default_router
                router_status = get_default_router().get_health_status()
                tv_stat = router_status.get("tradingview", {})
                if tv_stat.get("healthy"):
                    is_tv_active = True
            except Exception:
                pass

            if is_tv_active:
                derived_source = "TRADINGVIEW_LIVE"
                derived_mode = "Real-Time Public Feed (TradingView Scanner)"
                derived_delay = 0
            elif bar_age_seconds is not None:
                delay_calc = max(0, int(round(bar_age_seconds / 60.0)))
                derived_source = "YAHOO_DELAYED" if delay_calc >= 15 else "PUBLIC_FEED"
                derived_mode = f"Delayed Public Feed ({delay_calc}m lag)"
                derived_delay = delay_calc
            else:
                derived_source = source if (source and source not in ("NONE", "SHOONYA_LIVE")) else "YAHOO_DELAYED"
                derived_mode = "15m Delayed Public Feed (NSE / Yahoo)"
                derived_delay = 15

    quote_state = classify_quote_state(
        bar_age_seconds,
        is_mkt_open,
        is_opening_window=is_opening_window,
        source=derived_source,
    )

    true_data_age = bar_age_seconds if bar_age_seconds is not None else age

    return {
        # `state` is what the dashboard renders ("are my marks trustworthy?").
        # It must follow quote freshness, not the last cycle snapshot: the two
        # diverge whenever the worker is down but quotes are still being fetched
        # per request, which is exactly when a stale-looking banner lies.
        "state": quote_state if is_mkt_open else state,
        "quote_state": quote_state,
        # Snapshot age, kept separate and explicit for diagnostics.
        "snapshot_state": state,
        "market_snapshot_health": snapshot_health,
        "worker_health": worker_health,
        "last_update": snap_dt.isoformat(),
        "snapshot_age_seconds": round(age, 1),
        "age_seconds": round(true_data_age, 1),
        "last_bar_at": bar_dt.isoformat() if bar_dt else None,
        "bar_age_seconds": round(bar_age_seconds, 1) if bar_age_seconds is not None else None,
        "bar_date_label": bar_dt.astimezone(_IST).strftime("%d %b %H:%M") if bar_dt else None,
        "source": derived_source,
        "mode": derived_mode,
        "data_delay_minutes": derived_delay,
        "is_market_open": is_mkt_open,
    }


def is_market_open() -> bool:
    """Return True if current time is within NSE trading hours (or special sessions like Muhurat Trading)."""
    try:
        from zoneinfo import ZoneInfo
        from datetime import time as dtime
        from agents.market_intelligence.nse_holidays import is_holiday, get_special_trading_session
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        current_date = now_ist.date()
        now_time_sec = dtime(now_ist.hour, now_ist.minute, now_ist.second)
        special = get_special_trading_session(current_date)
        if special:
            start_time, end_time, _ = special
            return start_time <= now_time_sec < end_time
        if now_ist.weekday() >= 5 or is_holiday(current_date):
            return False
        total_mins = now_ist.hour * 60 + now_ist.minute
        return (9 * 60 + 15) <= total_mins <= (15 * 60 + 30)
    except Exception:
        return False


def _stable_regime(symbol: str, new_regime: MarketRegime) -> MarketRegime:
    """Only switch regime after it's been detected N consecutive times."""
    state = _regime_hysteresis.get(symbol)
    nv = new_regime.value

    if state is None:
        _regime_hysteresis[symbol] = (nv, nv, 1)
        return new_regime

    confirmed, tentative, count = state

    if nv == confirmed:
        # Same as confirmed — reset any tentative
        _regime_hysteresis[symbol] = (confirmed, confirmed, 0)
        return MarketRegime(confirmed)
    elif nv == tentative:
        # Continuing tentative
        count += 1
        if count >= REGIME_HYSTERESIS_MIN:
            _regime_hysteresis[symbol] = (nv, nv, 0)
            return new_regime  # Confirmed switch
        else:
            _regime_hysteresis[symbol] = (confirmed, tentative, count)
            return MarketRegime(confirmed)  # Keep old
    else:
        # New tentative regime
        _regime_hysteresis[symbol] = (confirmed, nv, 1)
        return MarketRegime(confirmed)


_engines: dict[str, PaperTradingEngine] = {}
_ENGINE_SYNC_TTL_SEC = max(0.5, float(os.getenv("ENGINE_SYNC_TTL_SEC", "5.0") or 5.0))
_engine_sync_lock = threading.Lock()
_engine_last_sync_ts: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()


def _mark_engine_synced(eng: Any, ts: float | None = None) -> None:
    """Record the latest monotonic DB sync timestamp for an engine instance."""
    if eng is None:
        return
    try:
        with _engine_sync_lock:
            _engine_last_sync_ts[eng] = time.monotonic() if ts is None else ts
    except TypeError:
        pass


def _sync_engine_from_db(
    eng: Any,
    *,
    force: bool = False,
    min_interval_sec: float | None = None,
) -> bool:
    """Refresh an in-memory PaperTradingEngine from persisted DB state when TTL expires."""
    if eng is None:
        return False

    ttl = (
        0.0
        if force
        else float(min_interval_sec if min_interval_sec is not None else _ENGINE_SYNC_TTL_SEC)
    )
    now = time.monotonic()

    if not force and ttl > 0.0:
        try:
            with _engine_sync_lock:
                last_ts = _engine_last_sync_ts.get(eng)
                if last_ts is not None and (now - last_ts) < ttl:
                    return False
                _engine_last_sync_ts[eng] = now
        except TypeError:
            pass
    else:
        _mark_engine_synced(eng, now)

    sync_fn = getattr(eng, "sync_from_db", None)
    if callable(sync_fn):
        try:
            try:
                changed = bool(sync_fn(min_interval_sec=0.0 if force else ttl))
            except TypeError:
                changed = bool(sync_fn())
            _mark_engine_synced(eng, time.monotonic())
            return changed
        except Exception as exc:
            logger.warning("[EngineSync] sync_from_db failed (keeping cached state): %s", exc)
            return False

    load_fn = getattr(eng, "_load", None)
    if callable(load_fn):
        try:
            load_fn()
            _mark_engine_synced(eng, time.monotonic())
            return True
        except Exception as exc:
            logger.warning("[EngineSync] _load fallback failed (keeping cached state): %s", exc)
            return False

    return False


def _sync_cached_engines_from_db(*, force: bool = False) -> int:
    """Sync all cached engine instances (_engine and _engines) from DB."""
    seen_ids: set[int] = set()
    engines_to_sync: list[Any] = []
    for candidate in (_engine, *list(_engines.values())):
        if candidate is not None and id(candidate) not in seen_ids:
            seen_ids.add(id(candidate))
            engines_to_sync.append(candidate)

    synced = 0
    for eng in engines_to_sync:
        if _sync_engine_from_db(eng, force=force):
            synced += 1
    return synced


def get_engine_for_account(account_id: str = "default") -> PaperTradingEngine:
    """Get or create the paper trading engine for a specific isolated account."""
    global _engine
    clean_id = (account_id or "default").strip().lower()
    if not clean_id or not clean_id.replace("-", "").replace("_", "").isalnum():
        clean_id = "default"
    if clean_id == "default" and _engine is not None:
        _sync_engine_from_db(_engine)
        return _engine
    if clean_id not in _engines:
        eng = PaperTradingEngine(
            initial_capital=100_000.0,
            account_id=clean_id,
        )
        _mark_engine_synced(eng)
        _engines[clean_id] = eng
        if clean_id == "default" and _engine is None:
            _engine = eng
        return eng
    eng = _engines[clean_id]
    _sync_engine_from_db(eng)
    return eng


def _get_engine() -> PaperTradingEngine:
    """Get or create the paper trading engine (loads real trade history)."""
    global _engine
    if _engine is None:
        _engine = get_engine_for_account("default")
        return _engine
    _sync_engine_from_db(_engine)
    return _engine


def get_authoritative_paper_capital_inr(account_id: str = "default") -> dict[str, Any]:
    """Return authoritative paper capital in INR from PaperTradingEngine with explicit source tag."""
    mode = str(getattr(settings, "PAPER_CAPITAL_SOURCE_OF_TRUTH", "ENGINE") or "ENGINE").strip().upper()
    fallback_cap = float(getattr(settings, "PAPER_TRADING_CAPITAL", 500000.0) or 500000.0)
    if mode != "ENGINE":
        return {
            "capital_inr": fallback_cap,
            "initial_capital_inr": fallback_cap,
            "source": "CONFIG_FALLBACK",
            "account_id": account_id,
            "fallback_reason": f"PAPER_CAPITAL_SOURCE_OF_TRUTH={mode}",
        }
    try:
        engine = get_engine_for_account(account_id)
        cap = float(getattr(engine, "capital", 0.0) or 0.0)
        init_cap = float(getattr(engine, "initial_capital", cap) or cap)
        if not math.isfinite(cap) or cap <= 0:
            raise ValueError(f"non-positive engine capital: {cap}")
        safe_init = init_cap if (math.isfinite(init_cap) and init_cap > 0) else cap
        return {
            "capital_inr": round(cap, 2),
            "initial_capital_inr": round(safe_init, 2),
            "source": "ENGINE_LIVE",
            "account_id": str(getattr(engine, "account_id", account_id) or account_id),
            "fallback_reason": "",
        }
    except Exception as exc:
        return {
            "capital_inr": fallback_cap,
            "initial_capital_inr": fallback_cap,
            "source": "CONFIG_FALLBACK",
            "account_id": account_id,
            "fallback_reason": f"{exc.__class__.__name__}: {exc}",
        }


async def _reconcile_open_positions_on_startup() -> None:
    """Replay bars missed while the process was down so stops are enforced on boot.

    ``manage_open_trades`` only runs inside the refresh loop. Every bar that
    arrives during a restart, crash, or deploy window is otherwise never
    evaluated, so a position can sit past its stop until the next successful
    cycle — and stay there indefinitely if price later comes back inside.
    """
    try:
        engine = _get_engine()
        open_trades = list(engine.open_trades)
    except Exception as exc:
        logger.debug("[Reconcile] engine unavailable at startup: %s", exc)
        return

    if not open_trades:
        return

    bars_by_symbol: dict[str, list[dict]] = {}
    from agents.execution.currency import resolve_instrument_identity
    from agents.execution.paper_trading import fetch_crypto_completed_bars
    from agents.execution.reconcile_bars import bars_from_frame

    for trade in open_trades:
        try:
            asset_class, _, _ = resolve_instrument_identity(trade.symbol)
            if asset_class == "CRYPTO":
                from datetime import datetime as _dt, timezone as _tz
                anchor_raw = str(getattr(trade, "last_checked_bar_ts", "") or getattr(trade, "entry_time", "") or "")
                start_ms = None
                if anchor_raw:
                    try:
                        ad = _dt.fromisoformat(anchor_raw.replace("Z", "+00:00"))
                        if ad.tzinfo is None:
                            ad = ad.replace(tzinfo=_tz.utc)
                        start_ms = int(ad.timestamp() * 1000)
                    except Exception:
                        start_ms = None
                # Always use 1m Binance Spot candles for Crypto replay, however long the gap is.
                bars = await asyncio.wait_for(
                    asyncio.to_thread(
                        fetch_crypto_completed_bars,
                        trade.symbol,
                        "1m",
                        1000,
                        start_ms=start_ms,
                        max_pages=None,
                    ),
                    timeout=90.0,
                )
                if not bars:
                    logger.warning("[Reconcile] %s returned no usable completed 1m crypto bars — skipping replay", trade.symbol)
                    continue
                logger.info("[Reconcile] %s loaded %d completed 1m crypto bars for replay", trade.symbol, len(bars))
                bars_by_symbol[trade.symbol] = bars
                continue
            if asset_class in ("FOREX", "COMMODITY"):
                from datetime import datetime as _dt, timezone as _tz
                from agents.execution.signal_lifecycle import fetch_market_completed_bars_for_replay

                raw_bars = await asyncio.wait_for(
                    asyncio.to_thread(
                        fetch_market_completed_bars_for_replay,
                        trade.symbol,
                        "1h",
                        asset_class,
                        limit=1500,
                    ),
                    timeout=30.0,
                )
                bars = [
                    {
                        "timestamp": _dt.fromtimestamp(float(b["open_ms"]) / 1000.0, tz=_tz.utc).isoformat(),
                        "open": b.get("open"),
                        "high": b["high"],
                        "low": b["low"],
                        "close": b["close"],
                    }
                    for b in (raw_bars or [])
                    if b.get("open_ms") and b.get("high") is not None and b.get("low") is not None and b.get("close") is not None
                ]
                if not bars:
                    logger.warning("[Reconcile] %s (%s) returned no usable completed 1h bars — skipping replay", trade.symbol, asset_class)
                    continue
                logger.info("[Reconcile] %s (%s) loaded %d completed 1h bars for replay", trade.symbol, asset_class, len(bars))
                bars_by_symbol[trade.symbol] = bars
                continue
            from agents.market_intelligence.nse_fetcher import fetch_ohlcv
            df = await asyncio.wait_for(
                asyncio.to_thread(fetch_ohlcv, trade.symbol, "3mo", "1d"), timeout=25.0
            )
        except Exception as exc:
            logger.warning("[Reconcile] bar fetch failed for %s: %s", trade.symbol, exc)
            continue

        if df is None or getattr(df, "empty", True):
            continue

        bars = bars_from_frame(df)
        if not bars:
            logger.warning("[Reconcile] %s returned no usable dated bars — skipping replay", trade.symbol)
            continue
        bars_by_symbol[trade.symbol] = bars

    if not bars_by_symbol:
        logger.info("[Reconcile] no historical bars for %d open position(s)", len(open_trades))
        return

    try:
        closed = await asyncio.to_thread(engine.reconcile_open_trades, bars_by_symbol)
    except Exception as exc:
        logger.error("[Reconcile] failed: %s", exc)
        return

    if not closed:
        logger.info("[Reconcile] %d open position(s) replayed — no stop breach", len(open_trades))
        return

    logger.warning(
        "[Reconcile] closed %d position(s) that breached stops while offline: %s",
        len(closed),
        ", ".join(f"#{t.id} {t.symbol} {t.direction} @ {t.exit_price:.2f} ({t.status})" for t in closed),
    )
    for t in closed:
        try:
            from agents.execution.autonomous_daemon import get_autonomous_daemon
            get_autonomous_daemon().record_decision(
                action="STOP_LOSS",
                symbol=t.symbol,
                direction=t.direction,
                price=float(t.exit_price or 0.0),
                reason=f"Reconciled at startup: bar traded beyond stop (PnL {t.pnl_pct:+.2f}%)",
                pnl_pct=t.pnl_pct,
                trade_id=t.id,
            )
        except Exception as exc:
            logger.debug("[Reconcile] decision record failed for #%s: %s", t.id, exc)


# Startup logic is now handled in the lifespan context manager above.


async def _initial_load():
    """Non-blocking progressive data load — runs as a background task after server starts.

    Phase 1: Load priority symbols (15) — fast, gets dashboard functional
    Phase 2: Load remaining symbols (35) in batches of 10
    Phase 3: Load daily data for swing/breakout scanners
    """
    global _loading_status
    try:
        from agents.execution.market_control import is_market_enabled
        if not is_market_enabled("NSE"):
            _loading_status = {
                "phase": "nse_disabled",
                "loaded": 0,
                "total": 0,
                "ready": True,
            }
            logger.info("Initial NSE load skipped: NSE disabled in Admin Market Focus.")
            return
    except Exception as fc_exc:
        logger.debug("Initial load market_control check skipped: %s", fc_exc)

    try:
        _loading_status = {
            "phase": "priority",
            "loaded": 0,
            "total": len(_PRIORITY_SYMBOLS),
            "ready": False,
        }
        logger.info("Phase 1: Loading %d priority symbols...", len(_PRIORITY_SYMBOLS))

        sem = asyncio.Semaphore(MAX_NSE_CONCURRENCY)
        # Phase 1: Priority symbols
        tasks = [_fetch_nse_symbol_safe(name, sem) for name in _PRIORITY_SYMBOLS]
        await asyncio.gather(*tasks)
        _loading_status["loaded"] = len(_market_data)
        _loading_status["ready"] = True  # Dashboard is now functional
        logger.info(
            "Phase 1 complete: %d priority symbols loaded. Dashboard ready.",
            len(_market_data),
        )

        # Phase 2: Remaining symbols in batches of 10
        _loading_status["phase"] = "remaining"
        _loading_status["total"] = len(TOP_NSE_SYMBOLS)
        for i in range(0, len(_REMAINING_SYMBOLS), 10):
            batch = _REMAINING_SYMBOLS[i : i + 10]
            logger.info(
                "Phase 2: Loading batch %d-%d (%d symbols)...",
                i,
                i + len(batch),
                len(batch),
            )
            batch_tasks = [_fetch_nse_symbol_safe(name, sem) for name in batch]
            await asyncio.gather(*batch_tasks)
            _loading_status["loaded"] = len(_market_data)
            # Small pause between batches to avoid rate limiting
            await asyncio.sleep(2)

        logger.info("Phase 2 complete: %d total symbols loaded.", len(_market_data))

        # Phase 3: Daily data for scanners (1y history = EMA_200 valid)
        _loading_status["phase"] = "daily"
        try:
            daily_sem = asyncio.Semaphore(3)

            async def _fetch_daily_safe(name: str, sem: asyncio.Semaphore):
                async with sem:
                    try:
                        df = await asyncio.wait_for(
                            asyncio.to_thread(
                                fetch_ohlcv, name, "1y", "1d"
                            ),  # FIX: 1y so EMA_200 is valid
                            timeout=30.0,
                        )
                        if df is not None and not df.empty and len(df) >= 30:
                            df = calculate_indicators(df)
                            _daily_data_cache[name] = df
                            logger.debug(
                                "Phase 3 daily loaded %s: %d bars", name, len(df)
                            )
                    except Exception as e:
                        logger.debug("Daily fetch failed for %s: %s", name, e)

            # Use swing watchlist universe and force-include key user-requested symbols.
            _swing_symbols = _build_swing_symbol_universe(_PRIORITY_SYMBOLS)
            daily_tasks = [_fetch_daily_safe(n, daily_sem) for n in _swing_symbols]
            await asyncio.gather(*daily_tasks)
            logger.info(
                "Phase 3 complete: %d daily symbols loaded for swing scanner (watchlist=%d).",
                len(_daily_data_cache),
                len(_swing_symbols),
            )

            # Precompute swing cache immediately so UI doesn't wait for periodic refresh.
            if _daily_data_cache:
                await _recompute_swing_cache(timeout_sec=90.0)
        except Exception as e:
            logger.error("Daily data fetch failed: %s", e)

        _loading_status["phase"] = "complete"
        _loading_status["loaded"] = len(_market_data)
        global _last_refresh
        _last_refresh = datetime.now(timezone.utc)
        logger.info("Initial load complete. Tracking %d symbols.", len(_market_data))

    except Exception as e:
        logger.error(
            "Initial load failed: %s — will retry on next background refresh", e
        )
        _loading_status["phase"] = "error"


async def _fetch_nse_symbol_safe(
    display_name: str,
    sem: asyncio.Semaphore,
    preloaded_df: pd.DataFrame | None = None,
    preloaded_htf_df: pd.DataFrame | None = None,
) -> None:
    """Fetch one symbol with timeout starting only after semaphore acquisition."""
    try:
        # Important: do not include semaphore queue wait in timeout.
        # Under startup burst, queue wait can consume most of a 90s budget,
        # causing false timeouts before a symbol even starts processing.
        async with sem:
            await asyncio.wait_for(
                _fetch_nse_symbol(
                    display_name,
                    preloaded_df=preloaded_df,
                    preloaded_htf_df=preloaded_htf_df,
                ),
                timeout=SYMBOL_FETCH_TIMEOUT_SECONDS,
            )
    except asyncio.TimeoutError:
        logger.warning(
            "Symbol %s timed out after %.0fs — skipping",
            display_name,
            SYMBOL_FETCH_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error("Symbol %s failed: %s", display_name, e)


async def _wait_until_ready_or_timeout(max_wait_s: int, *, task_name: str) -> None:
    """Wait for startup readiness with a hard upper bound."""
    waited_s = 0
    while not _loading_status.get("ready") and waited_s < max_wait_s:
        await asyncio.sleep(5)
        waited_s += 5
    if not _loading_status.get("ready"):
        logger.warning(
            "%s starting without startup ready flag after %ss (phase=%s)",
            task_name,
            waited_s,
            _loading_status.get("phase"),
        )


async def _run_swing_outcome_eval_if_due() -> dict | None:
    """Execute swing outcome evaluation if throttle interval has elapsed."""
    global _last_swing_outcome_eval_monotonic

    if not getattr(settings, "SWING_OUTCOME_EVAL_ENABLED", True):
        return None

    # Check market hours: swing outcomes resolve on daily bars which freeze at 15:35 IST
    try:
        from zoneinfo import ZoneInfo
        _now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        is_weekend = _now_ist.weekday() >= 5
        min_interval = 21600 if is_weekend else 3600  # 6h on weekends, 1h during trading days
    except Exception:
        min_interval = 3600

    interval = max(
        min_interval, int(getattr(settings, "SWING_OUTCOME_EVAL_INTERVAL_SEC", 3600) or 3600)
    )
    now_m = time.monotonic()
    if now_m - _last_swing_outcome_eval_monotonic < interval:
        return None

    try:
        from db.swing_outcome_tracker import run_outcome_evaluation_once

        summary = await asyncio.to_thread(run_outcome_evaluation_once)
        _last_swing_outcome_eval_monotonic = now_m
        return summary if isinstance(summary, dict) else None
    except Exception as exc:
        logger.debug("Swing outcome evaluation skipped: %s", exc)
        return None


async def _background_refresh():
    """Background task: refresh market data periodically.
    If initial load was skipped, immediately triggers a first refresh cycle.
    """
    initial_load_enabled = os.environ.get("INITIAL_LOAD_ENABLED", "true").lower() in ("1", "true", "yes", "on")
    is_lightweight = os.environ.get("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes", "on")

    if initial_load_enabled:
        await _wait_until_ready_or_timeout(
            BACKGROUND_READY_WAIT_SECONDS,
            task_name="Background refresh",
        )
    else:
        # On Render free tier with INITIAL_LOAD_ENABLED=false, give DB hydration,
        # model warmup, and health probes 45s to complete and settle before
        # starting the first refresh cycle. Prevents concurrent memory spikes.
        logger.info("INITIAL_LOAD_ENABLED=false: waiting 45s for server warmup before first refresh cycle")
        await asyncio.sleep(45)
        if not is_lightweight:
            from agents.execution.market_control import is_crypto_forex_enabled, is_market_enabled
            nse_on = is_market_enabled("NSE")
            crypto_on = is_crypto_forex_enabled() and is_market_enabled("CRYPTO")
            if not nse_on and not crypto_on:
                logger.info("First background refresh skipped: NSE and Crypto both disabled in Admin.")
            else:
                lock = _get_refresh_lock()
                if not lock.locked():
                    try:
                        await asyncio.wait_for(
                            _refresh_market_data(),
                            timeout=REFRESH_CYCLE_TIMEOUT_SECONDS,
                        )
                        logger.info("First background refresh complete. %d symbols loaded.", len(_market_data))
                    except Exception as exc:
                        logger.error("First background refresh failed: %s", exc)
        else:
            logger.info("LIGHTWEIGHT_API_MODE=true: skipping heavy initial web-tier refresh cycle.")

    try:
        while True:
            # Smart cadence: during NSE off-hours or weekends, back off to avoid redundant allocations on Render free tier
            sleep_time = REFRESH_INTERVAL_SECONDS
            is_lightweight = os.environ.get("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes", "on")
            is_off_hours = False
            is_weekend = False
            try:
                from zoneinfo import ZoneInfo
                _now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
                is_weekend = _now_ist.weekday() >= 5
                is_off_hours = not (9 <= _now_ist.hour < 16) or (_now_ist.hour == 9 and _now_ist.minute < 15) or (_now_ist.hour == 15 and _now_ist.minute > 35)
                if is_weekend or is_off_hours:
                    sleep_time = max(REFRESH_INTERVAL_SECONDS * 3, 300)
            except Exception:
                sleep_time = REFRESH_INTERVAL_SECONDS

            await asyncio.sleep(sleep_time)

            # In lightweight mode on Render free tier, web container serves from DB snapshots;
            # background data scraping runs via GitHub Actions cron / worker workflows.
            if is_lightweight:
                logger.debug("LIGHTWEIGHT_API_MODE=true: syncing lightweight DB state without web-tier scraping.")
                try:
                    await _refresh_lightweight_state()
                except Exception as lw_exc:
                    logger.debug("Lightweight state sync in background loop failed: %s", lw_exc)
                continue

            # During weekends and off-hours, NSE cash market is closed; skip compute entirely
            if is_weekend or is_off_hours:
                logger.debug("Background refresh skipped: NSE market is closed (weekend/off-hours).")
                continue

            from agents.execution.market_control import is_crypto_forex_enabled, is_market_enabled
            if not is_market_enabled("NSE") and not (is_crypto_forex_enabled() and is_market_enabled("CRYPTO")):
                logger.debug("Background refresh skipped: NSE and Crypto both disabled in Admin.")
                continue

            lock = _get_refresh_lock()
            if lock.locked():
                logger.debug("Background refresh skipped — previous refresh still running")
                continue
            try:
                logger.info("Background refresh triggered...")
                await asyncio.wait_for(
                    _refresh_market_data(),
                    timeout=REFRESH_CYCLE_TIMEOUT_SECONDS,
                )
                logger.info(
                    "Background refresh complete. %d symbols loaded.", len(_market_data)
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Background refresh timed out after %ss — skipping this cycle",
                    REFRESH_CYCLE_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.error("Background refresh failed: %s", e)
    except asyncio.CancelledError:
        logger.info("Background refresh worker cancelled.")


async def _swing_outcome_background() -> None:
    """Dedicated loop for swing outcome evaluation, independent of refresh path."""
    try:
        await _wait_until_ready_or_timeout(
            BACKGROUND_READY_WAIT_SECONDS,
            task_name="Swing outcome task",
        )

        while True:
            await asyncio.sleep(SWING_OUTCOME_TASK_INTERVAL_SECONDS)
            try:
                from agents.execution.market_control import is_market_enabled
                if not is_market_enabled("NSE"):
                    logger.debug("Swing outcome eval skipped: NSE disabled in Admin.")
                    continue
                summary = await _run_swing_outcome_eval_if_due()
                if summary and not summary.get("skipped"):
                    logger.info("Swing outcome evaluation: %s", summary)
            except Exception as exc:
                logger.error("Swing outcome background task failed: %s", exc)
    except asyncio.CancelledError:
        logger.info("Swing outcome background task cancelled.")


# ── Nightly SwingSpectrum Batch Scan (auto-scheduled) ─────────────────────────

_NIGHTLY_SCAN_HOUR = int(os.environ.get("NIGHTLY_SCAN_HOUR", 21))  # 9 PM IST
_NIGHTLY_SCAN_MINUTE = int(os.environ.get("NIGHTLY_SCAN_MINUTE", 30))  # :30


def _seconds_until_nightly_scan(now: datetime | None = None) -> float:
    """Return seconds until next scheduled nightly scan time (IST)."""
    from datetime import time as dt_time
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    _IST = ZoneInfo("Asia/Kolkata")
    current = now or datetime.now(tz=_IST)
    target = datetime.combine(
        current.date(),
        dt_time(_NIGHTLY_SCAN_HOUR, _NIGHTLY_SCAN_MINUTE),
        tzinfo=_IST,
    )
    if current >= target:
        target = target + timedelta(days=1)
    return max((target - current).total_seconds(), 1.0)


async def _nightly_swing_scan_background() -> None:
    """
    Scheduled background task: runs SwingSpectrum nightly scan daily.
    - Fetches NIFTY 500 stock universe from NSE
    - Scans all stocks for swing patterns + news sentiment
    - Saves results to DB + evaluates past outcomes
    - Updates the in-memory swing cache for dashboard
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    _IST = ZoneInfo("Asia/Kolkata")

    # Wait for server to stabilize first
    await _wait_until_ready_or_timeout(
        BACKGROUND_READY_WAIT_SECONDS,
        task_name="Nightly swing scan",
    )

    while True:
        try:
            delay = _seconds_until_nightly_scan()
            next_run = datetime.now(tz=_IST) + timedelta(seconds=delay)
            logger.info(
                "Nightly SwingSpectrum scan scheduled in %.0f sec (next: %s IST)",
                delay,
                next_run.strftime("%Y-%m-%d %H:%M"),
            )
            await asyncio.sleep(delay)

            logger.info("=== Nightly SwingSpectrum Scan STARTING ===")
            universe = os.environ.get("SWING_UNIVERSE", "nifty500")

            # Run the heavy scan in a thread to avoid blocking the event loop
            from scripts.nightly_swing_scan import run_scan as nightly_run_scan

            top_picks, payload = await asyncio.to_thread(
                nightly_run_scan,
                grade_filter=None,
                top_n=15,
                output_path=None,
                universe=universe,
            )

            logger.info(
                "=== Nightly SwingSpectrum Scan COMPLETE === "
                "setups=%d grade_A=%d grade_B=%d",
                payload.get("setups_found", 0),
                payload.get("grade_summary", {}).get("A", 0),
                payload.get("grade_summary", {}).get("B", 0),
            )

            # Update in-memory swing cache so dashboard shows fresh data
            _swing_cache["setups"] = top_picks
            _swing_cache["total_found"] = payload.get("setups_found", 0)
            _swing_cache["symbols_scanned"] = payload.get("symbols_scanned", 0)
            _swing_cache["scan_timestamp"] = payload.get("scan_timestamp")
            _swing_cache["last_scan_source"] = "nightly_auto"

        except Exception as exc:
            logger.error("Nightly swing scan failed: %s", exc)
            # Don't crash the loop — retry next day
            await asyncio.sleep(60)


def _fire_telegram_signal(display_name: str, df: pd.DataFrame) -> None:
    """
    Fire a Telegram alert if the latest signal is new (changed since last refresh).
    Also records the signal in the trade journal.
    Called from a thread pool — must not use async primitives.
    """
    try:
        try:
            from agents.alerts.telegram_bot import _is_symbol_market_allowed
            if not _is_symbol_market_allowed(display_name):
                return
        except Exception:
            pass
        last = df.iloc[-1]
        latest_signal = str(last.get("signal", "HOLD"))
        prev = _prev_signal_cache.get(display_name)

        if latest_signal in ("LONG", "SHORT") and latest_signal != prev:
            sl = last.get("stop_loss")
            tp = last.get("target")

            # ── Telegram alert ────────────────────────────────────
            if _tg_signal_alert:
                _tg_signal_alert(
                    symbol=display_name,
                    direction=latest_signal,
                    entry=float(last["close"]),
                    stop_loss=float(sl) if pd.notna(sl) else float(last["close"]),
                    target=float(tp) if pd.notna(tp) else float(last["close"]),
                    confidence=float(
                        last.get("confidence", last.get("ai_confidence", 0))
                    ),
                    trend=str(last.get("htf_trend", "")),
                    rsi=float(last["RSI_14"]) if pd.notna(last.get("RSI_14")) else 0.0,
                    regime=_regime_cache.get(display_name, ""),
                )

            # ── Trade journal recording ───────────────────────────
            try:
                signal_data = {
                    "symbol": display_name,
                    "signal": latest_signal,
                    "timestamp": last["timestamp"].isoformat()
                    if hasattr(last.get("timestamp"), "isoformat")
                    else str(last.get("timestamp", "")),
                    "confidence": float(
                        last.get("confidence", last.get("ai_confidence", 0))
                    ),
                    "regime": _regime_cache.get(display_name, "RANGING"),
                    "quality_score": int(last.get("quality_score", 0)),
                    "quality_grade": str(last.get("quality_grade", "D")),
                }
                data_quality = _data_quality_cache.get(display_name, 100.0)
                get_journal().record_signal(signal_data, data_quality)
                # Try to resolve any pending outcomes while df is available
                get_journal().resolve_pending_outcomes(df, display_name)
            except Exception as jexc:
                logger.debug("Journal record failed for %s: %s", display_name, jexc)

        _prev_signal_cache[display_name] = latest_signal
    except Exception as exc:
        logger.warning("Telegram/journal fire failed for %s: %s", display_name, exc)


async def _fetch_nse_symbol(
    display_name: str,
    preloaded_df: pd.DataFrame | None = None,
    preloaded_htf_df: pd.DataFrame | None = None,
) -> None:
    """Fetch, validate, process, and cache a single NSE symbol."""
    try:
        global _last_feed_update
        if preloaded_df is not None and not preloaded_df.empty:
            df = preloaded_df.copy()
        else:
            df = await asyncio.to_thread(fetch_ohlcv, display_name, "5d", "5m")
        if df is None or df.empty:
            logger.warning("No 5m data for %s — skipping", display_name)
            return

        # ── Data validation (run before indicator calculation) ────────────
        df, report = await asyncio.to_thread(validate_ohlcv, df, display_name, "5m")
        _data_quality_cache[display_name] = report.quality_pct
        if not report.is_safe:
            logger.warning(
                "Skipping %s: data quality too low (%.1f%%)",
                display_name,
                report.quality_pct,
            )
            return

        df = await asyncio.to_thread(calculate_indicators, df)

        # ── Real AI confidence from ensemble predictor ────────────────────
        ai_confidence = await asyncio.to_thread(predict_batch, df)

        if preloaded_htf_df is not None and not preloaded_htf_df.empty:
            htf_df = preloaded_htf_df.copy()
        else:
            htf_df = await asyncio.to_thread(fetch_ohlcv, display_name, "60d", "1d")
        if htf_df is not None and not htf_df.empty and len(htf_df) >= 20:
            htf_df = await asyncio.to_thread(calculate_indicators, htf_df)
            htf_df = await asyncio.to_thread(classify_trend, htf_df)
            df = await asyncio.to_thread(propagate_trend_to_ltf, df, htf_df)
        else:
            htf_df = None
            df = await asyncio.to_thread(classify_trend, df)

        # ── MTF score from resampled timeframes ───────────────────────────
        mtf_data = {"5m": df}
        try:
            _agg = {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
            df_15m = (
                df.set_index("timestamp")
                .resample("15min")
                .agg(_agg)
                .dropna(subset=["close"])
                .reset_index()
            )
            if len(df_15m) >= 30:
                df_15m = await asyncio.to_thread(calculate_indicators, df_15m)
                mtf_data["15m"] = df_15m
        except Exception as e:
            logger.debug("15m resample failed for %s: %s", display_name, e)
        if htf_df is not None and not htf_df.empty:
            mtf_data["1d"] = htf_df
        mtf_score = await asyncio.to_thread(calculate_mtf_score, mtf_data)

        raw_regime = await asyncio.to_thread(detect_regime, df)
        regime = _stable_regime(display_name, raw_regime)
        _regime_cache[display_name] = regime.value

        # ── Sector / Market Correlation: read Nifty 50 trend ──────────────
        index_symbols = {"NIFTY 50", "BANKNIFTY", "SENSEX", "NIFTY IT", "NIFTY BANK"}
        if display_name not in index_symbols:
            market_trend = _regime_cache.get("NIFTY 50")
            nifty_df = _signal_cache.get("NIFTY 50")
            if nifty_df is not None and not nifty_df.empty:
                nifty_last_trend = str(nifty_df.iloc[-1].get("htf_trend", ""))
                if "BULLISH" in nifty_last_trend.upper():
                    market_trend = "BULLISH"
                elif "BEARISH" in nifty_last_trend.upper():
                    market_trend = "BEARISH"
                else:
                    market_trend = None
            else:
                market_trend = None
        else:
            market_trend = None

        # ── Targeted News Sentiment Gate (GDELT / Google RSS) ────────────
        sent_data = None
        try:
            from data.providers.gdelt import get_gdelt_provider
            sent_data = await get_gdelt_provider().get_sentiment(display_name)
        except Exception as sent_err:
            logger.debug("[Service] Sentiment lookup failed for %s: %s", display_name, sent_err)

        df = await asyncio.to_thread(
            generate_signals,
            df,
            ai_confidence=ai_confidence,
            regime=regime,
            symbol=display_name,
            market_trend=market_trend,
            mtf_score=mtf_score,
            news_sentiment=sent_data,
        )
        if len(df) > 300:
            df = df.iloc[-300:].copy()
        _market_data[display_name] = df
        _signal_cache[display_name] = df
        _last_feed_update = datetime.now(timezone.utc)

        # Fire Telegram alert + journal for new LONG/SHORT signals (non-blocking)
        await asyncio.to_thread(_fire_telegram_signal, display_name, df)

    except Exception as e:
        logger.error("Failed to fetch %s: %s", display_name, e)


_refresh_task: asyncio.Task | None = None
_refresh_task_lock: asyncio.Lock | None = None
_lightweight_task: asyncio.Task | None = None
_lightweight_task_lock: asyncio.Lock | None = None
_last_lightweight_refresh: datetime = datetime.min


def _get_refresh_task_lock() -> asyncio.Lock:
    global _refresh_task_lock
    if _refresh_task_lock is None:
        _refresh_task_lock = asyncio.Lock()
    return _refresh_task_lock


def _get_lightweight_task_lock() -> asyncio.Lock:
    global _lightweight_task_lock
    if _lightweight_task_lock is None:
        _lightweight_task_lock = asyncio.Lock()
    return _lightweight_task_lock


async def _refresh_lightweight_state_inner() -> None:
    """
    Lightweight market-hours sync for LIGHTWEIGHT_API_MODE=true (Render 512 MB API tier).
    Hydrates persisted DB signals + pulls lightweight JSON ticks from Box C without
    downloading OHLCV batches or allocating pandas/indicator frames in the API worker.
    """
    global _last_lightweight_refresh, _last_feed_update, _persisted_signals_updated_at

    await _hydrate_signals_cache_from_db()

    try:
        await asyncio.to_thread(_sync_cached_engines_from_db, force=True)
    except Exception as exc:
        logger.debug("[LightweightSync] Engine DB sync skipped: %s", exc)

    try:
        from api.feed_client import fetch_feed_snapshot, is_feed_configured

        if is_feed_configured() and TOP_NSE_SYMBOLS:
            snap = await fetch_feed_snapshot(TOP_NSE_SYMBOLS)
            if isinstance(snap, dict) and isinstance(snap.get("quotes"), dict) and snap["quotes"]:
                now_utc = datetime.now(timezone.utc)
                _last_feed_update = datetime.now(timezone.utc)
                quotes = snap["quotes"]
                if _persisted_signals_snapshot:
                    for sig in _persisted_signals_snapshot:
                        if not isinstance(sig, dict):
                            continue
                        sym = str(sig.get("symbol") or "").upper().replace(".NS", "")
                        q = quotes.get(sym)
                        if not isinstance(q, dict) or not q.get("lp"):
                            continue
                        lp = float(q["lp"])
                        if lp > 0:
                            sig["close"] = round(lp, 2)
                            sig["ltp"] = round(lp, 2)
                            prev_c = q.get("prev_close")
                            if prev_c and float(prev_c) > 0:
                                sig["prev_close"] = round(float(prev_c), 2)
                                sig["change_pct"] = round(((lp - float(prev_c)) / float(prev_c)) * 100.0, 2)
                            vol_q = q.get("volume") or q.get("v")
                            if vol_q is not None:
                                try:
                                    if float(vol_q) > 0:
                                        sig["volume"] = float(vol_q)
                                except (TypeError, ValueError):
                                    pass
                    _persisted_signals_updated_at = now_utc.isoformat()
    except Exception as exc:
        logger.debug("[LightweightSync] Box C overlay skipped: %s", exc)

    if _persisted_signals_snapshot or not _movers_cache.get("gainers"):
        _refresh_movers_cache()

    try:
        from utils.memory_profiler import get_process_rss_mb

        rss = get_process_rss_mb(collect_gc=False)
        if rss is not None and rss >= 420.0:
            _force_free_memory()
    except Exception:
        pass

    _last_lightweight_refresh = datetime.now()


async def _refresh_lightweight_state() -> None:
    """Single-flight wrapper for lightweight Box A state sync (min 45s cooldown)."""
    global _lightweight_task
    now = datetime.now()
    if _last_lightweight_refresh != datetime.min and (now - _last_lightweight_refresh).total_seconds() < 45.0:
        return

    async with _get_lightweight_task_lock():
        if _lightweight_task is not None and not _lightweight_task.done():
            task = _lightweight_task
        else:
            task = asyncio.create_task(_refresh_lightweight_state_inner())
            _lightweight_task = task

    return await asyncio.shield(task)


async def _refresh_market_data():
    """
    Single-flight entrypoint for market data refresh.
    If a refresh cycle is already in-flight, reuses that task to avoid thundering-herd duplicate downloads.
    Enforces a 60-second minimum interval guard to eliminate redundant polling loops.
    """
    global _refresh_task, _last_refresh
    now = datetime.now(timezone.utc)
    if _last_refresh != datetime.min and (now - _last_refresh).total_seconds() < 60.0:
        logger.debug("[SingleFlight] Min interval guard: %.1fs since last refresh (min 60s required)", (now - _last_refresh).total_seconds())
        return

    async with _get_refresh_task_lock():
        if _refresh_task is not None and not _refresh_task.done():
            logger.info("[SingleFlight] Reusing existing in-flight market refresh task")
            task = _refresh_task
        else:
            task = asyncio.create_task(_refresh_market_data_inner())
            _refresh_task = task

    return await asyncio.shield(task)


async def _refresh_market_data_inner():
    """
    Fetch real market data from yFinance/Binance and generate signals.

    Concurrent NSE symbol fetching via semaphore-gated asyncio.gather
    (max 5 concurrent yfinance calls) to keep startup fast even with 50 symbols.
    HTF (1d) trend propagated to 5m data.

    Protected by _refresh_lock so that concurrent callers (background task +
    manual /api/refresh) never produce a partial/interleaved cache snapshot.
    """
    global _last_refresh, _last_feed_update, _persisted_signals_snapshot, _persisted_signals_updated_at
    async with _get_refresh_lock():
        from utils.profiler import PerfTracker
        from agents.execution.market_control import is_crypto_forex_enabled, is_market_enabled

        refresh_tracker = PerfTracker("market_refresh", slow_threshold_ms=3000.0)
        nse_on = is_market_enabled("NSE")
        crypto_on = is_crypto_forex_enabled() and is_market_enabled("CRYPTO")

        # ── V2: Fast Vectorized Batch Download via MarketDataRouter ──
        if nse_on:
            try:
                from data.router import get_default_router
                router = get_default_router()
                nse_scan_symbols = get_dynamic_priority_symbols(TOP_NSE_SYMBOLS)
                t_batch = time.perf_counter()
                dfs_5m = await router.get_batch_ohlcv(nse_scan_symbols, period="5d", interval="5m")

                # Cache HTF daily bars — they barely change intraday; re-download every 6h max
                now_perf = time.perf_counter()
                if (now_perf - _htf_daily_cache["ts"] > _HTF_CACHE_TTL_SECONDS) or not _htf_daily_cache["dfs"]:
                    dfs_1d = await router.get_batch_ohlcv(nse_scan_symbols, period="2y", interval="1d")
                    _htf_daily_cache["dfs"] = dfs_1d
                    _htf_daily_cache["ts"] = now_perf
                    logger.info("[HTF Cache] Refreshed 1d daily candles for %d symbols", len(dfs_1d))
                else:
                    dfs_1d = _htf_daily_cache["dfs"]
                    logger.debug(
                        "[HTF Cache] Reusing cached 1d daily candles (%d symbols, age=%.0fs)",
                        len(dfs_1d),
                        now_perf - _htf_daily_cache["ts"],
                    )

                elapsed_batch = time.perf_counter() - t_batch
                refresh_tracker.record("batch_ohlcv", elapsed_batch * 1000.0)
                logger.info(
                    "[V2 Router] Batch download completed in %.2fs (5m: %d symbols, 1d: %d symbols)",
                    elapsed_batch,
                    len(dfs_5m),
                    len(dfs_1d),
                )
            except Exception as router_exc:
                logger.warning("[V2 Router] Batch download error, falling back to per-symbol: %s", router_exc)
                nse_scan_symbols = get_dynamic_priority_symbols(TOP_NSE_SYMBOLS)
                dfs_5m = {}
                dfs_1d = {}

            # ── Concurrent NSE symbol processing (with per-symbol timeout) ──
            sem = asyncio.Semaphore(MAX_NSE_CONCURRENCY)
            nse_tasks = [
                _fetch_nse_symbol_safe(
                    name,
                    sem,
                    preloaded_df=dfs_5m.get(name),
                    preloaded_htf_df=dfs_1d.get(name),
                )
                for name in nse_scan_symbols
            ]
            await asyncio.gather(*nse_tasks)
        else:
            logger.debug("[MARKET_CONTROL] NSE refresh skipped (disabled in Admin Market Focus)")

        # ── Fetch crypto data concurrently (CCXT with Yahoo fallback) ──
        if crypto_on:
            crypto_symbols_to_fetch = settings.CRYPTO_SYMBOLS
        else:
            crypto_symbols_to_fetch = []
            logger.debug("[MARKET_CONTROL] Crypto refresh skipped (disabled in Admin / Section 6A policy)")

        try:
            from agents.data_ingestion.binance_fetcher import fetch_historical

            crypto_sem = asyncio.Semaphore(3)

            async def _process_crypto_symbol(symbol: str) -> None:
                async with crypto_sem:
                    try:
                        df = await asyncio.wait_for(
                            asyncio.to_thread(fetch_historical, symbol, "1h", 7),
                            timeout=12.0,
                        )
                        if df is None or df.empty:
                            return

                        # Data validation
                        df, report = await asyncio.to_thread(
                            validate_ohlcv, df, symbol, "1h"
                        )
                        _data_quality_cache[symbol] = report.quality_pct
                        if not report.is_safe:
                            logger.warning(
                                "Skipping %s: data quality too low (%.1f%%)",
                                symbol,
                                report.quality_pct,
                            )
                            return

                        df = await asyncio.to_thread(calculate_indicators, df)

                        htf_df = await asyncio.wait_for(
                            asyncio.to_thread(fetch_historical, symbol, "1d", 60),
                            timeout=10.0,
                        )
                        if htf_df is not None and not htf_df.empty and len(htf_df) >= 20:
                            htf_df = await asyncio.to_thread(calculate_indicators, htf_df)
                            htf_df = await asyncio.to_thread(classify_trend, htf_df)
                            df = await asyncio.to_thread(propagate_trend_to_ltf, df, htf_df)
                        else:
                            df = await asyncio.to_thread(classify_trend, df)

                        # ── A1: MTF confluence — fetch 4h trend independently.
                        try:
                            mtf_bars = max(
                                60, int(getattr(settings, "CRYPTO_MTF_4H_BARS", 200) or 200)
                            )
                            days_for_4h = max(15, mtf_bars // 6 + 2)  # 6 × 4h bars per day
                            htf4_df = await asyncio.wait_for(
                                asyncio.to_thread(fetch_historical, symbol, "4h", days_for_4h),
                                timeout=10.0,
                            )
                            if (
                                htf4_df is not None
                                and not htf4_df.empty
                                and len(htf4_df) >= 50
                            ):
                                htf4_df = await asyncio.to_thread(calculate_indicators, htf4_df)
                                htf4_df = await asyncio.to_thread(classify_trend, htf4_df)
                                trend_col = htf4_df.get("htf_trend")
                                if trend_col is not None and len(trend_col) > 0:
                                    last_trend = (
                                        str(trend_col.iloc[-1] or "").upper() or None
                                    )
                                    _crypto_htf4_trend[symbol] = last_trend
                                else:
                                    _crypto_htf4_trend[symbol] = None
                            else:
                                _crypto_htf4_trend[symbol] = None
                        except Exception as exc:
                            logger.debug("4h MTF fetch failed for %s: %s", symbol, exc)
                            _crypto_htf4_trend[symbol] = None

                        raw_regime = await asyncio.to_thread(detect_regime, df)
                        regime = _stable_regime(symbol, raw_regime)
                        _regime_cache[symbol] = regime.value
                        ai_conf_crypto = await asyncio.to_thread(predict_batch, df)
                        df = await asyncio.to_thread(
                            generate_signals,
                            df,
                            ai_confidence=ai_conf_crypto,
                            regime=regime,
                            symbol=symbol,
                        )
                        _market_data[symbol] = df
                        _signal_cache[symbol] = df
                        _last_feed_update = datetime.now(timezone.utc)

                        await asyncio.to_thread(_fire_telegram_signal, symbol, df)

                    except Exception as e:
                        logger.error("Failed to fetch %s: %s", symbol, e)

            # Bound concurrent crypto fetches to stay within Render Free 512MB RAM
            await asyncio.gather(
                *[_process_crypto_symbol(s) for s in crypto_symbols_to_fetch],
                return_exceptions=True
            )
        except ImportError:
            logger.warning("CCXT not available for crypto data")

        # ── Phase 6: Refresh futures context (advisory) ──────────
        if crypto_symbols_to_fetch:
            await _refresh_crypto_futures_context()

        # ── Fetch daily data for swing/breakout scanners (Asynchronous Background Task) ──
        # Offload 41-symbol 1y downloads & swing scan so intraday refresh completes in <5s.
        try:
            async def _bg_swing_update():
                try:
                    daily_sem = asyncio.Semaphore(2)
                    async def _fetch_daily(name: str):
                        async with daily_sem:
                            try:
                                df = await asyncio.wait_for(
                                    asyncio.to_thread(fetch_ohlcv, name, "1y", "1d"),
                                    timeout=15.0,
                                )
                                if df is not None and not df.empty and len(df) >= 30:
                                    df = await asyncio.to_thread(calculate_indicators, df)
                                    _daily_data_cache[name] = df
                            except Exception:
                                pass
                    _sw_list = _build_swing_symbol_universe(get_dynamic_priority_symbols(TOP_NSE_SYMBOLS))
                    await asyncio.gather(*[_fetch_daily(n) for n in _sw_list], return_exceptions=True)
                    logger.info(
                        "Daily data fetched: %d symbols for swing scanner (watchlist=%d).",
                        len(_daily_data_cache),
                        len(_sw_list),
                    )
                    await _recompute_swing_cache(timeout_sec=90.0)
                except Exception as exc:
                    logger.debug("Background swing update failed: %s", exc)

            if nse_on and (len(_daily_data_cache) == 0 or not _swing_cache.get("setups")):
                asyncio.create_task(_bg_swing_update())
        except Exception as e:
            logger.error("Daily data batch task dispatch failed: %s", e)

        # Precompute dashboard snapshots from latest cache state
        if nse_on:
            try:
                _refresh_movers_cache()
                _compute_market_mood()
                await asyncio.to_thread(_compute_overview_intelligence, True)
            except Exception as e:
                logger.debug("Dashboard precompute failed: %s", e)

        # Persist latest signals snapshot to DB for instant cold-boot recovery
        try:
            current_signals = []
            for sym in list(_signal_cache.keys()):
                sig = _get_signal_for_symbol(sym)
                if sig:
                    current_signals.append(sig)
            if current_signals:
                if len(current_signals) >= 10:
                    _persisted_signals_snapshot = current_signals
                elif _persisted_signals_snapshot:
                    existing_map = {s["symbol"].upper().replace(".NS", ""): s for s in _persisted_signals_snapshot if isinstance(s, dict) and s.get("symbol")}
                    for s in current_signals:
                        if isinstance(s, dict) and s.get("symbol"):
                            existing_map[s["symbol"].upper().replace(".NS", "")] = s
                    _persisted_signals_snapshot = list(existing_map.values())
                else:
                    _persisted_signals_snapshot = current_signals

                _persisted_signals_updated_at = datetime.now(timezone.utc).isoformat()
                if len(_persisted_signals_snapshot) >= 10:
                    from db.runtime_state import set_runtime_state
                    await asyncio.to_thread(
                        set_runtime_state,
                        "latest_signals_snapshot",
                        {
                            "signals": _persisted_signals_snapshot,
                            "updated_at": _persisted_signals_updated_at,
                        },
                    )
                    await asyncio.to_thread(
                        set_runtime_state,
                        "latest_signals:v1",
                        {
                            "version": int(datetime.now().timestamp() * 1000),
                            "timestamp": _persisted_signals_updated_at,
                            "count": len(_persisted_signals_snapshot),
                            "signals": _persisted_signals_snapshot,
                        },
                    )
                    logger.debug("Persisted %d signals to DB runtime snapshot", len(_persisted_signals_snapshot))
        except Exception as e:
            logger.debug("Persisting signals snapshot failed: %s", e)

        # ── Autonomous Paper Execution & Trade Management ──
        try:
            from agents.execution.autonomous_daemon import get_autonomous_daemon
            daemon = get_autonomous_daemon()
            engine = _get_engine()

            prices = {}
            for sym, d in _market_data.items():
                if isinstance(d, pd.DataFrame) and not d.empty:
                    last_row = d.iloc[-1]
                    prices[sym] = {
                        "high": float(last_row.get("high", last_row["close"])),
                        "low": float(last_row.get("low", last_row["close"])),
                        "close": float(last_row["close"]),
                        "atr": float(last_row.get("ATR_14", 0.0)),
                    }
                elif isinstance(d, dict) and "close" in d:
                    prices[sym] = {
                        "high": float(d.get("high", d["close"])),
                        "low": float(d.get("low", d["close"])),
                        "close": float(d["close"]),
                        "atr": float(d.get("atr", 0.0)),
                    }

            # Ensure every open trade symbol has live prices (priority resolution)
            from agents.execution.currency import resolve_instrument_identity
            from agents.execution.paper_trading import fetch_crypto_completed_bars

            for t in list(engine.open_trades):
                if t.symbol not in prices:
                    try:
                        asset_class, _, _ = resolve_instrument_identity(t.symbol)
                        if asset_class == "CRYPTO":
                            cbars = await asyncio.wait_for(
                                asyncio.to_thread(fetch_crypto_completed_bars, t.symbol, "1h", 2),
                                timeout=5.0,
                            )
                            if cbars:
                                lr = cbars[-1]
                                prices[t.symbol] = {
                                    "open": float(lr["open"]),
                                    "high": float(lr["high"]),
                                    "low": float(lr["low"]),
                                    "close": float(lr["close"]),
                                    "timestamp": str(lr["timestamp"]),
                                    "atr": 0.0,
                                }
                        elif asset_class == "FOREX":
                            continue
                        else:
                            from agents.market_intelligence.nse_fetcher import fetch_ohlcv
                            edf = await asyncio.wait_for(
                                asyncio.to_thread(fetch_ohlcv, t.symbol, "5d", "1d"),
                                timeout=5.0,
                            )
                            if edf is not None and not edf.empty:
                                lr = edf.iloc[-1]
                                prices[t.symbol] = {
                                    "high": float(lr["high"]),
                                    "low": float(lr["low"]),
                                    "close": float(lr["close"]),
                                    "atr": 0.0,
                                }
                    except Exception as p_err:
                        logger.debug("Open trade priority fetch failed for %s: %s", t.symbol, p_err)

            atr_lookup = {sym: p.get("atr", 0.0) for sym, p in prices.items()}

            # 1. Manage open positions (SL/TP, Trailing stops, 15:15 IST EOD Square-off)
            await asyncio.to_thread(daemon.manage_open_trades, engine, prices, atr_lookup)

            # 2. Check and auto-execute top qualified setups
            if current_signals:
                await asyncio.to_thread(daemon.evaluate_signals, current_signals, prices, engine)

            # 3. Check for 15:45 IST Daily Self-Learning Review
            await asyncio.to_thread(daemon.check_daily_eod_review)

        except Exception as auto_err:
            logger.debug("[Service] Autonomous daemon cycle skipped: %s", auto_err)

        # ── Data Brain V3 context population (NSE only) ───────────────────
        if nse_on:
            try:
                import yfinance as yf
                vix_df = await asyncio.wait_for(
                    asyncio.to_thread(
                        yf.download, "^INDIAVIX", period="5d", interval="1d", progress=False
                    ),
                    timeout=8.0,
                )
                if vix_df is not None and not vix_df.empty:
                    # Handle MultiIndex columns returned by modern yfinance
                    close_series = vix_df["Close"] if "Close" in vix_df else None
                    if close_series is not None:
                        if isinstance(close_series, pd.DataFrame):
                            close_series = close_series.iloc[:, 0]
                        elif hasattr(close_series, "squeeze"):
                            close_series = close_series.squeeze()
                        close_series = close_series.dropna()
                        if len(close_series) >= 2:
                            last_val = float(close_series.iloc[-1])
                            prev_val = float(close_series.iloc[-2])
                            chg_pct = round(((last_val - prev_val) / prev_val) * 100.0, 2) if prev_val > 0 else 0.0
                            _vix_context.update(
                                last=round(last_val, 2),
                                prev=round(prev_val, 2),
                                change_pct=chg_pct,
                                status="ok",
                                updated_at=datetime.now(timezone.utc).isoformat(),
                            )
                        else:
                            _vix_context.update(status="unavailable", reason="insufficient VIX rows")
                    else:
                        _vix_context.update(status="unavailable", reason="no Close column in VIX data")
                else:
                    _vix_context.update(status="unavailable", reason="no VIX data returned")
            except Exception as vix_exc:
                logger.debug("VIX context fetch failed: %s", vix_exc)
                _vix_context.update(status="unavailable", reason=str(vix_exc)[:100])

            try:
                from agents.market_intelligence.market_data import fetch_fii_dii_flow
                flow = await asyncio.wait_for(
                    asyncio.to_thread(fetch_fii_dii_flow),
                    timeout=8.0,
                )
                if flow:
                    _flow_context.update(flow)
                    _flow_context["status"] = "ok"
                else:
                    _flow_context.update(status="unavailable", reason="empty response from NSE")
            except Exception as flow_exc:
                logger.debug("FII/DII flow fetch failed: %s", flow_exc)
                _flow_context.update(status="unavailable", reason=str(flow_exc)[:100])

            global _derivatives_context
            try:
                from agents.data_ingestion.derivatives_oi import get_derivatives_intelligence
                oi = await asyncio.wait_for(get_derivatives_intelligence("NIFTY"), timeout=10.0)
                if isinstance(oi, dict) and oi.get("status") == "ok":
                    _derivatives_context.clear()
                    _derivatives_context.update(oi)
                else:
                    _derivatives_context.update(status="unavailable", reason=str(oi.get("reason", "oi fetch empty"))[:100])
            except Exception as oi_exc:
                logger.debug("Derivatives OI fetch failed: %s", oi_exc)
                _derivatives_context.update(status="unavailable", reason=str(oi_exc)[:100])

            try:
                adv = decl = 0
                for sym_name, df_sym in _market_data.items():
                    if df_sym is None or len(df_sym) < 2:
                        continue
                    last_close = float(df_sym["close"].iloc[-1]) if "close" in df_sym else None
                    prev_close = float(df_sym["close"].iloc[-2]) if "close" in df_sym and len(df_sym) >= 2 else None
                    if last_close is not None and prev_close is not None:
                        if last_close > prev_close:
                            adv += 1
                        else:
                            decl += 1
                _breadth_context.update(
                    advances=adv,
                    declines=decl,
                    total=adv + decl,
                    status="ok" if (adv + decl) > 0 else "unavailable",
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as breadth_exc:
                logger.debug("Market breadth calculation failed: %s", breadth_exc)
                _breadth_context.update(status="unavailable", reason=str(breadth_exc)[:100])

            # Persist updated Data Brain V3 context snapshot for instant cold-boot hydration
            try:
                from db.runtime_state import set_runtime_state
                await asyncio.to_thread(
                    set_runtime_state,
                    "data_brain_v3_context:v1",
                    {
                        "vix": dict(_vix_context),
                        "flow": dict(_flow_context),
                        "derivatives": dict(_derivatives_context),
                        "breadth": dict(_breadth_context),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except Exception as persist_exc:
                logger.debug("Failed to persist data brain v3 context: %s", persist_exc)

        _last_refresh = datetime.now(timezone.utc)
        refresh_tracker.set_meta("nse_loaded", len(TOP_NSE_SYMBOLS))
        refresh_tracker.set_meta("total_symbols", len(_market_data))
        refresh_tracker.finish()
        logger.info("Market data refreshed: %d symbols loaded", len(_market_data))

        # Force garbage collection and Linux malloc_trim to keep Render free tier memory footprint strictly under 350 MB
        _force_free_memory()


# ── API Endpoints ────────────────────────────────────────


def _clean_trend(raw) -> str:
    """Return plain string trend value, stripping any enum class prefix."""
    s = str(raw) if raw is not None else "NEUTRAL"
    return s.split(".")[-1] if "." in s else s


def _cap_confidence(raw) -> float:
    """Cap displayed confidence to a realistic ceiling for UX credibility."""
    try:
        return round(max(0.0, min(float(raw), 85.0)), 0)
    except Exception:
        return 0.0


def _signal_age_minutes(ts) -> float:
    try:
        if ts is None:
            return 999.0
        dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt)
        from zoneinfo import ZoneInfo
        ist_tz = ZoneInfo("Asia/Kolkata")
        now = datetime.now(ist_tz)
        if getattr(dt, "tzinfo", None) is None:
            dt = dt.replace(tzinfo=ist_tz)
        else:
            dt = dt.astimezone(ist_tz)
        return max((now - dt).total_seconds() / 60.0, 0.0)
    except Exception:
        return 999.0


def _stale_threshold_minutes(symbol: str) -> float:
    # Crypto runs 24/7, so allow up to 60 minutes. NSE intraday signals are stricter.
    return 60.0 if "/" in str(symbol) else 30.0


def _get_news_spike_warning(symbol: str, *, cache_only: bool = True) -> str | None:
    """Return NEWS_SPIKE warning using cached ContextFetcher snapshot by default (zero blocking HTTP)."""
    try:
        from agents.data_ingestion.context_fetcher import build_context_fetcher
        cf = build_context_fetcher()
        snap = cf.get_cached_snapshot_only(symbol) if cache_only else cf.get_snapshot_sync(symbol)
        if snap and getattr(snap, "news_volume_spike", False):
            return "NEWS_SPIKE - verify before trusting signal"
    except Exception:
        pass
    return None


def _get_effective_days_to_event(symbol: str, last_signal: Any, *, cache_only: bool = True) -> int:
    """Resolve corporate event countdown, falling back to cached/live calendar lookup if unset (99)."""
    try:
        if last_signal is None:
            raw_val = 99
        elif hasattr(last_signal, "get"):
            raw_val = last_signal.get("days_to_next_event", 99)
        else:
            raw_val = getattr(last_signal, "days_to_next_event", 99)
    except Exception:
        raw_val = 99
    try:
        d = int(raw_val) if raw_val is not None and pd.notna(raw_val) else 99
    except (TypeError, ValueError):
        d = 99
    if d == 99 and "/" not in str(symbol):
        try:
            from agents.data_ingestion.corporate_events import (
                get_cached_days_to_next_event,
                get_symbol_days_to_next_event,
            )
            val = get_cached_days_to_next_event(symbol) if cache_only else get_symbol_days_to_next_event(symbol)
            if val is not None:
                d = int(val)
        except Exception:
            pass
    return d


def enrich_signal_context_fields(signal: dict, *, cache_only: bool = True) -> dict:
    """Backfill cached corporate-event countdown and news-spike provenance onto persisted signals."""
    if not isinstance(signal, dict):
        return signal
    sym = str(signal.get("symbol") or "").strip().upper().replace(".NS", "")
    if not sym:
        return signal
    out = dict(signal)
    if out.get("days_to_next_event") in (None, 99):
        out["days_to_next_event"] = _get_effective_days_to_event(sym, out, cache_only=cache_only)
    if not out.get("context_warning"):
        warn = _get_news_spike_warning(sym, cache_only=cache_only)
        if warn:
            out["context_warning"] = warn
    return out


def _get_previous_daily_close(symbol: str, today_date: date) -> float | None:
    """Find the previous completed session's daily closing price strictly dated before today."""
    try:
        # 1. Search in cached HTF daily bars
        df_daily = _htf_daily_cache.get("dfs", {}).get(symbol)
        if df_daily is None or df_daily.empty:
            df_daily = _daily_data_cache.get(symbol)

        if df_daily is not None and not df_daily.empty:
            ts_col = "timestamp" if "timestamp" in df_daily.columns else ("Date" if "Date" in df_daily.columns else None)
            if ts_col:
                d_series = pd.to_datetime(df_daily[ts_col], errors="coerce").dt.date
                past_daily = df_daily[d_series < today_date]
                if not past_daily.empty and "close" in past_daily.columns:
                    c = past_daily.iloc[-1]["close"]
                    if pd.notna(c) and float(c) > 0:
                        return float(c)

        # 2. Fallback: Search in 5m intraday DataFrame in _market_data / _signal_cache
        df_5m = _market_data.get(symbol)
        if df_5m is None or df_5m.empty:
            df_5m = _signal_cache.get(symbol)
        if df_5m is not None and not df_5m.empty and "timestamp" in df_5m.columns and "close" in df_5m.columns:
            d_series_5m = pd.to_datetime(df_5m["timestamp"], errors="coerce").dt.date
            past_5m = df_5m[d_series_5m < today_date]
            if not past_5m.empty:
                c = past_5m.iloc[-1]["close"]
                if pd.notna(c) and float(c) > 0:
                    return float(c)
    except Exception as exc:
        logger.debug("Failed to get previous daily close for %s: %s", symbol, exc)
    return None


def _get_signal_for_symbol(symbol: str, mood: dict | None = None) -> dict:
    """Extract the latest signal data for a symbol (shared helper)."""
    if symbol not in _signal_cache:
        return None

    df = _signal_cache[symbol]
    last = df.iloc[-1]

    from zoneinfo import ZoneInfo
    ist_tz = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(ist_tz)
    today_date = now_ist.date()

    # Always use current-bar values for these live fields
    c_raw = float(last["close"])
    prec_close = price_decimals(c_raw)
    current_close = round(c_raw, prec_close)

    # Truthful Day Change: (current_close - prev_close) / prev_close * 100
    prev_close = _get_previous_daily_close(symbol, today_date)
    if prev_close and prev_close > 0:
        day_chg_pct = round(((current_close - prev_close) / prev_close) * 100.0, 2)
    else:
        day_chg_pct = 0.0

    current_rsi = (
        round(float(last["RSI_14"]), 1) if pd.notna(last.get("RSI_14")) else None
    )
    current_trend = _clean_trend(last.get("htf_trend", "NEUTRAL"))
    current_regime = _regime_cache.get(symbol, "RANGING")
    ts_val = last.get("timestamp")
    current_ts = ts_val.isoformat() if hasattr(ts_val, "isoformat") else (str(ts_val) if ts_val is not None else None)
    current_conf = _cap_confidence(last.get("confidence", last.get("ai_confidence", 0)))
    current_age_min = _signal_age_minutes(ts_val)
    stale_threshold_min = _stale_threshold_minutes(symbol)

    # Session-isolated signal lookup:
    # Active intraday signals during a live session must strictly come from TODAY'S bars.
    # When no bars exist for today (weekend / holiday / test fixtures), evaluate recent window.
    ts_series = pd.to_datetime(df["timestamp"], errors="coerce") if "timestamp" in df.columns else pd.Series(dtype="datetime64[ns]")
    today_mask = ts_series.dt.date == today_date if not ts_series.empty else pd.Series([False] * len(df))

    if today_mask.any():
        today_bars = df[today_mask]
        signals = today_bars[today_bars["signal"] != "HOLD"] if "signal" in today_bars.columns else pd.DataFrame()
    else:
        recent = df.tail(100)
        signals = recent[recent["signal"] != "HOLD"] if "signal" in recent.columns else pd.DataFrame()

    if signals.empty:
        local_trend = "NEUTRAL"
        if pd.notna(last.get("EMA_20")) and pd.notna(last.get("EMA_50")):
            local_trend = "BULLISH" if float(last["EMA_20"]) >= float(last["EMA_50"]) else "BEARISH"

        days_to_ev = _get_effective_days_to_event(symbol, None, cache_only=True)
        news_warning = _get_news_spike_warning(symbol, cache_only=True)

        return {
            "symbol": symbol,
            "signal": "HOLD",
            "direction": "HOLD",
            "signal_status": "NO_SIGNAL",
            "actionable": False,
            "signal_age_minutes": round(current_age_min, 1) if current_age_min is not None else None,
            "entry_distance_pct": 0.0,
            "entry_crossed": False,
            "chase_risk": False,
            "confluence_penalties": [],
            "confluence_score": 0,
            "confluence_factors": [],
            "local_trend": local_trend,
            "current_bar_signal": "HOLD",
            "confidence": 0.0,
            "ai_confidence": 0.0,
            "quant_score": 0.0,
            "entry": current_close,
            "close": current_close,
            "change_pct": day_chg_pct,
            "stop_loss": None,
            "target": None,
            "levels_source": "UNAVAILABLE",
            "rsi": current_rsi,
            "trend": current_trend,
            "regime": current_regime,
            "timestamp": current_ts,
            "stale": current_age_min > stale_threshold_min,
            "stale_minutes": round(current_age_min, 1),
            "context_score": 0.0,
            "context_adjusted": False,
            "context_warning": news_warning,
            "event_risk_active": False,
            "days_to_next_event": days_to_ev,
            "news_sentiment_24hr": 0.0,
            "news_sentiment_7d": 0.0,
            "drift_z_score": 0.0,
            "drift_detected": False,
            "drift_feature": "",
            "drift_adjusted": False,
        }

    last_signal = signals.iloc[-1]
    signal_age_min = _signal_age_minutes(last_signal.get("timestamp"))
    stale = signal_age_min > stale_threshold_min

    # Pull live indicator values from current bar (last row of df)
    def _safe_float(row, col):
        v = row.get(col)
        return round(float(v), 4) if v is not None and pd.notna(v) else None

    def _safe_int(row, col, default=0):
        v = row.get(col)
        return int(v) if v is not None and pd.notna(v) else default

    issuance_rsi = _safe_float(last_signal, "RSI_14") or current_rsi
    issuance_macd = _safe_float(last_signal, "MACD_hist")

    # Quality info from the signal bar
    quality_score = _safe_int(last_signal, "quality_score", 0)
    quality_grade = str(last_signal.get("quality_grade", "D") or "D")
    quality_breakdown_raw = last_signal.get("quality_breakdown", "{}")
    try:
        quality_breakdown = (
            json.loads(str(quality_breakdown_raw)) if quality_breakdown_raw else {}
        )
    except Exception:
        quality_breakdown = {}
    quality_hard_gate = str(last_signal.get("quality_hard_gate", "") or "")
    signal_conflict = str(last_signal.get("signal_conflict", "") or "")
    conflict_payload = last_signal.get("conflict")
    if not isinstance(conflict_payload, dict):
        conflict_payload = {
            "has_conflict": bool(signal_conflict),
            "severity": "warn" if signal_conflict else "none",
            "reasons": [signal_conflict] if signal_conflict else [],
            "confidence_penalty": 15 if signal_conflict else 0,
        }

    # Determine underlying direction for SKIP signals
    sig_label = str(last_signal["signal"])
    raw_dir = str(last_signal.get("_raw_direction", sig_label))

    raw_close = float(last_signal["close"])
    precision = price_decimals(raw_close)

    # Entry price = signal bar's close with asset-magnitude-aware precision
    entry_price = round(raw_close, precision)

    # SL/Target from signal bar — validate they make sense relative to entry
    sl_raw = last_signal.get("stop_loss")
    tp_raw = last_signal.get("target")
    sl = round(float(sl_raw), precision) if pd.notna(sl_raw) else None
    tp = round(float(tp_raw), precision) if pd.notna(tp_raw) else None

    levels_source = "ENGINE"
    # Sanity check: SL must be on the correct side of entry
    effective_dir = sig_label if sig_label in ("LONG", "SHORT") else raw_dir
    if sl is not None and effective_dir == "LONG" and sl >= entry_price:
        # SL above entry for LONG = wrong, recalculate using structural levels & ATR
        atr_val = _safe_float(last, f"ATR_{settings.ATR_PERIOD}")
        if atr_val:
            sl = round(entry_price - atr_val * settings.ATR_SL_MULTIPLIER, precision)
            res = _safe_float(last, "resistance")
            if res and res > entry_price + 0.5 * atr_val:
                tp_val = min(res, entry_price + 2.5 * atr_val)
                tp_val = max(tp_val, entry_price + 1.25 * atr_val)
            else:
                tp_val = entry_price + 2.15 * atr_val
            tp = round(tp_val, precision)
            levels_source = "RECOMPUTED_ATR"
    elif sl is not None and effective_dir == "SHORT" and sl <= entry_price:
        atr_val = _safe_float(last, f"ATR_{settings.ATR_PERIOD}")
        if atr_val:
            sl = round(entry_price + atr_val * settings.ATR_SL_MULTIPLIER, precision)
            sup = _safe_float(last, "support")
            if sup and 0 < sup < entry_price - 0.5 * atr_val:
                tp_val = max(sup, entry_price - 2.5 * atr_val)
                tp_val = min(tp_val, entry_price - 1.25 * atr_val)
            else:
                tp_val = entry_price - 2.15 * atr_val
            tp = round(tp_val, precision)
            levels_source = "RECOMPUTED_ATR"

    # Degenerate level guard: reject identical levels after rounding
    if sl is not None and sl == entry_price:
        sl = None
        levels_source = "UNAVAILABLE"
    if tp is not None and tp == entry_price:
        tp = None
        levels_source = "UNAVAILABLE"
    if sl is None and tp is None:
        levels_source = "UNAVAILABLE"

    local_trend = "NEUTRAL"
    if pd.notna(last.get("EMA_20")) and pd.notna(last.get("EMA_50")):
        e20 = float(last["EMA_20"])
        e50 = float(last["EMA_50"])
        c = float(last["close"])
        if e20 > e50 and c >= e20:
            local_trend = "BULLISH"
        elif e20 < e50 and c <= e20:
            local_trend = "BEARISH"
        elif e20 > e50:
            local_trend = "BULLISH"
        else:
            local_trend = "BEARISH"
    else:
        local_trend = current_trend

    from api.data_honesty import entry_distance_pct, confluence_penalties
    entry_dist = entry_distance_pct(entry_price, current_close)
    is_long_dir = effective_dir in ("LONG", "BUY")
    is_short_dir = effective_dir in ("SHORT", "SELL")
    entry_crossed = (is_long_dir and entry_dist > 0.25) or (is_short_dir and entry_dist < -0.25)
    chase_risk = entry_crossed

    # Determine trade status relative to current price.
    # Note: If entry was never crossed/triggered, price breaching SL or TP is INVALIDATED, not STOPPED_OUT.
    signal_status = "ACTIVE"
    if tp is not None and effective_dir == "LONG" and current_close >= tp:
        signal_status = "TARGET_HIT" if entry_crossed else "INVALIDATED"
    elif tp is not None and effective_dir == "SHORT" and current_close <= tp:
        signal_status = "TARGET_HIT" if entry_crossed else "INVALIDATED"
    elif sl is not None and effective_dir == "LONG" and current_close <= sl:
        signal_status = "STOPPED_OUT" if entry_crossed else "INVALIDATED"
    elif sl is not None and effective_dir == "SHORT" and current_close >= sl:
        signal_status = "STOPPED_OUT" if entry_crossed else "INVALIDATED"
    elif stale:
        signal_status = "STALE"

    is_terminal = signal_status in ("STOPPED_OUT", "TARGET_HIT", "INVALIDATED", "CANCELLED", "STALE")

    vwap_val = _safe_float(last, "VWAP")
    atr_val = _safe_float(last, f"ATR_{settings.ATR_PERIOD}")

    actionable = bool(
        not stale
        and sig_label in ("LONG", "SHORT")
        and signal_status == "ACTIVE"
        and not quality_hard_gate
        and not entry_crossed
        and levels_source != "UNAVAILABLE"
    )

    if not actionable:
        if signal_status in ("STOPPED_OUT", "TARGET_HIT", "INVALIDATED", "CANCELLED"):
            skip_reason = f"Lifecycle terminal ({signal_status})"
        elif stale:
            skip_reason = f"Signal stale ({round(signal_age_min, 1)}m > {stale_threshold_min}m threshold)"
        elif quality_hard_gate:
            skip_reason = quality_hard_gate
        elif entry_crossed:
            skip_reason = "Entry price already crossed (chase risk)"
        elif levels_source == "UNAVAILABLE":
            skip_reason = "Invalid or unavailable level geometry"
        else:
            skip_reason = quality_hard_gate if sig_label == "SKIP" else "Gated"
    else:
        skip_reason = ""

    # For terminal states, freeze confidence and quality from issuance snapshot.
    # Set active confluence to 0 to reflect that a terminated setup has no live confluence.
    if is_terminal:
        issuance_conf = int(_cap_confidence(last_signal.get("confluence_score", last_signal.get("confidence", 50))))
        display_conf = 0
        display_factors = [f"Terminal ({signal_status}) — Issuance confluence was {issuance_conf}"] if issuance_conf else [f"Lifecycle terminal ({signal_status})"]
        pens = []
    else:
        pens = confluence_penalties(
            signal=effective_dir,
            rsi=current_rsi,
            daily_trend=current_trend,
            close=current_close,
            entry=entry_price,
            vwap=vwap_val,
            atr=atr_val,
        )

        try:
            current_mood_dict = mood if mood is not None else _compute_market_mood()
        except Exception:
            current_mood_dict = {}

        display_conf, display_factors = _confluence_for_setup(
            {
                "signal": sig_label,
                "direction": effective_dir,
                "trend": current_trend,
                "regime": current_regime,
                "context_score": _safe_float(last_signal, "context_score") or 0.0,
                "news_sentiment_24hr": _safe_float(last_signal, "news_sentiment_24hr") or 0.0,
                "drift_detected": bool(last_signal.get("drift_detected", False)),
                "event_risk_active": bool(last_signal.get("event_risk_active", False)),
                "conflict": conflict_payload,
                "rsi": current_rsi,
                "close": current_close,
                "entry": entry_price,
                "vwap": vwap_val,
                "atr": atr_val,
            },
            mood=current_mood_dict,
            for_display=True,
        )

    return {
        "symbol": symbol,
        "signal": sig_label,  # LONG / SHORT / SKIP / HOLD
        "direction": effective_dir,  # Underlying direction for SKIPs
        "signal_status": signal_status,
        "actionable": actionable,
        "signal_age_minutes": round(signal_age_min, 1) if signal_age_min is not None else None,
        "entry_distance_pct": entry_dist,
        "entry_crossed": entry_crossed,
        "chase_risk": chase_risk,
        "confluence_penalties": list(pens),
        "confluence_score": display_conf,
        "confluence_factors": display_factors,
        "local_trend": local_trend,
        "current_bar_signal": str(last.get("signal", "HOLD")),
        "confidence": _cap_confidence(
            last_signal.get("confidence", last_signal.get("ai_confidence", 0))
        ),
        "entry": entry_price,
        "close": current_close,  # always current price
        "change_pct": day_chg_pct,
        "stop_loss": sl,
        "target": tp,
        "levels_source": levels_source,
        "rsi": issuance_rsi if (is_terminal or bool(signal_conflict)) else current_rsi,
        "rsi_basis": "issuance" if (is_terminal or bool(signal_conflict)) else "live",
        "issuance_rsi": issuance_rsi,
        "live_rsi": current_rsi,
        "trend": current_trend,  # always current trend
        "regime": current_regime,
        "timestamp": (
            last_signal["timestamp"].isoformat()
            if hasattr(last_signal.get("timestamp"), "isoformat")
            else str(last_signal.get("timestamp") or datetime.now(timezone.utc).isoformat())
        ),
        "sparkline": [round(float(c), precision) for c in df["close"].tail(20)],
        "stale": stale,
        "stale_minutes": round(signal_age_min, 1),
        # Signal quality
        "quality_score": quality_score,
        "quality_grade": quality_grade,
        "quality_breakdown": quality_breakdown,
        "quality_hard_gate": quality_hard_gate,
        "skip_reason": skip_reason,
        "signal_conflict": signal_conflict,
        "conflict": conflict_payload,
        # Data quality
        "data_quality": round(_data_quality_cache.get(symbol, 100.0), 1),
        # Indicator values for signal card display (issuance-consistent when conflict/terminal exists)
        "macd_hist": issuance_macd if (is_terminal or bool(signal_conflict)) else _safe_float(last, "MACD_hist"),
        "live_macd_hist": _safe_float(last, "MACD_hist"),
        "live_close": current_close,
        "ema_20": _safe_float(last, "EMA_20"),
        "ema_50": _safe_float(last, "EMA_50"),
        "vwap": vwap_val,
        "atr": atr_val,
        # Context layer fields
        "context_score": _safe_float(last_signal, "context_score") or 0.0,
        "context_adjusted": bool(last_signal.get("context_adjusted", False)),
        "context_warning": str(last_signal.get("context_warning") or "") or _get_news_spike_warning(symbol),
        "event_risk_active": bool(last_signal.get("event_risk_active", False)),
        "days_to_next_event": _get_effective_days_to_event(symbol, last_signal),
        "news_sentiment_24hr": _safe_float(last_signal, "news_sentiment_24hr") or 0.0,
        "news_sentiment_7d": _safe_float(last_signal, "news_sentiment_7d") or 0.0,
        # Drift guardrail fields
        "drift_z_score": _safe_float(last_signal, "drift_z_score") or 0.0,
        "drift_detected": bool(last_signal.get("drift_detected", False)),
        "drift_feature": str(last_signal.get("drift_feature") or ""),
        "drift_adjusted": bool(last_signal.get("drift_adjusted", False)),
        # Segregated issuance, live, and lifecycle snapshots
        "signal_snapshot": {
            "direction": effective_dir,
            "entry": entry_price,
            "stop_loss": sl,
            "target": tp,
            "issued_at": (
                last_signal["timestamp"].isoformat()
                if hasattr(last_signal.get("timestamp"), "isoformat")
                else str(last_signal.get("timestamp") or datetime.now(timezone.utc).isoformat())
            ),
            "confidence": _cap_confidence(
                last_signal.get("confidence", last_signal.get("ai_confidence", 0))
            ),
            "quality_score": quality_score,
            "quality_grade": quality_grade,
            "signal_conflict": signal_conflict,
            "levels_source": levels_source,
        },
        "live": {
            "close": current_close,
            "rsi": current_rsi,
            "macd_hist": _safe_float(last, "MACD_hist"),
            "trend": current_trend,
            "local_trend": local_trend,
            "regime": current_regime,
            "vwap": vwap_val,
            "atr": atr_val,
            "as_of": current_ts,
        },
        "lifecycle": {
            "status": signal_status,
            "actionable": actionable,
            "terminal": is_terminal,
            "entry_crossed": entry_crossed,
            "exit_price": current_close if is_terminal else None,
            "stopped_at": current_ts if is_terminal else None,
        },
    }


def _build_market_records(df: pd.DataFrame) -> list[dict]:
    """Convert a market DataFrame to a list of API-friendly record dicts."""
    records = []
    for _, row in df.iterrows():
        c_val = float(row["close"])
        prec = price_decimals(c_val)
        records.append(
            {
                "timestamp": row["timestamp"] if isinstance(row["timestamp"], str) else row["timestamp"].isoformat(),
                "open": round(float(row["open"]), prec),
                "high": round(float(row["high"]), prec),
                "low": round(float(row["low"]), prec),
                "close": round(c_val, prec),
                "volume": round(float(row["volume"]), 0),
                "rsi": round(float(row["RSI_14"]), 1)
                if pd.notna(row.get("RSI_14"))
                else None,
                "ema_20": round(float(row["EMA_20"]), prec)
                if pd.notna(row.get("EMA_20"))
                else None,
                "ema_50": round(float(row["EMA_50"]), prec)
                if pd.notna(row.get("EMA_50"))
                else None,
                "ema_200": round(float(row["EMA_200"]), prec)
                if pd.notna(row.get("EMA_200"))
                else None,
                "vwap": round(float(row["VWAP"]), prec)
                if pd.notna(row.get("VWAP"))
                else None,
                "bb_upper": round(float(row["BB_upper"]), prec)
                if pd.notna(row.get("BB_upper"))
                else None,
                "bb_lower": round(float(row["BB_lower"]), prec)
                if pd.notna(row.get("BB_lower"))
                else None,
                "adx": round(float(row[f"ADX_{settings.ADX_PERIOD}"]), 1)
                if pd.notna(row.get(f"ADX_{settings.ADX_PERIOD}"))
                else None,
                "signal": str(row.get("signal", "HOLD"))
                if "signal" in row.index
                else "HOLD",
            }
        )
    return records


def _compute_gainers_losers_from_persisted_signals(mode: str) -> list[dict]:
    """Compute gainers/losers from hydrated persisted signals / movers snapshot in lightweight mode."""
    from api.feed_client import validate_live_tick

    snap_vols: dict[str, float] = {}
    try:
        from db.runtime_state import get_runtime_state
        mkt_snap = get_runtime_state("latest_market_snapshot")
        if isinstance(mkt_snap, dict) and isinstance(mkt_snap.get("prices"), dict):
            for k_sym, p_info in mkt_snap["prices"].items():
                if isinstance(p_info, dict) and p_info.get("volume"):
                    snap_vols[str(k_sym).upper().replace(".NS", "").strip()] = float(p_info["volume"] or 0.0)
    except Exception:
        pass

    results: list[dict] = []
    seen: set[str] = set()
    for s in _persisted_signals_snapshot or []:
        if not isinstance(s, dict):
            continue
        sym = str(s.get("symbol") or "").upper().replace(".NS", "").strip()
        if not sym or sym in seen or "/" in sym or sym.startswith(("NIFTY", "BANKNIFTY", "SENSEX")):
            continue
        seen.add(sym)
        try:
            close = float(s.get("ltp") or s.get("close") or s.get("entry") or 0.0)
            pct_raw = s.get("change_pct")
            if close <= 0 or pct_raw is None:
                continue
            pct_change = float(pct_raw)
            prev_close = float(s.get("prev_close") or 0.0)
            if prev_close <= 0 and abs(pct_change) < 99.0:
                prev_close = close / (1.0 + (pct_change / 100.0))
            if prev_close > 0 and not validate_live_tick(sym, close, prev_close):
                continue
            if abs(pct_change) > 20.0:
                continue
            vol_val = float(s.get("volume") or snap_vols.get(sym) or 0.0)
            vol_cr = round(vol_val * close / 1e7, 1) if vol_val > 0 else None
            results.append(
                {
                    "symbol": sym,
                    "company": sym,
                    "sector": _get_sector_for_symbol(sym),
                    "ltp": round(close, 2),
                    "pct_change": round(pct_change, 2),
                    "volume_cr": vol_cr,
                    "x_factor": 1.0,
                    "oi_change": None,
                }
            )
        except Exception:
            continue

    if not results:
        try:
            from db.runtime_state import get_runtime_state
            snap = get_runtime_state("movers_snapshot:v1")
            if isinstance(snap, dict):
                key = "gainers" if mode == "gainers" else "losers"
                cached_rows = snap.get(key)
                if isinstance(cached_rows, list) and cached_rows:
                    return list(cached_rows[:20])
        except Exception:
            pass
        return []

    avg_abs = np.mean([abs(r["pct_change"]) for r in results]) or 1.0
    for r in results:
        r["x_factor"] = round(abs(r["pct_change"]) / avg_abs, 2)

    if mode == "gainers":
        results.sort(key=lambda x: x["pct_change"], reverse=True)
        results = [r for r in results if r["pct_change"] > 0]
    else:
        results.sort(key=lambda x: x["pct_change"])
        results = [r for r in results if r["pct_change"] < 0]

    return results[:20]


def _compute_gainers_losers_from_cache(mode: str) -> list[dict]:
    """
    Fallback: compute gainers/losers from the in-memory _market_data cache
    when the NSE screener API is unavailable or times out.
    Compares current close vs previous completed daily close, rejecting >20%
    corrupt/unadjusted outlier prints. In LIGHTWEIGHT_API_MODE when _market_data
    is empty, derives movers from _persisted_signals_snapshot or movers_snapshot:v1.
    """
    if not _market_data:
        return _compute_gainers_losers_from_persisted_signals(mode)

    from api.feed_client import validate_live_tick
    from zoneinfo import ZoneInfo

    results = []
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
    today_date = now_ist.date()

    for symbol, df in _market_data.items():
        if df is None or len(df) < 5:
            continue
        # Skip indices for screener (only stocks)
        if symbol.startswith(("NIFTY", "BANKNIFTY", "SENSEX")):
            continue
        try:
            close = float(df.iloc[-1]["close"])
            prev_close = _get_previous_daily_close(symbol, today_date)
            if not prev_close or prev_close <= 0:
                continue
            if not validate_live_tick(symbol, close, prev_close):
                continue

            pct_change = ((close - prev_close) / prev_close) * 100

            today = (
                df["timestamp"].iloc[-1].date()
                if hasattr(df["timestamp"].iloc[-1], "date")
                else None
            )
            today_bars = df[df["timestamp"].dt.date == today] if today else pd.DataFrame()

            # Volume: sum of today's bars (total daily volume so far)
            if not today_bars.empty:
                total_vol = float(today_bars["volume"].sum())
            else:
                total_vol = float(df["volume"].tail(20).sum())
            vol_cr = round(total_vol * close / 1e7, 1) if total_vol > 0 else 0.1

            # X-Factor: abs(pct_change) normalized later
            results.append(
                {
                    "symbol": symbol,
                    "company": symbol,
                    "sector": _get_sector_for_symbol(symbol),
                    "ltp": round(close, 2),
                    "pct_change": round(pct_change, 2),
                    "volume_cr": max(vol_cr, 0.1),
                    "x_factor": 1.0,  # normalized below
                    "oi_change": None,
                }
            )
        except Exception:
            continue

    if not results:
        return []

    # Normalize X-Factor relative to avg % change
    avg_abs = np.mean([abs(r["pct_change"]) for r in results]) or 1.0
    for r in results:
        r["x_factor"] = round(abs(r["pct_change"]) / avg_abs, 2)

    # Sort: gainers = highest pct_change, losers = lowest pct_change
    if mode == "gainers":
        results.sort(key=lambda x: x["pct_change"], reverse=True)
        results = [r for r in results if r["pct_change"] > 0]
    else:
        results.sort(key=lambda x: x["pct_change"])
        results = [r for r in results if r["pct_change"] < 0]

    return results[:20]


# Sector mapping for cache-based screener/heatmap
_SYMBOL_SECTOR_MAP = {
    "RELIANCE": "Energy",
    "TCS": "IT",
    "HDFCBANK": "Finance",
    "INFY": "IT",
    "ICICIBANK": "Finance",
    "SBIN": "Finance",
    "BHARTIARTL": "Telecom",
    "KOTAKBANK": "Finance",
    "LT": "Infra",
    "ITC": "FMCG",
    "AXISBANK": "Finance",
    "HINDUNILVR": "FMCG",
    "BAJFINANCE": "Finance",
    "MARUTI": "Auto",
    "TITAN": "Consumer",
    "WIPRO": "IT",
    "TATAMOTORS": "Auto",
    "SUNPHARMA": "Pharma",
    "ULTRACEMCO": "Infra",
    "ADANIENT": "Metals",
    "ADANIPORTS": "Infra",
    "ADANIPOWER": "Energy",
    "ADANIGREEN": "Energy",
    "TATASTEEL": "Metals",
    "JSWSTEEL": "Metals",
    "HINDALCO": "Metals",
    "COALINDIA": "Energy",
    "NTPC": "Energy",
    "POWERGRID": "Energy",
    "ONGC": "Energy",
    "BPCL": "Energy",
    "IOC": "Energy",
    "GAIL": "Energy",
    "TECHM": "IT",
    "HCLTECH": "IT",
    "DRREDDY": "Pharma",
    "CIPLA": "Pharma",
    "DIVISLAB": "Pharma",
    "APOLLOHOSP": "Pharma",
    "ASIANPAINT": "Consumer",
    "NESTLEIND": "FMCG",
    "BRITANNIA": "FMCG",
    "DABUR": "FMCG",
    "GODREJCP": "FMCG",
    "PIDILITIND": "Consumer",
    "BERGEPAINT": "Consumer",
    "HAVELLS": "Consumer",
    "VOLTAS": "Consumer",
    "SIEMENS": "Infra",
    "ABB": "Infra",
    "BHEL": "Infra",
    "M&M": "Auto",
    "EICHERMOT": "Auto",
    "HEROMOTOCO": "Auto",
    "BAJAJ-AUTO": "Auto",
    "TVSMOTOR": "Auto",
    "INDUSINDBK": "Finance",
    "BANDHANBNK": "Finance",
    "PNB": "Finance",
    "BANKBARODA": "Finance",
    "HAL": "Defence",
    "BEL": "Defence",
    "IRCTC": "Consumer",
    "ZOMATO": "Consumer",
    "TATAPOWER": "Energy",
    "DLF": "Realty",
    "GODREJPROP": "Realty",
    "OBEROIRLTY": "Realty",
    "PRESTIGE": "Realty",
    "TRENT": "Consumer",
    "DMART": "Consumer",
}

_SECTOR_ICONS = {
    "IT": "💻",
    "Finance": "🏦",
    "FMCG": "🛒",
    "Auto": "🚗",
    "Pharma": "💊",
    "Energy": "⚡",
    "Metals": "⚙️",
    "Infra": "🏗️",
    "Telecom": "📡",
    "Consumer": "🛍️",
    "Realty": "🏢",
    "Defence": "🛡️",
}


def _get_sector_for_symbol(symbol: str) -> str:
    """Get sector for a symbol from the mapping."""
    return _SYMBOL_SECTOR_MAP.get(symbol, "Others")


def _compute_sectors_from_cache() -> list[dict]:
    """
    Compute sector performance from _market_data cache.
    Groups symbols by sector, averages their daily % change.
    """
    sector_changes: dict[str, list[float]] = {}

    for symbol, df in _market_data.items():
        if df is None or len(df) < 5:
            continue
        if symbol.startswith(("NIFTY", "BANKNIFTY", "SENSEX")):
            continue

        sector = _get_sector_for_symbol(symbol)
        if sector == "Others":
            continue

        try:
            close = float(df.iloc[-1]["close"])
            today = (
                df["timestamp"].iloc[-1].date()
                if hasattr(df["timestamp"].iloc[-1], "date")
                else None
            )
            if today:
                today_bars = df[df["timestamp"].dt.date == today]
                day_open = (
                    float(today_bars.iloc[0]["open"])
                    if len(today_bars) >= 2
                    else float(df.iloc[0]["open"])
                )
            else:
                day_open = float(df.iloc[0]["open"])

            if day_open > 0:
                pct = ((close - day_open) / day_open) * 100
                if abs(pct) <= 20.0:
                    sector_changes.setdefault(sector, []).append(pct)
        except Exception:
            continue

    # Fallback to _persisted_signals_snapshot / latest_market_snapshot when _market_data is sparse (e.g. LIGHTWEIGHT_API_MODE)
    if len(sector_changes) < 2:
        fallback_items: list[tuple[str, float]] = []
        for s in (_persisted_signals_snapshot or []):
            if isinstance(s, dict) and s.get("symbol") and s.get("change_pct") is not None:
                try:
                    fallback_items.append((str(s["symbol"]).upper().replace(".NS", ""), float(s["change_pct"])))
                except (TypeError, ValueError):
                    pass
        if not fallback_items:
            try:
                from db.runtime_state import get_runtime_state
                snap = get_runtime_state("latest_market_snapshot") or {}
                for s_sym, s_data in (snap.get("prices") or {}).items():
                    if isinstance(s_data, dict) and s_data.get("change_pct") is not None:
                        try:
                            fallback_items.append((str(s_sym).upper().replace(".NS", ""), float(s_data["change_pct"])))
                        except (TypeError, ValueError):
                            pass
            except Exception:
                pass
        for sym_u, pct in fallback_items:
            if sym_u.startswith(("NIFTY", "BANKNIFTY", "SENSEX")) or "/" in sym_u:
                continue
            sector = _get_sector_for_symbol(sym_u)
            if sector != "Others" and abs(pct) <= 20.0 and sector not in sector_changes:
                sector_changes.setdefault(sector, []).append(pct)
            elif sector != "Others" and abs(pct) <= 20.0 and len(sector_changes[sector]) < 10:
                sector_changes[sector].append(pct)

    sectors = []
    for name, changes in sector_changes.items():
        if not changes:
            continue
        avg_pct = round(float(np.mean(changes)), 2)
        total = len(changes) * 3  # approximate total stocks in sector
        adv = int(total * max(0.1, (avg_pct + 3.5) / 7.0))
        dec = total - adv

        sectors.append(
            {
                "name": name,
                "pct_change": avg_pct,
                "stocks": total,
                "adv": adv,
                "dec": dec,
                "icons": _SECTOR_ICONS.get(name, "📊"),
                "real_data": True,
            }
        )

    # Sort by absolute change (most active sectors first)
    sectors.sort(key=lambda x: abs(x["pct_change"]), reverse=True)
    return sectors


def _refresh_movers_cache() -> None:
    """Precompute gainers/losers from the in-memory market snapshot."""
    gainers = _compute_gainers_losers_from_cache("gainers")
    losers = _compute_gainers_losers_from_cache("losers")
    _movers_cache["gainers"] = gainers
    _movers_cache["losers"] = losers
    _movers_cache["updated_at"] = datetime.now(timezone.utc).isoformat()


def _compute_market_mood() -> dict:
    """Compute market mood score from breadth, signals, regimes, and sectors."""
    gainers = list(_movers_cache.get("gainers") or [])
    losers = list(_movers_cache.get("losers") or [])
    if not gainers and not losers:
        gainers = _compute_gainers_losers_from_cache("gainers")
        losers = _compute_gainers_losers_from_cache("losers")

    total_movers = len(gainers) + len(losers)
    breadth_pct = (
        ((len(gainers) - len(losers)) / total_movers * 100.0) if total_movers else 0.0
    )

    long_count = 0
    short_count = 0
    hold_count = 0
    sig_items = list(_signal_cache.items())
    if not sig_items and _persisted_signals_snapshot:
        sig_items = [
            (str(s.get("symbol", "")), s)
            for s in _persisted_signals_snapshot
            if isinstance(s, dict) and s.get("symbol")
        ]
    for symbol, item in sig_items:
        sig_label = "HOLD"
        try:
            if isinstance(item, pd.DataFrame) and not item.empty:
                if "signal" in item.columns:
                    sig_label = str(item.iloc[-1].get("signal", "HOLD")).upper()
            elif isinstance(item, dict):
                sig_label = str(item.get("signal", "HOLD")).upper()
        except Exception:
            sig_label = "HOLD"
        if sig_label == "LONG":
            long_count += 1
        elif sig_label == "SHORT":
            short_count += 1
        else:
            hold_count += 1

    signal_total = long_count + short_count + hold_count
    signal_bias_pct = (
        ((long_count - short_count) / signal_total * 100.0) if signal_total else 0.0
    )

    # Breadth split score: % of tracked NSE stocks above 20-DMA proxy (EMA_20 in pipeline).
    index_symbols = {"NIFTY 50", "BANKNIFTY", "SENSEX", "NIFTY IT", "NIFTY BANK"}
    breadth_universe = 0
    breadth_above_20 = 0
    for symbol, df in _market_data.items():
        if "/" in str(symbol) or symbol in index_symbols:
            continue
        if df is None or df.empty:
            continue
        last = df.iloc[-1]
        close_val = last.get("close")
        dma20_val = last.get("EMA_20")
        if (
            close_val is None
            or dma20_val is None
            or pd.isna(close_val)
            or pd.isna(dma20_val)
        ):
            continue
        breadth_universe += 1
        if float(close_val) > float(dma20_val):
            breadth_above_20 += 1

    # Durable snapshot fallback when in-memory _market_data is empty or partial (e.g. LIGHTWEIGHT_API_MODE or 1-stock warm-up)
    snap_market = None
    if breadth_universe < 10 or total_movers < 10:
        try:
            from db.runtime_state import get_runtime_state
            snap_market = get_runtime_state("latest_market_snapshot")
        except Exception:
            snap_market = None

    if breadth_universe < 10 and snap_market and isinstance(snap_market, dict):
        snap_prices = snap_market.get("prices") or {}
        if len(snap_prices) > breadth_universe:
            breadth_universe = 0
            breadth_above_20 = 0
            for s_sym, s_data in snap_prices.items():
                if "/" in str(s_sym) or s_sym in index_symbols:
                    continue
                if not isinstance(s_data, dict):
                    continue
                breadth_universe += 1
                rsi_val = float(s_data.get("rsi") or 50.0)
                reg_val = str(s_data.get("regime") or "").upper()
                if rsi_val >= 50.0 or reg_val == "TRENDING":
                    breadth_above_20 += 1

    if total_movers < 10 and snap_market and isinstance(snap_market, dict):
        snap_prices = snap_market.get("prices") or {}
        if len(snap_prices) > total_movers:
            gainers = []
            losers = []
            for s_sym, s_data in snap_prices.items():
                if not isinstance(s_data, dict):
                    continue
                chg = s_data.get("change_pct")
                if chg is not None:
                    is_up = float(chg) >= 0.0
                else:
                    is_up = float(s_data.get("rsi") or 50.0) >= 50.0
                if is_up:
                    gainers.append(s_sym)
                else:
                    losers.append(s_sym)
            total_movers = len(gainers) + len(losers)
            breadth_pct = (
                ((len(gainers) - len(losers)) / total_movers * 100.0) if total_movers else 0.0
            )

    def _split_label(value: float | None) -> str:
        if value is None:
            return "UNKNOWN"
        if value > 55:
            return "BULLISH"
        if value < 45:
            return "BEARISH"
        return "NEUTRAL"

    if breadth_universe == 0:
        breadth_split_score = 50.0
        breadth_split_label = "NEUTRAL (standby)"
        breadth_split_detail = "Standby (NSE holiday / closed)"
    else:
        breadth_split_score = round(breadth_above_20 / breadth_universe * 100.0, 1)
        breadth_split_label = _split_label(breadth_split_score)
        breadth_split_detail = f"{breadth_above_20}/{breadth_universe} stocks above 20 DMA"

    buy_sell_total = long_count + short_count
    if buy_sell_total == 0:
        signal_bias_score = 50.0
        signal_bias_label = "BALANCED (0% bias)"
        signal_bias_detail = "0 directional signals (standby)"
    else:
        signal_bias_score = round(long_count / buy_sell_total * 100.0, 1)
        signal_bias_label = _split_label(signal_bias_score)
        signal_bias_detail = f"{long_count} BUY out of {buy_sell_total} directional signals"

    if breadth_split_score is not None and signal_bias_score is not None:
        split_composite_score = round((breadth_split_score * 0.6) + (signal_bias_score * 0.4), 1)
    elif breadth_split_score is not None:
        split_composite_score = breadth_split_score
    elif signal_bias_score is not None:
        split_composite_score = signal_bias_score
    else:
        split_composite_score = None

    regime_counts = {"TRENDING": 0, "RANGING": 0, "HIGH_VOLATILITY": 0}
    for regime in _regime_cache.values():
        key = str(regime).upper()
        if key in regime_counts:
            regime_counts[key] += 1

    if sum(regime_counts.values()) == 0 and snap_market and isinstance(snap_market, dict):
        snap_regimes = snap_market.get("regimes") or {}
        for r_val in snap_regimes.values():
            key = str(r_val).upper()
            if key in regime_counts:
                regime_counts[key] += 1

    regime_total = sum(regime_counts.values())
    regime_bias = 0.0
    if regime_total:
        regime_bias = (
            (
                (regime_counts["TRENDING"] * 1.0)
                + (regime_counts["RANGING"] * 0.0)
                + (regime_counts["HIGH_VOLATILITY"] * -1.0)
            )
            / regime_total
            * 100.0
        )

    sectors = _compute_sectors_from_cache()
    avg_sector_move = (
        float(np.mean([s["pct_change"] for s in sectors])) if sectors else 0.0
    )
    sector_bias = max(min(avg_sector_move * 15.0, 100.0), -100.0)

    has_inputs = (total_movers > 0 or signal_total > 0 or breadth_universe > 0 or regime_total > 0 or len(sectors) > 0)
    if not has_inputs:
        mood = "UNKNOWN"
        score = None
    else:
        score = 50.0
        if total_movers > 0:
            score += breadth_pct * 0.25
        if signal_total > 0:
            score += signal_bias_pct * 0.35
        if regime_total > 0:
            score += regime_bias * 0.25
        if sectors:
            score += sector_bias * 0.15
        score = max(0.0, min(100.0, score))

        if score >= 68:
            mood = "BULLISH"
        elif score >= 52:
            mood = "NEUTRAL"
        elif score >= 40:
            mood = "CAUTIOUS"
        else:
            mood = "BEARISH"

    payload = {
        "mood": mood,
        # None means "no inputs at all", which is different from a real 50/100.
        # Callers must render '—' rather than inventing a neutral reading.
        "score": round(score, 1) if score is not None else None,
        "mood_label": mood,
        "mood_score": round(score, 1) if score is not None else None,
        "breadth": {
            "gainers": len(gainers),
            "losers": len(losers),
            "flat": max(0, breadth_universe - len(gainers) - len(losers)),
            "total_tracked": breadth_universe,
            "total_movers": total_movers,
            "breadth_pct": round(breadth_pct, 1),
            "net_advance_pct": round(breadth_pct, 1),
            "advancers_pct": round(len(gainers) / total_movers * 100.0, 1) if total_movers else 0.0,
            "definition": "(gainers - losers) / (gainers + losers) * 100 across directional movers",
        },
        "signals": {
            "long": long_count,
            "short": short_count,
            "hold": hold_count,
            "bias_pct": round(signal_bias_pct, 1),
        },
        "breadth_signal_split": {
            "breadth": {
                "score": round(breadth_split_score, 1) if breadth_split_score is not None else None,
                "label": breadth_split_label,
                "detail": breadth_split_detail,
            },
            "signal_bias": {
                "score": round(signal_bias_score, 1) if signal_bias_score is not None else None,
                "label": signal_bias_label,
                "detail": signal_bias_detail,
            },
            "composite": {
                "score": round(split_composite_score, 1) if split_composite_score is not None else None,
                "note": "Breadth 60% weight · Signal Bias 40%",
            },
        },
        "regimes": regime_counts,
        "sector_avg_pct": round(avg_sector_move, 2),
        "updated_at": _utc_iso(),
    }

    _market_mood_cache.update(payload)
    return payload


def _build_ai_market_summary(mood_payload: dict | None = None) -> dict:
    """Generate a concise 2-3 line narrative summary from current market state."""
    mood = mood_payload or _compute_market_mood()
    gainers = list((_movers_cache.get("gainers") or [])[:2])
    losers = list((_movers_cache.get("losers") or [])[:2])

    mood_score_val = mood.get("score")
    score_text = f"{float(mood_score_val):.1f}" if mood_score_val is not None else "—"

    if gainers and losers:
        top_line = (
            f"Top movers: {gainers[0]['symbol']} ({gainers[0].get('pct_change', 0.0):+.2f}%) and "
            f"{losers[0]['symbol']} ({losers[0].get('pct_change', 0.0):+.2f}%)."
        )
    elif gainers:
        top_line = (
            f"Top gainer: {gainers[0]['symbol']} ({gainers[0].get('pct_change', 0.0):+.2f}%); "
            f"no decliners in sample."
        )
    elif losers:
        top_line = (
            f"Top decliner: {losers[0]['symbol']} ({losers[0].get('pct_change', 0.0):+.2f}%); "
            f"no advancers in sample."
        )
    else:
        top_line = "Top movers: awaiting validated session breadth quotes."

    lines = [
        (
            f"Market mood is {mood.get('mood', 'NEUTRAL')} "
            f"with score {score_text}/100."
        ),
        (
            f"Breadth: {mood.get('breadth', {}).get('gainers', 0)} gainers vs "
            f"{mood.get('breadth', {}).get('losers', 0)} losers; "
            f"signal bias {mood.get('signals', {}).get('bias_pct', 0):+.1f}%."
        ),
        top_line,
    ]

    return {
        "lines": lines,
        "summary": " ".join(lines),
        "generated_at": _utc_iso(),
    }


_LEARNING_MIN_SAMPLE = 10


def _build_learning_overlay(ls: dict, insights_for_cal: dict | None = None) -> dict | None:
    """Advisory learning stats, flagged when the sample is too small to trust.

    The old code returned nothing below 10 closed trades, which made the panel
    look identical to "learning is broken". We now always report the numbers we
    actually have and attach ``small_sample`` so the UI can label them instead
    of hiding them or implying they are statistically meaningful.
    """
    try:
        overall = ((insights_for_cal or {}).get("overall") or {}) if insights_for_cal else {}
        if not overall:
            overall = ((ls.get("insights") or {}).get("overall") or {})
        total = int(overall.get("total_trades", 0) or 0)
        if total <= 0:
            return None
        best_signal = (ls.get("insights") or {}).get("best_signal_type") or "UNKNOWN"
        best_regime = (ls.get("insights") or {}).get("best_regime") or "UNKNOWN"
        wr = float(overall.get("win_rate", 0) or 0)
        model_acc = overall.get("model_accuracy")
        small_sample = total < _LEARNING_MIN_SAMPLE
        sample_note = (
            f"Only {total} closed trade{'s' if total != 1 else ''} so far "
            f"(needs {_LEARNING_MIN_SAMPLE}+ to be meaningful)."
            if small_sample
            else ""
        )
        advisory = (
            f"Based on {total} closed trades: best setup is {best_signal} "
            f"in {best_regime} regime (win rate {wr:.1f}%)."
        )
        if small_sample:
            advisory = f"{sample_note} {advisory}"
        return {
            "total_learnt_trades": total,
            "overall_win_rate": round(wr, 1),
            "model_accuracy": (
                round(float(model_acc), 1) if model_acc is not None else None
            ),
            "model_accuracy_label": "high-confidence subset win rate",
            "best_signal_type": best_signal,
            "best_regime": best_regime,
            "sample_size": total,
            "min_sample": _LEARNING_MIN_SAMPLE,
            "small_sample": small_sample,
            "snapshot_at": ls.get("generated_at") or ls.get("updated_at"),
            "advisory": advisory,
            "phase2_note": (
                "Phase 2 rank = QS/conf/context blend + freshness + market bias alignment "
                "minus drift/event/conflict penalties. Historical WR is from paper trades by regime — advisory only."
            ),
        }
    except Exception:
        return None


def _top_quality_factors_from_breakdown(sig: dict, limit: int = 3) -> list[dict]:
    """Top positive contributors from quality_breakdown JSON (Phase 2 explainability)."""
    raw = sig.get("quality_breakdown")
    if isinstance(raw, dict):
        d = raw
    else:
        try:
            d = json.loads(str(raw or "{}"))
        except Exception:
            return []
    items: list[tuple[str, int]] = []
    for k, v in d.items():
        if not isinstance(v, (int, float)):
            continue
        iv = int(v)
        if iv <= 0:
            continue
        label = str(k).replace("_", " ").title()
        items.append((label, iv))
    items.sort(key=lambda x: x[1], reverse=True)
    return [{"factor": a, "points": b} for a, b in items[:limit]]


def _penalty_chips(
    drift: bool,
    event: bool,
    conflict: bool,
    extra_chips: list[dict] | None = None,
) -> list[dict]:
    out: list[dict] = []
    if drift:
        out.append({"name": "Drift guard", "points": 8.0})
    if event:
        out.append({"name": "Event risk", "points": 10.0})
    if conflict:
        out.append({"name": "Signal conflict", "points": 12.0})
    if extra_chips:
        out.extend(extra_chips)
    return out


def _phase2_composite_score(sig: dict, mood: dict) -> tuple[float, dict]:
    """
    Enhanced composite ranking engine for "Best Right Now" setups:
    Blends base quality, confidence, and news context, calibrated for:
    - Freshness decay
    - Benchmark / market bias alignment
    - Asymmetric Risk:Reward (R:R) expectancy & directional geometry
    - Proximity to optimal entry zone vs direction-aware chasing / adverse drift
    - Multi-timeframe confluence and technical conflict penalties
    - Volume surge confirmation (when available)
    - Guardrail penalties (drift, event risk, signal conflict)

    Advisory only — decision support for paper trading.
    """
    quality_score = int(sig.get("quality_score", 0))
    confidence = float(sig.get("confidence", 0))
    context_score = float(sig.get("context_score") or 0)
    ctx_norm = max(min((context_score + 1) / 2 * 100, 100), 0)
    base = quality_score * 0.50 + min(confidence, 85) * 0.35 + ctx_norm * 0.15

    stale = bool(sig.get("stale"))
    stale_min = float(sig.get("stale_minutes") or 0)
    if stale:
        freshness_mult = 0.5
    else:
        freshness_mult = max(0.55, 1.0 - min(stale_min / 50.0, 0.45))

    blended = base * (0.72 + 0.28 * freshness_mult)

    signal_label = str(sig.get("signal") or sig.get("direction") or "HOLD").upper()
    is_long = signal_label in ("LONG", "BUY")
    is_short = signal_label in ("SHORT", "SELL")

    bias = float((mood.get("signals") or {}).get("bias_pct", 0))
    regime_adj = 0.0
    if is_long:
        if bias > 7.0:
            regime_adj = 4.0
        elif bias < -7.0:
            regime_adj = -4.0
    elif is_short:
        if bias < -7.0:
            regime_adj = 4.0
        elif bias > 7.0:
            regime_adj = -4.0

    # Risk:Reward Expectancy & Geometry Adjustment
    rr_adj = 0.0
    entry_val = sig.get("entry")
    sl_val = sig.get("stop_loss")
    tp_val = sig.get("target")
    rr_ratio: float | None = None
    level_geometry_conflict = False

    if entry_val is not None and sl_val is not None and tp_val is not None:
        try:
            e_f = float(entry_val)
            sl_f = float(sl_val)
            tp_f = float(tp_val)
            if e_f > 0 and sl_f > 0 and tp_f > 0:
                is_dir_valid = (
                    (is_long and sl_f < e_f < tp_f)
                    or (is_short and tp_f < e_f < sl_f)
                    or (not is_long and not is_short)
                )
                if not is_dir_valid:
                    level_geometry_conflict = True
                    rr_adj = -10.0
                else:
                    r_dist = abs(e_f - sl_f)
                    rw_dist = abs(tp_f - e_f)
                    if r_dist > 0 and rw_dist > 0:
                        rr_ratio = rw_dist / r_dist
                        if rr_ratio >= 2.5:
                            rr_adj = 4.0
                        elif rr_ratio >= 2.0:
                            rr_adj = 2.5
                        elif rr_ratio >= 1.5:
                            rr_adj = 1.0
                        elif rr_ratio < 1.3:
                            rr_adj = -6.0
        except (ValueError, TypeError, ZeroDivisionError):
            rr_adj = 0.0

    # Entry Proximity & Direction-Aware Chasing / Adverse Drift Penalties
    entry_dist = sig.get("entry_distance_pct")
    chase_penalty = 0.0
    entry_zone_bonus = 0.0
    adverse_penalty = 0.0
    if entry_dist is not None:
        try:
            d_val = float(entry_dist)
            d_abs = abs(d_val)
            if d_abs <= 0.35:
                entry_zone_bonus = 2.0
            else:
                is_chasing = (
                    (is_long and d_val > 0.35)
                    or (is_short and d_val < -0.35)
                    or (not is_long and not is_short and d_abs > 0.35)
                )
                if is_chasing:
                    if d_abs >= 1.2:
                        chase_penalty = min(7.0, round(d_abs * 3.0, 1))
                    elif d_abs >= 0.7:
                        chase_penalty = 2.0
                else:
                    if d_abs >= 1.5:
                        adverse_penalty = min(6.0, round(d_abs * 2.0, 1))
        except (ValueError, TypeError):
            pass

    # Confluence Alignment Contribution
    conf_score = sig.get("confluence_score")
    conf_pts = 0.0
    if conf_score is not None:
        try:
            cs = float(conf_score)
            if cs >= 75:
                conf_pts = 4.0
            elif cs >= 60:
                conf_pts = 2.0
            elif cs < 35:
                conf_pts = -4.0
        except (ValueError, TypeError):
            pass

    # Volume Confirmation (when available)
    vol_ratio = sig.get("volume_ratio")
    vol_pts = 0.0
    if vol_ratio is not None:
        try:
            if float(vol_ratio) >= 1.3:
                vol_pts = 3.0
        except (ValueError, TypeError):
            pass

    # Hard guardrails & Technical conflicts
    cp = sig.get("conflict")
    has_conflict = (
        bool(cp.get("has_conflict"))
        if isinstance(cp, dict)
        else bool(sig.get("signal_conflict"))
    )
    drift = bool(sig.get("drift_detected"))
    event = bool(sig.get("event_risk_active"))

    penalty = 0.0
    extra_chips: list[dict] = []
    if drift:
        penalty += 8.0
    if event:
        penalty += 10.0
    if has_conflict:
        penalty += 12.0

    if level_geometry_conflict:
        penalty += 10.0
        extra_chips.append({"name": "Invalid risk geometry", "points": 10.0})

    # Technical conflict flags from data honesty / confluence checks
    tech_pens = sig.get("confluence_penalties") or []
    if "macro_conflict" in tech_pens:
        penalty += 8.0
        extra_chips.append({"name": "Macro trend conflict", "points": 8.0})
    if "rsi_overbought_long" in tech_pens or "rsi_oversold_short" in tech_pens:
        penalty += 5.0
        extra_chips.append({"name": "RSI extreme conflict", "points": 5.0})
    if "vwap_stretched" in tech_pens:
        penalty += 4.0
        extra_chips.append({"name": "VWAP extended", "points": 4.0})
    if chase_penalty > 0:
        extra_chips.append({"name": "Chasing penalty", "points": chase_penalty})
    if adverse_penalty > 0:
        extra_chips.append({"name": "Adverse drift", "points": adverse_penalty})

    composite_v2 = max(
        0.0,
        min(
            100.0,
            blended
            + regime_adj
            + rr_adj
            + entry_zone_bonus
            + conf_pts
            + vol_pts
            - chase_penalty
            - adverse_penalty
            - penalty,
        ),
    )

    # Top contributors synthesis
    contributors = list(_top_quality_factors_from_breakdown(sig, 2))
    if rr_ratio is not None and rr_adj > 0:
        contributors.append({"factor": f"R:R {rr_ratio:.1f}x", "points": int(rr_adj)})
    if conf_pts > 0:
        contributors.append({"factor": "High Confluence", "points": int(conf_pts)})
    if entry_zone_bonus > 0:
        contributors.append({"factor": "In Entry Zone", "points": int(entry_zone_bonus)})
    if vol_pts > 0:
        contributors.append({"factor": "Volume Surge", "points": int(vol_pts)})

    explain: dict = {
        "base_blend": round(blended, 2),
        "freshness_mult": round(freshness_mult, 3),
        "regime_alignment_pts": round(regime_adj, 2),
        "rr_alignment_pts": round(rr_adj, 2),
        "confluence_boost_pts": round(conf_pts, 2),
        "entry_zone_bonus": round(entry_zone_bonus, 2),
        "penalty_total": round(penalty + chase_penalty + adverse_penalty, 2),
        "top_contributors": contributors[:4],
        "penalty_detail": _penalty_chips(drift, event, has_conflict, extra_chips),
    }
    return composite_v2, explain


def _calibration_for_setup(
    regime: str,
    quality_score: float,
    confidence: float,
    insights: dict,
) -> dict:
    """
    Advisory calibration from historical paper trades — not predictive of live markets.
    """
    rs = insights.get("regime_stats") or {}
    overall = insights.get("overall") or {}
    overall_wr = overall.get("win_rate")
    total_t = int(overall.get("total_trades", 0))

    rkey = str(regime or "RANGING").upper()
    reg_wr: float | None = None
    reg_n = 0
    for k, v in rs.items():
        if str(k).upper() == rkey and isinstance(v, dict):
            reg_wr = float(v.get("win_rate", 0))
            reg_n = int(v.get("trades", 0))
            break

    band = "Balanced"
    if confidence >= 70 and quality_score >= 72:
        band = "Aggressive"
    elif confidence < 45 or quality_score < 55:
        band = "Conservative"

    hist_note: str | None = None
    if reg_wr is not None and reg_n >= 3:
        hist_note = (
            f"{rkey}: ~{reg_wr:.0f}% WR in last {reg_n} similar-regime trades (paper)"
        )
    elif overall_wr is not None and total_t >= 5:
        hist_note = f"Overall paper WR ~{overall_wr:.0f}% ({total_t} trades)"

    return {
        "confidence_band": band,
        "historical_regime_wr": reg_wr,
        "historical_regime_trades": reg_n,
        "historical_note": hist_note,
    }


def _confluence_for_setup(sig: dict, mood: dict, for_display: bool = False) -> tuple[int, list[str]]:
    """
    Phase 5: independent factor alignment score 0–100 (advisory, not a trade signal).
    When for_display=True, applies technical and execution conflict penalties without altering baseline ranking.
    """
    factors: list[str] = []
    score = 0
    signal_label = str(sig.get("signal", "HOLD")).upper()
    trend = str(sig.get("trend", "NEUTRAL")).upper()
    regime = str(sig.get("regime", "RANGING")).upper()
    bias = float((mood.get("signals") or {}).get("bias_pct", 0))
    ctx = float(sig.get("context_score") or 0)

    if signal_label == "LONG" and "BULL" in trend:
        score += 22
        factors.append("Price trend aligned")
    elif signal_label == "SHORT" and "BEAR" in trend:
        score += 22
        factors.append("Price trend aligned")

    if regime == "TRENDING":
        score += 12
        factors.append("Trending regime")
    elif regime == "RANGING":
        score += 6
        factors.append("Ranging regime")

    if signal_label == "LONG" and bias > 5:
        score += 15
        factors.append("Market bias supportive")
    elif signal_label == "SHORT" and bias < -5:
        score += 15
        factors.append("Market bias supportive")
    elif abs(bias) <= 5:
        score += 5
        factors.append("Neutral market bias")

    news_sent = float(sig.get("news_sentiment_24hr") or 0.0)
    if news_sent > 0.05:
        score += 10
        factors.append("News context tailwind")
    elif news_sent < -0.05:
        score -= 8
        factors.append("News context headwind")
    elif abs(news_sent) <= 0.05 and ctx > 0.15:
        score += 5
        factors.append("Market context supportive")
    elif abs(news_sent) <= 0.05 and ctx < -0.15:
        score -= 5
        factors.append("Market context drag")

    drift = bool(sig.get("drift_detected"))
    event = bool(sig.get("event_risk_active"))
    cp = sig.get("conflict", {})
    has_conflict = (
        bool(cp.get("has_conflict"))
        if isinstance(cp, dict)
        else bool(sig.get("signal_conflict"))
    )

    if not drift and not event and not has_conflict:
        score += 15
        factors.append("No active guardrail blocks")
    else:
        if drift:
            score -= 12
            factors.append("Drift penalty")
        if event:
            score -= 10
            factors.append("Event risk")
        if has_conflict:
            score -= 12
            factors.append("Signal conflict")

    if for_display:
        from api.data_honesty import confluence_penalties
        sig_dir = str(sig.get("signal") or sig.get("direction") or "HOLD")
        rsi_val = sig.get("rsi")
        daily_trend = sig.get("daily_trend") or sig.get("macro_trend") or sig.get("trend") or ""
        close_val = sig.get("close") or sig.get("current_price") or 0.0
        entry_val = sig.get("entry") or close_val
        vwap_val = sig.get("vwap")
        atr_val = sig.get("atr")
        pens = confluence_penalties(
            signal=sig_dir,
            rsi=rsi_val,
            daily_trend=daily_trend,
            close=close_val,
            entry=entry_val,
            vwap=vwap_val,
            atr=atr_val,
        )
        score += pens.penalty_sum
        for flag in pens:
            factors.append(f"Conflict: {flag}")

    score = max(0, min(100, score))
    return score, factors[:6]


def _compute_delta_since_last_refresh(
    current_signals: dict, current_mood_score: float | None
) -> dict:
    """
    Phase 3: compare current signal state against last snapshot.
    Returns new LONGs/SHORTs, dropped signals, confidence/QS changes, mood shift.
    """
    global _last_intelligence_snapshot
    prev = _last_intelligence_snapshot.get("signals", {})
    prev_mood = _last_intelligence_snapshot.get("mood_score")

    new_longs: list[str] = []
    new_shorts: list[str] = []
    dropped: list[str] = []
    improved: list[dict] = []
    degraded: list[dict] = []

    for sym, cur in current_signals.items():
        cur_sig = str(cur.get("signal", "HOLD")).upper()
        cur_qs = int(cur.get("quality_score", 0))
        cur_conf = float(cur.get("confidence", 0))
        prev_entry = prev.get(sym, {})
        prev_sig = (
            str(prev_entry.get("signal", "HOLD")).upper() if prev_entry else "HOLD"
        )

        if cur_sig == "LONG" and prev_sig != "LONG":
            new_longs.append(sym)
        elif cur_sig == "SHORT" and prev_sig != "SHORT":
            new_shorts.append(sym)
        elif prev_sig in ("LONG", "SHORT") and cur_sig not in ("LONG", "SHORT"):
            dropped.append(sym)

        if prev_entry:
            prev_qs = int(prev_entry.get("quality_score", 0))
            prev_conf = float(prev_entry.get("confidence", 0))
            qs_delta = cur_qs - prev_qs
            conf_delta = cur_conf - prev_conf
            if qs_delta >= 8:
                improved.append(
                    {
                        "symbol": sym,
                        "qs_delta": qs_delta,
                        "conf_delta": round(conf_delta, 1),
                    }
                )
            elif qs_delta <= -8:
                degraded.append(
                    {
                        "symbol": sym,
                        "qs_delta": qs_delta,
                        "conf_delta": round(conf_delta, 1),
                    }
                )

    improved.sort(key=lambda x: x["qs_delta"], reverse=True)
    degraded.sort(key=lambda x: x["qs_delta"])

    mood_shift: str | None = None
    # A mood delta only exists when both refreshes produced a real score.
    if prev_mood is not None and current_mood_score is not None:
        diff = current_mood_score - prev_mood
        if abs(diff) >= 5:
            mood_shift = f"{'+' if diff > 0 else ''}{diff:.1f} pts vs last refresh"

    return {
        "new_longs": new_longs[:5],
        "new_shorts": new_shorts[:5],
        "dropped": dropped[:5],
        "improved": improved[:3],
        "degraded": degraded[:3],
        "mood_shift": mood_shift,
        "prev_captured_at": _last_intelligence_snapshot.get("captured_at"),
    }


def _sector_rotation_summary() -> list[dict]:
    """
    Phase 3: top 3 strongest and bottom 3 weakest sectors from cache.
    """
    sectors = _compute_sectors_from_cache()
    if not sectors:
        return []
    top3 = sectors[:3]
    bot3 = sectors[-3:] if len(sectors) > 3 else []
    result: list[dict] = []
    for s in top3:
        result.append(
            {
                "name": s["name"],
                "pct_change": s["pct_change"],
                "icon": s.get("icons", ""),
                "direction": "up",
            }
        )
    for s in reversed(bot3):
        result.append(
            {
                "name": s["name"],
                "pct_change": s["pct_change"],
                "icon": s.get("icons", ""),
                "direction": "down",
            }
        )
    return result


def _index_leadership_summary() -> dict:
    """
    Phase 3: lightweight Nifty/BankNifty leadership from in-memory 5m cache.
    """
    result: dict = {}
    for idx_name in ("NIFTY 50", "BANKNIFTY"):
        df = _market_data.get(idx_name)
        if df is None or df.empty:
            continue
        try:
            last = df.iloc[-1]
            close = float(last["close"])
            today = (
                last["timestamp"].date()
                if hasattr(last.get("timestamp"), "date")
                else None
            )
            if today:
                today_bars = df[df["timestamp"].dt.date == today]
                day_open = (
                    float(today_bars.iloc[0]["open"]) if len(today_bars) >= 2 else close
                )
            else:
                day_open = close
            pct = ((close - day_open) / day_open * 100) if day_open > 0 else 0.0
            regime = _regime_cache.get(idx_name, "RANGING")
            trend_raw = str(last.get("htf_trend", "NEUTRAL") or "NEUTRAL").upper()
            trend = (
                "BULLISH"
                if "BULL" in trend_raw
                else "BEARISH"
                if "BEAR" in trend_raw
                else "NEUTRAL"
            )
            result[idx_name] = {
                "close": round(close, 2),
                "pct_change": round(pct, 2),
                "regime": regime,
                "trend": trend,
            }
        except Exception:
            continue
    return result


_cached_overview_intelligence: dict | None = None
_cached_overview_time: float = 0.0
_OVERVIEW_CACHE_TTL_SEC: float = 15.0


def _swing_quality_score(setup: dict) -> tuple[int, str]:
    """Resolve a swing setup's quality score and report which field it came from.

    The scanner emits ``strength`` (0-100). Ranked payloads can also carry
    ``confluence_score``. When none of the candidate fields is present we
    return (0, "missing") rather than inventing a 75 that silently grades as
    "A" — a fabricated quality score is worse than an honest zero.
    """
    for field_name in ("confluence_score", "strength", "score", "quant_score"):
        raw = setup.get(field_name)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return int(min(100.0, max(0.0, value))), field_name
    return 0, "missing"


def _assign_setup_percentiles(setups: list[dict]) -> None:
    """Stamp ``setup_percentile`` from composite score, not list position.

    Percentile = share of returned setups whose score is at or below this one,
    so the same set of rows yields the same badges regardless of ordering or
    how many rows survived filtering. Tied scores share the average rank, which
    stops two identical scores from displaying different percentiles.
    """
    if not setups:
        return
    scores = [float(s.get("composite_rank") or 0.0) for s in setups]
    count = len(scores)
    if count == 1:
        setups[0]["setup_percentile"] = 100.0
        return
    order = sorted(range(count), key=lambda i: scores[i])
    pct = [0.0] * count
    i = 0
    while i < count:
        j = i
        while j + 1 < count and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        avg_rank = (i + j) / 2.0
        value = round(100.0 * avg_rank / (count - 1), 1)
        for k in range(i, j + 1):
            pct[order[k]] = value
        i = j + 1
    for idx, setup in enumerate(setups):
        setup["setup_percentile"] = pct[idx]


def _is_recent_trading_date(date_str: str | None) -> bool:
    if not date_str:
        return False
    try:
        now_ist = datetime.now(_IST)
        today_ist = now_ist.date()
        d_date = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        calendar_days = (today_ist - d_date).days
        if now_ist.weekday() < 5:
            return calendar_days <= 1 and calendar_days >= 0
        return calendar_days <= 2 and calendar_days >= 0
    except Exception:
        return False


def _build_dynamic_selector_top_setups(dyn_sel: Any, *, max_items: int = 5) -> list[dict]:
    """Convert fresh NIFTY 500 Dynamic Selector rankings into Overview top_setups cards."""
    if not isinstance(dyn_sel, dict):
        return []
    sel_date = dyn_sel.get("selection_date") or dyn_sel.get("generated_at")
    if sel_date and not _is_recent_trading_date(str(sel_date)):
        return []

    try:
        from agents.data_ingestion.nse_live_quote import is_nse_market_open
        mkt_live = bool(is_nse_market_open())
    except Exception:
        mkt_live = False

    # Off-hours highlights Swing candidates first; intraday hours highlight Intraday first
    key_order = (
        ("swing_rankings", "intraday_rankings", "top_selections")
        if not mkt_live
        else ("intraday_rankings", "top_selections", "swing_rankings")
    )
    raw_items: list[dict] = []
    seen: set[str] = set()
    for key in key_order:
        for item in dyn_sel.get(key) or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            raw_items.append(item)
            if len(raw_items) >= max_items:
                break
        if len(raw_items) >= max_items:
            break

    if not raw_items:
        return []

    setups: list[dict] = []
    for item in raw_items:
        entry_p = float(item.get("entry_ref") or item.get("ltp") or 0.0)
        sl_p = float(item.get("stop_loss") or 0.0)
        tp_p = float(item.get("target") or 0.0)
        sig_dir = str(item.get("direction") or "LONG").upper()
        if sig_dir not in ("LONG", "SHORT") or entry_p <= 0 or sl_p <= 0 or tp_p <= 0:
            continue
        r_d = abs(entry_p - sl_p)
        rw_d = abs(tp_p - entry_p)
        rr_val = round(float(item.get("risk_reward") or (rw_d / max(r_d, 0.01))), 2) if r_d > 0 and rw_d > 0 else 1.5
        if rr_val < 1.5:
            continue
        qs = round(float(item.get("opportunity_score") or 70.0), 1)
        q_grade = "A" if qs >= 80 else ("B" if qs >= 68 else "C")
        horizon = str(item.get("horizon") or "INTRADAY").upper()
        setups.append({
            "symbol": str(item.get("symbol", "")).upper(),
            "signal": sig_dir,
            "quality_score": qs,
            "quality_grade": q_grade,
            "quality_source": "DYNAMIC_SELECTOR",
            "confidence": qs,
            "confidence_source": "DYNAMIC_SELECTOR",
            "composite_rank": qs,
            "confluence_score": int(min(100, qs)),
            "entry": round(entry_p, 2),
            "stop_loss": round(sl_p, 2),
            "target": round(tp_p, 2),
            "rr": f"{rr_val:.1f}x",
            "risk_reward": rr_val,
            "thesis": str(item.get("selection_explanation") or item.get("strategy_name") or "NIFTY 500 Dynamic Setup"),
            "trend": "TRENDING",
            "regime": f"NIFTY500_{horizon}",
            "blockers": [],
            "session_badge": "DYNAMIC SWING" if horizon == "SWING" else "DYNAMIC INTRADAY",
            "is_off_hours_fallback": not mkt_live,
        })

    if not setups:
        return []
    _assign_setup_percentiles(setups)
    from api.data_honesty import filter_valid_setups
    valid_setups, _ = filter_valid_setups(setups)
    return valid_setups


def _ensure_top_setups_fallback(payload: dict) -> dict:
    """If top_setups is empty in an intelligence payload, populate with top candidates from swing cache."""
    if not isinstance(payload, dict):
        return payload
    existing = payload.get("top_setups") or []
    if existing:
        return payload

    now_ist = datetime.now(_IST)
    today_ist = now_ist.date()
    scan_date_str = None
    if _swing_cache.get("scan_date"):
        scan_date_str = str(_swing_cache.get("scan_date"))[:10]
    elif _swing_cache.get("updated_at"):
        scan_date_str = str(_swing_cache.get("updated_at"))[:10]

    is_stale_scan = False
    if scan_date_str:
        try:
            s_date = datetime.strptime(scan_date_str, "%Y-%m-%d").date()
            calendar_days = (today_ist - s_date).days
            if now_ist.weekday() < 5:  # Mon-Fri
                if calendar_days >= 1:
                    is_stale_scan = True
            else:  # Weekend Sat-Sun
                if calendar_days > 2:
                    is_stale_scan = True
        except Exception:
            is_stale_scan = True

    if is_stale_scan:
        dyn_setups = _build_dynamic_selector_top_setups(payload.get("dynamic_selector"))
        if dyn_setups:
            payload["top_setups"] = dyn_setups
            meta = payload.get("ranking_meta") or {}
            meta["actionable"] = sum(1 for t in dyn_setups if not t.get("is_off_hours_fallback"))
            meta["carried_over"] = len(dyn_setups) - meta["actionable"]
            meta["total_tracked"] = max(meta.get("total_tracked", 0), len(dyn_setups))
            meta["fallback_applied"] = True
            meta["fallback_source"] = "dynamic_selector"
            meta["stale_scan_rejected"] = False
            meta["message"] = f"Populated {len(dyn_setups)} fresh NIFTY 500 dynamic setup(s) while nightly swing scan catches up."
            payload["ranking_meta"] = meta
            return payload

        logger.info(
            "Rejecting swing shortlist fallback: scan date %s is expired relative to %s",
            scan_date_str,
            today_ist,
        )
        meta = payload.get("ranking_meta") or {}
        meta["actionable"] = 0
        meta["fallback_applied"] = False
        meta["stale_scan_rejected"] = True
        meta["last_scan_date"] = scan_date_str
        meta["message"] = f"No active setups. Today's EOD scan ({today_ist}) pending. Prior scan ({scan_date_str}) expired."
        payload["ranking_meta"] = meta
        payload["top_setups"] = []
        return payload

    swing_candidates = _swing_cache.get("setups") or []
    if not swing_candidates:
        try:
            from db import swing_store
            if _SWING_STORE_ENABLED and swing_store is not None:
                latest = swing_store.load_latest_scan()
                if latest:
                    db_date = str(latest.get("scan_date") or latest.get("scan_time") or "")[:10]
                    try:
                        d_date = datetime.strptime(db_date, "%Y-%m-%d").date()
                        d_days = (today_ist - d_date).days
                        if (now_ist.weekday() < 5 and d_days >= 1) or (now_ist.weekday() >= 5 and d_days > 2):
                            logger.info("Rejecting DB swing scan: date %s is expired relative to %s", db_date, today_ist)
                        else:
                            swing_candidates = latest.get("setups") or []
                    except Exception:
                        pass
        except Exception:
            pass

    setups = []
    for s in swing_candidates[:5]:
        entry_p = float(s.get("entry_zone") or s.get("entry_price") or s.get("entry") or s.get("close") or 0.0)
        sl_p = float(s.get("stop_loss") or s.get("stop") or s.get("sl") or 0.0)
        tp_p = float(s.get("target_1") or s.get("target") or s.get("t1") or 0.0)
        qs, q_source = _swing_quality_score(s)
        q_grade = "A" if qs >= 75 else ("B" if qs >= 60 else "C")
        r_d = abs(entry_p - sl_p)
        rw_d = abs(tp_p - entry_p)
        rr_val = round(rw_d / max(r_d, 0.01), 1) if r_d > 0 and rw_d > 0 else 1.8

        raw_conf = s.get("confidence")
        if raw_conf is not None:
            conf_val = round(float(raw_conf), 1)
            conf_src = "ML_MODEL"
        else:
            conf_val = round(float(s.get("strength") or s.get("score") or qs or 50.0), 1)
            conf_src = "SETUP_STRENGTH"

        setups.append({
            "symbol": str(s.get("symbol", "")),
            "signal": str(s.get("direction") or s.get("signal") or "LONG"),
            "quality_score": qs,
            "quality_grade": q_grade,
            "quality_source": q_source,
            "confidence": conf_val,
            "confidence_source": conf_src,
            "composite_rank": float(qs),
            "confluence_score": int(min(100, qs)),
            "entry": entry_p,
            "stop_loss": sl_p,
            "target": tp_p,
            "rr": f"{max(rr_val, 1.5):.1f}x",
            "risk_reward": max(rr_val, 1.5),
            "thesis": str(s.get("thesis") or s.get("pattern") or "Multi-factor swing setup"),
            "trend": str(s.get("trend") or "TRENDING"),
            "regime": str(s.get("regime") or "SWING_DAILY"),
            "blockers": [],
            "session_badge": "LAST SESSION SWING",
            "is_off_hours_fallback": True,
        })
    _assign_setup_percentiles(setups)

    from api.data_honesty import filter_valid_setups
    valid_setups, _ = filter_valid_setups(setups)
    if valid_setups:
        payload["top_setups"] = valid_setups
        meta = payload.get("ranking_meta") or {}
        # Carried-over swing rows are context, not live tradeable setups: the
        # main path excludes is_off_hours_fallback from its actionable count,
        # so this path must not inflate it either.
        meta["actionable"] = sum(
            1 for t in valid_setups if not t.get("is_off_hours_fallback")
        )
        meta["carried_over"] = len(valid_setups) - meta["actionable"]
        meta["total_tracked"] = max(meta.get("total_tracked", 0), len(valid_setups))
        meta["fallback_applied"] = True
        meta["fallback_source"] = "swing_shortlist"
        payload["ranking_meta"] = meta
    else:
        dyn_setups = _build_dynamic_selector_top_setups(payload.get("dynamic_selector"))
        if dyn_setups:
            payload["top_setups"] = dyn_setups
            meta = payload.get("ranking_meta") or {}
            meta["actionable"] = sum(1 for t in dyn_setups if not t.get("is_off_hours_fallback"))
            meta["carried_over"] = len(dyn_setups) - meta["actionable"]
            meta["total_tracked"] = max(meta.get("total_tracked", 0), len(dyn_setups))
            meta["fallback_applied"] = True
            meta["fallback_source"] = "dynamic_selector"
            payload["ranking_meta"] = meta
    return payload


def _compute_overview_intelligence(force_refresh: bool = False) -> dict:
    """
    Aggregated decision-cockpit payload for the Overview tab.

    Returns:
      top_setups      — top 5 actionable LONG/SHORT setups ranked by composite score
      avoid_list      — high-quality-but-blocked setups with explicit blocker reasons
      market_guardrails — mood, breadth split, regime summary, feed status
      ranking_meta    — counts: total tracked / actionable / blocked
      system_state    — capital, open trades, circuit breaker, portfolio heat
      learning_overlay — advisory hints from the feedback loop (safe, labelled as advisory)
      updated_at
    """
    global _cached_overview_intelligence, _cached_overview_time
    now_m = time.monotonic()

    is_lightweight = os.getenv("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes")
    if is_lightweight and not force_refresh:
        try:
            from db.runtime_state import get_runtime_state
            db_snap = get_runtime_state("overview_intelligence:v1")
            if not (isinstance(db_snap, dict) and db_snap):
                db_snap = get_runtime_state("latest_overview_intelligence")
            if not (isinstance(db_snap, dict) and db_snap):
                db_snap = get_runtime_state("latest_overview_intelligence:v1")
            if db_snap and isinstance(db_snap, dict):
                now_iso = _utc_iso()
                current_feed = {}
                try:
                    current_feed = _get_feed_status()
                    if "market_guardrails" in db_snap and isinstance(db_snap["market_guardrails"], dict):
                        db_snap["market_guardrails"]["feed_status"] = current_feed
                except Exception:
                    pass
                # Attach latest dynamic daily stock selection snapshot BEFORE fallback checks
                try:
                    dyn_sel = get_runtime_state("daily_selection:v1")
                    if isinstance(dyn_sel, dict) and dyn_sel:
                        db_snap["dynamic_selector"] = dyn_sel
                except Exception:
                    pass
                has_off_hours_fallback = any(
                    bool(t.get("is_off_hours_fallback"))
                    for t in (db_snap.get("top_setups") or [])
                )
                if not db_snap.get("top_setups") or has_off_hours_fallback:
                    db_snap["top_setups"] = []
                    db_snap = _ensure_top_setups_fallback(db_snap)

                # Always overlay live engine system_state so capital, P&L,
                # open trades, and drawdown are live and never frozen
                try:
                    engine = _get_engine()
                    stats = engine.get_stats()
                    risk = engine.get_risk_state()
                    heat_pct = round(float(risk.get("portfolio_heat_pct", 0)) * 100, 1)
                    cb_active = bool(risk.get("circuit_breaker_active", False))
                    consec_losses = int(risk.get("consecutive_losses", 0))
                    db_snap["system_state"] = {
                        "capital": round(float(stats.get("capital", 100000)), 2),
                        "total_pnl": round(float(stats.get("total_pnl", 0)), 2),
                        "open_trades": len(engine.get_open_trades()),
                        "circuit_breaker_active": cb_active,
                        "circuit_breaker_reason": str(risk.get("circuit_breaker_reason") or ""),
                        "portfolio_heat_pct": heat_pct,
                        "daily_drawdown_pct": round(float(risk.get("daily_loss_pct", 0)) * 100, 2),
                        "consecutive_losses": consec_losses,
                        "last_market_refresh": (
                            _utc_iso(_last_refresh)
                            if _last_refresh != datetime.min
                            else (_persisted_signals_updated_at or (db_snap.get("system_state") or {}).get("last_market_refresh"))
                        ),
                    }
                except Exception as e:
                    logger.debug("[Service] Overlay live system_state failed: %s", e)

                # Always overlay live learning_overlay from feedback loop
                try:
                    from agents.analytics.feedback_loop import get_learning_stats
                    ls = get_learning_stats()
                    overlay = _build_learning_overlay(ls)
                    if overlay:
                        db_snap["learning_overlay"] = overlay
                except Exception as e:
                    logger.debug("[Service] Overlay live learning_overlay failed: %s", e)

                # Heal ranking_meta: total_tracked must never be 0 when top_setups has candidates
                top_count = len(db_snap.get("top_setups") or [])
                meta = db_snap.get("ranking_meta") or {}
                if top_count > 0:
                    meta["total_tracked"] = max(meta.get("total_tracked", 0), top_count)
                    # Only claim a fallback when the rows themselves say they came
                    # from one. The old default of True labelled live setups as
                    # "carried over" every time the market happened to be closed.
                    if "fallback_applied" not in meta:
                        meta["fallback_applied"] = any(
                            bool(t.get("is_off_hours_fallback"))
                            for t in (db_snap.get("top_setups") or [])
                        )
                    if meta.get("fallback_applied") and not meta.get("fallback_source"):
                        meta["fallback_source"] = "off_hours_rows"
                db_snap["ranking_meta"] = meta

                # Heal guardrails if DB snapshot has UNKNOWN mood/breadth/regime
                grd = db_snap.get("market_guardrails") or {}
                breadth_label = str(((grd.get("breadth_split") or {}).get("breadth") or {}).get("label") or "")
                regime_dom = str((grd.get("regime_summary") or {}).get("dominant") or "")
                if grd.get("mood") in ("UNKNOWN", None) or "UNKNOWN" in breadth_label or regime_dom in ("UNKNOWN", None, ""):
                    live_mood = _compute_market_mood()
                    live_score = live_mood.get("score")
                    if live_mood.get("mood") != "UNKNOWN" and live_score is not None:
                        grd["mood"] = live_mood.get("mood", "NEUTRAL")
                        grd["mood_score"] = float(live_score)
                    else:
                        # No live inputs either — keep the gap visible instead of
                        # presenting a fabricated neutral 50.
                        grd["mood"] = live_mood.get("mood", "UNKNOWN")
                        grd["mood_score"] = None
                    grd["breadth_split"] = live_mood.get("breadth_signal_split", grd.get("breadth_split", {}))
                    if live_mood.get("regimes"):
                        r_counts = live_mood.get("regimes", {})
                        r_sum = sum(r_counts.values()) or 1
                        r_dom = max(r_counts, key=lambda k: r_counts[k]) if sum(r_counts.values()) > 0 else "TRENDING"
                        grd["regime_summary"] = {
                            "dominant": r_dom,
                            "counts": r_counts,
                            "pct_trending": round(r_counts.get("TRENDING", 0) / r_sum * 100.0, 1),
                        }
                    br = live_mood.get("breadth") or {}
                    sigs_m = live_mood.get("signals") or {}
                    sec_avg = float(live_mood.get("sector_avg_pct", 0) or 0)
                    grd_score = grd.get("mood_score")
                    grd_score_text = (
                        f"{float(grd_score):.0f}/100" if grd_score is not None else "—"
                    )
                    grd["why_market_hint"] = (
                        f"Mood {grd.get('mood', 'NEUTRAL')} ({grd_score_text}). "
                        f"Gainers vs losers {br.get('gainers', 0)}:{br.get('losers', 0)}. "
                        f"Signal bias {float(sigs_m.get('bias_pct', 0)):+.1f}%. "
                        f"Sector avg move {sec_avg:+.2f}%."
                    )
                    db_snap["market_guardrails"] = grd

                # Hydrate sparse sector_rotation on lightweight snapshots from persisted signals
                if not db_snap.get("sector_rotation"):
                    computed_sectors = _sector_rotation_summary()
                    if computed_sectors:
                        db_snap["sector_rotation"] = computed_sectors

                # Always attach latest dynamic daily stock selection snapshot when available
                try:
                    dyn_sel = get_runtime_state("daily_selection:v1")
                    if isinstance(dyn_sel, dict) and dyn_sel:
                        db_snap["dynamic_selector"] = dyn_sel
                except Exception:
                    pass

                # Fresh evaluation timestamp
                db_snap["updated_at"] = now_iso

                _cached_overview_intelligence = db_snap
                _cached_overview_time = now_m
                return db_snap
        except Exception as e:
            logger.warning("[Service] DB overview snapshot read failed: %s", e)
        if _cached_overview_intelligence is not None:
            return _cached_overview_intelligence

    if (
        not force_refresh
        and _cached_overview_intelligence is not None
        and (now_m - _cached_overview_time) < _OVERVIEW_CACHE_TTL_SEC
    ):
        return _cached_overview_intelligence

    top_setups: list[dict] = []
    avoid_list: list[dict] = []

    feed_status = _get_feed_status()
    is_market_live = bool(feed_status.get("is_market_open", False)) and str(feed_status.get("state", "")).upper() not in ("EOD", "CLOSED", "WEEKEND")

    mood = _compute_market_mood()
    insights_for_cal: dict = {}
    try:
        from agents.analytics.feedback_loop import get_learning_stats

        _ls = get_learning_stats()
        insights_for_cal = _ls.get("insights", {}) or {}
    except Exception:
        pass

    signals_to_process: list[dict] = []
    for symbol in list(_signal_cache.keys()):
        sig = _get_signal_for_symbol(symbol, mood=mood)
        if sig:
            signals_to_process.append(sig)

    # Cold-boot resilience: if local signal_cache has no items yet, fallback to persisted DB signals
    if not signals_to_process and not _persisted_signals_snapshot:
        try:
            from db.runtime_state import get_runtime_state
            snap_v1 = get_runtime_state("latest_signals:v1") or get_runtime_state("latest_signals_snapshot")
            if isinstance(snap_v1, dict) and isinstance(snap_v1.get("signals"), list):
                signals_to_process = [s for s in snap_v1["signals"] if isinstance(s, dict) and s.get("symbol")]
        except Exception:
            pass
    if not signals_to_process and _persisted_signals_snapshot:
        signals_to_process = list(_persisted_signals_snapshot)

    for sig in signals_to_process:
        symbol = str(sig.get("symbol", ""))
        if not symbol:
            continue

        signal_label = str(sig.get("signal", "HOLD")).upper()
        quality_score = int(sig.get("quality_score") or 0)
        confidence = float(sig.get("confidence") or 0)
        context_score = float(sig.get("context_score") or 0)
        drift_detected = bool(sig.get("drift_detected", False))
        event_risk = bool(sig.get("event_risk_active", False))
        stale = bool(sig.get("stale", False))
        skip_reason = str(sig.get("skip_reason") or "").strip()
        conflict_payload = sig.get("conflict", {})
        has_conflict = bool(
            conflict_payload.get("has_conflict", False)
            if isinstance(conflict_payload, dict)
            else False
        )

        trend = str(sig.get("trend", "NEUTRAL")).replace("TrendDirection.", "").upper()
        regime = str(sig.get("regime", "RANGING")).upper()
        rsi = sig.get("rsi")

        # R:R calculation, label, and precision
        rr_label = "—"
        entry_val = sig.get("entry")
        sl_val = sig.get("stop_loss")
        tp_val = sig.get("target")
        close_val = sig.get("close")
        prec = price_decimals(float(entry_val)) if entry_val is not None else (price_decimals(float(close_val)) if close_val is not None else 2)
        entry_val = round(float(entry_val), prec) if entry_val is not None else None
        sl_val = round(float(sl_val), prec) if sl_val is not None else None
        tp_val = round(float(tp_val), prec) if tp_val is not None else None
        close_val = round(float(close_val), prec) if close_val is not None else None
        if entry_val is not None:
            if sl_val is not None and sl_val == entry_val:
                sl_val = None
            if tp_val is not None and tp_val == entry_val:
                tp_val = None

        is_long = signal_label in ("LONG", "BUY")
        is_short = signal_label in ("SHORT", "SELL")

        risk_dist = 0.0
        reward_dist = 0.0
        rr_ratio: float | None = None
        effective_rr: float | None = None
        levels_valid = False

        if entry_val is not None and sl_val is not None and tp_val is not None:
            e_f = float(entry_val)
            s_f = float(sl_val)
            t_f = float(tp_val)
            if is_long and s_f < e_f < t_f:
                levels_valid = True
                risk_dist = e_f - s_f
                reward_dist = t_f - e_f
            elif is_short and t_f < e_f < s_f:
                levels_valid = True
                risk_dist = s_f - e_f
                reward_dist = e_f - t_f
            elif not is_long and not is_short:
                risk_dist = abs(e_f - s_f)
                reward_dist = abs(t_f - e_f)
                levels_valid = risk_dist > 0 and reward_dist > 0

            if levels_valid and risk_dist > 0 and reward_dist > 0:
                rr_ratio = reward_dist / risk_dist
                rr_label = f"1:{rr_ratio:.1f}"

        # Distance from current price to the proposed entry — chasing guard & sweet spot
        entry_distance_pct = None
        chase_risk = False
        in_entry_zone = False
        try:
            if entry_val is not None and close_val is not None:
                entry_f = float(entry_val)
                close_f = float(close_val)
                if entry_f > 0:
                    entry_distance_pct = round((close_f - entry_f) / entry_f * 100.0, 2)
                    if is_long:
                        chase_risk = entry_distance_pct >= 1.0
                    elif is_short:
                        chase_risk = entry_distance_pct <= -1.0
                    in_entry_zone = abs(entry_distance_pct) <= 0.35
        except (TypeError, ValueError):
            entry_distance_pct = None
            chase_risk = False
            in_entry_zone = False

        # Calculate effective forward R:R from current price
        if levels_valid and close_val is not None and sl_val is not None and tp_val is not None:
            c_f = float(close_val)
            s_f = float(sl_val)
            t_f = float(tp_val)
            if is_long and s_f < c_f < t_f:
                eff_risk = c_f - s_f
                eff_reward = t_f - c_f
                if eff_risk > 0 and eff_reward > 0:
                    effective_rr = round(eff_reward / eff_risk, 2)
            elif is_short and t_f < c_f < s_f:
                eff_risk = s_f - c_f
                eff_reward = c_f - t_f
                if eff_risk > 0 and eff_reward > 0:
                    effective_rr = round(eff_reward / eff_risk, 2)

        # Volume confirmation from market data cache (NSE)
        vol_ratio: float | None = None
        df_sym = _market_data.get(symbol)
        if df_sym is not None and isinstance(df_sym, pd.DataFrame) and not df_sym.empty and "volume" in df_sym.columns:
            try:
                vol_s = pd.to_numeric(df_sym["volume"], errors="coerce").dropna()
                if len(vol_s) >= 10:
                    cur_v = float(vol_s.iloc[-1])
                    avg_v = float(vol_s.tail(20).mean())
                    if avg_v > 0:
                        vol_ratio = round(cur_v / avg_v, 2)
            except Exception:
                vol_ratio = None
        if vol_ratio is None and sig.get("volume_ratio") is not None:
            try:
                vol_ratio = round(float(sig["volume_ratio"]), 2)
            except Exception:
                vol_ratio = None

        # Build trade lifecycle status (do not recommend completed / stopped trades)
        raw_status = sig.get("signal_status")
        signal_status = str(raw_status).upper() if raw_status else "ACTIVE"
        if close_val is not None:
            c_f = float(close_val)
            if tp_val is not None and (
                (is_long and c_f >= float(tp_val)) or (is_short and c_f <= float(tp_val))
            ):
                signal_status = "TARGET_HIT"
            elif sl_val is not None and (
                (is_long and c_f <= float(sl_val)) or (is_short and c_f >= float(sl_val))
            ):
                signal_status = "STOPPED_OUT"

        # Confluence evaluation with technical conflict detection
        conf_n, conf_factors = _confluence_for_setup(sig, mood, for_display=True)

        # Enriched signal payload for multi-factor composite ranking
        sig_for_score = dict(sig)
        sig_for_score["confluence_score"] = conf_n
        sig_for_score["confluence_penalties"] = sig.get("confluence_penalties") or [
            f.replace("Conflict: ", "") for f in conf_factors if f.startswith("Conflict: ")
        ]
        sig_for_score["entry_distance_pct"] = entry_distance_pct
        sig_for_score["volume_ratio"] = vol_ratio
        if rr_ratio is not None:
            sig_for_score["risk_reward"] = rr_ratio

        composite, rank_explain = _phase2_composite_score(sig_for_score, mood)

        # Build a concise one-line thesis
        thesis_parts: list[str] = []
        if "BULL" in trend:
            thesis_parts.append("Uptrend")
        elif "BEAR" in trend:
            thesis_parts.append("Downtrend")
        if regime == "TRENDING":
            thesis_parts.append("Trending regime")
        elif regime == "HIGH_VOLATILITY":
            thesis_parts.append("High volatility")
        if rsi is not None:
            if float(rsi) < 30:
                thesis_parts.append(f"RSI oversold ({float(rsi):.0f})")
            elif float(rsi) > 70:
                thesis_parts.append(f"RSI overbought ({float(rsi):.0f})")
        if in_entry_zone:
            thesis_parts.append("In entry zone")
        if vol_ratio is not None and vol_ratio >= 1.3:
            thesis_parts.append(f"Vol surge ({vol_ratio:.1f}x)")
        if rr_ratio is not None and rr_ratio >= 2.0:
            thesis_parts.append(f"Favorable R:R ({rr_ratio:.1f}x)")
        if context_score > 0.15:
            thesis_parts.append("Positive news context")
        elif context_score < -0.15:
            thesis_parts.append("Negative news context")
        thesis = ", ".join(thesis_parts) if thesis_parts else "Mixed conditions"

        cal = _calibration_for_setup(
            regime, float(quality_score), confidence, insights_for_cal
        )

        blockers: list[str] = []
        if drift_detected:
            blockers.append("drift_detected")
        if event_risk:
            blockers.append("event_risk")
        if has_conflict:
            blockers.append("signal_conflict")
        # Only treat stale data as a hard blocker if market is actively open/live
        if is_market_live and stale:
            blockers.append("stale_data")
        # Trade lifecycle gate: do not recommend completed or stopped trades
        if signal_status == "TARGET_HIT":
            blockers.append("target_already_hit")
        elif signal_status == "STOPPED_OUT":
            blockers.append("stopped_out")
        # Inverted / invalid level geometry
        if (entry_val is not None or sl_val is not None or tp_val is not None) and not levels_valid and signal_label in ("LONG", "SHORT"):
            blockers.append("inconsistent_levels")
        # Severe chasing gate during live market
        if is_market_live and chase_risk and entry_distance_pct is not None and abs(entry_distance_pct) >= 2.0:
            blockers.append("chase_extended")
        # Substandard R:R gate during live market
        if is_market_live and risk_dist > 0 and reward_dist > 0 and rr_ratio is not None and rr_ratio < 1.3:
            blockers.append("poor_risk_reward")
        # Forward expectancy exhaustion gate during live market (effective R:R < 1.0)
        if is_market_live and effective_rr is not None and effective_rr < 1.0 and chase_risk:
            blockers.append("forward_expectancy_exhausted")
        # Macro conflict gate during live market
        if is_market_live and "macro_conflict" in sig_for_score.get("confluence_penalties", []):
            blockers.append("macro_conflict")

        entry_data = {
            "symbol": symbol,
            "signal": signal_label,
            "quality_score": quality_score,
            "quality_grade": sig.get("quality_grade", "D"),
            "confidence": round(confidence, 1),
            "composite_rank": round(composite, 1),
            "confluence_score": conf_n,
            "confluence_factors": conf_factors,
            "rank_explain": rank_explain,
            "calibration": cal,
            "rr": rr_label,
            "risk_reward": round(rr_ratio, 2) if rr_ratio is not None else None,
            "effective_rr": effective_rr,
            "entry_distance_pct": entry_distance_pct,
            "chase_risk": chase_risk,
            "in_entry_zone": in_entry_zone,
            "volume_ratio": vol_ratio,
            "volume_confirmed": vol_ratio is not None and vol_ratio >= 1.3,
            "signal_status": signal_status,
            "entry": entry_val,
            "stop_loss": sl_val,
            "target": tp_val,
            "close": close_val,
            "rsi": rsi,
            "regime": regime,
            "trend": trend,
            "context_score": round(context_score, 3),
            "thesis": thesis,
            "stale": stale,
            "drift_detected": drift_detected,
            "event_risk": event_risk,
            "macd_hist": sig.get("macd_hist"),
            "blockers": blockers,
        }

        # Qualifying actionable setups: LONG/SHORT, good quality and confidence, and no active blockers
        if (
            signal_label in ("LONG", "SHORT")
            and quality_score >= 55
            and confidence >= 40
            and not blockers
        ):
            top_setups.append(entry_data)

        # Blocked high-quality setups (either SKIP or blocked LONG/SHORT)
        elif (
            (signal_label in ("LONG", "SHORT") and blockers)
            or (signal_label == "SKIP" and quality_score >= 60)
        ):
            if not blockers:
                blockers.append(skip_reason or "quality_gate")
            entry_data["blockers"] = blockers
            avoid_list.append(entry_data)

    top_setups.sort(
        key=lambda x: (
            0 if x.get("stale") else 1,
            1 if x.get("in_entry_zone") else 0,
            x["composite_rank"],
            x.get("confluence_score", 0),
            x.get("effective_rr") or x.get("risk_reward") or 0.0,
        ),
        reverse=True,
    )
    avoid_list.sort(key=lambda x: x["composite_rank"], reverse=True)

    fallback_applied = False
    fallback_source: str | None = None
    hard_risk_blockers = {
        "target_already_hit",
        "stopped_out",
        "chase_extended",
        "poor_risk_reward",
        "forward_expectancy_exhausted",
        "inconsistent_levels",
        "degenerate_levels",
        "missing_or_invalid_levels",
    }
    if not top_setups and avoid_list and not is_market_live:
        fallback_candidates = [
            s for s in avoid_list
            if s.get("signal") in ("LONG", "SHORT")
            and int(s.get("quality_score") or 0) >= 55
            and not any(b in hard_risk_blockers for b in (s.get("blockers") or []))
        ]
        if fallback_candidates:
            top_setups = fallback_candidates[:5]
            fallback_applied = True
            fallback_source = "blocked_high_quality"

    if not top_setups:
        # Off-hours fallback to latest SwingSpectrum shortlist candidates
        now_ist = datetime.now(_IST)
        today_ist = now_ist.date()
        scan_date_str = None
        if _swing_cache.get("scan_date"):
            scan_date_str = str(_swing_cache.get("scan_date"))[:10]
        elif _swing_cache.get("updated_at"):
            scan_date_str = str(_swing_cache.get("updated_at"))[:10]

        is_stale_scan = False
        if scan_date_str:
            try:
                s_date = datetime.strptime(scan_date_str, "%Y-%m-%d").date()
                calendar_days = (today_ist - s_date).days
                if now_ist.weekday() < 5:  # Mon-Fri
                    if calendar_days >= 1:
                        is_stale_scan = True
                else:
                    if calendar_days > 2:
                        is_stale_scan = True
            except Exception:
                is_stale_scan = True

        swing_candidates = [] if is_stale_scan else (_swing_cache.get("setups") or [])
        if not swing_candidates and not is_stale_scan:
            try:
                from db import swing_store
                if _SWING_STORE_ENABLED and swing_store is not None:
                    latest = swing_store.load_latest_scan()
                    if latest:
                        db_date = str(latest.get("scan_date") or latest.get("scan_time") or "")[:10]
                        try:
                            d_date = datetime.strptime(db_date, "%Y-%m-%d").date()
                            d_days = (today_ist - d_date).days
                            if (now_ist.weekday() < 5 and d_days >= 1) or (now_ist.weekday() >= 5 and d_days > 2):
                                logger.info("Rejecting DB swing scan: date %s is expired relative to %s", db_date, today_ist)
                            else:
                                swing_candidates = latest.get("setups") or []
                        except Exception:
                            pass
            except Exception:
                pass
        for s in swing_candidates[:5]:
            entry_p = float(s.get("entry_zone") or s.get("entry_price") or s.get("entry") or s.get("close") or 0.0)
            sl_p = float(s.get("stop_loss") or s.get("stop") or s.get("sl") or 0.0)
            tp_p = float(s.get("target_1") or s.get("target") or s.get("t1") or 0.0)
            qs, q_source = _swing_quality_score(s)
            q_grade = "A" if qs >= 75 else ("B" if qs >= 60 else "C")
            sw_dir = str(s.get("direction") or s.get("signal") or "LONG").upper()
            sw_valid = (sw_dir in ("LONG", "BUY") and sl_p < entry_p < tp_p) or (sw_dir in ("SHORT", "SELL") and tp_p < entry_p < sl_p)
            r_d = abs(entry_p - sl_p)
            rw_d = abs(tp_p - entry_p)
            rr_val = round(rw_d / max(r_d, 0.01), 1) if sw_valid and r_d > 0 and rw_d > 0 else 1.8

            raw_conf = s.get("confidence")
            if raw_conf is not None:
                conf_val = round(float(raw_conf), 1)
                conf_src = "ML_MODEL"
            else:
                conf_val = round(float(s.get("strength") or s.get("score") or qs or 50.0), 1)
                conf_src = "SETUP_STRENGTH"

            top_setups.append({
                "symbol": str(s.get("symbol", "")),
                "signal": sw_dir,
                "quality_score": qs,
                "quality_grade": q_grade,
                "quality_source": q_source,
                "confidence": conf_val,
                "confidence_source": conf_src,
                "composite_rank": float(qs),
                "confluence_score": int(min(100, qs)),
                "entry": entry_p,
                "stop_loss": sl_p,
                "target": tp_p,
                "rr": f"{max(rr_val, 1.5):.1f}x",
                "risk_reward": max(rr_val, 1.5),
                "effective_rr": None,
                "thesis": str(s.get("thesis") or s.get("pattern") or "Multi-factor swing setup"),
                "trend": str(s.get("trend") or "TRENDING"),
                "regime": str(s.get("regime") or "SWING_DAILY"),
                "blockers": [],
                "session_badge": "LAST SESSION SWING",
                "is_off_hours_fallback": True,
            })
        if top_setups:
            fallback_applied = True
            fallback_source = "swing_shortlist"

    if not top_setups:
        try:
            dyn_sel_live = get_runtime_state("daily_selection:v1")
            dyn_top = _build_dynamic_selector_top_setups(dyn_sel_live)
            if dyn_top:
                top_setups = dyn_top
                fallback_applied = True
                fallback_source = "dynamic_selector"
        except Exception:
            pass

    if not top_setups and _persisted_signals_snapshot:
        for s in _persisted_signals_snapshot[:5]:
            sig = s.get("signal")
            if sig in ("LONG", "SHORT", "BUY", "SELL"):
                sig_norm = "LONG" if sig in ("LONG", "BUY") else "SHORT"
                qs = int(s.get("quality_score") or 70)
                q_grade = "A" if qs >= 75 else ("B" if qs >= 60 else "C")
                entry_p = float(s.get("entry") or s.get("entry_price") or s.get("close") or 0.0)
                sl_p = float(s.get("stop_loss") or s.get("sl") or 0.0)
                tp_p = float(s.get("target") or s.get("target_1") or s.get("t1") or 0.0)
                p_valid = (sig_norm == "LONG" and sl_p < entry_p < tp_p) or (sig_norm == "SHORT" and tp_p < entry_p < sl_p)
                r_d = abs(entry_p - sl_p)
                rw_d = abs(tp_p - entry_p)
                rr_val = round(rw_d / max(r_d, 0.01), 1) if p_valid and r_d > 0 and rw_d > 0 else 1.8
                top_setups.append({
                    "symbol": str(s.get("symbol", "")),
                    "signal": sig_norm,
                    "quality_score": qs,
                    "quality_grade": q_grade,
                    "confidence": float(s.get("confidence") or 65.0),
                    "composite_rank": float(qs),
                    "confluence_score": int(min(100, qs)),
                    "entry": entry_p,
                    "stop_loss": sl_p,
                    "target": tp_p,
                    "rr": f"{max(rr_val, 1.5):.1f}x",
                    "risk_reward": max(rr_val, 1.5),
                    "effective_rr": None,
                    "trend": str(s.get("trend") or "NEUTRAL"),
                    "regime": str(s.get("regime") or "LAST_SESSION"),
                    "blockers": [],
                    "session_badge": "LAST SESSION INTRADAY",
                    "is_off_hours_fallback": True,
                })
        if top_setups:
            fallback_applied = True
            fallback_source = "persisted_signals"

    # ── Honesty gate: a setup with unusable risk geometry is not a setup ─────
    from api.data_honesty import filter_valid_setups

    top_setups, rejected_setups = filter_valid_setups(top_setups)
    for rejected, reason in rejected_setups:
        if not rejected.get("is_off_hours_fallback") and reason != "missing_or_invalid_levels":
            rejected["blockers"] = list(rejected.get("blockers") or []) + [reason]
            rejected["invalid_levels"] = True
            avoid_list.append(rejected)
    if rejected_setups:
        avoid_list.sort(key=lambda item: item.get("composite_rank") or 0.0, reverse=True)

    _assign_setup_percentiles(top_setups)

    # ── Phase 4: opportunity timeline — record first-seen per actionable setup ─
    now_iso = _utc_iso()
    active_syms = {t["symbol"] for t in top_setups}
    for sym in list(_setup_first_seen.keys()):
        if sym not in active_syms:
            del _setup_first_seen[sym]
    for t in top_setups:
        sym = t["symbol"]
        if sym not in _setup_first_seen:
            _setup_first_seen[sym] = now_iso
        t["first_seen"] = _setup_first_seen[sym]

    # ── Phase 3: freshness age in minutes per setup ──────────────────────────
    now_ts = datetime.now()
    for t in top_setups:
        sym = t["symbol"]
        df = _market_data.get(sym)
        if df is not None and not df.empty:
            try:
                last_ts = df.iloc[-1]["timestamp"]
                if hasattr(last_ts, "to_pydatetime"):
                    last_ts = last_ts.to_pydatetime()
                if last_ts.tzinfo is not None:
                    last_ts = last_ts.replace(tzinfo=None)
                age_min = (now_ts - last_ts).total_seconds() / 60
                t["data_age_min"] = round(age_min, 1)
            except Exception:
                t["data_age_min"] = None
        else:
            t["data_age_min"] = None

    # ── Market guardrails ────────────────────────────────────────────────────
    feed_status = _get_feed_status()

    regime_counts: dict[str, int] = {"TRENDING": 0, "RANGING": 0, "HIGH_VOLATILITY": 0}
    for r in _regime_cache.values():
        k = str(r).upper()
        if k in regime_counts:
            regime_counts[k] += 1
    if sum(regime_counts.values()) == 0:
        try:
            from db.runtime_state import get_runtime_state
            snap_r = get_runtime_state("latest_market_snapshot")
            if snap_r and isinstance(snap_r, dict):
                for r_val in (snap_r.get("regimes") or {}).values():
                    k = str(r_val).upper()
                    if k in regime_counts:
                        regime_counts[k] += 1
        except Exception:
            pass
    regime_sum = sum(regime_counts.values())
    total_regimes = regime_sum or 1
    dominant_regime = max(regime_counts, key=lambda k: regime_counts[k]) if regime_sum > 0 else "UNKNOWN"

    # ── System / risk state ──────────────────────────────────────────────────
    engine = _get_engine()
    prices: dict[str, Any] = {}
    for sym, d in _market_data.items():
        if isinstance(d, pd.DataFrame) and not d.empty and "close" in d.columns:
            prices[sym] = {"close": float(d["close"].iloc[-1])}
        elif isinstance(d, dict) and "close" in d:
            prices[sym] = {"close": float(d["close"])}
    stats = engine.get_stats(current_prices=prices)
    risk = engine.get_risk_state()
    open_trades = len(engine.get_open_trades())

    # ── Learning overlay (advisory) ──────────────────────────────────────────
    learning_hint: dict | None = None
    try:
        learning_hint = _build_learning_overlay(
            {"insights": insights_for_cal}, insights_for_cal
        )
    except Exception:
        pass

    br = mood.get("breadth") or {}
    sigs_m = mood.get("signals") or {}
    sec_avg = float(mood.get("sector_avg_pct", 0) or 0)
    mood_raw = mood.get("score")
    why_hint = (
        f"Mood {mood.get('mood', 'NEUTRAL')} "
        f"({f'{float(mood_raw):.0f}/100' if mood_raw is not None else '—'}). "
        f"Gainers vs losers {br.get('gainers', 0)}:{br.get('losers', 0)}. "
        f"Signal bias {float(sigs_m.get('bias_pct', 0)):+.1f}%. "
        f"Sector avg move {sec_avg:+.2f}%."
    )

    # ── Phase 3: delta, sector rotation, index leadership ───────────────────
    current_mood_score = float(mood_raw) if mood_raw is not None else None
    current_signals_snapshot: dict = {}
    for symbol in list(_signal_cache.keys()):
        sig = _get_signal_for_symbol(symbol)
        if sig:
            current_signals_snapshot[symbol] = {
                "signal": str(sig.get("signal", "HOLD")).upper(),
                "quality_score": int(sig.get("quality_score", 0)),
                "confidence": float(sig.get("confidence", 0)),
            }

    delta = _compute_delta_since_last_refresh(
        current_signals_snapshot, current_mood_score
    )
    sector_rotation = _sector_rotation_summary()
    index_leadership = _index_leadership_summary()

    # Portfolio-aware caution flags
    heat_pct = round(float(risk.get("portfolio_heat_pct", 0)) * 100, 1)
    cb_active = bool(risk.get("circuit_breaker_active", False))
    consec_losses = int(risk.get("consecutive_losses", 0))
    portfolio_caution: dict = {
        "heat_warning": heat_pct >= 60,
        "heat_pct": heat_pct,
        "circuit_breaker_active": cb_active,
        "circuit_breaker_reason": str(risk.get("circuit_breaker_reason") or ""),
        "consecutive_losses": consec_losses,
        "caution_level": (
            "HIGH"
            if cb_active or heat_pct >= 80
            else "MEDIUM"
            if heat_pct >= 60 or consec_losses >= 3
            else "LOW"
        ),
        "caution_message": (
            "Circuit breaker active — no new trades recommended."
            if cb_active
            else f"Portfolio heat at {heat_pct:.0f}% — reduce position sizing."
            if heat_pct >= 60
            else f"{consec_losses} consecutive losses — consider smaller sizes."
            if consec_losses >= 3
            else ""
        ),
    }

    # Update snapshot for next delta computation
    _last_intelligence_snapshot["signals"] = current_signals_snapshot
    _last_intelligence_snapshot["mood_score"] = current_mood_score
    _last_intelligence_snapshot["captured_at"] = _utc_iso()

    updated_at = _utc_iso()
    truly_actionable = [
        t for t in top_setups
        if not t.get("stale")
        and not t.get("blockers")
        and not t.get("invalid_levels")
        and not t.get("is_off_hours_fallback")
    ]
    actionable_count = len(truly_actionable) if is_market_live else 0

    result = {
        "top_setups": top_setups[:5],
        "avoid_list": avoid_list[:5],
        "ranking_meta": {
            "total_tracked": max(len(signals_to_process), len(top_setups), len(avoid_list)),
            "actionable": actionable_count,
            "blocked_high_quality": len(avoid_list),
            "fallback_applied": fallback_applied,
            "fallback_source": fallback_source,
            "session_state": "LIVE" if is_market_live else "EOD",
            "scoring_version": "phase7_v3",
            "scoring_summary": (
                "Composite blends quality, confidence, and context; freshness decay; "
                "asymmetric R:R expectancy & directional geometry; multi-factor confluence; "
                "entry pocket proximity vs direction-aware chase/adverse penalties; "
                "and strict live guardrails (target-hit/stopped-out/macro-conflict/chase/expectancy filters)."
            ),
        },
        "market_guardrails": {
            "mood": mood.get("mood", "NEUTRAL"),
            "mood_score": (
                round(current_mood_score, 1) if current_mood_score is not None else None
            ),
            "breadth_split": mood.get("breadth_signal_split", {}),
            "regime_summary": {
                "dominant": dominant_regime,
                "counts": regime_counts,
                "pct_trending": round(
                    regime_counts["TRENDING"] / total_regimes * 100, 1
                ),
            },
            "feed_status": feed_status,
            "sector_avg_pct": round(sec_avg, 2),
            "why_market_hint": why_hint,
        },
        "system_state": {
            "capital": round(float(stats.get("capital", 100000)), 2),
            "total_pnl": round(float(stats.get("total_pnl", 0)), 2),
            "open_trades": open_trades,
            "circuit_breaker_active": cb_active,
            "circuit_breaker_reason": str(risk.get("circuit_breaker_reason") or ""),
            "portfolio_heat_pct": heat_pct,
            "daily_drawdown_pct": round(float(risk.get("daily_loss_pct", 0)) * 100, 2),
            "consecutive_losses": consec_losses,
            "last_market_refresh": (
                _utc_iso(_last_refresh)
                if _last_refresh != datetime.min
                else _persisted_signals_updated_at
            ),
        },
        "learning_overlay": learning_hint,
        "delta": delta,
        "sector_rotation": sector_rotation,
        "index_leadership": index_leadership,
        "portfolio_caution": portfolio_caution,
        "updated_at": updated_at,
    }
    try:
        from db.runtime_state import get_runtime_state as _get_rs
        _dyn = _get_rs("daily_selection:v1")
        if isinstance(_dyn, dict) and _dyn:
            result["dynamic_selector"] = _dyn
    except Exception:
        pass
    _cached_overview_intelligence = result
    _cached_overview_time = time.monotonic()
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state("latest_overview_intelligence:v1", result)
    except Exception as exc:
        logger.debug("[Service] DB overview snapshot save skipped: %s", exc)
    del signals_to_process
    if os.getenv("LIGHTWEIGHT_API_MODE", "false").strip().lower() in ("1", "true", "yes", "on"):
        _force_free_memory()
    return result


# ── Phase 6: Crypto intelligence caches ───────────────────────────────────────
# Keyed futures context snapshot: symbol → {funding_rate, oi, basis, …}
_crypto_futures_cache: dict[str, dict] = {}
_crypto_futures_updated_at: datetime | None = None
# 4h HTF trend label per symbol, used by the MTF confluence gate (A1).
# Values: "BULLISH" / "BEARISH" / "NEUTRAL" / None (= unknown / not fetched).
_crypto_htf4_trend: dict[str, str | None] = {}
# Crypto-specific first-seen tracker for opportunity timeline
_crypto_setup_first_seen: dict[str, str] = {}
# Crypto theme classification
_CRYPTO_THEMES: dict[str, str] = {
    "BTC/USDT": "Store of Value",
    "ETH/USDT": "Smart Contract L1",
    "SOL/USDT": "Smart Contract L1",
    "BNB/USDT": "Exchange Token",
    "XRP/USDT": "Payments",
    "ADA/USDT": "Smart Contract L1",
    "AVAX/USDT": "Smart Contract L1",
    "DOT/USDT": "Interoperability",
    "MATIC/USDT": "Scaling L2",
    "LINK/USDT": "Oracle",
    "UNI/USDT": "DeFi",
    "DOGE/USDT": "Meme",
    "SHIB/USDT": "Meme",
    "LTC/USDT": "Payments",
    "ATOM/USDT": "Interoperability",
}
_BINANCE_FAPI_BASE = "https://fapi.binance.com/fapi/v1"


def _fetch_binance_futures_context(symbols: list[str]) -> dict[str, dict]:
    """
    Phase 6 – Futures-context layer.
    Fetches funding rate + open interest from Binance public futures endpoints.
    Advisory only — never implies broker-grade precision.
    Degrades gracefully: returns {} on any failure.
    """
    import json as _json
    import urllib.request

    from agents.data_ingestion.binance_http import (
        extract_http_status,
        is_host_in_cooldown,
        log_geo_cooldown_once,
        mark_host_geo_blocked,
    )

    result: dict[str, dict] = {}
    if is_host_in_cooldown(_BINANCE_FAPI_BASE):
        return result

    # Convert CCXT format BTC/USDT → BTCUSDT for Binance REST
    def _to_binance(sym: str) -> str:
        return sym.replace("/", "")

    funding_data: dict[str, dict] = {}
    oi_data: dict[str, dict] = {}

    # Bulk premium index endpoint (funding, mark price, index price)
    try:
        url = f"{_BINANCE_FAPI_BASE}/premiumIndex"
        with urllib.request.urlopen(url, timeout=6) as resp:
            raw = _json.loads(resp.read().decode())
        if isinstance(raw, list):
            for item in raw:
                sym_b = str(item.get("symbol", ""))
                funding_data[sym_b] = item
    except Exception as exc:
        status = extract_http_status(exc)
        if status in (403, 418, 429, 451):
            mark_host_geo_blocked(_BINANCE_FAPI_BASE, status_code=status)
            log_geo_cooldown_once(
                logger,
                f"binance_fapi_{status}",
                "Binance FAPI %s geo/rate limited (HTTP %s); pausing futures context calls for 1h.",
                _BINANCE_FAPI_BASE,
                status,
            )
            return result
        logger.warning("Binance FAPI premiumIndex failed: %s", exc)

    # Bulk open interest — no key needed, public
    for sym in symbols:
        bsym = _to_binance(sym)
        try:
            url = f"{_BINANCE_FAPI_BASE}/openInterest?symbol={bsym}"
            with urllib.request.urlopen(url, timeout=6) as resp:
                raw = _json.loads(resp.read().decode())
            if isinstance(raw, dict):
                oi_data[bsym] = raw
        except Exception as exc:
            status = extract_http_status(exc)
            if status in (403, 418, 429, 451):
                mark_host_geo_blocked(_BINANCE_FAPI_BASE, status_code=status)
                log_geo_cooldown_once(
                    logger,
                    f"binance_fapi_oi_{status}",
                    "Binance FAPI openInterest geo/rate limited (HTTP %s); pausing futures context calls for 1h.",
                    status,
                )
                break
            # silently skip individual symbol failures; spot signal still works

    for sym in symbols:
        bsym = _to_binance(sym)
        fi = funding_data.get(bsym, {})
        oi = oi_data.get(bsym, {})
        try:
            fr = float(fi.get("lastFundingRate") or 0.0)
        except Exception:
            fr = 0.0
        try:
            oi_val = float(oi.get("openInterest") or 0.0)
        except Exception:
            oi_val = 0.0

        # Basis: mark price - index price (positive = futures premium)
        mark = 0.0
        try:
            mark = float(fi.get("markPrice") or 0.0)
            index_p = float(fi.get("indexPrice") or mark)
            basis_pct = ((mark - index_p) / index_p * 100) if index_p > 0 else 0.0
        except Exception:
            basis_pct = 0.0

        # Binance /fapi/v1/openInterest reports base-asset units; multiply by mark price for USD notional
        oi_usd = (oi_val * mark) if (oi_val > 0 and mark > 0) else 0.0
        oi_metric = oi_usd if oi_usd > 0 else oi_val

        # Advisory funding annotation
        if fr > 0.001:
            fr_label = "HIGH_POSITIVE"  # longs paying — risk of washout
        elif fr < -0.001:
            fr_label = "HIGH_NEGATIVE"  # shorts paying — squeeze potential
        elif abs(fr) < 0.0002:
            fr_label = "NEUTRAL"
        else:
            fr_label = "MODERATE"

        oi_label = "HIGH" if oi_metric > 1e9 else "MODERATE" if oi_metric > 1e8 else "LOW"

        result[sym] = {
            "symbol": sym,
            "funding_rate": round(fr, 6),
            "funding_rate_pct": round(fr * 100, 4),
            "funding_label": fr_label,
            "open_interest": oi_val,
            "open_interest_usd": round(oi_usd, 2) if oi_usd > 0 else None,
            "oi_label": oi_label,
            "basis_pct": round(basis_pct, 4),
            "advisory": True,
            "source": "Binance FAPI public",
        }

    return result


def _crypto_futures_modifier(sym: str, signal_label: str) -> tuple[float, str | None]:
    """
    Phase 6 – futures modifier for composite score: ±4 pts advisory adjustment.
    Returns (score_delta, hint_message).
    """
    fc = _crypto_futures_cache.get(sym, {})
    if not fc:
        return 0.0, None
    fr_label = fc.get("funding_label", "NEUTRAL")
    hint: str | None = None
    delta = 0.0
    if signal_label == "LONG" and fr_label == "HIGH_NEGATIVE":
        delta += 3.0
        hint = "Shorts paying — squeeze potential"
    elif signal_label == "LONG" and fr_label == "HIGH_POSITIVE":
        delta -= 3.0
        hint = "Longs crowded — washout risk"
    elif signal_label == "SHORT" and fr_label == "HIGH_POSITIVE":
        delta += 3.0
        hint = "Longs crowded — reversion potential"
    elif signal_label == "SHORT" and fr_label == "HIGH_NEGATIVE":
        delta -= 3.0
        hint = "Shorts crowded — squeeze risk"
    return delta, hint


def _build_lightweight_crypto_candidates(usdt_tickers: list[dict]) -> dict[str, dict]:
    """
    Build lightweight spot crypto signal candidates when _signal_cache lacks `/` entries
    (e.g. Box A LIGHTWEIGHT_API_MODE=true or NSE Focus Mode). Reuses Binance public
    24h tickers + 1h klines with bounded concurrency and zero ML/pandas overhead.
    """
    candidates: dict[str, dict] = {}
    if _persisted_signals_snapshot:
        for row in _persisted_signals_snapshot:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            if "/" not in sym:
                continue
            candidates[sym] = dict(row)
        if candidates:
            return candidates

    if not usdt_tickers:
        return candidates

    from concurrent.futures import ThreadPoolExecutor
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    ticker_by_pair = {str(t.get("symbol") or ""): t for t in usdt_tickers if isinstance(t, dict)}
    core_symbols = [
        s for s in getattr(settings, "CRYPTO_SYMBOLS", ["BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT", "DOGE/USDT", "ADA/USDT", "AVAX/USDT"])
        if "/" in s and s.replace("/", "") in ticker_by_pair
    ][:8]
    if not core_symbols:
        return candidates

    def _eval_one(sym_ccxt: str) -> tuple[str, dict] | None:
        bsym = sym_ccxt.replace("/", "")
        ticker = ticker_by_pair.get(bsym, {})
        kraw = fetch_binance_spot_json(
            f"/api/v3/klines?symbol={bsym}&interval=1h&limit=60",
            timeout=4.0,
            log=logger,
            context_label="crypto_cockpit_lite",
        )
        if not isinstance(kraw, list) or len(kraw) < 25:
            return None
        highs = [float(r[2]) for r in kraw if isinstance(r, list) and len(r) > 5]
        lows = [float(r[3]) for r in kraw if isinstance(r, list) and len(r) > 5]
        closes = [float(r[4]) for r in kraw if isinstance(r, list) and len(r) > 5]
        vols = [float(r[5]) for r in kraw if isinstance(r, list) and len(r) > 5]
        if len(closes) < 25 or closes[-1] <= 0:
            return None

        # Wilder/simple RSI-14
        gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(-14, 0)]
        losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(-14, 0)]
        avg_g = sum(gains) / 14.0
        avg_l = sum(losses) / 14.0
        rsi = 100.0 - (100.0 / (1.0 + avg_g / avg_l)) if avg_l > 0 else 100.0
        ema20 = sum(closes[-20:]) / 20.0
        ema50 = sum(closes[-min(50, len(closes)):]) / min(50, len(closes))
        tr_vals = [
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            for i in range(-14, 0)
        ]
        atr = max(sum(tr_vals) / 14.0, closes[-1] * 0.004)
        avg_vol20 = sum(vols[-20:]) / 20.0 if len(vols) >= 20 else (sum(vols) / max(len(vols), 1))
        vol_ratio = (vols[-1] / avg_vol20) if avg_vol20 > 0 else 1.0
        pct_24h = float(ticker.get("priceChangePercent") or 0.0)
        close = closes[-1]

        bull_score = 0.0
        if close > ema20:
            bull_score += 1.0
        else:
            bull_score -= 1.0
        if ema20 > ema50:
            bull_score += 0.8
        else:
            bull_score -= 0.8
        if pct_24h >= 1.5:
            bull_score += 0.7
        elif pct_24h <= -1.5:
            bull_score -= 0.7
        if rsi < 35:
            bull_score += 0.7
        elif rsi > 68:
            bull_score -= 0.7

        if bull_score >= 1.2:
            signal_label = "LONG"
            trend = "BULLISH"
            sl = close - 1.5 * atr
            tp = close + 3.0 * atr
        elif bull_score <= -1.2:
            signal_label = "SHORT"
            trend = "BEARISH"
            sl = close + 1.5 * atr
            tp = close - 3.0 * atr
        else:
            signal_label = "HOLD"
            trend = "NEUTRAL"
            sl = close - 1.5 * atr
            tp = close + 2.5 * atr

        qs = int(max(30, min(88, round(46 + abs(bull_score) * 11 + min(vol_ratio, 2.5) * 4))))
        conf = float(max(32, min(88, round(40 + abs(bull_score) * 12 + min(abs(pct_24h), 10) * 1.1))))
        grade = "A" if qs >= 75 else "B" if qs >= 60 else "C" if qs >= 45 else "D"
        return sym_ccxt, {
            "symbol": sym_ccxt,
            "close": close,
            "signal": signal_label,
            "quality_score": qs,
            "quality_grade": grade,
            "confidence": conf,
            "context_score": 0.0,
            "drift_detected": False,
            "event_risk_active": False,
            "skip_reason": "",
            "stale": False,
            "trend": trend,
            "regime": "HIGH_VOLATILITY" if abs(pct_24h) >= 5.0 else "TRENDING" if abs(bull_score) >= 1.8 else "RANGING",
            "rsi": round(rsi, 2),
            "entry": close,
            "stop_loss": sl,
            "target": tp,
            "conflict": {"has_conflict": False},
            "volume_ratio_20": round(vol_ratio, 2),
            "source": "BINANCE_LIGHTWEIGHT_1H",
        }

    with ThreadPoolExecutor(max_workers=5) as pool:
        for res in pool.map(_eval_one, core_symbols):
            if res:
                candidates[res[0]] = res[1]
    return candidates


def _compute_crypto_intelligence() -> dict:
    """
    Phase 6 – aggregated crypto decision-cockpit payload.
    Mirrors the NSE intelligence contract so the frontend can reuse cockpit patterns.
    """
    global _crypto_futures_updated_at
    top_setups: list[dict] = []
    premium_pool: list[dict] = []
    exploratory_pool: list[dict] = []
    avoid_list: list[dict] = []

    # None = ticker fetch failed, so we have no reading to report. The frontend
    # renders '—' instead of a fabricated neutral 50.
    mood_score: float | None = None
    mood_label = "UNKNOWN"
    btc_pct = 0.0
    eth_pct = 0.0
    gainers_n = 0
    losers_n = 0
    usdt: list[dict] = []

    # ── Market mood from live ticker (best-effort, geo-block safe) ────────────
    try:
        from agents.data_ingestion.binance_http import fetch_binance_spot_json

        raw_t = fetch_binance_spot_json(
            "/api/v3/ticker/24hr",
            timeout=6.0,
            log=logger,
            context_label="crypto_mood",
        )
        if isinstance(raw_t, list):
            usdt = [
                t
                for t in raw_t
                if isinstance(t, dict)
                and str(t.get("symbol", "")).endswith("USDT")
                and float(t.get("quoteVolume") or 0) > 1_000_000
                and not any(
                    k in str(t.get("symbol", ""))
                    for k in ("DOWN", "UP", "BEAR", "BULL")
                )
            ]
            gainers_n = sum(
                1 for t in usdt if float(t.get("priceChangePercent") or 0) > 0
            )
            losers_n = sum(
                1 for t in usdt if float(t.get("priceChangePercent") or 0) < 0
            )
            total = gainers_n + losers_n or 1
            breadth_ratio = (gainers_n - losers_n) / total
            btc_ticker = next((t for t in usdt if t.get("symbol") == "BTCUSDT"), {})
            eth_ticker = next((t for t in usdt if t.get("symbol") == "ETHUSDT"), {})
            btc_pct = float(btc_ticker.get("priceChangePercent") or 0)
            eth_pct = float(eth_ticker.get("priceChangePercent") or 0)
            # Combined mood: weighted BTC + breadth
            raw_mood = btc_pct * 0.5 + breadth_ratio * 50
            mood_score = max(0.0, min(100.0, 50.0 + raw_mood))
            if btc_pct > 3 and breadth_ratio > 0.2:
                mood_label = "BULLISH"
            elif btc_pct < -3 and breadth_ratio < -0.2:
                mood_label = "BEARISH"
            elif btc_pct > 1 or breadth_ratio > 0.1:
                mood_label = "CAUTIOUS_BULLISH"
            elif btc_pct < -1 or breadth_ratio < -0.1:
                mood_label = "CAUTIOUS_BEARISH"
        del raw_t
    except Exception as exc:
        logger.warning("Crypto mood fetch failed in intelligence: %s", exc)

    # ── Fear & Greed ─────────────────────────────────────────────────────────
    fg_value: int | None = None
    try:
        import json as _jj2
        import urllib.request as _ur2

        fg_raw = _jj2.loads(
            _ur2.urlopen("https://api.alternative.me/fng/?limit=1", timeout=5)
            .read()
            .decode()
        )
        if isinstance(fg_raw, dict):
            fg_s = (fg_raw.get("data") or [{}])[0].get("value")
            fg_value = int(fg_s) if fg_s is not None else None
    except Exception:
        pass

    # ── Signals from the in-memory cache (aligned with NSE flow) ────────────
    now_iso = _utc_iso()
    now_ts = datetime.now()
    active_syms: set[str] = set()

    q_floor = max(0, int(getattr(settings, "CRYPTO_QUALITY_FLOOR", 45) or 45))
    c_floor = float(getattr(settings, "CRYPTO_CONF_FLOOR", 35) or 35)
    q_rel = max(0, int(getattr(settings, "CRYPTO_QUALITY_FLOOR_RELAXED", 40) or 40))
    c_rel = float(getattr(settings, "CRYPTO_CONF_FLOOR_RELAXED", 28) or 28)
    if q_rel > q_floor:
        q_rel = q_floor
    if c_rel > c_floor:
        c_rel = c_floor
    sparse_enabled = bool(getattr(settings, "CRYPTO_SPARSE_FILL_ENABLED", True))
    sparse_target = max(1, int(getattr(settings, "CRYPTO_SPARSE_TARGET", 5) or 5))

    signal_rows: dict[str, dict] = {}
    for sym_ccxt in list(_signal_cache.keys()):
        if "/" not in sym_ccxt:
            continue  # skip NSE symbols
        sig = _get_signal_for_symbol(sym_ccxt)
        if sig:
            signal_rows[sym_ccxt] = sig

    if not signal_rows:
        signal_rows = _build_lightweight_crypto_candidates(usdt)

    # Refresh futures context on demand when live spot feed succeeded and cache is empty/stale.
    if usdt and (
        not _crypto_futures_cache
        or _crypto_futures_updated_at is None
        or (now_ts - _crypto_futures_updated_at).total_seconds() > 180
    ):
        try:
            target_fut_syms = list(signal_rows.keys())[:10] or list(getattr(settings, "CRYPTO_SYMBOLS", []))[:8]
            fresh_fut = _fetch_binance_futures_context(target_fut_syms)
            if fresh_fut:
                _crypto_futures_cache.update(fresh_fut)
                _crypto_futures_updated_at = datetime.now()
        except Exception:
            pass

    for sym_ccxt, sig in signal_rows.items():

        signal_label = str(sig.get("signal", "HOLD")).upper()
        quality_score = int(sig.get("quality_score", 0))
        confidence = float(sig.get("confidence", 0))
        context_score = float(sig.get("context_score") or 0)
        drift = bool(sig.get("drift_detected", False))
        event_risk = bool(sig.get("event_risk_active", False))
        stale = bool(sig.get("stale", False))
        skip_reason = str(sig.get("skip_reason") or "").strip()
        cp = sig.get("conflict", {})
        has_conflict = bool(cp.get("has_conflict")) if isinstance(cp, dict) else False

        # Composite: reuse Phase 5 framework
        # Composite scoring needs a number, so an unknown mood contributes a
        # neutral 50/100 bias here. The reported payload still says None.
        mood_dict: dict = {
            "mood": mood_label,
            "score": mood_score if mood_score is not None else 50.0,
            "signals": {"bias_pct": (btc_pct if signal_label == "LONG" else -btc_pct)},
        }
        composite, rank_explain = _phase2_composite_score(sig, mood_dict)
        conf_n, conf_factors = _confluence_for_setup(sig, mood_dict)

        # Phase 6: futures modifier
        futures_delta, futures_hint = _crypto_futures_modifier(sym_ccxt, signal_label)
        composite = max(0.0, min(100.0, composite + futures_delta))
        if futures_hint:
            rank_explain["futures_hint"] = futures_hint
            rank_explain["futures_delta"] = round(futures_delta, 2)

        trend = str(sig.get("trend", "NEUTRAL")).replace("TrendDirection.", "").upper()
        regime = str(sig.get("regime", "RANGING")).upper()
        rsi = sig.get("rsi")
        thesis_parts: list[str] = []
        if "BULL" in trend:
            thesis_parts.append("Uptrend")
        elif "BEAR" in trend:
            thesis_parts.append("Downtrend")
        if regime == "TRENDING":
            thesis_parts.append("Trending")
        if rsi is not None:
            if float(rsi) < 30:
                thesis_parts.append(f"RSI oversold ({float(rsi):.0f})")
            elif float(rsi) > 70:
                thesis_parts.append(f"RSI overbought ({float(rsi):.0f})")
        if futures_hint:
            thesis_parts.append(futures_hint)
        if context_score > 0.15:
            thesis_parts.append("Positive news")
        elif context_score < -0.15:
            thesis_parts.append("Negative news")
        thesis = ", ".join(thesis_parts) if thesis_parts else "Mixed conditions"

        entry_val = sig.get("entry")
        sl_val = sig.get("stop_loss")
        tp_val = sig.get("target")
        close_val = sig.get("close")
        prec = price_decimals(float(entry_val)) if entry_val is not None else (price_decimals(float(close_val)) if close_val is not None else 2)
        entry_val = round(float(entry_val), prec) if entry_val is not None else None
        sl_val = round(float(sl_val), prec) if sl_val is not None else None
        tp_val = round(float(tp_val), prec) if tp_val is not None else None
        if entry_val is not None:
            if sl_val is not None and sl_val == entry_val:
                sl_val = None
            if tp_val is not None and tp_val == entry_val:
                tp_val = None

        rr_label = "—"
        if entry_val and sl_val and tp_val:
            rd = abs(float(entry_val) - float(sl_val))
            rw = abs(float(tp_val) - float(entry_val))
            if rd > 0 and rw > 0:
                rr_label = f"1:{rw / rd:.1f}"

        # Freshness
        data_age_min: float | None = None
        df = _market_data.get(sym_ccxt)
        if df is not None and not df.empty:
            try:
                last_ts = df.iloc[-1]["timestamp"]
                if hasattr(last_ts, "to_pydatetime"):
                    last_ts = last_ts.to_pydatetime()
                if last_ts.tzinfo is not None:
                    last_ts = last_ts.replace(tzinfo=None)
                data_age_min = round((now_ts - last_ts).total_seconds() / 60, 1)
            except Exception:
                pass

        # Crypto Phase 1 — volume confirmation (A2)
        # Pulls volume_ratio_20 (already populated by calculate_indicators) from
        # the most recent bar. Missing/NaN → ratio=None → gate is skipped.
        volume_ratio: float | None = None
        if df is not None and not df.empty and "volume_ratio_20" in df.columns:
            try:
                raw_vr = df.iloc[-1]["volume_ratio_20"]
                if pd.notna(raw_vr):
                    volume_ratio = float(raw_vr)
            except Exception:
                volume_ratio = None
        if volume_ratio is None and sig.get("volume_ratio_20") is not None:
            try:
                vr_sig = float(sig.get("volume_ratio_20"))
                if not math.isnan(vr_sig):
                    volume_ratio = vr_sig
            except (TypeError, ValueError):
                pass

        # Crypto Phase 1 — funding rate hard gate inputs (A4)
        # Pulls the raw (per-interval) funding rate from the futures cache.
        # A missing entry → funding_rate=None → gate is skipped for that symbol.
        futures_raw = _crypto_futures_cache.get(sym_ccxt, {}) or {}
        funding_rate: float | None = None
        if "funding_rate" in futures_raw:
            try:
                funding_rate = float(futures_raw.get("funding_rate"))
            except (TypeError, ValueError):
                funding_rate = None

        # Crypto Phase 1 — MTF confluence input (A1).
        # Pulls the cached 4h trend label (populated by _refresh_market_data).
        # Missing value → gate skipped for this symbol (same pattern as A2/A4).
        mtf_trend_4h = _crypto_htf4_trend.get(sym_ccxt)
        if isinstance(mtf_trend_4h, str):
            mtf_trend_4h = mtf_trend_4h.upper() or None

        # First-seen for timeline
        if signal_label in ("LONG", "SHORT"):
            active_syms.add(sym_ccxt)
            if sym_ccxt not in _crypto_setup_first_seen:
                _crypto_setup_first_seen[sym_ccxt] = now_iso

        entry_data: dict = {
            "symbol": sym_ccxt,
            "signal": signal_label,
            "quality_score": quality_score,
            "quality_grade": sig.get("quality_grade", "D"),
            "confidence": round(confidence, 1),
            "composite_rank": round(composite, 1),
            "confluence_score": conf_n,
            "confluence_factors": conf_factors,
            "rank_explain": rank_explain,
            "rr": rr_label,
            "entry": entry_val,
            "stop_loss": sl_val,
            "target": tp_val,
            "close": sig.get("close"),
            "rsi": rsi,
            "regime": regime,
            "trend": trend,
            "context_score": round(context_score, 3),
            "thesis": thesis,
            "stale": stale,
            "drift_detected": drift,
            "event_risk": event_risk,
            "data_age_min": data_age_min,
            "theme": _CRYPTO_THEMES.get(sym_ccxt, "Other"),
            "futures_context": _crypto_futures_cache.get(sym_ccxt, {}),
            "first_seen": _crypto_setup_first_seen.get(sym_ccxt),
            "volume_ratio": round(volume_ratio, 2)
            if volume_ratio is not None
            else None,
            "funding_rate": round(funding_rate, 6)
            if funding_rate is not None
            else None,
            "mtf_trend_4h": mtf_trend_4h,
        }

        # Crypto Phase 1 — accuracy gates.
        # Computed as hard gates (move the setup from top_setups → avoid_list
        # with an explicit blocker tag) so the UI can still show it but the
        # user knows why it was blocked. This implements A2 + A4.
        gate_blockers: list[str] = []

        # A2 — volume confirmation gate
        if (
            signal_label in ("LONG", "SHORT")
            and getattr(settings, "CRYPTO_VOL_GATE_ENABLED", True)
            and volume_ratio is not None
        ):
            vr_min = float(getattr(settings, "CRYPTO_VOL_MIN_RATIO", 1.30) or 0.0)
            if vr_min > 0 and volume_ratio < vr_min:
                gate_blockers.append(f"low_volume({volume_ratio:.2f}<{vr_min:.2f})")

        # A4 — funding rate hard gates (asymmetric for LONG vs SHORT)
        if (
            signal_label in ("LONG", "SHORT")
            and getattr(settings, "CRYPTO_FUNDING_GATE_ENABLED", True)
            and funding_rate is not None
        ):
            max_long = float(
                getattr(settings, "CRYPTO_FUNDING_MAX_LONG", 0.0005) or 0.0
            )
            min_short = float(
                getattr(settings, "CRYPTO_FUNDING_MIN_SHORT", -0.0005) or 0.0
            )
            if signal_label == "LONG" and funding_rate > max_long:
                gate_blockers.append(f"crowded_longs(funding={funding_rate:.4%})")
            elif signal_label == "SHORT" and funding_rate < min_short:
                gate_blockers.append(f"crowded_shorts(funding={funding_rate:.4%})")

        # A1 — MTF (4h) confluence gate.
        # Relaxed mode (default): block only when 4h trend is *opposite* to
        #   the signal direction. NEUTRAL 4h passes (avoids over-blocking).
        # Strict mode: require exact 4h match (BULLISH for LONG, BEARISH for
        #   SHORT). NEUTRAL 4h → blocked.
        # Missing 4h trend → gate skipped (graceful degradation).
        if (
            signal_label in ("LONG", "SHORT")
            and getattr(settings, "CRYPTO_MTF_GATE_ENABLED", True)
            and mtf_trend_4h in ("BULLISH", "BEARISH", "NEUTRAL")
        ):
            strict = bool(getattr(settings, "CRYPTO_MTF_STRICT", False))
            if signal_label == "LONG":
                blocked_mtf = mtf_trend_4h == "BEARISH" or (
                    strict and mtf_trend_4h != "BULLISH"
                )
            else:  # SHORT
                blocked_mtf = mtf_trend_4h == "BULLISH" or (
                    strict and mtf_trend_4h != "BEARISH"
                )
            if blocked_mtf:
                gate_blockers.append(f"mtf_conflict(4h={mtf_trend_4h.lower()})")

        meets_strict = quality_score >= q_floor and confidence >= c_floor
        meets_relaxed = (
            sparse_enabled and quality_score >= q_rel and confidence >= c_rel
        )

        if (
            signal_label in ("LONG", "SHORT")
            and not stale
            and (meets_strict or meets_relaxed)
        ):
            tier = "premium" if meets_strict else "exploratory"
            entry_data["tier"] = tier
            blockers: list[str] = []
            if drift:
                blockers.append("drift_detected")
            if event_risk:
                blockers.append("event_risk")
            if has_conflict:
                blockers.append("signal_conflict")
            # Phase-1 gates: any active blocker bumps to avoid_list
            blockers.extend(gate_blockers)
            entry_data["blockers"] = blockers
            if gate_blockers:
                avoid_list.append(entry_data)
            elif tier == "premium":
                premium_pool.append(entry_data)
            else:
                exploratory_pool.append(entry_data)
        elif signal_label == "SKIP" and quality_score >= 55:
            blockers = []
            if skip_reason:
                blockers.append(skip_reason)
            if drift:
                blockers.append("drift_detected")
            if event_risk:
                blockers.append("event_risk")
            if has_conflict:
                blockers.append("signal_conflict")
            if stale:
                blockers.append("stale_data")
            entry_data["blockers"] = blockers or ["quality_gate"]
            avoid_list.append(entry_data)

    # Evict stale first-seen entries
    for s in list(_crypto_setup_first_seen.keys()):
        if s not in active_syms:
            del _crypto_setup_first_seen[s]

    premium_pool.sort(key=lambda x: x["composite_rank"], reverse=True)
    exploratory_pool.sort(key=lambda x: x["composite_rank"], reverse=True)
    avoid_list.sort(key=lambda x: x["composite_rank"], reverse=True)

    top_setups = list(premium_pool)
    sparse_fill_applied = False
    if sparse_enabled and len(top_setups) < sparse_target and exploratory_pool:
        seen_syms = {t["symbol"] for t in top_setups}
        for row in exploratory_pool:
            if len(top_setups) >= sparse_target:
                break
            sym = row["symbol"]
            if sym in seen_syms:
                continue
            top_setups.append(row)
            seen_syms.add(sym)
            sparse_fill_applied = True

    _assign_setup_percentiles(top_setups)

    # ── Theme leadership ─────────────────────────────────────────────────────
    themes: dict[str, list[float]] = {}
    for sym_ccxt, sig in signal_rows.items():
        theme = _CRYPTO_THEMES.get(sym_ccxt, "Other")
        qs = int(sig.get("quality_score") or 0)
        themes.setdefault(theme, []).append(float(qs))
    theme_leadership = [
        {"theme": th, "avg_qs": round(float(np.mean(vals)), 1), "count": len(vals)}
        for th, vals in themes.items()
        if vals
    ]
    theme_leadership.sort(key=lambda x: x["avg_qs"], reverse=True)

    # ── Futures context snapshot (last refresh or live) ───────────────────────
    futures_freshness = (
        _crypto_futures_updated_at.isoformat() if _crypto_futures_updated_at else None
    )
    top_syms_set = {s["symbol"] for s in top_setups[:5]}
    futures_summary: list[dict] = [
        v
        for v in _crypto_futures_cache.values()
        if v.get("symbol") in top_syms_set
    ]
    if not futures_summary and _crypto_futures_cache:
        fallback_order = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT")
        futures_summary = [
            _crypto_futures_cache[sym]
            for sym in fallback_order
            if sym in _crypto_futures_cache
        ][:5] or list(_crypto_futures_cache.values())[:5]

    why_hint = (
        f"BTC {btc_pct:+.2f}%, ETH {eth_pct:+.2f}%. "
        f"Breadth: {gainers_n} gainers vs {losers_n} losers. "
        f"Fear & Greed: {fg_value if fg_value is not None else '—'}. "
        f"Mood: {mood_label} "
        f"({f'{mood_score:.0f}/100' if mood_score is not None else '—'})."
    )

    payload_out = {
        "top_setups": top_setups[:5],
        "avoid_list": avoid_list[:5],
        "market_guardrails": {
            "mood": mood_label,
            "mood_score": round(mood_score, 1) if mood_score is not None else None,
            "btc_24h_pct": round(btc_pct, 2),
            "eth_24h_pct": round(eth_pct, 2),
            "breadth_gainers": gainers_n,
            "breadth_losers": losers_n,
            "fear_greed": fg_value,
            "why_market_hint": why_hint,
        },
        "futures_context": {
            "per_symbol": futures_summary,
            "updated_at": futures_freshness,
            "source": "Binance FAPI public (advisory)",
        },
        "theme_leadership": theme_leadership[:6],
        "ranking_meta": {
            "total_tracked": len(signal_rows),
            # Same definition as the NSE cockpit: stale or blocked rows are
            # tracked but not actionable, so the count can't be inflated by a
            # sparse-fill row that only exists to avoid an empty card.
            "actionable": sum(
                1
                for t in top_setups
                if not t.get("stale") and not t.get("blockers")
            ),
            "blocked_high_quality": len(avoid_list),
            "scoring_version": "crypto_phase6_v2",
            "sparse_fill_enabled": sparse_enabled,
            "sparse_fill_applied": sparse_fill_applied,
            "sparse_target": sparse_target,
            "tier_premium_count": sum(
                1 for t in top_setups if t.get("tier") == "premium"
            ),
            "tier_exploratory_count": sum(
                1 for t in top_setups if t.get("tier") == "exploratory"
            ),
            "quality_floor": q_floor,
            "confidence_floor": c_floor,
            "quality_floor_relaxed": q_rel,
            "confidence_floor_relaxed": c_rel,
        },
        "updated_at": now_iso,
    }
    if os.getenv("LIGHTWEIGHT_API_MODE", "false").strip().lower() in ("1", "true", "yes", "on"):
        del premium_pool, exploratory_pool, themes
        _force_free_memory()
    return payload_out


async def _refresh_crypto_futures_context() -> None:
    """
    Phase 6 – background refresh of futures context for all CRYPTO_SYMBOLS.
    Called from background task; silently degrades on failure.
    """
    global _crypto_futures_cache, _crypto_futures_updated_at
    try:
        new_ctx = await asyncio.to_thread(
            _fetch_binance_futures_context, settings.CRYPTO_SYMBOLS
        )
        if new_ctx:
            _crypto_futures_cache.update(new_ctx)
            _crypto_futures_updated_at = datetime.now()
    except Exception as exc:
        logger.warning("Crypto futures context refresh failed: %s", exc)


# In-memory job tracker
_retrain_jobs: dict = {}


def _train_xgboost_sync(
    symbols: list[str],
    timeframe: str,
    days: int,
    forward_bars: int,
    min_return_pct: float,
) -> dict:
    """Blocking XGBoost training — runs in a thread executor."""
    import os
    import pickle

    import numpy as np

    import agents.ai_engine.xgboost_model as xm
    from agents.ai_engine.xgboost_model import (
        FEATURE_COLS_XGB,
        SKLEARN_AVAILABLE,
        XGB_AVAILABLE,
        get_xgb_predictor,
        prepare_training_data,
    )
    from agents.data_ingestion.binance_fetcher import fetch_historical
    from agents.feature_engine.indicators import calculate_indicators
    from agents.feature_engine.trend import classify_trend

    if not (XGB_AVAILABLE or SKLEARN_AVAILABLE):
        raise RuntimeError(
            "Neither xgboost nor scikit-learn is installed. Run: pip install xgboost"
        )

    all_X, all_y = [], []
    symbol_stats = {}

    for sym in symbols:
        try:
            df = fetch_historical(sym, timeframe=timeframe, since_days=days)
            if df is None or len(df) < 100:
                symbol_stats[sym] = {"error": "insufficient data"}
                continue
            df = calculate_indicators(df)
            df = classify_trend(df)
            X, y = prepare_training_data(
                df, forward_bars=forward_bars, min_return_pct=min_return_pct
            )
            if len(X) >= 50:
                all_X.append(X)
                all_y.append(y)
                symbol_stats[sym] = {
                    "samples": len(X),
                    "balance": round(float(y.mean()) * 100, 1),
                }
            else:
                symbol_stats[sym] = {"error": f"only {len(X)} samples"}
        except Exception as e:
            symbol_stats[sym] = {"error": str(e)}

    if not all_X:
        raise RuntimeError("No valid training data collected from any symbol")

    X_all = np.vstack(all_X)
    y_all = np.concatenate(all_y)

    # Clean inf/NaN
    X_all = np.where(np.isinf(X_all), np.nan, X_all)
    col_med = np.nanmedian(X_all, axis=0)
    nan_mask = np.isnan(X_all)
    if nan_mask.any():
        X_all[nan_mask] = np.take(col_med, np.where(nan_mask)[1])

    # Train
    if XGB_AVAILABLE:
        import xgboost as xgb_lib

        model = xgb_lib.XGBClassifier(
            n_estimators=300,
            max_depth=5,
            learning_rate=0.03,
            subsample=0.8,
            colsample_bytree=0.8,
            min_child_weight=3,
            gamma=0.1,
            eval_metric="logloss",
            random_state=42,
            n_jobs=-1,
            verbosity=0,
        )
    else:
        from sklearn.ensemble import GradientBoostingClassifier

        model = GradientBoostingClassifier(
            n_estimators=200, max_depth=4, learning_rate=0.05, random_state=42
        )

    split = int(len(X_all) * 0.8)
    model.fit(X_all[:split], y_all[:split])

    val_acc = float((model.predict(X_all[split:]) == y_all[split:]).mean() * 100)
    fi = dict(zip(FEATURE_COLS_XGB, model.feature_importances_.round(4).tolist()))

    # Update singleton
    xm._predictor = None
    p = get_xgb_predictor()
    p.model = model
    p.is_fitted = True
    p._feature_importance = fi

    os.makedirs("models", exist_ok=True)
    with open("models/xgb_model.pkl", "wb") as f:
        pickle.dump(
            {
                "model": model,
                "feature_importance": fi,
                "feature_cols": FEATURE_COLS_XGB,
                "n_samples": len(X_all),
                "timeframe": timeframe,
                "symbols": symbols,
            },
            f,
        )

    return {
        "val_accuracy": round(val_acc, 2),
        "n_samples": len(X_all),
        "symbol_stats": symbol_stats,
        "top_features": dict(sorted(fi.items(), key=lambda x: -x[1])[:5]),
    }



# ── Shared WebSocket Snapshot Broadcaster (Single-Reader Fan-Out) ──────────────
class SnapshotBroadcaster:
    """
    Singleton broadcaster for real-time WebSocket clients.
    Runs a single background loop that polls the latest market snapshot from
    DB or in-memory cache, serializes the payload ONCE, and fans out to all active clients.
    Prevents N-client polling storm and keeps memory/compute footprint minimal.
    """

    MAX_WS_CLIENTS: int = 50

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._cached_payload: dict[str, Any] | None = None
        self._cached_json: str | None = None
        self._last_snapshot_version: Any = None

    def register(self, ws: WebSocket) -> bool:
        """Register client for live broadcast, capped at MAX_WS_CLIENTS (50)."""
        if len(self._clients) >= self.MAX_WS_CLIENTS:
            logger.warning("[Broadcaster] WS registry capacity exceeded (%d active), rejecting client", len(self._clients))
            return False
        self._clients.add(ws)
        logger.info("[Broadcaster] Client registered (%d active)", len(self._clients))
        return True

    def unregister(self, ws: WebSocket) -> None:
        self._clients.discard(ws)
        logger.info("[Broadcaster] Client unregistered (%d remaining)", len(self._clients))

    async def get_initial_payload(self) -> dict[str, Any]:
        if self._cached_payload:
            return self._cached_payload
        return await self._build_payload()

    async def _build_payload(self) -> dict[str, Any]:
        snapshot = None
        try:
            from db.runtime_state import get_runtime_state
            snapshot = await asyncio.to_thread(get_runtime_state, "latest_market_snapshot")
        except Exception as exc:
            logger.debug("[Broadcaster] DB snapshot read skipped: %s", exc)

        prices: dict[str, Any] = {}
        feed_info = _get_feed_status()
        feed_status = feed_info
        source = "CACHE"
        updated_at = datetime.now(timezone.utc).isoformat()

        if snapshot and isinstance(snapshot, dict) and "prices" in snapshot:
            prices = snapshot.get("prices", {})
            source = str(snapshot.get("source", "WORKER_DB"))
            updated_at = str(snapshot.get("timestamp", updated_at))
        else:
            # Fallback to local in-memory _market_data (monolithic / local dev mode).
            # Snapshot the mapping first: downloads mutate _market_data from worker
            # threads while this loop iterates every 5s, which raised
            # "dictionary changed size during iteration" and aborted the whole
            # broadcast cycle - dropping the tick for every connected client.
            for sym, df in list(_market_data.items()):
                if isinstance(df, pd.DataFrame) and not df.empty:
                    last = df.iloc[-1]
                    b_first = float(df.iloc[0]["open"]) if float(df.iloc[0]["open"]) != 0 else float(last["close"])
                    b_chg = round(((float(last["close"]) - b_first) / b_first) * 100.0, 2) if b_first else 0.0
                    is_live_feed = bool(
                        "/" in sym
                        or (feed_info and feed_info.get("state") == "LIVE")
                        or (feed_info and str(feed_info.get("source", "")).upper() in ("LIVE_TV", "LIVE_NSE", "SHOONYA"))
                    )
                    prices[sym] = {
                        "close": round(float(last["close"]), 2),
                        "change_pct": b_chg,
                        "high": round(float(last["high"]), 2),
                        "low": round(float(last["low"]), 2),
                        "rsi": round(float(last["RSI_14"]), 1) if pd.notna(last.get("RSI_14")) else None,
                        "signal": str(last.get("signal", "HOLD")),
                        "regime": _regime_cache.get(sym, "RANGING"),
                        "data_status": "LIVE" if is_live_feed else "DELAYED",
                    }
            source = "IN_PROCESS"

        # Overlay real-time ticks from Box C (Shoonya LIVE only; SIMULATED rejected)
        try:
            from api.feed_client import is_feed_configured, fetch_feed_snapshot, validate_live_tick
            from data.providers.base import get_shared_provider_health

            if is_feed_configured():
                sh_health = get_shared_provider_health("shoonya_feed")
                if sh_health.is_healthy or time.time() >= sh_health.cooldown_until:
                    target_syms = list(prices.keys()) or list(settings.NSE_SYMBOLS)
                    # Only poll equity/index symbols, skip crypto '/' pairs
                    nse_syms = [s for s in target_syms if "/" not in s][:40]
                    if nse_syms:
                        snap = await fetch_feed_snapshot(nse_syms, timeout=1.5, allow_simulated=False)
                        quotes = snap.get("quotes") if isinstance(snap, dict) else None
                        if isinstance(quotes, dict) and quotes:
                            updated_any = False
                            for sym, q in quotes.items():
                                lp = q.get("lp") if isinstance(q, dict) else None
                                prev_c = q.get("prev_close") if isinstance(q, dict) else None
                                if lp is None or not validate_live_tick(sym, float(lp), float(prev_c) if prev_c else None):
                                    continue
                                lp_f = round(float(lp), 2)
                                prev_f = float(prev_c) if prev_c else None
                                chg_pct = round(((lp_f - prev_f) / prev_f) * 100.0, 2) if prev_f and prev_f > 0 else None
                                cur_entry = dict(prices.get(sym) or {})
                                cur_entry["close"] = lp_f
                                cur_entry["ltp"] = lp_f
                                if q.get("high"):
                                    cur_entry["high"] = round(float(q["high"]), 2)
                                if q.get("low"):
                                    cur_entry["low"] = round(float(q["low"]), 2)
                                if chg_pct is not None:
                                    cur_entry["change_pct"] = chg_pct
                                cur_entry["data_status"] = "LIVE"
                                cur_entry["source"] = "SHOONYA_LIVE"
                                prices[sym] = cur_entry
                                updated_any = True
                            if updated_any:
                                source = "SHOONYA_LIVE"
                                updated_at = datetime.now(timezone.utc).isoformat()
                                if isinstance(feed_status, dict):
                                    feed_status = dict(feed_status)
                                    feed_status["state"] = "LIVE"
                                    feed_status["source"] = "SHOONYA_LIVE"
        except Exception as feed_exc:
            logger.debug("[Broadcaster] Box C live tick overlay skipped: %s", feed_exc)

        try:
            from agents.execution.market_control import is_crypto_forex_enabled
            if not is_crypto_forex_enabled():
                prices = {k: v for k, v in prices.items() if "/" not in k}
        except Exception:
            pass

        engine = await asyncio.to_thread(_get_engine)
        stats = engine.get_stats(current_prices=prices)
        mood = await asyncio.to_thread(_compute_market_mood)

        return {
            "type": "price_update",
            "timestamp": updated_at,
            "source": source,
            "feed_status": feed_status,
            "prices": prices,
            "market_mood": mood,
            "stats": {
                "capital": stats.get("total_equity", stats.get("capital", 100000)),
                "total_equity": stats.get("total_equity", stats.get("capital", 100000)),
                "cash_capital": stats.get("capital", 100000),
                "initial_capital": stats.get("initial_capital", 100000),
                "unrealized_pnl": stats.get("unrealized_pnl", 0.0),
                "total_pnl": stats.get("total_pnl", 0.0),
                "total_trades": stats.get("total_trades", 0),
                "closed_trades": stats.get("closed_trades", stats.get("total_trades", 0)),
                "winning_trades": stats.get("winning_trades", 0),
                "losing_trades": stats.get("losing_trades", 0),
                "breakeven_trades": stats.get("breakeven_trades", 0),
                "eligible_trades": stats.get("eligible_trades", stats.get("total_trades", 0)),
                "excluded_legacy_trades": stats.get("excluded_legacy_trades_count", len(stats.get("unconverted_legacy_trades", []))),
                "win_rate": stats.get("win_rate"),
                "open_trades": len(engine.get_open_trades()),
            },
        }

    async def broadcast_loop(self) -> None:
        logger.info("[Broadcaster] Shared broadcast loop initialized.")
        while True:
            try:
                await asyncio.sleep(5)
                if not self._clients:
                    continue

                payload = await self._build_payload()
                self._cached_payload = payload
                json_str = json.dumps(payload, ensure_ascii=False)
                self._cached_json = json_str

                # Fan-out to all connected clients concurrently
                dead: set[WebSocket] = set()
                for client in list(self._clients):
                    try:
                        await client.send_text(json_str)
                    except Exception:
                        dead.add(client)
                if dead:
                    self._clients.difference_update(dead)
                    logger.debug("[Broadcaster] Pruned %d dead WebSocket client(s)", len(dead))

            except asyncio.CancelledError:
                logger.info("[Broadcaster] Loop cancelled.")
                break
            except Exception as exc:
                logger.warning("[Broadcaster] Error during broadcast cycle: %s", exc)
                await asyncio.sleep(5)


broadcaster = SnapshotBroadcaster()

async def warmup_priority_quotes() -> None:
    """Pre-warm in-memory quotes for top priority NIFTY symbols when full web-tier loading is enabled."""
    is_lightweight = os.environ.get("LIGHTWEIGHT_API_MODE", "false").lower() in ("1", "true", "yes", "on")
    initial_load_enabled = os.environ.get("INITIAL_LOAD_ENABLED", "true").lower() in ("1", "true", "yes", "on")
    if is_lightweight or not initial_load_enabled:
        logger.debug("[Warmup] Skipping heavy priority quote warmup in lightweight/on-demand mode.")
        return
    try:
        from agents.execution.market_control import is_market_enabled
        if not is_market_enabled("NSE"):
            logger.info("[Warmup] NSE disabled in Admin -> skipping priority NIFTY quote warmup.")
            return
    except Exception:
        pass
    priority = ["RELIANCE", "HDFCBANK", "TCS", "INFY", "ICICIBANK", "VEDL"]
    logger.info("[Warmup] Pre-warming %d priority NIFTY quotes in background...", len(priority))
    for sym in priority:
        if sym in _market_data:
            continue
        try:
            from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
            target = f"{sym}.NS"
            df = await asyncio.to_thread(fetch_arbitrary_symbol, target, "5d", "5m")
            if df is not None and not df.empty:
                df = calculate_indicators(df)
                _market_data[sym] = df
                logger.debug("[Warmup] Warmed %s (%d bars)", sym, len(df))
        except Exception as e:
            logger.debug("[Warmup] Failed for %s: %s", sym, e)
        await asyncio.sleep(0.5)
