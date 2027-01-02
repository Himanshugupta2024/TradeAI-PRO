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
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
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
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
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
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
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
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
    tg._MEM_SENT_TS.clear()

    posts: list[str] = []

    class _Resp:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(tg.requests, "post", lambda url, **kw: posts.append(url) or _Resp())
    assert tg.send_whale_alert("DOGEUSDT", 0.25, 4.0) is True
    assert tg.send_whale_alert("DOGEUSDT", 0.25, 4.2) is False
    assert len(posts) == 1


def test_format_lifecycle_event_html_and_pytest_leak_guard(monkeypatch):
    monkeypatch.setattr(tg, "_BOT_TOKEN", "real-looking-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100999")
    monkeypatch.setattr(tg, "_ENABLED", True)

    # 1. Unmocked live HTTP POST must be hard-blocked under pytest
    blocked = tg.send_paper_lifecycle_text("BTCUSDT", "SL_HIT", "should not send")
    assert blocked == {"sent": False, "reason": "blocked_in_pytest"}

    # 2. TP1_HIT formatting: clean 2dp prices, aligned <pre>, BE lock, IST timestamp, zero raw .8206
    tp1_alert = {
        "id": "pa-abcdef1234",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "status": "TP1_HIT",
        "entry": 47760.3,
        "original_sl": 47398.79,
        "current_sl": 47855.8206,
        "tp1": 48400.0,
        "tp2": 48650.0,
        "rr_tp1": 1.77,
        "rr_tp2": 2.46,
        "scaled_out_pct": 0,
        "breakeven_active": True,
        "strategy_variant": "MANUAL",
        "trail_mode": "ATR",
        "regime_at_entry": "UNKNOWN",
        "cost_be_offset": 95.52,
    }
    html_tp1 = tg.format_lifecycle_event_html(tp1_alert, {"type": "TP1_HIT", "timestamp": "2026-12-29T12:18:00Z"})
    assert "TP1 HIT · SL → BE" in html_tp1
    assert "47,760.30" in html_tp1 and "47,855.82" in html_tp1 and "47855.8206" not in html_tp1
    assert "48,400.00" in html_tp1 and "48,650.00" in html_tp1
    assert "BE locked" in html_tp1
    assert "Runner <b>100% open</b>" in html_tp1
    assert "UNKNOWN" not in html_tp1
    assert "05:48 PM IST" in html_tp1
    assert "High cost drag" in html_tp1
    assert "#pa-abcdef1" in html_tp1

    # 2b. Live #609d09239a shape: QS labeled unvalidated & full 34bps 0.27R triggers warning
    q_alert = dict(
        tp1_alert,
        id="609d09239a",
        direction="SHORT",
        status="PENDING",
        entry=47923.61,
        original_sl=48526.97,
        current_sl=48526.97,
        tp1=46928.33,
        tp2=46716.89,
        quality_score=92.0,
        cost_r=0.159,
        full_cost_r=0.27,
        cost_assessment={"full_cost_r": 0.27, "full_cost_bps_rt": 34.0},
    )
    html_q = tg.format_lifecycle_event_html(q_alert, {"type": "REGISTERED", "timestamp": "2026-12-30T04:55:10Z"})
    assert "QS 92 (not validated)" in html_q
    assert "High cost drag: 0.27R (34 bps est. RT)" in html_q

    # 3. Closed SL_HIT shows exit price, pts, Gross R, Net* R, and Rem 0%
    sl_alert = {
        "id": "pa-sl01",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "15m",
        "status": "SL_HIT",
        "entry": 48321.96,
        "original_sl": 47940.0,
        "current_sl": 47940.0,
        "tp1": 49050.0,
        "tp2": 49300.0,
        "rr_tp1": 1.91,
        "rr_tp2": 2.56,
        "points_booked": -381.96,
        "cost_be_offset": 96.64,
    }
    html_sl = tg.format_lifecycle_event_html(sl_alert, {"type": "SL_HIT", "price": 47940.0, "timestamp": "2026-12-29T12:18:00Z"})
    assert "STOP LOSS HIT" in html_sl
    assert "Gross <b>-1.00R</b>" in html_sl
    assert "Net* <b>-1.25R</b>" in html_sl
    assert "Rem 0%" in html_sl

    # 4. Inline chart button deep-links properly & escapes XSS/untrusted base URLs
    markup = tg._build_chart_reply_markup(tp1_alert)
    assert markup is not None
    assert "symbol=BTCUSDT&tf=15m" in markup["inline_keyboard"][0][0]["url"]
    monkeypatch.setenv("TELEGRAM_DASHBOARD_BASE_URL", "http://localhost:8000")
    assert tg._build_chart_reply_markup(tp1_alert) is None
    evil = dict(tp1_alert, symbol="BTC<script>", strategy_variant="A<b>B")
    evil_html = tg.format_lifecycle_event_html(evil, {"type": "ENTRY_TRIGGERED"})
    assert "<script>" not in evil_html.lower() and "&lt;SCRIPT&gt;" in evil_html
    assert "A&lt;B&gt;B" in evil_html


