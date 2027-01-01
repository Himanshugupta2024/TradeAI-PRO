"""
Forex Data Fetcher - OHLCV + Live Rates via Twelve Data API (free plan) with keyless yFinance fallback.

Free plan limits: 800 API calls/day, 8 API credits/minute.
When Twelve Data quota or minute-rate is reached or errors occur, this module seamlessly
falls back to keyless yFinance data so that trading intelligence NEVER stalls or produces missing bars.

Rate-limit strategy: a minimum inter-call gap (_MIN_CALL_GAP_SECONDS) is
enforced between successive HTTP requests so that the scanner never fires
more than ~8 calls per minute even when multiple endpoints are called in
rapid succession.
"""
import json
import re
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from config import settings
from config.logger import get_logger

log = get_logger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

# ── In-memory caches ─────────────────────────────────────────────────────────
_fx_lock = threading.RLock()
_rates_refresh_lock = threading.Lock()
_last_rates_attempt_ts: float = 0.0
_RATES_FAILURE_COOLDOWN_SEC: float = 60.0
_ohlcv_cache: dict[tuple[str, str], dict] = {}
_rate_cache: dict[str, dict] = {}
_currency_strength_cache: dict = {"data": None, "fetched_at": 0.0}
_last_rates_source: str = "unavailable"
_global_live_cache: dict = {"data": None, "fetched_at": 0.0}
_td_mem_usage: dict = {"date": "", "calls_today": 0}

GLOBAL_LIVE_SYMBOLS: tuple[str, ...] = (
    "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD",
    "XAU/USD", "XAG/USD",
)
_GLOBAL_YF_MAP: dict[str, str] = {
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "USDJPY=X",
    "AUD/USD": "AUDUSD=X",
    "USD/CAD": "USDCAD=X",
    "XAU/USD": "GC=F",
    "XAG/USD": "SI=F",
}
_GLOBAL_METAL_META: dict[str, dict] = {
    "XAU/USD": {"kind": "METAL", "label": "Gold Spot (USD/oz)", "yf_proxy_note": "COMEX proxy (GC=F)"},
    "XAG/USD": {"kind": "METAL", "label": "Silver Spot (USD/oz)", "yf_proxy_note": "COMEX proxy (SI=F)"},
}
_GLOBAL_LIVE_RESERVE_CREDITS: int = 80
_SECRET_QS_RE = re.compile(r"(apikey=)[^&\s\"']+", re.IGNORECASE)


def _scrub_secret(text: object) -> str:
    return _SECRET_QS_RE.sub(r"\1***", str(text or ""))


def is_twelve_data_key_configured() -> bool:
    """Return True if TWELVE_DATA_API_KEY is non-empty (never exposes value)."""
    return bool(str(getattr(settings, "TWELVE_DATA_API_KEY", "") or "").strip())


def get_last_rates_source() -> str:
    """Return the actual upstream source used by the most recent get_all_forex_rates() call."""
    return _last_rates_source

# Backoff when Twelve Data minute credits are exhausted.
_minute_backoff_until: float = 0.0
_MIN_CALL_GAP_SECONDS: float = 8.0
_last_api_call_ts: float = 0.0

# ── Symbol to yfinance mapping ────────────────────────────────────────────────
_SYMBOL_YF_MAP = {
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "USDJPY=X",
    "USD/CHF": "USDCHF=X",
    "AUD/USD": "AUDUSD=X",
    "NZD/USD": "NZDUSD=X",
    "USD/CAD": "USDCAD=X",
    "EUR/GBP": "EURGBP=X",
    "EUR/JPY": "EURJPY=X",
    "GBP/JPY": "GBPJPY=X",
    "AUD/JPY": "AUDJPY=X",
    "USD/INR": "USDINR=X",
    "EUR/INR": "EURINR=X",
    "GBP/INR": "GBPINR=X",
    "JPY/INR": "JPYINR=X",
}


def _wait_for_rate_limit() -> None:
    """Sleep if needed to respect the per-minute credit cap."""
    global _last_api_call_ts
    now = time.time()
    elapsed = now - _last_api_call_ts
    if elapsed < _MIN_CALL_GAP_SECONDS:
        wait = _MIN_CALL_GAP_SECONDS - elapsed
        log.debug("[FOREX] Rate-limit pause: %.1fs", wait)
        time.sleep(wait)
    _last_api_call_ts = time.time()


# ── Helpers ───────────────────────────────────────────────────────────────────

def forex_symbol(symbol: str) -> str:
    """Normalize pair to Twelve Data symbol format (slash notation)."""
    s = str(symbol or "").strip().upper()
    return s.replace("_", "/")


def is_twelve_data_backed_off() -> bool:
    """Return True while minute-credit backoff is active."""
    return time.time() < _minute_backoff_until


def _set_minute_backoff(seconds: int = 65) -> None:
    """Activate temporary backoff after minute-limit responses."""
    global _minute_backoff_until
    until = time.time() + max(1, int(seconds))
    if until > _minute_backoff_until:
        _minute_backoff_until = until


def get_pip_value(symbol: str) -> float:
    """
    Return pip size for the given forex pair.
    JPY pairs: 0.01
    All others: 0.0001
    """
    if "JPY" in symbol.upper():
        return 0.01
    return 0.0001


