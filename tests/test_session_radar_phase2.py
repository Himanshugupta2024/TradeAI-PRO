"""Phase 2 offline tests: global market holidays, DQ hard gates, OHLC sanity, quota/outage tracking."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agents.market_intelligence import session_radar as sr


@pytest.fixture(autouse=True)
def _clean_radar_state(monkeypatch):
    mem: dict = {}
    sr.reset_session_radar_state()
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: mem.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: mem.__setitem__(k, v))
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.count_today_radar_consecutive_losses",
        lambda now_utc=None: 0,
    )
    yield mem


def _all_focus() -> dict:
    return {"active_focus": "all", "nse_enabled": True, "crypto_enabled": True, "forex_enabled": True, "commodity_enabled": True}


def test_phase2_global_holidays_close_fx_and_comex_keep_crypto_24x7():
    # Good Friday 2026-04-03 13:30 UTC (19:00 IST — normally PEAK London+NY overlap!)
    dt_gf = datetime(2026, 4, 3, 13, 30, tzinfo=timezone.utc)
    mat = sr.get_session_matrix(dt_utc=dt_gf, focus_state=_all_focus(), commodity_enabled=True)
    by_mkt = {m["market"]: m for m in mat["markets"]}
    assert by_mkt["FOREX"]["status"] == "CLOSED" and by_mkt["FOREX"]["is_open"] is False
    assert "Good Friday" in by_mkt["FOREX"]["session_label"]
    assert by_mkt["COMMODITY"]["status"] == "CLOSED" and by_mkt["COMMODITY"]["is_open"] is False
    assert "Good Friday" in by_mkt["COMMODITY"]["session_label"]
    # Crypto stays live 24/7 even on global holidays
    assert by_mkt["CRYPTO"]["is_open"] is True
    assert by_mkt["CRYPTO"]["status"] in ("LIVE", "PEAK")

    # Christmas 2026-12-25 & New Year's Day 2027-01-01
    for dt_h in (datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc), datetime(2027, 1, 1, 14, 0, tzinfo=timezone.utc)):
        m2 = {m["market"]: m for m in sr.get_session_matrix(dt_utc=dt_h, focus_state=_all_focus(), commodity_enabled=True)["markets"]}
        assert m2["FOREX"]["status"] == "CLOSED"
        assert m2["COMMODITY"]["status"] == "CLOSED"
        assert m2["CRYPTO"]["is_open"] is True

    # Missing year fails open cleanly (does not fabricate closure)
    is_hol, name = sr._is_global_market_holiday(datetime(2035, 1, 2, tzinfo=timezone.utc).date())
    assert is_hol is False and name == ""


def test_phase2_mtf_dq_envelope_freshness_status_and_ohlc_block_approval():
    mkt_open = {"is_open": True, "status": "PEAK", "event_risk": {}}

    def _base(sym: str, dq: dict, extra: dict | None = None) -> dict:
        row = {
            "symbol": sym,
            "exec_tf": "1h",
            "status": "ok",
            "decision": "APPROVED_PAPER",
            "ltp": 50000.0,
            "ltf_15m": {"active_setup": {"direction": "BULLISH", "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0}},
            "checklist": {"risk_summary": {"risk_reward": 2.0}, "blocking_reasons": []},
            "data_quality": dq,
        }
        if extra:
            row.update(extra)
        return row

    rows = [
        _base("GOODUSDT", {"freshness_status": "LIVE", "block_trading": False, "exchange_timestamp": "2026-12-30T12:00:00Z", "quote_age_seconds": 12.0, "quality_pct": 100.0}),
        _base("STALEUSDT", {"freshness_status": "STALE", "block_trading": True}),
        _base("CORRUPTUSDT", {"freshness_status": "CORRUPT", "block_trading": True}),
        _base("UNAVAILUSDT", {"freshness_status": "UNAVAILABLE", "block_trading": True}),
        _base("OOO_USDT", {"freshness_status": "LIVE", "out_of_order_count": 2}),
        _base("DUP_USDT", {"freshness_status": "LIVE", "duplicate_count": 1}),
        _base("GAP_USDT", {"freshness_status": "LIVE", "missing_bars_estimate": 4}),
        _base("BADOHLC", {"freshness_status": "LIVE"}, extra={"ohlc": {"open": 100.0, "high": 99.0, "low": 95.0, "close": 98.0}}),
    ]
    top, blocked = sr._normalize_mtf_rows("CRYPTO", rows, mkt_open, "Binance Spot")
    assert [r["symbol"] for r in top] == ["GOODUSDT"]
    assert top[0]["data_source_ts"] == "2026-12-30T12:00:00Z"
    assert top[0]["data_quality_summary"]["quote_age_seconds"] == 12.0

    bmap = {r["symbol"]: r for r in blocked}
    assert "DATA_STALE" in bmap["STALEUSDT"]["reason_codes"]
    assert "DATA_CORRUPT" in bmap["CORRUPTUSDT"]["reason_codes"]
    assert "DATA_UNAVAILABLE" in bmap["UNAVAILUSDT"]["reason_codes"]
    assert any("DATA_OUT_OF_ORDER" in r for r in bmap["OOO_USDT"]["reason_codes"])
    assert any("DATA_DUPLICATE_BARS" in r for r in bmap["DUP_USDT"]["reason_codes"])
    assert any("DATA_MISSING_BARS" in r for r in bmap["GAP_USDT"]["reason_codes"])
    assert any("OHLC_INVALID" in r for r in bmap["BADOHLC"]["reason_codes"])


def test_phase2_provider_quota_tracks_451_yahoo_error_and_degraded_fallback(_clean_radar_state):
    dt = datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc)

    def _boom_crypto(_rs):
        raise RuntimeError("HTTP 451 restricted region")

    def _boom_commodity(_rs):
        raise RuntimeError("query1.finance.yahoo.com timeout")

    res = sr.run_session_radar_scan(
        dt_utc=dt,
        focus_state={"active_focus": "all", "nse_enabled": False, "crypto_enabled": True, "forex_enabled": True, "commodity_enabled": True},
        commodity_enabled=True,
        forex_provider=lambda: [],
        crypto_provider=_boom_crypto,
        commodity_provider=_boom_commodity,
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    pq = res["provider_quota"]["providers"]
    assert pq["CRYPTO"]["status"] == "HTTP_451" and pq["CRYPTO"]["http_451_count"] == 1
    assert pq["COMMODITY"]["status"] == "YAHOO_ERROR" and pq["COMMODITY"]["yahoo_error_count"] == 1
    assert pq["FOREX"]["status"] == "OK"
    assert "NSE" not in pq  # disabled market omitted from filtered quota payload

    # When Forex falls back to degraded cache, rows become CACHED_DEGRADED and cannot be approved
    sr._record_provider_status("FOREX", status="DEGRADED", source="latest_forex_scan:v1", degraded_fallback=True)
    fx_top, fx_blocked = sr._normalize_forex_rows(
        [{"symbol": "EUR/USD", "direction": "LONG", "status": "QUALIFIED", "rr_ratio": 2.0, "entry": 1.08, "sl": 1.075, "tp1": 1.09, "strength_score": 80}],
        {"is_open": True, "status": "PEAK", "event_risk": {}},
        cache_age_min=15.0,
    )
    assert fx_top == []
    assert fx_blocked[0]["freshness"] == "CACHED_DEGRADED"
    assert "DATA_CACHED_DEGRADED" in fx_blocked[0]["reason_codes"]

    # Side effects also refuse CACHED_DEGRADED rows
    out = sr.dispatch_session_radar_side_effects({"top_setups": fx_blocked}, auto_track=True, send_telegram=False)
    assert out["auto_tracked"] == 0
