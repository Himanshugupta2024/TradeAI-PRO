"""Tier 1 & Tier 2 E2E tests for Feature F5 (Box A / Box B Sidecar & Lightweight Mode Fusion)."""

from __future__ import annotations

import httpx
import pytest

from tests.e2e_ai_forecast.conftest import (
    fit_minimal_tabular_stack,
    make_uptrend_ohlcv,
)


def test_f5_t1_box_b_health_live_and_health_contract(box_b_client):
    """F5-T1-01: Box B /health/live and /health expose expected liveness and telemetry schema."""
    live = box_b_client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}

    health = box_b_client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["service"] == "ml_sidecar"
    assert isinstance(body["models_ready"], bool)
    assert isinstance(body["memory_rss_mb"], (int, float))
    assert body["memory_rss_mb"] >= 0
    assert isinstance(body["uptime_seconds"], (int, float))
    assert body["uptime_seconds"] >= 0
    assert isinstance(body["models"], dict)


def test_f5_t1_box_b_infer_happy_path_with_valid_token(
    monkeypatch, box_b_client, isolated_models_dir
):
    """F5-T1-02: Box B POST /infer with valid X-Internal-Token returns ML_SIDECAR forecast."""
    from api.ml_client import serialize_df

    df = make_uptrend_ohlcv(260)
    fit_minimal_tabular_stack(isolated_models_dir, df)
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "e2e-token-ok")

    resp = box_b_client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": serialize_df(df), "offline": True},
        headers={"X-Internal-Token": "e2e-token-ok"},
    )
    assert resp.status_code == 200
    data = resp.json()
    # Since 35c34f4, Box B preserves honest model_source (`STATISTICAL_ML_GATED` when gated)
    # and reports transport separately via `worker_source == "ML_SIDECAR"`.
    assert data.get("worker_source") == "ML_SIDECAR"
    assert data["source"] in {"ML_SIDECAR", "STATISTICAL_ML_GATED"}
    assert data["direction"] in {"UP", "DOWN", "NEUTRAL", "SKIP"}
    assert 0.0 <= float(data["confidence"]) <= 100.0
    assert 0.0 <= float(data["prob_up"]) <= 100.0
    assert 0.0 <= float(data["prob_down"]) <= 100.0