def is_session_active(symbol: str) -> tuple[bool, str]:
    """
    Check whether the relevant trading session for a symbol is currently active.
    Returns: (is_active, session_name)
    """
    now_ist = datetime.now(_IST)
    inr_pairs = {"USD/INR", "EUR/INR", "GBP/INR", "JPY/INR"}
    is_inr = symbol in inr_pairs
    is_weekend = (
        now_ist.weekday() >= 5
        if is_inr
        else (now_ist.weekday() == 5 or (now_ist.weekday() == 6 and now_ist.hour < 23))
    )
    if is_weekend:
        return False, "CLOSED_WEEKEND"
    now_time = now_ist.strftime("%H:%M")

    sessions = settings.FOREX_SESSIONS

    def _in_session(start: str, end: str, current: str) -> bool:
        if start <= end:
            return start <= current < end
        return current >= start or current < end

    if is_inr:
        sess = sessions.get("NSE_INR", {})
        active = _in_session(sess.get("start", "09:00"), sess.get("end", "17:00"), now_time)
        return active, "NSE_INR"

    relevant_sessions: list[str] = []
    for sess_name, sess_data in sessions.items():
        if sess_name == "NSE_INR":
            continue
        if symbol in sess_data.get("best_pairs", []):
            relevant_sessions.append(sess_name)

    if not relevant_sessions:
        relevant_sessions = [s for s in sessions if s != "NSE_INR"]

    for sess_name in relevant_sessions:
        sess = sessions[sess_name]
        if _in_session(sess["start"], sess["end"], now_time):
            return True, sess_name

    profile = settings.FOREX_PROFILES.get(symbol, {})
    primary = profile.get("session", "LONDON")
    return False, primary


# ── API Usage Tracking ────────────────────────────────────────────────────────

def _load_api_usage() -> dict:
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    limit = int(getattr(settings, "TWELVE_DATA_DAILY_LIMIT", 800) or 800)
    with _fx_lock:
        if _td_mem_usage.get("date") != today_str:
            _td_mem_usage["date"] = today_str
            _td_mem_usage["calls_today"] = 0
        mem_calls = int(_td_mem_usage.get("calls_today", 0))
    default_usage = {
        "date": today_str,
        "calls_today": mem_calls,
        "daily_limit": limit,
    }
    try:
        with open(settings.DAILY_API_USAGE_FILE, "r") as f:
            data = json.load(f)
            if data.get("date") != today_str:
                data = default_usage
                _save_api_usage(data)
            if "calls_today" not in data and "twelve_data_calls" in data:
                data["calls_today"] = data["twelve_data_calls"]
            if "daily_limit" not in data:
                data["daily_limit"] = limit
            disk_calls = int(data.get("calls_today", 0) or 0)
            with _fx_lock:
                eff = max(disk_calls, int(_td_mem_usage.get("calls_today", 0)))
                _td_mem_usage["date"] = today_str
                _td_mem_usage["calls_today"] = eff
            data["calls_today"] = eff
            data["twelve_data_calls"] = eff
            return data
    except (FileNotFoundError, json.JSONDecodeError, KeyError, OSError):
        _save_api_usage(default_usage)
        return default_usage


def _save_api_usage(usage: dict) -> None:
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _fx_lock:
        _td_mem_usage["date"] = usage.get("date", today_str)
        _td_mem_usage["calls_today"] = int(usage.get("calls_today", 0) or 0)
    try:
        with open(settings.DAILY_API_USAGE_FILE, "w") as f:
            json.dump(usage, f, indent=2)
    except OSError as e:
        log.debug("[FOREX] API usage file unavailable, tracking in memory: %s", e)


def get_twelve_data_quota_status() -> dict:
    """Return safe quota telemetry without exposing credentials."""
    usage = _load_api_usage()
    limit = int(usage.get("daily_limit", getattr(settings, "TWELVE_DATA_DAILY_LIMIT", 800)) or 800)
    used = int(usage.get("calls_today", 0) or 0)
    return {
        "key_configured": is_twelve_data_key_configured(),
        "credits_used_today": used,
        "credits_limit": limit,
        "live_soft_cap": max(0, limit - _GLOBAL_LIVE_RESERVE_CREDITS),
        "credits_reserved": _GLOBAL_LIVE_RESERVE_CREDITS,
        "backed_off": is_twelve_data_backed_off(),
        "date_utc": usage.get("date"),
    }


def _increment_api_calls(count: int = 1, soft_cap: Optional[int] = None) -> bool:
    usage = _load_api_usage()
    cur = int(usage.get("calls_today", usage.get("twelve_data_calls", 0)) or 0)
    limit = int(usage.get("daily_limit", settings.TWELVE_DATA_DAILY_LIMIT) or 800)
    effective_limit = min(limit, soft_cap) if soft_cap is not None else limit
    if cur + count > effective_limit:
        log.warning(
            "[FOREX] Daily API limit reached: %d/%d calls used today (cap=%d)",
            cur,
            limit,
            effective_limit,
        )
        return False
    usage["calls_today"] = cur + count
    usage["twelve_data_calls"] = cur + count
    _save_api_usage(usage)
    return True


# ── yFinance Keyless Fallbacks ────────────────────────────────────────────────

_BAR_DURATION_SEC: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1day": 86400,
}


def _drop_incomplete_bar(df: pd.DataFrame, interval: str, now_utc: Optional[datetime] = None) -> pd.DataFrame:
    """Drop the trailing bar if its UTC bucket has not closed yet (prevents mid-candle repainting)."""
    if df is None or df.empty or "timestamp" not in df.columns:
        return df
    dur_s = _BAR_DURATION_SEC.get(str(interval or "").lower())
    if not dur_s:
        return df
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ts_col = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if ts_col.isna().all():
        return df
    closed_mask = (ts_col + pd.Timedelta(seconds=dur_s)) <= pd.Timestamp(ref)
    # Keep at least the dataframe sorted; never invent bars
    return df.loc[closed_mask].reset_index(drop=True)


