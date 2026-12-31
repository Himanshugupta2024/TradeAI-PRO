"""Regression tests for TradeAI PRO Production Audit Fixes (Phases 1-7)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from api.data_honesty import build_unified_feed_health_row
from api.trade_hygiene import IST, is_zombie, select_bulk_targets
from config import settings
from server import app


def test_unified_feed_health_never_claims_live_when_stale_delayed_or_unknown():
    now_iso = datetime.now(timezone.utc).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    # Delayed proxy with fresh delay MUST be DELAYED (never LIVE)
    r_proxy = build_unified_feed_health_row(
        market="COMMODITY",
        provider="YAHOO_CHART_V8_PROXY",
        last_update_utc=now_iso,
        delay_seconds=30.0,
        connection_status="OK",
        data_quality="GOOD",
        is_delayed_proxy=True,
    )
    assert r_proxy["badge"] == "DELAYED"

    # Stale timestamp (> 30 min) MUST be STALE and degrade data_quality
    r_stale = build_unified_feed_health_row(
        market="NSE",
        provider="TRADINGVIEW",
        last_update_utc=old_iso,
        connection_status="OK",
        data_quality="GOOD",
        is_delayed_proxy=False,
    )
    assert r_stale["badge"] == "STALE"
    assert r_stale["data_quality"] == "DEGRADED"

    # Unknown delay without proxy MUST be UNKNOWN (never LIVE)
    r_unk = build_unified_feed_health_row(
        market="CRYPTO",
        provider="BINANCE",
        delay_seconds=None,
        connection_status="UNKNOWN",
        data_quality="GOOD",
    )
    assert r_unk["badge"] == "UNKNOWN"
    assert r_unk["data_quality"] == "DEGRADED"

    # Offline MUST be UNAVAILABLE
    r_off = build_unified_feed_health_row(
        market="PAPER_DB",
        provider="POSTGRES",
        delay_seconds=0.0,
        connection_status="OFFLINE",
        data_quality="GOOD",
    )
    assert r_off["badge"] == "UNAVAILABLE"

    # Truly fresh non-proxy OK feed IS LIVE
    r_live = build_unified_feed_health_row(
        market="PAPER_DB",
        provider="POSTGRES",
        last_update_utc=now_iso,
        delay_seconds=0.5,
        connection_status="OK",
        data_quality="AUTHORITATIVE",
        is_delayed_proxy=False,
    )
    assert r_live["badge"] == "LIVE"


def test_data_health_endpoint_exposes_unified_feed_health_array():
    client = TestClient(app)
    res = client.get("/api/system/data-health")
    assert res.status_code == 200
    body = res.json()
    fh = body.get("feed_health")
    assert isinstance(fh, list) and len(fh) >= 5
    markets = {row["market"] for row in fh}
    assert {"NSE", "CRYPTO", "FOREX", "COMMODITY", "MACRO", "PAPER_DB"}.issubset(markets)
    for row in fh:
        assert {"market", "provider", "last_update_utc", "delay_seconds", "connection_status", "data_quality", "badge"}.issubset(row.keys())
        if row["is_delayed_proxy"]:
            assert row["badge"] != "LIVE"


def test_trade_hygiene_separates_forex_from_crypto():
    now = datetime(2026, 12, 31, 12, 0, tzinfo=IST)
    old = (now - timedelta(days=9)).isoformat()

    z_fx, r_fx = is_zombie({"symbol": "GBP/USD", "signal_type": "FOREX", "entry_time": old}, now=now)
    assert z_fx is True
    assert r_fx == "forex_older_than_7d"

    z_fx2, r_fx2 = is_zombie({"symbol": "EUR/USD", "signal_type": "FOREX", "entry_time": old}, now=now)
    assert z_fx2 is True
    assert r_fx2 == "forex_older_than_7d"

    z_cx, r_cx = is_zombie({"symbol": "BTC/USDT", "signal_type": "CRYPTO", "entry_time": old}, now=now)
    assert z_cx is True
    assert r_cx == "crypto_older_than_7d"

    # Intraday bulk close selector must hold Forex, Crypto, and Swing positions
    picked = select_bulk_targets(
        [
            {"id": 1, "symbol": "TCS", "signal_type": "INTRADAY", "entry_time": old},
            {"id": 2, "symbol": "GBP/USD", "signal_type": "FOREX", "entry_time": old},
            {"id": 3, "symbol": "BTC/USDT", "signal_type": "CRYPTO", "entry_time": old},
        ],
        mode="intraday",
        now=now,
    )
    assert [t["id"] for t in picked] == [1]


def test_currency_yahoo_source_does_not_claim_live():
    src = Path(__file__).resolve().parents[1].joinpath("agents/execution/currency.py").read_text(encoding="utf-8")
    assert "YAHOO_CHART_V8_LIVE" not in src
    assert "YAHOO_CHART_V8_DELAYED" in src


def test_paper_desk_reports_total_closed_trades_metadata():
    client = TestClient(app)
    res = client.get("/api/paper/desk?limit=10")
    assert res.status_code == 200
    body = res.json()
    assert "total_closed_trades" in body
    assert body["closed_history_limit"] == 10


def test_admin_auth_guards_all_destructive_and_mutating_routes(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "audit-secret-admin-key-123")
    monkeypatch.setenv("ADMIN_API_KEY", "audit-secret-admin-key-123")
    client = TestClient(app)

    protected = [
        ("POST", "/api/paper-alerts/check-all", None),
        ("POST", "/api/paper-alerts/abc123/check", None),
        ("POST", "/api/paper-alerts/abc123/close", {"reason": "MANUAL_EXIT"}),
        ("POST", "/api/paper-alerts/abc123/breakeven", None),
        ("POST", "/api/paper-alerts/abc123/send-telegram", None),
        ("DELETE", "/api/paper-alerts/abc123", None),
        ("DELETE", "/api/paper-alerts", None),
        ("POST", "/api/research/next-day-picks/generate", {}),
        ("POST", "/api/research/next-day-picks/resolve", {"report_id": "missing"}),
        ("POST", "/api/swing/scan-now", None),
    ]
    for method, path, body in protected:
        r_unauth = client.request(method, path, json=body)
        assert r_unauth.status_code == 401, f"{method} {path} returned {r_unauth.status_code}, expected 401"
        r_wrong = client.request(method, path, json=body, headers={"X-Admin-Key": "wrong-key"})
        assert r_wrong.status_code == 403, f"{method} {path} returned {r_wrong.status_code}, expected 403"


def test_admin_html_never_persists_admin_key_in_localstorage():
    html = Path(__file__).resolve().parents[1].joinpath("dashboard/admin.html").read_text(encoding="utf-8")
    assert "localStorage.setItem('tradeai_admin_key'" not in html
    assert "localStorage.setItem('admin_api_key'" not in html
    assert "sessionStorage.setItem('tradeai_admin_key'" in html
    assert "_rawApiCall('/api/paper-alerts/check-all', 'POST')" in html
