"""
NSE Data Fetcher — Historical OHLCV via yfinance.

Free, no API key needed. Maps internal symbols to yfinance tickers.

Note: This module is separate from ``agents.market_intelligence.nse_fetcher``
(the dashboard/API symbol map and live-oriented helpers). See
``docs/nse_fetcher_modules.md``.
"""

from datetime import datetime, timedelta
import pandas as pd
import yfinance as yf
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

from config import settings
from config.logger import get_logger

log = get_logger(__name__)


class TimeoutException(Exception):
    """Raised when a yfinance call times out."""
    pass


def _history_with_timeout(ticker: str, *, start: str, end: str, interval: str, timeout_sec: int = 15) -> pd.DataFrame:
    """Run yfinance history call in a thread with a hard timeout (Windows-safe)."""

    def _fetch() -> pd.DataFrame:
        tk = yf.Ticker(ticker, session=None)
        return tk.history(
            start=start,
            end=end,
            interval=interval,
            auto_adjust=False,
            timeout=timeout_sec,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_fetch)
        try:
            return fut.result(timeout=timeout_sec)
        except FutureTimeoutError as exc:
            raise TimeoutException(f"Operation timed out after {timeout_sec}s") from exc


# Timeframe mapping: our notation → yfinance interval
_TF_MAP = {
    "5m": "5m",
    "15m": "15m",
    "1h": "1h",
    "1d": "1d",
}

# yfinance has limits on intraday history:
#   5m  → max 60 days
#   15m → max 60 days
#   1h  → max 730 days
#   1d  → unlimited
_MAX_DAYS = {
    "5m": 59,
    "15m": 59,
    "1h": 729,
    "1d": max(getattr(settings, "HISTORICAL_DAYS", 730), 3650),
}


def fetch_historical(
    symbol: str,
    timeframe: str,
    since_days: int = settings.HISTORICAL_DAYS,
    max_retries: int = 2,
) -> pd.DataFrame:
    """
    Fetch historical OHLCV candles from NSE via the authoritative market intelligence fetcher.

    DEPRECATION & ADAPTER NOTICE:
    This function delegates to ``agents.market_intelligence.nse_fetcher`` to leverage
    multi-tier SQLite caching, automatic session reset, and rate-limiting resilience.
    If the canonical fetcher cannot resolve the symbol, it falls back to direct yfinance fetch.

    Args:
        symbol: Internal name, e.g. "NIFTY 50", "BANKNIFTY", "RELIANCE"
        timeframe: Candle interval, e.g. "1d", "1h", "15m", "5m"
        since_days: How many days of history to fetch
        max_retries: Number of retry attempts on network errors

    Returns:
        DataFrame with columns: timestamp, open, high, low, close, volume
        Empty DataFrame on failure (caller must handle gracefully).
    """
    # ── Path 1: Canonical Market Intelligence Pipeline (Cached & Resilient) ───
    short_cache_fallback = None
    try:
        from agents.market_intelligence.nse_fetcher import fetch_ohlcv, fetch_arbitrary_symbol

        # Translate since_days to standard yfinance period string
        if since_days <= 5:
            period = "5d"
        elif since_days <= 30:
            period = "1mo"
        elif since_days <= 60:
            period = "60d"
        elif since_days <= 90:
            period = "3mo"
        elif since_days <= 180:
            period = "6mo"
        elif since_days <= 365:
            period = "1y"
        elif since_days <= 730:
            period = "2y"
        else:
            period = f"{since_days}d"

        cached_df = fetch_ohlcv(symbol, period=period, interval=timeframe)
        if cached_df is None or cached_df.empty:
            cached_df = fetch_arbitrary_symbol(symbol, period=period, interval=timeframe)

        if cached_df is not None and not cached_df.empty:
            req_cols = ["timestamp", "open", "high", "low", "close", "volume"]
            if all(c in cached_df.columns for c in req_cols):
                out_df = cached_df[req_cols].copy()
                # If a shorter 1y cache truncated a multi-year 1d training request, prefer Path 2 direct fetch.
                min_expected_daily = int(since_days * 0.45) if (timeframe == "1d" and since_days >= 365) else 0
                if len(out_df) >= min_expected_daily:
                    return out_df
                short_cache_fallback = out_df
                log.info(
                    "Path 1 returned only %d daily rows for %s (%d days requested); trying direct yfinance fetch",
                    len(out_df), symbol, since_days,
                )
    except Exception as exc:
        log.warning("[NSE Ingestion Adapter] Delegation to market_intelligence failed: %s; falling back", exc)

    # ── Path 2: Direct yFinance Fallback with Retries ─────────────────────────
    ticker = settings.NSE_TICKER_MAP.get(symbol)
    if not ticker:
        log.error("Unknown symbol: %s", symbol)
        return pd.DataFrame()

    yf_interval = _TF_MAP.get(timeframe)
    if not yf_interval:
        log.error("Unsupported timeframe: %s", timeframe)
        return pd.DataFrame()

    # Cap to yfinance's max history for this timeframe
    effective_days = min(since_days, _MAX_DAYS.get(timeframe, since_days))

    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=effective_days)

    log.info("Fetching %s (%s) %s since %s", symbol, ticker, timeframe, start_dt.date())

    last_exc = None
    for attempt in range(max_retries):
        try:
            df = _history_with_timeout(
                ticker,
                start=start_dt.strftime("%Y-%m-%d"),
                end=end_dt.strftime("%Y-%m-%d"),
                interval=yf_interval,
                timeout_sec=15,
            )
            
            if df.empty:
                log.warning("No data returned for %s %s (attempt %d/%d)",
                           symbol, timeframe, attempt + 1, max_retries)
                return pd.DataFrame()
            
            # Success — return immediately
            return _finalize_dataframe(df)
            
        except (TimeoutException, TimeoutError) as e:
            last_exc = e
            log.warning("Timeout fetching %s (attempt %d/%d): %s",
                       symbol, attempt + 1, max_retries, str(e)[:100])
            if attempt < max_retries - 1:
                import time
                time.sleep(0.5 * (2 ** attempt))  # Exponential backoff
        except Exception as e:
            last_exc = e
            log.error("Error fetching %s (attempt %d/%d): %s",
                     symbol, attempt + 1, max_retries, str(e)[:100])
            if attempt < max_retries - 1:
                import time
                time.sleep(0.5 * (2 ** attempt))
    
    log.error("All retries exhausted for %s — last error: %s",
             symbol, str(last_exc)[:100] if last_exc else "Unknown")
    return short_cache_fallback if short_cache_fallback is not None else pd.DataFrame()


