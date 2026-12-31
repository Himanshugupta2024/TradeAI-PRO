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
_SINGLE_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
# Lock ordering invariant: flight locks -> _CACHE_LOCK (leaf only; never nested across flight locks).
_MODE_FLIGHT_LOCKS: Dict[str, threading.Lock] = {}
_SINGLE_FLIGHT_LOCKS: Dict[Tuple[str, str, str], threading.Lock] = {}


def _get_mode_flight_lock(mode: str) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _MODE_FLIGHT_LOCKS.get(mode)
        if lock is None:
            lock = threading.Lock()
            _MODE_FLIGHT_LOCKS[mode] = lock
        return lock


def _get_single_flight_lock(key: Tuple[str, str, str]) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _SINGLE_FLIGHT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SINGLE_FLIGHT_LOCKS[key] = lock
        return lock


def _resolve_source_mode(source_mode: str) -> str:
    mode = str(source_mode or "auto").strip().lower()
    if mode not in ("auto", "binance", "yfinance"):
        mode = "auto"
    if mode == "auto" and not bool(getattr(settings, "COMMODITY_BINANCE_ENABLED", True)):
        return "yfinance"
    return mode


def _mode_ttl(mode: str) -> float:
    default_ttl = float(getattr(settings, "COMMODITY_CACHE_TTL_SEC", 300.0))
    return min(default_ttl, 60.0) if mode in ("auto", "binance") else default_ttl


def _check_mode_cache(mode: str, target_syms: List[str], ttl: float, now_ts: float) -> Optional[Dict[str, Any]]:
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
    return None


def _check_single_cache(mode: str, sym: str, iv: str, lim: int, ttl: float, now_ts: float) -> Optional[Dict[str, Any]]:
    with _CACHE_LOCK:
        bucket = _MODE_CACHES.get(mode) or {}
        cached_frames = bucket.get("frames") or {}
        cached_sources = bucket.get("sources") or {}
        age_mode = now_ts - float(bucket.get("timestamp") or 0.0)
        if age_mode < ttl and sym in cached_frames:
            mode_df = (cached_frames.get(sym) or {}).get(iv)
            mode_src = str(cached_sources.get(sym) or YFINANCE_SOURCE)
            if (
                isinstance(mode_df, pd.DataFrame)
                and not mode_df.empty
                and (mode_src == YFINANCE_SOURCE or len(mode_df) >= lim or lim <= 200)
            ):
                return {
                    "symbol": sym,
                    "interval": iv,
                    "df": mode_df.tail(lim).copy(),
                    "source": mode_src,
                    "error": (bucket.get("errors") or {}).get(f"{sym}_fallback"),
                    "source_mode": mode,
                    "cache_hit": True,
                }

        entry = _SINGLE_CACHE.get((mode, sym, iv))
        if entry is not None:
            age_single = now_ts - float(entry.get("timestamp") or 0.0)
            src = str(entry.get("source") or "UNAVAILABLE")
            fetch_lim = int(entry.get("fetch_limit") or 0)
            if age_single < ttl and (src in (YFINANCE_SOURCE, "UNAVAILABLE") or fetch_lim >= lim):
                sdf = entry.get("df")
                out_df = sdf.tail(lim).copy() if isinstance(sdf, pd.DataFrame) else pd.DataFrame()
                return {
                    "symbol": sym,
                    "interval": iv,
                    "df": out_df,
                    "source": src,
                    "error": entry.get("error"),
                    "source_mode": mode,
                    "cache_hit": True,
                }
    return None


def reset_commodity_cache() -> None:
    """Clear bounded in-memory commodity OHLCV cache (used in unit tests)."""
    with _CACHE_LOCK:
        _FRAME_CACHE["timestamp"] = 0.0
        _FRAME_CACHE["frames"] = {}
        _FRAME_CACHE["sources"] = {}
        _FRAME_CACHE["dxy_1d"] = pd.DataFrame()
        _FRAME_CACHE["errors"] = {}
        _MODE_CACHES.clear()
        _SINGLE_CACHE.clear()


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
    # Preserve "7d": Yahoo Chart v8 returns HTTP 200 with ts=[] for 15m&range=5d on futures (GC=F, SI=F, etc.).
    # Fallback to "10d" only when 15m&range=7d returns no valid bars (e.g., extended holiday closure).
    range_map = {"30d": "1mo"}
    rng = range_map.get(str(period), str(period))
    candidate_ranges = (rng, "10d") if (str(interval) == "15m" and rng == "7d") else (rng,)
    headers = {"User-Agent": "Mozilla/5.0"}
    last_err: Optional[Exception] = None

    for candidate_rng in candidate_ranges:
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = f"https://{host}/v8/finance/chart/{enc}?range={candidate_rng}&interval={interval}"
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
                    last_err = RuntimeError(f"No valid OHLCV bars ({host}, range={candidate_rng})")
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


