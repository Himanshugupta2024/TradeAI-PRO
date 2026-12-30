"""Tests for Market Toggle RAM Shutdown (boot gates, loop gates, cache eviction, Admin API)."""
from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from agents.execution.market_control import is_market_enabled
from agents.execution.market_lifecycle import evict_market_caches
from agents.market_intelligence.session_radar import _extract_focus_visibility


def test_is_market_enabled_matrix():
    all_on = {
        "active_focus": "all",
        "nse_enabled": True,
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": True,
    }
    assert is_market_enabled("NSE", all_on) is True
    assert is_market_enabled("CRYPTO", all_on) is True
    assert is_market_enabled("FOREX", all_on) is True
    assert is_market_enabled("COMMODITY", all_on) is True

    two_asset = {
        "active_focus": "all",
        "nse_enabled": False,
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": False,
    }
    assert is_market_enabled("NSE", two_asset) is False
    assert is_market_enabled("CRYPTO", two_asset) is True
    assert is_market_enabled("FOREX", two_asset) is True
    assert is_market_enabled("COMMODITY", two_asset) is False

    crypto_only = {
        "active_focus": "crypto",
        "nse_enabled": True,  # focus='crypto' must still block NSE
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": True,
    }
    assert is_market_enabled("NSE", crypto_only) is False
    assert is_market_enabled("CRYPTO", crypto_only) is True
    assert is_market_enabled("FOREX", crypto_only) is False
    assert is_market_enabled("COMMODITY", crypto_only) is False

    vis = _extract_focus_visibility(two_asset)
    assert vis == {
        "active_focus": "all",
        "nse": False,
        "crypto": True,
        "forex": True,
        "commodity": False,
    }


def test_evict_market_caches_selective_and_no_lazy_import(monkeypatch):
    fake_svc = MagicMock()
    fake_svc._market_data = {
        "RELIANCE": {"close": 100.0},
        "TCS.NS": {"close": 200.0},
        "BTC/USDT": {"close": 50000.0},
        "ETHUSDT": {"close": 3000.0},
    }
    fake_svc._daily_data_cache = {"RELIANCE": [1, 2, 3]}
    fake_svc._derivatives_context = {"status": "ok"}
    fake_svc._htf_daily_cache = {"dfs": {"RELIANCE": [1]}, "ts": 123.0}
    fake_svc._crypto_futures_cache = {"BTCUSDT": {"funding": 0.0001}}
    fake_svc._crypto_htf4_trend = {"BTC/USDT": "BULLISH"}
    fake_svc._force_free_memory = MagicMock()

    monkeypatch.setitem(sys.modules, "api.service", fake_svc)
    # Remove commodity_scanner from sys.modules to prove eviction never imports it
    monkeypatch.delitem(sys.modules, "agents.market_intelligence.commodity_scanner", raising=False)
    monkeypatch.delitem(sys.modules, "agents.market_intelligence.swing_scanner", raising=False)

    report = evict_market_caches(["NSE", "COMMODITY"])
    assert "RELIANCE" not in fake_svc._market_data
    assert "TCS.NS" not in fake_svc._market_data
    # Crypto entries untouched
    assert "BTC/USDT" in fake_svc._market_data
    assert "ETHUSDT" in fake_svc._market_data
    assert "BTCUSDT" in fake_svc._crypto_futures_cache
    assert "BTC/USDT" in fake_svc._crypto_htf4_trend
    # NSE dicts cleared
    assert fake_svc._daily_data_cache == {}
    assert fake_svc._derivatives_context == {}
    assert fake_svc._htf_daily_cache == {"dfs": {}, "ts": 0.0}
    assert report["entries_cleared"]["nse_market_data"] == 2
    assert report["total_entries_cleared"] == 5
    assert fake_svc._force_free_memory.called
    assert "agents.market_intelligence.commodity_scanner" not in sys.modules
    assert "agents.market_intelligence.swing_scanner" not in sys.modules