def _finalize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Standardize and validate a dataframe from yfinance.
    
    Args:
        df: DataFrame from yfinance.Ticker.history()
        
    Returns:
        Standardized DataFrame or empty on validation failure
    """
    if df.empty:
        return df
    
    try:
        # Standardize column names to lowercase
        df = df.rename(columns={
            "Open": "open",
            "High": "high",
            "Low": "low",
            "Close": "close",
            "Adj Close": "adj_close",
            "Volume": "volume",
        })

        # yfinance uses DatetimeIndex — move to column
        df = df.reset_index()
        ts_col = "Datetime" if "Datetime" in df.columns else "Date"
        df = df.rename(columns={ts_col: "timestamp"})

        # Keep only the columns we need
        keep = ["timestamp", "open", "high", "low", "close", "volume"]
        if "adj_close" in df.columns:
            keep.append("adj_close")
        df = df[[c for c in keep if c in df.columns]].copy()
        
        # Validate required columns exist
        if not all(c in df.columns for c in ["timestamp", "open", "high", "low", "close", "volume"]):
            log.error("Missing required columns: %s", df.columns.tolist())
            return pd.DataFrame()
        
        df["timestamp"] = pd.to_datetime(df["timestamp"])

        # Remove timezone info for consistency
        if df["timestamp"].dt.tz is not None:
            df["timestamp"] = df["timestamp"].dt.tz_localize(None)
        df["timestamp"] = pd.to_datetime(df["timestamp"]).astype("datetime64[ns]")

        # Remove duplicates and sort
        df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
        
        if len(df) > 0:
            log.info("Finalized %d candles (%s → %s)", len(df), df["timestamp"].iloc[0], df["timestamp"].iloc[-1])
        return df
        
    except Exception as e:
        log.error("DataFrame finalization failed: %s", e)
        return pd.DataFrame()
