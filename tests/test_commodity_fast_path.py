"""Offline unit tests for commodity single-TF fast path, single-flight coalescing, and Yahoo range fix."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from agents.data_ingestion import binance_http, commodity_fetcher as cf
from server import app


def _make_df(n: int, start_price: float, step_min: int, end_utc: datetime, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    closes = start_price + np.cumsum(rng.normal(0.0, 1.0, size=n))
    opens = np.concatenate([[start_price], closes[:-1]])
    highs = np.maximum(opens, closes) + 1.0
    lows = np.minimum(opens, closes) - 1.0
    ts = [end_utc - timedelta(minutes=step_min * (n - 1 - i)) for i in range(n)]
    return pd.DataFrame({
        "timestamp": pd.to_datetime(ts, utc=True),
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": np.full(n, 100.0),
    })


def _make_bn_klines(n: int, start_price: float, step_ms: int, end_ms: int):
    rows = []
    for i in range(n):
        open_ms = end_ms - step_ms * (n - i)
        close_ms = open_ms + step_ms - 1
        px = start_price + i * 0.25
        rows.append([open_ms, str(px), str(px + 0.5), str(px - 0.5), str(px + 0.1), "50.0", close_ms])
    return rows


def test_single_ohlcv_makes_one_binance_call_no_dxy_no_extra_tfs(monkeypatch):
    cf.reset_commodity_cache()
    binance_http.reset_binance_geo_cooldown()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    bn_calls = []
    yf_calls = []

    def _bn(path_and_query, **kwargs):
        bn_calls.append(path_and_query)
        return _make_bn_klines(160, 3550.0, 3_600_000, now_ms)

    def _yf(ticker, interval, period):
        yf_calls.append((ticker, interval, period))
        raise AssertionError(f"Unexpected Yahoo call: {ticker} {interval} {period}")

    monkeypatch.setattr(binance_http, "fetch_binance_futures_json", _bn)
    monkeypatch.setattr(cf, "_default_yf_downloader", _yf)

    res1 = cf.fetch_commodity_single_ohlcv("GOLD", "1h", limit=160, source_mode="auto")
    assert res1["source"] == cf.BINANCE_SOURCE
    assert res1["cache_hit"] is False
    assert len(res1["df"]) == 160
    assert len(bn_calls) == 1
    assert "symbol=XAUUSDT&interval=1h&limit=160" in bn_calls[0]
    assert yf_calls == []

    # Second call hits per-(mode, sym, iv) cache with zero extra HTTP calls
    res2 = cf.fetch_commodity_single_ohlcv("GOLD", "1h", limit=160, source_mode="auto")
    assert res2["source"] == cf.BINANCE_SOURCE
    assert res2["cache_hit"] is True
    assert len(bn_calls) == 1
    assert yf_calls == []
    cf.reset_commodity_cache()


def test_single_ohlcv_reuses_fresh_mode_cache_and_force_refresh(monkeypatch):
    cf.reset_commodity_cache()
    binance_http.reset_binance_geo_cooldown()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    now_utc = datetime.now(timezone.utc)
    bn_calls = []
    yf_calls = []

    def _bn(path_and_query, **kwargs):
        bn_calls.append(path_and_query)
        step = 86_400_000 if "interval=1d" in path_and_query else (
            14_400_000 if "interval=4h" in path_and_query else (
                3_600_000 if "interval=1h" in path_and_query else 900_000
            )
        )
        return _make_bn_klines(200, 3550.0, step, now_ms)

    def _yf(ticker, interval, period):
        yf_calls.append((ticker, interval, period))
        return _make_df(40, 102.0, 1440, now_utc)

    monkeypatch.setattr(binance_http, "fetch_binance_futures_json", _bn)
    monkeypatch.setattr(cf, "_default_yf_downloader", _yf)

    full = cf.fetch_commodity_frames(["GOLD"], source_mode="auto")
    assert full["sources"]["GOLD"] == cf.BINANCE_SOURCE
    assert len(bn_calls) == 4
    assert yf_calls == [("DX-Y.NYB", "1d", "6mo")]

    bn_calls.clear()
    yf_calls.clear()

    single = cf.fetch_commodity_single_ohlcv("GOLD", "1h", limit=160, source_mode="auto")
    assert single["cache_hit"] is True
    assert single["source"] == cf.BINANCE_SOURCE
    assert len(single["df"]) == 160
    assert bn_calls == []
    assert yf_calls == []

    # force_refresh bypasses _MODE_CACHES and makes exactly 1 Binance call
    forced = cf.fetch_commodity_single_ohlcv("GOLD", "1h", limit=160, source_mode="auto", force_refresh=True)
    assert forced["cache_hit"] is False
    assert forced["source"] == cf.BINANCE_SOURCE
    assert len(bn_calls) == 1
    assert yf_calls == []
    cf.reset_commodity_cache()


def test_single_flight_coalescing_frames_and_single_ohlcv(monkeypatch):
    cf.reset_commodity_cache()
    binance_http.reset_binance_geo_cooldown()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    now_utc = datetime.now(timezone.utc)
    lock = threading.Lock()
    bn_calls = []
    yf_calls = []

    def _bn(path_and_query, **kwargs):
        with lock:
            bn_calls.append(path_and_query)
        time.sleep(0.08)
        step = 86_400_000 if "interval=1d" in path_and_query else (
            14_400_000 if "interval=4h" in path_and_query else (
                3_600_000 if "interval=1h" in path_and_query else 900_000
            )
        )
        return _make_bn_klines(160, 3550.0, step, now_ms)

    def _yf(ticker, interval, period):
        with lock:
            yf_calls.append((ticker, interval, period))
        time.sleep(0.04)
        return _make_df(40, 102.0, 1440, now_utc)

    monkeypatch.setattr(binance_http, "fetch_binance_futures_json", _bn)
    monkeypatch.setattr(cf, "_default_yf_downloader", _yf)

    # 1. Four concurrent fetch_commodity_frames(["GOLD", "SILVER"]) coalesce to 1 full fetch (8 BN + 1 DXY)
    bar_frames = threading.Barrier(4)

    def _call_frames(_):
        bar_frames.wait(timeout=5)
        return cf.fetch_commodity_frames(["GOLD", "SILVER"], source_mode="auto")

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_call_frames, range(4)))

    assert len(bn_calls) == 8
    assert yf_calls == [("DX-Y.NYB", "1d", "6mo")]
    assert sum(1 for r in results if not r["cache_hit"]) == 1
    assert sum(1 for r in results if r["cache_hit"]) == 3

    # 2. Four concurrent fetch_commodity_single_ohlcv("COPPER", "1h") coalesce to 1 Binance call
    bn_calls.clear()
    yf_calls.clear()
    bar_single = threading.Barrier(4)

    def _call_single(_):
        bar_single.wait(timeout=5)
        return cf.fetch_commodity_single_ohlcv("COPPER", "1h", limit=160, source_mode="auto")

    with ThreadPoolExecutor(max_workers=4) as ex:
        s_results = list(ex.map(_call_single, range(4)))

    assert len(bn_calls) == 1
    assert yf_calls == []
    assert sum(1 for r in s_results if not r["cache_hit"]) == 1
    assert sum(1 for r in s_results if r["cache_hit"]) == 3
    cf.reset_commodity_cache()


def test_single_ohlcv_auto_fallback_and_strict_single_source_discipline():
    cf.reset_commodity_cache()
    now_utc = datetime.now(timezone.utc)
    yf_calls = []
    bn_calls = []

    def _yf(ticker, interval, period):
        yf_calls.append((ticker, interval, period))
        step = {"1d": 1440, "1h": 60, "15m": 15}.get(interval, 60)
        return _make_df(40, 3550.0, step, now_utc, seed=13)

    def _bn_empty(url, timeout):
        bn_calls.append(url)
        return []

    # 1. auto falls back cleanly to Yahoo for ONLY requested TF (15m, 7d), no DX-Y.NYB
    r_fb = cf.fetch_commodity_single_ohlcv(
        "GOLD", "15m", limit=120, source_mode="auto", yf_downloader=_yf, binance_fetcher=_bn_empty
    )
    assert r_fb["source"] == cf.YFINANCE_SOURCE
    assert not r_fb["df"].empty
    assert len(bn_calls) == 1
    assert yf_calls == [("GC=F", "15m", "7d")]

    # 2. yfinance 4h resamples from 1h only (1 Yahoo call, 0 Binance calls)
    bn_calls.clear()
    yf_calls.clear()
    r_4h = cf.fetch_commodity_single_ohlcv(
        "GOLD", "4h", limit=50, source_mode="yfinance", yf_downloader=_yf, binance_fetcher=_bn_empty
    )
    assert r_4h["source"] == cf.YFINANCE_SOURCE
    assert not r_4h["df"].empty
    assert bn_calls == []
    assert yf_calls == [("GC=F", "1h", "30d")]

    # 3. binance never falls back to Yahoo
    bn_calls.clear()
    yf_calls.clear()
    r_bn = cf.fetch_commodity_single_ohlcv(
        "GOLD", "1h", limit=160, source_mode="binance", yf_downloader=_yf, binance_fetcher=_bn_empty
    )
    assert r_bn["source"] == "UNAVAILABLE"
    assert r_bn["df"].empty
    assert len(bn_calls) == 1
    assert yf_calls == []
    cf.reset_commodity_cache()


def test_commodity_ohlcv_gold_route_uses_single_fast_path_contract(monkeypatch):
    now_utc = datetime.now(timezone.utc)
    sample_df = _make_df(40, 3580.0, 60, now_utc, seed=99)
    seen = []

    def _forbid_frames(*args, **kwargs):
        raise AssertionError("GET /api/commodity/ohlcv/{sym} must not call fetch_commodity_frames")

    def _fake_single(sym, interval="1h", *, limit=200, source_mode="auto", force_refresh=False):
        seen.append((sym, interval, limit, source_mode, force_refresh))
        if source_mode == "yfinance":
            return {"symbol": sym, "interval": interval, "df": sample_df, "source": cf.YFINANCE_SOURCE, "error": None, "source_mode": source_mode, "cache_hit": False}
        if sym == "SILVER":
            return {"symbol": sym, "interval": interval, "df": pd.DataFrame(), "source": "UNAVAILABLE", "error": "EMPTY", "source_mode": source_mode, "cache_hit": False}
        return {"symbol": sym, "interval": interval, "df": sample_df, "source": cf.BINANCE_SOURCE, "error": None, "source_mode": source_mode, "cache_hit": False}

    monkeypatch.setattr(cf, "fetch_commodity_frames", _forbid_frames)
    monkeypatch.setattr(cf, "fetch_commodity_single_ohlcv", _fake_single)

    client = TestClient(app)
    r = client.get("/api/commodity/ohlcv/GOLD?interval=1h&bars=160")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {
        "symbol", "interval", "candles", "count", "freshness",
        "source", "binance_symbol", "yahoo_ticker", "ws_stream", "paper_only",
    }
    assert body["symbol"] == "GOLD"
    assert body["interval"] == "1h"
    assert body["count"] == 40
    assert body["freshness"] == "CONNECTING"
    assert body["source"] == cf.BINANCE_SOURCE
    assert body["binance_symbol"] == "XAUUSDT"
    assert body["yahoo_ticker"] == "GC=F"
    assert body["ws_stream"] == "xauusdt@kline_1h"
    assert body["paper_only"] is True
    assert "no-store" in r.headers.get("cache-control", "").lower()
    assert seen[-1] == ("GOLD", "1h", 160, "auto", False)

    r_yf = client.get("/api/commodity/ohlcv/GOLD?interval=1day&bars=20&source=yfinance")
    assert r_yf.status_code == 200
    by = r_yf.json()
    assert by["interval"] == "1d"
    assert by["count"] == 20
    assert by["freshness"] == "DELAYED"
    assert by["source"] == cf.YFINANCE_SOURCE
    assert by["ws_stream"] is None
    assert "no-store" in r_yf.headers.get("cache-control", "").lower()

    r_empty = client.get("/api/commodity/ohlcv/SILVER?interval=1h&bars=100")
    assert r_empty.status_code == 200
    be = r_empty.json()
    assert be["count"] == 0
    assert be["candles"] == []
    assert be["freshness"] == "UNAVAILABLE"
    assert be["ws_stream"] is None
    assert "no-store" in r_empty.headers.get("cache-control", "").lower()


def test_default_yf_downloader_keeps_7d_range_for_futures(monkeypatch):
    import httpx

    urls = []

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "chart": {
                    "result": [{
                        "timestamp": [1735600000],
                        "indicators": {"quote": [{"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [10.0]}]},
                    }]
                }
            }

    def _fake_get(url, headers=None, timeout=8.0):
        urls.append(url)
        return _Resp()

    monkeypatch.setattr(httpx, "get", _fake_get)
    df_15m = cf._default_yf_downloader("GC=F", "15m", "7d")
    assert len(df_15m) == 1
    assert "range=7d&interval=15m" in urls[0]
    assert "range=5d" not in urls[0]

    df_1h = cf._default_yf_downloader("GC=F", "1h", "30d")
    assert len(df_1h) == 1
    assert "range=1mo&interval=1h" in urls[1]
