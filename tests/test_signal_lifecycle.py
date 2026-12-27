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
    reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", lambda k: None)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", lambda k, v: None)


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
        lambda overrides=None: {"enforce_fill_rr_gate": False, "min_fill_rr": 1.5},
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
