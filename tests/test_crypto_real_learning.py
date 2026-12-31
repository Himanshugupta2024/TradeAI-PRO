"""Tests for honest Crypto AI learning: forward-horizon evaluation, isolated weights, Crypto ML gate, and labels."""
from __future__ import annotations

import json
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agents.ai_engine.meme_predictor import get_enhanced_prediction
from agents.ai_engine.ml_promotion_gate import load_active_crypto_ml_gate
from agents.analytics.feedback_loop import WeightAdapter, get_multi_market_learning_status


def test_meme_predictor_honestly_labels_heuristic_not_ml():
    closes = [100.0 + i * 0.4 for i in range(40)]
    vols = [1000.0] * 40
    sig, conf, meta = get_enhanced_prediction(
        closes=closes,
        volumes=vols,
        rsi=58.0,
        ema20=112.0,
        change_24h=3.2,
        vol_spike=1.4,
        news_sentiment="BULLISH",
        dex_risk={"passed_filters": True},
        symbol="DOGEUSDT",
    )
    assert sig in ("LONG", "SHORT", "HOLD", "SKIP")
    assert 0.0 <= conf <= 1.0
    assert meta["model_type"] == "HEURISTIC_MULTI_FACTOR"
    assert meta["is_ml_trained"] is False
    assert isinstance(meta["weights"], dict) and abs(sum(meta["weights"].values()) - 1.0) < 1e-6


def test_crypto_ml_gate_rejects_missing_and_nse_meta_fail_closed(tmp_path):
    missing = load_active_crypto_ml_gate(tmp_path / "missing.json")
    assert missing["approved"] is False
    assert missing["ml_weight"] == 0.0

    nse_meta = tmp_path / "nse_meta.json"
    nse_meta.write_text(json.dumps({
        "asset_type": "nse",
        "oos_sample_count": 500,
        "brier_score": 0.21,
        "log_loss": 0.62,
        "expected_calibration_error": 0.04,
    }), encoding="utf-8")
    wrong_asset = load_active_crypto_ml_gate(nse_meta)
    assert wrong_asset["approved"] is False
    assert wrong_asset["ml_weight"] == 0.0
    assert "wrong asset_type" in wrong_asset["badge"]

    missing_bss = tmp_path / "crypto_no_bss.json"
    missing_bss.write_text(json.dumps({
        "asset_type": "crypto",
        "oos_sample_count": 400,
        "brier_score": 0.22,
        "log_loss": 0.64,
        "expected_calibration_error": 0.04,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    }), encoding="utf-8")
    no_bss = load_active_crypto_ml_gate(missing_bss)
    assert no_bss["approved"] is False
    assert no_bss["ml_weight"] == 0.0

    good_crypto = tmp_path / "crypto_meta.json"
    good_crypto.write_text(json.dumps({
        "asset_type": "crypto",
        "oos_sample_count": 400,
        "brier_score": 0.22,
        "brier_skill_score": 0.05,
        "log_loss": 0.64,
        "expected_calibration_error": 0.04,
        "oos_net_expectancy_r": 0.12,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    }), encoding="utf-8")
    ok = load_active_crypto_ml_gate(good_crypto)
    assert ok["approved"] is True
    assert ok["ml_weight"] == 1.0


def test_crypto_weight_adapter_isolated_cold_start_and_adaptation(monkeypatch):
    store = {}
    import db.runtime_state as rs

    monkeypatch.setattr(rs, "get_runtime_state", lambda k, default=None: store.get(k, default))
    monkeypatch.setattr(rs, "set_runtime_state", lambda k, v: store.__setitem__(k, v))

    wa = WeightAdapter()
    # Below 30 genuine trades -> strictly COLD_START, weights pinned at 1.0
    cold = wa.update_market_weights("CRYPTO", {"overall": {"total_trades": 12}, "signal_type_stats": {"BREAKOUT": {"trades": 12, "win_rate": 90.0}}})
    assert cold["_learning_state"] == "COLD_START"
    assert cold["_bounds"] == [1.0, 1.0]
    assert cold["BREAKOUT"] == 1.0
    assert "learned_weights_crypto:v1" in store
    assert "learned_weights:v1" not in store  # NSE store untouched!

    # >= 30 trades -> adapts Crypto only
    warm = wa.update_market_weights("CRYPTO", {"overall": {"total_trades": 35}, "signal_type_stats": {"BREAKOUT": {"trades": 20, "win_rate": 80.0}}})
    assert warm["_learning_state"] == "EARLY"
    assert warm["BREAKOUT"] > 1.0
    assert "learned_weights:v1" not in store

    ls = get_multi_market_learning_status()
    assert "crypto_ml_gate" in ls
    assert "crypto_weights_snapshot" in ls
    crypto_row = next(m for m in ls["markets"] if m["bucket"] == "CRYPTO")
    assert crypto_row["ml_gate_badge"] == ls["crypto_ml_gate"]["badge"]


