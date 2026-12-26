"""Unit & TestClient tests for the 5 reference-inspired terminal upgrades."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.data_ingestion.crypto_orderflow import (
    classify_cvd_divergence,
    fetch_crypto_orderflow_snapshot,
    reset_crypto_orderflow_cache,
)
from agents.market_intelligence.forex_risk import compute_historical_var_cvar
from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup
from feed.option_chain import OptionChain


def test_upgrade1_smc_dealing_range_premium_discount():
    start = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(20):
        px = 100.0 + i * 0.5
        rows.append({"timestamp": start + timedelta(minutes=5 * i), "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2, "volume": 1000.0})
    res = analyze_orderblock_setup("RELIANCE", pd.DataFrame(rows), drop_incomplete=False)
    dr = res["dealing_range"]
    assert dr is not None
    assert dr["range_low"] < dr["equilibrium"] < dr["range_high"]
    assert dr["premium_zone"] == [dr["equilibrium"], dr["range_high"]]
    assert dr["discount_zone"] == [dr["range_low"], dr["equilibrium"]]
    assert dr["price_location"] == "PREMIUM"


def test_upgrade2_option_chain_symmetric_matrix_and_honest_offline_route():
    chain = OptionChain("NIFTY")
    for k in (23800, 23900, 24000, 24100, 24200):
        chain.update_by_strike(k, "ce", ltp=max(20.0, 24050 - k), oi=100000 + k, volume=5000)
        chain.update_by_strike(k, "pe", ltp=max(20.0, k - 23950), oi=120000 + k, volume=4000)
        chain.update_by_strike(k, "ce", oi=110000 + k)  # produces +10000 oi_chg
    mat = chain.build_matrix(spot=24000.0, atm_strike=24000.0, wings=2)
    assert len(mat["rows"]) == 5
    atm_row = next(r for r in mat["rows"] if r["is_atm"])
    assert atm_row["strike"] == 24000.0
    assert atm_row["ce"]["oi_chg"] == 10000
    assert atm_row["ce"]["greeks"] is not None

    from api.routers.market import router as market_router
    app = FastAPI()
    app.include_router(market_router)
    client = TestClient(app)
    with patch("api.fno_client._is_fno_short_circuited", return_value=True), \
         patch("api.routers.market._resolve_fno_spots_sync", return_value={"NIFTY 50": (24000.0, 150.0)}):
        resp = client.get("/api/fno/chain/NIFTY%2050")
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("cache-control", "")
    body = resp.json()
    assert body["source"] == "PRICE_VOLUME_ONLY"
    assert body["rows"] == []


def test_upgrade3_crypto_orderflow_cvd_and_perp_fallback():
    reset_crypto_orderflow_cache()
    spot_trades = [
        {"p": "50000", "q": "0.5", "m": False, "T": 1766750000000 + i * 1000}
        for i in range(10)
    ]
    perp_trades = [
        {"p": "50005", "q": "0.4", "m": True, "T": 1766750000000 + i * 1000}
        for i in range(10)
    ]
    snap = fetch_crypto_orderflow_snapshot(
        "BTCUSDT",
        spot_fetcher=lambda p, t: spot_trades,
        perp_fetcher=lambda p, t: perp_trades,
    )
    assert snap["status"] == "live"
    assert snap["divergence"] == "SPOT_LED_BUY"
    assert snap["spot"]["net_delta_usd"] > 0
    assert snap["perp"]["net_delta_usd"] < 0
    assert len(snap["spot"]["tape"]) == 10

    # Geo-blocked perp degrades honestly without crashing spot
    part = fetch_crypto_orderflow_snapshot(
        "ETHUSDT",
        spot_fetcher=lambda p, t: spot_trades,
        perp_fetcher=lambda p, t: None,
    )
    assert part["status"] == "partial"
    assert part["perp_status"] == "unavailable"
    assert classify_cvd_divergence(100.0, None) == "UNAVAILABLE"


def test_upgrade4_forex_historical_var_cvar():
    s_short = pd.Series([1.10, 1.11, 1.105])
    assert compute_historical_var_cvar(s_short, min_periods=30) is None

    vals = [1.10]
    for i in range(50):
        vals.append(vals[-1] * (0.985 if i % 10 == 0 else 1.002))
    res = compute_historical_var_cvar(pd.Series(vals), confidence=0.95, min_periods=30)
    assert res is not None
    assert res["var_pct"] > 0
    assert res["cvar_pct"] >= res["var_pct"]
    assert res["source"] == "HISTORICAL_OHLCV"
