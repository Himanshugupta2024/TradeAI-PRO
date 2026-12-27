"""
NSE Real-Time Data Fetcher using yFinance.

Canonical symbol map and fetch helpers for the API/dashboard layer. For the
ingestion-pipeline variant, see ``agents.data_ingestion.nse_fetcher`` and
``docs/nse_fetcher_modules.md``.

Fetches real OHLCV data for Indian markets:
- NIFTY 50, BANKNIFTY (indices)
- Top NSE stocks (RELIANCE, TCS, etc.)
- 1-minute intervals for intraday
- 15-minute delay (yFinance limitation — free tier)
"""

import logging
import os
import random
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import yfinance as yf

from db.ohlcv_cache import (
    ensure_ohlcv_cache_table,
    get_latest_timestamp,
    purge_ohlcv_cache,
    read_cached_ohlcv,
    upsert_ohlcv,
)

logger = logging.getLogger(__name__)


def _configure_yfinance_runtime() -> None:
    """Route yfinance cache to a writable path and avoid noisy cache-init races."""
    cache_root = Path(os.getenv("YFINANCE_CACHE_DIR", "/tmp/py-yfinance-cache"))
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        tz_cache = cache_root / "tz"
        tz_cache.mkdir(parents=True, exist_ok=True)
        if hasattr(yf, "set_tz_cache_location"):
            yf.set_tz_cache_location(str(tz_cache))
    except Exception as exc:
        logger.debug("yFinance cache setup skipped: %s", exc)


_configure_yfinance_runtime()

# ── Symbol Map: Display Name → yFinance ticker ───────────
# NOTE: No duplicate tickers — each display name must map to a UNIQUE ticker
# (duplicates cause the same DataFrame to be shared between symbols, making
# them show identical prices/RSI/indicators on the dashboard).
# TATAMOTORS now resolves to TMCV.NS after the demerger. Keep post-demerger
# candles isolated from legacy unadjusted candles stored under the old display name.
_LEGACY_TATAMOTORS_CACHE_PURGED = False
_LEGACY_TATAMOTORS_CACHE_PURGE_LOCK = threading.Lock()


def _persistent_ohlcv_cache_symbol(display_name: str, ticker: str) -> str:
    """Return a ticker-scoped persistent OHLCV key for corporate-action changes."""
    global _LEGACY_TATAMOTORS_CACHE_PURGED

    if display_name != "TATAMOTORS" or ticker != "TMCV.NS":
        return display_name

    if not _LEGACY_TATAMOTORS_CACHE_PURGED:
        with _LEGACY_TATAMOTORS_CACHE_PURGE_LOCK:
            if not _LEGACY_TATAMOTORS_CACHE_PURGED:
                try:
                    removed = purge_ohlcv_cache("TATAMOTORS")
                    logger.info(
                        "Purged %d legacy pre-demerger TATAMOTORS OHLCV rows",
                        removed,
                    )
                except Exception:
                    logger.exception(
                        "Could not purge legacy TATAMOTORS OHLCV rows; "
                        "continuing with isolated TMCV cache key"
                    )
                finally:
                    _LEGACY_TATAMOTORS_CACHE_PURGED = True

    return "TATAMOTORS@TMCV.NS"


NSE_SYMBOLS = {
    # Indices  — NIFTY BANK removed (same ticker as BANKNIFTY = ^NSEBANK)
    "NIFTY 50":    "^NSEI",
    "BANKNIFTY":   "^NSEBANK",
    "SENSEX":      "^BSESN",
    "NIFTY IT":    "^CNXIT",

    # Large Cap Stocks (NSE)
    "RELIANCE":    "RELIANCE.NS",
    "TCS":         "TCS.NS",
    "HDFCBANK":    "HDFCBANK.NS",
    "INFY":        "INFY.NS",
    "ICICIBANK":   "ICICIBANK.NS",
    "SBIN":        "SBIN.NS",
    "BHARTIARTL":  "BHARTIARTL.NS",
    "KOTAKBANK":   "KOTAKBANK.NS",
    "LT":          "LT.NS",
    "ITC":         "ITC.NS",
    "AXISBANK":    "AXISBANK.NS",
    "HINDUNILVR":  "HINDUNILVR.NS",
    "BAJFINANCE":  "BAJFINANCE.NS",
    "MARUTI":      "MARUTI.NS",
    "TITAN":       "TITAN.NS",
    "WIPRO":       "WIPRO.NS",
    "TATAMOTORS":  "TMCV.NS",         # Tata Motors (demerger: TMCV.NS)
    "SWIGGY":      "SWIGGY.NS",        # Swiggy — food delivery
    "SUNPHARMA":   "SUNPHARMA.NS",
    "ULTRACEMCO":  "ULTRACEMCO.NS",
    "ADANIENT":    "ADANIENT.NS",

    # Mid Cap / Popular Stocks
    "ADANIPORTS":  "ADANIPORTS.NS",
    "ADANIPOWER":  "ADANIPOWER.NS",
    "ADANIGREEN":  "ADANIGREEN.NS",
    "TATASTEEL":   "TATASTEEL.NS",
    "JSWSTEEL":    "JSWSTEEL.NS",
    "HINDALCO":    "HINDALCO.NS",
    "COALINDIA":   "COALINDIA.NS",
    "NTPC":        "NTPC.NS",
    "POWERGRID":   "POWERGRID.NS",
    "ONGC":        "ONGC.NS",
    "BPCL":        "BPCL.NS",
    "IOC":         "IOC.NS",
    "GAIL":        "GAIL.NS",
    "TECHM":       "TECHM.NS",
    "HCLTECH":     "HCLTECH.NS",
    "DRREDDY":     "DRREDDY.NS",
    "CIPLA":       "CIPLA.NS",
    "DIVISLAB":    "DIVISLAB.NS",
    "APOLLOHOSP":  "APOLLOHOSP.NS",
    "ASIANPAINT":  "ASIANPAINT.NS",
    "NESTLEIND":   "NESTLEIND.NS",
    "BRITANNIA":   "BRITANNIA.NS",
    "DABUR":       "DABUR.NS",
    "GODREJCP":    "GODREJCP.NS",
    "PIDILITIND":  "PIDILITIND.NS",
    "BERGEPAINT":  "BERGEPAINT.NS",
    "HAVELLS":     "HAVELLS.NS",
    "VOLTAS":      "VOLTAS.NS",
    "SIEMENS":     "SIEMENS.NS",
    "ABB":         "ABB.NS",
    "BHEL":        "BHEL.NS",
    "M&M":         "M&M.NS",
    "EICHERMOT":   "EICHERMOT.NS",
    "HEROMOTOCO":  "HEROMOTOCO.NS",
    "BAJAJ-AUTO":  "BAJAJ-AUTO.NS",
    "TVSMOTOR":    "TVSMOTOR.NS",
    "INDUSINDBK":  "INDUSINDBK.NS",
    "BANDHANBNK":  "BANDHANBNK.NS",
    "PNB":         "PNB.NS",
    "BANKBARODA":  "BANKBARODA.NS",
    "IDFCFIRSTB":  "IDFCFIRSTB.NS",
    "SBILIFE":     "SBILIFE.NS",
    "HDFCLIFE":    "HDFCLIFE.NS",
    "ICICIGI":     "ICICIGI.NS",
    "BAJAJFINSV":  "BAJAJFINSV.NS",
    "CHOLAFIN":    "CHOLAFIN.NS",
    "SHRIRAMFIN":  "SHRIRAMFIN.NS",
    "MUTHOOTFIN":  "MUTHOOTFIN.NS",
    "HAL":         "HAL.NS",
    "BEL":         "BEL.NS",
    "IRCTC":       "IRCTC.NS",
    "SWIGGY":      "SWIGGY.NS",
    "NYKAA":       "NYKAA.NS",
    "OLAELEC":     "OLAELEC.NS",
    "POLICYBZR":   "POLICYBZR.NS",
    "DELHIVERY":   "DELHIVERY.NS",
    "TATAPOWER":   "TATAPOWER.NS",
    "TATAELXSI":   "TATAELXSI.NS",
    "PERSISTENT":  "PERSISTENT.NS",
    "LTIM":        "LTIM.NS",
    "MPHASIS":     "MPHASIS.NS",
    "COFORGE":     "COFORGE.NS",
    "VEDL":        "VEDL.NS",
    "JINDALSTEL":  "JINDALSTEL.NS",
    "SAIL":        "SAIL.NS",
    "NMDC":        "NMDC.NS",
    "DLF":         "DLF.NS",
    "GODREJPROP":  "GODREJPROP.NS",
    "OBEROIRLTY":  "OBEROIRLTY.NS",
    "PRESTIGE":    "PRESTIGE.NS",
    "INDIGO":      "INDIGO.NS",
    "TRENT":       "TRENT.NS",
    "DMART":       "DMART.NS",
    "PAGEIND":     "PAGEIND.NS",
    "DIXON":       "DIXON.NS",
    "POLYCAB":     "POLYCAB.NS",
    "KALYANKJIL":  "KALYANKJIL.NS",

    # ── Swing Trading Watchlist (Small/Mid-Cap High-Volatility) ──────────────
    # These are specifically added for the SwingSpectrum scanner.
    "CUPID":       "CUPID.NS",         # Small-cap medical devices — high %move
    "PRECWIRE":    "PRECWIRE.NS",
    "PREMIERENE":  "PREMIERENE.NS",    # Premier Energies — solar / renewables
    "TATASTEEL":   "TATASTEEL.NS",     # Large-cap metals — strong swing mover
    "WELSPUNIND":  "WELSPUNLIV.NS",    # Welspun Living (formerly Welspun India)
    "WELSPUNLIV":  "WELSPUNLIV.NS",    # Welspun Living mid-cap
    "RAILVIKAS":   "RVNL.NS",          # Rail Vikas Nigam — PSU infra
    "IRFC":        "IRFC.NS",          # Indian Railway Finance
    # SWIGGY already mapped above (line 82) — no duplicate entry here
    "MAZDOCK":     "MAZDOCK.NS",       # Mazagon Dock — defence
    "COCHINSHIP":  "COCHINSHIP.NS",    # Cochin Shipyard — defence/PSU
    "NATIONALUM":  "NATIONALUM.NS",    # National Aluminium
    "JINDALSAW":   "JINDALSAW.NS",     # Jindal SAW — pipes
    "MOLDTKPAC":   "MOLDTKPAC.NS",     # Mold-Tek Packaging
    "TIINDIA":     "TIINDIA.NS",       # Tube Investments
    "GRINDWELL":   "GRINDWELL.NS",     # Grindwell Norton — abrasives
    "ELECON":      "ELECON.NS",        # Elecon Engineering
    "DYNAMATECH":  "DYNAMATECH.NS",    # Dynamatic Tech — aerospace
    "GMDCLTD":     "GMDCLTD.NS",       # GMDC — mining
    "RITES":       "RITES.NS",         # RITES — PSU infra consulting
    "HGINFRA":     "HGINFRA.NS",       # H.G. Infra Engineering
    "CAPLIPOINT":  "CAPLIPOINT.NS",    # Caplin Point — pharma mid
}