def test_chart_snapshot_png_and_auto_send_opened_trade(monkeypatch):
    import struct
    from agents.notifications.chart_snapshot import detect_order_block_zones, render_trade_snapshot_png

    alert = {
        "id": "pa-snap01",
        "symbol": "GOLD",
        "market": "COMMODITY",
        "direction": "SHORT",
        "timeframe": "15m",
        "status": "ACTIVE",
        "entry": 3583.16,
        "original_sl": 3592.00,
        "current_sl": 3592.00,
        "tp1": 3571.76,
        "tp2": 3560.05,
        "rr_tp1": 1.29,
        "rr_tp2": 2.61,
        "strategy_variant": "MANUAL",
        "trail_mode": "ATR",
        "event_risk_active": True,
    }
    bars = [
        {"t": 1798550000 + i * 900, "o": 3595 - i * 0.4, "h": 3597 - i * 0.35, "l": 3592 - i * 0.42, "c": 3593.5 - i * 0.4}
        for i in range(60)
    ]
    # Inject a clean bearish OB displacement at bar 42..44 (strictly completed)
    bars[42] = {"t": 1798550000 + 42 * 900, "o": 3582.0, "h": 3586.0, "l": 3581.5, "c": 3585.0}
    bars[43] = {"t": 1798550000 + 43 * 900, "o": 3585.0, "h": 3585.2, "l": 3576.0, "c": 3577.0}
    bars[44] = {"t": 1798550000 + 44 * 900, "o": 3577.0, "h": 3578.0, "l": 3570.0, "c": 3571.0}
    zones_a = detect_order_block_zones(bars)
    # Zero lookahead: mutating forming bar n-1 must never change detected zones
    bars_mut = [dict(b) for b in bars]
    bars_mut[-1] = {**bars_mut[-1], "h": 9999.0, "l": 1.0, "c": 5000.0}
    assert detect_order_block_zones(bars_mut) == zones_a

    # Primary Pillow v2 renderer (1280x720)
    png = render_trade_snapshot_png(alert, bars, event_type="NEW PAPER TRADE", source_label="TEST_BARS", focus_price=3574.93)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    assert (w, h) == (1280, 720) and len(png) > 6000

    # Pure-NumPy fallback path (use_pillow=False) still produces valid 1280x720 PNG
    png_np = render_trade_snapshot_png(alert, bars, event_type="NEW PAPER TRADE", use_pillow=False)
    assert png_np[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png_np[16:24]) == (1280, 720)

    # Honest fallback when candles are empty (no fake candlesticks)
    png_empty = render_trade_snapshot_png(alert, [], event_type="NEW PAPER TRADE")
    assert png_empty[:8] == b"\x89PNG\r\n\x1a\n" and len(png_empty) > 3000

    # Live sendPhoto is hard-blocked under unmocked pytest
    monkeypatch.setattr(tg, "_BOT_TOKEN", "real-looking-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100999")
    monkeypatch.setattr(tg, "_ENABLED", True)
    assert tg.send_paper_lifecycle_photo("GOLD", "REGISTERED", png, "cap") == {
        "sent": False, "reason": "blocked_in_pytest"
    }

    # Auto-send on trade open sends photo once and dedups repeat call
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
    tg._MEM_SENT_TS.clear()
    sent_photos: list[tuple[str, str, int]] = []
    monkeypatch.setattr(tg, "_already_sent", lambda sym, sig, within_minutes: (sym.upper(), sig.upper()) in tg._MEM_SENT_TS)

    def _fake_photo(sym, tag, pbytes, cap, **kw):
        sent_photos.append((sym, tag, len(pbytes)))
        tg._log_sent(sym, tag, cap, True)
        return {"sent": True, "reason": "sent_photo"}

    monkeypatch.setattr(tg, "send_paper_lifecycle_photo", _fake_photo)
    res1 = tg.send_trade_opened_alert(alert, candles=bars)
    assert res1["sent"] is True
    assert len(sent_photos) == 1 and sent_photos[0][1] == "LC_pa-snap01_REGISTERED" and sent_photos[0][2] > 6000
    res2 = tg.send_trade_opened_alert(alert, candles=bars)
    assert res2 == {"sent": False, "reason": "dedup"}


