"""
TradeAI-PRO — Advanced 6-Layer Multi-Class Stock Price Prediction Engine.
======================================================================
Architecture:
  Layer 1: Live Market Data & Delay Tracking (Yahoo batch, ^NSEI, ^INDIAVIX, dataDelayMinutes=15)
  Layer 2: Technical Analysis (EMA 20/50/200, VWAP, RSI14, MACD, ATR14, Supertrend, ADX, Volume Profile, Pivots)
  Layer 3: Machine Learning & Probabilistic Ensemble (3-Class: UP, DOWN, SIDEWAYS summing to 100.0%)
  Layer 4: Market Intelligence (NIFTY 50 20d Relative Strength, India VIX Volatility Gate, 2-Axis Regime)
  Layer 5: Risk & Price Range Forecasting (Dynamic Volatility Envelope, S/R anchors, Walk-forward Brier gate)
  Layer 6: Final Prediction Contract & Deterministic Templated Rationale

Guarantees:
  - Probability Invariant: P(UP) + P(DOWN) + P(SIDEWAYS) == 100.0%
  - Range Invariant: lower_range < reference_price < upper_range
  - Data Delay Transparency: data_delay_minutes explicitly stamped (15m for Yahoo)
  - Zero Broker Execution: Strictly paper-trading and decision-support analytics
  - Render Free Tier Safe: Operates within 512MB RAM cap
"""

from __future__ import annotations

import asyncio
import gc
import logging
import math
import os
import threading
import time
import weakref
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from agents.ai_engine.range_forecaster import calculate_price_range
from agents.market_intelligence.watchlist_analyzer import (
    NSE_COMPANY_NAMES,
    calculate_adx,
    calculate_atr,
    calculate_bollinger_width,
    calculate_distance_52w,
    calculate_ema,
    calculate_macd,
    calculate_relative_strength,
    calculate_rsi,
    calculate_swing_pivots,
    calculate_volume_ratio,
    get_company_name,
)

logger = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")

_BENCHMARK_SYMBOL = "^NSEI"      # NIFTY 50
_VIX_SYMBOL = "^INDIAVIX"        # India VIX
_PREDICTION_CACHE: OrderedDict[str, Dict[str, Any]] = OrderedDict()
_PREDICTION_CACHE_TTL_SEC: float = 120.0
_PREDICTION_CACHE_MAX_ENTRIES: int = 64
_PREDICTION_PERSIST_KEY = "prediction_cache:v1"
_PREDICTION_PERSIST_MAX: int = 20
_PREDICTION_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]] = weakref.WeakKeyDictionary()
_OUTCOMES_STATE_KEY = "prediction_outcomes:v1"
_OUTCOMES_LOCK = threading.Lock()


def _align_benchmark_close(df: pd.DataFrame, nifty_df: Optional[pd.DataFrame]) -> pd.Series:
    """Align benchmark close series to target stock candle dates before RS computation."""
    if nifty_df is None or nifty_df.empty or "close" not in nifty_df.columns:
        return pd.Series(dtype=float)
    try:
        if "timestamp" in df.columns and "timestamp" in nifty_df.columns:
            s_ts = pd.to_datetime(df["timestamp"]).dt.tz_localize(None)
            b_df = pd.DataFrame({
                "ts": pd.to_datetime(nifty_df["timestamp"]).dt.tz_localize(None),
                "b_close": pd.to_numeric(nifty_df["close"], errors="coerce"),
            }).dropna().sort_values("ts").drop_duplicates("ts")
            if not b_df.empty:
                merged = pd.merge_asof(
                    pd.DataFrame({"ts": s_ts}).sort_values("ts"),
                    b_df,
                    on="ts",
                    direction="backward",
                )
                return merged["b_close"].dropna().reset_index(drop=True)
    except Exception:
        pass
    return pd.to_numeric(nifty_df["close"], errors="coerce").dropna().reset_index(drop=True)


def _extract_bar_keys_and_closes(df: pd.DataFrame) -> Optional[Tuple[List[str], List[float]]]:
    if df is None or df.empty or "close" not in df.columns:
        return None
    try:
        if "timestamp" in df.columns:
            ts_series = pd.to_datetime(df["timestamp"])
        elif isinstance(df.index, pd.DatetimeIndex):
            ts_series = pd.Series(df.index)
        else:
            ts_series = pd.Series(pd.RangeIndex(len(df)))
        if hasattr(ts_series.dt, "tz") and ts_series.dt.tz is not None:
            ts_series = ts_series.dt.tz_localize(None)
        bar_keys = [t.isoformat() if hasattr(t, "isoformat") else str(t) for t in ts_series]
        closes = [float(x) for x in df["close"].values]
        return bar_keys, closes
    except Exception:
        return None


