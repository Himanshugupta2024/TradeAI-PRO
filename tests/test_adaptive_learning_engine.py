"""Offline tests for Adaptive Trading Intelligence Engine (Slices A, B, C)."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from agents.ai_engine.champion_challenger import all_model_ledgers_status, get_model_ledger
from agents.ai_engine.shadow_evaluator import ShadowEvaluator
from agents.analytics import feedback_loop as fb
from agents.analytics.drift_monitor import compute_psi, evaluate_outcome_drift
from agents.execution.signal_lifecycle import classify_failure_tag, evaluate_alert_candle
from api.learning_scheduler import should_run_market_review
from server import app


def _make_insights(total_trades: int, win_rate_trending: float, win_rate_choppy: float) -> dict:
    return {
        "overall": {"total_trades": total_trades, "effective_trades": float(total_trades)},
        "signal_type_stats": {
            "RSI_BOUNCE": {"trades": 15, "weighted_trades": 15.0, "win_rate": win_rate_trending, "expectancy": 0.4},
            "MACD_CROSS": {"trades": 15, "weighted_trades": 15.0, "win_rate": win_rate_choppy, "expectancy": -0.3},
        },
        "regime_matrix_stats": {
            "TRENDING": {
                "BREAKOUT": {"trades": 12, "weighted_trades": 12.0, "win_rate": win_rate_trending, "expectancy": 0.8},
                "RSI_BOUNCE": {"trades": 12, "weighted_trades": 12.0, "win_rate": 30.0, "expectancy": -0.5},
            },
            "CHOPPY": {
                "BREAKOUT": {"trades": 12, "weighted_trades": 12.0, "win_rate": win_rate_choppy, "expectancy": -0.6},
                "RSI_BOUNCE": {"trades": 12, "weighted_trades": 12.0, "win_rate": 72.0, "expectancy": 0.7},
            },
        },
    }


def test_hierarchical_6_market_stores_and_2d_crypto_regime_adaptation(monkeypatch):
    mem: dict = {}
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: mem.get(k))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: mem.__setitem__(k, v))

    adapter = fb.WeightAdapter()
    # 1. All 6 markets map to distinct isolated keys (ORDERBLOCK shares global prior)
    assert adapter._market_store("CRYPTO")[0] == "learned_weights_crypto:v1"
    assert adapter._market_store("FOREX")[0] == "learned_weights_forex:v1"
    assert adapter._market_store("COMMODITY")[0] == "learned_weights_commodity:v1"
    assert adapter._market_store("FNO")[0] == "learned_weights_fno:v1"
    assert adapter._market_store("INDEX_MOVERS")[0] == "learned_weights_index:v1"

    # 2. Cold start holds neutral 1.0 flat weights
    assert adapter.get_market_regime_weights("CRYPTO", "TRENDING")["BREAKOUT"] == 1.0

    # 3. 35 trades adapt BOTH flat AND 2D regime cells differently for CRYPTO
    ins_c = _make_insights(35, win_rate_trending=75.0, win_rate_choppy=28.0)
    w_c = adapter.update_market_weights("CRYPTO", ins_c)
    assert w_c["_learning_state"] == "EARLY"
    assert w_c["_bounds"] == [0.75, 1.25]
    # 2D matrix MUST adapt away from static default priors when evidence differs
    t_brk = w_c["regime_weights"]["TRENDING"]["BREAKOUT"]
    ch_brk = w_c["regime_weights"]["CHOPPY"]["BREAKOUT"]
    assert t_brk != ch_brk
    assert 0.75 <= t_brk <= 1.25 and 0.75 <= ch_brk <= 1.25
    # Audit history recorded
    assert "learning_weight_history:v1" in mem and len(mem["learning_weight_history:v1"]["entries"]) >= 1

    # 4. Updating FOREX MUST NOT mutate CRYPTO store
    before_crypto = dict(mem["learned_weights_crypto:v1"])
    ins_fx = _make_insights(40, win_rate_trending=30.0, win_rate_choppy=70.0)
    adapter.update_market_weights("FOREX", ins_fx)
    assert mem["learned_weights_crypto:v1"] == before_crypto
    assert "learned_weights_forex:v1" in mem


def test_24x7_market_aware_scheduler():
    sun_utc = datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc)  # Sunday
    assert sun_utc.weekday() == 6
    assert should_run_market_review("CRYPTO", sun_utc, None) == (True, "in_window")
    assert should_run_market_review("CRYPTO", sun_utc, "2026-12-27") == (False, "already_ran_today")
    assert should_run_market_review("FOREX", sun_utc, None) == (False, "weekend")
    assert should_run_market_review("COMMODITY", sun_utc, None) == (False, "weekend")
    assert should_run_market_review("ORDERBLOCK", sun_utc, None) == (False, "weekend")

    mon_utc = datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc)  # Monday
    assert should_run_market_review("FOREX", mon_utc, None) == (True, "in_window")
    assert should_run_market_review("FOREX", mon_utc, "2026-12-28") == (False, "already_ran_today")


def test_experience_store_isolation_and_mae_mfe_failure_tags():
    ev = ShadowEvaluator(db_path=":memory:")
    ev.record_candidate_signal({
        "symbol": "BTCUSDT", "market_bucket": "CRYPTO", "dataset_split": "shadow_replay",
        "direction": "LONG", "decision": "NO_TRADE", "rejection_reason": "COST_R_EXCEEDS_MAX",
        "entry_price": 50000, "sl_price": 49500, "tp1_price": 51000,
    })
    ev.record_candidate_signal({
        "symbol": "BTCUSDT", "market_bucket": "CRYPTO", "dataset_split": "actual_paper",
        "direction": "LONG", "decision": "LONG", "failure_tag": "SL_STOP_TOO_TIGHT",
        "mae_r": -1.0, "mfe_r": 1.35, "realized_net_r": -1.0, "outcome_label": "SL_FIRST",
    })
    summary = ev.get_experience_summary()
    assert summary["available"] is True
    assert summary["actual_paper"] == 1
    assert summary["shadow_replay"] == 1
    assert summary["failure_tags"]["SL_STOP_TOO_TIGHT"] == 1

    # Running MAE/MFE + deterministic failure taxonomy
    al = {
        "symbol": "BTCUSDT", "direction": "LONG", "status": "ACTIVE",
        "entry": 50000.0, "original_sl": 49000.0, "current_sl": 49000.0,
        "tp1": 52000.0, "tp2": 53000.0, "cost_be_offset": 50.0,
        "events": [],
    }
    al, _ = evaluate_alert_candle(al, high=51200.0, low=49700.0, close=51000.0)
    assert al["mfe_r"] == pytest.approx(1.2, rel=1e-3)
    assert al["mae_r"] == pytest.approx(-0.3, rel=1e-3)
    al, _ = evaluate_alert_candle(al, high=51100.0, low=48900.0, close=48950.0)
    assert al["status"] == "SL_HIT"
    assert classify_failure_tag(al) == "SL_STOP_TOO_TIGHT"


def test_drift_monitor_psi_and_champion_challenger_ledgers(monkeypatch):
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, d=None: d)
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: None)

    rng = np.random.default_rng(1)
    assert compute_psi(rng.normal(0, 1, 100), rng.normal(0, 1, 100)) < 0.15
    assert compute_psi(rng.normal(0, 1, 100), rng.normal(2.5, 1, 100)) >= 0.25

    prior = [{"pnl_pct": 1.5, "regime": "TRENDING"}] * 20 + [{"pnl_pct": -0.8, "regime": "TRENDING"}] * 10
    recent = [{"pnl_pct": 0.5, "regime": "CHOPPY"}] * 8 + [{"pnl_pct": -1.2, "regime": "CHOPPY"}] * 22
    rep = evaluate_outcome_drift(prior + recent, window=30)
    assert rep["action"] == "RETRAIN_RECOMMENDED"
    assert rep["wr_delta_pct"] < -30.0

    # Generalized Champion-Challenger keeps Kronos separate from NSE/Crypto/Barrier
    assert get_model_ledger("crypto_ml").state_key == "cc_crypto_ml:v1"
    st_map = all_model_ledgers_status()
    assert set(st_map.keys()) == {"kronos", "nse_ml", "crypto_ml", "barrier_outcome"}

    client = TestClient(app)
    r = client.get("/api/intelligence/learning-status")
    assert r.status_code == 200
    body = r.json()
    for key in ("drift_report", "champion_challenger", "experience_store", "model_diagnostics", "weight_history"):
        assert key in body


def test_crypto_prediction_endpoint_applies_crypto_regime_weights(monkeypatch):
    """Prove /api/crypto/prediction actually shifts hero signal score when learned_weights_crypto:v1 changes."""
    import json
    from api.routers import crypto as crypto_mod

    klines = [[i * 3600000, "100", "105", "95", str(100.0 + i * 0.4), "5000"] for i in range(80)]
    tickers = [
        {"symbol": "BTCUSDT", "lastPrice": "132.0", "priceChangePercent": "4.2", "quoteVolume": "90000000"},
        {"symbol": "ETHUSDT", "lastPrice": "132.0", "priceChangePercent": "2.5", "quoteVolume": "50000000"},
    ]

    def _fake_urlopen(req_or_url, timeout=6.0):
        u = req_or_url.full_url if hasattr(req_or_url, "full_url") else str(req_or_url)
        data = tickers if "ticker/24hr" in u else (klines if "klines" in u else {"data": [{"value": "45"}]})
        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps(data).encode("utf-8")
        return _Resp()

    async def _fake_mood():
        return {"crypto_mood": "NEUTRAL", "active_event_risk": False, "avg_news_sentiment": 0.0}

    async def _fake_news(limit=24):
        return {"items": []}

    monkeypatch.setattr(crypto_mod, "urlopen", _fake_urlopen)
    monkeypatch.setattr(crypto_mod, "is_crypto_research_allowed", lambda: True)
    # Route handlers import is_crypto_research_allowed locally; patch source so test is clock-independent.
    monkeypatch.setattr("agents.execution.market_control.is_crypto_research_allowed", lambda: True)
    monkeypatch.setattr(crypto_mod, "get_market_mood_api", _fake_mood)
    monkeypatch.setattr(crypto_mod, "get_crypto_news", _fake_news)
    monkeypatch.setattr(crypto_mod, "_load_crypto_prediction_history_sync", lambda: [])
    monkeypatch.setattr(crypto_mod, "_save_crypto_prediction_history_sync", lambda *a: None)

    mem_w: dict = {}
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: mem_w.get(k))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: mem_w.__setitem__(k, v))

    crypto_mod._CRYPTO_PRED_CACHE.clear()
    client = TestClient(app)
    r1 = client.get("/api/crypto/prediction?timeframe=1h&force_refresh=true")
    assert r1.status_code == 200
    b1 = r1.json()
    wa1 = b1["prediction"]["weights_applied"]
    assert wa1["learning_state"] == "COLD_START"
    score1 = b1["signals"][0]["score"]

    # Now activate EARLY CRYPTO weights with scaled component weights -> score MUST change!
    mem_w["learned_weights_crypto:v1"] = {
        "RSI_BOUNCE": 1.25, "MACD_CROSS": 1.25, "EMA_CROSS": 1.25,
        "DIVERGENCE": 1.25, "VOLUME_SPIKE": 1.25, "COMBINED": 1.25, "BREAKOUT": 1.25,
        "regime_weights": {"TRENDING": {
            "RSI_BOUNCE": 1.25, "MACD_CROSS": 1.25, "EMA_CROSS": 1.25,
            "DIVERGENCE": 1.25, "VOLUME_SPIKE": 1.25, "COMBINED": 1.25, "BREAKOUT": 1.25,
        }},
        "_learning_state": "EARLY", "_total_trades": 35, "_bounds": [0.75, 1.25],
    }
    r2 = client.get("/api/crypto/prediction?timeframe=1h&force_refresh=true")
    assert r2.status_code == 200
    b2 = r2.json()
    wa2 = b2["prediction"]["weights_applied"]
    assert wa2["learning_state"] == "EARLY"
    assert wa2["effective_weights"]["EMA_CROSS"] == 1.25
    assert b2["signals"][0]["score"] != score1
