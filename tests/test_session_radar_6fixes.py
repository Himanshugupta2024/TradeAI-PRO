"""Dedicated offline tests for the 6 ordered Session Radar / Lifecycle fixes (paper-only)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agents.execution import signal_lifecycle as sl_mod
from agents.market_intelligence import session_radar as sr
from agents.notifications import telegram_alerts as tg
from config import settings


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    mem: dict = {}
    sl_mod.reset_lifecycle_memory()
    sr.reset_session_radar_state()
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda k, default=None: mem.get(k, default))
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda k, v: mem.__setitem__(k, v))
    monkeypatch.setattr(tg, "send_lifecycle_event_batch", lambda *a, **kw: 0)
    monkeypatch.setattr(tg, "send_session_radar_batch", lambda *a, **kw: {"sent": 0, "skipped_dedup": 0, "errors": []})
    monkeypatch.setattr(tg, "send_session_radar_halt_notice", lambda *a, **kw: {"sent": True, "reason": "sent"})
    # Isolate Tracker 1 (PaperTradingEngine singleton) so prior tests' open trades cannot pollute combined slot count.
    from types import SimpleNamespace
    _empty_engine = SimpleNamespace(
        open_trades=[],
        capital=100000.0,
        initial_capital=100000.0,
        _daily_pnl={},
        get_risk_state=lambda: {
            "max_open_positions": 5,
            "consecutive_losses": 0,
            "max_consecutive_losses": 3,
            "daily_loss_limit_pct": 3.0,
            "circuit_breaker_active": False,
        },
    )
    monkeypatch.setattr("api.service._get_engine", lambda: _empty_engine)
    yield mem


# ── Fix 1: Timestamped missed-bar replay for Forex, Commodity & NSE ───────────
@pytest.mark.parametrize(
    "market,symbol,entry,sl,tp1,tp2",
    [
        ("FOREX", "EUR/USD", 1.0800, 1.0750, 1.0900, 1.0950),
        ("COMMODITY", "GOLD", 3500.0, 3450.0, 3600.0, 3650.0),
        ("NSE", "RELIANCE", 1300.0, 1250.0, 1400.0, 1450.0),
    ],
)
def test_fix1_non_crypto_timestamped_candle_replay_skips_pre_creation_and_replays_missed(
    monkeypatch, market, symbol, entry, sl, tp1, tp2
):
    al = sl_mod.track_paper_signal({
        "symbol": symbol,
        "market": market,
        "direction": "LONG",
        "timeframe": "1h",
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "strategy_variant": "MANUAL",
    })
    created_dt = datetime.fromisoformat(al["created_at"].replace("Z", "+00:00"))
    # Pre-creation bar hits SL -> MUST be ignored!
    t_pre = int((created_dt - timedelta(minutes=30)).timestamp() * 1000)
    # Missed bar 1 triggers entry cleanly
    t_b1 = int((created_dt + timedelta(minutes=5)).timestamp() * 1000)
    # Missed bar 2 hits TP2 cleanly
    t_b2 = int((created_dt + timedelta(minutes=65)).timestamp() * 1000)
    dur_ms = 3600 * 1000
    fake_bars = [
        {"open_ms": t_pre, "close_ms": t_pre + dur_ms, "high": entry + 1, "low": sl - 10, "close": sl, "atr": 1.0},
        {"open_ms": t_b1, "close_ms": t_b1 + dur_ms, "high": entry + (tp1 - entry) * 0.2, "low": entry, "close": entry, "atr": 1.0},
        {"open_ms": t_b2, "close_ms": t_b2 + dur_ms, "high": tp2 + 1.0, "low": entry + 0.0001, "close": tp2, "atr": 1.0},
    ]
    fetched_markets = []

    def _fake_fetch(sym, tf, mkt, limit=100, source=None):
        fetched_markets.append((sym, tf, mkt))
        return fake_bars

    monkeypatch.setattr(sl_mod, "fetch_market_completed_bars_for_replay", _fake_fetch)
    updated, evs = sl_mod.check_paper_alert(al["id"])
    assert len(fetched_markets) == 1
    assert [e["type"] for e in evs] == ["ENTRY_TRIGGERED", "TP2_HIT"]
    assert updated["status"] == "TP2_HIT"
    assert updated["replay_mode"] == "TIMESTAMPED_BARS_V2"
    assert updated["last_checked_bar_close_ms"] == t_b2 + dur_ms


def test_fix1_yahoo_replay_parser_returns_timestamped_closed_bars(monkeypatch):
    import httpx

    now = datetime.now(timezone.utc)
    t1 = int((now - timedelta(hours=4)).timestamp())
    t2 = int((now - timedelta(hours=3)).timestamp())
    t3 = int((now - timedelta(hours=2)).timestamp())
    t_forming = int((now - timedelta(minutes=10)).timestamp())

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "chart": {
                    "result": [{
                        "timestamp": [t1, t2, t3, t_forming],
                        "indicators": {
                            "quote": [{
                                "high": [1.081, 1.083, 1.085, 1.099],
                                "low": [1.079, 1.080, 1.082, 1.070],
                                "close": [1.080, 1.082, 1.084, 1.090],
                            }]
                        },
                    }]
                }
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: _Resp())
    bars = sl_mod.fetch_market_completed_bars_for_replay("EUR/USD", "1h", "FOREX", limit=10)
    assert len(bars) == 3  # still-forming trailing bar dropped
    assert bars[0]["open_ms"] == t1 * 1000
    assert bars[0]["close_ms"] == (t1 + 3600) * 1000
    assert all(b["close_ms"] <= int(now.timestamp() * 1000) for b in bars)


# ── Fix 2: Stale NSE snapshot (>30m) in market hours -> STALE, no approval, no TG ──
def test_fix2_stale_nse_snapshot_blocked_during_market_hours(monkeypatch):
    dt_open = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)  # Mon 10:30 IST (market open)
    stale_ts = (dt_open - timedelta(minutes=45)).isoformat()
    fresh_ts = (dt_open - timedelta(minutes=10)).isoformat()
    focus = {"active_focus": "nse", "nse_enabled": True, "crypto_enabled": False, "forex_enabled": False}

    # Stale snapshot -> STALE, NO_TRADE, zero Telegram alerts
    res_stale = sr.run_session_radar_scan(
        dt_utc=dt_open,
        focus_state=focus,
        commodity_enabled=False,
        nse_provider=lambda: {
            "updated_at": stale_ts,
            "top_setups": [{"symbol": "RELIANCE", "direction": "LONG", "entry": 1300, "sl": 1250, "tp1": 1400, "rr_ratio": 2.0, "composite_score": 82}],
        },
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert res_stale["posture"] == "STAND_DOWN"
    assert res_stale["top_setups"] == []
    assert res_stale["blocked_setups"][0]["freshness"] == "STALE"
    assert "NSE_SNAPSHOT_STALE" in res_stale["blocked_setups"][0]["reason_codes"][0]

    tg_sent = []
    monkeypatch.setattr(tg, "send_session_radar_batch", lambda rows, **kw: tg_sent.extend(rows) or {"sent": len(rows), "skipped_dedup": 0, "errors": []})
    # Even if a STALE row were passed directly to side effects, Telegram & auto-track skip it
    out_stale = sr.dispatch_session_radar_side_effects({"top_setups": res_stale["blocked_setups"]})
    assert out_stale["sent"] == 0 and out_stale["auto_tracked"] == 0 and tg_sent == []

    # Fresh snapshot (<30m) during market hours is approved
    res_fresh = sr.run_session_radar_scan(
        dt_utc=dt_open,
        focus_state=focus,
        commodity_enabled=False,
        nse_provider=lambda: {
            "updated_at": fresh_ts,
            "top_setups": [{"symbol": "RELIANCE", "direction": "LONG", "entry": 1300, "sl": 1250, "tp1": 1400, "rr_ratio": 2.0, "composite_score": 82}],
        },
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert res_fresh["posture"] == "ACTIONABLE"
    assert res_fresh["top_setups"][0]["freshness"] == "LIVE"

    # Missing updated_at during market hours also treated as STALE
    res_missing = sr.run_session_radar_scan(
        dt_utc=dt_open,
        focus_state=focus,
        commodity_enabled=False,
        nse_provider=lambda: {
            "top_setups": [{"symbol": "TCS", "direction": "LONG", "entry": 3500, "sl": 3400, "tp1": 3700, "rr_ratio": 2.0, "composite_score": 80}],
        },
        risk_state_provider=lambda: {},
        ignore_cooldown=True,
    )
    assert res_missing["top_setups"] == []
    assert res_missing["blocked_setups"][0]["freshness"] == "STALE"


# ── Fix 3: Closed SESSION_RADAR alerts count in daily halt & reset at 00:00 IST ──
def test_fix3_closed_radar_alerts_trigger_daily_halt_and_reset_ist_midnight(monkeypatch, _isolated_state):
    def _seed(status: str, pts: float, closed_utc: str, variant: str = "SESSION_RADAR"):
        return {
            "id": f"a-{status}-{closed_utc}",
            "symbol": "BTCUSDT",
            "market": "CRYPTO",
            "direction": "SHORT",
            "timeframe": "1h",
            "strategy_variant": variant,
            "status": status,
            "points_booked": pts,
            "updated_at": closed_utc,
            "events": [{"type": status, "price": 50000.0, "timestamp": closed_utc}],
        }

    # 3 losses on 2026-12-30 IST (19:00 UTC prev day = 00:30 IST on 30 Dec!)
    alerts = [
        _seed("SL_HIT", -100.0, "2026-12-29T19:00:00+00:00"),  # 30 Dec 00:30 IST
        _seed("SL_HIT", -120.0, "2026-12-30T03:00:00+00:00"),  # 30 Dec 08:30 IST
        _seed("MANUAL_EXIT", -50.0, "2026-12-30T06:00:00+00:00"),  # 30 Dec 11:30 IST
        _seed("EXPIRED", 0.0, "2026-12-30T06:30:00+00:00"),    # ignored
        _seed("SL_HIT", -90.0, "2026-12-29T18:00:00+00:00"),   # 29 Dec 23:30 IST (yesterday!)
    ]
    _isolated_state[sl_mod.STATE_KEY] = {"alerts": alerts}

    now_same_day = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)  # 30 Dec 17:30 IST
    assert sl_mod.count_today_radar_consecutive_losses(now_same_day) == 3

    rg = sr._build_risk_gate_summary({"consecutive_losses": 0, "max_consecutive_losses": 3}, now_utc=now_same_day)
    assert rg["daily_halt_active"] is True
    assert rg["radar_consecutive_losses"] == 3

    # After 00:00 IST (2026-12-30T18:35:00Z = 31 Dec 00:05 IST) -> resets to 0!
    now_next_day = datetime(2026, 12, 30, 18, 35, tzinfo=timezone.utc)
    assert sl_mod.count_today_radar_consecutive_losses(now_next_day) == 0
    rg_next = sr._build_risk_gate_summary({"consecutive_losses": 0, "max_consecutive_losses": 3}, now_utc=now_next_day)
    assert rg_next["daily_halt_active"] is False

    # A win resets streak
    alerts.append(_seed("TP2_HIT", 300.0, "2026-12-30T07:00:00+00:00"))
    assert sl_mod.count_today_radar_consecutive_losses(now_same_day) == 0

    # When 3 radar losses exist today, dispatch_session_radar_side_effects blocks auto_track & regular TG
    alerts.pop()
    tracked = []
    tg_batch = []
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m: True)
    monkeypatch.setattr(sl_mod, "track_paper_signal", lambda p: tracked.append(p))
    monkeypatch.setattr(tg, "send_session_radar_batch", lambda *a, **kw: tg_batch.append(1) or {"sent": 1})
    out = sr.dispatch_session_radar_side_effects({
        "scanned_at_utc": now_same_day.isoformat(),
        "risk_gate": rg,
        "top_setups": [{"market": "CRYPTO", "symbol": "ETHUSDT", "direction": "LONG", "timeframe": "1h", "verdict": "APPROVED_PAPER", "entry": 2000, "sl": 1950, "tp1": 2100}],
    })
    assert out["auto_tracked"] == 0 and out["sent"] == 0
    assert out.get("halt_notice_sent") is True
    assert tracked == [] and tg_batch == []


# ── Fix 4: Expire PENDING radar alerts after 6 candles; never close ACTIVE ───
def test_fix4_pending_radar_alert_expires_after_6_bars_but_active_stays_open(monkeypatch):
    import agents.execution.dynamic_sl_tp as _dsl

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    monkeypatch.setattr(settings, "SESSION_RADAR_PENDING_EXPIRY_BARS", 6)
    al_pend = sl_mod.track_paper_signal({
        "symbol": "ETHUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 2000.0,
        "sl": 1950.0,
        "tp1": 2100.0,
        "tp2": 2150.0,
        "strategy_variant": "SESSION_RADAR",
    })
    created = datetime.fromisoformat(al_pend["created_at"].replace("Z", "+00:00"))
    exp_dt = datetime.fromisoformat(al_pend["expires_at"].replace("Z", "+00:00"))
    assert abs((exp_dt - created).total_seconds() - 6 * 3600) < 2.0

    # 5 bars without fill -> still PENDING
    bar_5_ts = (created + timedelta(hours=5)).isoformat()
    st5, ev5 = sl_mod.evaluate_alert_candle(al_pend, high=2050.0, low=2010.0, close=2020.0, ts_iso=bar_5_ts)
    assert st5["status"] == "PENDING" and ev5 == []

    # 6th bar without fill -> EXPIRED
    bar_6_ts = (created + timedelta(hours=6)).isoformat()
    st6, ev6 = sl_mod.evaluate_alert_candle(st5, high=2050.0, low=2010.0, close=2020.0, ts_iso=bar_6_ts)
    assert st6["status"] == "EXPIRED" and [e["type"] for e in ev6] == ["EXPIRED"]

    # ACTIVE trade past 6 (even 20) candles must NOT close by time
    al_act = dict(al_pend, status="ACTIVE", events=[])
    bar_20_ts = (created + timedelta(hours=20)).isoformat()
    st_act, ev_act = sl_mod.evaluate_alert_candle(al_act, high=2050.0, low=1980.0, close=2020.0, ts_iso=bar_20_ts)
    assert st_act["status"] == "ACTIVE" and ev_act == []


# ── Fix 5: At most 2 open radar alerts per market & direction ────────────────
def test_fix5_max_2_open_radar_alerts_per_market_and_direction(monkeypatch):
    import agents.execution.dynamic_sl_tp as _dsl

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    monkeypatch.setattr(settings, "SESSION_RADAR_MAX_OPEN_PER_MARKET_DIR", 2)
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m: True)

    # First 2 CRYPTO SHORT alerts allowed (non-cluster symbols so MAX_RADAR_MARKET_DIR_OPEN is tested, not BTC/ETH/SOL cluster cap)
    a1 = sl_mod.track_paper_signal({"symbol": "ADAUSDT", "market": "CRYPTO", "direction": "SHORT", "timeframe": "4h", "entry": 0.50, "sl": 0.51, "tp1": 0.48, "strategy_variant": "SESSION_RADAR"})
    a2 = sl_mod.track_paper_signal({"symbol": "AVAXUSDT", "market": "CRYPTO", "direction": "SHORT", "timeframe": "4h", "entry": 20, "sl": 20.5, "tp1": 19, "strategy_variant": "SESSION_RADAR"})
    assert a1["id"] and a2["id"]

    # 3rd CRYPTO SHORT directly blocked in track_paper_signal
    with pytest.raises(ValueError, match="MAX_RADAR_MARKET_DIR_OPEN"):
        sl_mod.track_paper_signal({"symbol": "DOTUSDT", "market": "CRYPTO", "direction": "SHORT", "timeframe": "4h", "entry": 5, "sl": 5.25, "tp1": 4.5, "strategy_variant": "SESSION_RADAR"})

    # Opposite direction (CRYPTO LONG) and different market (FOREX SHORT) still allowed!
    a3 = sl_mod.track_paper_signal({"symbol": "LINKUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "4h", "entry": 10, "sl": 9.5, "tp1": 11, "strategy_variant": "SESSION_RADAR"})
    a4 = sl_mod.track_paper_signal({"symbol": "EUR/USD", "market": "FOREX", "direction": "SHORT", "timeframe": "4h", "entry": 1.08, "sl": 1.085, "tp1": 1.07, "strategy_variant": "SESSION_RADAR"})
    assert a3["id"] and a4["id"]

    # dispatch_session_radar_side_effects skips 3rd CRYPTO SHORT cleanly
    out = sr.dispatch_session_radar_side_effects({
        "scanned_at_utc": datetime.now(timezone.utc).isoformat(),
        "risk_gate": {"daily_halt_active": False, "consecutive_losses": 0, "max_consecutive_losses": 3},
        "top_setups": [
            {"market": "CRYPTO", "symbol": "BNBUSDT", "direction": "SHORT", "timeframe": "4h", "verdict": "APPROVED_PAPER", "entry": 400, "sl": 410, "tp1": 380},
        ],
    }, auto_track=True, max_open_global=10)
    assert out["auto_tracked"] == 0
    assert any("max_radar_dir_cap(CRYPTO:SHORT:2)" in s for s in out["skipped_track"])


# ── Fix 6: Older non-crypto closed results flagged unreliable, NOT deleted ───
def test_fix6_older_non_crypto_results_flagged_unreliable_not_deleted(_isolated_state):
    _isolated_state[sl_mod.STATE_KEY] = {
        "alerts": [
            {
                "id": "old-gold-1", "symbol": "GOLD", "market": "COMMODITY", "direction": "SHORT",
                "timeframe": "1h", "entry": 3500.0, "original_sl": 3550.0, "current_sl": 3550.0,
                "tp1": 3400.0, "tp2": 3350.0, "status": "SL_HIT", "points_booked": -50.0,
                "created_at": "2026-12-28T10:00:00+00:00", "updated_at": "2026-12-28T12:00:00+00:00", "events": [],
            },
            {
                "id": "new-fx-1", "symbol": "EUR/USD", "market": "FOREX", "direction": "LONG",
                "timeframe": "1h", "entry": 1.08, "original_sl": 1.075, "current_sl": 1.075,
                "tp1": 1.09, "tp2": 1.095, "status": "TP2_HIT", "points_booked": 0.015,
                "replay_mode": "TIMESTAMPED_BARS_V2",
                "created_at": "2026-12-30T10:00:00+00:00", "updated_at": "2026-12-30T12:00:00+00:00", "events": [],
            },
            {
                "id": "old-btc-1", "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG",
                "timeframe": "1h", "entry": 50000.0, "original_sl": 49000.0, "current_sl": 49000.0,
                "tp1": 52000.0, "tp2": 53000.0, "status": "SL_HIT", "points_booked": -1000.0,
                "created_at": "2026-12-28T10:00:00+00:00", "updated_at": "2026-12-28T12:00:00+00:00", "events": [],
            },
        ]
    }
    res = sl_mod.list_paper_alerts(limit=10)
    assert res["total"] == 3  # nothing deleted!
    by_id = {a["id"]: a for a in res["alerts"]}
    assert by_id["old-gold-1"]["result_reliable"] is False
    assert by_id["old-gold-1"]["reliability_flag"] == "LEGACY_SINGLE_BAR_NO_TIMESTAMP_REPLAY"
    assert by_id["new-fx-1"]["result_reliable"] is True
    assert by_id["new-fx-1"]["reliability_flag"] is None
    assert by_id["old-btc-1"]["result_reliable"] is True
    assert res["stats"]["unreliable_legacy_non_crypto_count"] == 1