def test_f5_t1_box_a_lightweight_fuses_box_b_sidecar(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """F5-T1-03: Box A lightweight mode fuses Box B /infer into GET /api/prediction/{symbol}."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)

    def _bull_sidecar(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "direction": "UP",
                "confidence": 74.0,
                "prob_up": 78.0,
                "prob_down": 22.0,
                "is_vetoed": False,
                "anomaly_tier": "CLEAN",
                "model_votes": {
                    "xgboost": {"direction": "UP", "confidence": 72.0},
                    "lightgbm": {"direction": "UP", "confidence": 76.0},
                },
            },
        )

    mount_box_b_sidecar(handler=_bull_sidecar)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/RELIANCE")
    assert resp.status_code == 200
    data = resp.json()

    assert data["source"] == "ML_SIDECAR"
    assert "sidecar" in str(data.get("model_version", "")).lower() or data.get("model_version")
    probs = data["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0
    assert probs["up"] > probs["down"]


def test_f5_t1_box_a_full_mode_accepts_ml_ensemble(
    api_client_factory, market_feed_registry, isolated_models_dir, monkeypatch
):
    """F5-T1-04: Box A full mode (LIGHTWEIGHT_API_MODE=false) preserves ML_ENSEMBLE provenance."""
    import agents.ai_engine.ensemble as ens_mod

    monkeypatch.setattr(
        ens_mod,
        "_get_cached_ml_gate",
        lambda ttl_sec=60.0: {
            "approved": True,
            "ml_weight": 1.0,
            "badge": "Test Approved Gate",
            "reasons": [],
            "metrics": {},
        },
    )
    df = make_uptrend_ohlcv(260)
    market_feed_registry["RELIANCE"] = df
    fit_minimal_tabular_stack(isolated_models_dir, df)

    client = api_client_factory(lightweight=False)
    resp = client.get("/api/prediction/RELIANCE?force=true")
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] == "PREDICTION_ACTIVE"
    assert data["source"] == "ML_ENSEMBLE"
    probs = data["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0


def test_f5_t1_box_a_degrades_to_local_heuristic_when_sidecar_unreachable(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """F5-T1-05: Unreachable Box B degrades cleanly to HTTP 200 LOCAL_HEURISTIC."""
    market_feed_registry["TCS"] = make_uptrend_ohlcv(260)

    def _down_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "sidecar sleeping"})

    mount_box_b_sidecar(handler=_down_handler)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/TCS")
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] == "PREDICTION_ACTIVE"
    assert data["source"] == "LOCAL_HEURISTIC"
    probs = data["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0


def test_f5_t1_api_prediction_status_truthfully_probes_box_b_health(
    monkeypatch, api_client_factory
):
    """F5-T1-06: GET /api/prediction/status reflects truthful Box B /health reachability."""
    import api.ml_client as ml_client

    sidecar_state = {"up": True}
    orig_async_client = httpx.AsyncClient
    orig_sync_client = httpx.Client

    def _health_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            if sidecar_state["up"]:
                return httpx.Response(200, json={"status": "ok", "models_ready": True})
            return httpx.Response(503, json={"status": "unavailable"})
        return httpx.Response(404)

    class _PatchedAsyncClient(orig_async_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(_health_handler))
            super().__init__(*args, **kwargs)

    class _PatchedSyncClient(orig_sync_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(_health_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setenv("ML_SIDECAR_URL", "http://ml-sidecar.test")
    monkeypatch.setattr(ml_client, "ML_SIDECAR_URL", "http://ml-sidecar.test")
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedAsyncClient)
    monkeypatch.setattr(httpx, "Client", _PatchedSyncClient)

    client = api_client_factory(lightweight=True)

    # Reachable Box B
    sidecar_state["up"] = True
    up_resp = client.get("/api/prediction/status")
    assert up_resp.status_code == 200
    up_data = up_resp.json()
    up_flag = (
        up_data.get("sidecar_reachable")
        if "sidecar_reachable" in up_data
        else up_data.get("sidecar_active")
        if "sidecar_active" in up_data
        else (up_data.get("ml_sidecar") or {}).get("reachable")
    )
    assert up_flag is True

    # Unreachable Box B (must NOT report True just because ML_SIDECAR_URL is set)
    sidecar_state["up"] = False
    dn_resp = client.get("/api/prediction/status")
    assert dn_resp.status_code == 200
    dn_data = dn_resp.json()
    dn_flag = (
        dn_data.get("sidecar_reachable")
        if "sidecar_reachable" in dn_data
        else dn_data.get("sidecar_active")
        if "sidecar_active" in dn_data
        else (dn_data.get("ml_sidecar") or {}).get("reachable")
    )
    assert dn_flag is False


def test_f5_t2_box_b_infer_fail_closed_when_token_unset(monkeypatch, box_b_client):
    """F5-T2-01: Box B /infer returns 503 fail-closed if ML_INTERNAL_TOKEN is unset."""
    from api.ml_client import serialize_df

    monkeypatch.delenv("ML_INTERNAL_TOKEN", raising=False)
    df = make_uptrend_ohlcv(80)
    resp = box_b_client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": serialize_df(df)},
        headers={"X-Internal-Token": "any-token"},
    )
    assert resp.status_code == 503


def test_f5_t2_box_b_infer_rejects_missing_or_wrong_token(monkeypatch, box_b_client):
    """F5-T2-02: Box B /infer returns 403 for missing or mismatched X-Internal-Token."""
    from api.ml_client import serialize_df

    monkeypatch.setenv("ML_INTERNAL_TOKEN", "secret-xyz")
    df = make_uptrend_ohlcv(80)
    payload = {"symbol": "RELIANCE", "df_json": serialize_df(df)}

    r_missing = box_b_client.post("/infer", json=payload)
    r_wrong = box_b_client.post("/infer", json=payload, headers={"X-Internal-Token": "bad"})
    assert r_missing.status_code == 403
    assert r_wrong.status_code == 403


def test_f5_t2_box_b_infer_rejects_empty_or_malformed_df_json(monkeypatch, box_b_client):
    """F5-T2-03: Box B /infer returns 400 on empty df/df_json and 422 on malformed JSON."""
    from api.ml_client import serialize_df

    monkeypatch.setenv("ML_INTERNAL_TOKEN", "secret-xyz")
    headers = {"X-Internal-Token": "secret-xyz"}

    r_empty_str = box_b_client.post("/infer", json={"symbol": "X", "df_json": ""}, headers=headers)
    assert r_empty_str.status_code == 400

    empty_df = make_uptrend_ohlcv(10).iloc[0:0]
    r_empty_df = box_b_client.post(
        "/infer", json={"symbol": "X", "df_json": serialize_df(empty_df)}, headers=headers
    )
    assert r_empty_df.status_code == 400

    r_bad_json = box_b_client.post(
        "/infer", json={"symbol": "X", "df_json": "{not-valid-split"}, headers=headers
    )
    assert r_bad_json.status_code == 422


def test_f5_t2_box_a_circuit_breaker_trips_after_consecutive_failures(
    monkeypatch, mount_box_b_sidecar
):
    """F5-T2-04: Box A ML client opens circuit breaker after ML_SIDECAR_FAILURES_TO_TRIP errors."""
    import api.ml_client as ml_client

    calls = {"count": 0}

    def _err_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500, json={"detail": "boom"})

    monkeypatch.setattr(ml_client, "ML_SIDECAR_FAILURES_TO_TRIP", 2)
    mount_box_b_sidecar(handler=_err_handler)
    df = make_uptrend_ohlcv(80)

    assert ml_client.infer_remote_sync("SYM1", df) is None
    assert ml_client.infer_remote_sync("SYM1", df) is None
    calls_before_open = calls["count"]
    assert calls_before_open == 2

    # 3rd call must short-circuit without invoking transport
    assert ml_client.infer_remote_sync("SYM1", df) is None
    assert calls["count"] == calls_before_open


def test_f5_t2_box_a_recursion_guard_when_service_role_ml_sidecar(
    monkeypatch, mount_box_b_sidecar
):
    """F5-T2-05: SERVICE_ROLE=ml_sidecar prevents remote inference recursion (zero HTTP calls)."""
    import api.ml_client as ml_client

    calls = {"count": 0}

    def _counting_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json={"direction": "UP", "confidence": 70.0})

    mount_box_b_sidecar(handler=_counting_handler)
    monkeypatch.setenv("SERVICE_ROLE", "ml_sidecar")

    df = make_uptrend_ohlcv(80)
    assert ml_client.infer_remote_sync("RELIANCE", df) is None
    assert calls["count"] == 0


def test_f5_t2_box_b_veto_skip_propagates_to_box_a(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """F5-T2-06: Box B SKIP / is_vetoed=True propagates into Box A API response."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)

    def _veto_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "direction": "SKIP",
                "is_vetoed": True,
                "anomaly_tier": "SEVERE_ANOMALY",
                "confidence": 0.0,
                "prob_up": 70.0,
                "prob_down": 30.0,
            },
        )

    mount_box_b_sidecar(handler=_veto_handler)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/RELIANCE")
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_vetoed"] is True
    assert data["direction"] in {"SKIP", "HOLD"}
