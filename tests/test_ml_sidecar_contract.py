"""
Unit tests for the ML Inference Sidecar (Box B) and ML Client (Box A) Contract.
Verifies DataFrame serialization, naive-IST datetime preservation, authentication,
fail-closed security, cheap liveness, fail-open fallback behavior, and PyTorch isolation.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api.ml_client import serialize_df, deserialize_df
from ml_server import app


def _create_sample_df(n_bars: int = 260) -> pd.DataFrame:
    base_time = datetime(2026, 11, 16, 9, 15)
    dates = [base_time + timedelta(minutes=5 * i) for i in range(n_bars)]
    data = {
        "timestamp": dates,
        "open": [100.0 + i * 0.1 for i in range(n_bars)],
        "high": [102.0 + i * 0.1 for i in range(n_bars)],
        "low": [99.0 + i * 0.1 for i in range(n_bars)],
        "close": [101.0 + i * 0.1 for i in range(n_bars)],
        "volume": [1000 + i * 10 for i in range(n_bars)],
        "rsi": [55.0 for _ in range(n_bars)],
        "ema_20": [100.5 + i * 0.1 for i in range(n_bars)],
        "ema_50": [99.5 + i * 0.1 for i in range(n_bars)],
        "ema_200": [95.0 + i * 0.1 for i in range(n_bars)],
    }
    return pd.DataFrame(data)


def test_df_serialization_roundtrip_equality_250_bars():
    df = _create_sample_df(260)
    serialized = serialize_df(df, max_rows=250)
    recovered = deserialize_df(serialized)

    assert len(recovered) == 250
    assert list(recovered.columns) == list(df.columns)
    assert (recovered["close"].values == df["close"].tail(250).values).all()
    assert recovered["timestamp"].iloc[0] == df["timestamp"].iloc[-250]


def test_df_serialization_datetime_index_roundtrip():
    base_time = datetime(2026, 11, 16, 9, 15)
    dates = [base_time + timedelta(minutes=5 * i) for i in range(30)]
    df = pd.DataFrame(
        {"close": [100.0 + i for i in range(30)], "volume": [1000 for _ in range(30)]},
        index=pd.DatetimeIndex(dates),
    )
    serialized = serialize_df(df, max_rows=25)
    recovered = deserialize_df(serialized)

    assert len(recovered) == 25
    assert (recovered.index == df.index[-25:]).all()


def test_ml_server_cheap_liveness():
    """Verify /health/live is ultra-lightweight and returns in microseconds."""
    client = TestClient(app)
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json() == {"status": "alive"}


def test_ml_server_health_endpoint():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["service"] == "ml_sidecar"
    assert "memory_rss_mb" in data
    assert "models" in data


def test_ml_server_infer_fail_closed_auth(monkeypatch):
    client = TestClient(app)
    df = _create_sample_df(60)
    df_json = serialize_df(df)

    # 1. When ML_INTERNAL_TOKEN is NOT set on server -> 503 Service Unavailable (Fail closed!)
    monkeypatch.delenv("ML_INTERNAL_TOKEN", raising=False)
    resp = client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": df_json},
        headers={"X-Internal-Token": "some-token"},
    )
    assert resp.status_code == 503
    assert "Sidecar auth misconfigured" in resp.json()["detail"]

    # 2. When ML_INTERNAL_TOKEN is set, but caller provides wrong token -> 403 Forbidden
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "super-secret-pass-123")
    resp = client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": df_json},
        headers={"X-Internal-Token": "wrong-token"},
    )
    assert resp.status_code == 403

    # 3. When caller provides missing token -> 403 Forbidden
    resp = client.post("/infer", json={"symbol": "RELIANCE", "df_json": df_json})
    assert resp.status_code == 403

    # 4. Valid token -> 200 OK
    resp = client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": df_json},
        headers={"X-Internal-Token": "super-secret-pass-123"},
    )
    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["worker_source"] == "ML_SIDECAR"
    assert res_data["model_source"] == "STATISTICAL_ML_GATED"
    assert res_data["source"] == "STATISTICAL_ML_GATED"
    assert "direction" in res_data
    assert "confidence" in res_data


def test_ml_server_infer_empty_payload(monkeypatch):
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "test-token")
    client = TestClient(app)
    resp = client.post(
        "/infer",
        json={"symbol": "RELIANCE", "df_json": ""},
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 400


def test_ensemble_lightweight_fallback_honesty(monkeypatch):
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true")
    monkeypatch.delenv("ML_SIDECAR_URL", raising=False)

    from agents.ai_engine.ensemble import predict_advanced
    df = _create_sample_df(60)
    result = predict_advanced(df, symbol="TEST_FALLBACK", force_refresh=True)

    assert result["source"] == "LOCAL_HEURISTIC"
    assert result["lightweight_mode"] is True
    assert "direction" in result
    assert "confidence" in result


def test_ensemble_remote_sidecar_routing(monkeypatch):
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true")
    monkeypatch.setenv("ML_SIDECAR_URL", "http://mock-ml-sidecar.local")

    mock_response = {
        "direction": "UP",
        "confidence": 84.5,
        "calibrated_trade_win_probability": 84.5,
        "source": "ML_SIDECAR",
    }

    import api.ml_client as mlc
    monkeypatch.setattr(mlc, "infer_remote_sync", lambda symbol, df, timeout=None: mock_response)

    from agents.ai_engine.ensemble import predict_advanced
    df = _create_sample_df(60)
    result = predict_advanced(df, symbol="TEST_MOCK_SIDECAR", force_refresh=True)

    assert result["source"] == "ML_SIDECAR"
    assert result["direction"] == "UP"
    assert result["confidence"] == 84.5


def test_pytorch_guard_prevents_torch_import(monkeypatch):
    monkeypatch.setenv("ENABLE_PYTORCH_MODELS", "false")
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")

    from agents.ai_engine.ensemble import predict_advanced
    df = _create_sample_df(60)
    result = predict_advanced(df, symbol="TEST_TORCH_GUARD", force_refresh=True)

    votes = result.get("model_votes", {})
    assert votes.get("lstm") is None


def test_get_model_status_sidecar_awareness(monkeypatch):
    from unittest.mock import MagicMock
    import api.ml_client as mlc
    from agents.ai_engine.ensemble import get_model_status

    mlc.reset_ml_sidecar_state()
    monkeypatch.delenv("SERVICE_ROLE", raising=False)
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true")
    monkeypatch.setattr(mlc, "ML_SIDECAR_HEALTH_TTL_SEC", 30.0)

    get_calls = {"n": 0}
    probe_state = {"status_code": 200, "payload": {}}

    def fake_get(url, timeout=None):
        get_calls["n"] += 1
        resp = MagicMock()
        resp.status_code = probe_state["status_code"]
        resp.json.return_value = probe_state["payload"]
        return resp

    mock_client = MagicMock()
    mock_client.get = fake_get
    monkeypatch.setattr(mlc, "_get_sync_client", lambda to: mock_client)

    # 1. Reachable + models_ready -> reports real model flags from Box B + TTL cache avoids repeat GET
    monkeypatch.setenv("ML_SIDECAR_URL", "https://mock-box-b.example")
    probe_state["status_code"] = 200
    probe_state["payload"] = {
        "status": "ok",
        "models_ready": True,
        "models": {
            "xgboost": True,
            "lightgbm": True,
            "lstm": False,
            "logistic": True,
            "meta_learner": True,
            "calibrator": True,
        },
    }
    status_live = get_model_status()
    status_cached = get_model_status()
    assert get_calls["n"] == 1
    assert status_live["sidecar_active"] is True
    assert status_live["sidecar_reachable"] is True
    assert status_live["active_inference_mode"] == "ML_SIDECAR_ENSEMBLE"
    assert status_live["fitted_count"] == 3
    assert "3/4 ML" in status_live["badge_short"]
    assert "XGBoost" in status_live["badge_text"]
    assert status_live["models_executing"]["xgboost"] is True
    assert status_live["models_executing"]["lightgbm"] is True
    assert status_live["models_executing"]["lstm"] is False
    assert status_live["last_inference"] is None
    assert status_cached["sidecar_active"] is True

    # 2. HTTP 503 (e.g. Render Service Suspended) -> honest fallback, sidecar_active=False
    mlc.reset_ml_sidecar_state()
    probe_state["status_code"] = 503
    probe_state["payload"] = {}
    status_503 = get_model_status()
    assert status_503["sidecar_active"] is False
    assert status_503["sidecar_configured"] is True
    assert status_503["sidecar_reachable"] is False
    assert status_503["sidecar_error"] == "HTTP 503"
    assert status_503["active_inference_mode"] == "LIGHTWEIGHT_BASELINE"
    assert status_503["models_executing"]["xgboost"] is False
    assert "HTTP 503" in status_503["badge_text"]
    assert "Offline" in status_503["badge_short"]

    # 3. Reachable 200 but models_ready=False -> warming, not active
    mlc.reset_ml_sidecar_state()
    probe_state["status_code"] = 200
    probe_state["payload"] = {"status": "ok", "models_ready": False, "models": {}}
    status_warming = get_model_status()
    assert status_warming["sidecar_active"] is False
    assert status_warming["sidecar_reachable"] is True
    assert status_warming["sidecar_models_ready"] is False
    assert status_warming["sidecar_error"] == "models_warming"

    # 4. Open circuit skips HTTP GET
    mlc.reset_ml_sidecar_state()
    calls_before = get_calls["n"]
    mlc._record_sidecar_failure("TEST", RuntimeError("down"))
    mlc._record_sidecar_failure("TEST", RuntimeError("down"))
    status_open = get_model_status()
    assert get_calls["n"] == calls_before
    assert status_open["sidecar_active"] is False
    assert "down" in (status_open["sidecar_error"] or "")

    # 5. Without ML_SIDECAR_URL set -> no network call, lightweight fallback
    mlc.reset_ml_sidecar_state()
    calls_before = get_calls["n"]
    monkeypatch.delenv("ML_SIDECAR_URL", raising=False)
    status_fallback = get_model_status()
    assert get_calls["n"] == calls_before
    assert status_fallback.get("sidecar_active") is False
    assert status_fallback.get("sidecar_configured") is False
    assert "Lightweight" in status_fallback["mode"]
    assert "⚡" in status_fallback["badge_short"]


def test_ml_client_retry_on_503_and_circuit_cooldown(monkeypatch):
    """Transient 503 retries once; repeated failures open cooldown circuit without stalling."""
    from unittest.mock import MagicMock
    import api.ml_client as mlc

    mlc.reset_ml_sidecar_state()
    monkeypatch.delenv("SERVICE_ROLE", raising=False)
    monkeypatch.setenv("ML_SIDECAR_URL", "http://mock-box-b.local")
    monkeypatch.setattr(mlc, "ML_SIDECAR_FAILURES_TO_TRIP", 2)
    monkeypatch.setattr(mlc, "ML_SIDECAR_COOLDOWN_SEC", 60.0)

    df = _create_sample_df(60)
    calls = {"n": 0}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls["n"] += 1
        resp = MagicMock()
        if calls["n"] == 1:
            resp.status_code = 503
            resp.text = "waking"
        else:
            resp.status_code = 200
            resp.json.return_value = {"direction": "UP", "confidence": 72.0}
        return resp

    mock_client = MagicMock()
    mock_client.post = fake_post
    monkeypatch.setattr(mlc, "_get_sync_client", lambda to: mock_client)

    res = mlc.infer_remote_sync("RELIANCE", df)
    assert res is not None and res["confidence"] == 72.0
    assert calls["n"] == 2

    # Now induce failures to trip cooldown breaker
    calls["n"] = 0

    def always_timeout(url, json=None, headers=None, timeout=None):
        calls["n"] += 1
        raise mlc.httpx.ReadTimeout("timed out")

    mock_client.post = always_timeout
    assert mlc.infer_remote_sync("TCS", df) is None
    assert mlc.infer_remote_sync("INFY", df) is None
    assert calls["n"] == 2  # tripped after 2nd failure

    # Subsequent calls short-circuit instantaneously without HTTP POST
    assert mlc.infer_remote_sync("HDFCBANK", df) is None
    assert calls["n"] == 2


def test_ml_health_reports_models_ready_and_keep_alive_window(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from api.app import _in_sidecar_warm_window

    client = TestClient(app)
    data = client.get("/health").json()
    assert isinstance(data.get("models_ready"), bool)

    ist = timezone(timedelta(hours=5, minutes=30))
    mon_open = datetime(2026, 11, 23, 10, 0, tzinfo=ist)
    mon_night = datetime(2026, 11, 23, 22, 0, tzinfo=ist)
    sun_morning = datetime(2026, 11, 22, 10, 0, tzinfo=ist)

    monkeypatch.setenv("SIDECAR_MARKET_HOURS_ONLY", "true")
    assert _in_sidecar_warm_window(mon_open) is True
    assert _in_sidecar_warm_window(mon_night) is False
    assert _in_sidecar_warm_window(sun_morning) is False

    monkeypatch.setenv("SIDECAR_MARKET_HOURS_ONLY", "false")
    assert _in_sidecar_warm_window(mon_night) is True


def test_ml_server_sync_endpoint_auth_and_reload(monkeypatch):
    import ml_server

    client = TestClient(app)

    # 1. Missing ML_INTERNAL_TOKEN -> 503 fail closed
    monkeypatch.delenv("ML_INTERNAL_TOKEN", raising=False)
    r_503 = client.post("/models/sync", json={"force": False})
    assert r_503.status_code == 503

    # 2. Wrong token -> 403
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "sidecar-sync-secret")
    r_403 = client.post("/models/sync", headers={"X-Internal-Token": "bad"})
    assert r_403.status_code == 403

    # 3. Valid token calls _sync_and_reload and returns 200
    called = {}

    def _fake_sync_and_reload(force: bool = False):
        called["force"] = force
        return {"sync": {"ok": True, "applied": True, "version": "v_test"}, "reloaded": True}

    monkeypatch.setattr(ml_server, "_sync_and_reload", _fake_sync_and_reload)
    r_200 = client.post("/models/sync", json={"force": True}, headers={"X-Internal-Token": "sidecar-sync-secret"})
    assert r_200.status_code == 200
    assert called["force"] is True
    assert r_200.json()["reloaded"] is True


def test_ml_server_startup_warmup_runs_sync_when_configured(monkeypatch):
    import ml_server
    import api.model_sync as ms
    from agents.ai_engine.model_registry import get_model_registry

    sync_calls = {"n": 0}

    def _fake_sync():
        sync_calls["n"] += 1
        return {"ok": True, "applied": False, "reason": "up_to_date"}

    monkeypatch.setenv("ML_SYNC_ON_STARTUP", "true")
    monkeypatch.setattr(ms, "sync_from_db", _fake_sync)
    reg = get_model_registry()
    monkeypatch.setattr(reg, "warmup_all", lambda: {"warmed_up": True})

    ml_server._run_model_warmup()
    assert sync_calls["n"] == 1

    # /health/live remains ultra-lightweight even after sync wiring
    client = TestClient(app)
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}


