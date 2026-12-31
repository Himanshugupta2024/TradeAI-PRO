"""Integration tests for Phase J live wiring of Data Quality, Contract Specs, DSR/FP, and Forex Correlations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.checklist import router as checklist_router
from api.routers.orderblock import router as orderblock_router


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(checklist_router)
    app.include_router(orderblock_router)
    return app


def test_checklist_evaluate_attaches_contract_spec_fill_and_costs():
    class _FakeEngine:
        def get_open_trades(self):
            return [{"id": 1}]

        def get_risk_state(self):
            return {"consecutive_losses": 0, "circuit_breaker_active": False, "circuit_breaker_reason": ""}

        def get_history(self, limit=500):
            return [
                {"signal_type": "ORB", "regime": "TREND", "confidence": 75, "net_pnl": 400.0},
                {"signal_type": "ORB", "regime": "SIDEWAYS", "confidence": 80, "net_pnl": -200.0},
            ]

        def get_stats(self):
            return {"sharpe_ratio": 0.4}

    client = TestClient(_build_test_app())
    with patch("api.routers.checklist.svc._get_engine", return_value=_FakeEngine()):
        resp = client.post("/api/checklist/evaluate", json={
            "symbol": "NIFTY",
            "market": "FUTURES",
            "direction": "LONG",
            "strategy_mode": "INTRADAY",
            "regime": "BULLISH",
            "htf_trend": "BULLISH",
            "has_ob_zone": True,
            "has_fvg": True,
            "ltf_structure_event": "BOS",
            "volume_confirmed": True,
            "entry_price": 24000.0,
            "stop_loss": 23950.0,
            "target_price": 24120.0,  # >= 1.50x net R:R after fill slippage (24007.8) + fees
            "capital_inr": 500000.0,
            "estimated_fees_inr": 50.0,
            "estimated_slippage_inr": 20.0,
            "quote_fresh": True,
            "setup_tag": "OB_RETEST",
            "habit_tag": "DISCIPLINED",
        })
        assert resp.status_code == 200
        assert "no-store" in resp.headers.get("cache-control", "")
        data = resp.json()
        assert data["decision"] == "APPROVED_PAPER"
        rs = data["risk_summary"]
        assert rs["contract_spec"]["lot_size"] == "75"
        assert rs["simulated_entry_fill"]["fill_price"] > 24000.0
        assert rs["all_in_cost_estimate"]["total_cost"] > 0

        qv = client.get("/api/analytics/quant-validation?n_trials=10&confidence_threshold=65")
        assert qv.status_code == 200
        assert "no-store" in qv.headers.get("cache-control", "")
        qvd = qv.json()
        assert qvd["status"] == "ok"
        assert qvd["trades_analyzed"] == 2
        assert qvd["deflated_sharpe"]["status"] == "INSUFFICIENT_SAMPLE"
        assert qvd["false_positives"]["false_positives"] == 1


def test_orderblock_chart_attaches_data_quality_envelope():
    now = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)
    rows = []
    px = 1000.0
    for i in range(20):
        rows.append({
            "timestamp": now + timedelta(minutes=5 * i),
            "open": px,
            "high": px + 2.0,
            "low": px - 1.5,
            "close": px + 0.8,
            "volume": 5000.0,
        })
        px += 0.8
    fake_df = pd.DataFrame(rows)

    client = TestClient(_build_test_app())
    with patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", return_value=fake_df), \
         patch("agents.market_intelligence.orderblock_board.load_orderblock_board_snapshot", return_value={}):
        resp = client.get("/api/orderblock/chart/RELIANCE")
    assert resp.status_code == 200
    body = resp.json()
    assert "data_quality" in body
    assert body["data_quality"]["available"] is True
    assert body["data_quality"]["source"] == "nse_fetcher_5m"
    assert body["data_quality"]["out_of_order_count"] == 0
