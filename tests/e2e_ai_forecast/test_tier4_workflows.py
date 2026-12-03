"""Tier 4 E2E Realistic Multi-Feature User Workflows (T4-01 to T4-05)."""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from tests.e2e_ai_forecast.conftest import (
    fit_minimal_tabular_stack,
    make_downtrend_ohlcv,
    make_flash_crash_ohlcv,
    make_insufficient_ohlcv,
    make_sideways_ohlcv,
    make_uptrend_ohlcv,
)


def test_t4_01_offline_train_publish_sync_box_b_box_a_forecast_e2e(
    tmp_path: Path,
    monkeypatch,
    api_client_factory,
    market_feed_registry,
    isolated_models_dir,
    mount_box_b_sidecar,
):
    """T4-01: Train -> publish_models_dir -> sync_from_db -> Box B /infer -> Box A forecast."""
    from api.model_sync import MAX_TOTAL_BYTES, publish_models_dir, sync_from_db

    train_dir = tmp_path / "train_stage"
    train_dir.mkdir(parents=True, exist_ok=True)
    df_up = make_uptrend_ohlcv(280)
    fit_minimal_tabular_stack(train_dir, df_up)

    pub = publish_models_dir(
        source_dir=train_dir,
        metrics={"val_accuracy": 0.64, "brier_score": 0.19},
        source="e2e_t4_01",
    )
    assert pub["ok"] is True
    assert pub["total_bytes"] <= MAX_TOTAL_BYTES

    sync_res = sync_from_db(target_dir=isolated_models_dir)
    assert sync_res["ok"] is True and sync_res["applied"] is True

    # Box B reads isolated_models_dir and executes real ensemble inference
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    mount_box_b_sidecar(use_real_ml_server=True, token="t401-token")

    market_feed_registry["RELIANCE"] = df_up
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/RELIANCE")
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] == "PREDICTION_ACTIVE"
    assert data["source"] == "ML_SIDECAR"
    probs = data["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0
    pl = data["price_levels"]
    assert pl["lower_range"] < pl["reference_price"] < pl["upper_range"]
    if data["direction"] in {"UP", "DOWN"}:
        assert pl["risk_reward_ratio"] is not None and pl["risk_reward_ratio"] >= 1.5
    assert data.get("brier_score_historical") != 0.184


def test_t4_02_box_b_outage_degradation_and_recovery(
    monkeypatch, api_client_factory, market_feed_registry
):
    """T4-02: Box B 503 outage degrades cleanly to LOCAL_HEURISTIC, then recovers on /status & ?force=true."""
    import api.ml_client as ml_client

    market_feed_registry["TCS"] = make_uptrend_ohlcv(260)
    state = {"healthy": False}

    def _sidecar_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return (
                httpx.Response(200, json={"status": "ok", "models_ready": True})
                if state["healthy"]
                else httpx.Response(503, json={"status": "down"})
            )
        if request.url.path == "/infer":
            if not state["healthy"]:
                return httpx.Response(503, json={"detail": "sleeping"})
            return httpx.Response(
                200,
                json={
                    "direction": "UP",
                    "confidence": 75.0,
                    "prob_up": 77.0,
                    "prob_down": 23.0,
                    "is_vetoed": False,
                    "anomaly_tier": "CLEAN",
                },
            )
        return httpx.Response(404)

    orig_async_client = httpx.AsyncClient
    orig_sync_client = httpx.Client

    class _PatchedAsyncClient(orig_async_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(_sidecar_handler))
            super().__init__(*args, **kwargs)

    class _PatchedSyncClient(orig_sync_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(_sidecar_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setenv("ML_SIDECAR_URL", "http://ml-sidecar.test")
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "t402-token")
    monkeypatch.setattr(ml_client, "ML_SIDECAR_URL", "http://ml-sidecar.test")
    monkeypatch.setattr(ml_client, "ML_INTERNAL_TOKEN", "t402-token")
    monkeypatch.setattr(ml_client, "_sync_client", httpx.Client(transport=httpx.MockTransport(_sidecar_handler)))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedAsyncClient)
    monkeypatch.setattr(httpx, "Client", _PatchedSyncClient)

    client = api_client_factory(lightweight=True)

    # 1. Outage phase
    r_down = client.get("/api/prediction/TCS")
    assert r_down.status_code == 200
    assert r_down.json()["source"] == "LOCAL_HEURISTIC"

    st_down = client.get("/api/prediction/status").json()
    flag_down = (
        st_down.get("sidecar_reachable")
        if "sidecar_reachable" in st_down
        else st_down.get("sidecar_active")
        if "sidecar_active" in st_down
        else (st_down.get("ml_sidecar") or {}).get("reachable")
    )
    assert flag_down is False

    # 2. Recovery phase
    state["healthy"] = True
    ml_client.reset_ml_sidecar_state()

    st_up = client.get("/api/prediction/status").json()
    flag_up = (
        st_up.get("sidecar_reachable")
        if "sidecar_reachable" in st_up
        else st_up.get("sidecar_active")
        if "sidecar_active" in st_up
        else (st_up.get("ml_sidecar") or {}).get("reachable")
    )
    assert flag_up is True

    r_up = client.get("/api/prediction/TCS?force=true")
    assert r_up.status_code == 200
    assert r_up.json()["source"] == "ML_SIDECAR"


def test_t4_03_flash_crash_anomaly_veto_full_stack(
    monkeypatch,
    api_client_factory,
    market_feed_registry,
    isolated_models_dir,
    mount_box_b_sidecar,
):
    """T4-03: Flash-crash bar causes Box B SEVERE_ANOMALY veto -> Box A emits SKIP/HOLD, never UP/DOWN."""
    crash_df = make_flash_crash_ohlcv(260)
    fit_minimal_tabular_stack(isolated_models_dir, crash_df.iloc[:-1])
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    mount_box_b_sidecar(use_real_ml_server=True, token="t403-token")

    market_feed_registry["VEDL"] = crash_df
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/VEDL")
    assert resp.status_code == 200
    data = resp.json()

    assert data["is_vetoed"] is True
    assert data["direction"] in {"SKIP", "HOLD"}
    assert data["direction"] not in {"UP", "DOWN"}


def test_t4_04_newly_listed_ipo_under_60_bars_end_to_end(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """T4-04: 28-bar newly listed IPO short-circuits before Box B with full IPO metadata."""
    sidecar_calls = {"count": 0}

    def _spy(request: httpx.Request) -> httpx.Response:
        sidecar_calls["count"] += 1
        return httpx.Response(200, json={"direction": "UP", "confidence": 80.0})

    market_feed_registry["NEWIPO"] = make_insufficient_ohlcv(28)
    mount_box_b_sidecar(handler=_spy)
    client = api_client_factory(lightweight=True)

    resp = client.get("/api/prediction/NEWIPO")
    assert resp.status_code == 200
    data = resp.json()

    assert sidecar_calls["count"] == 0
    assert data["status"] == "INSUFFICIENT_DATA"
    assert data["direction"] is None
    assert data["available_bars"] == 28
    assert data["required_bars"] == 60
    assert data["bars_remaining"] == 32
    assert isinstance(data["listing_range"], dict)


def test_t4_05_batch_watchlist_force_refresh_and_walk_forward_audit(
    api_client_factory, market_feed_registry
):
    """T4-05: Multi-symbol batch + walk-forward audit (full & lightweight) + force_refresh cycle."""
    market_feed_registry["BULL_W"] = make_uptrend_ohlcv(260)
    market_feed_registry["BEAR_W"] = make_downtrend_ohlcv(260)
    market_feed_registry["FLAT_W"] = make_sideways_ohlcv(260)
    market_feed_registry["IPO_W"] = make_insufficient_ohlcv(30)

    full_client = api_client_factory(lightweight=False)
    b1 = full_client.post(
        "/api/prediction/batch",
        json={"symbols": ["BULL_W", "BEAR_W", "FLAT_W", "IPO_W"], "force_refresh": False},
    )
    assert b1.status_code == 200
    p1 = b1.json()["predictions"]
    assert p1["BULL_W"]["direction"] == "UP"
    assert p1["BEAR_W"]["direction"] == "DOWN"
    assert p1["IPO_W"]["status"] == "INSUFFICIENT_DATA"

    # Walk-forward audit in full mode
    v_full = full_client.get("/api/prediction/validation-metrics?symbol=BULL_W")
    assert v_full.status_code == 200
    assert v_full.json()["status"] == "VALIDATED"
    assert v_full.json()["embargo_verified"] is True

    # Walk-forward audit in lightweight mode (must return 200 persisted or unavailable, not 409)
    lw_client = api_client_factory(lightweight=True)
    v_lw = lw_client.get("/api/prediction/validation-metrics?symbol=BULL_W")
    assert v_lw.status_code == 200

    # Force refresh batch produces updated timestamps
    time.sleep(0.02)
    b2 = lw_client.post(
        "/api/prediction/batch",
        json={"symbols": ["BULL_W", "BEAR_W"], "force_refresh": True},
    )
    assert b2.status_code == 200
    p2 = b2.json()["predictions"]
    assert p2["BULL_W"]["prediction_timestamp"] != p1["BULL_W"]["prediction_timestamp"]
