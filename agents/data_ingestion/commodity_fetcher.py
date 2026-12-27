"""
Keyless Commodity Futures Proxy Fetcher (COMEX / NYMEX / ICE via yFinance).

ZERO paid APIs, ZERO fabricated prices/OI, Render Free 512MB RAM friendly:
- Fetches delayed continuous futures proxies (GC=F, SI=F, CL=F, BZ=F, NG=F, HG=F)
  plus DX-Y.NYB for DXY return correlation.
- Uses bounded in-memory TTL caching (default 300s).
- Clearly tags every conversion as `ESTIMATED_PARITY_INR` (excludes import duty,
  GST, and local MCX basis spread).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dtime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from agents.market_intelligence.nse_holidays import get_holiday_name, is_holiday
from config import settings

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_MCX_START = dtime(9, 0, 0)
_MCX_END = dtime(23, 30, 0)

_CACHE_LOCK = threading.Lock()
_FRAME_CACHE: Dict[str, Any] = {"timestamp": 0.0, "frames": {}, "dxy_1d": pd.DataFrame(), "errors": {}}


def reset_commodity_cache() -> None:
    """Clear bounded in-memory commodity OHLCV cache (used in unit tests)."""
    with _CACHE_LOCK:
        _FRAME_CACHE["timestamp"] = 0.0
        _FRAME_CACHE["frames"] = {}
        _FRAME_CACHE["dxy_1d"] = pd.DataFrame()
        _FRAME_CACHE["errors"] = {}


def get_mcx_session_status(dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Return MCX reference trading-hours status (Mon–Fri, holiday-aware IST)."""
    now = dt or datetime.now(_IST)
    if now.tzinfo is not None:
        now_ist = now.astimezone(_IST)
    else:
        now_ist = now.replace(tzinfo=timezone.utc).astimezone(_IST)

    t = dtime(now_ist.hour, now_ist.minute, now_ist.second)
    if now_ist.weekday() >= 5:
        return {
            "is_open": False,
            "status": "MCX_WEEKEND",
            "label": "MCX Closed (Weekend)",
            "hours_ref": "09:00–23:30 IST (Mon–Fri ref)",
            "source": "MCX_HOURS_REF",
        }
    if is_holiday(now_ist.date()):
        hname = get_holiday_name(now_ist.date())
        return {
            "is_open": False,
            "status": "MCX_HOLIDAY",
            "label": f"MCX Holiday{': ' + hname if hname else ''}",
            "hours_ref": "09:00–23:30 IST (Mon–Fri ref)",
            "source": "MCX_HOURS_REF",
        }
    if _MCX_START <= t < _MCX_END:
        return {
            "is_open": True,
            "status": "MCX_OPEN",
            "label": "MCX Session Window Active (Ref)",
            "hours_ref": "09:00–23:30 IST (Mon–Fri ref)",
            "source": "MCX_HOURS_REF",
        }
    return {
        "is_open": False,
        "status": "MCX_OFF_HOURS",
        "label": "MCX Off-Hours (Ref)",
        "hours_ref": "09:00–23:30 IST (Mon–Fri ref)",
        "source": "MCX_HOURS_REF",
    }


