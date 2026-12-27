"""Offline unit & TestClient tests for Crypto MTF Setup Evaluator."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.market_intelligence.crypto_mtf_scanner import (
    compute_htf_bias,
    evaluate_crypto_mtf_symbol,
    normalize_mtf_symbols,
    reset_crypto_mtf_cache,
    scan_crypto_mtf_setups,
)
from api.routers.crypto import router as crypto_router


def _gen_klines(n: int, *, step_minutes: int, start_price: float, drift: float, end_utc: datetime, impulse_bull: bool = False):
    t0 = end_utc - timedelta(minutes=step_minutes * n)
    rows = []
    px = start_price
    for i in range(n):
        ts_ms = int((t0 + timedelta(minutes=step_minutes * i)).timestamp() * 1000)
        o = px
        c = px + drift
        h = max(o, c) + abs(drift) * 0.6 + 0.1
        l = min(o, c) - abs(drift) * 0.6 - 0.1
        vol = 1000.0
        if impulse_bull and i == n - 4:
            # Bearish OB candle
            o, h, l, c, vol = px, px + 0.2, px - 0.6, px - 0.5, 1800.0
        elif impulse_bull and i == n - 3:
            # Strong bullish displacement breaking prior swing high
            o, h, l, c, vol = px - 0.5, px + 4.5, px - 0.6, px + 4.2, 6000.0
        elif impulse_bull and i == n - 2:
            # Last completed bar with elevated volume
            o, h, l, c, vol = px + 4.2, px + 4.8, px + 3.8, px + 4.4, 3200.0
        rows.append([ts_ms, str(o), str(h), str(l), str(c), str(vol)])
        px = c
    return rows


def test_normalize_symbols_caps_at_8():
    syms = normalize_mtf_symbols("btc,eth/usdt,sol,bnb,xrp,ada,doge,avax,matic,link")
    assert len(syms) == 8
    assert syms[0] == "BTCUSDT" and syms[1] == "ETHUSDT"


def test_mtf_approved_paper_vs_conflicted_and_funding_veto(monkeypatch):
    reset_crypto_mtf_cache()
    now = datetime(2026, 12, 26, 13, 0, tzinfo=timezone.utc)
    healthy_rs = {"open_positions_count": 0, "consecutive_losses_today": 0, "circuit_breaker_active": False}

    def bull_spot_fetcher(path: str, timeout: float):
        if "interval=1d" in path:
            return _gen_klines(60, step_minutes=1440, start_price=100.0, drift=1.0, end_utc=now)
        if "interval=4h" in path:
            return _gen_klines(60, step_minutes=240, start_price=100.0, drift=0.5, end_utc=now)
        if "interval=15m" in path:
            return _gen_klines(60, step_minutes=15, start_price=100.0, drift=0.1, end_utc=now, impulse_bull=True)
        return None

    neutral_deriv = lambda s: {
        "status": "live", "oi_mode": "LIVE_OI", "funding_rate": 0.0001,
        "funding_rate_pct": 0.01, "funding_signal": "NEUTRAL", "basis_pct": 0.02, "open_interest_usd": 1e9,
    }
    # Default rule switch disables 15m signals explicitly
    res_15m_blocked = evaluate_crypto_mtf_symbol(
        "ETHUSDT", mode="perp", risk_state=healthy_rs, spot_fetcher=bull_spot_fetcher, deriv_fetcher=neutral_deriv, now_utc=now
    )
    assert res_15m_blocked["decision"] == "NO_TRADE"
    assert any("TIMEFRAME_15M_DISABLED" in r for r in res_15m_blocked["checklist"]["blocking_reasons"])

    # With switch turned off, rest of MTF pipeline approves clean setup
    monkeypatch.setattr(
        "agents.execution.dynamic_sl_tp.get_rule_switches",
        lambda overrides=None: {
            "cost_filter_enabled": False, "use_backtest_cost_model": False,
            "disable_15m_signals": False, "nse_cash_no_overnight_short": False,
            "enforce_fill_rr_gate": False, "disable_quality_score_gating": True,
            "force_hybrid_stop_mode": True,
        },
    )
    res_ok = evaluate_crypto_mtf_symbol(
        "ETHUSDT", mode="perp", risk_state=healthy_rs, spot_fetcher=bull_spot_fetcher, deriv_fetcher=neutral_deriv, now_utc=now
    )
    assert res_ok["htf"]["htf_trend"] == "BULLISH"
    assert res_ok["ltf_15m"]["volume_confirmed"] is True
    assert res_ok["decision"] == "APPROVED_PAPER"
    assert res_ok["checklist"]["risk_summary"]["cost_status"] == "ESTIMATED_FEE_PROFILE"

    # Extreme funding vetoes LONG
    veto_deriv = lambda s: {
        "status": "live", "oi_mode": "LIVE_OI", "funding_rate": 0.0008,
        "funding_rate_pct": 0.08, "funding_signal": "LONG_CROWDED_VETO", "basis_pct": 0.30, "open_interest_usd": 1e9,
    }
    res_veto = evaluate_crypto_mtf_symbol(
        "ETHUSDT", mode="perp", risk_state=healthy_rs, spot_fetcher=bull_spot_fetcher, deriv_fetcher=veto_deriv, now_utc=now
    )
    assert res_veto["decision"] == "NO_TRADE"
    assert any("funding" in r.lower() for r in res_veto["checklist"]["blocking_reasons"])

    # Conflicted HTF (1D bearish vs 4H bullish) -> NO_TRADE
    def conflict_spot_fetcher(path: str, timeout: float):
        if "interval=1d" in path:
            return _gen_klines(60, step_minutes=1440, start_price=200.0, drift=-1.0, end_utc=now)
        if "interval=4h" in path:
            return _gen_klines(60, step_minutes=240, start_price=100.0, drift=0.5, end_utc=now)
        return _gen_klines(60, step_minutes=15, start_price=100.0, drift=0.1, end_utc=now, impulse_bull=True)

    res_conf = evaluate_crypto_mtf_symbol(
        "BTCUSDT", mode="spot", risk_state=healthy_rs, spot_fetcher=conflict_spot_fetcher, deriv_fetcher=neutral_deriv, now_utc=now
    )
    assert res_conf["htf"]["htf_trend"] == "CONFLICTED"
    assert res_conf["decision"] == "NO_TRADE"


def test_mtf_stale_or_missing_klines_and_blocked_fapi():
    reset_crypto_mtf_cache()
    now = datetime(2026, 12, 26, 13, 0, tzinfo=timezone.utc)
    old_end = now - timedelta(hours=10)

    def stale_fetcher(path: str, timeout: float):
        if "interval=15m" in path:
            return _gen_klines(40, step_minutes=15, start_price=100.0, drift=0.1, end_utc=old_end, impulse_bull=True)
        return _gen_klines(40, step_minutes=240, start_price=100.0, drift=0.2, end_utc=old_end)

    unavail_deriv = lambda s: {
        "status": "unavailable", "oi_mode": "PRICE_VOLUME_ONLY", "funding_rate": None, "funding_signal": "UNAVAILABLE",
    }
    res_stale = evaluate_crypto_mtf_symbol(
        "SOLUSDT", mode="perp", risk_state={"open_positions_count": 0, "consecutive_losses_today": 0, "circuit_breaker_active": False},
        spot_fetcher=stale_fetcher, deriv_fetcher=unavail_deriv, now_utc=now,
    )
    assert res_stale["data_quality"]["block_trading"] is True
    assert res_stale["derivatives"]["oi_mode"] == "PRICE_VOLUME_ONLY"
    assert res_stale["decision"] == "NO_TRADE"

    # Empty upstream -> unavailable + NO_TRADE
    res_empty = scan_crypto_mtf_setups(
        ["BTCUSDT"], spot_fetcher=lambda p, t: None, deriv_fetcher=unavail_deriv, now_utc=now
    )
    assert res_empty["summary"]["unavailable"] == 1
    assert res_empty["setups"][0]["decision"] == "NO_TRADE"


def test_mtf_api_route_private_no_store_and_validation():
    app = FastAPI()
    app.include_router(crypto_router)
    client = TestClient(app)

    with patch("agents.execution.market_control.is_crypto_research_allowed", return_value=True), \
         patch("api.routers.checklist.svc._get_engine", side_effect=RuntimeError("db down")), \
         patch("agents.market_intelligence.crypto_mtf_scanner.scan_crypto_mtf_setups", return_value={"mode": "spot", "summary": {"scanned": 1, "approved_paper": 0, "no_trade": 1, "unavailable": 0}, "setups": []}) as mock_scan:
        resp = client.get("/api/crypto/mtf-setups?symbols=BTCUSDT&mode=spot")
        assert resp.status_code == 200
        assert "private" in resp.headers.get("cache-control", "")
        assert "no-store" in resp.headers.get("cache-control", "")
        # Verify fail-closed risk state forwarded
        passed_rs = mock_scan.call_args.kwargs["risk_state"]
        assert passed_rs.get("risk_state_unavailable") is True

    with patch("agents.execution.market_control.is_crypto_research_allowed", return_value=True):
        bad = client.get("/api/crypto/mtf-setups?symbols=BTCUSDT&mode=invalid")
        assert bad.status_code == 400