# Reverse map: yf ticker → display name
_YF_TO_DISPLAY = {v: k for k, v in NSE_SYMBOLS.items()}
_YF_TO_DISPLAY["TMCV.NS"] = "TATAMOTORS"
_YF_TO_DISPLAY["TMPV.NS"] = "TATAMOTORS"
_YF_TO_DISPLAY["TATAMOTORS.NS"] = "TATAMOTORS"

# ── Cache to avoid hammering yfinance ────────────────────
_cache: dict[str, dict] = {}
CACHE_TTL_SECONDS = 60  # Refresh every 60 seconds

_INTERVAL_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "1d": 86400,
}


def _looks_like_yahoo_auth_error(exc: BaseException) -> bool:
    """True when Yahoo rejected the cached cookie/crumb rather than the request."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in text
        for marker in ("invalid crumb", "401", "unauthorized", "forbidden", "too many requests")
    )


def _should_fallback_to_yahoo_chart_v8(exc: BaseException) -> bool:
    """True for local SQLite/permission/transport failures that keyless Chart v8 can bypass."""
    import sqlite3

    if isinstance(exc, (sqlite3.Error, PermissionError, OSError, ConnectionError, TimeoutError)):
        return True
    if type(exc).__module__.startswith(("requests", "httpx", "urllib3", "curl_cffi")):
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in text
        for marker in (
            "tz cache", "tz-cache", "sqlite", "readonly", "database is locked",
            "unable to open database", "permission denied", "connection",
            "timed out", "timeout", "ssl", "max retries", "remote end closed",
        )
    )


def _reset_yahoo_session() -> bool:
    """Drop yfinance's cached cookie/crumb so the next call re-authenticates.

    Yahoo rotates the crumb periodically while keeping the process alive. The
    library caches it in a process-wide singleton, so once it goes stale every
    request 401s ("Invalid Crumb") until the singleton is rebuilt. That is not
    something an exception handler upstream can fix by retrying the same session.
    """
    try:
        from yfinance.data import YfData

        YfData._instances = {}
        return True
    except Exception as exc:  # pragma: no cover - depends on yfinance internals
        logger.debug("Could not reset the yfinance session: %s", exc)
        return False


def _fetch_yahoo_chart_v8_df(
    ticker: str,
    *,
    period: Optional[str],
    interval: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    timeout_sec: int = 10,
) -> pd.DataFrame:
    """Direct keyless Yahoo Chart v8 JSON fallback (bypasses yfinance SQLite tz-cache issues)."""
    import httpx
    from urllib.parse import quote

    enc = quote(str(ticker), safe="")
    params: dict[str, Any] = {"interval": interval, "includePrePost": "false"}
    if start is not None:
        end_dt = end or datetime.now(timezone.utc)
        p1 = int((start if start.tzinfo else start.replace(tzinfo=timezone.utc)).timestamp())
        p2 = int((end_dt if end_dt.tzinfo else end_dt.replace(tzinfo=timezone.utc)).timestamp())
        params["period1"] = str(p1)
        params["period2"] = str(max(p1 + 3600, p2))
    else:
        params["range"] = period or "5d"

    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.0"}
    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            r = httpx.get(f"{host}/v8/finance/chart/{enc}", params=params, headers=headers, timeout=min(10.0, float(timeout_sec)))
            if r.status_code != 200:
                continue
            results = (r.json().get("chart") or {}).get("result") or []
            if not results:
                continue
            item = results[0]
            ts_list = item.get("timestamp") or []
            quote_d = ((item.get("indicators") or {}).get("quote") or [{}])[0]
            rows = []
            for i, ts in enumerate(ts_list):
                try:
                    o = quote_d["open"][i]
                    h = quote_d["high"][i]
                    l = quote_d["low"][i]
                    c = quote_d["close"][i]
                    v = quote_d.get("volume", [0] * len(ts_list))[i]
                except (IndexError, KeyError):
                    continue
                if None in (o, h, l, c):
                    continue
                rows.append((pd.Timestamp(ts, unit="s", tz="UTC"), float(o), float(h), float(l), float(c), float(v or 0.0)))
            if rows:
                df = pd.DataFrame(rows, columns=["timestamp", "Open", "High", "Low", "Close", "Volume"])
                return df.set_index("timestamp")
        except Exception:
            continue
    return pd.DataFrame()


def _fetch_history_with_timeout(
    ticker: str,
    *,
    period: Optional[str],
    interval: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    timeout_sec: int = 20,
) -> pd.DataFrame:
    """Windows-safe timeout wrapper around yfinance history fetch."""

    def _fetch() -> pd.DataFrame:
        tk = yf.Ticker(ticker)
        kwargs = {
            "interval": interval,
            "auto_adjust": True,
            "prepost": False,
        }
        if start is not None:
            # Pass native datetime/date boundaries (instead of formatted strings)
            # to avoid provider-side parsing errors on mixed timestamp formats.
            end_dt = end or datetime.now()

            # Daily bars are more stable with date-only boundaries.
            if interval in ("1d", "1wk", "1mo", "3mo"):
                kwargs["start"] = start.date()
                kwargs["end"] = end_dt.date()
            else:
                kwargs["start"] = start
                kwargs["end"] = end_dt
        else:
            kwargs["period"] = period or "5d"
        return tk.history(**kwargs)

    def _record_yahoo(ok: bool, latency_ms: float = 0.0) -> None:
        try:
            from data.providers.base import get_shared_provider_health
            h = get_shared_provider_health("yahoo")
            if ok:
                h.record_success(latency_ms)
            else:
                h.record_failure()
        except Exception:
            pass

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_fetch)
        try:
            res = fut.result(timeout=timeout_sec)
            if res is None or res.empty:
                v8_df = _fetch_yahoo_chart_v8_df(ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec)
                if not v8_df.empty:
                    _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                    return v8_df
            _record_yahoo(res is not None and not res.empty, (time.perf_counter() - t0) * 1000.0)
            return res
        except FutureTimeoutError:
            v8_df = _fetch_yahoo_chart_v8_df(ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec)
            if not v8_df.empty:
                _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                return v8_df
            _record_yahoo(False)
            logger.warning("Timed out fetching %s interval=%s", ticker, interval)
            return pd.DataFrame()
        except Exception as exc:
            # One clean re-auth retry first: without it a stale crumb silently starves
            # the whole feed while the stale cache keeps serving old bars.
            if _looks_like_yahoo_auth_error(exc):
                if _reset_yahoo_session():
                    logger.warning(
                        "Yahoo auth error for %s (%s) — rebuilt session, retrying once", ticker, exc
                    )
                    retry = pool.submit(_fetch)
                    try:
                        return retry.result(timeout=timeout_sec)
                    except FutureTimeoutError:
                        v8_df = _fetch_yahoo_chart_v8_df(
                            ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec
                        )
                        if not v8_df.empty:
                            _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                            return v8_df
                        logger.warning("Timed out re-fetching %s interval=%s", ticker, interval)
                        return pd.DataFrame()
                    except Exception as retry_exc:
                        logger.error("Re-fetch failed for %s after session reset: %s", ticker, retry_exc)
                        if _looks_like_yahoo_auth_error(retry_exc) or _should_fallback_to_yahoo_chart_v8(retry_exc):
                            v8_df = _fetch_yahoo_chart_v8_df(
                                ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec
                            )
                            if not v8_df.empty:
                                logger.info("Served %s (%s) via direct Yahoo Chart v8 fallback after re-fetch error: %s", ticker, interval, retry_exc)
                                _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                                return v8_df
                        raise
                v8_df = _fetch_yahoo_chart_v8_df(
                    ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec
                )
                if not v8_df.empty:
                    logger.info("Served %s (%s) via direct Yahoo Chart v8 fallback after Yahoo auth error: %s", ticker, interval, exc)
                    _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                    return v8_df
                raise

            # Direct Yahoo Chart v8 bypasses yfinance's local SQLite tz-cache/transport errors on Windows/readonly hosts.
            if _should_fallback_to_yahoo_chart_v8(exc):
                v8_df = _fetch_yahoo_chart_v8_df(
                    ticker, period=period, interval=interval, start=start, end=end, timeout_sec=timeout_sec
                )
                if not v8_df.empty:
                    logger.info("Served %s (%s) via direct Yahoo Chart v8 fallback after yfinance error: %s", ticker, interval, exc)
                    _record_yahoo(True, (time.perf_counter() - t0) * 1000.0)
                    return v8_df
            raise


def _is_cache_valid(key: str) -> bool:
    if key not in _cache:
        return False
    age = time.time() - _cache[key]["fetched_at"]
    return age < CACHE_TTL_SECONDS


def _normalise_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    Standardise a raw yfinance DataFrame:
      - Rename Open/High/Low/Close/Volume → lowercase
      - Reset index to timestamp column
      - Strip timezone info
      - Drop NaN closes
    Works for both yf.Ticker().history() output (no MultiIndex) and
    yf.download() output (may have MultiIndex when group_by='ticker').
    """
    if df.empty:
        return df

    # If columns are a MultiIndex (from yf.download with multiple tickers)
    # pick the correct ticker level.  For single-ticker Ticker.history() there
    # is no MultiIndex so this block is a no-op.
    if isinstance(df.columns, pd.MultiIndex):
        # Second level contains the ticker symbol; first level has OHLCV names
        df.columns = df.columns.get_level_values(0)

    df = df.rename(columns={
        "Open": "open", "High": "high", "Low": "low",
        "Close": "close", "Volume": "volume",
        "Dividends": "dividends", "Stock Splits": "splits",
    })

    # Keep only OHLCV
    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    df = df[keep].copy()

    # Move DatetimeIndex → column
    if df.index.name in ("Date", "Datetime", "Timestamp") or isinstance(df.index, pd.DatetimeIndex):
        df = df.reset_index()
        ts_col = next((c for c in df.columns if c.lower() in ("date", "datetime", "timestamp")), None)
        if ts_col:
            df = df.rename(columns={ts_col: "timestamp"})
    elif "timestamp" not in df.columns:
        df = df.reset_index()

    # Mixed date/datetime values can appear across providers and pandas versions.
    # Coerce invalid rows instead of raising so upstream fetch does not fail hard.
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce", format="mixed")

    # Drop rows with unparseable timestamps before timezone normalization.
    df = df.dropna(subset=["timestamp"]).reset_index(drop=True)

    # Strip timezone (Convert to IST first so naive times align with market hours)
    if df["timestamp"].dt.tz is not None:
        from zoneinfo import ZoneInfo
        df["timestamp"] = df["timestamp"].dt.tz_convert(ZoneInfo("Asia/Kolkata")).dt.tz_localize(None)

    # Standardize to uniform datetime64[ns] resolution
    df["timestamp"] = pd.to_datetime(df["timestamp"]).astype("datetime64[ns]")

    df = df.dropna(subset=["close"]).reset_index(drop=True)
    return df


