"""Offline unit & TestClient tests for Paper Signal Lifecycle (TP1/TP2/Trailing SL)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agents.execution.signal_lifecycle import (
    evaluate_alert_candle,
    format_signal_card_text,
    reset_lifecycle_memory,
    track_paper_signal,
)
from agents.notifications import telegram_alerts
from server import app


@pytest.fixture(autouse=True)
def _clean_lifecycle(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dst
    from config import settings as _cfg

    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda k, v: None)
    # Isolate legacy unit alert-lifecycle math tests from shared PaperTradingEngine settlement
    # (linked engine settlement is verified end-to-end in tests/test_paper_capital_unification.py).
    monkeypatch.setattr(_cfg, "PAPER_LIFECYCLE_SETTLE_TO_ENGINE", False)
    # Clear ADMIN_API_KEY in unit fixtures unless a test explicitly tests auth enforcement.
    monkeypatch.setattr(_cfg, "ADMIN_API_KEY", "")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    # Isolate legacy geometry/replay/warning-flow unit fixtures from the newly
    # enforced production defaults (real production defaults are asserted in test_entry_gate.py).
    _orig_rules = _dst.get_rule_switches

    def _fixture_rules(overrides=None):
        merged = dict(_orig_rules(None))
        merged["cost_filter_enabled"] = False
        merged["disable_15m_signals"] = False
        if isinstance(overrides, dict):
            for k, v in overrides.items():
                if v is not None:
                    merged[k] = v
        return merged

    monkeypatch.setattr(_dst, "get_rule_switches", _fixture_rules)
    monkeypatch.setattr(_dst, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    # Stub combined risk state reader for isolated lifecycle math/replay tests
    # (fail-closed behavior is explicitly tested in tests/test_entry_gate.py).
    monkeypatch.setattr(
        "agents.execution.entry_gate.read_live_combined_risk_state",
        lambda: {
            "open_positions_count": 0,
            "max_open_positions": 5,
            "consecutive_losses": 0,
            "max_consecutive_losses": 3,
            "daily_loss_pct": 0.0,
            "daily_loss_limit_pct": 3.0,
            "circuit_breaker_active": False,
        },
    )


def test_geometry_and_min_rr_validation():
    with pytest.raises(ValueError, match="SL < Entry < TP1"):
        track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 50500, "tp1": 51000})

    with pytest.raises(ValueError, match="below minimum 1.5x"):
        track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 49000, "tp1": 51000})

    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entry": 47276,
        "sl": 47123,
        "tp1": 47599,
        "tp2": 47712,
    })
    assert al["status"] == "PENDING"
    assert al["rr_tp1"] >= 2.0
    txt = format_signal_card_text(al)
    assert "BTCUSDT LONG (PAPER" in txt
    assert "47,276.00" in txt and "47,599.00" in txt and "47,712.00" in txt


def test_same_candle_sl_first_conservative_resolution():
    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entry": 50000,
        "sl": 49500,
        "tp1": 51000,
        "tp2": 51500,
        "trigger_immediately": True,
    })
    updated, evs = evaluate_alert_candle(al, high=52000, low=49400, close=51200)
    assert updated["status"] == "SL_HIT"
    assert updated["points_booked"] == -500.0
    assert evs[-1]["type"] == "SL_HIT"


def test_tp1_moves_sl_to_breakeven_then_tp2_books_points():
    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entry": 47276,
        "sl": 47123,
        "tp1": 47599,
        "tp2": 47712,
        "trigger_immediately": True,
    })
    al, ev1 = evaluate_alert_candle(al, high=47610, low=47290, close=47600)
    assert al["status"] == "TP1_HIT"
    assert al["breakeven_active"] is True
    # Fee-adjusted breakeven places SL slightly above entry (>= entry, never loosens)
    assert al["current_sl"] >= 47276.0
    assert al["current_sl"] == pytest.approx(47276.0 + al["cost_be_offset"], rel=1e-6)
    assert ev1[-1]["type"] == "TP1_HIT"

    # Next candle reaches TP2 cleanly
    al, ev2 = evaluate_alert_candle(al, high=47750, low=47500, close=47720)
    assert al["status"] == "TP2_HIT"
    assert al["points_booked"] == 436.0
    assert ev2[-1]["type"] == "TP2_HIT"


def test_tp1_breakeven_exit_never_loosens_sl():
    al = track_paper_signal({
        "symbol": "ETHUSDT",
        "direction": "SHORT",
        "entry": 2000,
        "sl": 2050,
        "tp1": 1900,
        "tp2": 1820,
        "trigger_immediately": True,
    })
    al, _ = evaluate_alert_candle(al, high=1980, low=1890, close=1905)
    assert al["status"] == "TP1_HIT"
    # SHORT fee-adjusted breakeven sits slightly below entry (<= entry, never loosens)
    assert al["current_sl"] <= 2000.0
    assert al["current_sl"] == pytest.approx(2000.0 - al["cost_be_offset"], rel=1e-6)

    # Retrace back to entry closes at fee-adjusted breakeven
    al, _ = evaluate_alert_candle(al, high=2005, low=1930, close=1990)
    assert al["status"] == "BE_TRAIL_EXIT"
    assert al["points_booked"] >= 0.0


def test_telegram_helper_no_ops_honestly_when_unconfigured(monkeypatch):
    monkeypatch.setattr(telegram_alerts, "_BOT_TOKEN", "")
    monkeypatch.setattr(telegram_alerts, "_CHAT_ID", "")
    res = telegram_alerts.send_paper_lifecycle_text("BTCUSDT", "TP1_HIT", "test")
    assert res == {"sent": False, "reason": "not_configured"}


def test_paper_alerts_api_private_no_store_and_validation(monkeypatch):
    client = TestClient(app)

    bad = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 51000, "tp1": 52000,
    })
    assert bad.status_code == 400

    ok = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT", "direction": "LONG", "entry": 47276, "sl": 47123, "tp1": 47599, "tp2": 47712,
    })
    assert ok.status_code == 200
    cc = ok.headers.get("cache-control", "").lower()
    assert "private" in cc and "no-store" in cc
    aid = ok.json()["alert"]["id"]

    lst = client.get("/api/paper-alerts")
    assert lst.status_code == 200
    assert lst.json()["total"] == 1

    monkeypatch.setattr(telegram_alerts, "_BOT_TOKEN", "")
    monkeypatch.setattr(telegram_alerts, "_CHAT_ID", "")
    tg = client.post(f"/api/paper-alerts/{aid}/send-telegram")
    assert tg.status_code == 200
    assert tg.json()["sent"] is False
    assert tg.json()["reason"] == "not_configured"

    miss = client.post("/api/paper-alerts/doesnotexist/check")
    assert miss.status_code == 404


def test_stats_delete_and_clear_closed_preserves_active():
    client = TestClient(app)
    a1 = track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 47000, "sl": 46500, "tp1": 48000, "tp2": 48500, "trigger_immediately": True})
    a2 = track_paper_signal({"symbol": "ETHUSDT", "direction": "LONG", "entry": 2000, "sl": 1950, "tp1": 2100, "tp2": 2200, "trigger_immediately": True})
    # Advance a1 directly to SL_HIT using evaluate_alert_candle via module state
    from agents.execution import signal_lifecycle as sl_mod
    updated_a1, _ = evaluate_alert_candle(a1, high=47100, low=46400, close=46450)
    with sl_mod._LOCK:
        alerts = sl_mod._load_alerts()
        for i, item in enumerate(alerts):
            if item["id"] == a1["id"]:
                alerts[i] = updated_a1
        sl_mod._save_alerts(alerts)

    r_list = client.get("/api/paper-alerts")
    assert r_list.status_code == 200
    st = r_list.json()["stats"]
    assert st["active"] == 1
    assert st["sl_hit"] == 1
    assert st["net_points_booked"] == -500.0

    # Clear closed must delete a1 (SL_HIT) and preserve a2 (ACTIVE)
    r_clr = client.delete("/api/paper-alerts")
    assert r_clr.status_code == 200
    assert r_clr.json()["removed_count"] == 1
    r_after = client.get("/api/paper-alerts").json()
    assert r_after["total"] == 1
    assert r_after["alerts"][0]["id"] == a2["id"]

    # Delete individual active alert
    r_del = client.delete(f"/api/paper-alerts/{a2['id']}")
    assert r_del.status_code == 200
    assert client.get("/api/paper-alerts").json()["total"] == 0


def test_all_six_markets_lifecycle_feedback_and_fill_rr(monkeypatch):
    from agents.analytics import feedback_loop as fb_mod
    from agents.execution import signal_lifecycle as sl_mod

    # 1. All 6 market terminals normalize to distinct canonical buckets & tickers
    assert sl_mod.normalize_market_bucket("ORDERBLOCK", "RELIANCE", "OB_SETUP") == "ORDERBLOCK"
    assert sl_mod.normalize_market_bucket("FUTURES", "NIFTYFUT", "FNO") == "FNO"
    assert sl_mod.normalize_market_bucket("CRYPTO", "BTCUSDT", "BREAKOUT") == "CRYPTO"
    assert sl_mod.normalize_market_bucket("FOREX", "EUR/USD", "SWING") == "FOREX"
    assert sl_mod.normalize_market_bucket("MCX", "GOLD", "COMMODITY") == "COMMODITY"
    assert sl_mod.normalize_market_bucket("INDEX", "^NSEI", "INDEX_MOVER") == "INDEX_MOVERS"
    assert sl_mod._to_yahoo_ticker("EUR/USD", "FOREX") == "EURUSD=X"
    assert sl_mod._to_yahoo_ticker("GOLD", "COMMODITY") == "GC=F"
    assert sl_mod._to_yahoo_ticker("NIFTY", "FNO") == "^NSEI"

    # 2. Closing a tracked alert logs outcome once to TradeOutcomeLogger with matching market bucket
    logged = []

    class _FakeLogger:
        def log_closed_trade(self, **kwargs):
            logged.append(kwargs)
            return 901

    monkeypatch.setattr(fb_mod, "TradeOutcomeLogger", _FakeLogger)
    al = track_paper_signal({
        "symbol": "EUR/USD",
        "market": "FOREX",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 1.1000,
        "sl": 1.0950,
        "tp1": 1.1100,
        "tp2": 1.1150,
        "strategy_variant": "HYBRID_SL",
        "regime_at_entry": "TRENDING",
        "quality_score": 68.0,
        "trigger_immediately": True,
    })
    assert al["market"] == "FOREX"
    assert al["entry_fill_price"] > 1.1000
    assert al["rr_at_fill"] < al["rr_tp1"]

    closed_al, evs = sl_mod.check_paper_alert(al["id"], bar_override=(1.1020, 1.0940, 1.0945, 0.0020))
    assert closed_al["status"] == "SL_HIT"
    assert closed_al["feedback_status"] == "LOGGED_PAPER_FORWARD"
    assert evs
    assert len(logged) == 1
    assert logged[0]["asset_class"] == "FOREX"
    assert logged[0]["trade_id"] == f"pa-{al['id']}"
    assert logged[0]["confidence"] == 68.0

    # Re-check finalized alert must NOT double-log
    sl_mod.check_paper_alert(al["id"], bar_override=(1.1020, 1.0940, 1.0945, 0.0020))
    assert len(logged) == 1

    # 3. Learning status endpoint exposes all 6 markets honestly
    client = TestClient(app)
    r_st = client.get("/api/intelligence/learning-status")
    assert r_st.status_code == 200
    assert "no-store" in r_st.headers.get("cache-control", "").lower()
    body = r_st.json()
    buckets = {m["bucket"] for m in body["markets"]}
    assert buckets == {"ORDERBLOCK", "FNO", "CRYPTO", "FOREX", "COMMODITY", "INDEX_MOVERS"}
    assert body["paper_only"] is True
    assert all(m["auto_feed_connected"] is True for m in body["markets"])
    assert body["ml_gate"]["approved"] is False  # model_meta.json fails Brier/LogLoss/ECE

    # 4. Checklist fill-R:R gate blocks planned 1.50R when adverse fill drops R:R below 1.50
    r_chk = client.post("/api/checklist/evaluate", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "strategy_mode": "INTRADAY",
        "regime": "TRENDING",
        "htf_trend": "BULLISH",
        "has_ob_zone": True,
        "has_fvg": True,
        "ltf_structure_event": "BOS",
        "volume_confirmed": True,
        "entry_price": 100.0,
        "stop_loss": 98.0,
        "target_price": 103.0,  # planned 1.50R -> adverse fill ~100.07 drops below 1.50R
        "capital_inr": 100000.0,
        "max_risk_pct": 1.0,
        "estimated_fees_inr": 10.0,
        "estimated_slippage_inr": 5.0,
        "quote_fresh": True,
    })
    assert r_chk.status_code == 200
    chk_body = r_chk.json()
    assert chk_body["verdict"] == "NO_TRADE"
    assert chk_body["risk_summary"]["fill_rr_below_min"] is True
    assert chk_body["risk_summary"]["simulated_entry_fill"]["rr_at_fill"] < 1.5


def test_net_r_stats_manual_close_be_and_15m_warning():
    from agents.execution import signal_lifecycle as sl_mod

    # Default timeframe is 1h; explicit 15m flags timeframe_warning
    a_def = track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 49000, "tp1": 52000, "tp2": 53000, "trigger_immediately": True})
    assert a_def["timeframe"] == "1h"
    assert a_def["timeframe_warning"] is None

    a_15 = track_paper_signal({"symbol": "XRPUSDT", "direction": "LONG", "timeframe": "15m", "entry": 1.0, "sl": 0.9, "tp1": 1.2, "tp2": 1.3})
    assert a_15["timeframe_warning"] == "15M_HIGH_NOISE"

    # Cross-coin R accounting: BTC +2R (TP2 +3000 / 1000 = +3R) vs XRP cancelled (0 trades) vs SOL -1R
    a_btc, _ = evaluate_alert_candle(a_def, high=53100, low=50100, close=53050)
    with sl_mod._LOCK:
        rows = sl_mod._load_alerts()
        rows = [a_btc if r["id"] == a_btc["id"] else r for r in rows]
        sl_mod._save_alerts(rows)

    a_sol = track_paper_signal({"symbol": "SOLUSDT", "direction": "SHORT", "entry": 100, "sl": 110, "tp1": 80, "tp2": 70, "trigger_immediately": True})
    client = TestClient(app)

    # Cancel PENDING XRP setup
    r_cancel = client.post(f"/api/paper-alerts/{a_15['id']}/close", json={"reason": "USER_CANCEL"})
    assert r_cancel.status_code == 200
    assert r_cancel.json()["alert"]["status"] == "CANCELLED"

    # Move SOL SHORT SL to fee-adjusted BE (must tighten <= entry, never loosen)
    r_be = client.post(f"/api/paper-alerts/{a_sol['id']}/breakeven")
    assert r_be.status_code == 200
    assert r_be.json()["status"] == "OK"
    assert r_be.json()["alert"]["current_sl"] <= 100.0
    assert r_be.json()["alert"]["breakeven_active"] is True
    r_be2 = client.post(f"/api/paper-alerts/{a_sol['id']}/breakeven")
    assert r_be2.status_code == 200
    assert r_be2.json()["status"] == "ALREADY_AT_OR_BETTER_THAN_BE"

    # Manual close SOL SHORT @ 95 (+5 pts / 10 risk = +0.5R)
    r_close = client.post(f"/api/paper-alerts/{a_sol['id']}/close", json={"exit_price": 95.0, "reason": "MANUAL_EXIT"})
    assert r_close.status_code == 200
    assert r_close.json()["alert"]["status"] == "MANUAL_EXIT"
    assert r_close.json()["alert"]["points_booked"] == 5.0

    # Reject closing already finalized trade
    assert client.post(f"/api/paper-alerts/{a_sol['id']}/close", json={"exit_price": 90.0}).status_code == 400

    # Net R = +3.0R + 0.5R = +3.5R across 2 R-closed trades (100% WR, avg +1.75R)
    st = client.get("/api/paper-alerts").json()["stats"]
    assert st["closed_r_trades"] == 2
    assert st["net_r_booked"] == 3.5
    assert st["avg_r"] == 1.75
    assert st["win_rate_pct"] == 100.0
    assert st["manual_exit"] == 1
    assert st["cancelled"] == 1


def test_leverage_isolated_liq_math_block_and_terminal_state(monkeypatch):
    from agents.analytics import feedback_loop as fb_mod
    from agents.execution import signal_lifecycle as sl_mod

    # 1. Spot 1x default: no liquidation price
    m1 = sl_mod.compute_isolated_liq_metrics("LONG", 50000, 49000, 1.0)
    assert m1["est_liq_price"] is None
    assert m1["liq_status"] == "SPOT_NO_LIQ"
    assert m1["margin_mode"] == "SPOT"

    # 2. Risk invariance across 1x / 5x / 10x: SL distance & R:R unchanged; fee% scales linearly
    a1 = track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 49000, "tp1": 52000, "leverage": 1})
    a5 = track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 49000, "tp1": 52000, "leverage": 5})
    a10 = track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 49000, "tp1": 52000, "leverage": 10})
    assert a1["original_sl"] == a5["original_sl"] == a10["original_sl"] == 49000.0
    assert a1["rr_tp1"] == a5["rr_tp1"] == a10["rr_tp1"] == 2.0
    assert a5["est_liq_price"] == pytest.approx(50000 * (1 - 0.2 + 0.005), rel=1e-6)
    assert a10["est_liq_price"] == pytest.approx(50000 * (1 - 0.1 + 0.005), rel=1e-6)
    assert a10["fee_pct_on_margin"] == pytest.approx(a1["fee_pct_on_margin"] * 10, rel=1e-6)

    # 3. SHORT isolated liq math parity
    ms = sl_mod.compute_isolated_liq_metrics("SHORT", 50000, 51000, 10.0)
    assert ms["est_liq_price"] == pytest.approx(50000 * (1 + 0.1 - 0.005), rel=1e-6)
    assert ms["liq_status"] == "OK"

    # 4. LIQ_BEFORE_SL hard block (direct + HTTP 400)
    with pytest.raises(ValueError, match="LIQ_BEFORE_SL"):
        track_paper_signal({"symbol": "BTCUSDT", "direction": "LONG", "entry": 50000, "sl": 46000, "tp1": 58000, "leverage": 20})

    client = TestClient(app)
    r_liq = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG",
        "entry": 50000, "sl": 46000, "tp1": 58000, "leverage": 20, "margin_mode": "ISOLATED",
    })
    assert r_liq.status_code == 400
    assert "LIQ_BEFORE_SL" in r_liq.json()["detail"]

    # 5. Non-CRYPTO leverage > 1 rejected with HTTP 400
    r_non = client.post("/api/paper-alerts/track", json={
        "symbol": "RELIANCE", "market": "ORDERBLOCK", "direction": "LONG",
        "entry": 2500, "sl": 2450, "tp1": 2600, "leverage": 5,
    })
    assert r_non.status_code == 400

    # 6. LIQUIDATED terminal resolution + single feedback log + stats/Net R inclusion
    logged = []

    class _FakeLogger:
        def log_closed_trade(self, **kwargs):
            logged.append(kwargs)
            return 902

    monkeypatch.setattr(fb_mod, "TradeOutcomeLogger", _FakeLogger)
    a_iso = track_paper_signal({
        "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG",
        "entry": 50000, "sl": 49000, "tp1": 52000, "tp2": 53000,
        "leverage": 10, "margin_mode": "ISOLATED", "trigger_immediately": True,
    })
    # Candle gaps through both SL (49000) and est_liq (45250) -> LIQ-first wins
    closed, evs = sl_mod.check_paper_alert(a_iso["id"], bar_override=(50100, 45000, 45100, 200))
    assert closed["status"] == "LIQUIDATED"
    assert closed["points_booked"] == pytest.approx(45250.0 - 50000.0, rel=1e-6)
    assert evs and evs[-1]["type"] == "LIQUIDATED"
    assert len(logged) == 1
    # Re-check finalized LIQUIDATED alert must NOT double-log
    sl_mod.check_paper_alert(a_iso["id"], bar_override=(50100, 44000, 44100, 200))
    assert len(logged) == 1

    st = client.get("/api/paper-alerts").json()["stats"]
    assert st["liquidated"] == 1
    assert st["closed_r_trades"] >= 1
    assert st["net_r_booked"] < 0


def test_fill_rr_gate_blocks_boundary_slippage_and_respects_rule_switch(monkeypatch):
    # Exact BTC boundary case from live DB alert 43c57c8247: nominal 1.50x drops to ~1.39x after simulated fill
    with pytest.raises(ValueError, match="FILL_RR_BELOW_MIN"):
        track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "15m",
            "entry": 49928.16,
            "sl": 49201.19,
            "tp1": 51018.62,
            "tp2": 51382.10,
        })

    # HTTP /api/paper-alerts/track returns 400 with FILL_RR_BELOW_MIN
    client = TestClient(app)
    r_bad = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 49928.16,
        "sl": 49201.19,
        "tp1": 51018.62,
        "tp2": 51382.10,
    })
    assert r_bad.status_code == 400
    assert "FILL_RR_BELOW_MIN" in r_bad.json()["detail"]

    # SHORT parity: nominal 1.50x drops below 1.50x after adverse SHORT fill slippage
    with pytest.raises(ValueError, match="FILL_RR_BELOW_MIN"):
        track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "SHORT",
            "timeframe": "1h",
            "entry": 50000.0,
            "sl": 50700.0,
            "tp1": 48950.0,
            "tp2": 48500.0,
        })

    # Valid buffer above 1.50x still tracks cleanly
    ok = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 50000.0,
        "sl": 49000.0,
        "tp1": 52000.0,
        "tp2": 53000.0,
    })
    assert ok["rr_at_fill"] >= 1.5

    # Explicitly disabling enforce_fill_rr_gate via rule switches preserves override contract
    monkeypatch.setattr(
        "agents.execution.dynamic_sl_tp.get_rule_switches",
        lambda overrides=None: {"enforce_fill_rr_gate": False, "cost_filter_enabled": False, "min_fill_rr": 1.5},
    )
    bypassed = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 49928.16,
        "sl": 49201.19,
        "tp1": 51018.62,
        "tp2": 51382.10,
    })
    assert bypassed["rr_at_fill"] < 1.5


def test_duplicate_open_alert_blocked_and_closed_allows_reentry():
    client = TestClient(app)
    first = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 48321.96,
        "sl": 47940.0,
        "tp1": 49000.0,
        "tp2": 49300.0,
        "trigger_immediately": True,
    })
    assert first["status"] == "ACTIVE"

    # Exact duplicate (double-click race) rejected with HTTP 400
    r_dup = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 48321.96,
        "sl": 47940.0,
        "tp1": 49000.0,
        "tp2": 49300.0,
    })
    assert r_dup.status_code == 400
    assert "DUPLICATE_OPEN_ALERT" in r_dup.json()["detail"]

    # Near-identical SL (~0.04% diff, exact production 47,919.96 vs 47,940.00 case) also blocked
    with pytest.raises(ValueError, match="DUPLICATE_OPEN_ALERT"):
        track_paper_signal({
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "15m",
            "entry": 48321.96,
            "sl": 47919.96,
            "tp1": 49100.0,
            "tp2": 49400.0,
        })

    # Distinct leverage (e.g. 5x ISO vs 1x Spot) remains allowed
    lev5 = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 48321.96,
        "sl": 47940.0,
        "tp1": 49000.0,
        "tp2": 49300.0,
        "leverage": 5,
    })
    assert lev5["leverage"] == 5.0

    # Once first 1x alert closes (SL_HIT), re-tracking the same setup is allowed
    from agents.execution import signal_lifecycle as sl_mod
    sl_mod.check_paper_alert(first["id"], bar_override=(48400.0, 47900.0, 47920.0, 250.0))
    reentered = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 48321.96,
        "sl": 47940.0,
        "tp1": 49000.0,
        "tp2": 49300.0,
    })
    assert reentered["id"] != first["id"]
    assert reentered["status"] == "PENDING"


def test_crypto_missed_bar_replay_catches_missed_fill_and_tp1(monkeypatch):
    """Replicates missed poll windows: PENDING -> ENTRY_TRIGGERED -> TP1_HIT with idempotent cursor."""
    from datetime import datetime, timezone
    from agents.execution import signal_lifecycle as sl_mod

    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 47760.30,
        "sl": 47398.79,
        "tp1": 48400.00,
        "tp2": 48650.00,
    })
    created_ms = int(datetime.fromisoformat(al["created_at"].replace("Z", "+00:00")).timestamp() * 1000)
    bar_prev_open = created_ms - 60_000  # opened before creation -> must be skipped
    b1_open = created_ms + 60_000
    b1_close = b1_open + 899_999
    b2_open = b1_close + 1
    b2_close = b2_open + 899_999
    bars = [
        {"open_ms": bar_prev_open, "close_ms": created_ms + 30_000, "high": 49000.0, "low": 47000.0, "close": 48000.0, "atr": 120.0},
        {"open_ms": b1_open, "close_ms": b1_close, "high": 48033.91, "low": 47676.34, "close": 48008.42, "atr": 120.0},
        {"open_ms": b2_open, "close_ms": b2_close, "high": 48420.00, "low": 48182.00, "close": 48405.00, "atr": 125.0},
    ]
    monkeypatch.setattr(sl_mod, "fetch_crypto_completed_bars_for_replay", lambda sym, tf, limit=100: bars)

    updated, evs = sl_mod.check_paper_alert(al["id"])
    assert updated["status"] == "TP1_HIT"
    assert updated["points_booked"] == pytest.approx(639.70, abs=0.01)
    assert updated["last_checked_bar_close_ms"] == b2_close
    assert [e["type"] for e in evs] == ["ENTRY_TRIGGERED", "TP1_HIT"]
    assert updated["breakeven_active"] is True

    # Re-running with the same completed bars must be strictly idempotent (0 new events)
    again, evs_again = sl_mod.check_paper_alert(al["id"])
    assert again["status"] == "TP1_HIT"
    assert evs_again == []


def test_crypto_missed_bar_replay_catches_missed_sl_and_stops(monkeypatch):
    """Missed SL_HIT must finalize immediately and never resurrect on a later bar reaching TP2."""
    from datetime import datetime, timezone
    from agents.execution import signal_lifecycle as sl_mod

    al = track_paper_signal({
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 48321.96,
        "sl": 47940.00,
        "tp1": 49050.00,
        "tp2": 49300.00,
    })
    created_ms = int(datetime.fromisoformat(al["created_at"].replace("Z", "+00:00")).timestamp() * 1000)
    b1_open = created_ms + 10_000
    b1_close = b1_open + 899_999
    b2_open = b1_close + 1
    b2_close = b2_open + 899_999
    b3_open = b2_close + 1
    b3_close = b3_open + 899_999
    bars = [
        {"open_ms": b1_open, "close_ms": b1_close, "high": 48388.09, "low": 48290.00, "close": 48336.99, "atr": 110.0},
        {"open_ms": b2_open, "close_ms": b2_close, "high": 48500.00, "low": 47871.18, "close": 47988.85, "atr": 140.0},
        {"open_ms": b3_open, "close_ms": b3_close, "high": 49500.00, "low": 48300.00, "close": 49400.00, "atr": 150.0},
    ]
    monkeypatch.setattr(sl_mod, "fetch_crypto_completed_bars_for_replay", lambda sym, tf, limit=100: bars)

    updated, evs = sl_mod.check_paper_alert(al["id"])
    assert updated["status"] == "SL_HIT"
    assert updated["points_booked"] == pytest.approx(-381.96, abs=0.01)
    assert updated["last_checked_bar_close_ms"] == b2_close  # halted at SL bar, did not touch b3
    assert [e["type"] for e in evs] == ["ENTRY_TRIGGERED", "SL_HIT"]


def test_crypto_missed_bar_replay_same_bar_sl_first_and_active_anchor(monkeypatch):
    """ACTIVE alert anchors replay at ENTRY_TRIGGERED timestamp and resolves same-bar TP+SL as SL_HIT."""
    from datetime import datetime
    from agents.execution import signal_lifecycle as sl_mod

    al = track_paper_signal({
        "symbol": "ETHUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "entry": 2000.0,
        "sl": 1950.0,
        "tp1": 2100.0,
        "tp2": 2150.0,
        "trigger_immediately": True,
    })
    trig_ms = int(datetime.fromisoformat(al["events"][-1]["timestamp"].replace("Z", "+00:00")).timestamp() * 1000)
    pre_bar = {"open_ms": trig_ms - 900_000, "close_ms": trig_ms - 1, "high": 2200.0, "low": 1900.0, "close": 2000.0, "atr": 20.0}
    both_bar = {"open_ms": trig_ms + 1_000, "close_ms": trig_ms + 900_000, "high": 2200.0, "low": 1940.0, "close": 2180.0, "atr": 25.0}
    monkeypatch.setattr(sl_mod, "fetch_crypto_completed_bars_for_replay", lambda sym, tf, limit=100: [pre_bar, both_bar])

    updated, evs = sl_mod.check_paper_alert(al["id"])
    assert updated["status"] == "SL_HIT"
    assert updated["points_booked"] == -50.0
    assert [e["type"] for e in evs] == ["SL_HIT"]


def test_fetch_crypto_completed_bars_for_replay_drops_forming_and_handles_failure(monkeypatch):
    import time
    from agents.execution import signal_lifecycle as sl_mod

    now_ms = int(time.time() * 1000)
    raw = [
        [now_ms - 3 * 900_000, "100", "105", "99", "103", "10", now_ms - 2 * 900_000 - 1],
        [now_ms - 2 * 900_000, "103", "108", "102", "107", "12", now_ms - 900_000 - 1],
        [now_ms - 900_000, "107", "110", "106", "109", "8", now_ms + 600_000],  # forming -> must drop
    ]
    monkeypatch.setattr("agents.data_ingestion.binance_http.fetch_binance_spot_json", lambda *a, **kw: raw)
    bars = sl_mod.fetch_crypto_completed_bars_for_replay("BTCUSDT", "15m", limit=5)
    assert len(bars) == 2
    assert bars[0]["close"] == 103.0
    assert bars[1]["close"] == 107.0
    assert bars[1]["atr"] > 0.0

    def _boom(*a, **kw):
        raise RuntimeError("geo block")

    monkeypatch.setattr("agents.data_ingestion.binance_http.fetch_binance_spot_json", _boom)
    assert sl_mod.fetch_crypto_completed_bars_for_replay("BTCUSDT", "15m", limit=5) == []


def test_net_after_cost_r_accounting_and_legacy_market_default():
    """Verify additive Net-after-cost R math, legacy MARKET_DEFAULT fallback, and ORDERBLOCK->NSE_EQUITY bps."""
    from agents.execution import signal_lifecycle as sl_mod

    # Inject legacy alerts matching screenshot math (cost_be_offset missing/0) + 1 ORDERBLOCK alert
    sl_mod._save_alerts([
        {
            "id": "leg_tp2", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
            "entry": 49250.85, "original_sl": 49169.02, "current_sl": 49169.02, "tp1": 49468.00, "tp2": 49576.58,
            "status": "TP2_HIT", "points_booked": 325.73, "cost_be_offset": 0.0, "strategy_variant": "MANUAL",
        },
        {
            "id": "leg_sl", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "15m",
            "entry": 49928.16, "original_sl": 49201.19, "current_sl": 49201.19, "tp1": 51018.62, "tp2": 51382.10,
            "status": "SL_HIT", "points_booked": -726.97, "cost_be_offset": 0.0, "strategy_variant": "MANUAL",
        },
        {
            "id": "ob_rec", "symbol": "RELIANCE", "market": "ORDERBLOCK", "direction": "LONG", "timeframe": "1h",
            "entry": 1000.0, "original_sl": 980.0, "current_sl": 980.0, "tp1": 1030.0, "tp2": 1050.0,
            "status": "PENDING", "points_booked": None, "cost_be_offset": 0.0, "strategy_variant": "OB",
        },
        {
            "id": "rec_off", "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "SHORT", "timeframe": "1h",
            "entry": 2000.0, "original_sl": 2050.0, "current_sl": 2050.0, "tp1": 1925.0, "tp2": 1900.0,
            "status": "PENDING", "points_booked": None, "cost_be_offset": 5.0, "strategy_variant": "MANUAL",
        },
    ])
    res = sl_mod.list_paper_alerts(limit=10)
    by_id = {a["id"]: a for a in res["alerts"]}

    # Backward compatibility: net_r_booked stays gross (+2.98R)
    st = res["stats"]
    assert st["net_r_booked"] == 2.98
    assert st["gross_r_booked"] == 2.98
    # Crypto default RT = 20 bps -> TP2 cost_r = (49250.85*0.002)/81.83 = 1.204R -> net = +2.78R
    assert by_id["leg_tp2"]["gross_r"] == 3.98
    assert by_id["leg_tp2"]["cost_r"] == pytest.approx(1.204, abs=0.005)
    assert by_id["leg_tp2"]["net_r_after_cost"] == pytest.approx(2.78, abs=0.01)
    assert by_id["leg_tp2"]["cost_source"] == "MARKET_DEFAULT"
    assert by_id["leg_tp2"]["cost_bps_used"] == 20.0
    assert by_id["leg_tp2"]["high_cost_flag"] is True
    # SL cost_r = (49928.16*0.002)/726.97 = 0.137R -> net = -1.14R
    assert by_id["leg_sl"]["gross_r"] == -1.0
    assert by_id["leg_sl"]["cost_r"] == pytest.approx(0.137, abs=0.005)
    assert by_id["leg_sl"]["net_r_after_cost"] == pytest.approx(-1.14, abs=0.01)
    assert by_id["leg_sl"]["high_cost_flag"] is False
    # Combined stats
    assert st["total_cost_r"] == pytest.approx(1.34, abs=0.01)
    assert st["net_r_after_cost_booked"] == pytest.approx(1.64, abs=0.01)
    assert st["high_cost_trades"] == 1
    assert st["cost_model_source"] == "MARKET_DEFAULT"
    # ORDERBLOCK maps to NSE_EQUITY (39 bps), NOT CRYPTO (20 bps): (1000*0.0039)/20 = 0.195R
    assert by_id["ob_rec"]["cost_bps_used"] == 39.0
    assert by_id["ob_rec"]["cost_r"] == pytest.approx(0.195, abs=0.002)
    # Recorded cost_be_offset overrides profile default: 5 / 50 = 0.10R
    assert by_id["rec_off"]["cost_source"] == "RECORDED_OFFSET"
    assert by_id["rec_off"]["cost_r"] == pytest.approx(0.1, abs=0.001)


def test_cost_be_offset_zero_never_bypasses_default_and_preview_cost_api():
    """Explicit 0 or omitted cost_be_offset must auto-fill MARKET_PROFILES default (20 bps Crypto)."""
    from agents.execution import signal_lifecycle as sl_mod

    client = TestClient(app)
    r_track = client.post("/api/paper-alerts/track", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 50000.0,
        "sl": 49500.0,  # 1.0% SL -> fee 20bps=0.20R, full 34bps=0.34R
        "tp1": 51000.0,
        "tp2": 51500.0,
        "cost_be_offset": 0.0,
    })
    assert r_track.status_code == 200
    body = r_track.json()
    al = body["alert"]
    assert al["cost_be_offset"] == pytest.approx(100.0, abs=0.01)  # 50000 * 0.0020
    assert al["cost_be_source"] == "MARKET_DEFAULT"
    assert body["cost_assessment"]["full_cost_bps_rt"] == pytest.approx(34.0, abs=0.1)
    assert body["cost_assessment"]["fee_bps_rt"] == pytest.approx(20.0, abs=0.1)
    assert body["cost_assessment"]["spread_bps_rt"] == pytest.approx(4.0, abs=0.1)
    assert body["cost_assessment"]["slippage_bps_rt"] == pytest.approx(10.0, abs=0.1)
    assert body["cost_assessment"]["full_cost_r"] == pytest.approx(0.34, abs=0.01)
    assert body["cost_assessment"]["cost_status"] == "HIGH_COST"
    assert any("COST_R_EXCEEDS_MAX" in w for w in body["warnings"])

    # Read-only preview-cost matches track cost_assessment exactly and leaves DB empty
    r_prev = client.post("/api/paper-alerts/preview-cost", json={
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "SHORT",
        "timeframe": "1h",
        "entry": 50000.0,
        "sl": 51000.0,  # 2.0% SL -> full 34bps = 0.17R (<= 0.20R)
        "tp1": 47000.0,  # 3.0R gross
    })
    assert r_prev.status_code == 200
    ca = r_prev.json()["cost_assessment"]
    assert ca["cost_status"] == "OK"
    assert ca["full_cost_r"] == pytest.approx(0.17, abs=0.01)
    assert ca["expected_net_rr"] > 1.5
    assert "no-store" in r_prev.headers.get("cache-control", "").lower()

    # Configurable strict cost gate rejects tight-SL trade with explicit non-silent reason
    r_blk = client.post("/api/paper-alerts/track", json={
        "symbol": "ETHUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 2000.0,
        "sl": 1988.0,  # 0.6% SL -> high cost
        "tp1": 2024.0,
        "enforce_cost_gate": True,
    })
    assert r_blk.status_code == 400
    assert "COST_R_EXCEEDS_MAX" in r_blk.json()["detail"]


def test_partial_tp1_vs_zero_runner_realized_pnl_and_subcent_trailing():
    from agents.execution import signal_lifecycle as sl_mod

    # 1. 0% runner TP1_HIT must NOT inflate realized net_points_booked
    a_zero = track_paper_signal({
        "symbol": "BTCUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0,
        "scaled_out_pct": 0, "trigger_immediately": True,
    })
    a_zero, _ = evaluate_alert_candle(a_zero, high=52100.0, low=50100.0, close=52000.0)
    assert a_zero["status"] == "TP1_HIT"
    assert a_zero["unrealized_tp1_pts"] == 2000.0
    sl_mod._save_alerts([a_zero])
    res0 = sl_mod.list_paper_alerts(limit=10)
    assert res0["alerts"][0]["realized_pts_booked"] == 0.0
    assert res0["stats"]["net_points_booked"] == 0.0

    # 2. 50% scale-out TP1_HIT books 50% immediately and blends on BE_TRAIL_EXIT
    a_half = track_paper_signal({
        "symbol": "ETHUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 2000.0, "sl": 1960.0, "tp1": 2080.0, "tp2": 2160.0,
        "scaled_out_pct": 50, "trigger_immediately": True,
    })
    a_half, _ = evaluate_alert_candle(a_half, high=2090.0, low=2005.0, close=2085.0)
    assert a_half["status"] == "TP1_HIT"
    assert a_half["remaining_pct"] == 50
    assert a_half["points_booked"] == pytest.approx(40.0, abs=0.01)  # 50% of +80
    sl_mod._save_alerts([a_half])
    assert sl_mod.list_paper_alerts(limit=10)["stats"]["net_points_booked"] == pytest.approx(40.0, abs=0.01)
    # Runner hits fee-adjusted BE (2000 + 4 = 2004) -> blended = 0.5*80 + 0.5*4 = +42.0
    a_half, _ = evaluate_alert_candle(a_half, high=2050.0, low=2000.0, close=2010.0)
    assert a_half["status"] == "BE_TRAIL_EXIT"
    assert a_half["remaining_pct"] == 0
    assert a_half["points_booked"] == pytest.approx(42.0, abs=0.01)

    # 3. Sub-cent meme coin trailing SL keeps 8-decimal precision (never rounded to 6dp)
    a_meme = track_paper_signal({
        "symbol": "PEPEUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 0.00001200, "sl": 0.00001100, "tp1": 0.00001400, "tp2": 0.00001600,
        "atr": 0.00000030, "trigger_immediately": True,
    })
    a_meme, _ = evaluate_alert_candle(a_meme, high=0.00001450, low=0.00001210, close=0.00001420)
    assert a_meme["status"] == "TP1_HIT"
    a_meme, _ = evaluate_alert_candle(a_meme, high=0.00001500, low=0.00001380, close=0.00001490, atr=0.00000030)
    assert a_meme["current_sl"] > 0.00001200
    assert a_meme["current_sl"] != round(a_meme["current_sl"], 6)


def test_analytics_gross_vs_net_wr_pf_edges_drawdown_streaks_and_cross_tf():
    from decimal import Decimal
    from agents.execution import signal_lifecycle as sl_mod

    # Mirror the exact 5-trade live scenario: +0.80R, +1.40R, +0.20R (BE net-loss!), -1.0R, -1.0R
    sl_mod._save_alerts([
        {
            "id": "t1", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "15m",
            "entry": 48321.96, "original_sl": 47940.0, "current_sl": 47940.0, "tp1": 48894.9, "tp2": 49085.88,
            "status": "SL_HIT", "points_booked": -381.96, "cost_be_offset": 0.0, "strategy_variant": "MANUAL",
            "events": [{"type": "SL_HIT", "price": 47940.0, "timestamp": "2026-12-28T07:12:44Z", "message": "sl"}],
        },
        {
            "id": "t2", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "15m",
            "entry": 48321.96, "original_sl": 47940.0, "current_sl": 48399.93, "tp1": 48894.9, "tp2": 49085.88,
            "status": "BE_TRAIL_EXIT", "points_booked": 77.97, "cost_be_offset": 0.0, "strategy_variant": "MANUAL",
            "events": [
                {"type": "TP1_HIT", "price": 48321.96, "timestamp": "2026-12-28T13:37:57Z", "message": "tp1"},
                {"type": "SL_TRAILED", "price": 48399.93, "timestamp": "2026-12-28T13:53:06Z", "message": "tr"},
                {"type": "BE_TRAIL_EXIT", "price": 48399.93, "timestamp": "2026-12-28T14:21:34Z", "message": "be"},
            ],
        },
        {
            "id": "t3", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
            "entry": 48321.96, "original_sl": 47919.96, "current_sl": 48645.07, "tp1": 48965.15, "tp2": 49326.95,
            "status": "BE_TRAIL_EXIT", "points_booked": 323.11, "cost_be_offset": 0.0, "strategy_variant": "MANUAL",
            "events": [{"type": "BE_TRAIL_EXIT", "price": 48645.07, "timestamp": "2026-12-29T07:59:59Z", "message": "be"}],
        },
        {
            "id": "t4", "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "SHORT", "timeframe": "4h",
            "entry": 2000.0, "original_sl": 2050.0, "current_sl": 2050.0, "tp1": 1900.0, "tp2": 1850.0,
            "status": "SL_HIT", "points_booked": -50.0, "cost_be_offset": 4.0, "strategy_variant": "NO_CHOPPY_TL",
            "events": [{"type": "SL_HIT", "price": 2050.0, "timestamp": "2026-12-29T09:00:00Z", "message": "sl"}],
        },
    ])
    res = sl_mod.list_paper_alerts(limit=10)
    st = res["stats"]
    assert st["sample_tier"] == "INSUFFICIENT_SAMPLE"
    assert st["sample_ok"] is False
    assert st["gross_win_rate_pct"] == 50.0  # t2 + t3 gross positive
    assert st["net_win_rate_pct"] == 25.0    # only t3 net positive (t2 is -0.05R net!)
    assert st["be_wins_gross"] == 2
    assert st["be_losses_net"] == 1
    assert st["max_drawdown_r_net"] > st["max_drawdown_r_gross"]
    assert st["max_consecutive_net_losses"] >= 2
    assert set(st["by_symbol"].keys()) == {"BTCUSDT", "ETHUSDT"}
    assert set(st["by_timeframe"].keys()) == {"15m", "1h", "4h"}
    assert "MANUAL" not in st["by_strategy"]
    assert set(st["by_strategy"].keys()) == {"NO_CHOPPY_TL"}
    assert st["manual_stats"]["trades"] == 3
    t2_row = next(a for a in res["alerts"] if a["id"] == "t2")
    assert len(t2_row["be_history"]) == 1
    assert len(t2_row["trail_history"]) == 1
    assert t2_row["exit_reason"] == "BE_TRAIL_EXIT"
    assert t2_row["exit_price"] == 48399.93

    # PF edge cases: zero-loss -> None; zero-win -> 0.0
    assert sl_mod._safe_pf(Decimal("3"), Decimal("0")) is None
    assert sl_mod._safe_pf(Decimal("0"), Decimal("2")) == 0.0

    # Cross-TF duplicate emits explicit warning without crashing
    a1 = track_paper_signal({"symbol": "SOLUSDT", "direction": "LONG", "timeframe": "15m", "entry": 100.0, "sl": 98.0, "tp1": 104.0})
    a2 = track_paper_signal({"symbol": "SOLUSDT", "direction": "LONG", "timeframe": "1h", "entry": 100.0, "sl": 98.0, "tp1": 104.0})
    assert a1["id"] != a2["id"]
    assert "CROSS_TF_DUPLICATE_WARN" in (a2.get("cross_tf_duplicate_warning") or "")


def test_persistence_restart_recovery_and_duplicate_event_guard(monkeypatch):
    import json
    from agents.execution import signal_lifecycle as sl_mod

    db_blob = {}
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda k: json.loads(db_blob[k]) if k in db_blob else None)
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda k, v: db_blob.__setitem__(k, json.dumps(v)))

    al = track_paper_signal({
        "symbol": "BTCUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0,
        "scaled_out_pct": 50,
    })
    # Same-bar entry + SL collision sets entry_bar_same_bar_exit and stays SL-first
    upd, evs1 = sl_mod.check_paper_alert(al["id"], bar_override=(52500.0, 48900.0, 51000.0, 200.0))
    assert upd["status"] == "SL_HIT"
    assert upd["entry_bar_same_bar_exit"] is True
    assert [e["type"] for e in evs1] == ["ENTRY_TRIGGERED", "SL_HIT"]

    # Re-evaluating identical event timestamp is strictly idempotent
    upd2, evs2 = evaluate_alert_candle(dict(upd, events=list(upd["events"])), high=52500.0, low=48900.0, close=51000.0, ts_iso=evs1[-1]["timestamp"])
    assert evs2 == []
    assert len(upd2["events"]) == len(upd["events"])

    # Simulate process restart: wipe in-memory cache and reload from JSON-serialized runtime_state
    sl_mod.reset_lifecycle_memory()
    reloaded = sl_mod.list_paper_alerts(limit=10)
    assert reloaded["total"] == 1
    assert reloaded["alerts"][0]["id"] == al["id"]
    assert reloaded["alerts"][0]["status"] == "SL_HIT"
    assert reloaded["alerts"][0]["exit_reason"] == "SL_HIT"
    assert reloaded["alerts"][0]["exit_price"] == 49000.0
    assert reloaded["stats"]["sl_hit"] == 1
    assert reloaded["stats"]["net_r_booked"] == -1.0


def test_task2_crypto_1m_replay_open_gap_fill_and_tf_selection(monkeypatch):
    """Crypto replay must use 1m bars, carry `open` for gap fills, preserve setup ATR, and pick 5m/alert_tf on long gaps."""
    from datetime import datetime, timedelta, timezone
    from agents.execution import signal_lifecycle as sl_mod
    import agents.data_ingestion.binance_http as bn_http

    now_dt = datetime.now(timezone.utc)
    now_ms = int(now_dt.timestamp() * 1000)
    calls = []

    def _fake_binance(path, **kwargs):
        calls.append(path)
        t_start = now_ms - 10 * 60_000
        return [
            # Bar 0: normal bar
            [t_start, "50000", "50200", "49900", "50100", "10", t_start + 59_999],
            # Bar 1: gap-down open 48500 (below SL 49000!) AND high 50000 — must fill at 48500 [gap], not 49000!
            [t_start + 60_000, "48500", "50000", "48400", "48600", "12", t_start + 119_999],
            # Forming bar (must be ignored)
            [now_ms, "48600", "49000", "48500", "48700", "5", now_ms + 59_999],
        ]

    monkeypatch.setattr(bn_http, "fetch_binance_spot_json", _fake_binance)

    # 1. Direct fetcher includes `open` and drops forming bar
    bars, tf_used, truncated = sl_mod.fetch_crypto_replay_bars_since(
        "BTCUSDT", start_ms=now_ms - 10 * 60_000, alert_timeframe="1h"
    )
    assert tf_used == "1m"
    assert truncated is False
    assert "interval=1m" in calls[0]
    assert len(bars) == 2
    assert bars[1]["open"] == 48500.0

    # 2. Long gap selection: ALWAYS 1m regardless of gap length (5d, 15d, 60d — zero 5m/4h fallback!)
    calls.clear()
    _, tf_5d, _ = sl_mod.fetch_crypto_replay_bars_since("BTCUSDT", start_ms=now_ms - 5 * 86_400_000, alert_timeframe="4h")
    assert tf_5d == "1m"
    assert "interval=1m" in calls[-1]
    _, tf_15d, _ = sl_mod.fetch_crypto_replay_bars_since("BTCUSDT", start_ms=now_ms - 15 * 86_400_000, alert_timeframe="4h")
    assert tf_15d == "1m"
    assert "interval=1m" in calls[-1]

    # 3. End-to-end check_paper_alert consumes 1m bars with `open` -> fills SL at 48500 [gap] (-1500 pts = -1.5R)
    monkeypatch.setattr(bn_http, "fetch_binance_spot_json", _fake_binance)
    al = track_paper_signal({
        "symbol": "BTCUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0,
        "atr": 500.0, "trigger_immediately": True,
    })
    # Backdate ENTRY_TRIGGERED & created_at to 12m ago so both 1m bars are eligible
    anchor = (now_dt - timedelta(minutes=12)).isoformat()
    with sl_mod._LOCK:
        rows = sl_mod._load_alerts()
        for r in rows:
            if r["id"] == al["id"]:
                r["created_at"] = anchor
                for ev in r["events"]:
                    if ev["type"] == "ENTRY_TRIGGERED":
                        ev["timestamp"] = anchor
        sl_mod._save_alerts(rows)

    upd, evs = sl_mod.check_paper_alert(al["id"])
    assert upd["status"] == "SL_HIT"
    assert upd["replay_mode"] == "BINANCE_1M_REPLAY_V3"
    assert upd["replay_tf_used"] == "1m"
    assert upd["points_booked"] == -1500.0
    assert evs[-1]["price"] == 48500.0
    assert "[gap]" in evs[-1]["message"]
    assert upd["atr"] == 500.0  # setup-TF ATR preserved


def test_task2_bar_override_5_tuple_gap_fill():
    from agents.execution import signal_lifecycle as sl_mod

    al = track_paper_signal({
        "symbol": "ETHUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 2000.0, "sl": 1950.0, "tp1": 2100.0, "tp2": 2200.0,
        "trigger_immediately": True,
    })
    upd, evs = sl_mod.check_paper_alert(al["id"], bar_override=(1960.0, 1900.0, 1930.0, 10.0, 1920.0))
    assert upd["status"] == "SL_HIT"
    assert upd["points_booked"] == -80.0
    assert evs[-1]["price"] == 1920.0
    assert "[gap]" in evs[-1]["message"]


def test_task2_crypto_1m_replay_sl_first_and_preserves_setup_atr_on_tp1_trail():
    """Verify SL-first ordering on 1m collision and that 1m ATR does not over-tighten a 1h trail."""
    from datetime import datetime, timedelta, timezone
    from agents.execution import signal_lifecycle as sl_mod

    now_dt = datetime.now(timezone.utc)
    t0 = int((now_dt - timedelta(minutes=5)).timestamp() * 1000)

    al = track_paper_signal({
        "symbol": "SOLUSDT", "direction": "LONG", "timeframe": "1h",
        "entry": 100.0, "sl": 95.0, "tp1": 110.0, "tp2": 125.0,
        "atr": 10.0, "sl_mode": "ATR", "scaled_out_pct": 50,
        "trigger_immediately": True,
    })
    anchor = (now_dt - timedelta(minutes=10)).isoformat()
    with sl_mod._LOCK:
        rows = sl_mod._load_alerts()
        for r in rows:
            if r["id"] == al["id"]:
                r["created_at"] = anchor
                for ev in r["events"]:
                    if ev["type"] == "ENTRY_TRIGGERED":
                        ev["timestamp"] = anchor
        sl_mod._save_alerts(rows)

    # Bar 1 hits TP1 (110), Bar 2 carries tiny 1m ATR=0.2 (must NOT raise SL to ~110.6; 1h ATR=10 -> 2*10=20 below 111 is below BE!)
    bars = [
        {"open_ms": t0, "close_ms": t0 + 59_999, "open": 102.0, "high": 111.0, "low": 101.0, "close": 110.5, "atr": 0.2, "timeframe": "1m"},
        {"open_ms": t0 + 60_000, "close_ms": t0 + 119_999, "open": 110.5, "high": 111.0, "low": 110.0, "close": 110.6, "atr": 0.2, "timeframe": "1m"},
    ]
    upd, _ = sl_mod.check_paper_alert(al["id"], bars_override=bars)
    assert upd["status"] == "TP1_HIT"
    assert upd["replay_tf_used"] == "1m"
    # SL sits near fee-adjusted BE (~100.x), NOT tightened to ~110.6 by tiny 1m ATR!
    assert upd["current_sl"] < 102.0