def _resolve_symbol_records_with_df(
    sym_records: List[Dict[str, Any]],
    bar_keys: List[str],
    closes: List[float],
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Resolve matured PENDING prediction records against bar_keys/closes."""
    changed = False
    newly_resolved: List[Dict[str, Any]] = []
    for rec in sym_records:
        if rec.get("status") == "RESOLVED":
            continue
        pred_bar = rec.get("bar_key", "")
        req_h = max(1, int(rec.get("horizon_bars") or 5))
        later_indices = [idx for idx, bk in enumerate(bar_keys) if bk > pred_bar]
        if len(later_indices) < req_h:
            continue
        exit_idx = later_indices[req_h - 1]
        entry_c = float(rec.get("entry_close") or 0.0)
        exit_c = float(closes[exit_idx])
        if entry_c <= 0:
            continue
        ret = (exit_c - entry_c) / entry_c
        entry_atr = float(rec.get("atr14") or (entry_c * 0.015))
        thr = max(0.005, (entry_atr / entry_c))
        actual_cls = 1 if ret >= thr else (-1 if ret <= -thr else 0)
        p_u = float(rec.get("prob_up", 33.3)) / 100.0
        p_d = float(rec.get("prob_down", 33.3)) / 100.0
        p_s = float(rec.get("prob_sideways", 33.4)) / 100.0
        p_sum = max(p_u + p_d + p_s, 1e-6)
        p_u, p_d, p_s = p_u / p_sum, p_d / p_sum, p_s / p_sum
        y_u = 1.0 if actual_cls == 1 else 0.0
        y_d = 1.0 if actual_cls == -1 else 0.0
        y_s = 1.0 if actual_cls == 0 else 0.0
        brier_err = (p_u - y_u) ** 2 + (p_d - y_d) ** 2 + (p_s - y_s) ** 2
        pred_dir = rec.get("direction", "SIDEWAYS")
        if pred_dir == "UP":
            hit = 1 if ret > 0 else 0
        elif pred_dir == "DOWN":
            hit = 1 if ret < 0 else 0
        else:
            hit = 1 if actual_cls == 0 else 0
        rec["status"] = "RESOLVED"
        rec["actual_return"] = round(float(ret), 6)
        rec["actual_direction"] = "UP" if ret > 0 else ("DOWN" if ret < 0 else "NEUTRAL")
        rec["brier_error"] = round(float(brier_err), 6)
        rec["hit"] = int(hit)
        rec["resolved_at"] = datetime.now(timezone.utc).isoformat()
        changed = True
        newly_resolved.append(rec)
    return changed, newly_resolved


def _feed_resolved_record_to_ensemble(symbol: str, rec: Dict[str, Any]) -> int:
    """Push resolved prediction outcomes into ensemble._tracker + model_performance."""
    if rec.get("status") != "RESOLVED" or rec.get("ensemble_recorded"):
        return 0
    actual_dir = str(rec.get("actual_direction") or "").upper().strip()
    if actual_dir not in ("UP", "DOWN"):
        ret = rec.get("actual_return")
        if ret is not None:
            actual_dir = "UP" if float(ret) > 0 else ("DOWN" if float(ret) < 0 else "NEUTRAL")
    if actual_dir not in ("UP", "DOWN"):
        rec["ensemble_recorded"] = True
        return 0

    model_dirs = rec.get("model_directions")
    updates = 0
    try:
        from agents.ai_engine.ensemble import record_prediction_outcome
        if isinstance(model_dirs, dict) and model_dirs:
            for m_name, m_dir in model_dirs.items():
                if record_prediction_outcome(str(m_name), str(m_dir), actual_dir, symbol=symbol):
                    updates += 1
        else:
            pred_dir = str(rec.get("direction") or "").upper().strip()
            if pred_dir in ("UP", "DOWN"):
                if record_prediction_outcome("statistical", pred_dir, actual_dir, symbol=symbol):
                    updates += 1
        rec["ensemble_recorded"] = True
    except Exception as exc:
        logger.debug("[PredictionEngine] Ensemble feedback skipped for %s: %s", symbol, exc)
    return updates


def _record_and_resolve_outcomes(
    symbol: str,
    df: pd.DataFrame,
    direction: str,
    prob_up: float,
    prob_down: float,
    prob_sideways: float,
    horizon_bars: int,
    atr14: float,
    is_vetoed: bool,
    model_votes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Persist active predictions and resolve matured ones ONLY after `horizon_bars`
    subsequent candle bars arrive after the prediction's bar timestamp.
    """
    empty_stats = {"sample_count": 0, "brier_score": None, "directional_accuracy": None}
    extracted = _extract_bar_keys_and_closes(df)
    if extracted is None:
        return empty_stats
    bar_keys, closes = extracted
    latest_key = bar_keys[-1]
    latest_close = closes[-1]

    with _OUTCOMES_LOCK:
        try:
            from db.runtime_state import get_runtime_state, set_runtime_state
            store = get_runtime_state(_OUTCOMES_STATE_KEY)
            if not isinstance(store, dict):
                store = {}
        except Exception:
            store = {}

        sym_records: List[Dict[str, Any]] = list(store.get(symbol, []))
        changed, newly_resolved = _resolve_symbol_records_with_df(sym_records, bar_keys, closes)
        for rec in newly_resolved:
            if _feed_resolved_record_to_ensemble(symbol, rec) > 0:
                changed = True

        # Log current bar's non-vetoed prediction as PENDING
        if (not is_vetoed) and direction in ("UP", "DOWN", "SIDEWAYS") and latest_close > 0:
            existing = next((r for r in sym_records if r.get("bar_key") == latest_key), None)
            if existing is None:
                model_dirs: Dict[str, str] = {}
                if isinstance(model_votes, dict):
                    for m_name, mv in model_votes.items():
                        if isinstance(mv, dict):
                            m_dir = str(mv.get("direction") or "").upper().strip()
                            if m_dir in ("UP", "DOWN", "NEUTRAL"):
                                model_dirs[str(m_name)] = m_dir
                sym_records.append({
                    "bar_key": latest_key,
                    "entry_close": round(latest_close, 4),
                    "atr14": round(float(atr14), 4),
                    "direction": direction,
                    "prob_up": round(float(prob_up), 2),
                    "prob_down": round(float(prob_down), 2),
                    "prob_sideways": round(float(prob_sideways), 2),
                    "horizon_bars": max(1, int(horizon_bars)),
                    "model_directions": model_dirs,
                    "status": "PENDING",
                })
                if len(sym_records) > 120:
                    sym_records = sym_records[-120:]
                changed = True

        if changed:
            store[symbol] = sym_records
            try:
                from db.runtime_state import set_runtime_state
                set_runtime_state(_OUTCOMES_STATE_KEY, store)
            except Exception:
                pass

        resolved = [r for r in sym_records if r.get("status") == "RESOLVED"]
        if not resolved:
            return empty_stats
        briers = [float(r["brier_error"]) for r in resolved if r.get("brier_error") is not None]
        hits = [int(r["hit"]) for r in resolved if r.get("hit") is not None]
        return {
            "sample_count": len(resolved),
            "brier_score": round(float(np.mean(briers)), 4) if briers else None,
            "directional_accuracy": round((sum(hits) / len(hits)) * 100.0, 1) if hits else None,
        }


def resolve_pending_prediction_outcomes(
    fetch_ohlcv_fn=None,
    max_symbols: int = 30,
) -> Dict[str, int]:
    """
    EOD batch resolver for `prediction_outcomes:v1`.
    Resolves matured PENDING predictions across persisted symbols using daily OHLCV
    and feeds newly resolved outcomes into `ensemble.record_prediction_outcome()`.
    """
    summary = {"symbols_checked": 0, "resolved_count": 0, "ensemble_updates": 0}
    with _OUTCOMES_LOCK:
        try:
            from db.runtime_state import get_runtime_state, set_runtime_state
            store = get_runtime_state(_OUTCOMES_STATE_KEY)
            if not isinstance(store, dict) or not store:
                return summary
        except Exception as exc:
            logger.debug("[PredictionEngine] Could not load %s: %s", _OUTCOMES_STATE_KEY, exc)
            return summary

        if fetch_ohlcv_fn is None:
            def fetch_ohlcv_fn(sym: str) -> Optional[pd.DataFrame]:
                try:
                    from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
                    return fetch_arbitrary_symbol(sym, "3mo", "1d")
                except Exception:
                    return None

        changed_any = False
        checked = 0
        for sym, raw_recs in list(store.items()):
            if not isinstance(raw_recs, list) or not raw_recs:
                continue
            has_pending = any(r.get("status") != "RESOLVED" for r in raw_recs if isinstance(r, dict))
            has_unfed = any(
                r.get("status") == "RESOLVED" and not r.get("ensemble_recorded")
                for r in raw_recs
                if isinstance(r, dict)
            )
            if not has_pending and not has_unfed:
                continue
            if checked >= max_symbols:
                break
            checked += 1

            sym_records = [dict(r) for r in raw_recs if isinstance(r, dict)]
            sym_changed = False
            if has_pending:
                try:
                    df = fetch_ohlcv_fn(sym)
                except Exception:
                    df = None
                extracted = _extract_bar_keys_and_closes(df) if df is not None else None
                if extracted is not None:
                    bar_keys, closes = extracted
                    c_flag, newly_res = _resolve_symbol_records_with_df(sym_records, bar_keys, closes)
                    if c_flag:
                        sym_changed = True
                        summary["resolved_count"] += len(newly_res)

            for rec in sym_records:
                if rec.get("status") == "RESOLVED" and not rec.get("ensemble_recorded"):
                    ups = _feed_resolved_record_to_ensemble(sym, rec)
                    if rec.get("ensemble_recorded"):
                        sym_changed = True
                    summary["ensemble_updates"] += ups

            if sym_changed:
                store[sym] = sym_records[-120:]
                changed_any = True

        summary["symbols_checked"] = checked
        if changed_any:
            try:
                from db.runtime_state import set_runtime_state
                set_runtime_state(_OUTCOMES_STATE_KEY, store)
            except Exception as exc:
                logger.warning("[PredictionEngine] Failed persisting resolved %s: %s", _OUTCOMES_STATE_KEY, exc)

    return summary


def _get_prediction_lock(symbol: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    sym_locks = _PREDICTION_LOCKS.get(loop)
    if sym_locks is None:
        sym_locks = {}
        _PREDICTION_LOCKS[loop] = sym_locks
    lock = sym_locks.get(symbol)
    if lock is None:
        lock = asyncio.Lock()
        sym_locks[symbol] = lock
    return lock


def _store_prediction_cache(symbol: str, payload: Dict[str, Any]) -> None:
    if symbol in _PREDICTION_CACHE:
        _PREDICTION_CACHE.move_to_end(symbol)
    _PREDICTION_CACHE[symbol] = payload
    while len(_PREDICTION_CACHE) > _PREDICTION_CACHE_MAX_ENTRIES:
        _PREDICTION_CACHE.popitem(last=False)


def _persisted_prediction_ttl_sec(record: Optional[Dict[str, Any]] = None) -> float:
    if isinstance(record, dict) and (
        record.get("batch_worker") == "github_actions"
        or record.get("source") == "github_actions_ml"
    ):
        try:
            custom_ttl = float(record.get("freshness_ttl_sec") or 0.0)
            if custom_ttl > 0:
                return min(custom_ttl, 21600.0)
        except Exception:
            pass
        return 14400.0
    try:
        from agents.data_ingestion.nse_live_quote import is_nse_market_open
        return 180.0 if is_nse_market_open() else 21600.0
    except Exception:
        return 180.0


def _load_persisted_prediction_sync(symbol: str) -> Optional[Dict[str, Any]]:
    """Cold-start fallback: read persisted valid prediction from runtime_state when fresh."""
    try:
        from db.runtime_state import get_runtime_state
        store = get_runtime_state(_PREDICTION_PERSIST_KEY)
        if not isinstance(store, dict):
            return None
        rec = store.get(symbol)
        if not isinstance(rec, dict) or rec.get("status") != "PREDICTION_ACTIVE" or bool(rec.get("is_vetoed")):
            return None
        cached_at = float(rec.get("_cached_at") or 0.0)
        if (time.time() - cached_at) >= _persisted_prediction_ttl_sec(rec):
            return None
        return dict(rec)
    except Exception:
        return None


def _save_persisted_prediction_sync(symbol: str, payload: Dict[str, Any]) -> None:
    """Persist valid active prediction snapshot to survive Render container cold starts."""
    if not isinstance(payload, dict) or payload.get("status") != "PREDICTION_ACTIVE" or bool(payload.get("is_vetoed")):
        return
    try:
        from db.runtime_state import get_runtime_state, set_runtime_state
        store = get_runtime_state(_PREDICTION_PERSIST_KEY)
        if not isinstance(store, dict):
            store = {}
        store[symbol] = dict(payload)
        if len(store) > _PREDICTION_PERSIST_MAX:
            by_ts = sorted(
                store.items(),
                key=lambda kv: float((kv[1] or {}).get("_cached_at") or 0.0) if isinstance(kv[1], dict) else 0.0,
            )
            for old_k, _ in by_ts[: len(store) - _PREDICTION_PERSIST_MAX]:
                if old_k != symbol:
                    store.pop(old_k, None)
        set_runtime_state(_PREDICTION_PERSIST_KEY, store)
    except Exception:
        pass


def hydrate_prediction_cache_from_db() -> int:
    """Populate in-memory _PREDICTION_CACHE from prediction_cache:v1 at FastAPI startup."""
    hydrated = 0
    try:
        from db.runtime_state import get_runtime_state
        store = get_runtime_state(_PREDICTION_PERSIST_KEY)
        if not isinstance(store, dict):
            return 0
        now_ts = time.time()
        max_age = _persisted_prediction_ttl_sec()
        for sym, rec in list(store.items()):
            if not isinstance(rec, dict) or rec.get("status") != "PREDICTION_ACTIVE" or bool(rec.get("is_vetoed")):
                continue
            cached_at = float(rec.get("_cached_at") or 0.0)
            if (now_ts - cached_at) < max_age:
                item = dict(rec)
                # Keep hydrated snapshot valid for one in-memory TTL window after boot
                item["_cached_at"] = now_ts
                _store_prediction_cache(str(sym), item)
                hydrated += 1
    except Exception:
        pass
    return hydrated


def _trim_memory_if_lightweight() -> None:
    if os.getenv("LIGHTWEIGHT_API_MODE", "false").strip().lower() in ("1", "true", "yes", "on"):
        gc.collect()


# ─────────────────────────────────────────────────────────────────────────────
# Layer 2 Utilities: Supertrend and Volume Profile
# ─────────────────────────────────────────────────────────────────────────────

def calculate_supertrend(
    df: pd.DataFrame,
    period: int = 10,
    multiplier: float = 3.0,
) -> Tuple[pd.Series, pd.Series]:
    """
    Calculate Supertrend indicator (Period 10, Multiplier 3.0).
    Returns: (supertrend_values, direction_series)
    direction: +1 for Bullish (Price > Supertrend), -1 for Bearish (Price < Supertrend).
    """
    if df.empty or len(df) < period + 1:
        empty = pd.Series(np.nan, index=df.index)
        return empty, empty

    high = df["high"]
    low = df["low"]
    close = df["close"]

    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.ewm(span=period, adjust=False).mean()

    hl2 = (high + low) / 2.0
    basic_upper = hl2 + (multiplier * atr)
    basic_lower = hl2 - (multiplier * atr)

    n = len(df)
    final_upper = np.array(basic_upper.to_numpy(), dtype=float, copy=True)
    final_lower = np.array(basic_lower.to_numpy(), dtype=float, copy=True)
    supertrend = np.zeros(n, dtype=float)
    direction = np.ones(n, dtype=int)
    supertrend[0] = final_upper[0]

    c_vals = close.values

    for i in range(1, n):
        # Upper band adjustment
        if basic_upper.iloc[i] < final_upper[i - 1] or c_vals[i - 1] > final_upper[i - 1]:
            final_upper[i] = basic_upper.iloc[i]
        else:
            final_upper[i] = final_upper[i - 1]

        # Lower band adjustment
        if basic_lower.iloc[i] > final_lower[i - 1] or c_vals[i - 1] < final_lower[i - 1]:
            final_lower[i] = basic_lower.iloc[i]
        else:
            final_lower[i] = final_lower[i - 1]

        # Supertrend flip logic
        prev_dir = direction[i - 1] if i > 1 else 1
        if prev_dir == 1:
            if c_vals[i] < final_lower[i]:
                direction[i] = -1
                supertrend[i] = final_upper[i]
            else:
                direction[i] = 1
                supertrend[i] = final_lower[i]
        else:
            if c_vals[i] > final_upper[i]:
                direction[i] = 1
                supertrend[i] = final_lower[i]
            else:
                direction[i] = -1
                supertrend[i] = final_upper[i]

    st_series = pd.Series(supertrend, index=df.index)
    dir_series = pd.Series(direction, index=df.index)
    return st_series, dir_series


def calculate_volume_profile(
    df: pd.DataFrame,
    lookback: int = 50,
    n_bins: int = 20,
) -> Dict[str, float]:
    """
    Calculate Volume Profile over lookback bars:
      - POC (Point of Control): Price bin with the highest traded volume.
      - VAH (Value Area High): Upper boundary of 70% volume.
      - VAL (Value Area Low): Lower boundary of 70% volume.
    """
    if df.empty or len(df) < 10:
        return {"poc": 0.0, "vah": 0.0, "val": 0.0}

    sub_df = df.tail(lookback)
    p_min = float(sub_df["low"].min())
    p_max = float(sub_df["high"].max())
    if p_max <= p_min:
        mid = float(sub_df["close"].iloc[-1])
        return {"poc": mid, "vah": mid, "val": mid}

    bins = np.linspace(p_min, p_max, n_bins + 1)
    bin_mids = (bins[:-1] + bins[1:]) / 2.0
    vol_per_bin = np.zeros(n_bins, dtype=float)

    for _, row in sub_df.iterrows():
        c_p = float(row["close"])
        v = float(row.get("volume", 0.0))
        # Place volume in nearest bin
        idx = int(np.clip(np.digitize(c_p, bins) - 1, 0, n_bins - 1))
        vol_per_bin[idx] += v

    poc_idx = int(np.argmax(vol_per_bin))
    poc = round(float(bin_mids[poc_idx]), 2)

    total_vol = np.sum(vol_per_bin)
    target_70 = total_vol * 0.70

    # Expand outward from POC to collect 70% of volume
    left = poc_idx
    right = poc_idx
    acc_vol = vol_per_bin[poc_idx]

    while acc_vol < target_70 and (left > 0 or right < n_bins - 1):
        left_vol = vol_per_bin[left - 1] if left > 0 else 0
        right_vol = vol_per_bin[right + 1] if right < n_bins - 1 else 0

        if left_vol >= right_vol and left > 0:
            left -= 1
            acc_vol += left_vol
        elif right < n_bins - 1:
            right += 1
            acc_vol += right_vol
        else:
            break

    val = round(float(bin_mids[left]), 2)
    vah = round(float(bin_mids[right]), 2)
    return {"poc": poc, "vah": vah, "val": val}


# ─────────────────────────────────────────────────────────────────────────────
# Layer 3: Probabilistic 3-Class Ensemble
# ─────────────────────────────────────────────────────────────────────────────

def _blend_3class_with_binary_vote(
    prob_up: float,
    prob_down: float,
    prob_sideways: float,
    vote_prob_up: float,
    vote_prob_down: float,
    *,
    logit_scale: float,
    sideways_weight: float,
    conv_scale: float,
) -> Tuple[float, float, float]:
    """Combine Layer 3 3-class probabilities with a binary UP/DOWN vote in log-odds space."""
    v_up = max(1.0, min(99.0, float(vote_prob_up)))
    v_down = max(1.0, min(99.0, float(vote_prob_down)))
    v_conv = abs(v_up - v_down)
    side_dampener = max(0.2, 1.0 - (v_conv / conv_scale))

    raw_l_up = np.log(max(prob_up, 0.1)) + ((v_up - 50.0) / logit_scale)
    raw_l_down = np.log(max(prob_down, 0.1)) + ((v_down - 50.0) / logit_scale)
    raw_l_side = np.log(max(prob_sideways, 0.1)) + (sideways_weight * side_dampener)

    blended_exp = np.exp(np.array([raw_l_up, raw_l_down, raw_l_side]) - max(raw_l_up, raw_l_down, raw_l_side))
    blended_probs = (blended_exp / np.sum(blended_exp)) * 100.0

    p_u = round(float(blended_probs[0]), 1)
    p_d = round(float(blended_probs[1]), 1)
    p_s = round(max(0.0, 100.0 - p_u - p_d), 1)
    return p_u, p_d, p_s


def compute_3class_probabilities(
    close: float,
    ema20: float,
    ema50: float,
    ema200: float,
    rsi: float,
    macd_hist: float,
    supertrend_dir: int,
    adx: float,
    vol_ratio: float,
    rs_20d: float,
    vix_level: float,
) -> Tuple[float, float, float, float]:
    """
    Synthesize multi-factor inputs into calibrated 3-class probabilities:
      P(UP), P(DOWN), P(SIDEWAYS).

    Guarantees:
      P(UP) + P(DOWN) + P(SIDEWAYS) == 100.0%
      Returns: (prob_up, prob_down, prob_sideways, confidence)
    """
    # 1. Trend Logit Component (-1.0 to +1.0)
    trend_val = 0.0
    if close > ema20 and ema20 > ema50 and ema50 > ema200:
        trend_val += 0.50
    elif close > ema50 and ema50 > ema200:
        trend_val += 0.30
    elif close < ema20 and ema20 < ema50 and ema50 < ema200:
        trend_val -= 0.50
    elif close < ema50 and ema50 < ema200:
        trend_val -= 0.30

    if supertrend_dir == 1:
        trend_val += 0.35
    elif supertrend_dir == -1:
        trend_val -= 0.35

    if adx > 25.0:
        trend_val *= 1.25  # Strong confirmed trend

    # 2. Momentum Logit Component (-1.0 to +1.0)
    mom_val = 0.0
    if rsi >= 60.0:
        mom_val += min((rsi - 50.0) / 30.0, 0.5)
    elif rsi <= 40.0:
        mom_val -= min((50.0 - rsi) / 30.0, 0.5)

    if macd_hist > 0:
        mom_val += 0.25
    elif macd_hist < 0:
        mom_val -= 0.25

    # 3. Relative Strength vs NIFTY (-1.0 to +1.0)
    rs_val = np.clip(rs_20d / 5.0, -1.0, 1.0) * 0.40

    # 4. Volume Confirmation
    vol_mult = 1.2 if vol_ratio >= 1.2 else 0.9

    composite_score = float(np.clip((trend_val * 0.45 + mom_val * 0.30 + rs_val * 0.25) * vol_mult, -0.75, 0.75))

    # 5. Volatility (VIX) Sideways Dampener
    sideways_bias = 0.0
    if vix_level < 13.0:
        sideways_bias = 0.35  # Compression favors range-bound action
    elif vix_level > 24.0:
        sideways_bias = 0.20  # Elevated turbulence / indecision

    # Calibrated 3-class Softmax (caps max alignment at ~74.8% instead of ~92%, keeping >=50% on strong trends)
    logit_up = composite_score * 1.20
    logit_down = -composite_score * 1.20
    logit_sideways = -abs(composite_score) * 1.15 + sideways_bias * 1.35

    # Softmax
    logits = np.array([logit_up, logit_down, logit_sideways], dtype=float)
    exp_l = np.exp(logits - np.max(logits))
    probs = (exp_l / np.sum(exp_l)) * 100.0

    p_up = round(float(probs[0]), 1)
    p_down = round(float(probs[1]), 1)
    p_sideways = round(100.0 - p_up - p_down, 1)

    # Invariant safety assertion
    if p_sideways < 0.0:
        p_sideways = 0.0
        p_up = round(100.0 - p_down, 1)

    # Empirical heuristic confidence compressed to [45.0, 78.0] (only ML sidecar should score higher)
    max_p = max(p_up, p_down, p_sideways)
    confidence = round(float(45.0 + (max_p - 33.3) * 0.65), 1)
    confidence = min(max(confidence, 45.0), 78.0)

    return p_up, p_down, p_sideways, confidence


# ─────────────────────────────────────────────────────────────────────────────
# Layer 6: Plain-Language Deterministic Rationale Builder
# ─────────────────────────────────────────────────────────────────────────────

def build_prediction_rationale(
    direction: str,
    prob_up: float,
    prob_down: float,
    prob_sideways: float,
    rs_20d: float,
    close: float,
    ema50: float,
    ema200: float,
    rsi: float,
    supertrend_dir: int,
    vix_level: float,
    target_price: float,
) -> str:
    """Build clear, template-based plain language rationale from computed metrics."""
    # Probability summary
    if direction == "UP":
        bias_str = f"Bullish bias with {prob_up:.1f}% UP probability"
    elif direction == "DOWN":
        bias_str = f"Bearish bias with {prob_down:.1f}% DOWN probability"
    else:
        bias_str = f"Range-bound consolidation ({prob_sideways:.1f}% SIDEWAYS probability)"

    # Relative strength clause
    rs_sign = "+" if rs_20d >= 0 else ""
    rs_clause = f"RS {rs_sign}{rs_20d:.1f}% vs NIFTY"

    # Moving average clause
    if close > ema50 and ema50 > ema200:
        ma_clause = "stacked above EMA 50/200"
    elif close < ema50 and ema50 < ema200:
        ma_clause = "stacked below EMA 50/200"
    else:
        ma_clause = "testing key moving averages"

    # Supertrend & RSI clause
    st_str = "Supertrend bullish" if supertrend_dir == 1 else "Supertrend bearish"
    rsi_str = f"RSI {int(round(rsi))}"

    vix_status = "normal" if (13.0 <= vix_level <= 18.0) else ("low" if vix_level < 13.0 else "elevated")

    return (
        f"{bias_str} backed by {rs_clause}, price {ma_clause}, {st_str}, "
        f"and {rsi_str}. India VIX is {vix_status} ({vix_level:.1f}). "
        f"Projected swing target: ₹{target_price:,.2f} within 2-5 trading days."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Master Coordinator: 6-Layer Prediction Engine
# ─────────────────────────────────────────────────────────────────────────────

async def predict_stock_price(
    symbol: str,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Master 6-Layer Prediction Coordinator for a single stock:
      Layer 1: Live Market Data (Yahoo batch, ^NSEI, ^INDIAVIX, timestamps, 15m delay tracking)
      Layer 2: Technical Analysis (EMA, VWAP, RSI, MACD, ATR, Supertrend, ADX, Volume Profile, Pivots)
      Layer 3: Probabilistic 3-Class Ensemble (UP, DOWN, SIDEWAYS sum to 100.0%)
      Layer 4: Market Intelligence (NIFTY 50 20d RS, India VIX regime gate, 2-axis regime)
      Layer 5: Risk & Dynamic Price Range Forecasting (volatility bounds, target, stop loss)
      Layer 6: Final Prediction Payload & Deterministic Rationale
    """
    clean_sym = (symbol or "").strip().upper().replace(".NS", "")
    if not clean_sym:
        return {"status": "INVALID_SYMBOL", "error": "Symbol cannot be empty"}

    now_ts = time.time()

    # Check In-Memory TTL Cache
    if not force_refresh:
        cached = _PREDICTION_CACHE.get(clean_sym)
        if cached and (now_ts - cached.get("_cached_at", 0)) < _PREDICTION_CACHE_TTL_SEC:
            return cached

    async with _get_prediction_lock(clean_sym):
        now_ts = time.time()
        if not force_refresh:
            cached = _PREDICTION_CACHE.get(clean_sym)
            if cached and (now_ts - cached.get("_cached_at", 0)) < _PREDICTION_CACHE_TTL_SEC:
                return cached
        return await _predict_stock_price_locked(clean_sym, now_ts, force_refresh=force_refresh)


async def _predict_stock_price_locked(
    clean_sym: str,
    now_ts: float,
    force_refresh: bool = False,
) -> Dict[str, Any]:

    # ── Layer 1: Market Data & Latency Tracking ──────────────────────────────
    from data.providers.yahoo import YahooProvider

    provider = YahooProvider(timeout=8.0)
    is_benchmark_sym = clean_sym in ("NIFTY 50", _BENCHMARK_SYMBOL)
    fetch_list = [clean_sym, _VIX_SYMBOL] if is_benchmark_sym else [clean_sym, _BENCHMARK_SYMBOL, _VIX_SYMBOL]

    try:
        ohlcv_map = await asyncio.wait_for(
            provider.get_batch_ohlcv(
                fetch_list,
                period="1y",  # ~250 trading bars
                interval="1d",
            ),
            timeout=9.0,
        )
    except Exception as exc:
        logger.error("[PredictionEngine] Batch download failed for %s: %s", clean_sym, exc)
        ohlcv_map = {}

    df = ohlcv_map.get(clean_sym)
    comp_name = get_company_name(clean_sym)

    # ── Fallback 1: Symbol Aliases (e.g. Demergers like TATAMOTORS -> TMPV.NS, ZOMATO -> ETERNAL.NS) ──
    if df is None or df.empty:
        try:
            from config.symbol_aliases import SYMBOL_ALIASES
            aliases = SYMBOL_ALIASES.get(clean_sym, [])
            for alias in aliases:
                # Check if alias was already returned in ohlcv_map
                alias_clean = alias.replace(".NS", "").replace(".BO", "")
                candidate = ohlcv_map.get(alias) or ohlcv_map.get(alias_clean)
                if candidate is not None and not candidate.empty and len(candidate) >= 60:
                    df = candidate
                    logger.info("[PredictionEngine] Resolved %s via alias %s (%d bars)", clean_sym, alias, len(df))
                    break
                # Try fetching alias via arbitrary symbol fetcher
                from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
                candidate = await asyncio.to_thread(fetch_arbitrary_symbol, alias, "1y", "1d")
                if candidate is not None and not candidate.empty and len(candidate) >= 60:
                    df = candidate
                    logger.info("[PredictionEngine] Fetched alias %s for %s (%d bars)", alias, clean_sym, len(df))
                    break
        except Exception as exc:
            logger.debug("[PredictionEngine] Alias resolution failed for %s: %s", clean_sym, exc)

    # ── Fallback 2: Multi-source arbitrary symbol fetcher (when primary returned nothing) ──
    if df is None or df.empty:
        try:
            from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
            fallback_df = await asyncio.to_thread(fetch_arbitrary_symbol, clean_sym, "1y", "1d")
            if fallback_df is not None and not fallback_df.empty and len(fallback_df) >= 60:
                df = fallback_df
                logger.info("[PredictionEngine] Fallback fetch succeeded for %s with %d bars", clean_sym, len(df))
        except Exception as exc:
            logger.debug("[PredictionEngine] Fallback fetch failed for %s: %s", clean_sym, exc)

    # ── Layer 1 Live Tick Calibration & Provider Telemetry ───────────────────
    from api.feed_client import fetch_feed_snapshot, is_simulated_snapshot, validate_live_tick

    feed_url = os.environ.get("FEED_SERVICE_URL", "").strip()
    feed_source = None
    data_delay_minutes = 0
    ref_close = (
        float(df["close"].iloc[-1])
        if (df is not None and not df.empty and "close" in df.columns and pd.notna(df["close"].iloc[-1]))
        else None
    )

    # Option A (Priority 1) + Option C (Priority 2) bounded concurrently so cold feeds never block 5s+
    async def _probe_shoonya():
        if not feed_url:
            return None
        try:
            snap = await asyncio.wait_for(fetch_feed_snapshot([clean_sym], timeout=1.2), timeout=1.5)
            if snap and isinstance(snap, dict) and not is_simulated_snapshot(snap):
                q = (snap.get("quotes") or {}).get(clean_sym)
                if q and q.get("lp"):
                    lp = float(q["lp"])
                    tick_ref = ref_close if (ref_close and ref_close > 0) else (float(q["prev_close"]) if q.get("prev_close") else None)
                    if validate_live_tick(clean_sym, lp, tick_ref):
                        return ("SHOONYA_LIVE", lp, None, None, None)
        except Exception as exc:
            logger.debug("[PredictionEngine] Shoonya live snapshot probe deferred: %s", exc)
        return None

    async def _probe_tv():
        try:
            from data.providers.tradingview import TradingViewProvider
            tv = TradingViewProvider(timeout=2.0)
            tv_quote = await asyncio.wait_for(tv.get_quote(clean_sym), timeout=2.2)
            if tv_quote and tv_quote.is_valid() and tv_quote.price > 0:
                tick_ref = ref_close if (ref_close and ref_close > 0) else getattr(tv_quote, "prev_close", None)
                if validate_live_tick(clean_sym, tv_quote.price, tick_ref):
                    return ("TRADINGVIEW_LIVE", float(tv_quote.price), tv_quote.high, tv_quote.low, tv_quote.volume)
        except Exception as exc:
            logger.debug("[PredictionEngine] TradingView live quote fallback deferred: %s", exc)
        return None

    sh_res, tv_res = await asyncio.gather(_probe_shoonya(), _probe_tv(), return_exceptions=True)
    chosen_tick = (
        sh_res if isinstance(sh_res, tuple) else (tv_res if isinstance(tv_res, tuple) else None)
    )
    is_index_sym = clean_sym in ("NIFTY 50", _BENCHMARK_SYMBOL, _VIX_SYMBOL)
    if chosen_tick is not None:
        feed_source, tick_px, tick_hi, tick_lo, tick_vol = chosen_tick
        data_delay_minutes = 0
        if df is not None and not df.empty and "close" in df.columns:
            df.iloc[-1, df.columns.get_loc("close")] = tick_px
            if "high" in df.columns:
                df.iloc[-1, df.columns.get_loc("high")] = max(float(df["high"].iloc[-1]), tick_hi or tick_px)
            if "low" in df.columns:
                df.iloc[-1, df.columns.get_loc("low")] = min(float(df["low"].iloc[-1]), tick_lo or tick_px)
            if "volume" in df.columns and tick_vol and not is_index_sym:
                hist_vol_med = float(df["volume"].iloc[:-1].median()) if len(df) > 1 else float(df["volume"].iloc[-1] or 0.0)
                if hist_vol_med > 0:
                    df.iloc[-1, df.columns.get_loc("volume")] = tick_vol

    # Tier 3: Off-Hours Settlement / Yahoo Fallback
    if not feed_source:
        from agents.data_ingestion.nse_live_quote import is_nse_market_open
        mkt_open = is_nse_market_open()
        if not mkt_open:
            feed_source = "NSE_BHAVCOPY_EOD"
            data_delay_minutes = 0
        else:
            feed_source = "YAHOO_NSE_DELAYED"
            data_delay_minutes = 15

    # Layer 1 Data Validation Contract: reject if < 60 bars (minimum 60 required for EMA50, MACD, RSI, ATR)
    if df is None or df.empty or len(df) < 60:
        available_bars = len(df) if df is not None else 0
        required_bars = 60
        bars_remaining = max(0, required_bars - available_bars)
        last_bar_iso = None
        first_date_str = None
        listing_range = None
        if df is not None and not df.empty:
            try:
                lts = df["timestamp"].iloc[-1] if "timestamp" in df.columns else df.index[-1]
                bdt = pd.to_datetime(lts)
                last_bar_iso = bdt.tz_localize(_IST).astimezone(timezone.utc).isoformat() if bdt.tzinfo is None else bdt.astimezone(timezone.utc).isoformat()
            except Exception:
                pass
            try:
                fts = df["timestamp"].iloc[0] if "timestamp" in df.columns else df.index[0]
                first_date_str = str(pd.to_datetime(fts).date())
            except Exception:
                pass
            try:
                hi = float(df["high"].max()) if "high" in df.columns else float(df["close"].max())
                lo = float(df["low"].min()) if "low" in df.columns else float(df["close"].min())
                last_close = float(df["close"].iloc[-1])
                first_open = float(df["open"].iloc[0]) if "open" in df.columns else float(df["close"].iloc[0])
                listing_range = {
                    "high": round(hi, 2),
                    "low": round(lo, 2),
                    "current": round(last_close, 2),
                    "listing_open": round(first_open, 2),
                }
            except Exception:
                pass

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()

        rationale_msg = (
            f"Insufficient historical data ({available_bars} daily bars available, minimum 60 required). "
            f"Newly listed equity (listed {first_date_str or 'recently'}) needs {bars_remaining} more trading sessions "
            f"before 60-day statistical models and regime filters activate."
            if available_bars > 0 else
            f"Insufficient historical data ({available_bars} daily bars available, minimum 60 required)."
        )

        res = {
            "symbol": clean_sym,
            "company_name": comp_name,
            "as_of": last_bar_iso or now_iso,
            "as_of_iso": last_bar_iso or now_iso,
            "prediction_timestamp": now_iso,
            "source": "LOCAL_HEURISTIC",
            "model_version": "v1.2.0-ensemble-6layer",
            "data_delay_minutes": data_delay_minutes,
            "feed_source": feed_source,
            "horizon": "5–8 Trading Days (Swing)",
            "status": "INSUFFICIENT_DATA",
            "direction": None,
            "probabilities": None,
            "confidence_score": None,
            "brier_score_historical": None,
            "price_levels": None,
            "market_context": None,
            "available_bars": available_bars,
            "required_bars": required_bars,
            "bars_remaining": bars_remaining,
            "first_trading_date": first_date_str,
            "listing_range": listing_range,
            "rationale": rationale_msg,
            "_cached_at": now_ts,
        }
        _store_prediction_cache(clean_sym, res)
        del ohlcv_map, df
        _trim_memory_if_lightweight()
        return res

    # Extract NIFTY 50 and India VIX data with bounded concurrent fallback (avoid sequential 10s+ hangs)
    nifty_df = df if clean_sym in ("NIFTY 50", _BENCHMARK_SYMBOL) else ohlcv_map.get(_BENCHMARK_SYMBOL)
    vix_df = ohlcv_map.get(_VIX_SYMBOL)

    async def _fallback_arb(sym_name: str):
        try:
            from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
            return await asyncio.wait_for(asyncio.to_thread(fetch_arbitrary_symbol, sym_name, "1y", "1d"), timeout=3.0)
        except Exception:
            return None

    fallback_tasks = {}
    if nifty_df is None or nifty_df.empty:
        fallback_tasks["nifty"] = _fallback_arb(_BENCHMARK_SYMBOL)
    if vix_df is None or vix_df.empty:
        fallback_tasks["vix"] = _fallback_arb(_VIX_SYMBOL)
    if fallback_tasks:
        keys = list(fallback_tasks.keys())
        vals = await asyncio.gather(*(fallback_tasks[k] for k in keys), return_exceptions=True)
        for k, v in zip(keys, vals):
            if not isinstance(v, Exception) and v is not None and not getattr(v, "empty", True):
                if k == "nifty":
                    nifty_df = v
                else:
                    vix_df = v

    nifty_close = _align_benchmark_close(df, nifty_df)
    latest_vix = float(vix_df["close"].iloc[-1]) if (vix_df is not None and not vix_df.empty and "close" in vix_df.columns) else 14.5

    # ── As-Of Timestamp: Stamped from the last received candle bar, NOT request clock time ──
    last_bar_ts = None
    if "timestamp" in df.columns and not df["timestamp"].empty:
        last_bar_ts = df["timestamp"].iloc[-1]
    elif isinstance(df.index, pd.DatetimeIndex) and len(df.index) > 0:
        last_bar_ts = df.index[-1]

    if last_bar_ts is not None:
        try:
            bdt = pd.to_datetime(last_bar_ts)
            bdt_ist = bdt.tz_localize(_IST) if bdt.tzinfo is None else bdt.tz_convert(_IST)
            as_of_str = bdt_ist.strftime("%Y-%m-%d %I:%M:%S %p IST")
            as_of_iso = bdt_ist.astimezone(timezone.utc).isoformat()
        except Exception:
            now_dt_ist = datetime.now(_IST)
            as_of_str = now_dt_ist.strftime("%Y-%m-%d %I:%M:%S %p IST")
            as_of_iso = now_dt_ist.astimezone(timezone.utc).isoformat()
    else:
        now_dt_ist = datetime.now(_IST)
        as_of_str = now_dt_ist.strftime("%Y-%m-%d %I:%M:%S %p IST")
        as_of_iso = now_dt_ist.astimezone(timezone.utc).isoformat()

    now_utc = datetime.now(timezone.utc)
    prediction_timestamp = now_utc.isoformat()

    # ── Layer 2: Technical Feature Engine ────────────────────────────────────
    close_s = df["close"]
    high_s = df["high"]
    low_s = df["low"]
    vol_s = df["volume"]

    c_last = float(close_s.iloc[-1])
    h_last = float(high_s.iloc[-1])
    l_last = float(low_s.iloc[-1])

    ema20_s = calculate_ema(close_s, 20)
    ema50_s = calculate_ema(close_s, 50)
    ema200_s = calculate_ema(close_s, 200)

    ema20_val = float(ema20_s.iloc[-1]) if not ema20_s.empty else c_last
    ema50_val = float(ema50_s.iloc[-1]) if not ema50_s.empty else c_last
    ema200_val = float(ema200_s.iloc[-1]) if not ema200_s.empty else c_last

    rsi_s = calculate_rsi(close_s, 14)
    rsi_val = float(rsi_s.iloc[-1]) if not rsi_s.empty else 50.0

    macd_line, macd_sig, macd_hist = calculate_macd(close_s, 12, 26, 9)
    macd_hist_val = float(macd_hist.iloc[-1]) if not macd_hist.empty else 0.0

    atr_s = calculate_atr(high_s, low_s, close_s, 14)
    atr14_val = float(atr_s.iloc[-1]) if not atr_s.empty else (c_last * 0.015)

    adx_s = calculate_adx(high_s, low_s, close_s, 14)
    adx_val = float(adx_s.iloc[-1]) if not adx_s.empty else 20.0

    bb_width_s = calculate_bollinger_width(close_s, 20, 2.0)
    bb_width_val = float(bb_width_s.iloc[-1]) if not bb_width_s.empty else 5.0

    hist_vol_median = float(vol_s.median()) if (vol_s is not None and not vol_s.empty) else 0.0
    vol_ratio_val = 1.0 if (is_index_sym or hist_vol_median <= 0.0) else calculate_volume_ratio(vol_s, 20)
    supports, resistances = calculate_swing_pivots(high_s, low_s, close_s, window=5)

    st_values, st_dirs = calculate_supertrend(df, period=10, multiplier=3.0)
    st_dir_val = int(st_dirs.iloc[-1]) if not st_dirs.empty else 1
    st_val = float(st_values.iloc[-1]) if not st_values.empty else c_last

    vol_profile = calculate_volume_profile(df, lookback=50, n_bins=20)

    # ── Layer 4: Market Intelligence & Relative Strength ─────────────────────
    rs_20d_val = calculate_relative_strength(close_s, nifty_close, window=20)

    # Determine VIX Regime
    if latest_vix < 13.0:
        vix_regime = "COMPRESSION_LOW"
    elif latest_vix <= 18.0:
        vix_regime = "NORMAL_SWING"
    elif latest_vix <= 24.0:
        vix_regime = "ELEVATED_RISK"
    else:
        vix_regime = "PANIC_DEFENSIVE"

    # Trend regime string
    if c_last > ema20_val and ema20_val > ema50_val and ema50_val > ema200_val:
        trend_regime = "STRONG_BULLISH"
    elif c_last < ema20_val and ema20_val < ema50_val and ema50_val < ema200_val:
        trend_regime = "STRONG_BEARISH"
    elif c_last > ema200_val:
        trend_regime = "MILD_BULLISH"
    else:
        trend_regime = "CONSOLIDATION"

    # ── Layer 3: Probabilistic 3-Class Ensemble ──────────────────────────────
    prob_up, prob_down, prob_sideways, confidence_score = compute_3class_probabilities(
        close=c_last,
        ema20=ema20_val,
        ema50=ema50_val,
        ema200=ema200_val,
        rsi=rsi_val,
        macd_hist=macd_hist_val,
        supertrend_dir=st_dir_val,
        adx=adx_val,
        vol_ratio=vol_ratio_val,
        rs_20d=rs_20d_val,
        vix_level=latest_vix,
    )

    # Query ML Ensemble (Remote Sidecar Box B if configured, local calibrated baseline)
    prediction_source = "LOCAL_HEURISTIC"
    ml_res = None
    try:
        from agents.ai_engine.ensemble import predict_advanced
        df_for_ml = df.copy()
        if "open" not in df_for_ml.columns and "close" in df_for_ml.columns:
            df_for_ml["open"] = df_for_ml["close"]
        if "rsi" not in df_for_ml.columns:
            from agents.feature_engine.indicators import calculate_indicators
            df_for_ml = calculate_indicators(df_for_ml)
        ml_res = await asyncio.wait_for(
            asyncio.to_thread(
                predict_advanced,
                df_for_ml,
                symbol=clean_sym,
                offline=True,
                force_refresh=force_refresh,
            ),
            timeout=12.0,
        )
        if ml_res and isinstance(ml_res, dict):
            prediction_source = ml_res.get("source", "LOCAL_HEURISTIC")
    except Exception as exc:
        logger.debug("[PredictionEngine] ML ensemble query failed for %s: %s", clean_sym, exc)
        prediction_source = "LOCAL_HEURISTIC"
    finally:
        if "df_for_ml" in locals():
            del df_for_ml

    if ml_res and prediction_source in ("ML_SIDECAR", "ML_ENSEMBLE") and not bool(ml_res.get("is_vetoed", False)):
        prob_up, prob_down, prob_sideways = _blend_3class_with_binary_vote(
            prob_up,
            prob_down,
            prob_sideways,
            float(ml_res.get("prob_up", 50.0)),
            float(ml_res.get("prob_down", 50.0)),
            logit_scale=45.0,
            sideways_weight=0.25,
            conv_scale=60.0,
        )
        # Prefer calibrated win probability when sidecar exposes raw directional margin as `confidence`
        ml_cal_win = ml_res.get("calibrated_trade_win_probability")
        ml_raw_conf = ml_res.get("confidence", confidence_score)
        chosen_conf = float(ml_cal_win if ml_cal_win is not None else ml_raw_conf)
        confidence_score = round(min(max(chosen_conf, 45.0), 92.0), 1)

    # Anomaly veto propagation from Box B / local detector
    is_vetoed = bool(ml_res.get("is_vetoed", False)) if isinstance(ml_res, dict) else False
    anomaly_tier = (ml_res.get("anomaly_tier", "CLEAN") if isinstance(ml_res, dict) else "CLEAN")
    if isinstance(ml_res, dict) and str(ml_res.get("direction", "")).upper() in ("SKIP", "HOLD"):
        if ml_res.get("is_vetoed") or anomaly_tier == "SEVERE_ANOMALY":
            is_vetoed = True
    if not is_vetoed:
        try:
            from agents.ai_engine.anomaly_detector import get_anomaly_detector
            local_anom = get_anomaly_detector().score_row(df)
            if local_anom.get("is_vetoed", False):
                is_vetoed = True
                anomaly_tier = local_anom.get("tier", "SEVERE_ANOMALY")
        except Exception:
            pass

    # Direction Classification
    if is_vetoed:
        direction = "SKIP"
        confidence_score = 0.0
    elif prob_up >= 50.0 and prob_up > prob_down:
        direction = "UP"
    elif prob_down >= 50.0 and prob_down > prob_up:
        direction = "DOWN"
    else:
        direction = "SIDEWAYS"

    from agents.market_intelligence.watchlist_analyzer import calculate_time_horizon
    is_act = (not is_vetoed) and direction in ("UP", "DOWN", "LONG", "SHORT")
    prelim_target = (
        c_last + (2.0 * atr14_val) if direction == "UP" else
        c_last - (2.0 * atr14_val) if direction == "DOWN" else
        c_last
    )
    prelim_horizon_meta = calculate_time_horizon(
        is_actionable=is_act,
        entry=float(c_last),
        target=float(prelim_target) if is_act else None,
        atr14=float(atr14_val),
        timeframe="1d",
    )
    horizon_bars = int(prelim_horizon_meta.get("est_bars") or 5)

    # ── Layer 5: Risk & Dynamic Price Range Forecasting ──────────────────────
    range_data = calculate_price_range(
        reference_price=c_last,
        atr14=atr14_val,
        prob_up=50.0 if is_vetoed else prob_up,
        prob_down=50.0 if is_vetoed else prob_down,
        prob_sideways=0.0 if is_vetoed else prob_sideways,
        supports=supports,
        resistances=resistances,
        vix_level=latest_vix,
        horizon_bars=horizon_bars,
    )
    if (not is_vetoed) and direction in ("UP", "DOWN") and range_data.get("scenario") == "SIDEWAYS":
        direction = "SIDEWAYS"
        is_act = False

    horizon_meta = calculate_time_horizon(
        is_actionable=is_act,
        entry=float(c_last),
        target=float(range_data["expected_target"]) if is_act else None,
        atr14=float(atr14_val),
        timeframe="1d",
    )
    horizon_bars = max(3, int(range_data.get("horizon_bars") or horizon_meta.get("est_bars") or 5))
    dynamic_horizon = horizon_meta.get("short", "5–8 Days (Swing)")

    # ── Forward Outcome Tracking & Honest Walk-Forward Validation Metrics ────
    outcome_stats = _record_and_resolve_outcomes(
        symbol=clean_sym,
        df=df,
        direction=direction,
        prob_up=prob_up,
        prob_down=prob_down,
        prob_sideways=prob_sideways,
        horizon_bars=horizon_bars,
        atr14=atr14_val,
        is_vetoed=is_vetoed,
        model_votes=(ml_res.get("model_votes") if isinstance(ml_res, dict) else None),
    )
    from agents.ai_engine.backtest_validator import load_validation_summary, run_walk_forward_backtest
    persisted_val = load_validation_summary(clean_sym)
    is_lw = (
        os.getenv("LIGHTWEIGHT_API_MODE", "").strip().lower() in ("1", "true", "yes", "on")
        or (os.getenv("LIGHTWEIGHT_API_MODE", "").strip() == "" and bool(getattr(__import__("config.settings", fromlist=["settings"]), "LIGHTWEIGHT_API_MODE", True)))
    )

    if outcome_stats["sample_count"] > 0 and outcome_stats["brier_score"] is not None:
        wf_n = int((persisted_val or {}).get("sample_count") or 0)
        wf_b = (persisted_val or {}).get("brier_score")
        wf_acc = (persisted_val or {}).get("directional_accuracy")
        if wf_n > 0 and wf_b is not None:
            tot_n = wf_n + outcome_stats["sample_count"]
            brier_hist = round(((wf_b * wf_n) + (outcome_stats["brier_score"] * outcome_stats["sample_count"])) / tot_n, 4)
            dir_acc_val = (
                round(((wf_acc * wf_n) + (outcome_stats["directional_accuracy"] * outcome_stats["sample_count"])) / tot_n, 1)
                if (wf_acc is not None and outcome_stats["directional_accuracy"] is not None)
                else (wf_acc if wf_acc is not None else outcome_stats["directional_accuracy"])
            )
            val_metrics = {
                "brier_score": brier_hist,
                "directional_accuracy": dir_acc_val,
                "sample_count": tot_n,
                "embargo_bars": int((persisted_val or {}).get("embargo_bars") or 5),
                "source": "walk_forward+outcomes",
            }
        else:
            brier_hist = outcome_stats["brier_score"]
            val_metrics = {
                "brier_score": brier_hist,
                "directional_accuracy": outcome_stats["directional_accuracy"],
                "sample_count": outcome_stats["sample_count"],
                "embargo_bars": 5,
                "source": "forward_outcomes",
            }
    elif isinstance(persisted_val, dict) and persisted_val.get("brier_score") is not None and int(persisted_val.get("sample_count") or 0) > 0:
        brier_hist = persisted_val["brier_score"]
        val_metrics = {
            "brier_score": brier_hist,
            "directional_accuracy": persisted_val.get("directional_accuracy"),
            "sample_count": int(persisted_val.get("sample_count") or 0),
            "embargo_bars": int(persisted_val.get("embargo_bars") or 5),
            "source": "walk_forward_persisted",
        }
    elif (not is_lw) and len(df) >= 120:
        wf_res = await asyncio.to_thread(
            run_walk_forward_backtest,
            df,
            n_splits=4,
            embargo_bars=5,
            forward_bars=min(horizon_bars, 5),
            benchmark_close=nifty_close if not nifty_close.empty else None,
            vix_series=vix_df["close"] if (vix_df is not None and not vix_df.empty and "close" in vix_df.columns) else None,
            persist_summary=True,
            symbol=clean_sym,
        )
        brier_hist = wf_res.get("brier_score")
        val_metrics = {
            "brier_score": brier_hist,
            "directional_accuracy": wf_res.get("directional_accuracy"),
            "sample_count": int(wf_res.get("sample_count") or 0),
            "embargo_bars": int(wf_res.get("embargo_bars") or 5),
            "source": "walk_forward_live",
        }
    else:
        brier_hist = None
        val_metrics = {
            "brier_score": None,
            "directional_accuracy": None,
            "sample_count": 0,
            "embargo_bars": 5,
            "source": "unavailable",
        }

    # ── Layer 6: Final Prediction Contract & Rationale ───────────────────────
    rationale = build_prediction_rationale(
        direction=direction,
        prob_up=prob_up,
        prob_down=prob_down,
        prob_sideways=prob_sideways,
        rs_20d=rs_20d_val,
        close=c_last,
        ema50=ema50_val,
        ema200=ema200_val,
        rsi=rsi_val,
        supertrend_dir=st_dir_val,
        vix_level=latest_vix,
        target_price=range_data["expected_target"],
    )

    payload = {
        "symbol": clean_sym,
        "company_name": comp_name,
        "as_of": as_of_str,
        "as_of_iso": as_of_iso,
        "data_delay_minutes": data_delay_minutes,
        "feed_source": feed_source,
        "horizon": dynamic_horizon,
        "horizon_label": dynamic_horizon,
        "horizon_bars": horizon_bars,
        "prediction_horizon": dynamic_horizon,
        "horizon_details": horizon_meta,
        "model_version": "v1.2.0-ml-sidecar" if prediction_source == "ML_SIDECAR" else "v1.2.0-ensemble-6layer",
        "prediction_timestamp": prediction_timestamp,
        "source": prediction_source,
        "status": "PREDICTION_ACTIVE",
        "direction": direction,
        "is_vetoed": is_vetoed,
        "anomaly_tier": anomaly_tier,
        "calibrated_trade_win_probability": (
            ml_res.get("calibrated_trade_win_probability")
            if (isinstance(ml_res, dict) and prediction_source in ("ML_SIDECAR", "ML_ENSEMBLE"))
            else confidence_score
        ),
        "model_votes": (ml_res.get("model_votes") if isinstance(ml_res, dict) else None),
        "probabilities": {
            "bullish": prob_up,
            "bearish": prob_down,
            "sideways": prob_sideways,
            "up": prob_up,
            "down": prob_down,
        },
        "bullish_probability": prob_up,
        "bearish_probability": prob_down,
        "sideways_probability": prob_sideways,
        "confidence_score": confidence_score,
        "brier_score_historical": brier_hist,
        "validation_metrics": val_metrics,
        "price_levels": {
            "reference_price": range_data["reference_price"],
            "entry_reference": range_data.get("entry_reference", range_data["reference_price"]),
            "lower_range": range_data["lower_range"],
            "upper_range": range_data["upper_range"],
            "expected_target": range_data["expected_target"],
            "target_1": range_data.get("target_1", range_data["expected_target"]),
            "target_2": range_data.get("target_2", range_data["expected_target"]),
            "stop_loss": range_data["stop_loss"],
            "risk_reward_ratio": range_data["risk_reward_ratio"],
            "scenario": range_data["scenario"],
            "range_width_pct": range_data["range_width_pct"],
        },
        "market_context": {
            "vix_level": round(latest_vix, 2),
            "vix_regime": vix_regime,
            "nifty_rs_20d": round(rs_20d_val, 2),
            "trend_regime": trend_regime,
            "supertrend_direction": "BULLISH" if st_dir_val == 1 else "BEARISH",
            "supertrend_level": round(st_val, 2),
            "volume_profile": vol_profile,
            "nearest_supports": supports[:2],
            "nearest_resistances": resistances[:2],
        },
        "indicators": {
            "rsi_14": round(rsi_val, 1),
            "adx_14": round(adx_val, 1),
            "atr_14": round(atr14_val, 2),
            "bollinger_width": round(bb_width_val, 2),
            "volume_ratio_20": round(vol_ratio_val, 2),
            "ema_20": round(ema20_val, 2),
            "ema_50": round(ema50_val, 2),
            "ema_200": round(ema200_val, 2),
        },
        "rationale": rationale,
        "_cached_at": now_ts,
    }

    _store_prediction_cache(clean_sym, payload)
    del (
        ohlcv_map,
        df,
        nifty_df,
        vix_df,
        nifty_close,
        close_s,
        high_s,
        low_s,
        vol_s,
        ema20_s,
        ema50_s,
        ema200_s,
        rsi_s,
        macd_line,
        macd_sig,
        macd_hist,
        atr_s,
        adx_s,
        bb_width_s,
        st_values,
        st_dirs,
    )
    _trim_memory_if_lightweight()
    return payload


async def batch_predict_stocks(
    symbols: List[str],
    force_refresh: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Batch prediction runner for multiple stock symbols."""
    clean_symbols = [s.strip().upper().replace(".NS", "") for s in symbols if s.strip()]
    if not clean_symbols:
        return {}

    # Run predictions concurrently
    tasks = [predict_stock_price(sym, force_refresh=force_refresh) for sym in clean_symbols]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    out = {}
    for sym, res in zip(clean_symbols, results):
        if isinstance(res, Exception):
            logger.error("[PredictionEngine] Batch prediction exception on %s: %s", sym, res)
            out[sym] = {
                "symbol": sym,
                "status": "ERROR",
                "error": str(res),
            }
        else:
            out[sym] = res

    return out