def _resolve_live_tick_symbol(display_name: str) -> str:
    """Resolve display name or ticker to the exchange symbol matching its OHLCV ticker."""
    raw = (display_name or "").strip()
    upper = raw.upper()
    mapped = NSE_SYMBOLS.get(raw) or NSE_SYMBOLS.get(upper)
    if not mapped and upper == "TATAMOTORS.NS":
        mapped = NSE_SYMBOLS.get(_YF_TO_DISPLAY.get(upper, ""))
    if mapped and not mapped.startswith("^"):
        return mapped.replace(".NS", "").replace(".BO", "").strip()
    return upper.replace(".NS", "").replace(".BO", "").strip()


def _get_live_market_tick(
    display_name: str,
    prev_close: Optional[float] = None,
) -> Optional[float]:
    """
    Fetch exact real-time tick (LTP) using:
      1. Box C (Shoonya WebSocket) — strictly non-simulated
      2. TradingView India Scanner (Option C)
    Enforces single-session 20% sanity gate against reference close.
    Returns None on failure or sanity rejection.
    """
    from api.feed_client import (
        fetch_feed_snapshot_sync,
        is_simulated_snapshot,
        validate_live_tick,
    )

    clean = _resolve_live_tick_symbol(display_name)
    feed_url = os.environ.get("FEED_SERVICE_URL", "").strip()
    if feed_url:
        try:
            snap = fetch_feed_snapshot_sync([clean], timeout=1.5)
            if snap and isinstance(snap, dict) and not is_simulated_snapshot(snap):
                q = snap.get("quotes", {}).get(clean)
                if q and q.get("lp"):
                    lp = float(q["lp"])
                    ref = prev_close if (prev_close and prev_close > 0) else (float(q["prev_close"]) if q.get("prev_close") else None)
                    if validate_live_tick(clean, lp, ref):
                        return lp
        except Exception:
            pass

    try:
        from data.providers.tradingview import TradingViewProvider
        tv = TradingViewProvider(timeout=2.5)
        tv_q = tv.get_quote_sync(clean)
        if tv_q and tv_q.is_valid() and tv_q.price > 0:
            ref = prev_close if (prev_close and prev_close > 0) else getattr(tv_q, "prev_close", None)
            if validate_live_tick(clean, tv_q.price, ref):
                return tv_q.price
    except Exception:
        pass

    return None


