"""Historical Data Quality Validator, Verified Timeframe Resampler & Independent Loader.

Reuses `agents.data_ingestion.data_quality_envelope.evaluate_ohlcv_quality_envelope`
and adds:
  - Strict OHLC geometry validation and invalid-volume flagging
  - UTC internal / IST presentation normalization
  - Verified bucket-complete lower-to-higher timeframe aggregation (`1h -> 4h` etc.)
  - Explicit NSE `4h` rejection (`TIMEFRAME_UNAVAILABLE`) — never silently substitutes `1h`
  - Paginated / cached backtest bar ingestion (Binance Spot + Yahoo Chart v8 up to 730d 1h)
  - Canonical SHA-256 `data_hash` for exact backtest reproducibility
  - Independent bounded Risk X-Ray basket loader (decoupled from frontend tab visits)

Missing OI, volume, or funding data stays `None` / `NaN` / `UNAVAILABLE` (never `0`).
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
SUPPORTED_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")
_INTERVAL_SECONDS: Dict[str, int] = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800,
}
_PANDAS_RULES = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1D",
    "1w": "1W-FRI",
}

_BINANCE_MIRRORS = ("https://data-api.binance.vision", "https://api.binance.com")
_YAHOO_MIRRORS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")

_RISK_XRAY_BASKETS: Dict[str, List[Tuple[str, str]]] = {
    "FOREX": [
        ("EUR/USD", "EURUSD=X"),
        ("GBP/USD", "GBPUSD=X"),
        ("USD/JPY", "USDJPY=X"),
        ("AUD/USD", "AUDUSD=X"),
        ("USD/CAD", "USDCAD=X"),
    ],
    "CRYPTO": [
        ("BTCUSDT", "BTCUSDT"),
        ("ETHUSDT", "ETHUSDT"),
        ("SOLUSDT", "SOLUSDT"),
        ("BNBUSDT", "BNBUSDT"),
    ],
    "COMMODITY": [
        ("GOLD", "GC=F"),
        ("SILVER", "SI=F"),
        ("CRUDEOIL", "CL=F"),
        ("BRENT", "BZ=F"),
        ("NATURALGAS", "NG=F"),
    ],
}
_RISK_XRAY_CACHE: Dict[str, Dict[str, Any]] = {}
_RISK_XRAY_LOCKS: Dict[str, threading.Lock] = {}
_RISK_XRAY_META_LOCK = threading.Lock()


def compute_bars_hash(bars: Dict[str, List[Any]]) -> str:
    """Compute canonical SHA-256 digest of OHLCV arrays for exact run reproducibility."""
    h = hashlib.sha256()
    ts = bars.get("t") or []
    o = bars.get("o") or []
    hi = bars.get("h") or []
    lo = bars.get("l") or []
    c = bars.get("c") or []
    v = bars.get("v") or []
    for ti, oi, hii, loi, ci, vi in zip(ts, o, hi, lo, c, v):
        t_str = ti.isoformat() if hasattr(ti, "isoformat") else str(ti)
        v_str = "nan" if (vi is None or vi != vi) else f"{float(vi):.6f}"
        h.update(f"{t_str}|{float(oi):.8f}|{float(hii):.8f}|{float(loi):.8f}|{float(ci):.8f}|{v_str}\n".encode("ascii"))
    return h.hexdigest()[:16]


def validate_historical_ohlcv(
    df: Optional[pd.DataFrame],
    *,
    symbol: str,
    timeframe: str = "1h",
    source: str = "unknown",
    open_interest_available: bool = False,
    funding_available: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Validate OHLCV integrity, ordering, duplicates, volume, and missing derivatives."""
    _, env_obj = evaluate_ohlcv_quality_envelope(
        df,
        symbol=symbol,
        timeframe=timeframe,
        source=source,
        now_utc=now_utc,
    )
    env = env_obj.to_dict()

    ohlc_violations = 0
    invalid_volume_rows = 0
    if df is not None and not df.empty:
        cols = {c.lower(): c for c in df.columns}
        if all(k in cols for k in ("open", "high", "low", "close")):
            o = pd.to_numeric(df[cols["open"]], errors="coerce")
            h = pd.to_numeric(df[cols["high"]], errors="coerce")
            l = pd.to_numeric(df[cols["low"]], errors="coerce")
            c = pd.to_numeric(df[cols["close"]], errors="coerce")
            bad = (
                o.isna() | h.isna() | l.isna() | c.isna()
                | (o <= 0) | (h <= 0) | (l <= 0) | (c <= 0)
                | (h < pd.concat([o, c], axis=1).max(axis=1))
                | (l > pd.concat([o, c], axis=1).min(axis=1))
                | (h < l)
            )
            ohlc_violations = int(bad.sum())
        if "volume" in cols:
            v = pd.to_numeric(df[cols["volume"]], errors="coerce")
            invalid_volume_rows = int((v.isna() | (v < 0)).sum())

    ist_last = None
    if env.get("exchange_timestamp"):
        try:
            dt_u = datetime.fromisoformat(str(env["exchange_timestamp"]).replace("Z", "+00:00"))
            ist_last = dt_u.astimezone(_IST).isoformat()
        except Exception:
            ist_last = None

    env.update({
        "ohlc_violations": ohlc_violations,
        "invalid_volume_rows": invalid_volume_rows,
        "exchange_timestamp_ist": ist_last,
        "open_interest_status": "AVAILABLE" if open_interest_available else "UNAVAILABLE",
        "funding_status": "AVAILABLE" if funding_available else "UNAVAILABLE",
        "data_quality_tag": (
            "POOR_DATA_QUALITY"
            if (not env["available"] or ohlc_violations > 0 or env["quality_pct"] < 80.0)
            else "OK"
        ),
    })
    return env


