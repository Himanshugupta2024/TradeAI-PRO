"""Offline tests for Telegram lifecycle auto-push, whale/meme dedup, and 2-way commands/webhook."""
from __future__ import annotations

from fastapi.testclient import TestClient

from agents.execution import signal_lifecycle as sl_mod
from agents.notifications import telegram_alerts as tg
from agents.notifications import telegram_commands as tg_cmd
from api.app import create_app


def test_lifecycle_auto_push_sends_once_and_respects_opt_out(monkeypatch):
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(tg, "_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100123")
    monkeypatch.setattr(tg, "_ENABLED", True)
    tg._MEM_SENT_TS.clear()

    def _fake_send(sym, tag, msg):
        sent.append((sym, tag, msg))
        tg._log_sent(sym, tag, msg, True)
        return {"sent": True, "reason": "sent"}

    monkeypatch.setattr(tg, "send_paper_lifecycle_text", _fake_send)
    monkeypatch.setattr(tg, "_already_sent", lambda sym, sig, within_minutes: (sym.upper(), sig.upper()) in tg._MEM_SENT_TS)

    al = {"id": "a1", "symbol": "BTCUSDT", "direction": "LONG", "timeframe": "1h", "entry": 50000, "current_sl": 49000, "tp1": 52000, "tp2": 53000}
    evs = [
        {"type": "ENTRY_TRIGGERED", "message": "Filled @ 50000"},
        {"type": "TP1_HIT", "message": "TP1 hit"},
        {"type": "NOISE_IGNORED", "message": "Should skip"},
    ]
    assert tg.send_lifecycle_event_batch(al, evs) == 2
    assert [s[1] for s in sent] == ["LC_a1_ENTRY_TRIGGERED", "LC_a1_TP1_HIT"]
    # Dedup: calling again sends 0
    assert tg.send_lifecycle_event_batch(al, evs) == 0

    # Opt-out disables auto-push
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "false")
    assert tg.send_lifecycle_event_batch({"id": "a2", "symbol": "ETHUSDT"}, [{"type": "SL_HIT", "message": "sl"}]) == 0


def test_signal_lifecycle_check_triggers_telegram_hook(monkeypatch):
    sl_mod.reset_lifecycle_memory()
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda *a, **kw: None)
    captured: list[list[str]] = []
    monkeypatch.setattr(
        tg,
        "send_lifecycle_event_batch",
        lambda alert, evs: captured.append([e["type"] for e in evs]) or len(evs),
    )

    al = sl_mod.track_paper_signal({
        "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
        "entry": 50000.0, "sl": 49000.0, "tp1": 52000.0, "tp2": 53000.0,
    })
    sl_mod.check_paper_alert(al["id"], bar_override=(50500.0, 49900.0, 50400.0, 300.0))
    assert captured == [["ENTRY_TRIGGERED"]]


def test_telegram_commands_and_webhook_auth(monkeypatch):
    monkeypatch.setattr(tg, "_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100999")
    monkeypatch.setattr(tg, "_ENABLED", True)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cr3t")

    replies: list[tuple[str, str]] = []
    monkeypatch.setattr(tg, "send_chat_reply", lambda cid, txt: replies.append((str(cid), txt)) or {"sent": True})
    monkeypatch.setattr(
        "agents.data_ingestion.binance_http.fetch_binance_spot_json",
        lambda *a, **kw: {"lastPrice": "50123.45", "priceChangePercent": "2.5"},
    )

    # Pure commands
    monkeypatch.setattr(
        "agents.analytics.feedback_loop.get_multi_market_learning_status",
        lambda: {"markets": [{"bucket": "CRYPTO", "paper_forward_trades": 3, "unlock_min_trades": 30}]},
    )
    assert "/price" in tg_cmd.handle_telegram_command("/help")
    assert "BTCUSDT" in tg_cmd.handle_telegram_command("/price btc")
    assert "Gross R" in tg_cmd.handle_telegram_command("/pnl")
    assert "CRYPTO:3/30" in tg_cmd.handle_telegram_command("/status")
    assert "Unknown command" in tg_cmd.handle_telegram_command("/bogus")
    assert tg_cmd.handle_telegram_command("normal chat") is None

    # Channel post from authorized channel succeeds
    r_ok = tg_cmd.process_telegram_update({"channel_post": {"chat": {"id": -100999}, "text": "/price BTC"}})
    assert r_ok["handled"] is True and r_ok["sent"] is True
    assert replies[-1][0] == "-100999" and "50,123.45" in replies[-1][1]

    # Unauthorized chat blocked
    r_unauth = tg_cmd.process_telegram_update({"message": {"chat": {"id": 999999}, "text": "/pnl"}})
    assert r_unauth["handled"] is False and r_unauth["reason"] == "unauthorized_chat"

    # Webhook secret check
    client = TestClient(create_app())
    assert client.post("/api/telegram/webhook", json={"message": {"chat": {"id": -100999}, "text": "/help"}}).status_code == 403
    res = client.post(
        "/api/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "s3cr3t"},
        json={"channel_post": {"chat": {"id": -100999}, "text": "/help"}},
    )
    assert res.status_code == 200 and res.json()["handled"] is True


def test_whale_and_meme_season_dispatch_caps_and_dedups(monkeypatch):
    from api.routers.crypto import dispatch_meme_telegram_alerts

    monkeypatch.setattr(tg, "_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100123")
    monkeypatch.setattr(tg, "_ENABLED", True)
    tg._MEM_SENT_TS.clear()

    whale_calls: list[tuple[str, float, float]] = []
    season_calls: list[tuple[float, str]] = []
    monkeypatch.setattr(tg, "send_whale_alert", lambda s, p, v: whale_calls.append((s, p, v)) or True)
    monkeypatch.setattr(tg, "send_meme_season_alert", lambda idx, st: season_calls.append((idx, st)) or True)

    rows = [
        {"symbol": "DOGE", "price": 0.25, "volume_spike": 5.2, "is_hot": True},
        {"symbol": "PEPE/USDT", "price": 0.00001, "volume_spike": 4.1, "is_hot": True},
        {"symbol": "SHIBUSDT", "price": 0.00002, "volume_spike": 3.5, "is_hot": True},
        {"symbol": "WIF", "price": 2.1, "volume_spike": 1.2, "is_hot": False},
        {"symbol": "FLOKI", "price": 0.0002, "volume_spike": 1.8, "is_hot": False},
    ]
    out = dispatch_meme_telegram_alerts(rows)
    assert out["whales"] == 2
    assert [w[0] for w in whale_calls] == ["DOGEUSDT", "PEPEUSDT"]
    assert out["meme_season"] is True
    assert len(season_calls) == 1 and season_calls[0][1] == "ACTIVE" and season_calls[0][0] == 60.0

    # Below 5 coins or below 60% hot skips meme season
    season_calls.clear()
    out_small = dispatch_meme_telegram_alerts(rows[:3])
    assert out_small["meme_season"] is False
    assert season_calls == []

    # In-memory dedup blocks duplicate send_whale_alert even when DB is unavailable
    monkeypatch.undo()
    monkeypatch.setattr(tg, "_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100123")
    monkeypatch.setattr(tg, "_ENABLED", True)
    tg._MEM_SENT_TS.clear()

    posts: list[str] = []

    class _Resp:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(tg.requests, "post", lambda url, **kw: posts.append(url) or _Resp())
    assert tg.send_whale_alert("DOGEUSDT", 0.25, 4.0) is True
    assert tg.send_whale_alert("DOGEUSDT", 0.25, 4.2) is False
    assert len(posts) == 1
