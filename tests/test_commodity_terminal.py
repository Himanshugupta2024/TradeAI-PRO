"""Offline unit & FastAPI TestClient tests for Commodity Trading terminal."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from agents.data_ingestion.commodity_fetcher import (
    convert_usd_to_mcx_inr,
    get_mcx_session_status,
)
from agents.execution.contract_specs import resolve_contract_spec
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.market_intelligence.commodity_scanner import (
    build_commodity_overview,
    normalize_commodity_symbols,
    scan_commodity_mtf_setups,
)
from server import app


def _make_df(n: int, start_price: float, step_min: int, end_utc: datetime, seed: int = 42, drift: float = 0.001) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, 0.008, size=n)
    closes = start_price * np.cumprod(1.0 + rets)
    opens = np.concatenate([[start_price], closes[:-1]])
    highs = np.maximum(opens, closes) * 1.004
    lows = np.minimum(opens, closes) * 0.996
    vols = rng.uniform(1000, 5000, size=n)
    ts = [end_utc - timedelta(minutes=step_min * (n - 1 - i)) for i in range(n)]
    return pd.DataFrame({
        "timestamp": pd.to_datetime(ts, utc=True),
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
    })


def test_mcx_parity_conversions_and_aliases():
    # GOLD: $3000/oz × (10 / 31.1034768) × 85 INR/USD
    gold_inr = convert_usd_to_mcx_inr(3000.0, "GOLD", 85.0)
    assert gold_inr == round(3000.0 * (10.0 / 31.1034768) * 85.0, 2)

    silver_inr = convert_usd_to_mcx_inr(30.0, "SILVER", 85.0)
    assert silver_inr == round(30.0 * (1000.0 / 31.1034768) * 85.0, 2)

    crude_inr = convert_usd_to_mcx_inr(80.0, "CRUDEOIL", 85.0)
    assert crude_inr == 6800.0

    copper_inr = convert_usd_to_mcx_inr(4.0, "COPPER", 85.0)
    assert copper_inr == round(4.0 * 2.20462262 * 85.0, 2)

    assert convert_usd_to_mcx_inr(0.0, "GOLD", 85.0) is None
    assert convert_usd_to_mcx_inr(3000.0, "GOLD", None) is None

    syms = normalize_commodity_symbols("GC=F,SILVERM,CRUDEOILM,BZ=F,NG=F,HG=F,INVALID")
    assert syms == ["GOLD", "SILVER", "CRUDEOIL", "BRENT", "NATURALGAS", "COPPER"]


def test_mcx_session_status_weekday_vs_weekend():
    sat_ist = datetime(2026, 12, 26, 12, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert get_mcx_session_status(sat_ist)["status"] == "MCX_WEEKEND"

    mon_open_ist = datetime(2026, 12, 28, 15, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    st = get_mcx_session_status(mon_open_ist)
    assert st["is_open"] is True
    assert st["status"] == "MCX_OPEN"

    mon_late_ist = datetime(2026, 12, 28, 23, 45, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert get_mcx_session_status(mon_late_ist)["status"] == "MCX_OFF_HOURS"


def test_overview_spreads_var_dxy_and_unavailable_honesty():
    now_utc = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    dxy = _make_df(65, 102.0, 1440, now_utc, seed=1, drift=0.0005)

    def _mock_frames(symbols, force_refresh=False):
        return {
            "frames": {
                "GOLD": {"1d": _make_df(65, 3000.0, 1440, now_utc, seed=2), "15m": _make_df(60, 3000.0, 15, now_utc, seed=3)},
                "SILVER": {"1d": _make_df(65, 37.5, 1440, now_utc, seed=4), "15m": _make_df(60, 37.5, 15, now_utc, seed=5)},
                "CRUDEOIL": {"1d": _make_df(65, 70.0, 1440, now_utc, seed=6), "15m": _make_df(60, 70.0, 15, now_utc, seed=7)},
                "BRENT": {"1d": _make_df(65, 75.0, 1440, now_utc, seed=8), "15m": _make_df(60, 75.0, 15, now_utc, seed=9)},
            },
            "dxy_1d": dxy,
            "errors": {},
            "cache_hit": False,
        }

    ov = build_commodity_overview(
        frames_provider=_mock_frames,
        fx_provider=lambda: (85.0, "TEST_FX"),
        now_utc=now_utc,
    )
    assert ov["status"] == "live"
    assert ov["oi_mode"] == "PRICE_VOLUME_ONLY"
    assert ov["paper_only"] is True
    assert ov["spreads"]["gold_silver_ratio"] is not None
    assert ov["spreads"]["brent_wti_spread_usd"] is not None
    gold_row = next(r for r in ov["commodities"] if r["symbol"] == "GOLD")
    assert gold_row["parity_mode"] == "ESTIMATED_PARITY_INR"
    assert gold_row["var_cvar_95"] is not None
    assert gold_row["dxy_corr_60d"] is not None

    # Empty provider must honestly return unavailable (zero synthetic rows)
    empty = build_commodity_overview(
        frames_provider=lambda symbols, force_refresh=False: {"frames": {}, "dxy_1d": pd.DataFrame(), "errors": {"ALL": "DOWN"}},
        fx_provider=lambda: (None, "unavailable"),
        now_utc=now_utc,
    )
    assert empty["status"] == "unavailable"
    assert empty["commodities"] == []


def test_commodity_contract_specs_and_gatekeeper_and_stale_veto():
    spec_gold = resolve_contract_spec("GOLDM", market_hint="COMMODITY")
    assert spec_gold.market == "COMMODITY"
    assert float(spec_gold.lot_size) == 10.0

    # EVENT_RISK_SKIP must hard-block COMMODITY
    blocked = evaluate_pretrade_checklist({
        "symbol": "CRUDEOIL",
        "market": "COMMODITY",
        "direction": "LONG",
        "regime": "BULLISH",
        "htf_trend": "BULLISH",
        "has_ob_zone": True,
        "ltf_structure_event": "BOS",
        "volume_confirmed": True,
        "entry_price": 6000.0,
        "stop_loss": 5950.0,
        "target_price": 6120.0,
        "capital_inr": 500000.0,
        "quote_fresh": True,
        "oi_mode": "PRICE_VOLUME_ONLY",
        "event_risk": "EVENT_RISK_SKIP",
    })
    assert blocked["decision"] == "NO_TRADE"
    assert any("EVENT_RISK_SKIP" in r for r in blocked["blocking_reasons"])

    # Stale 15m bars (> 2h old) must produce NO_TRADE
    now_utc = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    stale_end = now_utc - timedelta(hours=6)

    def _stale_frames(symbols, force_refresh=False):
        return {
            "frames": {
                "GOLD": {
                    "1d": _make_df(65, 3000.0, 1440, now_utc, seed=10),
                    "4h": _make_df(65, 3000.0, 240, now_utc, seed=11),
                    "15m": _make_df(50, 3000.0, 15, stale_end, seed=12),
                }
            },
            "dxy_1d": pd.DataFrame(),
            "errors": {},
        }

    scan = scan_commodity_mtf_setups(
        ["GOLD"],
        frames_provider=_stale_frames,
        fx_provider=lambda: (85.0, "TEST_FX"),
        now_utc=now_utc,
    )
    assert scan["setups"][0]["decision"] == "NO_TRADE"
    assert scan["setups"][0]["data_quality"]["block_trading"] is True


def test_commodity_api_routes_no_store_and_private(monkeypatch):
    monkeypatch.setattr(
        "agents.market_intelligence.commodity_scanner.build_commodity_overview",
        lambda force_refresh=False, source_mode="auto": {"status": "unavailable", "commodities": [], "paper_only": True},
    )
    monkeypatch.setattr(
        "agents.market_intelligence.commodity_scanner.scan_commodity_mtf_setups",
        lambda syms, force_refresh=False, risk_state=None, source_mode="auto": {
            "status": "live",
            "summary": {"scanned": len(syms), "approved_paper": 0, "no_trade": len(syms)},
            "setups": [{"symbol": s, "decision": "NO_TRADE"} for s in syms],
            "paper_only": True,
        },
    )
    monkeypatch.setattr(
        "api.routers.checklist._hydrate_engine_risk_state",
        lambda payload: {**payload, "open_positions_count": 0, "consecutive_losses_today": 0, "circuit_breaker_active": False},
    )

    client = TestClient(app)
    r1 = client.get("/api/commodity/overview")
    assert r1.status_code == 200
    assert "no-store" in r1.headers.get("cache-control", "").lower()

    r2 = client.get("/api/commodity/mtf-setups?symbols=GOLD,CRUDEOIL")
    assert r2.status_code == 200
    cc = r2.headers.get("cache-control", "").lower()
    assert "private" in cc and "no-store" in cc
    assert r2.json()["summary"]["scanned"] == 2

    r3 = client.get("/api/commodity/mtf-setups?symbols=INVALID_ONLY")
    assert r3.status_code == 400


def _make_bn_klines(n: int, start_price: float, step_ms: int, end_ms: int):
    rows = []
    for i in range(n):
        open_ms = end_ms - step_ms * (n - i)
        close_ms = open_ms + step_ms - 1
        px = start_price + i * 0.5
        rows.append([open_ms, str(px), str(px + 1.0), str(px - 1.0), str(px + 0.2), "123.4", close_ms])
    return rows


def test_binance_single_source_and_atomic_yfinance_fallback(monkeypatch):
    from agents.data_ingestion.commodity_fetcher import (
        BINANCE_SOURCE,
        YFINANCE_SOURCE,
        fetch_commodity_frames,
        reset_commodity_cache,
    )

    reset_commodity_cache()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    now_utc = datetime.now(timezone.utc)
    yf_calls = []

    def _yf(ticker, interval, period):
        yf_calls.append((ticker, interval, period))
        step = {"1d": 1440, "1h": 60, "15m": 15}.get(interval, 60)
        return _make_df(40, 3550.0, step, now_utc, seed=99)

    def _bn_ok(url, timeout):
        if "interval=1d" in url:
            return _make_bn_klines(40, 3550.0, 86_400_000, now_ms)
        if "interval=4h" in url:
            return _make_bn_klines(40, 3550.0, 14_400_000, now_ms)
        if "interval=1h" in url:
            return _make_bn_klines(40, 3550.0, 3_600_000, now_ms)
        return _make_bn_klines(40, 3550.0, 900_000, now_ms)

    # 1. All 4 Binance TFs healthy -> single-source BINANCE_USDM_PROXY, zero Yahoo commodity calls
    b_ok = fetch_commodity_frames(["GOLD", "COPPER"], source_mode="auto", yf_downloader=_yf, binance_fetcher=_bn_ok)
    assert b_ok["sources"]["GOLD"] == BINANCE_SOURCE
    assert b_ok["sources"]["COPPER"] == BINANCE_SOURCE
    assert all(t == "DX-Y.NYB" for t, _, _ in yf_calls)

    # 2. If ONE Binance TF fails (e.g. 15m empty), entire symbol falls back to Yahoo (no mixed frames!)
    yf_calls.clear()

    def _bn_partial_fail(url, timeout):
        if "interval=15m" in url:
            return []
        return _bn_ok(url, timeout)

    b_fb = fetch_commodity_frames(["GOLD"], source_mode="auto", yf_downloader=_yf, binance_fetcher=_bn_partial_fail)
    assert b_fb["sources"]["GOLD"] == YFINANCE_SOURCE
    assert any(t == "GC=F" and iv == "1d" for t, iv, _ in yf_calls)
    assert any(t == "GC=F" and iv == "15m" for t, iv, _ in yf_calls)
    assert not b_fb["frames"]["GOLD"]["1d"].empty
    assert not b_fb["frames"]["GOLD"]["15m"].empty

    # 3. source_mode="binance" never silently falls back to Yahoo
    yf_calls.clear()
    b_strict = fetch_commodity_frames(["GOLD"], source_mode="binance", yf_downloader=_yf, binance_fetcher=lambda u, t: [])
    assert b_strict["sources"]["GOLD"] == "UNAVAILABLE"
    assert b_strict["frames"]["GOLD"]["1d"].empty
    assert yf_calls == []

    # 4. source_mode="yfinance" skips Binance completely
    bn_called = []
    b_yf = fetch_commodity_frames(
        ["COPPER"],
        source_mode="yfinance",
        yf_downloader=_yf,
        binance_fetcher=lambda u, t: bn_called.append(u) or [],
    )
    assert b_yf["sources"]["COPPER"] == YFINANCE_SOURCE
    assert bn_called == []
    reset_commodity_cache()


def test_commodity_ohlcv_route_source_and_ws_stream(monkeypatch):
    from agents.data_ingestion.commodity_fetcher import BINANCE_SOURCE, YFINANCE_SOURCE

    now_utc = datetime.now(timezone.utc)
    sample_df = _make_df(30, 5.43, 60, now_utc, seed=21)

    def _fake_single(sym, interval="1h", *, limit=200, source_mode="auto", force_refresh=False):
        src = YFINANCE_SOURCE if source_mode == "yfinance" else BINANCE_SOURCE
        return {
            "df": sample_df,
            "source": src,
            "error": None,
            "cache_hit": False,
        }

    monkeypatch.setattr("agents.data_ingestion.commodity_fetcher.fetch_commodity_single_ohlcv", _fake_single)
    client = TestClient(app)

    r_bn = client.get("/api/commodity/ohlcv/COPPER?interval=1h&bars=20")
    assert r_bn.status_code == 200
    d_bn = r_bn.json()
    assert d_bn["source"] == BINANCE_SOURCE
    assert d_bn["binance_symbol"] == "COPPERUSDT"
    assert d_bn["ws_stream"] == "copperusdt@kline_1h"
    assert d_bn["freshness"] == "CONNECTING"
    assert "no-store" in r_bn.headers.get("cache-control", "").lower()

    r_yf = client.get("/api/commodity/ohlcv/COPPER?interval=1h&bars=20&source=yfinance")
    assert r_yf.status_code == 200
    d_yf = r_yf.json()
    assert d_yf["source"] == YFINANCE_SOURCE
    assert d_yf["ws_stream"] is None
    assert d_yf["freshness"] == "DELAYED"

    assert client.get("/api/commodity/ohlcv/COPPER?source=invalid").status_code == 400


def test_signal_lifecycle_respects_binance_commodity_source(monkeypatch):
    from agents.execution.signal_lifecycle import fetch_latest_market_bar

    now_utc = datetime.now(timezone.utc)
    seen = []

    def _fake_bn_klines(bn_sym, tf, limit=20, drop_last_forming=True):
        seen.append((bn_sym, tf, limit, drop_last_forming))
        return _make_df(16, 3550.0, 60, now_utc, seed=33)

    monkeypatch.setattr("agents.data_ingestion.commodity_fetcher.fetch_binance_commodity_klines", _fake_bn_klines)
    bar = fetch_latest_market_bar("GOLD", "1h", "COMMODITY", source="BINANCE_USDM_PROXY")
    assert bar is not None and len(bar) == 4
    assert seen == [("XAUUSDT", "1h", 20, True)]

    # Empty Binance bar must NOT silently mix Yahoo bars
    monkeypatch.setattr("agents.data_ingestion.commodity_fetcher.fetch_binance_commodity_klines", lambda *a, **kw: pd.DataFrame())
    assert fetch_latest_market_bar("GOLD", "1h", "COMMODITY", source="BINANCE_USDM_PROXY") is None


def test_default_yf_downloader_preserves_7d_and_retries_10d(monkeypatch):
    from agents.data_ingestion.commodity_fetcher import _default_yf_downloader

    seen_urls = []
    now_ts = int(datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp())

    class _FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def _fake_get(url, headers=None, timeout=8.0):
        seen_urls.append(url)
        assert "range=5d" not in url, f"Must not remap 7d -> 5d: {url}"
        if "range=7d" in url:
            # Simulate Yahoo returning HTTP 200 with empty bars for 7d
            return _FakeResp({"chart": {"result": [{"timestamp": [], "indicators": {"quote": [{}]}}]}})
        return _FakeResp({
            "chart": {
                "result": [{
                    "timestamp": [now_ts - 900, now_ts],
                    "indicators": {
                        "quote": [{
                            "open": [3500.0, 3501.0],
                            "high": [3505.0, 3506.0],
                            "low": [3498.0, 3499.0],
                            "close": [3501.0, 3504.0],
                            "volume": [10.0, 12.0],
                        }]
                    },
                }]
            }
        })

    import httpx
    monkeypatch.setattr(httpx, "get", _fake_get)
    df = _default_yf_downloader("GC=F", "15m", "7d")
    assert len(df) == 2
    assert any("range=7d" in u for u in seen_urls)
    assert any("range=10d" in u for u in seen_urls)
    assert all("range=5d" not in u for u in seen_urls)


def test_yfinance_partial_15m_failure_preserves_1d_4h_1h():
    from agents.data_ingestion.commodity_fetcher import (
        YFINANCE_SOURCE,
        fetch_commodity_frames,
        reset_commodity_cache,
    )

    reset_commodity_cache()
    now_utc = datetime.now(timezone.utc)

    def _yf_15m_broken(ticker, interval, period):
        if ticker == "GC=F" and interval == "15m":
            raise RuntimeError("No valid OHLCV bars (query2.finance.yahoo.com)")
        step = {"1d": 1440, "1h": 60, "15m": 15}.get(interval, 60)
        return _make_df(40, 3550.0, step, now_utc, seed=77)

    out = fetch_commodity_frames(["GOLD"], source_mode="yfinance", yf_downloader=_yf_15m_broken)
    assert out["sources"]["GOLD"] == YFINANCE_SOURCE
    assert not out["frames"]["GOLD"]["1d"].empty
    assert not out["frames"]["GOLD"]["1h"].empty
    assert not out["frames"]["GOLD"]["4h"].empty
    assert out["frames"]["GOLD"]["15m"].empty
    assert "GOLD_partial_yf" in out["errors"]
    assert "15m:" in out["errors"]["GOLD_partial_yf"]
    assert "GOLD" not in out["errors"]
    reset_commodity_cache()

