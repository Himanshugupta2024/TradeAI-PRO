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
        lambda force_refresh=False: {"status": "unavailable", "commodities": [], "paper_only": True},
    )
    monkeypatch.setattr(
        "agents.market_intelligence.commodity_scanner.scan_commodity_mtf_setups",
        lambda syms, force_refresh=False, risk_state=None: {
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
