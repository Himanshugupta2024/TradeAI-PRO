"""
Test Section 6B API Endpoints:
  - GET /api/research/next-day-picks
  - POST /api/research/next-day-picks/generate
  - GET /api/research/next-day-picks/history
  - GET /api/research/next-day-picks/{report_id}
  - POST /api/research/next-day-picks/resolve
"""

from fastapi.testclient import TestClient
import pytest
from server import app

client = TestClient(app)

def test_get_next_day_picks_api():
    res = client.get("/api/research/next-day-picks")
    assert res.status_code == 200
    data = res.json()
    assert "report_id" in data
    assert "target_session_date" in data
    assert "picks" in data
    assert isinstance(data["picks"], list)


def test_get_next_day_picks_latest_alias_api():
    res = client.get("/api/research/next-day-picks/latest")
    assert res.status_code == 200
    data = res.json()
    assert "report_id" in data
    assert "target_session_date" in data
    assert "picks" in data


def test_generate_next_day_picks_api(monkeypatch):
    import agents.market_intelligence.next_day_picks as ndp

    fake_report = {
        "report_id": "ndp-20261204-v1",
        "source_session_date": "2026-12-04",
        "target_session_date": "2026-12-07",
        "picks_count": 1,
        "picks": [{"symbol": "RELIANCE"}],
        "status": "READY",
    }
    monkeypatch.setattr(ndp, "generate_next_day_picks", lambda **kw: fake_report)

    res = client.post("/api/research/next-day-picks/generate", json={"force": True, "max_picks": 3})
    assert res.status_code == 200
    data = res.json()
    assert "report_id" in data
    assert data["picks_count"] <= 3


def test_next_day_picks_history_api():
    res = client.get("/api/research/next-day-picks/history")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert "history" in data
    assert isinstance(data["history"], list)


@pytest.fixture(autouse=True)
def _no_bg_live_refresh(monkeypatch):
    """Prevent GET /next-day-picks from spawning live Yahoo/TradingView background threads in tests."""
    import agents.market_intelligence.next_day_picks as ndp

    monkeypatch.setattr(ndp, "_trigger_background_refresh", lambda ref_dt=None: True)


def test_get_next_day_pick_by_id_api(monkeypatch):
    import agents.market_intelligence.next_day_picks as ndp

    fake_report = {
        "report_id": "ndp-test-by-id-v1",
        "source_session_date": "2026-12-04",
        "target_session_date": "2026-12-07",
        "picks_count": 0,
        "picks": [],
        "status": "NO_QUALIFIED_SETUPS",
    }
    monkeypatch.setattr(ndp, "get_next_day_picks_history", lambda *a, **kw: [fake_report])
    monkeypatch.setattr(
        ndp,
        "get_next_day_pick_by_id",
        lambda rid: fake_report if rid == fake_report["report_id"] else None,
    )
    monkeypatch.setattr(ndp, "get_latest_next_day_picks", lambda *a, **kw: fake_report)

    res_latest = client.get("/api/research/next-day-picks")
    latest_data = res_latest.json()
    report_id = latest_data["report_id"]

    res = client.get(f"/api/research/next-day-picks/{report_id}")
    assert res.status_code == 200
    assert res.json()["report_id"] == report_id

    # 404 on invalid id
    res_404 = client.get("/api/research/next-day-picks/invalid-id-xyz")
    assert res_404.status_code == 404


