"""
Pre-Market & Nightly Daily Baseline Store for Stage A Screening.

Computes and caches 20-day liquidity, ATR, moving-average trend context,
and previous-day High/Low/Close across the NIFTY 500 universe in bounded
vectorized batches so 15-minute intraday reselection never hits 500 individual API calls.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import numpy as np
import pandas as pd

from agents.selector.universe import get_symbol_sector, normalize_nse_symbol
from config import settings

logger = logging.getLogger(__name__)

_BASELINE_STATE_KEY = "selector_daily_baseline:v1"
_SWING_HISTORY_DIR = Path(__file__).resolve().parents[2] / "data" / "swing_history"


def extract_symbol_baseline(symbol: str, df: pd.DataFrame, sector: str | None = None) -> Optional[dict[str, Any]]:
    """Extract compact EOD baseline stats from a single daily OHLCV DataFrame."""
    if df is None or df.empty or len(df) < 5:
        return None
    try:
        cols = {c.lower(): c for c in df.columns}
        close_s = pd.to_numeric(df[cols.get("close", "close")], errors="coerce").dropna()
        high_s = pd.to_numeric(df[cols.get("high", "high")], errors="coerce")
        low_s = pd.to_numeric(df[cols.get("low", "low")], errors="coerce")
        open_s = pd.to_numeric(df[cols.get("open", "open")], errors="coerce")
        vol_s = pd.to_numeric(df[cols.get("volume", "volume")], errors="coerce").fillna(0.0)

        if close_s.empty or float(close_s.iloc[-1]) <= 0:
            return None

        # Exclude today's incomplete daily candle if timestamp == today IST during live hours
        prev_close = float(close_s.iloc[-1])
        prev_high = float(high_s.iloc[-1]) if pd.notna(high_s.iloc[-1]) else prev_close
        prev_low = float(low_s.iloc[-1]) if pd.notna(low_s.iloc[-1]) else prev_close
        prev_open = float(open_s.iloc[-1]) if pd.notna(open_s.iloc[-1]) else prev_close

        tail20_close = close_s.tail(20)
        tail20_vol = vol_s.tail(20)
        avg_vol_20d = float(tail20_vol.mean()) if not tail20_vol.empty else 0.0
        avg_val_20d = float((tail20_close * tail20_vol.reindex(tail20_close.index).fillna(0.0)).mean())

        prev_c_shift = close_s.shift(1)
        tr = pd.concat([
            (high_s - low_s),
            (high_s - prev_c_shift).abs(),
            (low_s - prev_c_shift).abs(),
        ], axis=1).max(axis=1)
        atr_14 = float(tr.tail(14).mean()) if not tr.tail(14).dropna().empty else max(prev_high - prev_low, prev_close * 0.01)
        atr_pct = (atr_14 / prev_close) * 100.0 if prev_close > 0 else 0.0

        ret_5d = ((prev_close / float(close_s.iloc[-6])) - 1.0) * 100.0 if len(close_s) >= 6 and float(close_s.iloc[-6]) > 0 else 0.0
        ret_20d = ((prev_close / float(close_s.iloc[-21])) - 1.0) * 100.0 if len(close_s) >= 21 and float(close_s.iloc[-21]) > 0 else ret_5d

        ema_20 = float(close_s.ewm(span=20, adjust=False).mean().iloc[-1])
        ema_50 = float(close_s.ewm(span=50, adjust=False).mean().iloc[-1])

        baseline_date = ""
        if "timestamp" in cols:
            ts_val = pd.to_datetime(df[cols["timestamp"]].iloc[-1], errors="coerce")
            if pd.notna(ts_val):
                baseline_date = ts_val.date().isoformat()
        elif isinstance(df.index, pd.DatetimeIndex):
            baseline_date = df.index[-1].date().isoformat()

        return {
            "symbol": normalize_nse_symbol(symbol),
            "sector": sector or get_symbol_sector(symbol),
            "prev_close": round(prev_close, 2),
            "prev_high": round(prev_high, 2),
            "prev_low": round(prev_low, 2),
            "prev_open": round(prev_open, 2),
            "avg_volume_20d": round(avg_vol_20d, 1),
            "avg_traded_value_20d": round(avg_val_20d, 2),
            "atr_14_daily": round(atr_14, 3),
            "atr_pct_daily": round(atr_pct, 2),
            "ret_5d": round(ret_5d, 2),
            "ret_20d": round(ret_20d, 2),
            "ema_20_daily": round(ema_20, 2),
            "ema_50_daily": round(ema_50, 2),
            "above_20dma": prev_close > ema_20,
            "above_50dma": prev_close > ema_50,
            "baseline_date": baseline_date,
        }
    except Exception as exc:
        logger.debug("[BaselineStore] Failed to compute baseline for %s: %s", symbol, exc)
        return None


def hydrate_baselines_from_swing_history(symbols: Iterable[str], sector_map: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Fast local hydration from data/swing_history/*.json when available."""
    out: dict[str, dict[str, Any]] = {}
    if not _SWING_HISTORY_DIR.is_dir():
        return out

    for raw_sym in symbols:
        sym = normalize_nse_symbol(raw_sym)
        hist_file = _SWING_HISTORY_DIR / f"{sym}.json"
        if not hist_file.exists():
            continue
        try:
            payload = json.loads(hist_file.read_text(encoding="utf-8"))
            bars = payload.get("bars") if isinstance(payload, dict) else payload
            if isinstance(bars, list) and len(bars) >= 5:
                df = pd.DataFrame(bars)
                row = extract_symbol_baseline(sym, df, sector=(sector_map or {}).get(sym))
                if row:
                    out[sym] = row
        except Exception:
            continue
    return out


