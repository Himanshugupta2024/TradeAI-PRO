"""Unit tests for Phase 3 (multi-barrier + outcome predictor), Phase 4 (portfolio risk), Phase 6 (shadow evaluator)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from agents.ai_engine.ml_promotion_gate import evaluate_model_promotion_gate
from agents.ai_engine.outcome_predictor import (
    OUTCOME_FEATURE_COLS,
    build_orthogonal_feature_frame,
    predict_multi_barrier_outcome,
    train_multi_barrier_bundle,
)
from agents.ai_engine.shadow_evaluator import ShadowEvaluator
from agents.execution.portfolio_risk import evaluate_portfolio_risk, resolve_risk_cluster
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.feature_engine.label_generator import multi_barrier_outcome_labels


def _make_ohlcv(n: int = 320, seed: int = 7) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="D", tz="UTC")
    rets = rng.normal(0.0008, 0.015, size=n)
    closes = 100.0 * np.cumprod(1.0 + rets)
    opens = np.roll(closes, 1); opens[0] = closes[0]
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.002, 0.018, size=n))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.002, 0.018, size=n))
    vols = rng.uniform(500.0, 2500.0, size=n)
    prev_c = pd.Series(closes).shift(1)
    tr = pd.concat([
        pd.Series(highs - lows),
        (pd.Series(highs) - prev_c).abs(),
        (pd.Series(lows) - prev_c).abs(),
    ], axis=1).max(axis=1)
    atr14 = tr.rolling(14).mean()
    return pd.DataFrame({
        "timestamp": idx,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
        "ATR_14": atr14.to_numpy(),
        "signal": np.where(np.arange(n) % 2 == 0, "LONG", "SHORT"),
    })


def test_phase3_multi_barrier_labels_conservative_sl_first():
    df = pd.DataFrame({
        "close": [100.0, 100.0, 100.0, 100.0],
        "high": [101.0, 105.0, 101.0, 101.0],
        "low": [99.0, 97.0, 99.0, 99.0],
        "ATR_14": [2.0, 2.0, 2.0, 2.0],
        "signal": ["LONG", "HOLD", "HOLD", "HOLD"],
    })
    # Bar 1 touches BOTH SL (100 - 2.0 = 98.0) and TP1 (100 + 3.0 = 103.0) -> SL MUST WIN!
    lbl = multi_barrier_outcome_labels(
        df, side="auto", sl_atr_mult=1.0, tp_rr_list=(1.5, 2.0, 3.0), max_bars=3, round_trip_cost_pct=0.002
    )
    assert lbl["y_tp1_before_sl"].iloc[0] == 0.0
    assert lbl["y_tp2_before_sl"].iloc[0] == 0.0
    assert lbl["y_sl_first"].iloc[0] == 1.0
    assert lbl["tb_exit_reason"].iloc[0] == "SL_HIT"
    assert lbl["realized_net_r"].iloc[0] < -1.0  # includes cost drag!
    assert lbl["embargo_bars"].iloc[0] == 3


def test_phase3_orthogonal_features_preserve_nan_and_gate_unskilled_model():
    df = _make_ohlcv(340)
    X = build_orthogonal_feature_frame(df)
    assert list(X.columns) == OUTCOME_FEATURE_COLS
    # Missing CVD/funding stay NaN (never silently zero-filled!)
    assert X["cvd_delta_norm"].isna().all()
    assert X["funding_rate_bps"].isna().all()
    assert X["has_cross_market"].eq(0.0).all()

    lbl = multi_barrier_outcome_labels(df, side="auto", sl_atr_mult=1.35, tp_rr_list=(1.5, 2.0, 3.0), max_bars=15, round_trip_cost_pct=0.002)
    bundle = train_multi_barrier_bundle(df, lbl, embargo_bars=15, cost_r_estimate=0.06)
    pred = predict_multi_barrier_outcome(bundle, X.iloc[-1:])
    assert pred["calibration_status"] in ("VALIDATED", "ML_GATED_UNVALIDATED")
    if pred["calibration_status"] == "ML_GATED_UNVALIDATED":
        assert pred["p_tp1_before_sl"] is None
        assert pred["expected_net_r"] is None

    # Promotion gate must reject brier_skill_score <= 0
    gated = evaluate_model_promotion_gate({
        "oos_sample_count": 300,
        "brier_score": 0.23,
        "brier_skill_score": -0.02,
        "log_loss": 0.65,
        "expected_calibration_error": 0.04,
    })
    assert gated["approved"] is False
    assert gated["ml_weight"] == 0.0
    assert any("Brier Skill Score" in r for r in gated["reasons"])


def test_phase4_portfolio_risk_cluster_correlation_heat_and_checklist():
    assert resolve_risk_cluster("BTCUSDT", "CRYPTO") == "CRYPTO"
    assert resolve_risk_cluster("HDFCBANK.NS", "NSE_EQUITY") == "NSE_BANK"
    assert resolve_risk_cluster("GC=F", "COMMODITY") == "METALS"

    # 2 open same-direction CRYPTO longs block a 3rd SOL long
    blocked = evaluate_portfolio_risk(
        symbol="SOLUSDT",
        market="CRYPTO",
        direction="LONG",
        candidate_risk_pct=0.5,
        capital_inr=100000.0,
        open_positions=[
            {"symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 0.5},
            {"symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 0.5},
        ],
    )
    assert blocked["allowed"] is False
    assert any("CORRELATED_EXPOSURE_LIMIT" in b for b in blocked["blockers"])

    # 1 correlated position halves risk cleanly
    haircut = evaluate_portfolio_risk(
        symbol="ETHUSDT",
        market="CRYPTO",
        direction="LONG",
        candidate_risk_pct=1.0,
        capital_inr=100000.0,
        open_positions=[{"symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 0.5}],
        correlation_matrix={"ETHUSDT": {"BTCUSDT": 0.85}},
    )
    assert haircut["allowed"] is True
    assert haircut["size_multiplier"] == 0.5
    assert haircut["effective_risk_pct"] == 0.5

    # Portfolio heat > 2.5% blocks
    heat = evaluate_portfolio_risk(
        symbol="RELIANCE",
        market="NSE_EQUITY",
        direction="LONG",
        candidate_risk_pct=0.75,
        open_positions=[
            {"symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 1.0},
            {"symbol": "GC=F", "market": "COMMODITY", "direction": "LONG", "risk_pct": 1.0},
        ],
    )
    assert heat["allowed"] is False
    assert any("PORTFOLIO_HEAT_EXCEEDED" in b for b in heat["blockers"])

    # Margin check blocks when INR required > available
    m_fail = evaluate_portfolio_risk(
        symbol="TCS", market="NSE_EQUITY", direction="LONG",
        candidate_risk_pct=0.5, required_margin_inr=60000.0, available_margin_inr=50000.0,
    )
    assert m_fail["allowed"] is False
    assert any("INSUFFICIENT_MARGIN" in b for b in m_fail["blockers"])

    # Pretrade checklist Step 6 enforces portfolio risk when open_positions supplied
    cl = evaluate_pretrade_checklist({
        "symbol": "SOLUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "entry_price": 100.0,
        "stop_loss": 95.0,
        "target_price": 110.0,
        "capital_inr": 100000.0,
        "open_positions_count": 2,
        "open_positions": [
            {"symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 0.5},
            {"symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG", "risk_pct": 0.5},
        ],
        "quote_fresh": True,
    })
    assert cl["decision"] == "NO_TRADE"
    assert any("CORRELATED_EXPOSURE_LIMIT" in r for r in cl["blocking_reasons"])


def test_phase6_shadow_evaluator_6_metrics_and_failure_taxonomy():
    ev = ShadowEvaluator(db_path=":memory:")
    for i in range(6):
        is_win = i % 2 == 0
        sid = ev.record_shadow_signal(
            "BTCUSDT",
            {"direction": "LONG", "confidence": 60.0},
            {
                "direction": "LONG",
                "calibrated_trade_win_probability": 70.0 if is_win else 35.0,
                "raw_ensemble_score": 65.0,
                "is_vetoed": i == 5,
                "p_tp1_before_sl": 0.70 if is_win else 0.35,
                "p_sl_first": 0.30 if is_win else 0.65,
                "expected_net_r": 0.40 if is_win else -0.20,
                "regime_unified": "TRENDING",
                "portfolio_heat_pct": 1.0,
                "p_source": "outcome_predictor_v1",
            },
        )
        ev.resolve_outcome(
            sid,
            1 if is_win else 0,
            realized_net_r=1.8 if is_win else -1.06,
            mae_r=0.2 if is_win else 1.0,
            mfe_r=2.1 if is_win else 0.15,
            failure_tag=None if is_win else "FALSE_BREAKOUT",
        )
    summary = ev.get_summary_metrics()
    assert summary["total_resolved"] == 6
    assert summary["tp1_before_sl_rate"] == 0.5
    assert summary["precision"] == 0.6
    assert summary["v2_brier_score"] < summary["base_rate_brier"]
    assert summary["brier_skill_score"] > 0.0
    assert summary["net_expectancy_r"] is not None
    assert summary["profit_factor"] > 1.0
    assert summary["max_drawdown_r"] >= 0.0
    assert summary["veto_quality_pct"] == 100.0
    assert summary["failure_taxonomy"]["FALSE_BREAKOUT"] == 3