def _fetch_ohlcv_yahoo_chart_v8(symbol: str, interval: str, outputsize: int = 200) -> pd.DataFrame:
    """Direct keyless Yahoo Chart v8 OHLCV fetch (avoids yfinance SQLite tz-cache bugs)."""
    yf_sym = _SYMBOL_YF_MAP.get(symbol) or _GLOBAL_YF_MAP.get(symbol) or (symbol if "=" in str(symbol or "") else None)
    if not yf_sym:
        return pd.DataFrame()
    iv = str(interval or "4h").lower()
    if iv in ("1day", "1d"):
        yf_interval, rng = "1d", "1y"
    elif iv == "15m":
        yf_interval, rng = "15m", "1mo"
    elif iv == "5m":
        yf_interval, rng = "5m", "5d"
    else:
        yf_interval, rng = "1h", "60d"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}"
    try:
        resp = requests.get(
            url,
            params={"range": rng, "interval": yf_interval},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if resp.status_code != 200:
            return pd.DataFrame()
        payload = resp.json()
        res_list = ((payload or {}).get("chart") or {}).get("result") or []
        if not res_list:
            return pd.DataFrame()
        r0 = res_list[0]
        ts_list = r0.get("timestamp") or []
        q0 = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
        opens = q0.get("open") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []
        closes = q0.get("close") or []
        vols = q0.get("volume") or []
        rows = []
        for i, ts in enumerate(ts_list):
            if i >= len(closes) or closes[i] is None:
                continue
            o = opens[i] if i < len(opens) and opens[i] is not None else closes[i]
            h = highs[i] if i < len(highs) and highs[i] is not None else closes[i]
            l = lows[i] if i < len(lows) and lows[i] is not None else closes[i]
            v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
            rows.append({
                "timestamp": pd.to_datetime(int(ts), unit="s", utc=True),
                "open": float(o), "high": float(h), "low": float(l),
                "close": float(closes[i]), "volume": float(v or 0.0),
            })
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).dropna(subset=["close"])
        if iv == "4h":
            df = df.set_index("timestamp").resample("4h").agg({
                "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
            }).dropna(subset=["close"]).reset_index()
        df = df.sort_values("timestamp").reset_index(drop=True)
        # Drop forming/incomplete final candle (matches Vibe-Trading completed-bar invariant)
        df = _drop_incomplete_bar(df, iv)
        df = df.tail(outputsize).reset_index(drop=True)
        return df
    except Exception as exc:
        log.debug("[FOREX] Yahoo Chart v8 OHLCV failed for %s %s: %s", symbol, interval, exc)
        return pd.DataFrame()


def _fetch_ohlcv_yfinance(symbol: str, interval: str, outputsize: int = 200) -> pd.DataFrame:
    """Fetch OHLCV candles via yfinance as a zero-cost, unlimited fallback."""
    yf_sym = _SYMBOL_YF_MAP.get(symbol)
    if not yf_sym:
        return pd.DataFrame()
    try:
        import yfinance as yf
        period = "60d" if interval in ("1h", "4h") else "1y"
        yf_interval = "1h" if interval in ("1h", "4h") else "1d"
        t = yf.Ticker(yf_sym)
        df = t.history(period=period, interval=yf_interval)
        if df.empty or "Close" not in df.columns:
            return pd.DataFrame()
        df = df.reset_index()
        col_map = {"Datetime": "timestamp", "Date": "timestamp", "Open": "open", "High": "high", "Low": "low", "Close": "close"}
        df = df.rename(columns=col_map)
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        for c in ["open", "high", "low", "close"]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["volume"] = 0.0
        df = df[["timestamp", "open", "high", "low", "close", "volume"]].dropna(subset=["close"])
        if interval == "4h":
            df = df.set_index("timestamp").resample("4h").agg({
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }).dropna().reset_index()
        df = df.tail(outputsize).sort_values("timestamp").reset_index(drop=True)
        log.debug("[FOREX] Fetched %d candles for %s %s via yfinance fallback", len(df), symbol, interval)
        return df
    except Exception as e:
        log.debug("[FOREX] yfinance OHLCV fallback failed for %s %s: %s", symbol, interval, e)
        return pd.DataFrame()


