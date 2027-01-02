"""Phase 5, 6 & 7 offline tests: lifecycle state machine & metadata persistence,
Session Radar analytics (sample tier, unreliable exclusion, rejection attribution, walk-forward),
distributed lock contention, audit ring buffer, Telegram retry queue, and new API endpoints."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agents.execution import signal_lifecycle as sl_mod
from agents.market_intelligence import session_radar as sr
from agents.market_intelligence.session_radar_analytics import build_session_radar_analytics
from agents.notifications import telegram_alerts as tg
from config import settings
from server import app


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    mem: dict = {}
    sl_mod.reset_lifecycle_memory()
    sr.reset_session_radar_state()
    monkeypatch.setattr(sl_mod, "get_runtime_state", lambda k, default=None: mem.get(k, default))
    monkeypatch.setattr(sl_mod, "set_runtime_state", lambda k, v: mem.__setitem__(k, v))
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: mem.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: mem.__setitem__(k, v))
    monkeypatch.setattr(tg, "send_lifecycle_event_batch", lambda *a, **kw: 0)
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    yield mem


def test_phase5_state_machine_and_metadata_persistence(monkeypatch):
    assert sl_mod.is_valid_status_transition("PENDING", "ACTIVE") is True
    assert sl_mod.is_valid_status_transition("PENDING", "EXPIRED") is True
    assert sl_mod.is_valid_status_transition("ACTIVE", "TP1_HIT") is True
    assert sl_mod.is_valid_status_transition("TP1_HIT", "BE_TRAIL_EXIT") is True
    assert sl_mod.is_valid_status_transition("SL_HIT", "ACTIVE") is False
    assert sl_mod.is_valid_status_transition("TP2_HIT", "PENDING") is False
    assert sl_mod.is_valid_status_transition("EXPIRED", "ACTIVE") is False

    monkeypatch.setattr(settings, "SESSION_RADAR_REALISTIC_FILLS", True)
    al = sl_mod.track_paper_signal({
        "symbol": "ETHUSDT", "market": "CRYPTO", "direction": "LONG", "timeframe": "1h",
        "entry": 2000.0, "sl": 1940.0, "tp1": 2120.0, "tp2": 2180.0,
        "strategy_variant": "SESSION_RADAR", "strategy_version": "sr-v2.0",
        "session_status": "PEAK", "regime_at_entry": "TRENDING",
        "risk_pct": 0.5, "suggested_qty": 0.0833, "risk_inr": 500.0,
    })
    assert al["strategy_version"] == "sr-v2.0"
    assert al["session_status"] == "PEAK"
    assert al["regime_at_entry"] == "TRENDING"
    assert al["risk_pct"] == 0.5
    assert al["risk_inr"] == 500.0
    assert al["realistic_fills_enabled"] is True
    assert al["spread_bps"] is not None


def test_phase6_analytics_small_sample_honesty_unreliable_exclusion_and_walk_forward():
    def _al(i: int, pts: float, mkt: str = "CRYPTO", reliable: bool = True, reg: str = "TRENDING"):
        return {
            "id": f"r-{i}", "strategy_variant": "SESSION_RADAR", "strategy_version": "sr-v2.0",
            "market": mkt, "timeframe": "1h", "session_status": "PEAK", "regime_at_entry": reg,
            "status": "TP2_HIT" if pts > 0 else "SL_HIT",
            "entry": 100.0, "original_sl": 95.0, "current_sl": 95.0,
            "points_booked": pts, "cost_r": 0.1, "full_cost_r": 0.15,
            "result_reliable": reliable,
            "created_at": (datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=i)).isoformat(),
        }

    # Small sample (<30) + 1 unreliable legacy record
    small = [
        _al(1, 10.0, "CRYPTO"),
        _al(2, -5.0, "FOREX"),
        _al(3, -5.0, "COMMODITY", reliable=False),
    ]
    rep = build_session_radar_analytics(
        small,
        audit_entries=[{"blocker_counts": {"COST_R_EXCEEDS_MAX": 4, "MTF_HARD_CONFLICT": 2}}],
    )
    assert rep["score_is_calibrated_probability"] is False
    assert rep["excluded_unreliable_legacy_count"] == 1
    assert rep["overall"]["trades"] == 2
    assert rep["overall"]["sample_tier"] == "INSUFFICIENT_SAMPLE"
    assert rep["walk_forward"]["status"] == "INSUFFICIENT_SAMPLE"
    assert rep["top_blockers"][0] == {"reason": "COST_R_EXCEEDS_MAX", "count": 4}
    assert set(rep["by_market"].keys()) == {"CRYPTO", "FOREX"}

    # >=30 closed trades unlocks honest chronological 70/30 walk-forward split
    big = [_al(i, 10.0 if i % 2 == 0 else -5.0) for i in range(34)]
    rep_big = build_session_radar_analytics(big)
    assert rep_big["walk_forward"]["status"] == "OK"
    assert rep_big["walk_forward"]["in_sample"]["trades"] == 23
    assert rep_big["walk_forward"]["out_of_sample"]["trades"] == 11


def test_phase7_distributed_lock_contention_audit_cap_and_tg_retry(monkeypatch):
    class _BusyLock:
        def acquire(self, *a, **kw):
            return False

        def get_lock_info(self, _job):
            return {"is_active": True, "run_id": "other-worker"}

        def release(self, *a, **kw):
            return True

    res_busy = sr.run_session_radar_scan(
        dt_utc=datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc),
        focus_state={"active_focus": "crypto", "crypto_enabled": True},
        lock_manager=_BusyLock(),
        ignore_cooldown=True,
    )
    assert res_busy["throttled"] is True
    assert res_busy["skipped_reason"] == "lock_held"
    assert sr.get_scanner_health()["lock_contested_count"] == 1

    # Audit ring buffer & health update on successful scan
    class _OkLock:
        def __init__(self):
            self.released = 0

        def acquire(self, *a, **kw):
            return True

        def get_lock_info(self, _job):
            return None

        def release(self, *a, **kw):
            self.released += 1
            return True

    ok_lock = _OkLock()
    res_ok = sr.run_session_radar_scan(
        dt_utc=datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc),
        focus_state={"active_focus": "crypto", "crypto_enabled": True},
        crypto_provider=lambda _rs: {"setups": []},
        lock_manager=ok_lock,
        trigger="cron",
        ignore_cooldown=True,
    )
    assert ok_lock.released == 1
    assert res_ok["run_id"].startswith("sr-")
    assert len(sr.get_scan_audit_trail()) == 1
    assert sr.get_scanner_health()["last_success_utc"] is not None

    # Bounded Telegram retry queue: transient fail -> enqueue -> due retry succeeds -> cleared
    sr.enqueue_tg_retry(
        [{"market": "CRYPTO", "symbol": "BTCUSDT", "direction": "LONG", "scanned_at_utc": "2026-12-30T14:00:00Z"}],
        error="timeout",
    )
    assert sr.get_scanner_health()["tg_retry_queue_depth"] == 1
    # Before backoff due -> not attempted
    r_early = sr.drain_tg_retry_queue(
        now_utc=datetime.now(timezone.utc),
        send_fn=lambda *a, **kw: {"sent": 1, "errors": []},
    )
    assert r_early["attempted"] == 0 and r_early["remaining"] == 1
    # After 65s -> attempted & cleared
    r_due = sr.drain_tg_retry_queue(
        now_utc=datetime.now(timezone.utc) + timedelta(seconds=65),
        send_fn=lambda *a, **kw: {"sent": 1, "errors": []},
    )
    assert r_due["attempted"] == 1 and r_due["sent"] == 1 and r_due["remaining"] == 0


def test_phase7_fastapi_health_and_analytics_endpoints_private_no_store():
    client = TestClient(app)
    for path in ("/api/session-radar", "/api/session-radar/health", "/api/session-radar/analytics"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "no-store" in resp.headers.get("cache-control", "")
    assert "scanner_health" in client.get("/api/session-radar").json()
    assert client.get("/api/session-radar/analytics").json()["score_is_calibrated_probability"] is False