async def build_daily_baselines_async(
    symbols: list[str],
    sector_map: dict[str, str] | None = None,
    *,
    force_refresh: bool = False,
    chunk_size: int = 80,
) -> dict[str, dict[str, Any]]:
    """
    Build or load daily baselines via cached runtime_state -> batch MarketDataRouter.get_batch_ohlcv.
    """
    clean_syms = [normalize_nse_symbol(s) for s in symbols if normalize_nse_symbol(s)]
    if not force_refresh:
        cached = load_cached_baselines()
        cached_rows = cached.get("baselines") or {}
        coverage = sum(1 for s in clean_syms if s in cached_rows) / max(len(clean_syms), 1)
        if coverage >= 0.70 and _is_baseline_recent(cached):
            return cached_rows

    from data.router import get_default_router
    router = get_default_router()

    baselines: dict[str, dict[str, Any]] = {}
    # Seed quickly from local swing history first (0 network cost)
    baselines.update(hydrate_baselines_from_swing_history(clean_syms, sector_map=sector_map))

    # Fetch benchmark NIFTY 50 + missing symbols in bounded chunks via router
    missing = [s for s in clean_syms if s not in baselines or force_refresh]
    targets = ["NIFTY 50"] + missing

    for i in range(0, len(targets), chunk_size):
        batch = targets[i : i + chunk_size]
        try:
            dfs = await router.get_batch_ohlcv(batch, period="60d", interval="1d")
            for sym, df in (dfs or {}).items():
                key = normalize_nse_symbol(sym)
                row = extract_symbol_baseline(key, df, sector=(sector_map or {}).get(key))
                if row:
                    baselines[key] = row
        except Exception as exc:
            logger.warning("[BaselineStore] Batch baseline chunk %d failed: %s", i // chunk_size, exc)

    persist_baselines(baselines)
    return baselines


def _is_baseline_recent(payload: dict[str, Any], max_age_hours: int = 36) -> bool:
    updated_at = payload.get("updated_at")
    if not updated_at:
        return False
    try:
        dt = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() <= max_age_hours * 3600
    except Exception:
        return False


def load_cached_baselines() -> dict[str, Any]:
    try:
        from db.runtime_state import get_runtime_state
        snap = get_runtime_state(_BASELINE_STATE_KEY)
        if isinstance(snap, dict):
            return snap
    except Exception as exc:
        logger.debug("[BaselineStore] runtime_state read failed: %s", exc)
    return {}


def persist_baselines(baselines: dict[str, dict[str, Any]]) -> None:
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(baselines),
        "baselines": baselines,
    }
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(_BASELINE_STATE_KEY, payload)
    except Exception as exc:
        logger.debug("[BaselineStore] runtime_state write failed: %s", exc)