def _fetch_rates_yfinance_batch(symbols: list[str]) -> dict[str, float]:
    """Fetch live rates via parallel Yahoo Chart v8 quotes first (fast, avoids sequential hangs)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results: dict[str, float] = {}
    valid_map = {s: _SYMBOL_YF_MAP[s] for s in symbols if s in _SYMBOL_YF_MAP}
    if not valid_map:
        return results

    now_ts = time.time()
    workers = min(5, max(1, len(valid_map)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_fetch_yahoo_chart_v8_quote, sym, ticker): sym for sym, ticker in valid_map.items()}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                q = fut.result(timeout=6.0)
                if q and float(q.get("price") or 0.0) > 0:
                    px = float(q["price"])
                    results[sym] = px
                    with _fx_lock:
                        _rate_cache[sym] = {"rate": px, "fetched_at": now_ts}
            except Exception:
                pass

    missing = {s: t for s, t in valid_map.items() if s not in results}
    if not missing:
        return results

    tickers = list(missing.values())
    try:
        import yfinance as yf
        data = yf.download(tickers, period="1d", interval="5m", progress=False, timeout=6, threads=False)
        if not data.empty and "Close" in data.columns:
            close_data = data["Close"]
            for sym, ticker in missing.items():
                try:
                    c_series = close_data.dropna() if len(tickers) == 1 else (close_data[ticker].dropna() if ticker in close_data else pd.Series())
                    if not c_series.empty:
                        last_c = float(c_series.iloc[-1])
                        if last_c > 0:
                            results[sym] = last_c
                            with _fx_lock:
                                _rate_cache[sym] = {"rate": last_c, "fetched_at": now_ts}
                except Exception:
                    pass
    except Exception as e:
        log.debug("[FOREX] Batch yfinance rate download failed: %s", e)
    return results


def _fetch_rate_yfinance(symbol: str) -> float:
    """Fetch live quote via yfinance as a zero-cost fallback."""
    yf_sym = _SYMBOL_YF_MAP.get(symbol)
    if not yf_sym:
        return 0.0
    try:
        import yfinance as yf
        t = yf.Ticker(yf_sym)
        df = t.history(period="1d", interval="1m")
        if not df.empty and "Close" in df.columns:
            rate = float(df["Close"].iloc[-1])
            if rate > 0:
                _rate_cache[symbol] = {"rate": rate, "fetched_at": time.time()}
                return rate
    except Exception as e:
        log.debug("[FOREX] yfinance live rate fallback failed for %s: %s", symbol, e)
    return 0.0


# ── OHLCV Fetcher ─────────────────────────────────────────────────────────────

def get_forex_ohlcv(
    symbol: str,
    interval: str,
    outputsize: int = 200,
) -> pd.DataFrame:
    """
    Fetch historical OHLCV candles for a forex pair.
    Uses fast keyless yfinance first to protect Twelve Data 8-credit/min limit,
    with Twelve Data fallback.
    Never raises exceptions.
    """
    cache_key = (symbol, interval)
    now_ts = time.time()

    # Check in-memory cache first
    cached = _ohlcv_cache.get(cache_key)
    if cached:
        age_minutes = (now_ts - cached["fetched_at"]) / 60
        if age_minutes < settings.FOREX_CACHE_MINUTES:
            return cached["df"].copy()

    min_bars = min(20, max(1, int(outputsize)))

    # Fast keyless fetch via direct Yahoo Chart v8 (avoids yfinance SQLite tz-cache bug)
    v8_df = _fetch_ohlcv_yahoo_chart_v8(symbol, interval, outputsize)
    if not v8_df.empty and len(v8_df) >= min_bars:
        _ohlcv_cache[cache_key] = {"df": v8_df.copy(), "fetched_at": time.time()}
        return v8_df

    # Secondary keyless yfinance fallback
    yf_df = _fetch_ohlcv_yfinance(symbol, interval, outputsize)
    if not yf_df.empty and len(yf_df) >= min_bars:
        _ohlcv_cache[cache_key] = {"df": yf_df.copy(), "fetched_at": time.time()}
        return yf_df

    # If Twelve Data is backed off or daily limit reached, return whatever cache we have
    if is_twelve_data_backed_off() or not _increment_api_calls(1):
        if cached:
            return cached["df"].copy()
        if not v8_df.empty:
            return v8_df
        return yf_df if not yf_df.empty else pd.DataFrame()

    base_url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": settings.TWELVE_DATA_API_KEY,
        "format": "JSON",
        "timezone": "UTC",
    }

    df = _fetch_ohlcv_with_retry(symbol, base_url, params, cache_key, cached)
    if not df.empty:
        return df

    if cached:
        return cached["df"].copy()
    if not v8_df.empty:
        return v8_df
    return yf_df if not yf_df.empty else pd.DataFrame()


def _fetch_ohlcv_with_retry(
    symbol: str,
    url: str,
    params: dict,
    cache_key: tuple,
    cached: Optional[dict],
) -> pd.DataFrame:
    for attempt in range(2):
        try:
            _wait_for_rate_limit()
            resp = requests.get(url, params=params, timeout=10)
            if resp.status_code == 429:
                _set_minute_backoff(65)
                log.warning("[FOREX] %s OHLCV Twelve Data rate limit hit (HTTP 429). Backing off 65s.", symbol)
                break
            resp.raise_for_status()
            data = resp.json()

            if data.get("status") == "error" or "values" not in data:
                msg = str(data.get("message", "unknown"))
                if "run out of api credits for the current minute" in msg.lower():
                    _set_minute_backoff(65)
                log.warning("[FOREX] %s OHLCV API error: %s", symbol, msg)
                break

            values = data["values"]
            if not values:
                log.warning("[FOREX] %s OHLCV: empty values list", symbol)
                break

            df = pd.DataFrame(values)
            df = df.rename(columns={"datetime": "timestamp"})
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
            for col in ["open", "high", "low", "close"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df["volume"] = 0.0
            df = df[["timestamp", "open", "high", "low", "close", "volume"]]
            df = df.sort_values("timestamp").reset_index(drop=True)

            _ohlcv_cache[cache_key] = {"df": df.copy(), "fetched_at": time.time()}
            return df

        except requests.RequestException as e:
            log.warning("[FOREX] %s fetch failed (attempt %d): %s. Using cached data.", symbol, attempt + 1, e)
            if attempt == 0:
                time.sleep(2)

    if cached:
        return cached["df"].copy()
    return pd.DataFrame()


# ── Live Rate Fetcher ─────────────────────────────────────────────────────────

def get_forex_rate(symbol: str) -> float:
    """Fetch current live exchange rate for a forex pair."""
    now_ts = time.time()
    cached = _rate_cache.get(symbol)
    if cached:
        age_minutes = (now_ts - cached["fetched_at"]) / 60
        if age_minutes < settings.FOREX_RATE_REFRESH_MIN:
            return cached["rate"]

    if not is_twelve_data_key_configured() or is_twelve_data_backed_off() or not _increment_api_calls(1):
        yf_rate = _fetch_rate_yfinance(symbol)
        if yf_rate > 0:
            return yf_rate
        if cached:
            return cached["rate"]
        return 0.0

    url = "https://api.twelvedata.com/price"
    params = {"symbol": symbol, "apikey": settings.TWELVE_DATA_API_KEY}

    try:
        _wait_for_rate_limit()
        resp = requests.get(url, params=params, timeout=10)
        if resp.status_code == 429:
            _set_minute_backoff(65)
            log.warning("[FOREX] %s Twelve Data rate limit hit (HTTP 429). Backing off 65s.", symbol)
            yf_rate = _fetch_rate_yfinance(symbol)
            if yf_rate > 0:
                return yf_rate
            return cached["rate"] if cached else 0.0
        resp.raise_for_status()
        data = resp.json()

        if "price" in data:
            rate = float(data["price"])
            _rate_cache[symbol] = {"rate": rate, "fetched_at": time.time()}
            return rate
    except Exception as e:
        log.warning("[FOREX] %s live rate fetch error: %s", symbol, e)

    # Fallback
    yf_rate = _fetch_rate_yfinance(symbol)
    if yf_rate > 0:
        return yf_rate
    return cached["rate"] if cached else 0.0


# Backward compatibility alias
get_live_rate = get_forex_rate


def _fetch_rate_batch(symbols: list[str], rates: dict[str, float]) -> None:
    """Fetch a batch of symbols from Twelve Data with fallback."""
    if not symbols:
        return
    if not is_twelve_data_key_configured() or is_twelve_data_backed_off() or not _increment_api_calls(len(symbols)):
        for s in symbols:
            yf_r = _fetch_rate_yfinance(s)
            if yf_r > 0:
                rates[s] = yf_r
        return

    batch_str = ",".join(symbols)
    url = "https://api.twelvedata.com/price"
    params = {"symbol": batch_str, "apikey": settings.TWELVE_DATA_API_KEY}

    try:
        _wait_for_rate_limit()
        resp = requests.get(url, params=params, timeout=12)
        if resp.status_code == 429:
            _set_minute_backoff(65)
            log.warning("[FOREX] Twelve Data batch rate limit hit (HTTP 429). Triggering 65s backoff and yfinance fallback.")
            for s in symbols:
                yf_r = _fetch_rate_yfinance(s)
                if yf_r > 0:
                    rates[s] = yf_r
            return
        resp.raise_for_status()
        data = resp.json()

        if isinstance(data, dict) and data.get("code") == 429:
            _set_minute_backoff(65)
            for s in symbols:
                yf_r = _fetch_rate_yfinance(s)
                if yf_r > 0:
                    rates[s] = yf_r
            return

        if len(symbols) == 1:
            sym = symbols[0]
            price_str = data.get("price")
            if price_str:
                rate = float(price_str)
                _rate_cache[sym] = {"rate": rate, "fetched_at": time.time()}
                rates[sym] = rate
        else:
            for sym in symbols:
                entry = data.get(sym, {})
                price_str = entry.get("price") if isinstance(entry, dict) else None
                if price_str:
                    rate = float(price_str)
                    _rate_cache[sym] = {"rate": rate, "fetched_at": time.time()}
                    rates[sym] = rate
                else:
                    yf_r = _fetch_rate_yfinance(sym)
                    if yf_r > 0:
                        rates[sym] = yf_r

    except Exception as e:
        log.warning("[FOREX] Batch rate fetch failed: %s, falling back to yfinance", e)
        for s in symbols:
            yf_r = _fetch_rate_yfinance(s)
            if yf_r > 0:
                rates[s] = yf_r


def get_all_forex_rates() -> dict[str, float]:
    """Fetch live rates for all FOREX_SYMBOLS with single-flight coalescing and cooldown backoff."""
    global _last_rates_source, _last_rates_attempt_ts
    symbols = settings.FOREX_SYMBOLS

    def _snapshot() -> tuple[dict[str, float], list[str]]:
        snap: dict[str, float] = {}
        stale_syms: list[str] = []
        now_local = time.time()
        with _fx_lock:
            for sym in symbols:
                cached = _rate_cache.get(sym)
                snap[sym] = cached["rate"] if cached else 0.0
                if (
                    sym not in _rate_cache
                    or snap[sym] <= 0
                    or (now_local - _rate_cache[sym]["fetched_at"]) / 60 >= settings.FOREX_RATE_REFRESH_MIN
                ):
                    stale_syms.append(sym)
        return snap, stale_syms

    rates, stale = _snapshot()
    if not stale:
        _last_rates_source = "cache"
        return rates

    # Cooldown guard: avoid hammering upstream Yahoo/Twelve Data during holiday or outage
    now_ts = time.time()
    if _last_rates_attempt_ts > 0 and (now_ts - _last_rates_attempt_ts) < _RATES_FAILURE_COOLDOWN_SEC:
        _last_rates_source = "cache" if any(v > 0 for v in rates.values()) else "unavailable"
        return rates

    # Single-flight lock: concurrent /api/forex/rates callers reuse cached snapshot instead of stampeding
    acquired = _rates_refresh_lock.acquire(blocking=False)
    if not acquired:
        _last_rates_source = "cache" if any(v > 0 for v in rates.values()) else "unavailable"
        return rates

    try:
        rates, stale = _snapshot()
        if not stale:
            _last_rates_source = "cache"
            return rates
        _last_rates_attempt_ts = time.time()

        batch_rates = _fetch_rates_yfinance_batch(stale)
        rates.update(batch_rates)
        used_yf = bool(batch_rates)
        used_td = False

        remaining = [s for s in symbols if rates.get(s, 0.0) <= 0]
        if remaining and not is_twelve_data_backed_off():
            before_rem = {s: rates.get(s, 0.0) for s in remaining}
            _BATCH_SIZE = 7
            for i in range(0, len(remaining), _BATCH_SIZE):
                chunk = remaining[i : i + _BATCH_SIZE]
                _fetch_rate_batch(chunk, rates)
            used_td = any(rates.get(s, 0.0) > 0 and before_rem.get(s, 0.0) <= 0 for s in remaining)

        if used_yf and used_td:
            _last_rates_source = "mixed"
        elif used_yf:
            _last_rates_source = "yfinance"
        elif used_td:
            _last_rates_source = "twelve_data"
        elif any(v > 0 for v in rates.values()):
            _last_rates_source = "cache"
        else:
            _last_rates_source = "unavailable"
        return rates
    finally:
        _rates_refresh_lock.release()


# ── Market & Session Intelligence ─────────────────────────────────────────────

def _load_global_holiday_name(ny_date) -> tuple[bool, str]:
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "config" / "global_market_holidays.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        years_map = raw.get("years") if isinstance(raw, dict) and isinstance(raw.get("years"), dict) else raw
        yr = years_map.get(str(ny_date.year)) if isinstance(years_map, dict) else None
        if isinstance(yr, dict):
            name = yr.get(ny_date.isoformat())
            if name:
                return True, str(name)
    except Exception:
        pass
    return False, ""


def compute_session_intelligence() -> dict:
    """
    Evaluate global trading sessions, active overlap, market holidays, and liquidity.
    """
    now_ist = datetime.now(_IST)
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    is_weekend = now_ist.weekday() == 5 or (now_ist.weekday() == 6 and now_ist.hour < 23)
    is_global_hol, global_hol_name = _load_global_holiday_name(now_ny.date())
    is_nse_hol = False
    nse_hol_name = ""
    try:
        from agents.market_intelligence.nse_holidays import get_holiday_name, is_holiday

        is_nse_hol = bool(is_holiday(now_ist.date()))
        nse_hol_name = str(get_holiday_name(now_ist.date()) or "") if is_nse_hol else ""
    except Exception:
        pass
    now_time = now_ist.strftime("%H:%M")
    sessions = settings.FOREX_SESSIONS

    def _in_session(start: str, end: str, current: str) -> bool:
        if start <= end:
            return start <= current < end
        return current >= start or current < end

    status_map = {}
    active_sessions = []
    for name, data in sessions.items():
        if is_weekend:
            is_open = False
            hol_label = "Weekend"
        elif name == "NSE_INR" and (is_nse_hol or is_global_hol):
            # INR spot FX closes on NSE holidays or global bank holidays (e.g. New Year's Day)
            is_open = False
            hol_label = nse_hol_name or global_hol_name
        elif name != "NSE_INR" and is_global_hol:
            is_open = False
            hol_label = global_hol_name
        else:
            is_open = _in_session(data["start"], data["end"], now_time)
            hol_label = ""
        status_map[name] = {
            "open": is_open,
            "start": data["start"],
            "end": data["end"],
            "best_pairs": data.get("best_pairs", []),
            **({"holiday": hol_label} if hol_label else {}),
        }
        if is_open:
            active_sessions.append(name)

    major_active = [s for s in active_sessions if s in ("ASIAN", "LONDON", "NEWYORK")]
    overlap_desc = " + ".join(major_active) if major_active else (f"CLOSED ({global_hol_name})" if is_global_hol else "OFF-HOURS")

    if "LONDON" in active_sessions and "NEWYORK" in active_sessions:
        liquidity = "HIGH"
        liquidity_score = 95
    elif "LONDON" in active_sessions or "NEWYORK" in active_sessions:
        liquidity = "MODERATE"
        liquidity_score = 75
    elif "ASIAN" in active_sessions:
        liquidity = "MODERATE"
        liquidity_score = 50
    else:
        liquidity = "LOW"
        liquidity_score = 25

    return {
        "sessions": status_map,
        "active_sessions": active_sessions,
        "overlap": overlap_desc,
        "liquidity": liquidity,
        "liquidity_score": liquidity_score,
        "holiday": global_hol_name if is_global_hol else "",
        "current_ist": now_ist.strftime("%H:%M:%S IST"),
    }


def compute_currency_strengths() -> dict:
    global _currency_strength_cache
    now_ts = time.time()
    if _currency_strength_cache.get("data") and (now_ts - _currency_strength_cache.get("fetched_at", 0.0)) < 300:
        return _currency_strength_cache["data"].copy()
    """
    Compute relative strength index for 8 major/INR currencies and overall risk sentiment
    using fast parallel daily changes.
    """
    currencies = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "INR"]
    inv_map = {v: k for k, v in _SYMBOL_YF_MAP.items()}
    tickers = list(_SYMBOL_YF_MAP.values())
    changes: dict[str, float] = {}

    try:
        import yfinance as yf
        data = yf.download(tickers, period="5d", interval="1d", progress=False)
        if "Close" in data:
            for t in tickers:
                if t in data["Close"]:
                    s = data["Close"][t].dropna()
                    if len(s) >= 2:
                        c0 = float(s.iloc[-2])
                        c1 = float(s.iloc[-1])
                        if c0 > 0:
                            sym = inv_map.get(t, t)
                            changes[sym] = ((c1 - c0) / c0) * 100.0
    except Exception as e:
        log.warning("[FOREX] yfinance batch download for currency strength failed: %s", e)
        if _currency_strength_cache.get("data"):
            return _currency_strength_cache["data"].copy()

    curr_scores = {c: [] for c in currencies}
    for sym, chg in changes.items():
        parts = sym.split("/")
        if len(parts) == 2:
            base, quote = parts[0], parts[1]
            if base in curr_scores:
                curr_scores[base].append(chg)
            if quote in curr_scores:
                curr_scores[quote].append(-chg)

    strengths: dict[str, float] = {}
    for c, vals in curr_scores.items():
        avg = float(np.mean(vals)) if vals else 0.0
        strengths[c] = round(avg, 2)

    # Risk Sentiment analysis: High yield / Cyclical vs Safe Haven
    growth_score = strengths.get("AUD", 0) + strengths.get("GBP", 0) + strengths.get("EUR", 0)
    safe_score = strengths.get("USD", 0) + strengths.get("JPY", 0) + strengths.get("CHF", 0)
    risk_sentiment = "RISK ON" if growth_score >= safe_score else "RISK OFF"
    payload = {
        "strengths": strengths,
        "risk_sentiment": risk_sentiment,
        "growth_score": round(growth_score, 2),
        "safe_haven_score": round(safe_score, 2),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if changes:
        with _fx_lock:
            _currency_strength_cache = {
                "data": dict(payload),
                "fetched_at": now_ts,
            }
    elif _currency_strength_cache.get("data"):
        return _currency_strength_cache["data"].copy()

    return payload


# ── Paced Global Live FX & Spot Metals Quotes ─────────────────────────────────

def _fetch_yahoo_chart_v8_quote(symbol: str, yf_ticker: str) -> Optional[dict]:
    """Direct keyless Yahoo Chart v8 quote (avoids yfinance SQLite tz-cache bugs)."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_ticker}"
    try:
        resp = requests.get(
            url,
            params={"range": "2d", "interval": "5m"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=6,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        res_list = ((payload or {}).get("chart") or {}).get("result") or []
        if not res_list:
            return None
        meta = res_list[0].get("meta") or {}
        price = float(meta.get("regularMarketPrice") or 0.0)
        if price <= 0:
            closes = (((res_list[0].get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
            valid = [float(x) for x in closes if x is not None and float(x) > 0]
            price = valid[-1] if valid else 0.0
        if price <= 0:
            return None
        prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
        chg_pct = ((price - prev_close) / prev_close) * 100.0 if prev_close > 0 else None
        mkt_ts = meta.get("regularMarketTime")
        as_of = (
            datetime.fromtimestamp(int(mkt_ts), tz=timezone.utc).isoformat()
            if mkt_ts
            else None
        )
        metal_meta = _GLOBAL_METAL_META.get(symbol)
        return {
            "symbol": symbol,
            "kind": metal_meta["kind"] if metal_meta else "FX",
            "label": metal_meta["label"] if metal_meta else symbol,
            "price": round(price, 5 if symbol not in ("USD/JPY", "XAU/USD", "XAG/USD") else (3 if symbol == "USD/JPY" else 2)),
            "previous_close": round(prev_close, 5) if prev_close > 0 else None,
            "change_pct": round(chg_pct, 3) if chg_pct is not None else None,
            "source": "YAHOO_FALLBACK",
            "freshness": "DELAYED",
            "proxy_note": metal_meta["yf_proxy_note"] if metal_meta else "Yahoo Finance delayed quote",
            "as_of_utc": as_of,
        }
    except Exception as exc:
        log.debug("[FOREX] Yahoo Chart v8 fallback failed for %s: %s", symbol, exc)
        return None


def _parse_td_quote_entry(symbol: str, entry: dict) -> Optional[dict]:
    if not isinstance(entry, dict) or entry.get("status") == "error":
        return None
    raw_px = entry.get("close") or entry.get("price")
    try:
        price = float(raw_px)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    prev_raw = entry.get("previous_close")
    chg_raw = entry.get("percent_change")
    try:
        prev_close = float(prev_raw) if prev_raw not in (None, "") else None
    except (TypeError, ValueError):
        prev_close = None
    try:
        chg_pct = float(chg_raw) if chg_raw not in (None, "") else None
    except (TypeError, ValueError):
        chg_pct = None
    if chg_pct is None and prev_close and prev_close > 0:
        chg_pct = ((price - prev_close) / prev_close) * 100.0
    ts_val = entry.get("timestamp")
    try:
        as_of = datetime.fromtimestamp(int(ts_val), tz=timezone.utc).isoformat() if ts_val else entry.get("datetime")
    except (TypeError, ValueError, OSError):
        as_of = entry.get("datetime")
    metal_meta = _GLOBAL_METAL_META.get(symbol)
    return {
        "symbol": symbol,
        "kind": metal_meta["kind"] if metal_meta else "FX",
        "label": metal_meta["label"] if metal_meta else symbol,
        "price": round(price, 5 if symbol not in ("USD/JPY", "XAU/USD", "XAG/USD") else (3 if symbol == "USD/JPY" else 2)),
        "previous_close": round(prev_close, 5) if prev_close and prev_close > 0 else None,
        "change_pct": round(chg_pct, 3) if chg_pct is not None else None,
        "source": "TWELVE_DATA",
        "freshness": "LIVE",
        "proxy_note": "Twelve Data spot quote" if metal_meta else "",
        "as_of_utc": as_of,
    }


def reset_global_live_cache() -> None:
    """Clear global live quote cache and in-memory credit counter (for tests)."""
    with _fx_lock:
        _global_live_cache["data"] = None
        _global_live_cache["fetched_at"] = 0.0
        _td_mem_usage["date"] = ""
        _td_mem_usage["calls_today"] = 0


def get_global_live_quotes(force_refresh: bool = False, min_cache_sec: int = 90) -> dict:
    """
    Fetch paced batch quotes for major FX pairs + Spot Gold/Silver (XAU/USD, XAG/USD).
    Strictly paper-only; keeps TWELVE_DATA_API_KEY strictly server-side; enforces
    daily soft cap (default 720 / 800, reserving 80 credits) and falls back to
    keyless Yahoo Chart v8 (explicitly labeled DELAYED / COMEX proxy) when key is
    missing, backed off, rate-limited, or exhausted.
    """
    now_ts = time.time()
    eff_min_ttl = 60 if force_refresh else max(60, int(min_cache_sec))
    with _fx_lock:
        cached_data = _global_live_cache.get("data")
        cached_age = now_ts - float(_global_live_cache.get("fetched_at", 0.0))
        if cached_data and cached_age < eff_min_ttl:
            out = dict(cached_data)
            out["cached"] = True
            out["cache_age_sec"] = round(cached_age, 1)
            out.update(get_twelve_data_quota_status())
            return out

    symbols = list(GLOBAL_LIVE_SYMBOLS)
    raw_excl = str(__import__("os").getenv("TWELVE_DATA_EXCLUDE_SYMBOLS", "") or "")
    td_excluded = {s.strip().upper().replace("_", "/") for s in raw_excl.split(",") if s.strip()}
    td_symbols = [s for s in symbols if s not in td_excluded]
    fx_open, fx_session = is_session_active("EUR/USD")
    quotes_map: dict[str, dict] = {}
    used_td = False
    used_yf = False
    api_key = str(getattr(settings, "TWELVE_DATA_API_KEY", "") or "").strip()
    quota_before = get_twelve_data_quota_status()

    if api_key and td_symbols and not is_twelve_data_backed_off():
        if _increment_api_calls(len(td_symbols), soft_cap=quota_before["live_soft_cap"]):
            try:
                _wait_for_rate_limit()
                resp = requests.get(
                    "https://api.twelvedata.com/quote",
                    params={"symbol": ",".join(td_symbols), "apikey": api_key},
                    timeout=12,
                )
                if resp.status_code == 429:
                    _set_minute_backoff(65)
                    log.warning("[FOREX] Twelve Data /quote HTTP 429 — backing off 65s, falling back to Yahoo.")
                else:
                    resp.raise_for_status()
                    data = resp.json()
                    if isinstance(data, dict) and (data.get("code") == 429 or "run out of api credits" in str(data.get("message", "")).lower()):
                        _set_minute_backoff(65)
                        log.warning("[FOREX] Twelve Data /quote quota response — backing off 65s.")
                    elif isinstance(data, dict) and data.get("status") == "error" and "EUR/USD" not in data:
                        log.warning("[FOREX] Twelve Data /quote error: %s", _scrub_secret(data.get("message", "unknown")))
                    elif isinstance(data, dict):
                        for sym in symbols:
                            entry = data.get(sym) if sym in data else (data if len(symbols) == 1 else None)
                            parsed = _parse_td_quote_entry(sym, entry) if isinstance(entry, dict) else None
                            if parsed:
                                quotes_map[sym] = parsed
                                used_td = True
                                with _fx_lock:
                                    _rate_cache[sym] = {"rate": parsed["price"], "fetched_at": time.time()}
            except requests.RequestException as exc:
                log.warning("[FOREX] Twelve Data /quote request failed: %s", _scrub_secret(type(exc).__name__))
            except Exception as exc:
                log.warning("[FOREX] Twelve Data /quote parse error: %s", _scrub_secret(type(exc).__name__))

    missing = [s for s in symbols if s not in quotes_map]
    for sym in missing:
        yf_ticker = _GLOBAL_YF_MAP.get(sym)
        if not yf_ticker:
            continue
        parsed_yf = _fetch_yahoo_chart_v8_quote(sym, yf_ticker)
        if parsed_yf:
            quotes_map[sym] = parsed_yf
            used_yf = True

    ordered_quotes = [quotes_map[s] for s in symbols if s in quotes_map]
    if used_td and not used_yf:
        source = "TWELVE_DATA"
        freshness = "LIVE"
    elif used_td and used_yf:
        source = "MIXED"
        freshness = "LIVE"
    elif used_yf:
        source = "YAHOO_FALLBACK"
        freshness = "DELAYED"
    else:
        source = "UNAVAILABLE"
        freshness = "UNAVAILABLE"

    if not fx_open and freshness == "LIVE":
        freshness_note = "MARKET_CLOSED_LAST_SPOT"
    elif freshness == "DELAYED":
        freshness_note = "DELAYED_KEYLESS_FALLBACK"
    elif freshness == "LIVE":
        freshness_note = "LIVE_SPOT_PACED"
    else:
        freshness_note = "UPSTREAM_UNAVAILABLE"

    payload = {
        "quotes": ordered_quotes,
        "fx_majors": [q for q in ordered_quotes if q["kind"] == "FX"],
        "spot_metals": [q for q in ordered_quotes if q["kind"] == "METAL"],
        "source": source,
        "freshness": freshness,
        "freshness_note": freshness_note,
        "fx_market_open": bool(fx_open),
        "fx_session": fx_session,
        "cached": False,
        "cache_age_sec": 0.0,
        "cache_ttl_sec": eff_min_ttl,
        "paper_only": True,
        "as_of_utc": datetime.now(timezone.utc).isoformat(),
    }
    payload.update(get_twelve_data_quota_status())

    if ordered_quotes:
        with _fx_lock:
            _global_live_cache["data"] = dict(payload)
            _global_live_cache["fetched_at"] = time.time()

    return payload


def get_cached_forex_closes(min_bars: int = 30) -> dict[str, pd.Series]:
    """Return cached close series per FX pair (prefers 1day over 4h; zero network calls)."""
    out: dict[str, pd.Series] = {}
    chosen_iv: dict[str, str] = {}
    with _fx_lock:
        items = list((_ohlcv_cache or {}).items())
    for (pair, iv), entry in items:
        if iv not in ("1day", "1d", "4h") or not isinstance(entry, dict):
            continue
        df = entry.get("df")
        if df is None or getattr(df, "empty", True) or "close" not in df.columns:
            continue
        if len(df) < min_bars:
            continue
        prefer_new = (pair not in out) or (iv in ("1day", "1d") and chosen_iv.get(pair) == "4h")
        if prefer_new:
            ser = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
            out[str(pair).upper()] = pd.to_numeric(ser, errors="coerce").dropna()
            chosen_iv[pair] = iv
    return out
