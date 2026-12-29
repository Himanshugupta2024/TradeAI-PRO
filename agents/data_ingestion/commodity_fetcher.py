"""
Keyless Commodity Futures Proxy Fetcher.

Primary real-time proxy (auto mode): Binance USD-M Futures public TradFi perpetuals
  (XAUUSDT, XAGUSDT, CLUSDT, BZUSDT, COPPERUSDT, NATGASUSDT) — zero account, zero key.
Fallback & long-backtest proxy: COMEX / NYMEX / ICE via Yahoo Chart v8 JSON.

Strict single-source invariant per symbol:
- Never mixes Binance and Yahoo bars inside one symbol's OHLCV frames.
- If any required Binance timeframe fails or is geo-blocked (e.g. HTTP 451), the
  entire symbol falls back cleanly to Yahoo Chart v8 in `auto` mode.
- Clearly tags every INR conversion as `ESTIMATED_PARITY_INR` (excludes import duty,
  GST, and local MCX basis spread). Paper-trading only; zero synthetic OI/prices.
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

BINANCE_SOURCE = "BINANCE_USDM_PROXY"
YFINANCE_SOURCE = "YAHOO_CHART_V8_PROXY"
BINANCE_COMMODITY_WS_BASE = "wss://fstream.binance.com/market/stream"

_IST = ZoneInfo("Asia/Kolkata")
_MCX_START = dtime(9, 0, 0)
_MCX_END = dtime(23, 30, 0)

_CACHE_LOCK = threading.Lock()
_FRAME_CACHE: Dict[str, Any] = {"timestamp": 0.0, "frames": {}, "sources": {}, "dxy_1d": pd.DataFrame(), "errors": {}}
_MODE_CACHES: Dict[str, Dict[str, Any]] = {}


def reset_commodity_cache() -> None:
    """Clear bounded in-memory commodity OHLCV cache (used in unit tests)."""
    with _CACHE_LOCK:
        _FRAME_CACHE["timestamp"] = 0.0
        _FRAME_CACHE["frames"] = {}
        _FRAME_CACHE["sources"] = {}
        _FRAME_CACHE["dxy_1d"] = pd.DataFrame()
        _FRAME_CACHE["errors"] = {}
        _MODE_CACHES.clear()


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


def fetch_binance_commodity_klines(
    binance_symbol: str,
    interval: str,
    limit: int = 200,
    *,
    drop_last_forming: bool = True,
    fetcher: Optional[Callable[[str, float], Any]] = None,
) -> pd.DataFrame:
    """
    Fetch keyless Binance USD-M Futures public klines (`/fapi/v1/klines`).
    Returns empty DataFrame on geo-block (451), rate-limit, or error — never mixes sources.
    """
    from agents.data_ingestion.binance_http import fetch_binance_futures_json

    sym = str(binance_symbol or "").strip().upper()
    iv = str(interval or "1h").strip().lower()
    if iv == "1day":
        iv = "1d"
    if not sym or iv not in ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"):
        return pd.DataFrame()
    lim = max(10, min(500, int(limit or 200)))
    raw = fetch_binance_futures_json(
        f"/fapi/v1/klines?symbol={sym}&interval={iv}&limit={lim}",
        timeout=8.0,
        fetcher=fetcher,
        log=logger,
        context_label="commodity",
    )
    if not isinstance(raw, list) or not raw:
        return pd.DataFrame()
    now_ms = int(time.time() * 1000)
    rows = []
    for k in raw:
        if not isinstance(k, (list, tuple)) or len(k) < 7:
            continue
        try:
            open_ms = int(k[0])
            close_ms = int(k[6])
            if drop_last_forming and close_ms > now_ms:
                continue
            rows.append({
                "timestamp": pd.to_datetime(open_ms, unit="ms", utc=True),
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "volume": float(k[5]),
            })
        except (TypeError, ValueError):
            continue
    if not rows:
        return pd.DataFrame()
    out = (
        pd.DataFrame(rows)
        .dropna(subset=["timestamp", "open", "high", "low", "close"])
        .drop_duplicates(subset=["timestamp"])
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)
    return out


def fetch_commodity_frames(
    symbols: Optional[List[str]] = None,
    *,
    force_refresh: bool = False,
    source_mode: str = "auto",
    yf_downloader: Optional[Callable[[str, str, str], pd.DataFrame]] = None,
    binance_fetcher: Optional[Callable[[str, float], Any]] = None,
) -> Dict[str, Any]:
    """
    Fetch (or return cached) 1d, 4h, 1h, and 15m completed OHLCV frames for
    configured commodities plus DX-Y.NYB daily closes.

    Strict single-source-per-symbol contract:
    - `auto`: tries Binance USD-M Futures first; if ANY required timeframe fails/empty
      (or HTTP 451), discards partial Binance bars and reloads ALL 4 timeframes from Yahoo.
    - `binance`: Binance USD-M only (never falls back to Yahoo).
    - `yfinance`: Yahoo Chart v8 only (used on 60s WS timeout fallback and long backtests).
    """
    catalog: Dict[str, Dict[str, Any]] = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    target_syms = [s for s in (symbols or list(catalog.keys())) if s in catalog]
    mode = str(source_mode or "auto").strip().lower()
    if mode not in ("auto", "binance", "yfinance"):
        mode = "auto"

    bn_enabled = bool(getattr(settings, "COMMODITY_BINANCE_ENABLED", True))
    if mode == "auto" and not bn_enabled:
        mode = "yfinance"
    # Keep unit tests passing custom yf_downloader offline unless binance_fetcher is also supplied.
    try_binance = (
        (mode in ("auto", "binance"))
        and (yf_downloader is None or binance_fetcher is not None or mode == "binance")
    )
    allow_yf_fallback = mode in ("auto", "yfinance")

    default_ttl = float(getattr(settings, "COMMODITY_CACHE_TTL_SEC", 300.0))
    ttl = min(default_ttl, 60.0) if mode in ("auto", "binance") else default_ttl
    now_ts = time.time()
    use_cache = (yf_downloader is None and binance_fetcher is None)

    if use_cache and not force_refresh:
        with _CACHE_LOCK:
            bucket = _MODE_CACHES.get(mode) or {}
            cached_frames = bucket.get("frames") or {}
            cached_sources = bucket.get("sources") or {}
            age = now_ts - float(bucket.get("timestamp") or 0.0)
            if cached_frames and age < ttl and all(s in cached_frames for s in target_syms):
                return {
                    "frames": {s: cached_frames[s] for s in target_syms if s in cached_frames},
                    "sources": {s: cached_sources.get(s, YFINANCE_SOURCE) for s in target_syms},
                    "dxy_1d": bucket.get("dxy_1d", pd.DataFrame()),
                    "errors": dict(bucket.get("errors") or {}),
                    "source_mode": mode,
                    "cache_hit": True,
                }

    downloader = yf_downloader or _default_yf_downloader
    frames: Dict[str, Dict[str, pd.DataFrame]] = {}
    sources: Dict[str, str] = {}
    errors: Dict[str, str] = {}

    for sym in target_syms:
        meta = catalog[sym]
        ticker = str(meta["yahoo_ticker"])
        bn_sym = str(meta.get("binance_symbol") or "").strip().upper()
        sym_bundle: Dict[str, pd.DataFrame] = {}
        used_src = ""

        if try_binance and bn_sym:
            try:
                bn_d1 = fetch_binance_commodity_klines(bn_sym, "1d", 260, fetcher=binance_fetcher)
                bn_h4 = fetch_binance_commodity_klines(bn_sym, "4h", 200, fetcher=binance_fetcher)
                bn_h1 = fetch_binance_commodity_klines(bn_sym, "1h", 200, fetcher=binance_fetcher)
                bn_m15 = fetch_binance_commodity_klines(bn_sym, "15m", 200, fetcher=binance_fetcher)
                if not bn_d1.empty and not bn_h4.empty and not bn_h1.empty and not bn_m15.empty:
                    sym_bundle = {"1d": bn_d1, "4h": bn_h4, "1h": bn_h1, "15m": bn_m15}
                    used_src = BINANCE_SOURCE
                else:
                    missing = [k for k, v in (("1d", bn_d1), ("4h", bn_h4), ("1h", bn_h1), ("15m", bn_m15)) if v.empty]
                    errors[sym] = f"BINANCE_INCOMPLETE({','.join(missing)})"
            except Exception as exc:
                logger.warning("[Commodity] Binance USD-M fetch failed for %s (%s): %s", sym, bn_sym, exc)
                errors[sym] = f"BINANCE_ERR: {str(exc)[:100]}"

        if not used_src and allow_yf_fallback:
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
                used_src = YFINANCE_SOURCE
                if d1.empty and h1.empty and m15.empty:
                    errors[sym] = "EMPTY_YFINANCE_RESPONSE"
                    used_src = "UNAVAILABLE"
                elif sym in errors and errors[sym].startswith("BINANCE_"):
                    # Fallback succeeded cleanly; preserve diagnostic note without failing symbol
                    errors[f"{sym}_fallback"] = f"{errors.pop(sym)} -> {YFINANCE_SOURCE}"
            except Exception as exc:
                logger.warning("[Commodity] yFinance fetch failed for %s (%s): %s", sym, ticker, exc)
                errors[sym] = str(exc)[:140]
                sym_bundle = {"1d": pd.DataFrame(), "1h": pd.DataFrame(), "4h": pd.DataFrame(), "15m": pd.DataFrame()}
                used_src = "UNAVAILABLE"
        elif not used_src:
            sym_bundle = {"1d": pd.DataFrame(), "1h": pd.DataFrame(), "4h": pd.DataFrame(), "15m": pd.DataFrame()}
            used_src = "UNAVAILABLE"
            errors.setdefault(sym, "BINANCE_UNAVAILABLE")

        frames[sym] = sym_bundle
        sources[sym] = used_src

    dxy_1d = pd.DataFrame()
    if mode != "binance":
        try:
            dxy_raw = downloader("DX-Y.NYB", "1d", "6mo")
            dxy_1d = _normalize_yf_df(dxy_raw, drop_last_forming=True)
        except Exception as exc:
            logger.debug("[Commodity] DX-Y.NYB fetch failed: %s", exc)
            errors["DXY"] = str(exc)[:140]

    if use_cache:
        with _CACHE_LOCK:
            prev = _MODE_CACHES.get(mode) or {"frames": {}, "sources": {}, "dxy_1d": pd.DataFrame(), "errors": {}}
            merged_f = dict(prev.get("frames") or {})
            merged_f.update(frames)
            merged_s = dict(prev.get("sources") or {})
            merged_s.update(sources)
            saved_dxy = dxy_1d if not dxy_1d.empty else prev.get("dxy_1d", pd.DataFrame())
            _MODE_CACHES[mode] = {
                "frames": merged_f,
                "sources": merged_s,
                "dxy_1d": saved_dxy,
                "errors": errors,
                "timestamp": now_ts,
            }
            if mode == "auto":
                _FRAME_CACHE["frames"] = merged_f
                _FRAME_CACHE["sources"] = merged_s
                _FRAME_CACHE["dxy_1d"] = saved_dxy
                _FRAME_CACHE["errors"] = errors
                _FRAME_CACHE["timestamp"] = now_ts

    return {
        "frames": frames,
        "sources": sources,
        "dxy_1d": dxy_1d,
        "errors": errors,
        "source_mode": mode,
        "cache_hit": False,
    }