def _calibrate_latest_bar_with_tick(
    df: pd.DataFrame,
    display_name: str,
) -> pd.DataFrame:
    """Safely calibrate the latest bar using a sanity-checked real-time tick."""
    if df is None or df.empty or "close" not in df.columns:
        return df
    ref_close = float(df["close"].iloc[-1])
    if not (ref_close > 0):
        return df
    live_tick = _get_live_market_tick(display_name, prev_close=ref_close)
    if live_tick is not None and live_tick > 0:
        df.iloc[-1, df.columns.get_loc("close")] = live_tick
        if "high" in df.columns:
            df.iloc[-1, df.columns.get_loc("high")] = max(float(df["high"].iloc[-1]), live_tick)
        if "low" in df.columns:
            df.iloc[-1, df.columns.get_loc("low")] = min(float(df["low"].iloc[-1]), live_tick)
    return df


def fetch_ohlcv(display_name: str, period: str = "5d", interval: str = "5m") -> Optional[pd.DataFrame]:
    """
    Fetch OHLCV data for an NSE symbol using Box C Shoonya 5m rolling bars (Priority 1)
    or yf.Ticker().history() calibrated with real-time exchange ticks (TradingView / Box C).

    We use Ticker.history() (not yf.download) to guarantee that:
      - Columns are NEVER a MultiIndex (avoids the silent data-sharing bug
        where multiple symbols receive each other's OHLCV).
      - Each symbol fetches its own private DataFrame.

    Args:
        display_name: e.g. "NIFTY 50", "RELIANCE"
        period:   yf period string — "1d", "5d", "1mo", "60d"
        interval: yf interval — "1m", "5m", "15m", "1h", "1d"

    Returns:
        DataFrame with columns: timestamp, open, high, low, close, volume
        None on failure.
    """
    ensure_ohlcv_cache_table()

    canonical_name = display_name if display_name in NSE_SYMBOLS else (display_name or "").strip().upper()
    ticker = NSE_SYMBOLS.get(canonical_name)
    if not ticker:
        logger.warning(f"Unknown symbol: {display_name}")
        return None
    display_name = canonical_name

    # Each symbol gets its own cache key (ticker + period + interval)
    cache_key = f"{ticker}_{period}_{interval}"

    # ── Option A (Priority 1): Check Box C Shoonya 5m rolling bars ──
    feed_url = os.environ.get("FEED_SERVICE_URL", "").strip()
    if feed_url and interval == "5m":
        try:
            from api.feed_client import (
                convert_feed_bars_to_df,
                fetch_feed_snapshot_sync,
                is_simulated_snapshot,
                validate_live_tick,
            )
            clean_name = _resolve_live_tick_symbol(display_name)
            snap = fetch_feed_snapshot_sync([clean_name], timeout=2.0)
            if snap and isinstance(snap, dict) and not is_simulated_snapshot(snap):
                bars_dict = snap.get("bars", {})
                bar_list = bars_dict.get(clean_name) or bars_dict.get(display_name)
                if bar_list and len(bar_list) >= 12:
                    feed_df = convert_feed_bars_to_df(bar_list)
                    if feed_df is not None and not feed_df.empty:
                        feed_df = _normalise_df(feed_df)
                        q = (snap.get("quotes") or {}).get(clean_name) or {}
                        q_prev = float(q["prev_close"]) if q.get("prev_close") else None
                        last_c = float(feed_df["close"].iloc[-1])
                        if not validate_live_tick(clean_name, last_c, q_prev):
                            raise ValueError(f"Sanity gate rejected Box C bars for {clean_name}")
                        if q.get("lp") and validate_live_tick(clean_name, float(q["lp"]), q_prev or last_c):
                            feed_df.iloc[-1, feed_df.columns.get_loc("close")] = float(q["lp"])
                        _cache[cache_key] = {"df": feed_df, "fetched_at": time.time()}
                        logger.debug("Served %d rolling 5m bars for %s from Box C Shoonya feed", len(feed_df), display_name)
                        return feed_df.copy()
        except Exception as exc:
            logger.debug("Box C feed 5m fetch deferred for %s: %s", display_name, exc)
    if _is_cache_valid(cache_key):
        logger.debug(f"Cache hit: {display_name}")
        return _cache[cache_key]["df"].copy()  # return copy so callers can't mutate cache

    # Persistent cache reads must use ticker identity across corporate actions.
    persistent_cache_symbol = _persistent_ohlcv_cache_symbol(display_name, ticker)
    cached_df = read_cached_ohlcv(persistent_cache_symbol, interval, period=period)
    latest_cached_ts = get_latest_timestamp(persistent_cache_symbol, interval)
    now = datetime.now()

    interval_sec = _INTERVAL_SECONDS.get(interval, 300)
    if latest_cached_ts and not cached_df.empty:
        # For daily/weekly bars: check if the cached bar is from TODAY (IST calendar date).
        # The old `age <= interval_sec * 2` was too loose — after a weekend it would
        # serve Sunday's bar on Monday/Tuesday without fetching today's close.
        if interval in ("1d", "1wk", "1mo", "3mo"):
            from zoneinfo import ZoneInfo
            _IST = ZoneInfo("Asia/Kolkata")
            today_ist = datetime.now(_IST).date()
            cached_date = latest_cached_ts.date() if hasattr(latest_cached_ts, "date") else None
            # NSE closes at 15:30 IST. Only serve cache if:
            #   a) cached bar is from today (intraday update already done), OR
            #   b) current IST time is before market open (09:15) AND cached bar is from yesterday
            now_ist = datetime.now(_IST)
            pre_market = now_ist.hour < 9 or (now_ist.hour == 9 and now_ist.minute < 15)
            from datetime import timedelta as _td
            yesterday_ist = (now_ist - _td(days=1)).date()
            cache_ok = cached_date == today_ist or (pre_market and cached_date == yesterday_ist)
            if cache_ok:
                _cache[cache_key] = {"df": cached_df, "fetched_at": time.time()}
                logger.debug("Daily cache valid for %s (bar date=%s)", display_name, cached_date)
                return cached_df.copy()
            else:
                logger.debug(
                    "Daily cache STALE for %s — cached=%s, today=%s — forcing yFinance fetch",
                    display_name, cached_date, today_ist,
                )
        else:
            # For intraday intervals: original time-window check
            if (now - latest_cached_ts).total_seconds() <= interval_sec * 2:
                _cache[cache_key] = {"df": cached_df, "fetched_at": time.time()}
                return cached_df.copy()

    try:
        # Small random jitter (0.3–1.5s) to spread concurrent fetches and reduce
        # yFinance rate-limit hits on Render's shared IP.
        time.sleep(random.uniform(0.3, 1.5))

        logger.debug("Fetching yFinance: %s (%s) period=%s interval=%s", display_name, ticker, period, interval)

        # Delta fetch from latest cached candle when available.
        # NOTE: yFinance `end` is EXCLUSIVE — pass tomorrow so today's
        # completed bar is always included in the response.
        if latest_cached_ts:
            start = latest_cached_ts - timedelta(seconds=interval_sec)
            raw = _fetch_history_with_timeout(
                ticker,
                period=None,
                interval=interval,
                start=start,
                end=now + timedelta(days=1),
            )
        else:
            raw = _fetch_history_with_timeout(
                ticker,
                period=period,
                interval=interval,
            )

        if raw.empty:
            # Lightweight fallback: intraday for a shorter period often succeeds when
            # provider throttles broader windows.
            if interval == "5m" and period != "1d":
                raw = _fetch_history_with_timeout(
                    ticker,
                    period="1d",
                    interval=interval,
                    timeout_sec=10,
                )

        if raw.empty:
            if not cached_df.empty:
                logger.warning("Using stale cache for %s after empty upstream response", display_name)
                _cache[cache_key] = {"df": cached_df, "fetched_at": time.time()}
                return cached_df.copy()
            logger.warning(f"No data returned for {display_name}")
            return None

        df = _normalise_df(raw)
        if df.empty:
            if not cached_df.empty:
                _cache[cache_key] = {"df": cached_df, "fetched_at": time.time()}
                return cached_df.copy()
            return None

        upsert_ohlcv(persistent_cache_symbol, interval, df, source="yfinance")
        merged_df = read_cached_ohlcv(persistent_cache_symbol, interval, period=period)
        if merged_df.empty:
            merged_df = df

        # Calibrate latest candle close with sanity-checked real-time exchange tick
        merged_df = _calibrate_latest_bar_with_tick(merged_df, display_name)

        _cache[cache_key] = {"df": merged_df, "fetched_at": time.time()}
        logger.debug(
            "Fetched %d new candles for %s (cached total=%d)",
            len(df),
            display_name,
            len(merged_df),
        )
        return merged_df.copy()

    except Exception as e:
        logger.error(f"yFinance fetch failed for {display_name}: {e}")
        if not cached_df.empty:
            logger.warning("Serving stale cache for %s due to fetch exception", display_name)
            _cache[cache_key] = {"df": cached_df, "fetched_at": time.time()}
            return cached_df.copy()
        return None