def aggregate_ohlcv_timeframe(
    df: pd.DataFrame,
    target_tf: str,
    *,
    source_tf: Optional[str] = None,
    require_complete_buckets: bool = False,
    drop_forming: bool = False,
    now_utc: Optional[datetime] = None,
) -> pd.DataFrame:
    """
    Aggregate validated lower-timeframe OHLCV DataFrame to higher timeframe in UTC.
    Preserves NaN/missing volumes honestly instead of fabricating values.

    When `require_complete_buckets=True` and `source_tf` is provided (e.g. `1h` -> `4h`),
    only buckets containing the full expected count of completed child bars are kept.
    """
    tf = str(target_tf or "").strip().lower()
    if tf not in _PANDAS_RULES:
        raise ValueError(f"Unsupported timeframe '{target_tf}'. Allowed: {', '.join(SUPPORTED_TIMEFRAMES)}")
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    cols = {c.lower(): c for c in df.columns}
    work = pd.DataFrame({
        "timestamp": pd.to_datetime(df[cols["timestamp"]], errors="coerce", utc=True),
        "open": pd.to_numeric(df[cols["open"]], errors="coerce"),
        "high": pd.to_numeric(df[cols["high"]], errors="coerce"),
        "low": pd.to_numeric(df[cols["low"]], errors="coerce"),
        "close": pd.to_numeric(df[cols["close"]], errors="coerce"),
        "volume": pd.to_numeric(df[cols["volume"]], errors="coerce") if "volume" in cols else pd.Series([float("nan")] * len(df)),
    }).dropna(subset=["timestamp", "open", "high", "low", "close"]).sort_values("timestamp").drop_duplicates(subset=["timestamp"])

    if work.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    rule = _PANDAS_RULES[tf]
    resampler = work.set_index("timestamp").resample(rule, label="left", closed="left")
    agg = resampler.agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": lambda s: s.sum() if s.notna().any() else float("nan"),
    })
    counts = resampler["close"].count()
    agg = agg.dropna(subset=["open", "high", "low", "close"])

    if require_complete_buckets and source_tf:
        src_sec = _INTERVAL_SECONDS.get(str(source_tf).strip().lower(), 0)
        tgt_sec = _INTERVAL_SECONDS.get(tf, 0)
        if src_sec > 0 and tgt_sec > src_sec and tgt_sec % src_sec == 0:
            expected_n = tgt_sec // src_sec
            keep_idx = counts.reindex(agg.index).fillna(0) >= expected_n
            agg = agg.loc[keep_idx]

    res = agg.reset_index()
    if drop_forming and not res.empty:
        dur = _INTERVAL_SECONDS.get(tf, 0)
        if dur > 0:
            ref = now_utc or datetime.now(timezone.utc)
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
            res = res.loc[(res["timestamp"] + timedelta(seconds=dur)) <= ref].reset_index(drop=True)
    return res