def test_admin_focus_post_returns_cache_eviction(monkeypatch):
    from server import app

    prev = {
        "active_focus": "all",
        "nse_enabled": True,
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": True,
    }
    nxt = {
        "active_focus": "all",
        "nse_enabled": False,
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": True,
    }

    monkeypatch.setenv("ADMIN_API_KEY", "secret_evict_test")
    monkeypatch.setattr("agents.execution.market_control.get_market_focus_state", lambda: dict(prev))
    monkeypatch.setattr(
        "agents.execution.market_control.set_market_focus_state",
        lambda **kwargs: (True, "ok", dict(nxt)),
    )
    evict_mock = MagicMock(
        return_value={
            "evicted_markets": ["NSE"],
            "entries_cleared": {"nse_market_data": 3},
            "total_entries_cleared": 3,
            "rss_before_mb": 200.0,
            "rss_after_mb": 190.0,
            "restart_recommended_for_full_rss": True,
        }
    )
    monkeypatch.setattr("agents.execution.market_lifecycle.evict_market_caches", evict_mock)

    client = TestClient(app)

    unauth = client.post(
        "/api/market-control/focus",
        json={"active_focus": "all", "nse_enabled": False, "crypto_enabled": True, "forex_enabled": True},
    )
    assert unauth.status_code == 403
    assert not evict_mock.called

    resp = client.post(
        "/api/market-control/focus",
        headers={"X-Admin-Key": "secret_evict_test"},
        json={"active_focus": "all", "nse_enabled": False, "crypto_enabled": True, "forex_enabled": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    evict_mock.assert_called_once_with(["NSE"])
    assert body["cache_eviction"]["evicted_markets"] == ["NSE"]
    assert body["cache_eviction"]["total_entries_cleared"] == 3


def test_initial_load_and_warmup_skip_when_nse_disabled(monkeypatch):
    import api.service as svc

    monkeypatch.setattr(
        "agents.execution.market_control.is_market_enabled",
        lambda m, focus_state=None: m.upper() != "NSE",
    )
    fetch_mock = MagicMock()
    monkeypatch.setattr(svc, "_fetch_nse_symbol_safe", AsyncMock(side_effect=fetch_mock))
    monkeypatch.setattr("agents.market_intelligence.nse_fetcher.fetch_arbitrary_symbol", fetch_mock)
    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    monkeypatch.setenv("INITIAL_LOAD_ENABLED", "true")

    asyncio.run(svc._initial_load())
    assert svc._loading_status["phase"] == "nse_disabled"
    assert svc._loading_status["ready"] is True
    assert not fetch_mock.called

    asyncio.run(svc.warmup_priority_quotes())
    assert not fetch_mock.called


def test_refresh_market_data_inner_skips_disabled_nse_and_crypto(monkeypatch):
    import api.service as svc

    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m, focus_state=None: False)
    monkeypatch.setattr("agents.execution.market_control.is_crypto_forex_enabled", lambda: True)

    router_mock = MagicMock()
    router_mock.get_batch_ohlcv = AsyncMock()
    monkeypatch.setattr("data.router.get_default_router", lambda: router_mock)

    crypto_fetch_mock = MagicMock()
    monkeypatch.setattr("agents.data_ingestion.binance_fetcher.fetch_historical", crypto_fetch_mock)

    movers_mock = MagicMock()
    monkeypatch.setattr(svc, "_refresh_movers_cache", movers_mock)
    monkeypatch.setattr(svc, "_compute_market_mood", movers_mock)

    fii_mock = MagicMock()
    monkeypatch.setattr("agents.market_intelligence.market_data.fetch_fii_dii_flow", fii_mock)

    # Keep daemon harmless
    fake_daemon = MagicMock()
    fake_engine = MagicMock()
    fake_engine.open_trades = []
    monkeypatch.setattr("agents.execution.autonomous_daemon.get_autonomous_daemon", lambda: fake_daemon)
    monkeypatch.setattr(svc, "_get_engine", lambda: fake_engine)

    # Prevent leaking global _last_refresh and overwriting runtime DB state across tests
    monkeypatch.setattr(svc, "_last_refresh", svc._last_refresh)
    monkeypatch.setattr(svc, "_signal_cache", {})
    monkeypatch.setattr(svc, "_persisted_signals_snapshot", [])

    asyncio.run(svc._refresh_market_data_inner())

    assert not router_mock.get_batch_ohlcv.called
    assert not crypto_fetch_mock.called
    assert not movers_mock.called
    assert not fii_mock.called


def test_get_model_status_skips_ml_imports_when_nse_disabled(monkeypatch):
    from agents.ai_engine.ensemble import get_model_status

    monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "false")
    monkeypatch.delenv("ML_SIDECAR_URL", raising=False)
    monkeypatch.setattr(
        "agents.execution.market_control.is_market_enabled",
        lambda m, focus_state=None: m.upper() != "NSE",
    )

    def _boom():
        raise AssertionError("ML predictor must NOT be imported or unpickled when NSE is disabled")

    monkeypatch.setattr("agents.ai_engine.xgboost_model.get_xgb_predictor", _boom)
    monkeypatch.setattr("agents.ai_engine.lightgbm_model.get_lgbm_predictor", _boom)
    monkeypatch.setattr("agents.ai_engine.logistic_baseline.get_logistic_predictor", _boom)
    monkeypatch.setattr("agents.ai_engine.meta_learner.get_meta_learner", _boom)
    monkeypatch.setattr("agents.ai_engine.calibrator.get_calibrator", _boom)

    st = get_model_status()
    assert st["active_inference_mode"] == "NSE_PAUSED_STANDBY"
    assert st["executing_in_memory"] is False
    assert st["nse_paused"] is True
    assert st["last_inference"] is None
    assert "ML Standby" in st["badge_short"]


