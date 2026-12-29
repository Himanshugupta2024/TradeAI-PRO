"""Offline unit tests for Global Live FX & Spot Metals paced quote pipeline."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest


def _mock_td_response(symbols: tuple[str, ...], status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    if status_code == 200:
        body = {}
        for i, sym in enumerate(symbols):
            px = 2650.50 if sym == "XAU/USD" else (30.15 if sym == "XAG/USD" else (156.42 if sym == "USD/JPY" else 1.0842 + i * 0.01))
            body[sym] = {
                "symbol": sym,
                "close": str(px),
                "previous_close": str(round(px * 0.998, 5)),
                "percent_change": "0.20",
                "timestamp": 1798290000,
            }
        resp.json.return_value = body
    else:
        resp.json.return_value = {"code": 429, "status": "error", "message": "API credits exhausted"}
    return resp


def _mock_yf_quote_response(price: float = 2648.10):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "regularMarketPrice": price,
                        "chartPreviousClose": round(price * 0.995, 4),
                        "regularMarketTime": 1798289000,
                    },
                    "indicators": {"quote": [{"close": [price]}]},
                }
            ]
        }
    }
    return resp


def test_twelve_data_batch_live_and_no_secret_leak():
    import agents.data_ingestion.forex_fetcher as ff

    secret = "SUPER_SECRET_TD_KEY_12345"
    ff.reset_global_live_cache()
    with patch.object(ff.settings, "TWELVE_DATA_API_KEY", secret), \
         patch.object(ff.settings, "TWELVE_DATA_DAILY_LIMIT", 800), \
         patch.object(ff, "_minute_backoff_until", 0.0), \
         patch.object(ff, "_last_api_call_ts", 0.0), \
         patch.object(ff, "_load_api_usage", return_value={"date": "2099-01-01", "calls_today": 0, "daily_limit": 800}), \
         patch.object(ff, "_save_api_usage"), \
         patch("agents.data_ingestion.forex_fetcher.requests.get", return_value=_mock_td_response(ff.GLOBAL_LIVE_SYMBOLS)) as mock_get:
        out = ff.get_global_live_quotes(force_refresh=True)

    assert out["source"] == "TWELVE_DATA"
    assert out["freshness"] == "LIVE"
    assert out["key_configured"] is True
    assert out["paper_only"] is True
    assert len(out["fx_majors"]) == 5
    assert len(out["spot_metals"]) == 2
    assert secret not in json.dumps(out)
    # Single batch HTTP request for all 7 symbols (slash notation)
    assert mock_get.call_count == 1
    assert mock_get.call_args.kwargs["params"]["symbol"] == ",".join(ff.GLOBAL_LIVE_SYMBOLS)

    # Repeat read inside TTL reuses cache without hitting upstream again
    with patch("agents.data_ingestion.forex_fetcher.requests.get") as mock_get2:
        out_cached = ff.get_global_live_quotes(force_refresh=False)
    assert out_cached["cached"] is True
    assert mock_get2.call_count == 0


def test_soft_cap_falls_back_to_yahoo_delayed():
    import agents.data_ingestion.forex_fetcher as ff

    ff.reset_global_live_cache()
    with patch.object(ff.settings, "TWELVE_DATA_API_KEY", "KEY_PRESENT"), \
         patch.object(ff.settings, "TWELVE_DATA_DAILY_LIMIT", 800), \
         patch.object(ff, "_minute_backoff_until", 0.0), \
         patch.object(ff, "_load_api_usage", return_value={"date": "2099-01-01", "calls_today": 715, "daily_limit": 800}), \
         patch.object(ff, "_save_api_usage"), \
         patch("agents.data_ingestion.forex_fetcher.requests.get", return_value=_mock_yf_quote_response(2648.10)) as mock_get:
        out = ff.get_global_live_quotes(force_refresh=True)

    assert out["source"] == "YAHOO_FALLBACK"
    assert out["freshness"] == "DELAYED"
    assert all("twelvedata.com" not in str(c.args[0]) for c in mock_get.call_args_list)
    gold = next(q for q in out["spot_metals"] if q["symbol"] == "XAU/USD")
    assert "COMEX proxy" in gold["proxy_note"]


def test_missing_key_uses_honest_delayed_fallback():
    import agents.data_ingestion.forex_fetcher as ff

    ff.reset_global_live_cache()
    with patch.object(ff.settings, "TWELVE_DATA_API_KEY", ""), \
         patch("agents.data_ingestion.forex_fetcher.requests.get", return_value=_mock_yf_quote_response(1.0812)):
        out = ff.get_global_live_quotes(force_refresh=True)

    assert out["key_configured"] is False
    assert out["source"] == "YAHOO_FALLBACK"
    assert out["freshness"] == "DELAYED"
    assert len(out["quotes"]) == 7


def test_td_429_triggers_backoff_and_yahoo_fallback():
    import agents.data_ingestion.forex_fetcher as ff

    ff.reset_global_live_cache()

    def _route_get(url, **kwargs):
        if "twelvedata.com" in url:
            return _mock_td_response(ff.GLOBAL_LIVE_SYMBOLS, status_code=429)
        return _mock_yf_quote_response(156.20)

    with patch.object(ff.settings, "TWELVE_DATA_API_KEY", "KEY_PRESENT"), \
         patch.object(ff, "_minute_backoff_until", 0.0), \
         patch.object(ff, "_last_api_call_ts", 0.0), \
         patch.object(ff, "_load_api_usage", return_value={"date": "2099-01-01", "calls_today": 0, "daily_limit": 800}), \
         patch.object(ff, "_save_api_usage"), \
         patch("agents.data_ingestion.forex_fetcher.requests.get", side_effect=_route_get):
        out = ff.get_global_live_quotes(force_refresh=True)
        assert ff.is_twelve_data_backed_off() is True

    assert out["source"] == "YAHOO_FALLBACK"
    assert out["freshness"] == "DELAYED"
    ff._minute_backoff_until = 0.0


def test_both_upstreams_fail_returns_unavailable_never_fabricated():
    import agents.data_ingestion.forex_fetcher as ff

    ff.reset_global_live_cache()
    with patch.object(ff.settings, "TWELVE_DATA_API_KEY", ""), \
         patch("agents.data_ingestion.forex_fetcher.requests.get", side_effect=OSError("offline")):
        out = ff.get_global_live_quotes(force_refresh=True)

    assert out["source"] == "UNAVAILABLE"
    assert out["freshness"] == "UNAVAILABLE"
    assert out["quotes"] == []


def test_forex_live_quotes_route_headers_and_gate():
    import api.routers.forex as fx_router

    with patch("api.routers.forex.is_crypto_research_allowed", return_value=False):
        resp_403 = asyncio.run(fx_router.get_forex_live_quotes(force=False))
    assert resp_403.status_code == 403

    delayed_payload = {
        "quotes": [],
        "fx_majors": [],
        "spot_metals": [],
        "source": "YAHOO_FALLBACK",
        "freshness": "DELAYED",
        "paper_only": True,
    }
    with patch("api.routers.forex.is_crypto_research_allowed", return_value=True), \
         patch("api.routers.forex.get_global_live_quotes", return_value=delayed_payload):
        resp_delayed = asyncio.run(fx_router.get_forex_live_quotes(force=False))
    assert resp_delayed.status_code == 200
    assert "no-store" in resp_delayed.headers.get("Cache-Control", "")

    live_payload = dict(delayed_payload, source="TWELVE_DATA", freshness="LIVE")
    with patch("api.routers.forex.is_crypto_research_allowed", return_value=True), \
         patch("api.routers.forex.get_global_live_quotes", return_value=live_payload):
        resp_live = asyncio.run(fx_router.get_forex_live_quotes(force=False))
    assert resp_live.status_code == 200
    assert "private, max-age=15" in resp_live.headers.get("Cache-Control", "")