def fetch_commodity_single_ohlcv(
    symbol: str,
    interval: str = "1h",
    *,
    limit: int = 200,
    source_mode: str = "auto",
    force_refresh: bool = False,
    yf_downloader: Optional[Callable[[str, str, str], pd.DataFrame]] = None,
    binance_fetcher: Optional[Callable[[str, float], Any]] = None,
) -> Dict[str, Any]:
    """
    Fast path: fetch completed OHLCV bars for ONE commodity symbol and ONE interval.
    - Never fetches extra timeframes or DX-Y.NYB.
    - Reuses fresh entries in `_MODE_CACHES[mode]` or `_SINGLE_CACHE[(mode, symbol, interval)]`.
    - Coalesces concurrent misses via a per-(mode, symbol, interval) single-flight lock.
    - Strict single-source discipline: `auto` tries Binance USD-M first and falls back
      cleanly to Yahoo Chart v8 (4h resampled from Yahoo 1h only — never mixed).
      `binance` never falls back to Yahoo; `yfinance` never calls Binance.
    """
    catalog: Dict[str, Dict[str, Any]] = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    sym = str(symbol or "").strip().upper()
    iv = str(interval or "1h").strip().lower()
    if iv == "1day":
        iv = "1d"
    mode = _resolve_source_mode(source_mode)
    if sym not in catalog or iv not in ("15m", "1h", "4h", "1d"):
        return {
            "symbol": sym,
            "interval": iv,
            "df": pd.DataFrame(),
            "source": "UNAVAILABLE",
            "error": f"Unsupported commodity symbol/interval: {sym} {iv}",
            "source_mode": mode,
            "cache_hit": False,
        }

    lim = max(10, min(500, int(limit or 200)))
    try_binance = (
        (mode in ("auto", "binance"))
        and (yf_downloader is None or binance_fetcher is not None or mode == "binance")
    )
    allow_yf_fallback = mode in ("auto", "yfinance")
    ttl = _mode_ttl(mode)
    use_cache = (yf_downloader is None and binance_fetcher is None)

    def _fetch_once() -> Dict[str, Any]:
        meta = catalog[sym]
        ticker = str(meta["yahoo_ticker"])
        bn_sym = str(meta.get("binance_symbol") or "").strip().upper()
        downloader = yf_downloader or _default_yf_downloader
        df = pd.DataFrame()
        used_src = ""
        err: Optional[str] = None

        if try_binance and bn_sym:
            try:
                bn_df = fetch_binance_commodity_klines(bn_sym, iv, lim, fetcher=binance_fetcher)
                if not bn_df.empty:
                    df = bn_df
                    used_src = BINANCE_SOURCE
                else:
                    err = "BINANCE_EMPTY"
            except Exception as exc:
                logger.warning("[Commodity] Binance single-TF fetch failed for %s %s (%s): %s", sym, iv, bn_sym, exc)
                err = f"BINANCE_ERR: {str(exc)[:100]}"

        if not used_src and allow_yf_fallback:
            try:
                if iv == "1d":
                    yf_df = _normalize_yf_df(downloader(ticker, "1d", "6mo"), drop_last_forming=True)
                elif iv == "4h":
                    h1_df = _normalize_yf_df(downloader(ticker, "1h", "30d"), drop_last_forming=True)
                    yf_df = resample_1h_to_4h(h1_df)
                elif iv == "1h":
                    yf_df = _normalize_yf_df(downloader(ticker, "1h", "30d"), drop_last_forming=True)
                else:
                    yf_df = _normalize_yf_df(downloader(ticker, "15m", "7d"), drop_last_forming=True)

                if not yf_df.empty:
                    df = yf_df
                    used_src = YFINANCE_SOURCE
                    if err and err.startswith("BINANCE_"):
                        err = f"{err} -> {YFINANCE_SOURCE}"
                else:
                    used_src = "UNAVAILABLE"
                    err = "EMPTY_YFINANCE_RESPONSE"
            except Exception as exc:
                logger.warning("[Commodity] yFinance single-TF fetch failed for %s %s (%s): %s", sym, iv, ticker, exc)
                used_src = "UNAVAILABLE"
                err = str(exc)[:140]
        elif not used_src:
            used_src = "UNAVAILABLE"
            err = err or "BINANCE_UNAVAILABLE"

        if use_cache:
            with _CACHE_LOCK:
                _SINGLE_CACHE[(mode, sym, iv)] = {
                    "df": df.copy(),
                    "source": used_src,
                    "error": err,
                    "fetch_limit": lim,
                    "timestamp": time.time(),
                }

        return {
            "symbol": sym,
            "interval": iv,
            "df": df.tail(lim).copy() if not df.empty else df,
            "source": used_src,
            "error": err,
            "source_mode": mode,
            "cache_hit": False,
        }

    if not use_cache:
        return _fetch_once()

    if not force_refresh:
        hit = _check_single_cache(mode, sym, iv, lim, ttl, time.time())
        if hit is not None:
            return hit

    flight_lock = _get_single_flight_lock((mode, sym, iv))
    with flight_lock:
        if not force_refresh:
            hit = _check_single_cache(mode, sym, iv, lim, ttl, time.time())
            if hit is not None:
                return hit
        return _fetch_once()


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
    mode = _resolve_source_mode(source_mode)
    # Keep unit tests passing custom yf_downloader offline unless binance_fetcher is also supplied.
    try_binance = (
        (mode in ("auto", "binance"))
        and (yf_downloader is None or binance_fetcher is not None or mode == "binance")
    )
    allow_yf_fallback = mode in ("auto", "yfinance")
    ttl = _mode_ttl(mode)
    use_cache = (yf_downloader is None and binance_fetcher is None)

    def _fetch_all() -> Dict[str, Any]:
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
                tf_errors: List[str] = []
                d1 = pd.DataFrame()
                h1 = pd.DataFrame()
                m15 = pd.DataFrame()

                # Isolate per-timeframe Yahoo fetches (still strictly Yahoo-only for this symbol)
                # so a transient/empty 15m response never wipes out 1d/4h/1h bars.
                for tf_key, tf_period in (("1d", "6mo"), ("1h", "30d"), ("15m", "7d")):
                    try:
                        raw = downloader(ticker, tf_key, tf_period)
                        norm = _normalize_yf_df(raw, drop_last_forming=True)
                        if tf_key == "1d":
                            d1 = norm
                        elif tf_key == "1h":
                            h1 = norm
                        else:
                            m15 = norm
                    except Exception as exc:
                        logger.warning("[Commodity] yFinance %s fetch failed for %s (%s): %s", tf_key, sym, ticker, exc)
                        tf_errors.append(f"{tf_key}:{str(exc)[:80]}")

                sym_bundle = {
                    "1d": d1,
                    "1h": h1,
                    "4h": resample_1h_to_4h(h1),
                    "15m": m15,
                }
                if d1.empty and h1.empty and m15.empty:
                    errors[sym] = "; ".join(tf_errors)[:140] or "EMPTY_YFINANCE_RESPONSE"
                    used_src = "UNAVAILABLE"
                else:
                    used_src = YFINANCE_SOURCE
                    if sym in errors and errors[sym].startswith("BINANCE_"):
                        # Fallback succeeded cleanly; preserve diagnostic note without failing symbol
                        errors[f"{sym}_fallback"] = f"{errors.pop(sym)} -> {YFINANCE_SOURCE}"
                    if tf_errors:
                        errors[f"{sym}_partial_yf"] = "; ".join(tf_errors)[:140]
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
            done_ts = time.time()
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
                    "timestamp": done_ts,
                }
                if mode == "auto":
                    _FRAME_CACHE["frames"] = merged_f
                    _FRAME_CACHE["sources"] = merged_s
                    _FRAME_CACHE["dxy_1d"] = saved_dxy
                    _FRAME_CACHE["errors"] = errors
                    _FRAME_CACHE["timestamp"] = done_ts

        return {
            "frames": frames,
            "sources": sources,
            "dxy_1d": dxy_1d,
            "errors": errors,
            "source_mode": mode,
            "cache_hit": False,
        }

    if not use_cache:
        return _fetch_all()

    if not force_refresh:
        hit = _check_mode_cache(mode, target_syms, ttl, time.time())
        if hit is not None:
            return hit

    # Per-mode single-flight lock coalesces simultaneous /overview + /mtf-setups misses.
    flight_lock = _get_mode_flight_lock(mode)
    with flight_lock:
        if not force_refresh:
            hit = _check_mode_cache(mode, target_syms, ttl, time.time())
            if hit is not None:
                return hit
        return _fetch_all()