def fetch_current_price(display_name: str) -> Optional[float]:
    """Get the latest real-time LTP for a symbol using Option A, Option C, or fallback."""
    live_tick = _get_live_market_tick(display_name)
    if live_tick is not None and live_tick > 0:
        return live_tick

    df = fetch_ohlcv(display_name, period="1d", interval="5m")
    if df is None or df.empty:
        return None
    return float(df["close"].iloc[-1])


def get_all_symbols() -> list[str]:
    """Return all supported display names."""
    return list(NSE_SYMBOLS.keys())


# Crypto symbols included in search (top 50+ volume and meme pairs)
CRYPTO_SEARCH_SYMBOLS = {
    "BTC/USDT":   "BTC/USDT",
    "ETH/USDT":   "ETH/USDT",
    "SOL/USDT":   "SOL/USDT",
    "BNB/USDT":   "BNB/USDT",
    "XRP/USDT":   "XRP/USDT",
    "DOGE/USDT":  "DOGE/USDT",
    "ADA/USDT":   "ADA/USDT",
    "AVAX/USDT":  "AVAX/USDT",
    "SUI/USDT":   "SUI/USDT",
    "NEAR/USDT":  "NEAR/USDT",
    "LINK/USDT":  "LINK/USDT",
    "DOT/USDT":   "DOT/USDT",
    "LTC/USDT":   "LTC/USDT",
    "MATIC/USDT": "MATIC/USDT",
    "POL/USDT":   "POL/USDT",
    "SHIB/USDT":  "SHIB/USDT",
    "PEPE/USDT":  "PEPE/USDT",
    "WIF/USDT":   "WIF/USDT",
    "BONK/USDT":  "BONK/USDT",
    "FLOKI/USDT": "FLOKI/USDT",
    "RENDER/USDT":"RENDER/USDT",
    "INJ/USDT":   "INJ/USDT",
    "FET/USDT":   "FET/USDT",
    "TRX/USDT":   "TRX/USDT",
    "TON/USDT":   "TON/USDT",
    "APT/USDT":   "APT/USDT",
    "KAS/USDT":   "KAS/USDT",
    "XLM/USDT":   "XLM/USDT",
    "BCH/USDT":   "BCH/USDT",
    "ICP/USDT":   "ICP/USDT",
    "HBAR/USDT":  "HBAR/USDT",
    "TAO/USDT":   "TAO/USDT",
    "STX/USDT":   "STX/USDT",
    "AAVE/USDT":  "AAVE/USDT",
    "FIL/USDT":   "FIL/USDT",
    "UNI/USDT":   "UNI/USDT",
    "ATOM/USDT":  "ATOM/USDT",
    "FTM/USDT":   "FTM/USDT",
    "OP/USDT":    "OP/USDT",
    "ARB/USDT":   "ARB/USDT",
    "SEI/USDT":   "SEI/USDT",
    "RUNE/USDT":  "RUNE/USDT",
    "POPCAT/USDT":"POPCAT/USDT",
    "BRETT/USDT": "BRETT/USDT",
    "MEW/USDT":   "MEW/USDT",
    "BOME/USDT":  "BOME/USDT",
    "TIA/USDT":   "TIA/USDT",
    "JUP/USDT":   "JUP/USDT",
    "ENA/USDT":   "ENA/USDT",
    "WLD/USDT":   "WLD/USDT",
    "DYDX/USDT":  "DYDX/USDT",
    "CHILLGUY/USDT": "CHILLGUY/USDT",
    "PNUT/USDT":     "PNUT/USDT",
    "MOODENG/USDT":  "MOODENG/USDT",
    "GOAT/USDT":     "GOAT/USDT",
    "NEIRO/USDT":    "NEIRO/USDT",
    "ACT/USDT":      "ACT/USDT",
}


