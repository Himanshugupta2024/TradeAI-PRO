"""Tier 1 & Tier 2 E2E tests for Feature F7 (Batch, Cache Force-Refresh & Model Bundle Constraints)."""

from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd
import pytest
from sklearn.dummy import DummyClassifier
from sklearn.linear_model import LogisticRegression

from tests.e2e_ai_forecast.conftest import (
    fit_minimal_tabular_stack,
    make_downtrend_ohlcv,
    make_insufficient_ohlcv,
    make_sideways_ohlcv,
    make_uptrend_ohlcv,
)


def test_f7_t1_batch_evaluates_multiple_symbols_concurrently(
    api_client_factory, market_feed_registry
):
    """F7-T1-01: POST /api/prediction/batch evaluates multiple symbols concurrently."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    market_feed_registry["TCS"] = make_sideways_ohlcv(260)
    market_feed_registry["INFY"] = make_downtrend_ohlcv(260)

    client = api_client_factory(lightweight=True)
    resp = client.post("/api/prediction/batch", json={"symbols": ["RELIANCE", "TCS", "INFY"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 3
    for sym in ("RELIANCE", "TCS", "INFY"):
        p = body["predictions"][sym]
        assert p["status"] == "PREDICTION_ACTIVE"
        probs = p["probabilities"]
        assert round(probs["up"] + probs["down"] + probs["sideways"], 1) == 100.0


def test_f7_t1_force_true_bypasses_120s_ttl_cache(
    monkeypatch, api_client_factory, market_feed_registry
):
    """F7-T1-02: ?force=true bypasses 120s cache and triggers a fresh provider fetch."""
    from data.providers.yahoo import YahooProvider

    df = make_uptrend_ohlcv(260)
    market_feed_registry["RELIANCE"] = df
    fetch_calls = {"count": 0}
    orig_get_batch = YahooProvider.get_batch_ohlcv

    async def _counting_get_batch(self, symbols, period="1y", interval="1d"):
        fetch_calls["count"] += 1
        return await orig_get_batch(self, symbols, period=period, interval=interval)

    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", _counting_get_batch)
    client = api_client_factory(lightweight=True)

    r1 = client.get("/api/prediction/RELIANCE")
    assert r1.status_code == 200
    assert fetch_calls["count"] == 1

    r2 = client.get("/api/prediction/RELIANCE")
    assert r2.status_code == 200
    assert fetch_calls["count"] == 1
    assert r2.json()["prediction_timestamp"] == r1.json()["prediction_timestamp"]

    time.sleep(0.02)
    r3 = client.get("/api/prediction/RELIANCE?force=true")
    assert r3.status_code == 200
    assert fetch_calls["count"] == 2
    assert r3.json()["prediction_timestamp"] != r1.json()["prediction_timestamp"]


def test_f7_t1_build_validate_sync_from_db_atomic_roundtrip(isolated_models_dir):
    """F7-T1-03: build_bundle -> validate_bundle -> publish_bundle_to_db -> sync_from_db roundtrip."""
    from api.model_sync import (
        MARKER_NAME,
        build_bundle,
        publish_bundle_to_db,
        sync_from_db,
        validate_bundle,
    )

    files = {
        "xgb_model.pkl": b"xgb-bytes-payload",
        "lgbm_model.pkl": b"lgbm-bytes-payload",
        "meta_learner.pkl": b"meta-bytes-payload",
        "calibrator.pkl": b"cal-bytes-payload",
        "model_meta.json": json.dumps({"feature_set_version": "scale_free_v2"}).encode("utf-8"),
    }
    bundle = build_bundle(
        files,
        metrics={"val_accuracy": 0.62},
        source="e2e_test",
        version="20261203T120000Z",
    )
    ok, reason = validate_bundle(bundle)
    assert ok is True, reason

    publish_bundle_to_db(bundle)
    sync_res = sync_from_db(target_dir=isolated_models_dir)
    assert sync_res["ok"] is True
    assert sync_res["applied"] is True
    assert (isolated_models_dir / MARKER_NAME).exists()
    assert (isolated_models_dir / "xgb_model.pkl").read_bytes() == b"xgb-bytes-payload"


def test_f7_t1_sync_from_db_idempotency_and_force_override(isolated_models_dir):
    """F7-T1-04: sync_from_db skips already-applied version unless force=True."""
    from api.model_sync import build_bundle, publish_bundle_to_db, sync_from_db

    bundle = build_bundle(
        {"model_meta.json": b'{"v": 1}'},
        metrics={"val_accuracy": 0.61},
        version="20261203T000000Z",
    )
    publish_bundle_to_db(bundle)

    first = sync_from_db(target_dir=isolated_models_dir)
    assert first["ok"] is True and first["applied"] is True

    second = sync_from_db(target_dir=isolated_models_dir)
    assert second["ok"] is True and second["applied"] is False

    forced = sync_from_db(target_dir=isolated_models_dir, force=True)
    assert forced["ok"] is True and forced["applied"] is True
    assert forced.get("backup_dir") is not None


def test_f7_t1_non_degenerate_meta_and_calibrator_on_separable_oos(tmp_path):
    """F7-T1-05: Separable OOS data produces non-degenerate MetaStackingLearner & ProbabilityCalibrator."""
    from agents.ai_engine.calibrator import ProbabilityCalibrator
    from agents.ai_engine.meta_learner import META_FEATURE_NAMES, MetaStackingLearner

    rng = np.random.default_rng(42)
    X_meta = pd.DataFrame(
        rng.uniform(0.05, 0.95, size=(120, len(META_FEATURE_NAMES))),
        columns=META_FEATURE_NAMES,
    )
    y_meta = ((X_meta["xgb_prob"] + X_meta["lgbm_prob"] + X_meta["stat_score"]) / 3.0 > 0.5).astype(int)

    meta = MetaStackingLearner(model_path=str(tmp_path / "meta.pkl"))
    meta.fit(X_meta, y_meta, save=False)
    assert meta.is_degenerate() is False

    cal = ProbabilityCalibrator(model_path=str(tmp_path / "cal.pkl"))
    cal.fit_calibration(meta._model, X_meta, y_meta, save=False)
    assert cal.is_degenerate() is False
    probs = cal.calibrate(X_meta)
    assert float(np.std(probs)) > 1e-4


def test_f7_t2_batch_empty_and_partial_failure(api_client_factory, market_feed_registry):
    """F7-T2-01: Batch handles empty symbol list and isolates insufficient-data symbols."""
    market_feed_registry["RELIANCE"] = make_uptrend_ohlcv(260)
    market_feed_registry["IPO10"] = make_insufficient_ohlcv(10)

    client = api_client_factory(lightweight=True)

    r_empty = client.post("/api/prediction/batch", json={"symbols": []})
    assert r_empty.status_code == 200
    assert r_empty.json() == {"count": 0, "predictions": {}}

    r_mix = client.post("/api/prediction/batch", json={"symbols": ["RELIANCE", "IPO10"]})
    assert r_mix.status_code == 200
    body = r_mix.json()
    assert body["count"] == 2
    assert body["predictions"]["RELIANCE"]["status"] == "PREDICTION_ACTIVE"
    assert body["predictions"]["IPO10"]["status"] == "INSUFFICIENT_DATA"


def test_f7_t2_rejects_non_whitelisted_and_path_traversal_filenames():
    """F7-T2-02: build_bundle and validate_bundle reject non-whitelisted / traversal paths."""
    from api.model_sync import build_bundle, validate_bundle

    for bad_name in ("payload.py", "../escape.pkl"):
        with pytest.raises(ValueError):
            build_bundle({bad_name: b"evil"}, metrics={"val_accuracy": 0.70})

        malformed = {
            "version": "20261203T010101Z",
            "metrics": {"val_accuracy": 0.70},
            "files": {bad_name: {"size": 4, "sha256": "abc", "data": "eJzLSM3JyQcABJgB8Q=="}},
        }
        ok, _ = validate_bundle(malformed)
        assert ok is False


def test_f7_t2_enforces_8mb_per_file_and_12mb_total_caps():
    """F7-T2-03: Bundle enforces MAX_FILE_BYTES (8MB) and MAX_TOTAL_BYTES (12MB)."""
    from api.model_sync import MAX_FILE_BYTES, build_bundle, validate_bundle

    too_big_single = b"a" * (MAX_FILE_BYTES + 1)
    with pytest.raises(ValueError):
        build_bundle({"xgb_model.pkl": too_big_single}, metrics={"val_accuracy": 0.65})

    ok_single, _ = validate_bundle(
        {
            "version": "v1",
            "metrics": {"val_accuracy": 0.65},
            "files": {"xgb_model.pkl": {"size": MAX_FILE_BYTES + 1, "sha256": "x", "data": "y"}},
        }
    )
    assert ok_single is False

    half_over = b"b" * (6_500_000)
    with pytest.raises(ValueError):
        build_bundle(
            {"xgb_model.pkl": half_over, "lgbm_model.pkl": half_over},
            metrics={"val_accuracy": 0.65},
        )


def test_f7_t2_accuracy_gate_and_sha256_integrity_rejection(isolated_models_dir):
    """F7-T2-04: val_accuracy < 0.50 and sha256 tampering are rejected without mutating disk."""
    from api.model_sync import apply_bundle, build_bundle, validate_bundle

    (isolated_models_dir / "xgb_model.pkl").write_bytes(b"good-existing-model")

    low_acc_bundle = build_bundle(
        {"xgb_model.pkl": b"weak-model"},
        metrics={"val_accuracy": 0.44},
        version="20261203T020000Z",
    )
    ok_low, _ = validate_bundle(low_acc_bundle, force=False)
    assert ok_low is False
    ok_forced, _ = validate_bundle(low_acc_bundle, force=True)
    assert ok_forced is True

    tampered = build_bundle({"xgb_model.pkl": b"real-payload"}, metrics={"val_accuracy": 0.70})
    tampered["files"]["xgb_model.pkl"]["sha256"] = "0" * 64
    res = apply_bundle(tampered, target_dir=isolated_models_dir)
    assert res["ok"] is False
    assert (isolated_models_dir / "xgb_model.pkl").read_bytes() == b"good-existing-model"


def test_f7_t2_degenerate_meta_and_calibrator_bypassed_by_ensemble(
    monkeypatch, isolated_models_dir
):
    """F7-T2-05: Degenerate meta_learner & calibrator are bypassed at runtime by predict_advanced."""
    from agents.ai_engine import ensemble
    from agents.ai_engine.calibrator import ProbabilityCalibrator
    from agents.ai_engine.meta_learner import META_FEATURE_NAMES, MetaStackingLearner
    from agents.feature_engine.indicators import calculate_indicators

    df = calculate_indicators(make_uptrend_ohlcv(260))
    stack = fit_minimal_tabular_stack(isolated_models_dir, df)

    # Replace meta_learner with zero-coef degenerate model and calibrator with constant classifier
    rng = np.random.default_rng(1)
    X_meta = pd.DataFrame(rng.uniform(0.0, 1.0, size=(60, len(META_FEATURE_NAMES))), columns=META_FEATURE_NAMES)
    y_meta = np.array([0] * 30 + [1] * 30)

    deg_meta = MetaStackingLearner(model_path=str(isolated_models_dir / "meta_learner.pkl"))
    zero_lr = LogisticRegression().fit(X_meta, y_meta)
    zero_lr.coef_ = np.zeros_like(zero_lr.coef_)
    deg_meta._model = zero_lr
    deg_meta._is_fitted = True
    assert deg_meta.is_degenerate() is True

    deg_cal = ProbabilityCalibrator(model_path=str(isolated_models_dir / "calibrator.pkl"))
    dummy = DummyClassifier(strategy="constant", constant=1).fit(X_meta, y_meta)
    deg_cal.fit_calibration(dummy, X_meta, y_meta, save=False)
    assert deg_cal.is_degenerate() is True

    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod

    monkeypatch.setattr(meta_mod, "get_meta_learner", lambda: deg_meta)
    monkeypatch.setattr(cal_mod, "get_calibrator", lambda: deg_cal)
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")

    res = ensemble.predict_advanced(df, symbol="DEGEN_CHK", offline=True, force_refresh=True)
    assert res["meta_active"] is False
    assert res["calibration_active"] is False
    assert res["direction"] in {"UP", "DOWN"}


def test_f7_t2_admin_models_sync_fails_closed_without_admin_key(
    monkeypatch, api_client_factory, isolated_models_dir
):
    """F7-T2-06: POST /api/models/sync rejects missing/wrong X-Admin-Key with 401/403."""
    from config import settings
    import api.model_sync as model_sync

    called = {"count": 0}
    monkeypatch.setattr(
        model_sync,
        "sync_from_db",
        lambda **kw: called.__setitem__("count", called["count"] + 1) or {"ok": True},
    )
    monkeypatch.setenv("ADMIN_API_KEY", "super-admin-key")
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "super-admin-key")

    client = api_client_factory(lightweight=True)
    r_missing = client.post("/api/models/sync", json={"force": False})
    r_wrong = client.post(
        "/api/models/sync",
        json={"force": False},
        headers={"X-Admin-Key": "wrong-key"},
    )
    assert r_missing.status_code in {401, 403}
    assert r_wrong.status_code in {401, 403}
    assert called["count"] == 0
