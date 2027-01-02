"""Tests for Paper Portfolio Capital unification and idempotent lifecycle-to-engine settlement."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agents.analytics.equity_ledger import build_equity_ledger
from agents.execution.paper_trading import PaperTradingEngine
from agents.execution.signal_lifecycle import (
    check_paper_alert,
    manual_close_paper_alert,
    read_lifecycle_risk_snapshot,
    reset_lifecycle_memory,
    track_paper_signal,
)
from agents.market_intelligence.session_radar import dispatch_session_radar_side_effects
from api import service as svc
from config import settings as cfg
from server import app


@pytest.fixture
def isolated_engine(tmp_path: Path, monkeypatch):
    """Isolated PaperTradingEngine with in-memory runtime_state and deterministic INR/USD FX."""
    store: dict[str, object] = {}

    def _get(k: str):
        return store.get(k)

    def _set(k: str, v):
        store[k] = v

    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", _get)
    monkeypatch.setattr("agents.execution.paper_trading.set_runtime_state", _set)
    monkeypatch.setattr("agents.execution.signal_lifecycle.get_runtime_state", _get)
    monkeypatch.setattr("agents.execution.signal_lifecycle.set_runtime_state", _set)
    monkeypatch.setattr("agents.execution.trailing_sl.get_runtime_state", _get, raising=False)
    monkeypatch.setattr("agents.execution.trailing_sl.set_runtime_state", _set, raising=False)
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    reset_lifecycle_memory()

    # Clear ADMIN key for isolated route tests
    monkeypatch.setattr(cfg, "ADMIN_API_KEY", "")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setattr(cfg, "PAPER_LIFECYCLE_SETTLE_TO_ENGINE", True)
    monkeypatch.setattr(cfg, "PAPER_CAPITAL_SOURCE_OF_TRUTH", "ENGINE")
    monkeypatch.setattr(cfg, "PAPER_TRADING_CAPITAL", 500_000.0)
    monkeypatch.setattr(cfg, "RISK_PER_TRADE_PCT", 1.0)
    monkeypatch.setattr(cfg, "MAX_POSITION_LEVERAGE", 0.25)
    monkeypatch.setattr(cfg, "MAX_PORTFOLIO_LEVERAGE", 1.0)
    monkeypatch.setattr(cfg, "MAX_PORTFOLIO_HEAT_PCT", 0.06)

    # Relax non-target cost/15m gates in isolated settlement tests
    from agents.execution import dynamic_sl_tp as _dst

    _orig_rules = _dst.get_rule_switches

    def _rules(overrides=None):
        merged = dict(_orig_rules(None))
        merged["cost_filter_enabled"] = False
        merged["disable_15m_signals"] = False
        if isinstance(overrides, dict):
            for k, v in overrides.items():
                if v is not None:
                    merged[k] = v
        return merged

    monkeypatch.setattr(_dst, "get_rule_switches", _rules)

    # Deterministic FX rate (1 USD/USDT = 85 INR)
    class _FakeFx:
        def get_fx_rate(self, q: str, b: str):
            qu = str(q or "INR").upper()
            bu = str(b or "INR").upper()
            rate = 1.0 if qu == bu else 85.0
            return SimpleNamespace(rate=rate, source="TEST_FX", timestamp="2026-12-31T00:00:00+00:00")

    monkeypatch.setattr(
        "agents.execution.currency.FXRateService.get_instance",
        classmethod(lambda cls: _FakeFx()),
    )

    eng = PaperTradingEngine(
        initial_capital=1_000_000.0,
        log_file=str(tmp_path / "paper_trades.json"),
        state_key="paper_trading_state:test_unify",
        account_id="default",
    )
    monkeypatch.setattr(svc, "get_engine_for_account", lambda account_id="default": eng)
    monkeypatch.setattr(svc, "_get_engine", lambda: eng)
    import os
    from db.connection import SessionLocal
    from db.models import TradeOutcome

    allow_real = os.getenv("PYTEST_ALLOW_REAL_DB") == "1"
    max_id_before = 0
    if not allow_real:
        with SessionLocal() as _s:
            _row = _s.query(TradeOutcome.id).order_by(TradeOutcome.id.desc()).first()
            max_id_before = int(_row[0]) if _row else 0
    try:
        yield eng, store
    finally:
        if not allow_real:
            with SessionLocal() as _s:
                _s.query(TradeOutcome).filter(TradeOutcome.id > max_id_before).delete(synchronize_session=False)
                _s.commit()


def _make_bar(open_ms: int, close_ms: int, o: float, h: float, l: float, c: float, tf: str = "1h") -> dict:
    return {
        "open_ms": open_ms,
        "close_ms": close_ms,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "atr": 0.0,
        "timeframe": tf,
    }


def _track_eth_long(
    *,
    entry: float = 100.0,
    sl: float = 95.0,
    tp1: float = 108.0,
    tp2: float = 115.0,
    scaled_out_pct: int = 50,
    risk_pct: float = 0.5,
    trigger_immediately: bool = False,
    leverage: float = 1.0,
    engine_settle_enabled: bool | None = None,
) -> dict:
    payload: dict = {
        "symbol": "ETHUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "strategy_variant": "SESSION_RADAR",
        "regime_at_entry": "TRENDING",
        "quality_score": 80.0,
        "scaled_out_pct": scaled_out_pct,
        "risk_pct": risk_pct,
        "leverage": leverage,
        "trigger_immediately": trigger_immediately,
        "enforce_cost_gate": False,
    }
    if engine_settle_enabled is not None:
        payload["engine_settle_enabled"] = engine_settle_enabled
    return track_paper_signal(payload)


def test_authoritative_capital_reads_engine_default(isolated_engine):
    eng, _ = isolated_engine
    info = svc.get_authoritative_paper_capital_inr("default")
    assert info["source"] == "ENGINE_LIVE"
    assert info["capital_inr"] == pytest.approx(1_000_000.0)
    assert info["initial_capital_inr"] == pytest.approx(1_000_000.0)
    assert info["fallback_reason"] == ""
    eng.capital = 1_050_000.0
    assert svc.get_authoritative_paper_capital_inr("default")["capital_inr"] == pytest.approx(1_050_000.0)


def test_authoritative_capital_falls_back_cleanly_on_engine_error(isolated_engine, monkeypatch):
    def _boom(account_id="default"):
        raise RuntimeError("db offline")

    monkeypatch.setattr(svc, "get_engine_for_account", _boom)
    info = svc.get_authoritative_paper_capital_inr("default")
    assert info["source"] == "CONFIG_FALLBACK"
    assert info["capital_inr"] == pytest.approx(500_000.0)
    assert "RuntimeError" in info["fallback_reason"]


def test_execute_with_external_alert_id_is_idempotent(isolated_engine):
    eng, _ = isolated_engine
    t1 = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=112.0,
        signal_type="SESSION_RADAR",
        regime="TRENDING",
        min_rr=1.5,
        timeframe="1h",
        external_alert_id="alert_idem_1",
        exclude_alert_id="alert_idem_1",
        requested_risk_pct=0.5,
    )
    t2 = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=112.0,
        signal_type="SESSION_RADAR",
        regime="TRENDING",
        min_rr=1.5,
        timeframe="1h",
        external_alert_id="alert_idem_1",
        exclude_alert_id="alert_idem_1",
        requested_risk_pct=0.5,
    )
    assert t1 is not None and t2 is not None
    assert t1.id == t2.id
    assert len(eng.open_trades) == 1


def test_execute_exclude_alert_id_allows_5th_slot(isolated_engine):
    eng, _ = isolated_engine
    for i, sym in enumerate(("RELIANCE", "TCS", "INFY", "SBIN")):
        tr = eng.execute(
            symbol=sym,
            direction="LONG",
            entry=100.0 + i,
            sl=95.0 + i,
            tp=115.0 + i,
            signal_type="COMBINED",
            regime="TRENDING",
            min_rr=1.5,
        )
        assert tr is not None
    alert = _track_eth_long(entry=100.0, sl=95.0, tp1=108.0, tp2=115.0)
    assert alert["status"] == "PENDING"
    t5 = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=115.0,
        signal_type="SESSION_RADAR",
        regime="TRENDING",
        min_rr=1.5,
        external_alert_id=alert["id"],
        exclude_alert_id=alert["id"],
        requested_risk_pct=0.5,
    )
    assert t5 is not None
    assert len(eng.open_trades) == 5


def test_execute_honors_requested_risk_pct_capped_by_leverage(isolated_engine):
    eng, _ = isolated_engine
    # Wide 5% SL (100 -> 95): 0.5% risk on Rs 10L = Rs 5,000 -> Rs 1L notional (10% < 25% lev cap)
    t_wide = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=112.0,
        regime="TRENDING",
        min_rr=1.5,
        requested_risk_pct=0.5,
    )
    assert t_wide is not None
    risk_inr_wide = abs(t_wide.entry_price - t_wide.stop_loss) * t_wide.quantity * t_wide.fx_rate_entry
    assert risk_inr_wide == pytest.approx(5_000.0, rel=0.05)

    # Tight 0.8% SL (100 -> 99.2): 0.5% risk wants 62.5% notional -> clamped by 25% MAX_POSITION_LEVERAGE
    t_tight = eng.execute(
        symbol="SOL/USDT",
        direction="LONG",
        entry=100.0,
        sl=99.2,
        tp=102.0,
        regime="TRENDING",
        min_rr=1.5,
        requested_risk_pct=0.5,
    )
    assert t_tight is not None
    notional_inr = t_tight.entry_price * t_tight.quantity * t_tight.fx_rate_entry
    assert notional_inr <= eng.capital * 0.25 + 1.0


def test_apply_external_partial_exit_updates_capital_once(isolated_engine):
    eng, _ = isolated_engine
    tr = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=115.0,
        regime="TRENDING",
        min_rr=1.5,
        requested_risk_pct=0.5,
    )
    assert tr is not None
    orig_qty = tr.quantity
    r1 = eng.apply_external_partial_exit(tr.id, exit_price=108.0, close_fraction=0.5, move_sl_to=100.0)
    assert r1["ok"] is True
    assert r1["realized_inr"] > 0
    assert eng.capital == pytest.approx(1_000_000.0 + r1["realized_inr"], abs=0.05)
    assert tr.quantity == pytest.approx(orig_qty * 0.5, rel=1e-4)
    assert tr.stop_loss == pytest.approx(100.0)
    cap_after = eng.capital
    r2 = eng.apply_external_partial_exit(tr.id, exit_price=108.0, close_fraction=0.5, move_sl_to=100.0)
    assert r2["ok"] is False
    assert r2["reason"] == "ALREADY_PARTIAL"
    assert eng.capital == pytest.approx(cap_after)


def test_close_trade_external_posts_net_pnl_fees_and_replay_date(isolated_engine, monkeypatch):
    eng, _ = isolated_engine
    tg_calls: list[dict] = []
    monkeypatch.setattr(eng, "_maybe_push_closed_trade_telegram", lambda *a, **kw: tg_calls.append({"a": a, "kw": kw}))
    tr = eng.execute(
        symbol="ETH/USDT",
        direction="LONG",
        entry=100.0,
        sl=95.0,
        tp=115.0,
        regime="TRENDING",
        min_rr=1.5,
        requested_risk_pct=0.5,
        suppress_close_telegram=True,
    )
    assert tr is not None
    res = eng.close_trade_external(
        tr.id,
        exit_price=95.0,
        status="SL_HIT",
        exit_time="2020-01-01T10:00:00+00:00",
        is_replay=True,
        suppress_telegram=True,
    )
    assert res["ok"] is True
    assert res["status"] == "CLOSED_SL"
    assert eng.capital < 1_000_000.0
    assert eng._consecutive_losses == 0
    assert len(tg_calls) == 0
    ledger = build_equity_ledger(
        initial_capital=eng.initial_capital,
        closed_trades=eng.get_history(limit=100),
        capital_events=eng.capital_events,
        unrealized_pnl=0.0,
    )
    assert ledger["cash_equity"] == pytest.approx(eng.capital, abs=0.05)


def test_pending_alert_does_not_touch_capital(isolated_engine):
    eng, _ = isolated_engine
    alert = _track_eth_long()
    assert alert["status"] == "PENDING"
    assert alert["engine_sync_status"] == "PENDING_ENTRY"
    assert alert["paper_trade_id"] is None
    assert eng.capital == pytest.approx(1_000_000.0)
    assert len(eng.open_trades) == 0


def test_entry_triggered_opens_linked_trade_and_skips_double_count(isolated_engine):
    eng, _ = isolated_engine
    alert = _track_eth_long(entry=100.0, sl=95.0, tp1=108.0, tp2=115.0)
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    updated, evs = check_paper_alert(
        alert["id"],
        bars_override=[_make_bar(base_ms, base_ms + 3_600_000, 102.0, 103.0, 99.5, 101.0)],
    )
    assert updated is not None
    assert any(e["type"] == "ENTRY_TRIGGERED" for e in evs)
    assert updated["paper_trade_id"] is not None
    assert updated["engine_sync_status"] == "LINKED_OPEN"
    assert len(eng.open_trades) == 1
    snap = read_lifecycle_risk_snapshot()
    assert snap["open_alerts_count"] == 0


def test_tp1_scale_out_and_tp2_close_settle_once(isolated_engine, monkeypatch):
    eng, _ = isolated_engine
    fb_calls: list[dict] = []
    journal_calls: list[dict] = []
    tg_lc_calls: list[dict] = []

    class _SpyLogger:
        def log_closed_trade(self, **kwargs):
            fb_calls.append(kwargs)
            return "fb-1"

    monkeypatch.setattr("agents.execution.paper_trading._get_outcome_logger", lambda: _SpyLogger())
    monkeypatch.setattr("agents.analytics.feedback_loop.TradeOutcomeLogger", lambda: _SpyLogger())
    monkeypatch.setattr(
        "agents.analytics.manual_journal.import_closed_paper_alerts",
        lambda rows, **kw: journal_calls.extend(rows) or len(rows),
    )
    monkeypatch.setattr(
        "agents.notifications.telegram_alerts.send_lifecycle_event_batch",
        lambda a, evs: tg_lc_calls.append({"alert": a, "events": evs}),
    )

    alert = _track_eth_long(entry=100.0, sl=95.0, tp1=108.0, tp2=115.0, scaled_out_pct=50, leverage=2.0)
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    u1, _ = check_paper_alert(
        alert["id"],
        bars_override=[
            _make_bar(base_ms, base_ms + 3_600_000, 101.0, 102.0, 99.5, 101.0),
            _make_bar(base_ms + 3_600_000, base_ms + 7_200_000, 101.0, 109.0, 100.5, 108.5),
        ],
    )
    assert u1 is not None
    assert u1["status"] == "TP1_HIT"
    assert u1["engine_sync_status"] == "LINKED_PARTIAL"
    assert u1["engine_margin_mode"] == "SPOT_CAPPED_BY_ENGINE"
    cap_after_tp1 = eng.capital
    assert cap_after_tp1 > 1_000_000.0

    u2, _ = check_paper_alert(
        alert["id"],
        bars_override=[
            _make_bar(base_ms + 7_200_000, base_ms + 10_800_000, 108.5, 116.0, 107.0, 115.5),
        ],
    )
    assert u2 is not None
    assert u2["status"] == "TP2_HIT"
    assert u2["engine_sync_status"] == "SETTLED_CLOSED"
    assert u2["feedback_status"] == "DELEGATED_TO_ENGINE"
    assert u2["journal_status"] == "DELEGATED_TO_ENGINE"
    assert len(eng.open_trades) == 0
    assert eng.capital > cap_after_tp1
    assert len(fb_calls) == 1
    assert len(journal_calls) == 0
    assert len(tg_lc_calls) == 2  # one batch for TP1, one for TP2

    ledger = build_equity_ledger(
        initial_capital=eng.initial_capital,
        closed_trades=eng.get_history(limit=100),
        capital_events=eng.capital_events,
        unrealized_pnl=0.0,
    )
    assert ledger["cash_equity"] == pytest.approx(eng.capital, abs=0.05)


def test_same_batch_entry_and_sl_hit_settles_cleanly(isolated_engine):
    eng, _ = isolated_engine
    alert = _track_eth_long(entry=100.0, sl=95.0, tp1=108.0, tp2=115.0)
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    updated, _ = check_paper_alert(
        alert["id"],
        bars_override=[
            _make_bar(base_ms, base_ms + 3_600_000, 101.0, 102.0, 99.5, 100.5),
            _make_bar(base_ms + 3_600_000, base_ms + 7_200_000, 100.0, 100.5, 94.0, 94.5),
        ],
    )
    assert updated is not None
    assert updated["status"] == "SL_HIT"
    assert updated["paper_trade_id"] is not None
    assert updated["engine_sync_status"] == "SETTLED_CLOSED"
    assert len(eng.open_trades) == 0
    assert eng.capital < 1_000_000.0


def test_engine_rejection_keeps_alert_only_without_capital_mutation(isolated_engine, monkeypatch):
    eng, _ = isolated_engine

    def _reject(**kwargs):
        eng.last_rejection_reason = "MAX_OPEN_POSITIONS"
        return None

    monkeypatch.setattr(eng, "execute", _reject)
    alert = _track_eth_long()
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    updated, _ = check_paper_alert(
        alert["id"],
        bars_override=[_make_bar(base_ms, base_ms + 3_600_000, 101.0, 102.0, 99.5, 100.5)],
    )
    assert updated is not None
    assert updated["status"] == "ACTIVE"
    assert updated["paper_trade_id"] is None
    assert updated["engine_sync_status"].startswith("BLOCKED:")
    assert eng.capital == pytest.approx(1_000_000.0)


def test_legacy_alert_without_flag_stays_grandfathered(isolated_engine):
    eng, store = isolated_engine
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    # Seed a legacy alert missing engine_settle_enabled
    legacy = {
        "id": "legacy0001",
        "symbol": "BTCUSDT",
        "market": "CRYPTO",
        "direction": "LONG",
        "timeframe": "1h",
        "entry": 100.0,
        "original_sl": 95.0,
        "current_sl": 95.0,
        "tp1": 108.0,
        "tp2": 115.0,
        "status": "PENDING",
        "events": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    store["paper_signal_lifecycle:v1"] = {"alerts": [legacy]}
    updated, _ = check_paper_alert(
        "legacy0001",
        bars_override=[
            _make_bar(base_ms, base_ms + 3_600_000, 101.0, 102.0, 99.5, 100.5),
            _make_bar(base_ms + 3_600_000, base_ms + 7_200_000, 100.5, 116.0, 100.0, 115.5),
        ],
    )
    assert updated is not None
    assert updated["status"] == "TP2_HIT"
    assert updated.get("paper_trade_id") is None
    assert eng.capital == pytest.approx(1_000_000.0)
    assert len(eng.trades) == 0


def test_concurrent_recheck_never_double_opens_or_double_closes(isolated_engine):
    eng, _ = isolated_engine
    alert = _track_eth_long(entry=100.0, sl=95.0, tp1=108.0, tp2=115.0)
    base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000
    bars = [
        _make_bar(base_ms, base_ms + 3_600_000, 101.0, 102.0, 99.5, 100.5),
        _make_bar(base_ms + 3_600_000, base_ms + 7_200_000, 100.5, 116.0, 100.0, 115.5),
    ]
    check_paper_alert(alert["id"], bars_override=bars)
    cap_once = eng.capital
    trades_once = len(eng.trades)
    check_paper_alert(alert["id"], bars_override=bars)
    assert eng.capital == pytest.approx(cap_once)
    assert len(eng.trades) == trades_once


def test_manual_close_linked_alert_settles_engine(isolated_engine):
    eng, _ = isolated_engine
    alert = _track_eth_long(trigger_immediately=True)
    assert alert["paper_trade_id"] is not None
    assert len(eng.open_trades) == 1
    closed, msg = manual_close_paper_alert(alert["id"], exit_price=105.0, reason="USER_EXIT")
    assert msg == "OK"
    assert closed is not None and closed["engine_sync_status"] == "SETTLED_CLOSED"
    assert len(eng.open_trades) == 0
    assert eng.capital > 1_000_000.0


def test_session_radar_sizes_from_engine_live_capital_not_settings(isolated_engine, monkeypatch):
    eng, _ = isolated_engine
    eng.capital = 1_000_000.0
    monkeypatch.setattr(cfg, "PAPER_TRADING_CAPITAL", 500_000.0)
    captured_payloads: list[dict] = []

    def _spy_track(payload):
        captured_payloads.append(dict(payload))
        return {"id": "sr_test_1", **payload}

    monkeypatch.setattr("agents.execution.signal_lifecycle.track_paper_signal", _spy_track)
    monkeypatch.setattr("agents.execution.signal_lifecycle.list_paper_alerts", lambda limit=50: {"alerts": []})
    monkeypatch.setattr("agents.execution.signal_lifecycle.count_today_radar_consecutive_losses", lambda: 0)
    monkeypatch.setattr("agents.execution.market_control.is_market_enabled", lambda m: True)

    snapshot = {
        "scanned_at_utc": datetime.now(timezone.utc).isoformat(),
        "risk_gate": {"daily_halt_active": False, "circuit_breaker_active": False, "drawdown_pct": 0.0},
        "top_setups": [
            {
                "market": "CRYPTO",
                "symbol": "ETHUSDT",
                "direction": "LONG",
                "timeframe": "1h",
                "entry": 100.0,
                "sl": 95.0,
                "tp1": 110.0,
                "tp2": 115.0,
                "rr": 2.0,
                "quality_score": 82.0,
                "regime": "TRENDING",
                "data_source": "BINANCE_SPOT",
                "data_source_ts": datetime.now(timezone.utc).isoformat(),
                "session_status": "OPEN",
                "freshness": "LIVE",
                "verdict": "APPROVED_PAPER",
            }
        ],
    }

    dispatch_session_radar_side_effects(
        snapshot,
        auto_track=True,
        send_telegram=False,
    )
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["risk_inr"] == pytest.approx(5_000.0, rel=0.02)
    assert captured_payloads[0]["capital_source"] == "ENGINE_LIVE"
    assert captured_payloads[0]["engine_capital_snapshot_inr"] == pytest.approx(1_000_000.0)


def test_dynamic_sl_tp_hydrates_live_capital_when_omitted(isolated_engine):
    client = TestClient(app)
    res = client.post(
        "/api/risk/dynamic-sl-tp",
        json={
            "symbol": "ETHUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "entry": 100.0,
            "highs": [100.0 + (i % 3) for i in range(40)],
            "lows": [96.0 + (i % 3) for i in range(40)],
            "closes": [98.0 + (i % 3) for i in range(40)],
            "timeframe": "1h",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body.get("capital_source") == "ENGINE_LIVE"
    assert body.get("capital_inr_used") == pytest.approx(1_000_000.0)


def test_paper_desk_exposes_alert_sync_fields(isolated_engine):
    alert = _track_eth_long()
    client = TestClient(app)
    res = client.get("/api/paper/desk")
    assert res.status_code == 200
    body = res.json()
    rows = (body.get("paper_alerts") or {}).get("active") or []
    match = next((r for r in rows if r.get("id") == alert["id"]), None)
    assert match is not None
    assert "paper_trade_id" in match
    assert match.get("engine_sync_status") == "PENDING_ENTRY"
    assert "capital_source" in match


def test_execute_accepts_exact_2x_rr_float_noise_and_rejects_below(isolated_engine):
    eng, _ = isolated_engine
    # BNBUSDT LONG: tick-normalized rr = 1.9999999999999953 (IEEE-754 noise below 2.0)
    t_bnb = eng.execute(
        symbol="BNBUSDT",
        direction="LONG",
        entry=465.50,
        sl=453.59,
        tp=489.32,
        signal_type="DESK_SETUP",
        regime="UNKNOWN",
    )
    assert t_bnb is not None
    # LINKUSDT SHORT: tick-normalized rr = 1.9999999999999971 (IEEE-754 noise below 2.0)
    t_link = eng.execute(
        symbol="LINKUSDT",
        direction="SHORT",
        entry=7.388,
        sl=7.7076,
        tp=6.7488,
        signal_type="DESK_SETUP",
        regime="UNKNOWN",
    )
    assert t_link is not None
    # Genuinely below 2.0 (1.99x) must still be rejected for DESK_SETUP
    t_bad = eng.execute(
        symbol="ETHUSDT",
        direction="LONG",
        entry=100.0,
        sl=90.0,
        tp=119.9,
        signal_type="DESK_SETUP",
        regime="UNKNOWN",
    )
    assert t_bad is None
    assert "below minimum required 2.0" in eng.last_rejection_reason


def test_order_ticket_paper_alert_button_labeled_with_key():
    html = Path("dashboard/index.html").read_text(encoding="utf-8")
    assert "Track Paper Alert (Key)" in html
    assert "Track Paper Alert (No Key)" not in html