def _nse_search_rank(display_name: str, ticker: str, q: str) -> tuple[int, int]:
    """
    Sort key for NSE matches: lower is better; tie-break shorter display names first.
    Prefers exact ticker / prefix matches over mid-string hits (e.g. IND → INDIGO before HINDALCO).
    """
    d = display_name.upper()
    t = ticker.upper()
    qu = q.upper()
    base = t[:-3] if t.endswith(".NS") else t

    if d == qu:
        return (0, len(d))
    if base == qu:
        return (1, len(d))
    if d.startswith(qu):
        return (2, len(d))
    if base.startswith(qu):
        return (3, len(d))
    if qu in d:
        return (4, len(d))
    if qu in t:
        return (5, len(d))
    return (99, len(d))


def _crypto_search_rank(display_name: str, q: str) -> tuple[int, int]:
    qu = q.upper().replace("/", "").replace("-", "")
    compact = display_name.upper().replace("/", "").replace("-", "")
    if compact == qu:
        return (0, len(display_name))
    if compact.startswith(qu):
        return (2, len(display_name))
    if qu in compact:
        return (4, len(display_name))
    return (99, len(display_name))



# Common crypto name and meme aliases mapped to standard pairs
CRYPTO_ALIASES: dict[str, str] = {
    "JUST A CHILL GUY": "CHILLGUY/USDT",
    "CHILL GUY": "CHILLGUY/USDT",
    "CHILLGUY": "CHILLGUY/USDT",
    "CHILL": "CHILLGUY/USDT",
    "DOGECOIN": "DOGE/USDT",
    "SHIBA INU": "SHIB/USDT",
    "PEANUT": "PNUT/USDT",
    "PEANUT THE SQUIRREL": "PNUT/USDT",
    "MOO DENG": "MOODENG/USDT",
    "MOODENG": "MOODENG/USDT",
    "GOATSEUS MAXIMUS": "GOAT/USDT",
    "GOAT": "GOAT/USDT",
    "BITCOIN": "BTC/USDT",
    "ETHEREUM": "ETH/USDT",
    "SOLANA": "SOL/USDT",
    "BINANCE COIN": "BNB/USDT",
    "RIPPLE": "XRP/USDT",
    "CARDANO": "ADA/USDT",
    "AVALANCHE": "AVAX/USDT",
    "POLKADOT": "DOT/USDT",
    "CHAINLINK": "LINK/USDT",
    "POLYGON": "POL/USDT",
}

# Common company name aliases mapped to NSE ticker symbols
COMPANY_ALIASES: dict[str, str] = {
    "PREMIER ENERGIES": "PREMIERENE",
    "PREMIER": "PREMIERENE",
    "PREMIER ENERGY": "PREMIERENE",
    "RELIANCE INDUSTRIES": "RELIANCE",
    "TATA MOTORS": "TATAMOTORS",
    "STATE BANK OF INDIA": "SBIN",
    "ZOMATO": "ZOMATO",
}

def search_symbols(query: str) -> list[dict]:
    """
    Search NSE_SYMBOLS + CRYPTO_SEARCH_SYMBOLS by display name/ticker.
    Returns list of {symbol, ticker, type} dicts.
    """
    q = query.upper().strip()
    results = []

    if not q:
        # Return top 50 NSE stocks as default suggestions
        for idx, (display_name, ticker) in enumerate(NSE_SYMBOLS.items()):
            if "NIFTY" in display_name or "SENSEX" in display_name:
                continue
            results.append({"symbol": display_name, "ticker": ticker, "type": "NSE"})
            if len(results) >= 50:
                break
        return results

    nse_rows: list[dict] = []
    for display_name, ticker in NSE_SYMBOLS.items():
        if q in display_name.upper() or q in ticker.upper():
            nse_rows.append({"symbol": display_name, "ticker": ticker, "type": "NSE"})

    # Check company aliases (e.g. "PREMIER ENERGIES" -> "PREMIERENE")
    for alias_name, target_sym in COMPANY_ALIASES.items():
        if q in alias_name or alias_name in q:
            ticker = NSE_SYMBOLS.get(target_sym, f"{target_sym}.NS")
            if not any(r["symbol"] == target_sym for r in nse_rows):
                nse_rows.insert(0, {"symbol": target_sym, "ticker": ticker, "type": "NSE"})

    nse_rows.sort(
        key=lambda r: _nse_search_rank(r["symbol"], r["ticker"], q),
    )
    results.extend(nse_rows)

    crypto_rows: list[dict] = []
    for display_name, ticker in CRYPTO_SEARCH_SYMBOLS.items():
        sym_upper = display_name.upper().replace("/", "")
        q_clean = q.replace("/", "").replace("-", "")
        if q_clean in sym_upper or q_clean in ticker.upper().replace("/", ""):
            crypto_rows.append({"symbol": display_name, "ticker": ticker, "type": "CRYPTO"})

    # Check crypto aliases (e.g. "JUST A CHILL GUY" -> "CHILLGUY/USDT")
    for alias_name, target_pair in CRYPTO_ALIASES.items():
        if q in alias_name or alias_name in q:
            if not any(r["symbol"] == target_pair for r in crypto_rows):
                crypto_rows.insert(0, {"symbol": target_pair, "ticker": target_pair, "type": "CRYPTO"})

    crypto_rows.sort(key=lambda r: _crypto_search_rank(r["symbol"], q))
    results.extend(crypto_rows)

    return results[:50]


def validate_nse_symbol(symbol: str) -> dict | None:
    """
    Quickly validate whether a yFinance ticker exists using fast_info.
    Does NOT download OHLCV — only metadata ping (~0.3s).

    Args:
        symbol: Raw yFinance ticker e.g. "PRECWIRE.NS", "RELIANCE.NS"

    Returns:
        dict with {price, currency, exchange} if valid, None otherwise.
    """
    try:
        upper = (symbol or "").strip().upper()
        if upper in NSE_SYMBOLS:
            resolved = NSE_SYMBOLS[upper]
        elif upper == "TATAMOTORS.NS":
            resolved = NSE_SYMBOLS.get("TATAMOTORS", "TMCV.NS")
        else:
            resolved = symbol
        t = yf.Ticker(resolved)
        info = t.fast_info
        price = getattr(info, 'last_price', None)
        if price is None or price <= 0:
            return None
        return {
            "price": round(float(price), 2),
            "currency": getattr(info, 'currency', 'INR') or 'INR',
            "exchange": getattr(info, 'exchange', 'NSE') or 'NSE',
        }
    except Exception as e:
        logger.debug("validate_nse_symbol failed for %s: %s", symbol, e)
        return None


