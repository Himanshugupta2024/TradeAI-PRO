"""Phase 1 regression tests: DOGE fill/STALE_PRICE metadata & AVAX be_history active SL."""
from __future__ import annotations

from pathlib import Path

import pytest

from agents.execution import signal_lifecycle as sl_mod
from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan

ROOT = Path(__file__).resolve().parents[1]


def test_dynamic_sl_tp_doge_normal_and_stale_fill_metadata():
    # 1. Normal DOGEUSDT 4h LONG: tick size keeps fill at 0.04643 (never 0.05) + returns fill timestamp
    ok_plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="DOGEUSDT",
        direction="LONG",
        entry=0.0464,
        atr_override=0.0012,
        timeframe="4h",
        enforce_net_rr_gate=False,
    )
    assert ok_plan["entry_fill_price"] == pytest.approx(0.04643, abs=1e-6)
    assert ok_plan["entry_fill_source"] == "ESTIMATED_SPREAD"
    assert ok_plan.get("entry_fill_timestamp")
    assert ok_plan["rr_at_fill"] is not None and ok_plan["rr_at_fill"] > 1.0

    # 2. Bad/stale fill deviating >2% from entry (e.g. 0.050 vs 0.0464 = +7.76%) must reject as STALE_PRICE
    stale_plan = build_dynamic_sl_tp_plan(
        market="CRYPTO",
        symbol="DOGEUSDT",
        direction="LONG",
        entry=0.0464,
        atr_override=0.0012,
        actual_fill_price=0.050,
        timeframe="4h",
        enforce_net_rr_gate=False,
    )
    assert stale_plan["verdict"] == "NO_TRADE"
    assert stale_plan["block_reason"] == "STALE_PRICE"
    assert stale_plan["rr_at_fill"] is None
    assert stale_plan.get("entry_fill_timestamp")
    assert any("STALE_PRICE" in b for b in stale_plan.get("warnings", []) + [stale_plan.get("invalidation_reason") or ""])


def test_checklist_rejects_stale_simulated_fill(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.checklist import router

    monkeypatch.setattr(
        "agents.execution.contract_specs.simulate_realistic_fill",
        lambda *a, **kw: {
            "fill_price": 0.050,
            "raw_fill_price": 0.050,
            "reference_price": 0.0464,
            "tick_size_used": "0.01",
            "tick_adjusted": False,
            "timestamp_utc": "2027-01-01T07:00:00+00:00",
            "quote_mode": "ESTIMATED_SPREAD",
            "paper_only": True,
        },
    )
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(
        "/api/checklist/evaluate",
        json={
            "symbol": "DOGEUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "entry_price": 0.0464,
            "stop_loss": 0.0450,
            "target_price": 0.0492,
            "capital": 10000,
            "risk_pct": 0.5,
            "strategy_mode": "SWING",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("decision") == "NO_TRADE"
    assert any("STALE_PRICE" in str(r) for r in (body.get("blocking_reasons") or []))


def test_avax_be_history_uses_moved_sl_not_tp1_price(monkeypatch):
    store: dict = {
        sl_mod.STATE_KEY: {
            "alerts": [
                {
                    "id": "9088968fa3",
                    "symbol": "AVAXUSDT",
                    "market": "CRYPTO",
                    "direction": "SHORT",
                    "timeframe": "4h",
                    "status": "TP1_HIT",
                    "entry": 5.798,
                    "entry_fill_price": 5.79,
                    "original_sl": 5.9554,
                    "current_sl": 5.786404,
                    "tp1": 5.5201,
                    "tp2": 5.3258,
                    "scaled_out_pct": 0,
                    "breakeven_active": True,
                    "cost_be_offset": 0.011596,
                    "events": [
                        {"type": "REGISTERED", "price": 5.798, "message": "reg", "timestamp": "2026-12-30T10:23:03Z"},
                        {"type": "ENTRY_TRIGGERED", "price": 5.798, "message": "ent", "timestamp": "2026-12-31T03:59:59Z"},
                        {
                            "type": "TP1_HIT",
                            "price": 5.5201,
                            "message": "AVAXUSDT TP1 hit @ 5.5201! 0% scaled (runner open), SL → BE 5.7864.",
                            "timestamp": "2026-12-31T15:42:59Z",
                        },
                    ],
                },
                {
                    "id": "legacy_no_msg",
                    "symbol": "AVAXUSDT",
                    "market": "CRYPTO",
                    "direction": "SHORT",
                    "timeframe": "4h",
                    "status": "TP1_HIT",
                    "entry": 5.798,
                    "original_sl": 5.9554,
                    "current_sl": 5.786404,
                    "tp1": 5.5201,
                    "tp2": 5.3258,
                    "scaled_out_pct": 0,
                    "breakeven_active": True,
                    "events": [
                        {"type": "TP1_HIT", "price": 5.5201, "message": "TP1 hit", "timestamp": "2026-12-31T15:42:59Z"},
                    ],
                },
            ]
        }
    }
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda k: store.get(k))
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda k, v: store.__setitem__(k, v))

    # 1. Legacy live AVAXUSDT alert shape: must report moved BE SL 5.7864, never TP1 5.5201
    res = sl_mod.list_paper_alerts(limit=10)
    avax = next(a for a in res["alerts"] if a["id"] == "9088968fa3")
    assert avax["current_sl"] == pytest.approx(5.786404, abs=1e-6)
    assert avax["be_history"][0]["price"] == pytest.approx(5.7864, abs=1e-4)
    assert avax["be_history"][0]["price"] != pytest.approx(5.5201, abs=1e-4)
    assert avax["be_history"][0]["tp_price"] == pytest.approx(5.5201, abs=1e-4)

    # 2. Legacy TP1_HIT without SL in message must emit None, never TP1 5.5201
    legacy = next(a for a in res["alerts"] if a["id"] == "legacy_no_msg")
    assert legacy["be_history"][0]["price"] is None

    # 3. Newly evaluated TP1_HIT event records exact sl_price while preserving event price=tp1
    fresh = {
        "id": "fresh_avax",
        "symbol": "AVAXUSDT",
        "market": "CRYPTO",
        "direction": "SHORT",
        "timeframe": "4h",
        "status": "ACTIVE",
        "entry": 5.798,
        "original_sl": 5.9554,
        "current_sl": 5.9554,
        "tp1": 5.5201,
        "tp2": 5.3258,
        "scaled_out_pct": 0,
        "cost_be_offset": 0.011596,
        "events": [],
    }
    updated, evs = sl_mod.evaluate_alert_candle(fresh, high=5.79, low=5.51, close=5.53, ts_iso="2026-12-31T15:42:59Z")
    assert updated["status"] == "TP1_HIT"
    assert updated["current_sl"] == pytest.approx(5.786404, abs=1e-6)
    assert evs[-1]["type"] == "TP1_HIT"
    assert evs[-1]["price"] == pytest.approx(5.5201, abs=1e-6)
    assert evs[-1]["sl_price"] == pytest.approx(5.786404, abs=1e-6)


def test_crypto_html_renders_fill_price_source_timestamp_and_safe_be():
    html = (ROOT / "dashboard" / "crypto.html").read_text(encoding="utf-8")
    assert "d.entry_fill_price" in html
    assert "d.entry_fill_source" in html
    assert "d.entry_fill_timestamp" in html
    assert "a.fill_source" in html
    assert "a.fill_timestamp_utc" in html
    assert "a.entry_fill_price" in html
    assert "beHist[beHist.length - 1].price != null" in html
