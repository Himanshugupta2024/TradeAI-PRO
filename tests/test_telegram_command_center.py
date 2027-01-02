"""Comprehensive tests for TradeAI PRO Telegram Trading & System Command Center."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from agents.notifications import config as tg_cfg
from agents.notifications import monitors as tg_mon
from agents.notifications import notifier as tg_not
from agents.notifications import reports as tg_rep
from agents.notifications import telegram_commands as tg_cmd
from agents.notifications.classifier import classify_telegram_failure
from config import settings
from db.connection import SessionLocal, init_db
from db.models import AlertIncidentState, NotificationOutbox
from server import app


@pytest.fixture(autouse=True)
def _clean_tg_tables(monkeypatch):
    init_db()
    with SessionLocal() as db:
        db.query(NotificationOutbox).delete()
        db.query(AlertIncidentState).delete()
        db.commit()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_BOT_TOKEN_FOR_UNIT_TESTS")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "10001")
    monkeypatch.delenv("TELEGRAM_TRADING_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_SYSTEM_CHAT_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "true")
    monkeypatch.setattr(tg_cfg, "_load_runtime_raw", lambda: {})
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    yield
    with SessionLocal() as db:
        db.query(NotificationOutbox).delete()
        db.query(AlertIncidentState).delete()
        db.commit()


def _mock_post(status_code: int = 200, payload: dict | None = None):
    calls = []

    def _post(url, **kwargs):
        calls.append((url, kwargs))
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = payload if payload is not None else {"ok": status_code == 200, "result": {"message_id": 777}}
        return resp

    return calls, _post


def test_long_event_keys_and_event_id_idempotency(monkeypatch):
    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)

    long_dedup = "SR_CRYPTO_BTCUSDT_LONG_4H_87250_VERY_LONG_FINGERPRINT_KEY_EXCEEDING_TEN_CHARS"
    ev_id = tg_not.compute_event_id(("SR", "BTCUSDT", "LONG", "4H", "87250", "2026-12-31T10:00"))
    r1 = tg_not.enqueue_notification(
        category="APPROVED_SETUP",
        event_id=ev_id,
        dedup_key=long_dedup,
        symbol="BTCUSDT",
        body_html="<b>BTCUSDT</b>",
        dispatch_now=True,
    )
    assert r1["sent"] is True
    assert len(calls) == 1

    # Duplicate event_id suppressed at DB layer without sending twice
    r2 = tg_not.enqueue_notification(
        category="APPROVED_SETUP",
        event_id=ev_id,
        dedup_key=long_dedup,
        symbol="BTCUSDT",
        body_html="<b>BTCUSDT</b>",
        dispatch_now=True,
    )
    assert r2["sent"] is False
    assert r2["status"] == "SUPPRESSED_DEDUP"
    assert len(calls) == 1


def test_distinct_lifecycle_events_all_deliver_while_repeat_tp1_blocked(monkeypatch):
    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)

    for ev in ("ENTRY_TRIGGERED", "TP1_HIT", "TP2_HIT", "SL_HIT"):
        res = tg_not.enqueue_notification(
            category=ev,
            event_id=tg_not.compute_event_id(("LC", "trade_abc", ev)),
            dedup_key=f"LC_trade_abc_{ev}",
            symbol="ETHUSDT",
            trade_id="trade_abc",
            body_html=f"<b>{ev}</b>",
            dispatch_now=True,
        )
        assert res["sent"] is True
    assert len(calls) == 4

    # Repeat TP1_HIT is blocked
    dup = tg_not.enqueue_notification(
        category="TP1_HIT",
        event_id=tg_not.compute_event_id(("LC", "trade_abc", "TP1_HIT")),
        dedup_key="LC_trade_abc_TP1_HIT",
        symbol="ETHUSDT",
        trade_id="trade_abc",
        body_html="<b>TP1_HIT</b>",
        dispatch_now=True,
    )
    assert dup["status"] == "SUPPRESSED_DEDUP"
    assert len(calls) == 4


def test_error_classification_retry_429_502_and_permanent_403(monkeypatch):
    c429 = classify_telegram_failure(status_code=429, response_json={"parameters": {"retry_after": 12}}, attempt=1)
    assert c429.error_class == "RATE_LIMIT" and c429.retryable is True and c429.delay_seconds == 12

    c502 = classify_telegram_failure(status_code=502, attempt=2)
    assert c502.error_class == "TRANSIENT" and c502.retryable is True and c502.delay_seconds == 60

    c403 = classify_telegram_failure(status_code=403, response_json={"description": "bot was blocked"}, attempt=1)
    assert c403.error_class == "PERMANENT" and c403.retryable is False

    # 429 schedules RETRY_WAIT honoring retry_after
    now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    _, fn_429 = _mock_post(429, {"ok": False, "parameters": {"retry_after": 15}, "description": "Too Many Requests"})
    monkeypatch.setattr(requests, "post", fn_429)
    r_429 = tg_not.enqueue_notification(category="SL_HIT", event_id="ev_429", body_html="SL", now_utc=now)
    assert r_429["status"] == "RETRY_WAIT"
    assert r_429["error_class"] == "RATE_LIMIT"
    with SessionLocal() as db:
        row = db.query(NotificationOutbox).filter(NotificationOutbox.event_id == "ev_429").first()
        nr = row.next_retry_at_utc.replace(tzinfo=timezone.utc) if row.next_retry_at_utc.tzinfo is None else row.next_retry_at_utc
        assert nr >= now + timedelta(seconds=15)

    # 403 goes straight to FAILED_PERMANENT
    _, fn_403 = _mock_post(403, {"ok": False, "description": "Forbidden"})
    monkeypatch.setattr(requests, "post", fn_403)
    r_403 = tg_not.enqueue_notification(category="SL_HIT", event_id="ev_403", body_html="SL", now_utc=now)
    assert r_403["status"] == "FAILED_PERMANENT"
    assert r_403["error_class"] == "PERMANENT"


def test_priority_drain_order_critical_to_low(monkeypatch):
    seen_texts = []

    def _post(url, **kwargs):
        seen_texts.append(kwargs["json"]["text"])
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True, "result": {"message_id": len(seen_texts)}}
        return resp

    monkeypatch.setattr(requests, "post", _post)
    monkeypatch.setattr(tg_cfg, "_load_runtime_raw", lambda: {"categories": {"WHALE_SPIKE": {"enabled": True}}})
    now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    for cat, txt in (("WHALE_SPIKE", "LOW"), ("APPROVED_SETUP", "MED"), ("TP1_HIT", "HIGH"), ("SL_HIT", "CRIT")):
        tg_not.enqueue_notification(category=cat, event_id=f"ev_pri_{txt}", body_html=txt, dispatch_now=False, now_utc=now)

    res = tg_not.dispatch_due_outbox(limit=10, now_utc=now, pace_ms=0)
    assert res["sent"] == 4
    assert seen_texts == ["CRIT", "HIGH", "MED", "LOW"]


def test_dual_chat_routing_and_no_system_leak_to_trading_chat(monkeypatch):
    sent_chats = []

    def _post(url, **kwargs):
        sent_chats.append(str(kwargs["json"]["chat_id"]))
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        return resp

    monkeypatch.setattr(requests, "post", _post)
    # Without TELEGRAM_SYSTEM_CHAT_ID, system alerts stay strictly on-demand (never pollute Trading chat 10001)
    r_sys = tg_not.enqueue_notification(category="DB_DOWN", event_id="ev_fb_sys", body_html="db down")
    assert r_sys["sent"] is False
    assert r_sys["status"] == "ON_DEMAND_ONLY"
    assert r_sys["reason"] == "system_alerts_on_demand_only"
    assert sent_chats == []

    # Separate Trading + System chats route cleanly
    monkeypatch.setenv("TELEGRAM_TRADING_CHAT_ID", "20001")
    monkeypatch.setenv("TELEGRAM_SYSTEM_CHAT_ID", "30001")
    tg_not.enqueue_notification(category="SL_HIT", event_id="ev_dual_tr", body_html="sl hit")
    tg_not.enqueue_notification(category="DB_DOWN", event_id="ev_dual_sy", body_html="db down")
    assert sent_chats == ["20001", "30001"]


def test_incident_dedup_and_single_recovery(monkeypatch):
    monkeypatch.setenv("TELEGRAM_SYSTEM_CHAT_ID", "30001")
    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)
    rows = [{"market": "COMMODITY", "provider": "YAHOO", "badge": "STALE", "delay_seconds": 3600}]
    for _ in range(5):
        tg_mon.check_feed_health_incidents(rows)
    assert len(calls) == 1  # 1 alert, 4 suppressed

    # Recovery emits 1 recovery alert and resolves incident
    tg_mon.check_feed_health_incidents([{"market": "COMMODITY", "provider": "YAHOO", "badge": "DELAYED", "delay_seconds": 120}])
    assert len(calls) == 2
    assert "RECOVERED" in calls[-1][1]["json"]["text"]
    with SessionLocal() as db:
        inc = db.query(AlertIncidentState).filter(AlertIncidentState.incident_key == "INC_FEED_COMMODITY").first()
        assert inc.state == "RESOLVED" and inc.suppressed_count == 4


def test_system_alerts_on_demand_and_offhours_heartbeat_threshold(monkeypatch):
    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)
    # Saturday 19:50 IST (off-hours / weekend — 60m crypto cadence)
    sat_now = datetime(2027, 1, 2, 14, 20, tzinfo=timezone.utc)
    hb_49m = (sat_now - timedelta(minutes=49)).isoformat()
    hb_90m = (sat_now - timedelta(minutes=90)).isoformat()

    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, *a, **kw: {"timestamp": hb_49m} if k == "autonomous_worker:latest_status" else None)
    r_49 = tg_mon.run_all_health_monitors(dispatch_now=True, now_utc=sat_now, feed_health_rows=[])
    assert r_49["heartbeat"]["sent"] is False
    assert r_49["heartbeat"]["reason"] == "not_open"
    assert len(calls) == 0

    # 90m stale records INC_DAEMON_HEARTBEAT in DB for /health & /status, with ZERO Telegram push
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, *a, **kw: {"timestamp": hb_90m} if k == "autonomous_worker:latest_status" else None)
    r_90 = tg_mon.run_all_health_monitors(dispatch_now=True, now_utc=sat_now, feed_health_rows=[])
    assert r_90["heartbeat"]["status"] == "ON_DEMAND_ONLY"
    assert len(calls) == 0

    health_txt = tg_cmd.handle_telegram_command("/health")
    assert "INC_DAEMON_HEARTBEAT" in health_txt
    assert "on-demand" in health_txt.lower()
    status_txt = tg_cmd.handle_telegram_command("/status")
    assert "Daemon heartbeat:" in status_txt


def test_readonly_commands_and_auth_and_mutating_rejection():
    assert "blocked" in tg_cmd.handle_telegram_command("/buy BTCUSDT").lower()
    assert "blocked" in tg_cmd.handle_telegram_command("/close 12").lower()
    assert "blocked" in tg_cmd.handle_telegram_command("/reset").lower()
    for cmd in ("/help", "/status", "/portfolio", "/risk", "/today"):
        out = tg_cmd.handle_telegram_command(cmd)
        assert isinstance(out, str) and len(out) > 10

    unauth = tg_cmd.process_telegram_update({"message": {"chat": {"id": 999999}, "text": "/status"}})
    assert unauth["handled"] is False and unauth["reason"] == "unauthorized_chat"


def test_authoritative_daily_summary_matches_ledger():
    trades = [
        {"id": 1, "symbol": "RELIANCE", "direction": "LONG", "status": "TARGET_HIT", "total_pnl": 1000.0, "estimated_costs": 50.0, "net_pnl": 950.0, "cost_profile": "NSE_INTRADAY", "exit_time": "2026-12-31T08:00:00+00:00", "signal_type": "SWING"},
        {"id": 2, "symbol": "TCS", "direction": "SHORT", "status": "SL_HIT", "total_pnl": -400.0, "estimated_costs": 40.0, "net_pnl": -440.0, "cost_profile": "NSE_INTRADAY", "exit_time": "2026-12-31T09:00:00+00:00", "signal_type": "SWING"},
    ]
    rep = tg_rep.build_period_summary(
        kind="DAILY",
        now_utc=datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc),  # 23:30 IST
        snapshot={"initial_capital": 100000.0, "closed_trades": trades, "capital_events": [], "open_positions": 1},
    )
    assert rep["performance"]["gross_pnl"] == 600.0
    assert rep["performance"]["total_costs"] == 90.0
    assert rep["performance"]["net_pnl"] == 510.0
    assert rep["equity"]["ledger_equity"] == 100510.0


def test_admin_telegram_api_auth_and_no_secret_leak(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "tg-admin-secret-999")
    monkeypatch.setenv("ADMIN_API_KEY", "tg-admin-secret-999")
    client = TestClient(app)

    for method, path, body in (
        ("GET", "/api/admin/telegram/overview", None),
        ("GET", "/api/admin/telegram/outbox", None),
        ("POST", "/api/admin/telegram/config", {"categories": {"WHALE_SPIKE": {"enabled": True}}}),
        ("POST", "/api/admin/telegram/outbox/1/retry", None),
        ("POST", "/api/admin/telegram/test", {"target": "TRADING"}),
    ):
        assert client.request(method, path, json=body).status_code == 401
        assert client.request(method, path, json=body, headers={"X-Admin-Key": "bad"}).status_code == 403

    r_ok = client.get("/api/admin/telegram/overview", headers={"X-Admin-Key": "tg-admin-secret-999"})
    assert r_ok.status_code == 200
    raw_txt = r_ok.text
    assert "TEST_BOT_TOKEN_FOR_UNIT_TESTS" not in raw_txt
    assert "10001" not in raw_txt

    # Reject attempting to write secret fields into DB config
    r_bad = client.post(
        "/api/admin/telegram/config",
        headers={"X-Admin-Key": "tg-admin-secret-999"},
        json={"telegram_bot_token": "leak"},
    )
    assert r_bad.status_code == 400
    assert "Secrets/chat IDs" in r_bad.json()["detail"]

    # Cron endpoint fail-closed without secret
    monkeypatch.setenv("CRON_SECRET", "cron-sec-abc")
    assert client.post("/api/cron/notifications-tick").status_code == 403
    assert client.post("/api/cron/notifications-tick", headers={"X-Cron-Secret": "cron-sec-abc"}).status_code == 200


def test_sl_trailed_sl_moved_be_and_be_exit_tp1_history_labels(monkeypatch):
    from agents.notifications import telegram_alerts as tg_alerts

    sent = []
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
    monkeypatch.setattr(tg_alerts, "_ENABLED", True)
    monkeypatch.setattr(tg_alerts, "_BOT_TOKEN", "123456:TEST_BOT_TOKEN")
    monkeypatch.setattr(tg_alerts, "_CHAT_ID", "10001")
    monkeypatch.setattr(tg_alerts, "_MEM_SENT_TS", {})
    monkeypatch.setattr(tg_alerts, "_already_sent", lambda sym, sig, within_minutes=60: (sym, sig) in sent)
    monkeypatch.setattr(
        tg_alerts,
        "send_paper_lifecycle_text",
        lambda sym, tag, msg, **kw: sent.append((sym, tag)) or {"sent": True, "reason": "sent"},
    )

    alert = {
        "id": "73b1e886d9",
        "symbol": "GOLD",
        "market": "COMMODITY",
        "direction": "SHORT",
        "timeframe": "1h",
        "status": "TP1_HIT",
        "entry": 3565.90,
        "original_sl": 3591.87,
        "current_sl": 3558.00,
        "tp1": 3521.75,
        "tp2": 3500.97,
        "rr_tp1": 1.7,
        "rr_tp2": 2.5,
        "breakeven_active": True,
        "events": [{"type": "TP1_HIT", "price": 3521.75}],
    }
    # Distinct trailed SL moves push separately; duplicate same price dedups
    assert tg_alerts.send_lifecycle_event_batch(alert, [{"type": "SL_TRAILED", "price": 3558.00}], attach_snapshot=False) == 1
    assert tg_alerts.send_lifecycle_event_batch(alert, [{"type": "SL_TRAILED", "price": 3558.00}], attach_snapshot=False) == 0
    assert tg_alerts.send_lifecycle_event_batch(alert, [{"type": "SL_TRAILED", "price": 3552.00}], attach_snapshot=False) == 1
    assert tg_alerts.send_lifecycle_event_batch(alert, [{"type": "SL_MOVED_BE", "price": 3560.00}], attach_snapshot=False) == 1
    assert tg_alerts.send_lifecycle_event_batch(alert, [{"type": "EXPIRED", "price": 3565.90}], attach_snapshot=False) == 1

    # BE_TRAIL_EXIT card must display TP1 HIT from event history + CLOSED marker
    closed_alert = {**alert, "status": "BE_TRAIL_EXIT", "current_sl": 3552.00, "points_booked": 13.90}
    card = tg_alerts.format_lifecycle_event_html(closed_alert, {"type": "BE_TRAIL_EXIT", "price": 3552.00})
    assert "HIT" in card and "3,521.75" in card
    assert "Rem 0% · CLOSED" in card

    sl_card = tg_alerts.format_lifecycle_event_html(alert, {"type": "SL_TRAILED", "price": 3552.00})
    assert "SL UPDATED (TRAILED)" in sl_card
    assert "SL updated → <code>3,552.00</code>" in sl_card


def test_b1_category_toggle_not_bypassed_by_lifecycle_text(monkeypatch):
    from agents.notifications import telegram_alerts as tg_alerts

    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)
    monkeypatch.setenv("TELEGRAM_USE_OUTBOX_IN_TESTS", "1")
    monkeypatch.setattr(
        tg_cfg,
        "_load_runtime_raw",
        lambda: {"categories": {"SL_TRAILED": {"enabled": False}}},
    )

    res = tg_alerts.send_paper_lifecycle_text(
        "BTCUSDT",
        "LC_abc123_SL_TRAILED_87100",
        "<b>SL updated</b>",
        parse_mode="HTML",
    )
    assert res["sent"] is False
    assert res["status"] == "DISABLED_CATEGORY"
    assert res["reason"] == "category_disabled"
    assert len(calls) == 0


def test_b2_b6_b7_photo_outbox_legacy_key_and_stable_event_id(monkeypatch):
    from agents.notifications import telegram_alerts as tg_alerts

    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)
    monkeypatch.setenv("TELEGRAM_USE_OUTBOX_IN_TESTS", "1")

    # B6: legacy signal key never exceeds PostgreSQL VARCHAR(10)
    assert len(tg_alerts._legacy_signal_key("BUY")) == 3
    long_tag = "LC_73b1e886d9_SL_TRAILED_3552"
    hashed_key = tg_alerts._legacy_signal_key(long_tag)
    assert len(hashed_key) == 10 and hashed_key.startswith("H_")

    # B2: photo delivery with attach_snapshot_meta routes via NotificationOutbox (zero PNG blobs in DB)
    alert = {"id": "snap99", "symbol": "GOLD", "market": "COMMODITY", "direction": "LONG", "entry": 3500.0}
    r1 = tg_alerts.send_paper_lifecycle_photo(
        "GOLD",
        "LC_snap99_TP1_HIT",
        b"",
        "<b>TP1 HIT</b>",
        attach_snapshot_meta={"alert": alert, "event_type": "TP1_HIT", "focus_price": 3550.0},
    )
    assert r1["sent"] is True
    assert r1["outbox_managed"] is True
    assert len(calls) == 1

    # B7: repeating stable LC_* tag deduplicates cleanly (no hour-bucket drift)
    r2 = tg_alerts.send_paper_lifecycle_text("GOLD", "LC_snap99_TP1_HIT", "<b>TP1 HIT</b>", parse_mode="HTML")
    assert r2["sent"] is False
    assert r2["status"] == "SUPPRESSED_DEDUP"
    assert len(calls) == 1


def test_b3_monitors_feed_health_and_cancelled_setup_invalidation(monkeypatch):
    from agents.execution import signal_lifecycle as sl_mod

    monkeypatch.setenv("TELEGRAM_SYSTEM_CHAT_ID", "30001")
    calls, fn = _mock_post(200)
    monkeypatch.setattr(requests, "post", fn)
    monkeypatch.setenv("TELEGRAM_USE_OUTBOX_IN_TESTS", "1")

    # run_all_health_monitors now executes feed_health check cleanly
    res = tg_mon.run_all_health_monitors(
        dispatch_now=True,
        feed_health_rows=[{"market": "FOREX", "provider": "YAHOO", "badge": "UNAVAILABLE", "delay_seconds": None}],
    )
    assert "feed_health" in res
    assert res["feed_health"]["opened"] == 1
    assert any("FOREX" in str(c[1].get("json", {}).get("text", "")) for c in calls)

    # CANCELLED pending setup triggers notify_setup_invalidated -> NotificationOutbox
    sl_mod.reset_lifecycle_memory()
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda *a, **kw: None)
    al = sl_mod.track_paper_signal({
        "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
        "entry": 3000.0, "sl": 2900.0, "tp1": 3200.0, "tp2": 3300.0,
    })
    updated, status = sl_mod.manual_close_paper_alert(al["id"], reason="USER_CANCEL")
    assert status == "OK" and updated["status"] == "CANCELLED"
    with SessionLocal() as db:
        inv = db.query(NotificationOutbox).filter(NotificationOutbox.category == "SETUP_INVALIDATED").first()
        assert inv is not None and inv.symbol == "ETHUSDT"


def test_b4_b5_cron_deadline_and_no_double_retry(monkeypatch):
    import time as _time

    now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    for i in range(6):
        tg_not.enqueue_notification(
            category="APPROVED_SETUP",
            event_id=f"ev_dl_{i}",
            body_html=f"msg {i}",
            dispatch_now=False,
            now_utc=now,
        )

    def _slow_post(url, **kwargs):
        _time.sleep(0.05)
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        return resp

    monkeypatch.setattr(requests, "post", _slow_post)
    stats = tg_not.dispatch_due_outbox(limit=6, now_utc=now, pace_ms=0, max_seconds=0.04)
    assert stats["attempted"] >= 1
    assert stats["deferred_deadline"] >= 1

    # B5: session_radar skips legacy enqueue_tg_retry when send_session_radar_batch is outbox_managed
    from agents.market_intelligence import session_radar as sr_mod

    enq_calls = []
    monkeypatch.setattr(sr_mod, "enqueue_tg_retry", lambda *a, **kw: enq_calls.append(a) or 1)
    monkeypatch.setattr(sr_mod, "drain_tg_retry_queue", lambda *a, **kw: {"attempted": 0, "sent": 0, "dropped": 0, "remaining": 0})
    monkeypatch.setattr(
        "agents.notifications.telegram_alerts.send_session_radar_batch",
        lambda *a, **kw: {"sent": 0, "skipped_dedup": 0, "errors": ["BTCUSDT: RETRY_WAIT"], "outbox_managed": True},
    )
    out = sr_mod.dispatch_session_radar_side_effects(
        {"top_setups": [{"symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "4h", "verdict": "APPROVED_PAPER", "freshness": "LIVE", "entry": 87000, "sl": 86000, "tp1": 89000}]},
        auto_track=False,
        send_telegram=True,
    )
    assert out["errors"] == ["BTCUSDT: RETRY_WAIT"]
    assert enq_calls == []


def test_chart_snapshot_out_of_window_anchor_exit_ts_and_delayed_replay_label():
    from agents.notifications import chart_snapshot as cs
    from agents.notifications import telegram_alerts as tg_alerts

    # Bars span 30 Dec 22:00 UTC -> 31 Dec 00:00 UTC
    t0 = int(datetime(2026, 12, 30, 22, 0, tzinfo=timezone.utc).timestamp() * 1000)
    bars = [
        {"t": t0 + i * 900_000, "o": 50000, "h": 50100, "l": 49900, "c": 50050}
        for i in range(10)
    ]
    stale_alert = {
        "id": "609d09239a",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "SHORT",
        "timeframe": "15m",
        "status": "SL_HIT",
        "entry": 47923.61,
        "original_sl": 48526.97,
        "current_sl": 48526.97,
        "tp1": 46928.33,
        "tp2": 46716.89,
        "created_at": "2026-12-30T04:00:00+00:00",
        "events": [{"type": "SL_HIT", "price": 48526.97, "timestamp": "2026-12-30T05:15:00+00:00"}],
    }
    ix, out_of_win = cs._resolve_entry_anchor(bars, stale_alert)
    assert ix == 0 and out_of_win is True

    exit_sec = cs._resolve_exit_ts_sec(stale_alert)
    expected_sec = datetime(2026, 12, 30, 5, 15, tzinfo=timezone.utc).timestamp()
    assert exit_sec == expected_sec
    assert cs._resolve_exit_ts_sec({**stale_alert, "status": "ACTIVE"}) is None

    # Render PNG successfully with out-of-window honest banner (no crash)
    png = cs.render_trade_snapshot_png(stale_alert, bars, event_type="SL_HIT", focus_price=48526.97)
    assert png.startswith(b"\x89PNG")

    # Delayed replay label appears when event is >2h old, omitted when fresh
    old_card = tg_alerts.format_lifecycle_event_html(stale_alert, stale_alert["events"][0])
    assert "(Delayed replay)" in old_card

    fresh_ts = datetime.now(timezone.utc).isoformat()
    fresh_card = tg_alerts.format_lifecycle_event_html(
        {**stale_alert, "events": [{"type": "SL_HIT", "price": 48526.97, "timestamp": fresh_ts}]},
        {"type": "SL_HIT", "price": 48526.97, "timestamp": fresh_ts},
    )
    assert "(Delayed replay)" not in fresh_card