def test_legacy_telegram_bot_blocked_in_pytest_and_respects_market_focus(monkeypatch, tmp_path):
    import io
    import json as _json
    from agents.alerts import telegram_bot as tb
    from agents.execution.autonomous_daemon import AutonomousExecutionDaemon
    from agents.execution.paper_trading import PaperTradingEngine

    # Layer 1+2: unmocked urlopen hard-blocked under pytest even with live-looking env
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "true")
    monkeypatch.setattr(tb, "TELEGRAM_BOT_TOKEN", "live-looking-token")
    monkeypatch.setattr(tb, "TELEGRAM_CHAT_ID", "-100999")
    assert tb._send_message("must never send") is False

    # Disabled flag blocks even mocked urlopen
    sent_payloads: list[str] = []

    class _FakeResp:
        def __enter__(self):
            return io.BytesIO(_json.dumps({"ok": True}).encode("utf-8"))

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tb.urllib.request, "urlopen", lambda req, timeout=10: sent_payloads.append(req.data.decode("utf-8")) or _FakeResp())
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "false")
    assert tb.send_signal_alert("BTC/USDT", "LONG", 50000.0, 49000.0, 52000.0, 70.0) is False
    assert sent_payloads == []

    # Layer 3: Global-only mode (NSE=False, CRYPTO=True, FOREX=True) blocks NSE & formats global in $
    monkeypatch.setenv("TELEGRAM_ALERTS_ENABLED", "true")
    enabled_map = {"NSE": False, "CRYPTO": True, "FOREX": True, "COMMODITY": True}
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m, *a, **kw: enabled_map.get(str(m).upper(), False))

    assert tb.send_signal_alert("INFY", "LONG", 1600.0, 1580.0, 1640.0, 60.0) is False
    assert tb.send_trade_closed_alert("RELIANCE", "LONG", 2500.0, 2560.0, 600.0, 2.4, "CLOSED_TP") is False
    assert tb.send_swing_shortlist_alert([{"symbol": "INFY", "direction": "LONG", "entry": 1600, "sl": 1580, "t1": 1640, "rr": 2.0}]) is False
    assert sent_payloads == []

    assert tb.send_signal_alert("BTC/USDT", "LONG", 50000.0, 49000.0, 52000.0, 70.0) is True
    assert len(sent_payloads) == 1
    import urllib.parse as _up
    decoded = _up.parse_qs(sent_payloads[0])["text"][0]
    assert "$50,000.00" in decoded and "₹" not in decoded

    # AutonomousExecutionDaemon skips NSE execution & alert when NSE disabled
    eng = PaperTradingEngine(initial_capital=100_000.0, log_file=str(tmp_path / "p.json"), state_key="test_global_only_daemon")
    eng.trades = []
    eng.open_trades = []
    daemon = AutonomousExecutionDaemon(max_positions=5, min_qs_score=50.0, min_ai_confidence=40.0)
    daemon.enabled = True
    executed = daemon.evaluate_signals(
        signals=[{"symbol": "INFY", "signal": "LONG", "entry": 1500.0, "stop_loss": 1400.0, "target": 1700.0, "quant_score": 80.0, "confidence": 85.0, "regime": "TRENDING"}],
        current_prices={"INFY": {"close": 1500.0}},
        engine=eng,
    )
    assert executed == []
    assert any(d.get("action") == "SKIP_MARKET_DISABLED" and d.get("symbol") == "INFY" for d in daemon.decision_log)
    assert len(sent_payloads) == 1  # zero extra Telegram posts