def bars_dict_to_df(bars: Dict[str, List[Any]]) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": bars.get("t") or [],
        "open": bars.get("o") or [],
        "high": bars.get("h") or [],
        "low": bars.get("l") or [],
        "close": bars.get("c") or [],
        "volume": bars.get("v") or [],
    })


def df_to_bars_dict(df: pd.DataFrame) -> Dict[str, List[Any]]:
    if df is None or df.empty:
        return {"t": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    ts_list = [
        t.to_pydatetime().astimezone(timezone.utc) if hasattr(t, "to_pydatetime") else t
        for t in pd.to_datetime(df["timestamp"], utc=True)
    ]
    return {
        "t": ts_list,
        "o": [float(x) for x in df["open"].tolist()],
        "h": [float(x) for x in df["high"].tolist()],
        "l": [float(x) for x in df["low"].tolist()],
        "c": [float(x) for x in df["close"].tolist()],
        "v": [float("nan") if pd.isna(x) else float(x) for x in df["volume"].tolist()],
    }


def _try_load_ohlcv_cache(symbol: str, tf: str, max_age_sec: float = 900.0) -> Optional[pd.DataFrame]:
    try:
        from db.ohlcv_cache import get_latest_timestamp, read_cached_ohlcv
        latest = get_latest_timestamp(symbol, tf)
        if latest is None:
            return None
        latest_u = latest.replace(tzinfo=timezone.utc) if latest.tzinfo is None else latest.astimezone(timezone.utc)
        if (datetime.now(timezone.utc) - latest_u).total_seconds() > max_age_sec:
            return None
        df = read_cached_ohlcv(symbol, tf)
        if df is None or df.empty:
            return None
        return df
    except Exception:
        return None


def _try_save_ohlcv_cache(symbol: str, tf: str, df: pd.DataFrame, source: str) -> None:
    if df is None or df.empty:
        return
    try:
        # Preserve NaN honesty: skip caching if any volume cell is NaN (upsert_ohlcv coerces NaN->0.0)
        if "volume" in df.columns and df["volume"].isna().any():
            return
        from db.ohlcv_cache import upsert_ohlcv
        upsert_ohlcv(symbol, tf, df, source=source)
    except Exception:
        # Low-IL Windows ACLs or read-only DB must never crash read-only research
        pass


def fetch_binance_bars(symbol: str, interval: str = "1h", limit: int = 500, timeout_sec: float = 12.0) -> Optional[Dict[str, List[Any]]]:
    """Paginated Binance Spot completed klines (supports >1000 bars natively)."""
    import httpx

    target = max(60, int(limit or 500))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for base in _BINANCE_MIRRORS:
        try:
            collected: List[List[Any]] = []
            end_time: Optional[int] = None
            seen_ts: set[int] = set()
            while len(collected) < target:
                batch_lim = min(1000, target - len(collected))
                params: Dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": batch_lim}
                if end_time is not None:
                    params["endTime"] = end_time
                r = httpx.get(f"{base}/api/v3/klines", params=params, timeout=timeout_sec)
                if r.status_code != 200:
                    break
                rows = r.json()
                if not isinstance(rows, list) or not rows:
                    break
                closed_rows = [x for x in rows if int(x[6]) < now_ms] if len(rows[0]) > 6 else rows
                new_rows = [x for x in closed_rows if int(x[0]) not in seen_ts]
                if not new_rows:
                    break
                for x in new_rows:
                    seen_ts.add(int(x[0]))
                collected = new_rows + collected
                oldest_open = int(rows[0][0])
                if end_time is not None and oldest_open >= end_time:
                    break
                end_time = oldest_open - 1
                if len(rows) < batch_lim:
                    break
            if len(collected) >= 60:
                collected.sort(key=lambda x: int(x[0]))
                collected = collected[-target:]
                return {
                    "t": [datetime.fromtimestamp(int(x[0]) / 1000.0, tz=timezone.utc) for x in collected],
                    "o": [float(x[1]) for x in collected],
                    "h": [float(x[2]) for x in collected],
                    "l": [float(x[3]) for x in collected],
                    "c": [float(x[4]) for x in collected],
                    "v": [float(x[5]) for x in collected],
                }
        except Exception:
            continue
    return None


def fetch_yahoo_chart_bars(
    symbol: str,
    range_str: str = "2y",
    interval: str = "1d",
    max_bars: Optional[int] = None,
    timeout_sec: float = 12.0,
) -> Optional[Dict[str, List[Any]]]:
    """Keyless Yahoo Chart v8 fetcher (preserves missing volume as NaN, drops forming tail)."""
    import httpx

    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.1"}
    dur = _INTERVAL_SECONDS.get(interval, 0)
    now_utc = datetime.now(timezone.utc)
    for base in _YAHOO_MIRRORS:
        try:
            r = httpx.get(
                f"{base}/v8/finance/chart/{symbol}",
                params={"range": range_str, "interval": interval},
                headers=headers,
                timeout=timeout_sec,
            )
            if r.status_code != 200:
                continue
            res = (r.json().get("chart") or {}).get("result") or []
            if not res:
                continue
            ts_raw = res[0].get("timestamp") or []
            q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
            t, o, h, l, c, v = [], [], [], [], [], []
            for ti, oi, hi, li, ci, vi in zip(
                ts_raw, q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])
            ):
                if None in (ti, oi, hi, li, ci):
                    continue
                dt_u = datetime.fromtimestamp(int(ti), tz=timezone.utc)
                if dur > 0 and (dt_u + timedelta(seconds=dur)) > now_utc:
                    continue
                t.append(dt_u)
                o.append(float(oi)); h.append(float(hi)); l.append(float(li)); c.append(float(ci))
                v.append(float("nan") if vi is None else float(vi))
            if max_bars and len(c) > max_bars:
                t, o, h, l, c, v = t[-max_bars:], o[-max_bars:], h[-max_bars:], l[-max_bars:], c[-max_bars:], v[-max_bars:]
            if len(c) >= 60:
                return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
        except Exception:
            continue
    return None


