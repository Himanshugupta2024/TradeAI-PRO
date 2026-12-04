"""Regression tests for 2026-12-03 live dashboard & worker parity fixes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from fastapi.testclient import TestClient

import config.settings as settings
import api.service as svc


def test_default_confluence_min_votes_is_two():
    assert settings.SIGNAL_CONFLUENCE_MIN_VOTES == 2


def test_morning_scan_endpoint_reports_scanned_empty_when_today_ran_with_zero(monkeypatch):
    import api.routers.swing as swing_router

    class _FakeQuery:
        def order_by(self, *args, **kwargs):
            return self

        def first(self):
            return None

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def query(self, *args, **kwargs):
            return _FakeQuery()

    monkeypatch.setattr("db.connection.SessionLocal", lambda: _FakeSession())
    from zoneinfo import ZoneInfo

    today_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda k, default=None: {
            "scan_time": f"{today_ist_str}T08:55:00+05:30",
            "scan_date": today_ist_str,
            "count": 0,
            "status": "SCANNED_EMPTY",
        }
        if k == "morning_scan_meta:v1"
        else default,
    )

    from server import app

    client = TestClient(app)
    resp = client.get("/api/morning-scan")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "SCANNED_EMPTY"
    assert body["scan_time"].startswith(today_ist_str)


def test_lightweight_sector_rotation_and_mood_use_persisted_snapshot_over_single_symbol(monkeypatch):
    monkeypatch.setattr(svc, "_market_data", {"VEDL": None})
    monkeypatch.setattr(svc, "_movers_cache", {"gainers": [{"symbol": "VEDL", "pct_change": 1.4}], "losers": []})
    monkeypatch.setattr(
        svc,
        "_persisted_signals_snapshot",
        [
            {"symbol": "TCS", "signal": "HOLD", "change_pct": 1.2, "rsi": 55.0},
            {"symbol": "INFY", "signal": "HOLD", "change_pct": 0.8, "rsi": 54.0},
            {"symbol": "HDFCBANK", "signal": "HOLD", "change_pct": -0.5, "rsi": 48.0},
            {"symbol": "ICICIBANK", "signal": "HOLD", "change_pct": -0.4, "rsi": 49.0},
            {"symbol": "RELIANCE", "signal": "HOLD", "change_pct": 0.6, "rsi": 52.0},
            {"symbol": "SBIN", "signal": "HOLD", "change_pct": 0.3, "rsi": 51.0},
            {"symbol": "TATASTEEL", "signal": "HOLD", "change_pct": -0.2, "rsi": 47.0},
            {"symbol": "LT", "signal": "HOLD", "change_pct": 0.9, "rsi": 56.0},
            {"symbol": "SUNPHARMA", "signal": "HOLD", "change_pct": 0.4, "rsi": 53.0},
            {"symbol": "MARUTI", "signal": "HOLD", "change_pct": -0.1, "rsi": 46.0},
        ],
    )
    snap_prices = {
        s["symbol"]: {"close": 1000.0, "change_pct": s["change_pct"], "rsi": s["rsi"], "regime": "TRENDING"}
        for s in svc._persisted_signals_snapshot
    }
    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda k, default=None: {"prices": snap_prices, "regimes": {"TCS": "TRENDING"}}
        if k == "latest_market_snapshot"
        else default,
    )

    sectors = svc._compute_sectors_from_cache()
    assert len(sectors) >= 4
    mood = svc._compute_market_mood()
    assert mood["breadth"]["total_tracked"] == 10
    assert mood["breadth"]["total_movers"] == 10
    assert mood["updated_at"].endswith("+00:00")


def test_edge_top_setups_sets_no_store_when_empty(monkeypatch):
    from agents.macro.edge_score_engine import EdgeScoreEngine

    monkeypatch.setattr(EdgeScoreEngine, "get_top_setups", lambda self, *a, **kw: [])
    from server import app

    client = TestClient(app)
    resp = client.get("/api/edge/top-setups?asset_class=nse&limit=10")
    assert resp.status_code == 200
    assert resp.json()["count"] == 0
    assert "no-store" in (resp.headers.get("cache-control") or "").lower()


def test_edge_score_engine_drops_nan_closes_and_never_emits_nan_rationale(monkeypatch):
    import pandas as pd
    import pytest
    from agents.macro.edge_score_engine import EdgeScoreEngine

    engine = EdgeScoreEngine()
    engine._nifty_cache = None

    nan_hist = pd.DataFrame({"Close": [25000.0, float("nan"), 25100.0]})

    class _FakeTicker:
        def __init__(self, sym):
            self.sym = sym

        def history(self, *a, **kw):
            return nan_hist

    monkeypatch.setattr("agents.macro.edge_score_engine.yf.Ticker", lambda sym: _FakeTicker(sym))
    nifty_ret, nifty_last = engine._get_nifty_benchmark()
    assert nifty_ret == pytest.approx(((25100.0 - 25000.0) / 25000.0) * 100.0)
    assert nifty_last == 25100.0

    # Pure NaN series must return (None, None) cleanly rather than polluting rationale with +nan%
    only_nan = pd.DataFrame({"Close": [float("nan"), float("nan")]})
    monkeypatch.setattr("agents.macro.edge_score_engine.yf.Ticker", lambda sym: type("T", (), {"history": lambda *a, **kw: only_nan})())
    score, spread = engine._get_relative_strength_score("RELIANCE")
    assert score is None
    assert spread is None


def test_edge_top_setups_timeout_fallback_filters_sorts_slices_and_hydrates(monkeypatch):
    """5s TimeoutError fallback filters by asset_class & min_score, sorts desc, slices limit, and hydrates LTP."""
    import asyncio
    from agents.macro.edge_score_engine import EdgeScoreBreakdown, EdgeScoreEngine
    import api.routers.research as research_router

    now = datetime.now(timezone.utc)
    cached_map = {
        "RELIANCE": EdgeScoreBreakdown(10.0, 0.0, 5.0, 8.0, 12.0, 0.0, 0.0, -16.9, now, True, "nse", 100.0, 0.95, {"momentum": {"value": -16.9}}, "Lagging"),
        "TCS": EdgeScoreBreakdown(10.0, 0.0, 5.0, 8.0, 12.0, 0.0, 0.0, 22.4, now, True, "nse", 100.0, 0.95, {"momentum": {"value": 22.4}}, "Bullish"),
        "HDFCBANK": EdgeScoreBreakdown(10.0, 0.0, 5.0, 8.0, 12.0, 0.0, 0.0, 35.1, now, True, "nse", 100.0, 0.95, {"momentum": {"value": 35.1}}, "Strong"),
        "INFY": EdgeScoreBreakdown(10.0, 0.0, 5.0, 8.0, 12.0, 0.0, 0.0, 14.0, now, True, "nse", 100.0, 0.95, {"momentum": {"value": 14.0}}, "Moderate"),
        "NIFTY 50": EdgeScoreBreakdown(10.0, 0.0, 5.0, 8.0, 12.0, 0.0, 0.0, 28.5, now, True, "index", 100.0, 0.95, {"momentum": {"value": 28.5}}, "Index"),
    }

    monkeypatch.setattr(svc, "_market_data", {})
    monkeypatch.setattr(
        svc,
        "_persisted_signals_snapshot",
        [
            {"symbol": "HDFCBANK", "ltp": 1750.25, "change_pct": 1.45, "volume": 4200000},
            {"symbol": "TCS", "ltp": 4120.5, "change_pct": 0.85, "volume": 2100000},
        ],
    )
    monkeypatch.setattr(EdgeScoreEngine, "_load_all_cached", lambda self, force_reload=False: dict(cached_map))
    monkeypatch.setattr(research_router, "_trigger_edge_top_bg_refresh", lambda ac: None)

    async def _raise_timeout(coro, timeout=None):
        if hasattr(coro, "close"):
            coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(research_router.asyncio, "wait_for", _raise_timeout)

    from server import app
    client = TestClient(app)

    # 1. asset_class=nse, min_score=10, limit=2 -> excludes RELIANCE (-16.9) & NIFTY 50 (index), returns HDFCBANK then TCS
    resp = client.get("/api/edge/top-setups?asset_class=nse&min_score=10&limit=2")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert [r["symbol"] for r in body["setups"]] == ["HDFCBANK", "TCS"]
    assert body["setups"][0]["ltp"] == 1750.25
    assert body["setups"][0]["change_pct"] == 1.45
    assert body["setups"][0]["volume"] == 4200000.0
    assert body["setups"][0]["momentum"] == 12.0
    assert "factors" in body["setups"][0]

    # 2. asset_class=index -> returns only NIFTY 50, never NSE equities
    resp_idx = client.get("/api/edge/top-setups?asset_class=index&min_score=0&limit=10")
    assert resp_idx.status_code == 200
    assert [r["symbol"] for r in resp_idx.json()["setups"]] == ["NIFTY 50"]


def test_edge_top_setups_crypto_read_only_vs_forex_gate_and_all_universe(monkeypatch):
    """Crypto read-only allowed when is_crypto_research_allowed(), forex stays disabled, and 'all' expands to 20 NSE+index."""
    from datetime import datetime, timezone
    from agents.macro.edge_score_engine import EdgeScoreBreakdown, EdgeScoreEngine

    monkeypatch.setattr("agents.execution.market_control.is_crypto_forex_enabled", lambda: False)
    monkeypatch.setattr("agents.execution.market_control.is_crypto_research_allowed", lambda: True)

    # Verify 'all' under NSE Focus Mode resolves all 18 nse_top + 2 index symbols (20 total)
    engine = EdgeScoreEngine()
    all_items = engine._resolve_universe_items("all")
    assert len(all_items) == 20
    assert ("NIFTY 50", "index") in all_items
    assert ("BANKNIFTY", "index") in all_items

    now = datetime.now(timezone.utc)
    fake_btc = EdgeScoreBreakdown(10.0, 0.0, 15.0, 10.0, 30.0, 0.0, 0.0, 25.0, now, True, "crypto", 100.0, 0.95, {}, "BTC bullish")
    monkeypatch.setattr(EdgeScoreEngine, "get_top_setups", lambda self, ac, ms=-100.0, lim=10: [("BTC/USDT", 25.0)] if ac == "crypto" else [])
    monkeypatch.setattr(EdgeScoreEngine, "_load_all_cached", lambda self, force_reload=False: {"BTC/USDT": fake_btc})
    monkeypatch.setattr(EdgeScoreEngine, "_load_cache", lambda self, sym: fake_btc if sym == "BTC/USDT" else None)

    from server import app
    client = TestClient(app)

    res_crypto = client.get("/api/edge/top-setups?asset_class=crypto&min_score=0")
    assert res_crypto.status_code == 200
    assert res_crypto.json()["count"] == 1
    assert res_crypto.json()["setups"][0]["symbol"] == "BTC/USDT"

    res_forex = client.get("/api/edge/top-setups?asset_class=forex&min_score=0")
    assert res_forex.status_code == 200
    assert res_forex.json()["status"] == "DISABLED_BY_MARKET_CONTROL"
    assert res_forex.json()["count"] == 0
