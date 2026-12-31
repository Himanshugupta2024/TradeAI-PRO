"""Unit tests for the fail-closed ML promotion gate."""
from pathlib import Path

from agents.ai_engine.ml_promotion_gate import (
    evaluate_model_promotion_gate,
    load_active_ml_gate,
)


def test_real_repo_model_meta_is_gated_if_brier_above_threshold():
    res = load_active_ml_gate(Path("models/model_meta.json"))
    # Current 2026-12-03 model has brier=0.2549 / log_loss=0.7034 -> must gate to 0.0
    assert res["approved"] is False
    assert res["ml_weight"] == 0.0
    assert "ML Gated" in res["badge"]
    assert any("Brier" in r for r in res["reasons"])


def test_approved_well_calibrated_model_passes_gate():
    meta = {
        "oos_sample_count": 500,
        "brier_score": 0.215,
        "log_loss": 0.62,
        "expected_calibration_error": 0.035,
        "brier_skill_score": 0.08,
        "oos_net_expectancy_r": 0.18,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    }
    res = evaluate_model_promotion_gate(meta, require_net_expectancy=True)
    assert res["approved"] is True
    assert res["ml_weight"] == 1.0
    assert res["reasons"] == []
    assert "ML Active" in res["badge"]


def test_missing_or_degenerate_model_fails_closed():
    assert evaluate_model_promotion_gate(None)["ml_weight"] == 0.0
    deg = {
        "oos_sample_count": 400,
        "brier_score": 0.20,
        "log_loss": 0.60,
        "expected_calibration_error": 0.02,
        "meta_degenerate": True,
    }
    res = evaluate_model_promotion_gate(deg)
    assert res["approved"] is False
    assert res["ml_weight"] == 0.0
    assert any("degenerate" in r for r in res["reasons"])


def test_imbalanced_tp1_model_rejected_by_default_require_net_expectancy():
    """Task 5 TP1-before-SL model beats static 0.24/0.68 thresholds via 22.5% base rate
    but loses -0.2215R OOS -> default require_net_expectancy=True MUST fail closed."""
    tp1_meta = {
        "oos_sample_count": 568,
        "brier_score": 0.1716,
        "log_loss": 0.5255,
        "expected_calibration_error": 0.0362,
        "brier_skill_score": 0.0168,
        "oos_net_expectancy_r": -0.2215,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    }
    res = evaluate_model_promotion_gate(tp1_meta)
    assert res["approved"] is False
    assert res["ml_weight"] == 0.0
    assert any("net expectancy" in r.lower() for r in res["reasons"])

    # Missing oos_net_expectancy_r also fails closed by default
    missing_exp = dict(tp1_meta)
    missing_exp.pop("oos_net_expectancy_r")
    res_missing = evaluate_model_promotion_gate(missing_exp)
    assert res_missing["approved"] is False
    assert res_missing["ml_weight"] == 0.0
    assert any("net expectancy" in r.lower() for r in res_missing["reasons"])
