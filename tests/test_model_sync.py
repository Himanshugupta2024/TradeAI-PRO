"""
Unit tests for api/model_sync.py bundle packaging, validation, database publish, and synchronization.
"""

from pathlib import Path
import pytest

from api.model_sync import (
    BUNDLE_KEY,
    ALLOWED_FILES,
    WHITELIST,
    build_bundle,
    validate_bundle,
    publish_bundle_to_db,
    publish_models_dir,
    read_bundle_from_db,
    sync_from_db,
)


def test_build_and_validate_bundle():
    fake_files = {
        "xgb_model.pkl": b"fake_xgb_content",
        "lgbm_model.pkl": b"fake_lgbm_content",
        "model_meta.json": b'{"version": 1}',
    }
    bundle = build_bundle(fake_files, metrics={"val_accuracy": 0.58}, source="test_runner")
    assert "version" in bundle
    assert "files" in bundle
    assert "xgb_model.pkl" in bundle["files"]
    assert "sha256" in bundle["files"]["xgb_model.pkl"]
    assert bundle["metrics"]["val_accuracy"] == 0.58

    ok, reason = validate_bundle(bundle)
    assert ok, f"Validation failed: {reason}"


def test_build_bundle_rejects_non_whitelisted_file():
    fake_files = {
        "malicious_script.sh": b"rm -rf /",
    }
    with pytest.raises(ValueError, match="Unsupported model artifacts"):
        build_bundle(fake_files, metrics={"val_accuracy": 0.60})


def test_validate_bundle_rejects_sub_par_accuracy():
    fake_files = {
        "xgb_model.pkl": b"fake_xgb",
    }
    # Below MIN_VAL_ACCURACY (0.50)
    bundle = build_bundle(fake_files, metrics={"val_accuracy": 0.42})
    ok, reason = validate_bundle(bundle)
    assert not ok
    assert "below gate" in reason


def test_publish_and_read_bundle_roundtrip(monkeypatch):
    stored_state = {}

    def fake_set_runtime_state(key, value):
        stored_state[key] = value

    def fake_get_runtime_state(key, default=None):
        return stored_state.get(key, default)

    monkeypatch.setattr("db.runtime_state.set_runtime_state", fake_set_runtime_state)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", fake_get_runtime_state)

    fake_files = {
        "xgb_model.pkl": b"xgb_binary_data",
        "calibrator.pkl": b"calibrator_binary_data",
    }
    bundle = build_bundle(fake_files, metrics={"val_accuracy": 0.55}, source="colab_test")
    publish_bundle_to_db(bundle)

    read_back = read_bundle_from_db()
    assert read_back is not None
    assert read_back["source"] == "colab_test"
    assert read_back["version"] == bundle["version"]
    assert "xgb_model.pkl" in read_back["files"]


def test_publish_models_dir(tmp_path, monkeypatch):
    stored_state = {}

    def fake_set_runtime_state(key, value):
        stored_state[key] = value

    def fake_get_runtime_state(key, default=None):
        return stored_state.get(key, default)

    monkeypatch.setattr("db.runtime_state.set_runtime_state", fake_set_runtime_state)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", fake_get_runtime_state)

    # Create dummy models directory with whitelisted files
    (tmp_path / "xgb_model.pkl").write_bytes(b"dummy_xgb")
    (tmp_path / "lgbm_model.pkl").write_bytes(b"dummy_lgbm")
    (tmp_path / "model_meta.json").write_text('{"name": "test"}')

    res = publish_models_dir(tmp_path, metrics={"val_accuracy": 0.56}, source="kaggle")
    assert res["ok"] is True
    assert res["files_count"] == 3
    assert res["source"] == "kaggle"

    # Verify sync_from_db applies it cleanly to another directory
    sync_target = tmp_path / "target_sync"
    sync_res = sync_from_db(target_dir=sync_target)
    assert sync_res["ok"] is True
    assert sync_res["applied"] is True
    assert (sync_target / "xgb_model.pkl").read_bytes() == b"dummy_xgb"
    assert (sync_target / "lgbm_model.pkl").read_bytes() == b"dummy_lgbm"


