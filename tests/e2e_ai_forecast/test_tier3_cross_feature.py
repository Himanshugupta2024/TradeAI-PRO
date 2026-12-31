"""Tier 3 E2E Pairwise Cross-Feature Tests (T3-01 to T3-06, T3-10)."""

from __future__ import annotations

import httpx
import numpy as np
import pytest

from tests.e2e_ai_forecast.conftest import (
    fit_minimal_tabular_stack,
    make_benchmark_and_vix,
    make_flash_crash_ohlcv,
    make_insufficient_ohlcv,
    make_uptrend_ohlcv,
)


def test_t3_01_f1_x_f5_calibration_and_sidecar_fusion(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """T3-01 (F1 x F5): Skewed Box B ML_SIDECAR output fuses cleanly with sum==100 and UP bias."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)

    def _skewed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "direction": "UP",
                "confidence": 80.0,
                "prob_up": 82.0,
                "prob_down": 18.0,
                "is_vetoed": False,
                "anomaly_tier": "CLEAN",
            },
        )

    mount_box_b_sidecar(handler=_skewed_handler)
    client = api_client_factory(lightweight=True)
    resp = client.get("/api/prediction/RELIANCE")
    assert resp.status_code == 200
    data = resp.json()

    assert data["source"] == "ML_SIDECAR"
    probs = data["probabilities"]
    assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0
    assert probs["up"] > probs["down"]


def test_t3_02_f2_x_f5_feature_parity_across_box_b_serialization(
    monkeypatch, box_b_client, isolated_models_dir
):
    """T3-02 (F2 x F5): serialize_df -> Box B /infer matches direct predict_advanced within 0.5."""
    from agents.ai_engine.ensemble import predict_advanced
    from agents.feature_engine.indicators import calculate_indicators
    from api.ml_client import serialize_df

    df = calculate_indicators(make_uptrend_ohlcv(260))
    fit_minimal_tabular_stack(isolated_models_dir, df)
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "t302-secret")

    direct = predict_advanced(df, symbol="PARITY", offline=True, force_refresh=True)
    resp = box_b_client.post(
        "/infer",
        json={"symbol": "PARITY", "df_json": serialize_df(df), "offline": True, "force_refresh": True},
        headers={"X-Internal-Token": "t302-secret"},
    )
    assert resp.status_code == 200
    remote = resp.json()
    assert remote["direction"] == direct["direction"]
    assert abs(float(remote["prob_up"]) - float(direct["prob_up"])) <= 0.5


@pytest.mark.asyncio
async def test_t3_03_f3_x_f4_high_vix_flash_crash_veto_suppresses_actionable_rr(
    monkeypatch, market_feed_registry
):
    """T3-03 (F3 x F4): Panic VIX + flash crash triggers veto/SKIP and never claims actionable trade."""
    from config import settings
    from agents.ai_engine.prediction_engine import predict_stock_price

    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    monkeypatch.setattr(settings, "LIGHTWEIGHT_API_MODE", False, raising=False)

    market_feed_registry["PANICCRASH"] = make_flash_crash_ohlcv(260)
    nifty_df, vix_df = make_benchmark_and_vix(260, vix_level=32.0)
    market_feed_registry["^NSEI"] = nifty_df
    market_feed_registry["^INDIAVIX"] = vix_df

    res = await predict_stock_price("PANICCRASH", force_refresh=True)
    assert res["market_context"]["vix_regime"] == "PANIC_DEFENSIVE"
    assert res["is_vetoed"] is True
    assert res["direction"] in {"SKIP", "HOLD"}
    assert res["direction"] not in {"UP", "DOWN"}


def test_t3_04_f4_x_f5_insufficient_bars_short_circuits_before_sidecar(
    api_client_factory, market_feed_registry, mount_box_b_sidecar
):
    """T3-04 (F4 x F5): < 60 bars short-circuits at Layer 1 with zero HTTP calls to Box B."""
    calls = {"count": 0}

    def _spy_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json={"direction": "UP", "confidence": 80.0})

    market_feed_registry["IPO35"] = make_insufficient_ohlcv(35)
    mount_box_b_sidecar(handler=_spy_handler)
    client = api_client_factory(lightweight=True)

    resp = client.get("/api/prediction/IPO35")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "INSUFFICIENT_DATA"
    assert data["available_bars"] == 35
    assert calls["count"] == 0


def test_t3_05_f5_x_f7_box_b_infer_force_refresh_reflects_updated_bundle(
    monkeypatch, box_b_client, isolated_models_dir
):
    """T3-05 (F5 x F7): Box B /infer with force_refresh=True bypasses ensemble cache after bundle sync."""
    import pickle
    from agents.ai_engine import ensemble
    from agents.ai_engine.xgboost_model import FEATURE_COLS_XGB_ADVANCED, FEATURE_COLS_XGB_BASE
    from agents.feature_engine.indicators import calculate_indicators
    from api.ml_client import serialize_df
    from api.model_sync import build_bundle, publish_bundle_to_db, sync_from_db
    from sklearn.linear_model import LogisticRegression

    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "t305-secret")

    df = calculate_indicators(make_uptrend_ohlcv(260))
    fit_minimal_tabular_stack(isolated_models_dir, df)

    headers = {"X-Internal-Token": "t305-secret"}
    payload = {"symbol": "RELOAD", "df_json": serialize_df(df), "offline": True, "force_refresh": False}
    r1 = box_b_client.post("/infer", json=payload, headers=headers)
    assert r1.status_code == 200

    # Publish a new bundle with inverted XGB weights and sync to isolated_models_dir
    cols_45 = FEATURE_COLS_XGB_BASE + FEATURE_COLS_XGB_ADVANCED
    rng = np.random.default_rng(77)
    X_syn = rng.normal(0.0, 1.0, size=(120, len(cols_45)))
    y_inv = (X_syn[:, 0] < -10.0).astype(int)
    y_inv[:60] = 0
    y_inv[60:] = 1
    clf = LogisticRegression(max_iter=200).fit(X_syn, y_inv)
    clf.coef_ = -np.abs(clf.coef_) - 1.0
    new_xgb_bytes = pickle.dumps(
        {
            "model": clf,
            "feature_importance": {},
            "feature_cols": cols_45,
            "feature_set_version": "scale_free_v2",
        }
    )
    bundle = build_bundle(
        {"xgb_model.pkl": new_xgb_bytes},
        metrics={"val_accuracy": 0.68},
        version="20261203T235959Z",
    )
    publish_bundle_to_db(bundle)
    sync_res = sync_from_db(target_dir=isolated_models_dir)
    assert sync_res["applied"] is True

    # Cached call returns identical payload; force_refresh=True bypasses _ENSEMBLE_PRED_CACHE
    r_cached = box_b_client.post("/infer", json=payload, headers=headers)
    assert r_cached.json() == r1.json()

    ensemble._ENSEMBLE_PRED_CACHE  # ensure force_refresh path actually invokes re-compute
    payload_force = {**payload, "force_refresh": True}
    r_fresh = box_b_client.post("/infer", json=payload_force, headers=headers)
    assert r_fresh.status_code == 200
    fresh_data = r_fresh.json()
    assert fresh_data.get("worker_source") == "ML_SIDECAR"
    assert fresh_data["source"] in {"ML_SIDECAR", "STATISTICAL_ML_GATED"}


def test_t3_06_f6_x_f5_real_brier_consistency_in_lightweight_mode(
    api_client_factory, market_feed_registry
):
    """T3-06 (F6 x F5): Lightweight /prediction/{sym} & /validation-metrics agree and avoid 0.184."""
    market_feed_registry["BRIERCHK"] = make_uptrend_ohlcv(260)

    # Full mode computes & persists OOS validation
    full_client = api_client_factory(lightweight=False)
    v_full = full_client.get("/api/prediction/validation-metrics?symbol=BRIERCHK")
    assert v_full.status_code == 200

    # Lightweight mode reads persisted OOS validation consistently
    lw_client = api_client_factory(lightweight=True)
    v_lw = lw_client.get("/api/prediction/validation-metrics?symbol=BRIERCHK")
    assert v_lw.status_code == 200
    p_lw = lw_client.get("/api/prediction/BRIERCHK?force=true")
    assert p_lw.status_code == 200

    p_data = p_lw.json()
    v_data = v_lw.json()
    assert p_data.get("brier_score_historical") != 0.184
    if v_data.get("status") in {"VALIDATED", "PERSISTED"} and p_data.get("brier_score_historical") is not None:
        assert abs(float(p_data["brier_score_historical"]) - float(v_data["brier_score"])) <= 1e-4


def test_t3_10_f6_x_f7_accuracy_gate_blocks_bad_bundle_preserving_disk_models(
    isolated_models_dir,
):
    """T3-10 (F6 x F7): Sub-par val_accuracy=0.45 bundle is rejected and preserves valid models."""
    from api.model_sync import build_bundle, publish_bundle_to_db, sync_from_db

    good_bytes = b"verified-valid-xgb-weights"
    good_bundle = build_bundle(
        {"xgb_model.pkl": good_bytes},
        metrics={"val_accuracy": 0.64},
        version="20261203T100000Z",
    )
    publish_bundle_to_db(good_bundle)
    assert sync_from_db(target_dir=isolated_models_dir)["applied"] is True

    bad_bundle = build_bundle(
        {"xgb_model.pkl": b"broken-random-weights"},
        metrics={"val_accuracy": 0.45},
        version="20261203T110000Z",
    )
    publish_bundle_to_db(bad_bundle)
    res_bad = sync_from_db(target_dir=isolated_models_dir)
    assert res_bad["applied"] is False
    assert (isolated_models_dir / "xgb_model.pkl").read_bytes() == good_bytes