def fetch_historical_bars_for_backtest(
    *,
    symbol: str,
    market: str,
    requested_tf: str,
    target_bars: int = 800,
    max_bars: int = 5000,
    binance_fetcher=None,
    yahoo_fetcher=None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Authoritative historical bar loader for Backtest Lab & Symbol Modal.

    Guarantees:
      - Never silently replaces requested `4h` with `1h`.
      - Non-Crypto `4h` fetches Yahoo `1h` (up to `730d`) and aggregates strictly complete
        4-bar UTC buckets (`require_complete_buckets=True`).
      - NSE Equity `4h` returns explicit `TIMEFRAME_UNAVAILABLE` (09:15-15:30 IST = 6.25h/day
        cannot form two complete 4h buckets without synthetic padding).
      - Preserves missing volume as NaN (never fabricates 0).
    """
    mkt = str(market or "CRYPTO").strip().upper()
    tf = str(requested_tf or "1h").strip().lower()
    if tf not in ("15m", "1h", "4h", "1d"):
        return {
            "status": "TIMEFRAME_UNAVAILABLE",
            "market": mkt,
            "symbol": symbol,
            "requested_timeframe": tf,
            "effective_timeframe": None,
            "aggregation_applied": False,
            "source": "NONE",
            "message": f"Unsupported timeframe '{tf}'. Allowed: 15m, 1h, 4h, 1d.",
        }

    cap = max(60, min(int(max_bars), int(target_bars or 800)))
    sym_raw = str(symbol or "").strip().upper()
    b_fn = binance_fetcher or fetch_binance_bars
    y_fn = yahoo_fetcher or fetch_yahoo_chart_bars

    # Strict NSE 4h policy (zero partial-bucket fabrication)
    if mkt in ("NSE_EQUITY", "NSE", "INDEX_FUTURES") and tf == "4h":
        return {
            "status": "TIMEFRAME_UNAVAILABLE",
            "market": mkt,
            "symbol": sym_raw,
            "requested_timeframe": "4h",
            "effective_timeframe": None,
            "aggregation_applied": False,
            "source": "YAHOO_CHART_V8",
            "message": "NSE equity session (09:15–15:30 IST, 6.25h) cannot form complete 4h candles without partial buckets. Use 1h or 1d.",
        }

    bars_data: Optional[Dict[str, List[Any]]] = None
    source = "UNKNOWN"
    resolved_sym = sym_raw
    effective_tf = tf
    aggregation_applied = False
    dropped_incomplete_buckets = 0
    timezone_basis = "UTC"

    if mkt == "CRYPTO":
        resolved_sym = sym_raw.replace("/", "")
        if not resolved_sym.endswith("USDT"):
            resolved_sym = f"{resolved_sym}USDT"
        source = "BINANCE_SPOT"
        if use_cache:
            c_df = _try_load_ohlcv_cache(resolved_sym, tf, max_age_sec=900.0 if tf != "1d" else 21600.0)
            if c_df is not None and len(c_df) >= cap:
                bars_data = df_to_bars_dict(c_df.tail(cap))
                source = "BINANCE_SPOT_CACHE"
        if bars_data is None:
            bars_data = b_fn(resolved_sym, tf, cap)
            if bars_data and use_cache:
                _try_save_ohlcv_cache(resolved_sym, tf, bars_dict_to_df(bars_data), "BINANCE_SPOT")
    else:
        if mkt == "FOREX":
            clean_fx = sym_raw.replace("/", "").replace("_", "")
            resolved_sym = clean_fx if clean_fx.endswith("=X") else f"{clean_fx}=X"
        elif mkt == "COMMODITY":
            comm_map = {
                "GOLD": "GC=F", "XAU/USD": "GC=F", "XAUUSD": "GC=F",
                "SILVER": "SI=F", "XAG/USD": "SI=F", "XAGUSD": "SI=F",
                "CRUDEOIL": "CL=F", "WTI": "CL=F", "BRENT": "BZ=F",
                "NATURALGAS": "NG=F", "COPPER": "HG=F",
            }
            resolved_sym = comm_map.get(sym_raw, sym_raw)
        else:
            resolved_sym = sym_raw if sym_raw.endswith((".NS", ".BO")) or sym_raw.startswith("^") else f"{sym_raw}.NS"
            timezone_basis = "UTC (NSE exchange session IST)"

        source = "YAHOO_CHART_V8"
        if tf == "4h":
            # Fetch 1h (up to Yahoo's 730d max window) and aggregate strictly complete 4-bar UTC buckets
            raw_limit = min(max_bars * 4, cap * 4 + 48)
            raw_1h = y_fn(resolved_sym, "730d" if cap > 300 else "60d", "1h", raw_limit)
            if not raw_1h or len(raw_1h.get("c") or []) < 24:
                return {
                    "status": "TIMEFRAME_UNAVAILABLE",
                    "market": mkt,
                    "symbol": resolved_sym,
                    "requested_timeframe": "4h",
                    "effective_timeframe": None,
                    "aggregation_applied": False,
                    "source": source,
                    "message": f"Cannot build verified 4h candles for {resolved_sym}: insufficient source 1h bars.",
                }
            df_1h = bars_dict_to_df(raw_1h)
            df_all = aggregate_ohlcv_timeframe(df_1h, "4h", source_tf="1h", require_complete_buckets=False, drop_forming=True)
            df_4h = aggregate_ohlcv_timeframe(df_1h, "4h", source_tf="1h", require_complete_buckets=True, drop_forming=True)
            dropped_incomplete_buckets = max(0, len(df_all) - len(df_4h))
            if len(df_4h) < 60:
                return {
                    "status": "TIMEFRAME_UNAVAILABLE",
                    "market": mkt,
                    "symbol": resolved_sym,
                    "requested_timeframe": "4h",
                    "effective_timeframe": None,
                    "aggregation_applied": True,
                    "dropped_incomplete_buckets": dropped_incomplete_buckets,
                    "source": source,
                    "message": f"Only {len(df_4h)} complete 4h candles could be aggregated for {resolved_sym} (need >= 60). Try 1h or 1d.",
                }
            bars_data = df_to_bars_dict(df_4h.tail(cap))
            aggregation_applied = True
            effective_tf = "4h"
            source = "YAHOO_CHART_V8_AGG_1H_TO_4H"
        else:
            if tf == "1d":
                rng = "10y" if cap > 1200 else ("5y" if cap > 500 else "2y")
            elif tf == "15m":
                rng = "60d" if cap > 600 else "1mo"
            else:
                rng = "730d" if cap > 600 else "60d"
            bars_data = y_fn(resolved_sym, rng, tf, cap)

    if not bars_data or len(bars_data.get("c") or []) < 60:
        return {
            "status": "DATA_UNAVAILABLE",
            "market": mkt,
            "symbol": resolved_sym,
            "requested_timeframe": tf,
            "effective_timeframe": effective_tf if bars_data else None,
            "aggregation_applied": aggregation_applied,
            "source": source,
            "message": f"Insufficient real historical bars for {resolved_sym} ({tf}) from {source} (need >= 60 bars).",
        }

    df_val = bars_dict_to_df(bars_data)
    dq = validate_historical_ohlcv(df_val, symbol=resolved_sym, timeframe=effective_tf, source=source)
    status = "POOR_DATA_QUALITY" if dq.get("data_quality_tag") == "POOR_DATA_QUALITY" else "OK"

    return {
        "status": status,
        "market": mkt,
        "symbol": resolved_sym,
        "requested_timeframe": tf,
        "effective_timeframe": effective_tf,
        "aggregation_applied": aggregation_applied,
        "dropped_incomplete_buckets": dropped_incomplete_buckets,
        "timezone_basis": timezone_basis,
        "source": source,
        "bars": bars_data,
        "bars_loaded": len(bars_data["c"]),
        "data_hash": compute_bars_hash(bars_data),
        "data_quality": {
            "quality_pct": dq.get("quality_pct"),
            "data_quality_tag": dq.get("data_quality_tag"),
            "ohlc_violations": dq.get("ohlc_violations"),
            "invalid_volume_rows": dq.get("invalid_volume_rows"),
            "duplicate_count": dq.get("duplicate_count"),
            "missing_bars_estimate": dq.get("missing_bars_estimate"),
            "open_interest_status": dq.get("open_interest_status"),
            "funding_status": dq.get("funding_status"),
            "exchange_timestamp_ist": dq.get("exchange_timestamp_ist"),
        },
    }


def load_basket_closes_for_risk_xray(
    market: str,
    *,
    min_bars: int = 20,
    max_age_sec: float = 900.0,
    allow_fetch: bool = True,
    allow_stale: bool = False,
    timeout_sec: float = 6.0,
) -> Dict[str, Any]:
    """
    Independent historical basket loader for `/api/analytics/risk-xray`.
    Decoupled from whether the user previously visited Forex/Crypto/Commodity tabs.

    Returns explicit freshness metadata: `FRESH` | `STALE_DATA` | `DATA_NOT_WARM` | `DATA_UNAVAILABLE`.
    """
    mkt = str(market or "FOREX").strip().upper()
    now_ts = time.time()
    with _RISK_XRAY_META_LOCK:
        lock = _RISK_XRAY_LOCKS.setdefault(mkt, threading.Lock())

    with lock:
        cached = _RISK_XRAY_CACHE.get(mkt)
        if cached:
            age = now_ts - float(cached.get("fetched_at_ts", 0.0))
            if age <= max_age_sec and len(cached.get("closes_map") or {}) >= 2:
                return {**cached, "age_seconds": round(age, 1), "freshness_status": "FRESH"}
            if not allow_fetch:
                if allow_stale and len(cached.get("closes_map") or {}) >= 2:
                    return {**cached, "age_seconds": round(age, 1), "freshness_status": "STALE_DATA"}
                return {
                    "closes_map": {},
                    "missing_symbols": [s for s, _ in _RISK_XRAY_BASKETS.get(mkt, [])],
                    "source": "NONE",
                    "last_updated": cached.get("last_updated"),
                    "age_seconds": round(age, 1),
                    "freshness_status": "STALE_DATA" if cached else "DATA_NOT_WARM",
                    "sample_count": 0,
                }

        # 1. Try existing in-memory module caches (instant, zero network)
        closes_map: Dict[str, pd.Series] = {}
        source_parts: set[str] = set()
        if mkt == "FOREX":
            try:
                from agents.data_ingestion.forex_fetcher import get_cached_forex_closes
                fx_c = get_cached_forex_closes(min_bars=min_bars)
                if fx_c:
                    closes_map.update(fx_c)
                    source_parts.add("FOREX_CACHE")
            except Exception as exc:
                logger.debug("[RiskXRayLoader] Forex cache read skipped: %s", exc)
        elif mkt == "COMMODITY":
            try:
                from agents.data_ingestion.commodity_fetcher import _comm_cache
                for _, entry in list((_comm_cache or {}).items()):
                    if isinstance(entry, dict) and "frames" in entry:
                        for sym, tf_map in (entry.get("frames") or {}).items():
                            df = (tf_map or {}).get("1d") or (tf_map or {}).get("4h")
                            if df is not None and not getattr(df, "empty", True) and "close" in df.columns:
                                ser = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
                                closes_map[str(sym).upper()] = pd.to_numeric(ser, errors="coerce").dropna()
                                source_parts.add("COMMODITY_CACHE")
            except Exception as exc:
                logger.debug("[RiskXRayLoader] Commodity cache read skipped: %s", exc)
        elif mkt == "CRYPTO":
            try:
                from agents.data_ingestion.binance_fetcher import _kline_cache
                for k, entry in list((_kline_cache or {}).items()):
                    if isinstance(k, tuple) and len(k) >= 2 and str(k[1]).lower() in ("1d", "4h", "1h"):
                        df = entry.get("df") if isinstance(entry, dict) else entry
                        if isinstance(df, pd.DataFrame) and not df.empty and "close" in df.columns:
                            sym = str(k[0]).upper()
                            if sym not in closes_map:
                                ser = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
                                closes_map[sym] = pd.to_numeric(ser, errors="coerce").dropna()
                                source_parts.add("BINANCE_CACHE")
            except Exception as exc:
                logger.debug("[RiskXRayLoader] Crypto cache read skipped: %s", exc)

        # 2. On-demand bounded fetch if tab cache was cold
        basket = _RISK_XRAY_BASKETS.get(mkt, [])
        if len(closes_map) < 2 and allow_fetch and basket:
            per_req_timeout = min(4.0, max(2.0, timeout_sec))

            def _fetch_one(pair: Tuple[str, str]) -> Tuple[str, Optional[pd.Series]]:
                label, ticker = pair
                if mkt == "CRYPTO":
                    b = fetch_binance_bars(ticker, "1d", 120, timeout_sec=per_req_timeout)
                    src_name = "BINANCE_SPOT"
                else:
                    b = fetch_yahoo_chart_bars(ticker, "6mo", "1d", 120, timeout_sec=per_req_timeout)
                    src_name = "YAHOO_CHART_V8"
                if b and len(b.get("c") or []) >= min_bars:
                    idx = pd.to_datetime(b["t"], utc=True)
                    ser = pd.Series([float(x) for x in b["c"]], index=idx, name=label)
                    source_parts.add(src_name)
                    return label, ser
                return label, None

            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_fetch_one, p) for p in basket]
                for fut in as_completed(futs, timeout=max(timeout_sec, 4.0) + 1.5):
                    try:
                        label, ser = fut.result(timeout=0.5)
                        if ser is not None:
                            closes_map[label] = ser
                    except Exception:
                        continue

        missing = [lbl for lbl, _ in basket if lbl not in closes_map]
        now_iso = datetime.now(timezone.utc).isoformat()
        if len(closes_map) >= 2:
            sample_cnt = min(len(s) for s in closes_map.values())
            payload = {
                "closes_map": closes_map,
                "missing_symbols": missing,
                "source": "+".join(sorted(source_parts)) or "CACHE",
                "last_updated": now_iso,
                "fetched_at_ts": time.time(),
                "age_seconds": 0.0,
                "freshness_status": "FRESH",
                "sample_count": int(sample_cnt),
            }
            _RISK_XRAY_CACHE[mkt] = payload
            return payload

        if allow_stale and cached and len(cached.get("closes_map") or {}) >= 2:
            age = time.time() - float(cached.get("fetched_at_ts", 0.0))
            return {**cached, "age_seconds": round(age, 1), "freshness_status": "STALE_DATA"}

        return {
            "closes_map": closes_map,
            "missing_symbols": missing,
            "source": "+".join(sorted(source_parts)) or "NONE",
            "last_updated": now_iso,
            "age_seconds": None,
            "freshness_status": "DATA_UNAVAILABLE" if allow_fetch else "DATA_NOT_WARM",
            "sample_count": 0,
        }