def fetch_arbitrary_symbol(ticker_or_name: str, period: str = "5d", interval: str = "5m") -> Optional[pd.DataFrame]:
    """
    Fetch OHLCV for any yFinance ticker. If the input matches a known
    display name in NSE_SYMBOLS, use that; otherwise treat as raw yf ticker.
    """
    raw_in = (ticker_or_name or "").strip()
    upper_in = raw_in.upper()

    # Check if it's a known display name
    if raw_in in NSE_SYMBOLS:
        return fetch_ohlcv(raw_in, period=period, interval=interval)
    if upper_in in NSE_SYMBOLS:
        return fetch_ohlcv(upper_in, period=period, interval=interval)

    # Redirect known canonical / delisted tickers back to their NSE_SYMBOLS entry,
    # while letting distinct demerged sibling tickers (e.g. TMPV.NS) fetch directly.
    if upper_in == "TATAMOTORS.NS" or (
        upper_in in _YF_TO_DISPLAY and NSE_SYMBOLS.get(_YF_TO_DISPLAY[upper_in]) == upper_in
    ):
        return fetch_ohlcv(_YF_TO_DISPLAY[upper_in], period=period, interval=interval)

    # Try as raw yFinance ticker (e.g. "AAPL", "GOOGL", "TSLA", or alias like "TMPV")
    ticker = upper_in
    alias_nse_bases: set[str] = set()
    try:
        from config.symbol_aliases import SYMBOL_ALIASES
        if ticker in SYMBOL_ALIASES and SYMBOL_ALIASES[ticker]:
            ticker = SYMBOL_ALIASES[ticker][0].upper()
        for vals in SYMBOL_ALIASES.values():
            for v in vals:
                vu = v.upper()
                if vu.endswith(".NS"):
                    alias_nse_bases.add(vu[:-3])
    except Exception:
        pass
    if ticker in alias_nse_bases and not ticker.endswith((".NS", ".BO")):
        ticker = f"{ticker}.NS"

    cache_key = f"arb_{ticker}_{period}_{interval}"

    if _is_cache_valid(cache_key):
        return _cache[cache_key]["df"]

    try:
        logger.info(f"Fetching yFinance (search): {ticker} period={period} interval={interval}")
        # Use Ticker.history() — no MultiIndex issues
        raw = yf.Ticker(ticker).history(
            period=period,
            interval=interval,
            auto_adjust=True,
            prepost=False,
        )
        if raw.empty and not ticker.endswith((".NS", ".BO")) and not ticker.startswith("^"):
            # Try with .NS suffix for NSE stocks
            nse_ticker = f"{ticker}.NS"
            logger.info(f"Retrying with NSE suffix: {nse_ticker}")
            raw = yf.Ticker(nse_ticker).history(
                period=period,
                interval=interval,
                auto_adjust=True,
                prepost=False,
            )

        if raw.empty:
            return None

        df = _normalise_df(raw)
        if df.empty:
            return None

        # Calibrate latest candle close with sanity-checked real-time exchange tick
        df = _calibrate_latest_bar_with_tick(df, ticker)

        _cache[cache_key] = {"df": df, "fetched_at": time.time()}
        logger.info(f"Fetched {len(df)} candles for {ticker}")
        return df.copy()

    except Exception as e:
        logger.error(f"yFinance search fetch failed for {ticker}: {e}")
        return None


_screener_lock = threading.Lock()
_screener_cache: dict[str, dict] = {"gainers": [], "losers": [], "fetched_at": 0}


def fetch_nse_gainers_losers(mode: str = "gainers", force_refresh: bool = False) -> list[dict]:
    """
    Fetch real intraday % change using a single BATCH yf.download() call.

    Simultaneously computes and caches BOTH gainers and losers.
    Persists results to DB runtime_state for durable offline/off-hours fallback.
    """
    mode = (mode or "gainers").lower()
    BATCH_TTL = 180  # 3-minute in-memory cache for screener

    # Quick cache check outside lock
    now = time.time()
    if not force_refresh and (now - _screener_cache.get("fetched_at", 0)) < BATCH_TTL:
        cached = _screener_cache.get(mode, [])
        if cached:
            return list(cached)

    with _screener_lock:
        # Re-check inside lock
        now = time.time()
        if not force_refresh and (now - _screener_cache.get("fetched_at", 0)) < BATCH_TTL:
            cached = _screener_cache.get(mode, [])
            if cached:
                return list(cached)

        # Only stocks (no indices)
        stock_symbols = {
            k: v for k, v in NSE_SYMBOLS.items()
            if not k.startswith(("NIFTY", "BANKNIFTY", "SENSEX"))
        }
        tickers_list = list(stock_symbols.values())   # e.g. ["RELIANCE.NS", "TCS.NS", ...]
        display_map  = {v: k for k, v in stock_symbols.items()}  # ticker → display name

        all_gainers = []
        all_losers = []

        try:
            logger.info("Batch downloading %d NSE stocks for dual screener (gainers + losers)...", len(tickers_list))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                raw = yf.download(
                    tickers_list,
                    period="2d",
                    interval="1d",
                    progress=False,
                    auto_adjust=True,
                    group_by="ticker",   # gives MultiIndex: (ticker, field) or (field, ticker)
                )

            if raw is not None and not raw.empty:
                for ticker, display in display_map.items():
                    try:
                        # Extract per-ticker slice from MultiIndex
                        if isinstance(raw.columns, pd.MultiIndex):
                            if ticker in raw.columns.get_level_values(0):
                                sub = raw.xs(ticker, axis=1, level=0)
                            elif ticker in raw.columns.get_level_values(1):
                                sub = raw.xs(ticker, axis=1, level=1)
                            else:
                                continue
                        else:
                            sub = raw  # single-ticker fallback

                        sub = sub.dropna(subset=["Close"])
                        if len(sub) < 2:
                            continue

                        last_close = float(sub["Close"].iloc[-1])
                        prev_close = float(sub["Close"].iloc[-2])

                        if prev_close <= 0:
                            continue

                        pct_change = round((last_close - prev_close) / prev_close * 100, 2)
                        if abs(pct_change) > 20.0:
                            logger.warning(
                                "[ScreenerSanity] Rejected %s outlier %.2f%% (close=%.2f, prev_close=%.2f)",
                                display, pct_change, last_close, prev_close,
                            )
                            continue
                        volume = float(sub["Volume"].iloc[-1]) if "Volume" in sub.columns else 0
                        volume_cr = round(volume * last_close / 1e7, 1)

                        stock_entry = {
                            "symbol":     display,
                            "company":    display,
                            "sector":     _get_sector(display),
                            "ltp":        round(last_close, 2),
                            "pct_change": pct_change,
                            "x_factor":   1.0,   # recalculated below
                            "volume_cr":  max(volume_cr, 0.1),
                            "oi_change":  None,
                        }

                        if pct_change > 0:
                            all_gainers.append(stock_entry)
                        elif pct_change < 0:
                            all_losers.append(stock_entry)

                    except Exception as exc:
                        logger.debug("Skipped %s in screener: %s", display, exc)
                        continue

                # Compute X-Factor for gainers
                if all_gainers:
                    avg_gain = np.mean([abs(r["pct_change"]) for r in all_gainers]) or 1.0
                    for r in all_gainers:
                        r["x_factor"] = round(abs(r["pct_change"]) / avg_gain, 2)
                    all_gainers.sort(key=lambda x: x["pct_change"], reverse=True)

                # Compute X-Factor for losers
                if all_losers:
                    avg_loss = np.mean([abs(r["pct_change"]) for r in all_losers]) or 1.0
                    for r in all_losers:
                        r["x_factor"] = round(abs(r["pct_change"]) / avg_loss, 2)
                    all_losers.sort(key=lambda x: x["pct_change"])  # most negative first

                top_gainers = all_gainers[:25]
                top_losers = all_losers[:25]

                # Update in-memory dual cache
                _screener_cache["gainers"] = top_gainers
                _screener_cache["losers"] = top_losers
                _screener_cache["fetched_at"] = time.time()
                _cache["_batch_gainers_gainers"] = {"df": top_gainers, "fetched_at": time.time()}
                _cache["_batch_gainers_losers"] = {"df": top_losers, "fetched_at": time.time()}

                # Persist to DB runtime_state for cross-worker durable fallback
                try:
                    from db.runtime_state import set_runtime_state
                    set_runtime_state("screener_gainers", top_gainers)
                    set_runtime_state("screener_losers", top_losers)
                except Exception as exc:
                    logger.debug("Failed to persist screener to runtime_state: %s", exc)

                return top_gainers if mode == "gainers" else top_losers

            else:
                logger.warning("Batch screener download returned empty DataFrame")

        except Exception as exc:
            logger.error("Batch screener download failed: %s", exc)

        # Fallback to DB runtime_state if network failed or returned empty
        try:
            from db.runtime_state import get_runtime_state
            saved = get_runtime_state(f"screener_{mode}")
            if saved and isinstance(saved, list) and len(saved) > 0:
                logger.info("Serving screener %s from DB runtime_state fallback (%d items)", mode, len(saved))
                _screener_cache[mode] = saved
                return list(saved)
        except Exception as exc:
            logger.debug("Failed to read screener fallback from runtime_state: %s", exc)

        return _screener_cache.get(mode, [])