def test_session_radar_telegram_formatter_batch_dedup_and_cmd(monkeypatch):
    monkeypatch.setattr(tg, "_BOT_TOKEN", "real-looking-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100999")
    monkeypatch.setattr(tg, "_ENABLED", True)
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
    tg._MEM_SENT_TS.clear()

    row = {
        "market": "CRYPTO",
        "symbol": "ETH<script>",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 2000.0,
        "sl": 1960.0,
        "tp1": 2080.0,
        "tp2": 2120.0,
        "rr": 2.0,
        "score": 81.2,
        "verdict": "APPROVED_PAPER",
        "session_status": "PEAK",
        "freshness": "LIVE",
        "data_source": "Binance Spot / MTF",
        "badges": ["FEE_SENSITIVE"],
        "scanned_at_utc": "2026-12-29T14:00:00Z",
    }
    html_msg = tg.format_session_radar_setup_html(row, tracked_id="pa-radar12345")
    assert "<script>" not in html_msg.lower()
    assert "&lt;SCRIPT&gt;" in html_msg
    assert "Entry" in html_msg and "TP2" in html_msg and "2,120.00" in html_msg
    assert "#pa-radar12" in html_msg
    assert "Not auto-tracked" not in html_msg
    assert "Paper only" in html_msg

    # When tp2 is missing or equal to tp1, caption hides TP2; when auto-track skipped, reason is shown transparently
    no_tp2_row = dict(row, symbol="SILVER", tp1=42.81, tp2=42.81, track_skip_reason="max_market_cap(COMMODITY:2)")
    no_tp2_html = tg.format_session_radar_setup_html(no_tp2_row, tracked_id=None)
    assert "TP2" not in no_tp2_html
    assert "Not auto-tracked: <code>max_market_cap(COMMODITY:2)</code>" in no_tp2_html
    missing_tp2_html = tg.format_session_radar_setup_html(dict(row, tp1=42.81, tp2=None), tracked_id=None)
    assert "TP2" not in missing_tp2_html

    # Snapshot helper omits duplicate/missing TP2 instead of overlapping TP1
    from agents.notifications import chart_snapshot as cs

    assert cs._has_distinct_tp2(42.81, 0.0) is False
    assert cs._has_distinct_tp2(42.81, 42.81) is False
    assert cs._has_distinct_tp2(42.81, 43.85) is True

    drawn_texts: list[str] = []
    from PIL import ImageDraw

    orig_text = ImageDraw.ImageDraw.text

    def _spy_text(self, xy, text, *a, **kw):
        drawn_texts.append(str(text))
        return orig_text(self, xy, text, *a, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _spy_text)
    png_same = cs._render_with_pillow(
        {"symbol": "SILVER", "market": "COMMODITY", "direction": "LONG", "timeframe": "4h", "entry": 40.73, "original_sl": 39.69, "tp1": 42.81, "tp2": 42.81, "rr_tp1": 2.0},
        [],
        [],
        event_type="RADAR APPROVED",
        source_label="TEST",
        focus_price=None,
        width=960,
        height=520,
    )
    assert png_same[:8] == b"\x89PNG\r\n\x1a\n"
    assert any("TP1" in t for t in drawn_texts)
    assert not any("TP2" in t for t in drawn_texts)

    # Unmocked HTTP send is hard-blocked in pytest
    assert tg.send_session_radar_batch([row]) == {"sent": 0, "skipped_dedup": 0, "skipped_unapproved": 0, "errors": []}

    # Mocked send respects APPROVED_PAPER gate, opt-out env, and 180m fingerprint dedup
    clean_row = dict(row, symbol="ETHUSDT")
    blocked_row = dict(clean_row, symbol="DOGEUSDT", verdict="NO_TRADE")
    sent_calls = []
    monkeypatch.setattr(tg, "_is_blocked_in_pytest", lambda: False)
    monkeypatch.setattr(tg, "_already_sent", lambda sym, sig, within_minutes: (sym.upper(), sig.upper()) in tg._MEM_SENT_TS)

    def _fake_send(sym, tag, msg, **kw):
        sent_calls.append((sym, tag, msg, kw))
        tg._log_sent(sym, tag, msg, True)
        return {"sent": True, "reason": "sent"}

    monkeypatch.setattr(tg, "send_paper_lifecycle_text", _fake_send)
    monkeypatch.setenv("TELEGRAM_SESSION_RADAR_ALERTS", "false")
    assert tg.send_session_radar_batch([clean_row])["sent"] == 0
    monkeypatch.delenv("TELEGRAM_SESSION_RADAR_ALERTS", raising=False)

    r1 = tg.send_session_radar_batch([clean_row, blocked_row], tracked_ids={"CRYPTO:ETHUSDT:LONG": "pa-r1"})
    assert r1["sent"] == 1 and r1["skipped_unapproved"] == 1 and r1["skipped_dedup"] == 0
    assert sent_calls[0][1].startswith("SR_CRYPTO_ETHUSDT_LONG_1H_")
    assert "#pa-r1" in sent_calls[0][2]
    assert sent_calls[0][3].get("parse_mode") == "HTML"

    r2 = tg.send_session_radar_batch([clean_row])
    assert r2["sent"] == 0 and r2["skipped_dedup"] == 1

    # Snapshot payload in send_session_radar_batch must NOT copy tp1 into missing tp2
    captured_snaps: list[dict] = []
    monkeypatch.setattr(tg, "_is_real_lifecycle_text_fn", lambda: True)
    monkeypatch.setattr(tg, "_use_outbox_mode", lambda: True)
    monkeypatch.setattr(
        tg,
        "send_paper_lifecycle_text",
        lambda sym, tag, msg, **kw: captured_snaps.append(kw.get("attach_snapshot_meta") or {}) or {"sent": True},
    )
    r_notp2 = tg.send_session_radar_batch([dict(clean_row, symbol="SILVER", tp1=42.81, tp2=None)])
    assert r_notp2["sent"] == 1
    assert captured_snaps[0]["alert"]["tp2"] is None

    # /radar command reads cached snapshot cleanly and /help advertises it
    assert "/radar" in tg_cmd.handle_telegram_command("/help")
    monkeypatch.setattr(
        "agents.market_intelligence.session_radar.build_session_radar_snapshot",
        lambda: {
            "posture": "ACTIONABLE",
            "ist_clock": "19:30 IST",
            "scanned_at_ist": "29 Dec, 19:20 IST",
            "markets": [{"label": "Crypto", "status": "PEAK"}],
            "top_setups": [clean_row],
        },
    )
    reply = tg_cmd.handle_telegram_command("/radar")
    assert "Session Radar (19:30 IST)" in reply
    assert "ETHUSDT LONG 1H" in reply
    assert "Paper tracking only" in reply