def test_resolve_next_day_picks_api(monkeypatch):
    import agents.market_intelligence.next_day_picks as ndp

    res_latest = client.get("/api/research/next-day-picks")
    report = res_latest.json()
    report_id = report["report_id"]
    picks = report.get("picks") or []

    if not picks:
        # Ensure /resolve is exercised deterministically even on honest NO_QUALIFIED_SETUPS days
        report_id = "ndp-test-resolve-v1"
        sym = "RELIANCE"
        trigger = 1300.0
        stop = 1280.0
        t1 = 1335.0
        store = {
            f"{ndp.STATE_KEY_ARCHIVE_PREFIX}{report_id}": {
                "report_id": report_id,
                "picks": [
                    {
                        "symbol": sym,
                        "outcome_status": "PENDING",
                        "outcome_details": None,
                        "trade_plan": {
                            "direction": "LONG",
                            "trigger_price": trigger,
                            "stop_loss": stop,
                            "target_1": t1,
                        },
                    }
                ],
            }
        }
        monkeypatch.setattr(ndp, "get_runtime_state", lambda k, default=None: store.get(k, default))
        monkeypatch.setattr(ndp, "set_runtime_state", lambda k, v: store.__setitem__(k, v))
    else:
        sym = picks[0]["symbol"]
        trigger = picks[0]["trade_plan"]["trigger_price"]
        t1 = picks[0]["trade_plan"]["target_1"]
        stop = picks[0]["trade_plan"]["stop_loss"]

    payload = {
        "report_id": report_id,
        "actual_candles": {
            sym: {
                "open": trigger,
                "high": t1 + 2.0,
                "low": stop + 1.0,
                "close": t1,
            }
        }
    }
    res = client.post("/api/research/next-day-picks/resolve", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["resolved_count"] >= 1


def test_get_next_day_picks_is_non_blocking_when_empty_or_stale(monkeypatch):
    """GET /api/research/next-day-picks must not run generate_next_day_picks synchronously unless force_refresh=true."""
    import agents.market_intelligence.next_day_picks as ndp

    sync_calls = []
    bg_calls = []

    monkeypatch.setattr(ndp, "get_runtime_state", lambda k, default=None: None)
    monkeypatch.setattr(ndp, "_trigger_background_refresh", lambda ref_dt=None: bg_calls.append(True) or True)
    monkeypatch.setattr(
        ndp,
        "generate_next_day_picks",
        lambda **kw: sync_calls.append(kw) or {"report_id": "ndp-sync-test", "target_session_date": "2026-12-07", "picks": [], "status": "NO_QUALIFIED_SETUPS"},
    )

    res = client.get("/api/research/next-day-picks")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "WARMING_UP"
    assert sync_calls == []
    assert len(bg_calls) == 1
    assert "no-store" in (res.headers.get("cache-control") or "").lower()

    # Explicit force_refresh=true triggers synchronous generation
    res_force = client.get("/api/research/next-day-picks?force_refresh=true")
    assert res_force.status_code == 200
    assert res_force.json()["report_id"] == "ndp-sync-test"
    assert len(sync_calls) == 1


def test_macro_heatmap_uses_equity_sample_not_nifty_50(monkeypatch):
    """GET /api/edge/macro-heatmap must sample an equity like RELIANCE for nse, not NIFTY 50."""
    from datetime import datetime, timezone
    from agents.macro.edge_score_engine import EdgeScoreBreakdown, EdgeScoreEngine
    import api.routers.research as research_router

    seen_samples = {}

    def _fake_edge(self, symbol, asset_class):
        seen_samples[asset_class] = symbol
        return EdgeScoreBreakdown(
            macro_score=10.0, cot_score=0.0, sentiment_score=5.0,
            risk_score=8.0, momentum_score=12.0, seasonal_bonus=0.0,
            carry_bonus=0.0, edge_score=11.0, timestamp=datetime.now(timezone.utc),
            cache_hit=False, asset_class=asset_class,
        )

    monkeypatch.setattr(research_router, "_MACRO_HEATMAP_CACHE", {"ts": 0.0, "payload": None})
    monkeypatch.setattr(EdgeScoreEngine, "get_edge_score", _fake_edge)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda *a, **kw: None)

    res = client.get("/api/edge/macro-heatmap?force_refresh=true")
    assert res.status_code == 200
    hm = res.json()["heatmap"]
    assert hm["nse"]["sample_symbol"] == "RELIANCE"
    assert seen_samples.get("nse") == "RELIANCE"
    assert seen_samples.get("index") == "NIFTY"
