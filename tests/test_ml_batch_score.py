"""Tests for GitHub Actions Batch ML replacement (ml_batch_score + heartbeat + TTL)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

import agents.ai_engine.ensemble as ens
import agents.ai_engine.prediction_engine as pe
import scripts.ml_batch_score as mbs


def test_binance_vision_url_used_never_api_binance_com():
    assert "data-api.binance.vision" in mbs.BINANCE_VISION_KLINES_URL
    assert "api.binance.com" not in mbs.BINANCE_VISION_KLINES_URL


def test_persisted_prediction_ttl_honors_ga_batch_ttl_capped():
    ga_rec = {"source": "github_actions_ml", "batch_worker": "github_actions", "freshness_ttl_sec": 14400}
    assert pe._persisted_prediction_ttl_sec(ga_rec) == 14400.0
    huge_rec = {"source": "github_actions_ml", "freshness_ttl_sec": 999999}
    assert pe._persisted_prediction_ttl_sec(huge_rec) == 21600.0


def test_get_model_status_shows_fresh_ga_batch_ml_heartbeat():
    ens._BATCH_HB_CACHE["ts"] = 0.0
    ens._BATCH_HB_CACHE["data"] = None
    fresh_hb = {
        "status": "OK",
        "source": "github_actions_ml",
        "updated_at": "2026-12-29T13:30:00+00:00",
        "updated_ts": time.time() - 300.0,
        "freshness_ttl_sec": 14400,
        "scored_count": 3,
        "bundle_version": "20261229T120000Z",
        "models_fitted": {"xgboost": True, "lightgbm": True, "logistic": False},
    }
    with patch.dict(os.environ, {"LIGHTWEIGHT_API_MODE": "true", "ML_SIDECAR_URL": ""}, clear=False):
        with patch("db.runtime_state.get_runtime_state", return_value=fresh_hb):
            st = ens.get_model_status()

    assert st["active_inference_mode"] == "GITHUB_ACTIONS_BATCH_ML"
    assert st["batch_ml_active"] is True
    assert "GA ML" in st["badge_short"]
    assert st["batch_ml"]["scored_count"] == 3


def test_get_model_status_falls_back_when_ga_heartbeat_stale():
    ens._BATCH_HB_CACHE["ts"] = 0.0
    ens._BATCH_HB_CACHE["data"] = None
    stale_hb = {
        "status": "OK",
        "source": "github_actions_ml",
        "updated_ts": time.time() - 30000.0,
        "freshness_ttl_sec": 14400,
        "scored_count": 3,
    }
    with patch.dict(os.environ, {"LIGHTWEIGHT_API_MODE": "true", "ML_SIDECAR_URL": ""}, clear=False):
        with patch("db.runtime_state.get_runtime_state", return_value=stale_hb):
            st = ens.get_model_status()

    assert st["active_inference_mode"] == "LIGHTWEIGHT_BASELINE"
    assert st["batch_ml_active"] is False


def test_resolve_enabled_markets_respects_admin_nse_disabled():
    focus = {"nse_enabled": False, "crypto_enabled": True}
    with patch("agents.execution.market_control.get_market_focus_state", return_value=focus):
        with patch("agents.execution.market_control.is_market_enabled", side_effect=lambda m, f=None: m == "CRYPTO"):
            assert mbs.resolve_enabled_markets("auto") == (False, True)
            assert mbs.resolve_enabled_markets("all") == (True, True)


def test_crypto_scoring_uses_mocked_ohlcv_and_never_fabricates(tmp_path: Path):
    preds, errs, fitted = mbs.score_crypto_symbols(["BTC/USDT"], tmp_path, bundle_version="v1")
    assert preds == {}
    assert "bundle" in errs
    assert fitted == {"crypto_xgboost": False, "crypto_lightgbm": False}


def test_workflow_never_triggers_on_pull_request():
    wf = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ml_batch_score.yml").read_text(encoding="utf-8")
    assert "pull_request:" not in wf
    assert "schedule:" in wf
    assert "workflow_dispatch:" in wf
    assert "ML_SIDECAR_URL: \"\"" in wf


def test_fetch_crypto_falls_back_to_yahoo_when_binance_fails():
    fake_ts = list(range(1700000000, 1700000000 + 80 * 86400, 86400))
    fake_vals = [100.0 + i for i in range(80)]

    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    def fake_get(url, **kwargs):
        if "binance.vision" in url:
            return FakeResp(500, {})
        return FakeResp(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "timestamp": fake_ts,
                            "indicators": {
                                "quote": [
                                    {
                                        "open": fake_vals,
                                        "high": [v + 2 for v in fake_vals],
                                        "low": [v - 2 for v in fake_vals],
                                        "close": [v + 1 for v in fake_vals],
                                        "volume": [1000.0] * 80,
                                    }
                                ]
                            },
                        }
                    ]
                }
            },
        )

    with patch("scripts.ml_batch_score.requests.get", side_effect=fake_get):
        df, src = mbs.fetch_crypto_daily_ohlcv("BTC/USDT", limit=80)

    assert src == "YAHOO_CHART_V8"
    assert isinstance(df, pd.DataFrame) and len(df) == 80