def test_lifecycle_closed_profit_loss_and_tp1_partial_formatting():
    base = {
        "id": "pa-pnl123456",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 50000.0,
        "original_sl": 49000.0,
        "current_sl": 50000.0,
        "tp1": 51500.0,
        "tp2": 52500.0,
        "rr_tp1": 1.5,
        "rr_tp2": 2.5,
    }
    # Profit close (TP2_HIT)
    win_al = dict(base, status="TP2_HIT", points_booked=2000.0, cost_r=0.10, full_cost_r=0.17)
    win_html = tg.format_lifecycle_event_html(win_al, {"type": "TP2_HIT", "price": 52500.0})
    assert "RESULT: PROFIT (paper)" in win_html
    assert "+2,000.00 pts (+4.00%)" in win_html
    assert "Gross <b>+2.00R</b>" in win_html
    assert "Net* <b>+1.90R</b>" in win_html
    assert "Est. Net <b>+1.83R</b>" in win_html

    # Gross-positive but net-negative after est. costs (honest label)
    drag_al = dict(base, status="BE_TRAIL_EXIT", points_booked=200.0, cost_r=0.25, full_cost_r=0.43)
    drag_html = tg.format_lifecycle_event_html(drag_al, {"type": "BE_TRAIL_EXIT", "price": 50200.0})
    assert "RESULT: LOSS after est. costs (paper)" in drag_html
    assert "Gross <b>+0.20R</b>" in drag_html
    assert "Est. Net <b>-0.23R</b>" in drag_html

    # Hard SL loss
    sl_al = dict(base, status="SL_HIT", points_booked=-1000.0, cost_r=0.10, full_cost_r=0.17)
    sl_html = tg.format_lifecycle_event_html(sl_al, {"type": "SL_HIT", "price": 49000.0})
    assert "RESULT: LOSS (paper)" in sl_html
    assert "-1,000.00 pts (-2.00%)" in sl_html

    # Partial TP1 booked points + R
    tp1_al = dict(base, status="TP1_HIT", scaled_out_pct=50, realized_tp1_pts=1500.0, breakeven_active=True)
    tp1_html = tg.format_lifecycle_event_html(tp1_al, {"type": "TP1_HIT", "price": 51500.0})
    assert "50% booked (+1,500.00 pts · +1.50R)" in tp1_html
    assert "Runner <b>50% open</b>" in tp1_html


