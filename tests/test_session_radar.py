"""Unit tests for Session Radar (time-aware cross-market scanner, paper-only)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agents.market_intelligence import session_radar as sr


@pytest.fixture(autouse=True)
def _clean_radar_state():
    sr.reset_session_radar_state()
    yield
    sr.reset_session_radar_state()


def _focus(active="all", nse=True, crypto=True, forex=True):
    return {
        "active_focus": active,
        "nse_enabled": nse,
        "crypto_enabled": crypto,
        "forex_enabled": forex,
    }


def test_winter_1900_ist_session_matrix():
    # 2026-12-28 13:30 UTC == Mon 19:00 IST (GMT/EST winter overlap)
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    mat = sr.get_session_matrix(dt_utc=dt, focus_state=_focus(), commodity_enabled=True)
    by_mkt = {m["market"]: m for m in mat["markets"]}

    assert mat["ist_clock"] == "19:00 IST"
    assert by_mkt["FOREX"]["status"] == "PEAK"
    assert "INR pairs closed" in by_mkt["FOREX"]["sub_note"]
    assert by_mkt["COMMODITY"]["status"] == "PEAK"
    assert "Delayed" in by_mkt["COMMODITY"]["data_delay_note"]
    assert by_mkt["CRYPTO"]["status"] == "PEAK"
    assert by_mkt["NSE"]["status"] == "CLOSED"
    assert by_mkt["NSE"]["is_open"] is False
    # Open/peak markets always sort ahead of closed NSE
    assert mat["markets"][-1]["market"] == "NSE"


def test_summer_dst_overlap_shifts_earlier():
    # 2026-07-15 12:30 UTC == Wed 18:00 IST (BST=13:30, EDT=08:30 -> overlap active 1h earlier!)
    dt = datetime(2026, 7, 15, 12, 30, tzinfo=timezone.utc)
    mat = sr.get_session_matrix(dt_utc=dt, focus_state=_focus(), commodity_enabled=True)
    by_mkt = {m["market"]: m for m in mat["markets"]}
    assert by_mkt["FOREX"]["status"] == "PEAK"
    assert by_mkt["COMMODITY"]["status"] == "PEAK"


def test_admin_disables_nse_removes_nse_everywhere(monkeypatch):
    # First seed cached snapshot containing an NSE row
    dt = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)  # 10:30 IST (NSE open)
    called = {"nse": 0}

    def _nse_provider():
        called["nse"] += 1
        return {
            "updated_at": dt.isoformat(),
            "top_setups": [
                {"symbol": "RELIANCE", "direction": "LONG", "entry": 1300, "sl": 1250, "tp1": 1400, "rr_ratio": 2.0, "composite_score": 80}
            ]
        }

    # With NSE enabled it appears
    res_on = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=True),
        commodity_enabled=False,
        forex_provider=lambda: [],
        crypto_provider=lambda rs: {"setups": []},
        nse_provider=_nse_provider,
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert called["nse"] == 1
    assert any(m["market"] == "NSE" for m in res_on["markets"])
    assert any(r["market"] == "NSE" for r in res_on["top_setups"])

    # Now admin turns NSE off -> cached snapshot strips NSE immediately on GET
    monkeypatch.setattr(sr, "_load_persisted_snapshot", lambda: {
        "scanned_at_utc": dt.isoformat(),
        "scanned_at_ist": "28 Dec, 10:30 IST",
        "top_setups": res_on["top_setups"],
        "blocked_setups": [{"market": "NSE", "symbol": "TCS", "direction": "SHORT", "reason_codes": ["TEST"]}],
        "errors": {"NSE": "OLD_ERR"},
    })
    snap_off = sr.build_session_radar_snapshot(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=True,
    )
    assert all(m["market"] != "NSE" for m in snap_off["markets"])
    assert all(r["market"] != "NSE" for r in snap_off["top_setups"])
    assert all(r["market"] != "NSE" for r in snap_off["blocked_setups"])
    assert "NSE" not in snap_off["errors"]

    # And scan NEVER calls nse_provider when NSE is off
    called["nse"] = 0
    res_off = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=False,
        forex_provider=lambda: [],
        crypto_provider=lambda rs: {"setups": []},
        nse_provider=_nse_provider,
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert called["nse"] == 0
    assert all(m["market"] != "NSE" for m in res_off["markets"])
    assert res_off["posture"] == "STAND_DOWN"


def test_single_market_focus_crypto_excludes_others():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    mat = sr.get_session_matrix(dt_utc=dt, focus_state=_focus(active="crypto"), commodity_enabled=True)
    assert [m["market"] for m in mat["markets"]] == ["CRYPTO"]


def test_stand_down_when_15m_disabled_or_low_rr():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    res = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=True,
        forex_provider=lambda: [
            {"symbol": "EUR/USD", "direction": "LONG", "status": "QUALIFIED", "rr_ratio": 1.2, "entry": 1.05, "sl": 1.04, "tp1": 1.062, "strength_score": 70}
        ],
        crypto_provider=lambda rs: {
            "setups": [
                {
                    "symbol": "BTCUSDT",
                    "status": "ok",
                    "decision": "NO_TRADE",
                    "ltp": 48300.0,
                    "checklist": {
                        "blocking_reasons": ["TIMEFRAME_15M_DISABLED: 15m signals are turned off"],
                        "risk_summary": {"risk_reward": 1.8},
                    },
                }
            ]
        },
        commodity_provider=lambda rs: {"setups": []},
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert res["posture"] == "STAND_DOWN"
    assert res["top_setups"] == []
    assert len(res["blocked_setups"]) == 2
    reasons_joined = " | ".join(r for b in res["blocked_setups"] for r in b["reason_codes"])
    assert "TIMEFRAME_15M_DISABLED" in reasons_joined
    assert "1.2 < 1.5x" in reasons_joined


def test_partial_provider_error_451_degrades_gracefully():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)

    def _boom_451(rs):
        raise RuntimeError("HTTP Error 451: Restricted location")

    res = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=False,
        forex_provider=lambda: [
            {"symbol": "GBP/USD", "direction": "SHORT", "status": "QUALIFIED", "rr_ratio": 2.1, "entry": 1.25, "sl": 1.26, "tp1": 1.229, "strength_score": 78}
        ],
        crypto_provider=_boom_451,
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert res["posture"] == "ACTIONABLE"
    assert len(res["top_setups"]) == 1
    assert res["top_setups"][0]["symbol"] == "GBP/USD"
    assert "UNAVAILABLE_REGION_451" in res["errors"]["CRYPTO"]


def test_cooldown_throttles_second_scan():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    calls = {"fx": 0}

    def _fx():
        calls["fx"] += 1
        return []

    first = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False, crypto=False),
        commodity_enabled=False,
        forex_provider=_fx,
        risk_state_provider=lambda: {},
    )
    second = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False, crypto=False),
        commodity_enabled=False,
        forex_provider=_fx,
        risk_state_provider=lambda: {},
    )
    assert calls["fx"] == 1
    assert first["throttled"] is False
    assert second["throttled"] is True
    assert second["cooldown_remaining_sec"] > 0


def test_fastapi_routes_emit_private_no_store(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.session_radar import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    monkeypatch.setattr(sr, "build_session_radar_snapshot", lambda: {"posture": "IDLE", "markets": []})
    monkeypatch.setattr(sr, "run_session_radar_scan", lambda: {"posture": "STAND_DOWN", "markets": [], "top_setups": []})

    r1 = client.get("/api/session-radar")
    assert r1.status_code == 200
    assert "private" in r1.headers.get("cache-control", "")
    assert "no-store" in r1.headers.get("cache-control", "")

    r2 = client.post("/api/session-radar/scan")
    assert r2.status_code == 200
    assert "no-store" in r2.headers.get("cache-control", "")
    assert r2.json()["posture"] == "STAND_DOWN"


def test_default_forex_provider_refreshes_stale_db_cache(monkeypatch):
    from agents.market_intelligence import forex_scanner as fs

    stale_ts = "2026-12-26T00:00:00+00:00"
    monkeypatch.setattr(fs, "_scan_cache", {"setups": [], "fetched_at": 0.0})
    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda key: {"setups": [{"symbol": "OLD/PAIR"}], "updated_at": stale_ts},
    )
    called = {"scan": 0}

    def _fake_scan(force_refresh=False):
        assert force_refresh is False
        called["scan"] += 1
        return [{"symbol": "EUR/USD", "status": "QUALIFIED"}]

    monkeypatch.setattr(fs, "scan_all_forex", _fake_scan)
    rows = sr._default_forex_provider()
    assert called["scan"] == 1
    assert rows[0]["symbol"] == "EUR/USD"


def test_blocked_setups_balanced_per_market():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    fx_rows = [
        {"symbol": f"P{i}/USD", "direction": "LONG", "status": "SKIP", "skip_reason": "SKIP — Test", "rr_ratio": 1.2, "strength_score": 90 - i}
        for i in range(9)
    ]
    res = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=False,
        forex_provider=lambda: fx_rows,
        crypto_provider=lambda rs: {
            "setups": [
                {"symbol": "BTCUSDT", "status": "ok", "decision": "NO_TRADE", "checklist": {"blocking_reasons": ["TIMEFRAME_15M_DISABLED"]}}
            ]
        },
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    mkts = {r["market"] for r in res["blocked_setups"]}
    assert "CRYPTO" in mkts
    assert sum(1 for r in res["blocked_setups"] if r["market"] == "FOREX") == sr.MAX_BLOCKED_PER_MARKET


def test_two_asset_crypto_forex_respects_commodity_enabled_false():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    focus = {
        "active_focus": "all",
        "nse_enabled": False,
        "crypto_enabled": True,
        "forex_enabled": True,
        "commodity_enabled": False,
    }
    mat = sr.get_session_matrix(dt_utc=dt, focus_state=focus)
    assert [m["market"] for m in mat["markets"]] == ["FOREX", "CRYPTO"]
    assert "30m" in mat["markets"][1]["default_timeframes"]


def test_forex_stale_cache_downgrades_to_no_trade(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "FOREX_CACHE_MINUTES", 30)
    mkt = {"market": "FOREX", "status": "PEAK", "is_open": True, "event_risk": {"status": "CLEAR"}}
    top, blocked = sr._normalize_forex_rows(
        [{"symbol": "EUR/USD", "direction": "LONG", "status": "QUALIFIED", "rr_ratio": 2.0, "entry": 1.08, "sl": 1.07, "tp1": 1.10, "strength_score": 80}],
        mkt,
        cache_age_min=95.0,
    )
    assert top == []
    assert len(blocked) == 1
    assert blocked[0]["freshness"] == "STALE"
    assert blocked[0]["cache_age_min"] == 95
    assert "STALE" in blocked[0]["badges"]
    assert any("FX_CACHE_STALE" in r for r in blocked[0]["reason_codes"])


def test_crypto_mtf_propagates_trend_and_maker_fee_badges():
    mkt = {"market": "CRYPTO", "status": "PEAK", "is_open": True, "event_risk": {"status": "CLEAR"}}
    top, blocked = sr._normalize_mtf_rows(
        "CRYPTO",
        [
            {
                "symbol": "SOLUSDT",
                "status": "ok",
                "decision": "NO_TRADE",
                "exec_tf": "1h",
                "ltp": 58.8,
                "checklist": {
                    "blocking_reasons": ["COST_R_EXCEEDS_MAX"],
                    "risk_summary": {"risk_reward": 1.9},
                },
                "dynamic_plan": {
                    "trend_context": {
                        "trend_stack": "BEARISH_STACK",
                        "counter_trend_ema50": True,
                        "tp1_crosses_ema50": True,
                        "tp2_crosses_ema50": True,
                    },
                    "execution_cost_comparison": {
                        "taker_net_rr1": 1.49,
                        "maker_net_rr1": 1.86,
                    },
                    "warnings": ["FEE_SENSITIVE: clears at maker 8 bps"],
                },
            }
        ],
        mkt,
        "Binance Spot",
    )
    assert top == []
    row = blocked[0]
    assert row["trend_stack"] == "BEARISH_STACK"
    assert row["counter_trend_ema50"] is True
    assert row["maker_net_rr1"] == 1.86
    assert "COUNTER_EMA50" in row["badges"]
    assert "EMA50_BARRIER" in row["badges"]
    assert "FEE_SENSITIVE" in row["badges"]


def test_cached_high_impact_event_caution_lowers_peak_bonus(monkeypatch):
    from datetime import timedelta
    from agents.market_intelligence import economic_calendar as ec

    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    ev = ec.EconomicEvent(
        event_id="ev-1",
        title="US CPI Release",
        event_type="SCHEDULED",
        impact="HIGH_IMPACT",
        timestamp_utc=(dt + timedelta(minutes=15)).isoformat(),
        currencies=["USD"],
        markets=["FOREX", "CRYPTO"],
        source="TEST",
        pre_window_min=30,
        post_window_min=30,
    )
    monkeypatch.setattr(ec, "get_cached_live_events", lambda: ([ev], "LIVE_PUBLIC_CALENDAR"))
    mat = sr.get_session_matrix(dt_utc=dt, focus_state=_focus(nse=False), commodity_enabled=False)
    by_m = {m["market"]: m for m in mat["markets"]}
    assert by_m["FOREX"]["event_risk"]["status"] == "EVENT_CAUTION"
    assert by_m["FOREX"]["event_risk"]["title"] == "US CPI Release"
    s_clean = sr._rank_score("PEAK", 70.0, 2.0, event_caution=False)
    s_caut = sr._rank_score("PEAK", 70.0, 2.0, event_caution=True)
    assert s_caut < s_clean

    # Empty cache stays honestly UNAVAILABLE
    monkeypatch.setattr(ec, "get_cached_live_events", lambda: ([], "DATA_UNAVAILABLE"))
    mat2 = sr.get_session_matrix(dt_utc=dt, focus_state=_focus(nse=False), commodity_enabled=False)
    assert mat2["markets"][0]["event_risk"]["status"] == "UNAVAILABLE"


def test_scan_route_requires_admin_when_key_configured(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.session_radar import router

    monkeypatch.setenv("ADMIN_API_KEY", "radar_secret_99")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    monkeypatch.setattr(sr, "build_session_radar_snapshot", lambda: {"posture": "IDLE", "markets": []})
    monkeypatch.setattr(sr, "run_session_radar_scan", lambda: {"posture": "STAND_DOWN", "markets": [], "top_setups": []})

    g = client.get("/api/session-radar")
    assert g.status_code == 200
    assert g.json()["scan_requires_admin"] is True

    p_no = client.post("/api/session-radar/scan")
    assert p_no.status_code in (401, 403)

    p_ok = client.post("/api/session-radar/scan", headers={"X-Admin-Key": "radar_secret_99"})
    assert p_ok.status_code == 200
    assert p_ok.json()["posture"] == "STAND_DOWN"


def test_default_nse_provider_skips_heavy_compute_when_closed(monkeypatch):
    called = {"compute": 0}
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: None)
    monkeypatch.setattr("api.service._compute_overview_intelligence", lambda force=False: called.__setitem__("compute", called["compute"] + 1) or {})
    out = sr._default_nse_provider(is_open=False)
    assert out == {"top_setups": []}
    assert called["compute"] == 0


def test_crypto_and_commodity_exec_tf_1h_bypasses_15m_gate_only():
    import pandas as pd
    from agents.market_intelligence.crypto_mtf_scanner import evaluate_crypto_mtf_symbol
    from agents.market_intelligence.commodity_scanner import scan_commodity_mtf_setups

    now_utc = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    base_ms = int(now_utc.timestamp() * 1000)

    def _klines(interval_ms: int, count: int = 80):
        out = []
        for i in range(count):
            t_open = base_ms - (count - i) * interval_ms
            t_close = t_open + interval_ms - 1
            px = 45000.0 + i * 50.0
            out.append([t_open, str(px - 20), str(px + 60), str(px - 40), str(px), "100.0", t_close])
        return out

    def _spot(path: str, timeout: float):
        if "interval=1d" in path:
            return _klines(86_400_000, 80)
        if "interval=4h" in path:
            return _klines(14_400_000, 80)
        if "interval=1h" in path:
            return _klines(3_600_000, 80)
        return _klines(900_000, 80)

    deriv = lambda sym: {"funding_rate": 0.0001, "funding_signal": "NEUTRAL", "oi_mode": "PRICE_VOLUME_ONLY"}
    res_15m = evaluate_crypto_mtf_symbol("BTCUSDT", exec_tf="15m", spot_fetcher=_spot, deriv_fetcher=deriv, now_utc=now_utc)
    res_1h = evaluate_crypto_mtf_symbol("BTCUSDT", exec_tf="1h", spot_fetcher=_spot, deriv_fetcher=deriv, now_utc=now_utc)
    assert res_15m["exec_tf"] == "15m"
    assert any("TIMEFRAME_15M_DISABLED" in r for r in res_15m["checklist"]["blocking_reasons"])
    assert res_1h["exec_tf"] == "1h"
    assert not any("TIMEFRAME_15M_DISABLED" in r for r in res_1h["checklist"]["blocking_reasons"])

    def _df(freq: str, count: int = 80):
        ts = pd.date_range(end=now_utc, periods=count, freq=freq, tz="UTC")
        closes = [2600.0 + i * 2.0 for i in range(count)]
        return pd.DataFrame({
            "timestamp": ts,
            "open": [c - 1.0 for c in closes],
            "high": [c + 3.0 for c in closes],
            "low": [c - 2.0 for c in closes],
            "close": closes,
            "volume": [1000.0] * count,
        })

    frames = lambda syms, force_refresh=False: {
        "frames": {s: {"1d": _df("1D"), "4h": _df("4h"), "1h": _df("1h"), "15m": _df("15min")} for s in syms},
        "dxy_1d": pd.DataFrame(),
        "errors": {},
        "cache_hit": False,
    }
    c_15m = scan_commodity_mtf_setups(["GOLD"], exec_tf="15m", frames_provider=frames, fx_provider=lambda: (85.0, "test"), now_utc=now_utc)["setups"][0]
    c_1h = scan_commodity_mtf_setups(["GOLD"], exec_tf="1h", frames_provider=frames, fx_provider=lambda: (85.0, "test"), now_utc=now_utc)["setups"][0]
    assert c_15m["exec_tf"] == "15m"
    assert any("TIMEFRAME_15M_DISABLED" in r for r in c_15m["checklist"]["blocking_reasons"])
    assert c_1h["exec_tf"] == "1h"
    assert not any("TIMEFRAME_15M_DISABLED" in r for r in c_1h["checklist"]["blocking_reasons"])


def test_news_sources_rss_url_cache_deduplicates_shared_feeds(monkeypatch):
    from types import SimpleNamespace
    from agents.market_intelligence import news_sources as ns

    ns.reset_rss_url_cache()
    calls = {}

    xml_ok = (
        "<rss><channel><item><title>Fed holds rates steady</title>"
        "<link>https://example.com/fed</link><pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>"
    )

    def _fake_get(url, **kwargs):
        calls[url] = calls.get(url, 0) + 1
        return SimpleNamespace(status_code=200, text=xml_ok)

    monkeypatch.setattr(ns.httpx, "get", _fake_get)
    ns.fetch_public_rss_news(market="CRYPTO", symbol="BTCUSDT")
    ns.fetch_public_rss_news(market="CRYPTO", symbol="ETHUSDT")
    ns.fetch_public_rss_news(market="COMMODITY", symbol="GOLD")
    ns.fetch_public_rss_news(market="COMMODITY", symbol="SILVER")

    fed_url = "https://www.federalreserve.gov/feeds/press_monetary.xml"
    cointelegraph_url = "https://cointelegraph.com/rss"
    eia_url = "https://www.eia.gov/rss/todayinenergy.xml"
    assert calls[fed_url] == 1
    assert calls[cointelegraph_url] == 1
    assert calls[eia_url] == 1
    ns.reset_rss_url_cache()


def test_default_providers_scan_expanded_universe(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "agents.market_intelligence.crypto_mtf_scanner.scan_crypto_mtf_setups",
        lambda syms, **kw: captured.update({"crypto": list(syms), "crypto_tf": kw.get("exec_tf")}) or {"setups": []},
    )
    monkeypatch.setattr(
        "agents.market_intelligence.commodity_scanner.scan_commodity_mtf_setups",
        lambda syms, **kw: captured.update({"comm": list(syms), "comm_tf": kw.get("exec_tf")}) or {"setups": []},
    )
    sr._default_crypto_provider({})
    sr._default_commodity_provider({})
    assert len(captured["crypto"]) == 8
    assert captured["crypto_tf"] == "1h"
    assert len(captured["comm"]) == 6
    assert captured["comm_tf"] == "1h"


def test_normalize_mtf_rows_maps_orderblock_active_setup_keys():
    market_info = {"is_open": True, "status": "PEAK", "event_risk": {}}
    top, blocked = sr._normalize_mtf_rows(
        "COMMODITY",
        [
            {
                "symbol": "NATURALGAS",
                "exec_tf": "1h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltf_15m": {
                    "active_setup": {
                        "direction": "BULLISH",
                        "z_level": 2.898,
                        "invalidation": 2.75,
                        "primary_target": 3.194,
                    }
                },
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            }
        ],
        market_info,
        "Yahoo COMEX/NYMEX Proxy",
    )
    assert blocked == []
    assert len(top) == 1
    assert top[0]["direction"] == "LONG"
    assert top[0]["entry"] == 2.898
    assert top[0]["sl"] == 2.75
    assert top[0]["tp1"] == 3.194
    assert top[0]["timeframe"] == "1h"


def test_4h_fallback_and_market_summary_filtering():
    dt = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    seen_retry = {}

    def _crypto_1h(rs):
        return {
            "setups": [
                {"symbol": "ETHUSDT", "exec_tf": "1h", "status": "ok", "decision": "NO_TRADE", "checklist": {"blocking_reasons": ["R:R 0.9x < 1.5x"]}},
                {"symbol": "SOLUSDT", "exec_tf": "1h", "status": "ok", "decision": "NO_TRADE", "checklist": {"blocking_reasons": ["EVENT_BLACKOUT: FOMC"]}},
            ]
        }

    def _crypto_4h(syms, rs):
        seen_retry["syms"] = list(syms)
        return {
            "setups": [
                {
                    "symbol": "ETHUSDT",
                    "exec_tf": "4h",
                    "status": "ok",
                    "decision": "APPROVED_PAPER",
                    "ltf_15m": {"active_setup": {"direction": "BULLISH", "z_level": 1500.0, "invalidation": 1460.0, "primary_target": 1580.0}},
                    "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                    "data_quality": {"freshness": "LIVE"},
                }
            ]
        }

    res = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state=_focus(nse=False),
        commodity_enabled=True,
        forex_provider=lambda: [],
        crypto_provider=_crypto_1h,
        crypto_4h_provider=_crypto_4h,
        commodity_provider=lambda rs: {"setups": []},
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert seen_retry["syms"] == ["ETHUSDT"]  # SOLUSDT excluded due to EVENT_BLACKOUT
    assert any(r["symbol"] == "ETHUSDT" and r["timeframe"] == "4h" and r["direction"] == "LONG" for r in res["top_setups"])
    by_m = {m["market"]: m for m in res["market_summary"]}
    assert "NSE" not in by_m
    assert by_m["CRYPTO"]["approved"] == 1
    assert by_m["CRYPTO"]["scanned"] == 2
    assert by_m["FOREX"]["approved"] == 0


def test_far_from_ltp_ob_zone_demoted_to_blocked():
    market_info = {"is_open": True, "status": "PEAK", "event_risk": {}}
    top, blocked = sr._normalize_mtf_rows(
        "COMMODITY",
        [
            {
                "symbol": "CRUDEOIL",
                "exec_tf": "4h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 90.80,
                "ltf_15m": {"active_setup": {"direction": "BULLISH", "z_level": 76.50, "invalidation": 75.22, "primary_target": 79.06}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
            {
                "symbol": "ETHUSDT",
                "exec_tf": "1h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 1570.0,
                "ltf_15m": {"active_setup": {"direction": "BEARISH", "z_level": 1586.55, "invalidation": 1610.78, "primary_target": 1538.09}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
        ],
        market_info,
        "Yahoo COMEX/NYMEX Proxy",
    )
    assert [r["symbol"] for r in top] == ["ETHUSDT"]  # 1.1% away <= 5%, 34% progress < 60%
    assert [r["symbol"] for r in blocked] == ["CRUDEOIL"]  # 15.7% away > 5%
    assert "FAR_FROM_LTP" in blocked[0]["reason_codes"][0]
    assert "FAR_OB" in blocked[0]["badges"]


def test_stale_near_tp1_past_tp1_and_sl_breached_blocked():
    market_info = {"is_open": True, "status": "LIVE", "event_risk": {}}
    top, blocked = sr._normalize_mtf_rows(
        "COMMODITY",
        [
            {
                # Exact SILVER screenshot regression: 94.2% of target already moved (4.59% < 5% dist_pct!)
                "symbol": "SILVER",
                "exec_tf": "4h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 42.69,
                "ltf_15m": {"active_setup": {"direction": "BULLISH", "z_level": 40.73, "invalidation": 39.69, "primary_target": 42.81}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
            {
                # Price already past TP1 on SHORT
                "symbol": "ETHUSDT",
                "exec_tf": "1h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 1535.0,
                "ltf_15m": {"active_setup": {"direction": "BEARISH", "z_level": 1586.55, "invalidation": 1610.78, "primary_target": 1538.09}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
            {
                # Price already breached SL on LONG
                "symbol": "COPPER",
                "exec_tf": "4h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 39.50,
                "ltf_15m": {"active_setup": {"direction": "BULLISH", "z_level": 40.73, "invalidation": 39.69, "primary_target": 42.81}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
            {
                # Healthy pullback (22.6% progress) remains APPROVED_PAPER
                "symbol": "GOLD",
                "exec_tf": "4h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp_usd": 41.20,
                "ltf_15m": {"active_setup": {"direction": "BULLISH", "z_level": 40.73, "invalidation": 39.69, "primary_target": 42.81}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "DELAYED"},
            },
        ],
        market_info,
        "Yahoo COMEX/NYMEX Proxy",
    )
    assert [r["symbol"] for r in top] == ["GOLD"]
    by_sym = {r["symbol"]: r for r in blocked}
    assert "TOO_CLOSE_TO_TP1" in by_sym["SILVER"]["reason_codes"][0]
    assert "NEAR_TP1" in by_sym["SILVER"]["badges"]
    assert "TARGET_ALREADY_HIT" in by_sym["ETHUSDT"]["reason_codes"][0]
    assert "TP1_HIT" in by_sym["ETHUSDT"]["badges"]
    assert "SL_ALREADY_BREACHED" in by_sym["COPPER"]["reason_codes"][0]
    assert "SL_HIT" in by_sym["COPPER"]["badges"]


def test_tp2_propagated_across_all_normalizers():
    mkt_open = {"is_open": True, "status": "PEAK", "event_risk": {}}
    fx_top, _ = sr._normalize_forex_rows(
        [{"symbol": "EUR/USD", "direction": "LONG", "status": "QUALIFIED", "rr_ratio": 2.0, "entry": 1.08, "sl": 1.075, "tp1": 1.09, "tp2": 1.095, "strength_score": 80}],
        mkt_open,
    )
    mtf_top, _ = sr._normalize_mtf_rows(
        "CRYPTO",
        [
            {
                "symbol": "BTCUSDT",
                "exec_tf": "1h",
                "status": "ok",
                "decision": "APPROVED_PAPER",
                "ltp": 50000.0,
                "ltf_15m": {"active_setup": {"direction": "BULLISH", "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0}},
                "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
                "data_quality": {"freshness": "LIVE"},
            }
        ],
        mkt_open,
        "Binance Spot",
    )
    nse_top, _ = sr._normalize_nse_rows(
        {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "top_setups": [{"symbol": "INFY", "direction": "LONG", "entry": 1500, "sl": 1440, "tp1": 1620, "tp2": 1680, "rr_ratio": 2.0, "composite_score": 78}],
        },
        mkt_open,
    )
    assert fx_top[0]["tp2"] == 1.095
    assert mtf_top[0]["tp2"] == 53000.0
    assert nse_top[0]["tp2"] == 1680.0


def test_dispatch_side_effects_respects_gates_caps_and_dedup(monkeypatch):
    monkeypatch.setattr(
        "agents.execution.market_control.is_market_enabled",
        lambda m: str(m).upper() != "NSE",
    )
    existing_open = [
        {"id": "o1", "market": "CRYPTO", "symbol": "BTCUSDT", "direction": "LONG", "status": "ACTIVE"},
        {"id": "o2", "market": "FOREX", "symbol": "GBP/USD", "direction": "SHORT", "status": "PENDING"},
        {"id": "o3", "market": "COMMODITY", "symbol": "GOLD", "direction": "LONG", "status": "TP1_HIT"},
        {"id": "o4", "market": "CRYPTO", "symbol": "ADAUSDT", "direction": "SHORT", "status": "ACTIVE"},
    ]
    tracked_calls = []
    tg_calls = []

    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": list(existing_open)})
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.track_paper_signal",
        lambda payload: tracked_calls.append(payload) or {"id": f"new-{len(tracked_calls)}"},
    )
    monkeypatch.setattr(
        "agents.notifications.telegram_alerts.send_session_radar_batch",
        lambda setups, dedup_minutes=180, tracked_ids=None: tg_calls.append((setups, dedup_minutes, tracked_ids)) or {"sent": 1, "skipped_dedup": 0, "errors": []},
    )

    # Throttled snapshot is completely ignored
    th = sr.dispatch_session_radar_side_effects({"throttled": True, "top_setups": [{"market": "CRYPTO", "symbol": "ETHUSDT", "direction": "LONG", "verdict": "APPROVED_PAPER"}]})
    assert th["skipped_reason"] == "throttled_or_empty"
    assert tracked_calls == [] and tg_calls == []

    snap = {
        "scanned_at_utc": "2026-12-29T14:00:00+00:00",
        "top_setups": [
            # Disabled NSE -> dropped before tracking/Telegram
            {"market": "NSE", "symbol": "RELIANCE", "direction": "LONG", "verdict": "APPROVED_PAPER", "entry": 1300, "sl": 1270, "tp1": 1360},
            # WATCH/NO_TRADE -> dropped
            {"market": "CRYPTO", "symbol": "DOGEUSDT", "direction": "LONG", "verdict": "NO_TRADE", "entry": 0.25, "sl": 0.24, "tp1": 0.28},
            # Duplicate open (CRYPTO, BTCUSDT, LONG) -> skip tracking
            {"market": "CRYPTO", "symbol": "BTCUSDT", "direction": "LONG", "verdict": "APPROVED_PAPER", "timeframe": "1h", "entry": 50000, "sl": 49500, "tp1": 51000},
            # Valid 5th slot -> tracked!
            {"market": "CRYPTO", "symbol": "ETHUSDT", "direction": "LONG", "verdict": "APPROVED_PAPER", "timeframe": "1h", "entry": 2000, "ltp_ref": 2005, "sl": 1960, "tp1": 2080, "tp2": 2120, "session_status": "PEAK"},
            # 6th slot -> blocked by max_open_global=5 cap
            {"market": "FOREX", "symbol": "EUR/USD", "direction": "SHORT", "verdict": "APPROVED_PAPER", "timeframe": "4h", "entry": 1.08, "sl": 1.085, "tp1": 1.07},
        ],
    }
    out = sr.dispatch_session_radar_side_effects(snap, auto_track=True, send_telegram=True, max_open_global=5)
    assert out["auto_tracked"] == 1
    assert out["sent"] == 1
    assert len(tracked_calls) == 1
    assert tracked_calls[0]["symbol"] == "ETHUSDT"
    assert tracked_calls[0]["tp2"] == 2120.0
    assert tracked_calls[0]["current_price"] == 2005.0
    assert tracked_calls[0]["strategy_variant"] == "SESSION_RADAR"
    assert "BTCUSDT:already_open" in out["skipped_track"]
    assert "EUR/USD:max_open_cap(5)" in out["skipped_track"]
    # Telegram only received non-NSE APPROVED_PAPER rows, with tracked_id wired for ETHUSDT
    assert [r["symbol"] for r in tg_calls[0][0]] == ["BTCUSDT", "ETHUSDT", "EUR/USD"]
    assert tg_calls[0][2] == {"CRYPTO:ETHUSDT:LONG": "new-1"}
    by_tg_sym = {r["symbol"]: r for r in tg_calls[0][0]}
    assert by_tg_sym["BTCUSDT"]["track_skip_reason"] == "already_open"
    assert by_tg_sym["EUR/USD"]["track_skip_reason"] == "max_open_cap(5)"
    assert "track_skip_reason" not in by_tg_sym["ETHUSDT"]


def test_cron_session_radar_tick_auth_freshness_and_sweep(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.session_radar import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    # 1. Fail-closed 503 when CRON_SECRET unset
    monkeypatch.delenv("CRON_SECRET", raising=False)
    assert client.post("/api/cron/session-radar-tick").status_code == 503

    # 2. Fail-closed 403 on bad/missing secret
    monkeypatch.setenv("CRON_SECRET", "cron_secret_ok")
    assert client.post("/api/cron/session-radar-tick").status_code == 403
    assert client.post("/api/cron/session-radar-tick", headers={"X-Cron-Secret": "wrong"}).status_code == 403

    # 3. Fresh snapshot (<30m) skips radar scan, still runs backup paper alert sweep
    scan_calls = []
    dispatch_calls = []
    sweep_calls = []
    fresh_iso = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(sr, "build_session_radar_snapshot", lambda: {"scanned_at_utc": fresh_iso})
    monkeypatch.setattr(sr, "run_session_radar_scan", lambda: scan_calls.append(1) or {"posture": "ACTIONABLE", "top_setups": []})
    monkeypatch.setattr(sr, "dispatch_session_radar_side_effects", lambda s: dispatch_calls.append(s) or {"sent": 1, "auto_tracked": 0})
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.check_all_open_paper_alerts",
        lambda limit=25: sweep_calls.append(limit) or {"status": "ok", "open_count": 0, "checked": 0, "transitioned": 0},
    )

    r_fresh = client.post("/api/cron/session-radar-tick", headers={"X-Cron-Secret": "cron_secret_ok"})
    assert r_fresh.status_code == 200
    b_fresh = r_fresh.json()
    assert b_fresh["radar_ran"] is False
    assert b_fresh["radar_skipped"] == "fresh"
    assert scan_calls == [] and dispatch_calls == []
    assert sweep_calls == [25]

    # 4. Stale snapshot triggers scan + side-effect dispatch + backup sweep
    monkeypatch.setattr(sr, "build_session_radar_snapshot", lambda: {"scanned_at_utc": "2026-01-01T00:00:00+00:00"})
    r_stale = client.post("/api/cron/session-radar-tick", headers={"X-Cron-Secret": "cron_secret_ok"})
    assert r_stale.status_code == 200
    b_stale = r_stale.json()
    assert b_stale["radar_ran"] is True
    assert b_stale["notifications"] == {"sent": 1, "auto_tracked": 0}
    assert len(scan_calls) == 1 and len(dispatch_calls) == 1
    assert sweep_calls == [25, 25]


def test_manual_scan_dispatches_only_when_not_throttled(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.session_radar import router

    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    calls = []
    monkeypatch.setattr(sr, "dispatch_session_radar_side_effects", lambda s: calls.append(s) or {"sent": 1, "auto_tracked": 1})

    monkeypatch.setattr(sr, "run_session_radar_scan", lambda: {"posture": "ACTIONABLE", "throttled": True, "top_setups": []})
    assert client.post("/api/session-radar/scan").status_code == 200
    assert calls == []

    monkeypatch.setattr(sr, "run_session_radar_scan", lambda: {"posture": "ACTIONABLE", "throttled": False, "top_setups": [{"symbol": "ETHUSDT"}]})
    resp = client.post("/api/session-radar/scan")
    assert resp.status_code == 200
    assert len(calls) == 1
    assert resp.json()["notifications"] == {"sent": 1, "auto_tracked": 1}


def test_session_radar_clean_regime_and_halt_notice(monkeypatch):
    from agents.notifications import telegram_alerts as tg

    # 1. Clean regime_at_entry: session_status="PEAK" must NOT leak into regime_at_entry
    tracked_payloads = []
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m: True)
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": []})
    monkeypatch.setattr("agents.execution.signal_lifecycle.track_paper_signal", lambda p: tracked_payloads.append(dict(p)) or {"id": "sr-clean-1"})
    monkeypatch.setattr(tg, "send_session_radar_batch", lambda *a, **kw: {"sent": 1, "skipped_dedup": 0, "errors": []})

    snap_ok = {
        "scanned_at_utc": "2026-12-29T16:00:00+00:00",
        "top_setups": [{
            "market": "CRYPTO", "symbol": "BTCUSDT", "direction": "SHORT", "timeframe": "4h",
            "verdict": "APPROVED_PAPER", "entry": 48500.0, "sl": 49100.0, "tp1": 47300.0,
            "session_status": "PEAK", "regime": "",
        }],
    }
    res = sr.dispatch_session_radar_side_effects(snap_ok, auto_track=True)
    assert res["auto_tracked"] == 1
    assert tracked_payloads[0]["regime_at_entry"] == "UNKNOWN"
    assert tracked_payloads[0]["session_status"] == "PEAK"

    # 2. Halt notice fires 1x/day when daily halt blocks >=1.5R candidates (and dedups repeat calls)
    orig_halt_fn = tg.send_session_radar_halt_notice
    halt_calls = []
    monkeypatch.setattr(
        tg,
        "send_session_radar_halt_notice",
        lambda rows, **kw: halt_calls.append((rows, kw)) or {"sent": True, "reason": "sent"},
    )
    snap_halt = {
        "top_setups": [],
        "risk_gate": {"daily_halt_active": True, "consecutive_losses": 3, "max_consecutive_losses": 3},
        "blocked_setups": [
            {"market": "CRYPTO", "symbol": "BNBUSDT", "direction": "SHORT", "timeframe": "4h", "rr": 1.8, "reason_codes": ["Step 6: Daily halt active (3 consecutive losses >= 3)."]},
            {"market": "CRYPTO", "symbol": "XRPUSDT", "direction": "SHORT", "timeframe": "1h", "rr": 0.71, "reason_codes": ["R:R 0.71 < 1.5x"]},
        ],
    }
    res_h = sr.dispatch_session_radar_side_effects(snap_halt, send_telegram=True)
    assert res_h.get("halt_notice_sent") is True
    assert len(halt_calls) == 1 and [r["symbol"] for r in halt_calls[0][0]] == ["BNBUSDT"]

    # 3. Direct unit check of PaperTradingEngine IST day-rollover in get_risk_state()
    from agents.execution import paper_trading as pt_mod

    eng = pt_mod.PaperTradingEngine.__new__(pt_mod.PaperTradingEngine)
    eng._consecutive_losses = 3
    eng._last_trade_date = "2026-12-28"
    monkeypatch.setattr(pt_mod, "_today_ist", lambda: "2026-12-29")
    assert eng._effective_consecutive_losses() == 0
    eng._last_trade_date = "2026-12-29"
    assert eng._effective_consecutive_losses() == 3

    # 4. Real send_session_radar_halt_notice blocks unmocked pytest HTTP
    monkeypatch.setattr(tg, "send_session_radar_halt_notice", orig_halt_fn)
    monkeypatch.setattr(tg, "_BOT_TOKEN", "real-looking")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100999")
    monkeypatch.setattr(tg, "_ENABLED", True)
    tg._MEM_SENT_TS.clear()
    monkeypatch.setattr(tg, "_already_sent", lambda *a, **kw: False)
    assert tg.send_session_radar_halt_notice(snap_halt["blocked_setups"], consecutive_losses=3, max_consecutive_losses=3, date_ist_key="2026-12-29")["reason"] == "blocked_in_pytest"