def test_binance_fetcher_singleton_and_locked_load_markets(monkeypatch):
    import concurrent.futures
    import time as _t
    import agents.data_ingestion.binance_fetcher as bf

    monkeypatch.setattr(bf, "_SHARED_EXCHANGE", None)
    monkeypatch.setattr(bf, "_SPOT_MARKETS_CACHE", set())
    monkeypatch.setattr(bf, "_SPOT_MARKETS_CACHE_AT", 0.0)

    created = []

    class _FakeBinance:
        def __init__(self, cfg):
            created.append(self)
            self.load_calls = 0

        def load_markets(self):
            self.load_calls += 1
            _t.sleep(0.05)
            return {"BTC/USDT": {}, "ETH/USDT": {}}

    monkeypatch.setattr(bf.ccxt, "binance", _FakeBinance)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        instances = list(ex.map(lambda _: bf._init_exchange(), range(8)))
    assert len(created) == 1
    assert all(x is instances[0] for x in instances)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: bf._get_spot_markets(instances[0]), range(8)))
    assert instances[0].load_calls == 1
    assert all("BTC/USDT" in r for r in results)


def test_dexscreener_reuses_client_and_caches_pair(monkeypatch):
    import agents.data_ingestion.dexscreener_client as dx

    monkeypatch.setattr(dx, "_DEX_PAIR_CACHE", {})
    calls = []

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "pairs": [
                    {
                        "baseToken": {"symbol": "PEPE"},
                        "quoteToken": {"symbol": "USDT"},
                        "liquidity": {"usd": 500000},
                        "volume": {"h24": 100000},
                    }
                ]
            }

    async def _run():
        c1 = dx._get_dex_client()
        c2 = dx._get_dex_client()
        assert c1 is c2

        async def _fake_get(url):
            calls.append(url)
            return _Resp()

        monkeypatch.setattr(c1, "get", _fake_get)
        p1 = await dx.fetch_dex_pair_data("PEPE")
        p2 = await dx.fetch_dex_pair_data("PEPE")
        assert p1 == p2
        assert p1 is not None and p1["liquidity"]["usd"] == 500000
        assert len(calls) == 1

    asyncio.run(_run())