def fetch_sector_performance() -> list[dict]:
    """
    Fetch real sector performance using index proxies in a SINGLE batch download.
    Caches to DB runtime_state for durable instant fallback.
    """
    SECTOR_PROXIES = {
        "IT":       ["TCS.NS", "INFY.NS", "WIPRO.NS"],
        "Finance":  ["HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS"],
        "FMCG":     ["HINDUNILVR.NS", "ITC.NS"],
        "Auto":     ["MARUTI.NS", "BAJAJ-AUTO.NS", "M&M.NS"],
        "Pharma":   ["SUNPHARMA.NS"],
        "Energy":   ["RELIANCE.NS"],
        "Telecom":  ["BHARTIARTL.NS"],
        "Infra":    ["LT.NS"],
        "Consumer": ["TITAN.NS"],
        "Metals":   ["ADANIENT.NS"],
    }

    SECTOR_ICONS = {
        "IT": "💻", "Finance": "🏦", "FMCG": "🛒",
        "Auto": "🚗", "Pharma": "💊", "Energy": "⚡",
        "Metals": "⚙️", "Infra": "🏗️", "Telecom": "📡",
        "Consumer": "🛍️", "Realty": "🏢", "Media": "📺",
    }

    unique_tickers = list({t for tickers in SECTOR_PROXIES.values() for t in tickers})
    sectors = []

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            raw = yf.download(
                unique_tickers,
                period="2d",
                interval="1d",
                progress=False,
                auto_adjust=True,
                group_by="ticker",
            )

        if raw is not None and not raw.empty:
            for sector_name, tickers in SECTOR_PROXIES.items():
                changes = []
                for ticker in tickers:
                    try:
                        if isinstance(raw.columns, pd.MultiIndex):
                            if ticker in raw.columns.get_level_values(0):
                                sub = raw.xs(ticker, axis=1, level=0)
                            elif ticker in raw.columns.get_level_values(1):
                                sub = raw.xs(ticker, axis=1, level=1)
                            else:
                                continue
                        else:
                            sub = raw
                        sub = sub.dropna(subset=["Close"])
                        if len(sub) >= 2 and float(sub["Close"].iloc[-2]) > 0:
                            c1 = float(sub["Close"].iloc[-1])
                            c0 = float(sub["Close"].iloc[-2])
                            changes.append((c1 - c0) / c0 * 100)
                    except Exception:
                        continue

                if changes:
                    pct_change = round(float(np.mean(changes)), 2)
                    total_stocks = len(tickers) * 3
                    adv = int(total_stocks * max(0.1, (pct_change + 3.5) / 7.0))
                    dec = total_stocks - adv
                    sectors.append({
                        "name": sector_name,
                        "pct_change": pct_change,
                        "stocks": total_stocks,
                        "adv": adv,
                        "dec": dec,
                        "icons": SECTOR_ICONS.get(sector_name, "📊"),
                        "real_data": True,
                    })

            if sectors:
                try:
                    from db.runtime_state import set_runtime_state
                    set_runtime_state("sector_heatmap", sectors)
                except Exception as exc:
                    logger.debug("Failed to persist sector_heatmap: %s", exc)
                return sectors

    except Exception as exc:
        logger.error("Batch sector download failed: %s", exc)

    # Fallback to DB runtime_state if network failed or empty
    try:
        from db.runtime_state import get_runtime_state
        saved = get_runtime_state("sector_heatmap")
        if saved and isinstance(saved, list) and len(saved) > 0:
            logger.info("Serving sector_heatmap from DB fallback (%d sectors)", len(saved))
            return list(saved)
    except Exception as exc:
        logger.debug("Failed to read sector_heatmap fallback: %s", exc)

    return sectors


def _get_sector(symbol: str) -> str:
    SECTOR_MAP = {
        "RELIANCE": "Energy", "TCS": "IT", "HDFCBANK": "Finance",
        "INFY": "IT", "ICICIBANK": "Finance", "SBIN": "Finance",
        "BHARTIARTL": "Telecom", "KOTAKBANK": "Finance", "LT": "Infra",
        "ITC": "FMCG", "AXISBANK": "Finance", "HINDUNILVR": "FMCG",
        "BAJFINANCE": "Finance", "MARUTI": "Auto", "TITAN": "Consumer",
        "WIPRO": "IT", "TATAMOTORS": "Auto", "SUNPHARMA": "Pharma",
        "ULTRACEMCO": "Infra", "ADANIENT": "Conglomerate", "ADANIPORTS": "Infra",
        "TATASTEEL": "Metals", "JSWSTEEL": "Metals", "HINDALCO": "Metals",
        "COALINDIA": "Energy", "NTPC": "Energy", "POWERGRID": "Energy",
        "ONGC": "Energy", "BPCL": "Energy", "IOC": "Energy",
        "HEROMOTOCO": "Auto", "BAJAJ-AUTO": "Auto", "EICHERMOT": "Auto",
        "DRREDDY": "Pharma", "CIPLA": "Pharma", "APOLLOHOSP": "Healthcare",
        "DIVISLAB": "Pharma", "LTIM": "IT", "TECHM": "IT", "HCLTECH": "IT",
        "ZOMATO": "Tech/Consumer", "SWIGGY": "Tech/Consumer", "PAYTM": "Fintech",
        "PREMIERENE": "Renewables", "CUPID": "Healthcare", "PRECWIRE": "Industrial",
        "WELSPUNIND": "Textiles", "WELSPUNLIV": "Textiles", "RAILVIKAS": "Infra/Rail",
        "RVNL": "Infra/Rail", "IRFC": "Finance/Rail", "MAZDOCK": "Defence",
        "COCHINSHIP": "Defence", "NATIONALUM": "Metals", "JINDALSAW": "Metals/Pipes",
        "BEL": "Defence", "HAL": "Defence", "BDL": "Defence",
    }
    return SECTOR_MAP.get(symbol, "General")