def test_manual_close_paper_alert_pushes_telegram(monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    sl_mod.reset_lifecycle_memory()
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda *a, **kw: None)
    captured: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        tg,
        "send_lifecycle_event_batch",
        lambda alert, evs: captured.append((str(alert.get("status")), [e["type"] for e in evs])) or len(evs),
    )

    al = sl_mod.track_paper_signal({
        "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
        "entry": 2000.0, "sl": 1950.0, "tp1": 2100.0, "tp2": 2150.0,
    })
    sl_mod.check_paper_alert(al["id"], bar_override=(2010.0, 1990.0, 2005.0, 20.0))
    captured.clear()
    closed, reason = sl_mod.manual_close_paper_alert(al["id"], exit_price=2080.0, reason="MANUAL_EXIT")
    assert reason == "OK" and closed is not None and closed["status"] == "MANUAL_EXIT"
    assert captured == [("MANUAL_EXIT", ["MANUAL_EXIT"])]

    # Cancelling a PENDING alert must not crash or emit MANUAL_EXIT
    al_pend = sl_mod.track_paper_signal({
        "symbol": "SOLUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
        "entry": 100.0, "sl": 95.0, "tp1": 110.0, "tp2": 115.0,
    })
    captured.clear()
    canc, reason2 = sl_mod.manual_close_paper_alert(al_pend["id"])
    assert reason2 == "OK" and canc is not None and canc["status"] == "CANCELLED"
    assert captured == []


def test_paper_desk_closed_profit_loss_alert_and_dedup(monkeypatch):
    win_trade = {
        "id": 42,
        "account_id": "crypto",
        "symbol": "BTC/USDT",
        "direction": "LONG",
        "status": "CLOSED_TP",
        "entry_price": 50000.0,
        "exit_price": 52000.0,
        "stop_raw": 49000.0,
        "stop_loss": 50000.0,
        "target": 52000.0,
        "initial_quantity": 0.01,
        "total_pnl": 1700.0,
        "estimated_costs": 150.0,
        "net_pnl": 1550.0,
        "pnl_pct": 4.0,
        "fx_rate_exit": 85.0,
        "exit_time": "2026-12-30T12:00:00Z",
    }
    win_html = tg.format_paper_trade_closed_html(win_trade)
    assert "PAPER PROFIT · +₹1,550.00" in win_html
    assert "Gross +₹1,700.00 · Est. Fees -₹150.00" in win_html
    assert "Gross <b>+2.00R</b> · Net <b>+1.82R</b>" in win_html
    assert "CRYPTO · #42" in win_html

    loss_html = tg.format_paper_trade_closed_html(dict(win_trade, status="CLOSED_SL", total_pnl=-850.0, net_pnl=-1000.0, pnl_pct=-2.0))
    assert "PAPER LOSS · -₹1,000.00" in loss_html

    be_html = tg.format_paper_trade_closed_html(dict(win_trade, status="CLOSED_TRAIL", total_pnl=0.0, estimated_costs=0.0, net_pnl=0.0, pnl_pct=0.0))
    assert "PAPER BREAKEVEN · ₹0.00" in be_html

    monkeypatch.setattr(tg, "_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(tg, "_CHAT_ID", "-100123")
    monkeypatch.setattr(tg, "_ENABLED", True)
    monkeypatch.setenv("TELEGRAM_LIFECYCLE_AUTO_PUSH", "true")
    tg._MEM_SENT_TS.clear()

    # Unmocked pytest blocked
    assert tg.send_paper_trade_closed_alert(win_trade) == {"sent": False, "reason": "blocked_in_pytest"}

    sent_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(tg, "_is_blocked_in_pytest", lambda: False)
    monkeypatch.setattr(tg, "_already_sent", lambda sym, sig, within_minutes: (sym.upper(), sig.upper()) in tg._MEM_SENT_TS)

    def _fake_send(sym, tag, msg, **kw):
        sent_calls.append((sym, tag, msg))
        tg._log_sent(sym, tag, msg, True)
        return {"sent": True, "reason": "sent"}

    monkeypatch.setattr(tg, "send_paper_lifecycle_text", _fake_send)
    assert tg.send_paper_trade_closed_alert(dict(win_trade, symbol="TESTUSDT"))["reason"] == "test_symbol_skipped"
    assert tg.send_paper_trade_closed_alert(win_trade)["sent"] is True
    assert sent_calls[0][1] == "PD_crypto_42_CLOSED_TP"
    assert tg.send_paper_trade_closed_alert(win_trade)["reason"] == "dedup"