def test_crypto_prediction_forward_v2_blocks_circular_fake_hit_rate(monkeypatch):
    import asyncio
    import api.routers.crypto as cmod

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(cmod, "_CRYPTO_PREDICTION_HISTORY_LOADED", True)
    monkeypatch.setattr(cmod, "_save_crypto_prediction_history_sync", lambda _e: None)
    monkeypatch.setattr(cmod, "_CRYPTO_PRED_CACHE", {})

    # Seed 1 legacy circular entry + 1 due forward_v2 entry + 1 not-yet-due forward_v2 entry
    seeded = deque([
        {
            "ts": (now - timedelta(minutes=2)).isoformat(),
            "eval_version": "legacy_circular_v1",
            "direction": "BULLISH_BIAS",
            "btc_24h_pct": 1.5,
            "actual": "UP",
            "hit": True,
        },
        {
            "ts": (now - timedelta(hours=2)).isoformat(),
            "eval_version": "forward_v2",
            "direction": "BULLISH_BIAS",
            "entry_btc_price": 50000.0,
            "timeframe": "1h",
            "horizon_sec": 3600,
            "eval_due_at": (now - timedelta(hours=1)).isoformat(),
            "actual": None,
            "hit": None,
        },
        {
            "ts": (now - timedelta(minutes=5)).isoformat(),
            "eval_version": "forward_v2",
            "direction": "BULLISH_BIAS",
            "entry_btc_price": 50000.0,
            "timeframe": "4h",
            "horizon_sec": 14400,
            "eval_due_at": (now + timedelta(hours=3)).isoformat(),
            "actual": None,
            "hit": None,
        },
    ], maxlen=60)
    monkeypatch.setattr(cmod, "_CRYPTO_PREDICTION_HISTORY", seeded)

    # BTC spot dropped from 50000 -> 49500 (-1.0%), even though trailing 24h is STILL +2.5%!!
    def _fake_urlopen(req, timeout=10):
        import io
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "ticker/24hr" in url:
            body = json.dumps([
                {"symbol": "BTCUSDT", "lastPrice": "49500.0", "priceChangePercent": "2.5", "quoteVolume": "90000000"},
                {"symbol": "ETHUSDT", "lastPrice": "1600.0", "priceChangePercent": "2.2", "quoteVolume": "50000000"},
            ])
        elif "klines" in url:
            body = json.dumps([[0, "1", "1", "1", str(100.0 + i * 0.2), "100"] for i in range(60)])
        elif "alternative.me" in url:
            body = json.dumps({"data": [{"value": "25"}]})
        else:
            body = "{}"
        resp = io.BytesIO(body.encode("utf-8"))
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: None
        return resp

    async def _fake_mood():
        return {"crypto_mood": "RISK_ON", "active_event_risk": False, "avg_news_sentiment": 0.2}

    async def _fake_news(limit=24):
        return {"items": [], "sources_ok": [], "failed_sources": []}

    monkeypatch.setattr(cmod, "urlopen", _fake_urlopen)
    monkeypatch.setattr(cmod, "get_market_mood_api", _fake_mood)
    monkeypatch.setattr(cmod, "get_crypto_news", _fake_news)

    payload = asyncio.run(cmod._compute_crypto_prediction_locked("1h"))
    trk = payload["accuracy_tracker"]
    assert payload["model_type"] == "HEURISTIC_WEIGHTED_CONFLUENCE"
    assert payload["is_ml_trained"] is False
    assert trk["method"] == "FORWARD_HORIZON_BTC_SPOT"
    assert trk["legacy_excluded"] == 1
    assert trk["resolved"] == 1
    # Must be FALSE (49500 vs 50000 = -1.0% DOWN), NOT True from trailing 24h +2.5%!
    assert trk["hit_rate_pct"] == 0.0
    assert trk["pending"] >= 1


def test_enrich_alert_metadata_from_bars_honest_on_live_and_failure(monkeypatch):
    import api.routers.checklist as chk
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    fake_bars = {
        "o": [100.0 + i * 0.3 for i in range(60)],
        "h": [101.0 + i * 0.3 for i in range(60)],
        "l": [99.5 + i * 0.3 for i in range(60)],
        "c": [100.5 + i * 0.3 for i in range(60)],
        "v": [500.0] * 60,
        "t": [datetime(2026, 12, 20, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(60)],
    }
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda sym, tf, lim: fake_bars)
    monkeypatch.setattr("scripts.evaluate_signal_edge._drop_forming_bars", lambda b, tf: (b, 0))
    enriched = chk._enrich_alert_metadata_from_bars({"symbol": "BTCUSDT", "market": "CRYPTO", "timeframe": "1h", "direction": "LONG"})
    assert enriched["metadata_source"] == "AUTO_ENRICHED_BARS"
    assert enriched["regime_at_entry"] not in ("", "UNKNOWN", None)
    assert isinstance(enriched["quality_score"], float) and enriched["quality_score"] > 0

    # Failure -> stay honestly unset (never fabricate 50.0)
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda sym, tf, lim: None)
    empty = chk._enrich_alert_metadata_from_bars({"symbol": "BTCUSDT", "market": "CRYPTO", "timeframe": "1h", "direction": "LONG"})
    assert empty.get("quality_score") is None
    assert empty.get("regime_at_entry") in (None, "UNKNOWN")