def get_global_commodity_session_status(dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Return London / New York COMEX global commodities session status (UTC, Mon–Fri)."""
    now = dt or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now_utc = now.replace(tzinfo=timezone.utc)
    else:
        now_utc = now.astimezone(timezone.utc)
    if now_utc.weekday() >= 5:
        return {
            "is_open": False,
            "session": "WEEKEND_CLOSED",
            "label": "Global COMEX/LBMA Closed (Weekend)",
            "hours_utc": "London 08:00–16:30 · NY/COMEX 13:20–22:00 UTC",
            "source": "GLOBAL_HOURS_REF",
        }
    hm = now_utc.hour * 60 + now_utc.minute
    london = 480 <= hm < 990
    ny = 800 <= hm < 1320
    if london and ny:
        sess, lbl = "LONDON_NY_OVERLAP", "London + NY Overlap (Peak Liquidity)"
    elif ny:
        sess, lbl = "NEW_YORK_COMEX", "NY / COMEX Session Active"
    elif london:
        sess, lbl = "LONDON_BULLION", "London Session Active"
    else:
        sess, lbl = "ASIA_GLOBEX", "Asia / Globex Off-Peak Session"
    return {
        "is_open": True,
        "session": sess,
        "label": lbl,
        "hours_utc": "London 08:00–16:30 · NY/COMEX 13:20–22:00 UTC",
        "source": "GLOBAL_HOURS_REF",
    }


def get_fx_usd_inr() -> Tuple[Optional[float], str]:
    """Fetch USD/INR rate and provenance via FXRateService (no fabricated fallback)."""
    try:
        from agents.execution.currency import FXRateService

        rec = FXRateService.get_instance().get_fx_rate("USD", "INR")
        if rec is not None and float(getattr(rec, "rate", 0.0) or 0.0) > 0:
            return float(rec.rate), str(getattr(rec, "source", "FXRateService") or "FXRateService")
    except Exception as exc:
        logger.debug("[Commodity] FXRateService USD/INR unavailable: %s", exc)
    return None, "unavailable"


def convert_usd_to_mcx_inr(
    usd_price: Optional[float],
    symbol: str,
    fx_usd_inr: Optional[float],
) -> Optional[float]:
    """Convert global USD commodity quote into estimated MCX INR parity (excludes duty/GST/basis)."""
    if usd_price is None or fx_usd_inr is None:
        return None
    if usd_price <= 0 or fx_usd_inr <= 0:
        return None
    meta = getattr(settings, "COMMODITY_SYMBOLS", {}).get(str(symbol or "").upper())
    if not meta:
        return None
    factor = float(meta.get("mcx_conversion_factor", 1.0))
    return round(float(usd_price) * factor * float(fx_usd_inr), 2)


def _normalize_yf_df(raw_df: Any, *, drop_last_forming: bool = True) -> pd.DataFrame:
    if raw_df is None or not isinstance(raw_df, pd.DataFrame) or raw_df.empty:
        return pd.DataFrame()
    df = raw_df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [str(c[0]).lower() for c in df.columns]
    else:
        df.columns = [str(c).lower() for c in df.columns]

    required = {"open", "high", "low", "close"}
    if not required.issubset(set(df.columns)):
        return pd.DataFrame()

    if isinstance(df.index, pd.DatetimeIndex):
        ts = df.index
        if ts.tz is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        df["timestamp"] = ts
    elif "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    else:
        return pd.DataFrame()

    if "volume" not in df.columns:
        df["volume"] = 0.0

    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    out = (
        df[["timestamp", "open", "high", "low", "close", "volume"]]
        .dropna(subset=["timestamp", "open", "high", "low", "close"])
        .drop_duplicates(subset=["timestamp"])
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)
    if drop_last_forming and len(out) >= 2:
        out = out.iloc[:-1].reset_index(drop=True)
    return out


def resample_1h_to_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
    """Resample completed 1h OHLCV frames into 4h OHLCV bars."""
    if df_1h is None or df_1h.empty or len(df_1h) < 4:
        return pd.DataFrame()
    work = df_1h.set_index("timestamp")
    agg = (
        work.resample("4h", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    if len(agg) >= 2:
        agg = agg.iloc[:-1].reset_index(drop=True)
    return agg


def _default_yf_downloader(ticker: str, interval: str, period: str) -> pd.DataFrame:
    """
    Fetch OHLCV directly from Yahoo Finance public Chart v8 JSON via httpx
    (avoids yfinance's SQLite tz/cookie cache OperationalError on read-only hosts).
    """
    from urllib.parse import quote
    import httpx

    enc = quote(str(ticker), safe="")
    # Map friendly range labels to universally supported Yahoo Chart v8 ranges
    range_map = {"7d": "5d", "30d": "1mo"}
    rng = range_map.get(str(period), str(period))
    headers = {"User-Agent": "Mozilla/5.0"}
    last_err: Optional[Exception] = None

    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{enc}?range={rng}&interval={interval}"
        try:
            resp = httpx.get(url, headers=headers, timeout=8.0)
            if resp.status_code != 200:
                last_err = RuntimeError(f"Yahoo HTTP {resp.status_code} ({host})")
                continue
            payload = resp.json()
            results = ((payload or {}).get("chart") or {}).get("result") or []
            if not results:
                last_err = RuntimeError(f"Empty chart result ({host})")
                continue
            r0 = results[0] or {}
            ts_list = r0.get("timestamp") or []
            quotes = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
            opens = quotes.get("open") or []
            highs = quotes.get("high") or []
            lows = quotes.get("low") or []
            closes = quotes.get("close") or []
            vols = quotes.get("volume") or []
            rows = []
            for i, ts in enumerate(ts_list):
                if i >= len(closes):
                    break
                o = opens[i] if i < len(opens) else None
                h = highs[i] if i < len(highs) else None
                l = lows[i] if i < len(lows) else None
                c = closes[i]
                if o is None or h is None or l is None or c is None:
                    continue
                v = vols[i] if (i < len(vols) and vols[i] is not None) else 0.0
                rows.append({
                    "timestamp": pd.to_datetime(int(ts), unit="s", utc=True),
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": float(v),
                })
            if not rows:
                last_err = RuntimeError(f"No valid OHLCV bars ({host})")
                continue
            return pd.DataFrame(rows)
        except Exception as exc:
            last_err = exc

    if last_err is not None:
        raise last_err
    return pd.DataFrame()


def fetch_commodity_frames(
    symbols: Optional[List[str]] = None,
    *,
    force_refresh: bool = False,
    yf_downloader: Optional[Callable[[str, str, str], pd.DataFrame]] = None,
) -> Dict[str, Any]:
    """
    Fetch (or return cached) 1d, 4h, and 15m completed OHLCV frames for
    configured commodity proxy tickers plus DX-Y.NYB daily closes.
    """
    catalog: Dict[str, Dict[str, Any]] = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    target_syms = [s for s in (symbols or list(catalog.keys())) if s in catalog]
    ttl = float(getattr(settings, "COMMODITY_CACHE_TTL_SEC", 300.0))
    now_ts = time.time()

    if yf_downloader is None and not force_refresh:
        with _CACHE_LOCK:
            cached_frames = _FRAME_CACHE.get("frames") or {}
            age = now_ts - float(_FRAME_CACHE.get("timestamp") or 0.0)
            if cached_frames and age < ttl and all(s in cached_frames for s in target_syms):
                return {
                    "frames": {s: cached_frames[s] for s in target_syms if s in cached_frames},
                    "dxy_1d": _FRAME_CACHE.get("dxy_1d", pd.DataFrame()),
                    "errors": dict(_FRAME_CACHE.get("errors") or {}),
                    "cache_hit": True,
                }

    downloader = yf_downloader or _default_yf_downloader
    frames: Dict[str, Dict[str, pd.DataFrame]] = {}
    errors: Dict[str, str] = {}

    for sym in target_syms:
        meta = catalog[sym]
        ticker = str(meta["yahoo_ticker"])
        sym_bundle: Dict[str, pd.DataFrame] = {}
        try:
            d1_raw = downloader(ticker, "1d", "6mo")
            d1 = _normalize_yf_df(d1_raw, drop_last_forming=True)
            h1_raw = downloader(ticker, "1h", "30d")
            h1 = _normalize_yf_df(h1_raw, drop_last_forming=True)
            m15_raw = downloader(ticker, "15m", "7d")
            m15 = _normalize_yf_df(m15_raw, drop_last_forming=True)
            sym_bundle = {
                "1d": d1,
                "1h": h1,
                "4h": resample_1h_to_4h(h1),
                "15m": m15,
            }
            if d1.empty and h1.empty and m15.empty:
                errors[sym] = "EMPTY_YFINANCE_RESPONSE"
        except Exception as exc:
            logger.warning("[Commodity] yFinance fetch failed for %s (%s): %s", sym, ticker, exc)
            errors[sym] = str(exc)[:140]
            sym_bundle = {"1d": pd.DataFrame(), "1h": pd.DataFrame(), "4h": pd.DataFrame(), "15m": pd.DataFrame()}
        frames[sym] = sym_bundle

    dxy_1d = pd.DataFrame()
    try:
        dxy_raw = downloader("DX-Y.NYB", "1d", "6mo")
        dxy_1d = _normalize_yf_df(dxy_raw, drop_last_forming=True)
    except Exception as exc:
        logger.debug("[Commodity] DX-Y.NYB fetch failed: %s", exc)
        errors["DXY"] = str(exc)[:140]

    if yf_downloader is None:
        with _CACHE_LOCK:
            merged = dict(_FRAME_CACHE.get("frames") or {})
            merged.update(frames)
            _FRAME_CACHE["frames"] = merged
            _FRAME_CACHE["dxy_1d"] = dxy_1d if not dxy_1d.empty else _FRAME_CACHE.get("dxy_1d", pd.DataFrame())
            _FRAME_CACHE["errors"] = errors
            _FRAME_CACHE["timestamp"] = now_ts

    return {
        "frames": frames,
        "dxy_1d": dxy_1d,
        "errors": errors,
        "cache_hit": False,
    }
