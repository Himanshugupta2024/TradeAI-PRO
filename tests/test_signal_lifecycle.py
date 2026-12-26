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
    assert al["current_sl"] == 47276.0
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
    assert al["current_sl"] == 2000.0

    # Retrace back to entry closes at breakeven
    al, _ = evaluate_alert_candle(al, high=2005, low=1930, close=1990)
    assert al["status"] == "BE_TRAIL_EXIT"
    assert al["points_booked"] == 0.0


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