def test_apply_bundle_rejects_corrupt_payload_and_oversized_decompressed(tmp_path):
    import base64
    import gzip
    import hashlib
    from api.model_sync import MAX_FILE_BYTES, apply_bundle

    # 1. Corrupt base64/gzip fails cleanly
    corrupt_bundle = {
        "version": "v_corrupt",
        "metrics": {"val_accuracy": 0.60},
        "files": {
            "xgb_model.pkl": {
                "size": 10,
                "sha256": "0" * 64,
                "data": "!!!not-base64!!!",
            }
        },
    }
    res_corrupt = apply_bundle(corrupt_bundle, target_dir=tmp_path)
    assert res_corrupt["ok"] is False
    assert "decode failed" in res_corrupt["error"]

    # 2. Decompressed payload exceeding MAX_FILE_BYTES even when manifest size lies
    oversized_raw = b"x" * (MAX_FILE_BYTES + 1024)
    encoded_oversized = base64.b64encode(gzip.compress(oversized_raw, 1)).decode("ascii")
    oversized_bundle = {
        "version": "v_oversized",
        "metrics": {"val_accuracy": 0.60},
        "files": {
            "xgb_model.pkl": {
                "size": 100,  # lied in manifest
                "sha256": hashlib.sha256(oversized_raw).hexdigest(),
                "data": encoded_oversized,
            }
        },
    }
    res_oversized = apply_bundle(oversized_bundle, target_dir=tmp_path)
    assert res_oversized["ok"] is False
    assert "exceeds" in res_oversized["error"]


def test_apply_bundle_prunes_old_backups_and_writes_marker_atomically(tmp_path):
    from api.model_sync import MARKER_NAME, apply_bundle, build_bundle

    for i in range(4):
        b = build_bundle(
            {"xgb_model.pkl": f"payload-{i}".encode()},
            metrics={"val_accuracy": 0.58},
            version=f"20261203T00000{i}Z",
        )
        res = apply_bundle(b, target_dir=tmp_path)
        assert res["ok"] is True

    backups = sorted(p.name for p in tmp_path.glob("backup-*") if p.is_dir())
    assert len(backups) <= 2
    assert (tmp_path / MARKER_NAME).is_file()
    assert not (tmp_path / f".{MARKER_NAME}.tmp").exists()


def test_train_publish_handles_accuracy_gate_rejection_without_publishing(tmp_path, monkeypatch, capsys):
    from unittest.mock import patch

    import scripts.train_and_publish as tap

    (tmp_path / "xgb_model.pkl").write_bytes(b"fake-test-bytes")
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    with patch("api.model_sync.publish_bundle_to_db") as mock_pub_db:
        status, res = tap._publish_bundle_with_gate_handling(
            tmp_path,
            metrics={"val_accuracy": 0.4643, "symbols": ["RELIANCE"], "asset_type": "nse"},
            source="github_actions",
            bundle_key="model_bundle:v1",
        )

    mock_pub_db.assert_not_called()
    assert status == "rejected_by_gate"
    assert res["ok"] is False
    assert res["rejected_by_gate"] is True
    assert "0.4643" in res["reason"]
    out = capsys.readouterr().out
    assert "::warning title=Model Bundle Rejected by Quality Gate::" in out
    assert "Published to Supabase:** `false`" in summary_file.read_text(encoding="utf-8")


def test_train_publish_still_raises_on_integrity_or_size_validation_error(tmp_path):
    from unittest.mock import patch

    import pytest
    import scripts.train_and_publish as tap

    with patch(
        "api.model_sync.publish_models_dir",
        side_effect=ValueError("Model bundle failed validation: bundle too large: 99999999"),
    ):
        with pytest.raises(ValueError, match="bundle too large"):
            tap._publish_bundle_with_gate_handling(
                tmp_path,
                metrics={"val_accuracy": 0.60, "asset_type": "nse"},
                source="github_actions",
                bundle_key="model_bundle:v1",
            )