def test_isolated_save_writes_all_artifacts_to_out_dir_only(tmp_path):
    """Ensure isolated models_dir saves canonical xgb/lgbm/logistic/scaler/meta/calibrator inside tmp_path only."""
    import numpy as np
    import pandas as pd
    import agents.ai_engine.xgboost_model as xm
    import agents.ai_engine.lightgbm_model as lm
    import scripts.train_and_publish as tap
    from agents.feature_engine.indicators import calculate_indicators
    from agents.feature_engine.trend import classify_trend

    rng = np.random.default_rng(7)
    n = 280
    # Sub-$1 asset series (e.g. DOGE-like) to verify atr_pct is not distorted by max(close, 1.0)
    rets = rng.normal(0.001, 0.025, n)
    close = 0.15 * np.exp(np.cumsum(rets))
    df = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=n, freq="D"),
        "open": close * (1.0 - rng.uniform(0.0, 0.01, n)),
        "high": close * (1.0 + rng.uniform(0.005, 0.025, n)),
        "low": close * (1.0 - rng.uniform(0.005, 0.025, n)),
        "close": close,
        "volume": rng.uniform(1e6, 5e6, n),
    })
    df.attrs["timeframe"] = "1d"
    df = classify_trend(calculate_indicators(df))
    df.attrs["timeframe"] = "1d"

    global_models = Path("models")
    before = {p.name: p.stat().st_mtime_ns for p in global_models.glob("*.pkl")} if global_models.exists() else {}
    orig_xgb_singleton = xm._predictor
    orig_lgbm_singleton = lm._predictor

    out_dir = tmp_path / "iso_crypto"
    pooled = tap.train_pooled_models([df], horizon=5, embargo_bars=5, round_trip_cost_pct=0.002, save=True, models_dir=out_dir)
    assert "error" not in pooled
    calib = tap.train_stacking_and_calibrator(
        [df],
        embargo_bars=5,
        round_trip_cost_pct=0.002,
        horizon=5,
        pre_split_slices=pooled["per_symbol_splits"],
        xgb_pred=pooled["xgb_predictor"],
        lgbm_pred=pooled["lgbm_predictor"],
        save=True,
        models_dir=out_dir,
    )

    # All core artifacts must live inside out_dir (and reload cleanly via canonical pickle format)
    for fname in ("xgb_model.pkl", "lgbm_model.pkl", "logistic_model.pkl", "logistic_scaler.pkl", "meta_learner.pkl"):
        assert (out_dir / fname).is_file(), f"Missing {fname} in isolated out_dir"
    if calib.get("calibrator_degenerate") is False:
        assert (out_dir / "calibrator.pkl").is_file()
    else:
        assert not (out_dir / "calibrator.pkl").exists()

    reloaded_xgb = xm.XGBoostPredictor(model_path=str(out_dir / "xgb_model.pkl"))
    reloaded_lgbm = lm.LightGBMPredictor(model_path=str(out_dir / "lgbm_model.pkl"))
    assert reloaded_xgb.is_fitted and reloaded_xgb.feature_set_version == xm.FEATURE_SET_VERSION
    assert reloaded_lgbm.is_fitted and reloaded_lgbm.feature_set_version == xm.FEATURE_SET_VERSION
    # With ENABLE_PYTORCH_MODELS disabled, newly trained models use strictly 45 real tabular cols (0 dead lstm_h_*)
    assert len(reloaded_xgb.feature_cols) == 45
    assert len(reloaded_lgbm.feature_cols) == 45
    assert not any(c.startswith("lstm_h_") for c in reloaded_xgb.feature_cols)
    assert not any(c.startswith("lstm_h_") for c in reloaded_lgbm.feature_cols)
    # Compact extraction matches 45 cols while legacy default keeps 173 cols
    assert xm.extract_features(df.tail(5), include_lstm=False).shape[1] == 45
    assert xm.extract_features(df.tail(5)).shape[1] == 173
    # Raw vs calibrated diagnostics are emitted honestly
    assert calib.get("calibrator_output_mode") in ("CONSTANT_0.50_DEGENERATE_GUARD", "PLATT_CALIBRATED")
    assert "raw_meta_brier" in calib and "raw_meta_bss" in calib

    # Sub-$1 atr_pct sanity: should be > 0.02 (not shrunk by dividing by 1.0)
    reg_df = pd.DataFrame({"trend_score": np.zeros(len(df)), "volatility_score": np.full(len(df), 0.5)}, index=df.index)
    meta_mat = tap._build_full_series_meta_matrix(df.tail(5), reloaded_xgb, reloaded_lgbm, reloaded_xgb, pd.Series(50.0, index=df.tail(5).index), reg_df.tail(5))
    assert float(meta_mat["atr_pct"].mean()) > 0.02

    # Global models/ and module singletons must remain untouched
    after = {p.name: p.stat().st_mtime_ns for p in global_models.glob("*.pkl")} if global_models.exists() else {}
    assert after == before
    assert xm._predictor is orig_xgb_singleton
    assert lm._predictor is orig_lgbm_singleton
