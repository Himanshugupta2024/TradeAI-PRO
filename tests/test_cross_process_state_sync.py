"""
Regression tests for cross-process state synchronization between
short-lived GitHub Actions workers and the long-running Render API server.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import api.service as svc
from agents.execution.autonomous_daemon import AutonomousExecutionDaemon
from agents.execution.paper_trading import PaperTradingEngine
from db.connection import SessionLocal
from db.models import AutonomousDecisionRecord, RuntimeState
from db.runtime_state import get_runtime_state, set_runtime_state
from server import app


@pytest.fixture
def isolated_feed_state():
    """Preserve and clean up runtime_state['autonomous_feed:v1'] and test DB records."""
    created_sig_ids: list[str] = []
    prev_feed = get_runtime_state("autonomous_feed:v1")

    yield created_sig_ids

    # Clean up test-inserted AutonomousDecisionRecord rows
    if created_sig_ids:
        with SessionLocal() as s:
            s.query(AutonomousDecisionRecord).filter(
                AutonomousDecisionRecord.signal_id.in_(created_sig_ids)
            ).delete(synchronize_session=False)
            s.commit()

    # Restore or remove autonomous_feed:v1
    if prev_feed is None:
        with SessionLocal() as s:
            s.query(RuntimeState).filter(
                RuntimeState.state_key == "autonomous_feed:v1"
            ).delete(synchronize_session=False)
            s.commit()
    else:
        set_runtime_state("autonomous_feed:v1", prev_feed)


# ── 1. api/service.py: PaperTradingEngine DB sync + throttling + mocks ──────


def test_service_get_engine_syncs_via_sync_from_db_contract_with_ttl(monkeypatch):
    """_get_engine and get_engine_for_account call sync_from_db respecting TTL, and lightweight refresh forces sync."""
    fake_now = [1000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(svc, "_ENGINE_SYNC_TTL_SEC", 5.0)

    calls_default: list[float] = []
    calls_acct: list[float] = []

    class _ContractEngine:
        def __init__(self, sink: list[float]):
            self._sink = sink
            self.capital = 100_000.0
            self.initial_capital = 100_000.0
            self.open_trades = []
            self.trades = []

        def sync_from_db(self, *, min_interval_sec: float = 5.0) -> bool:
            self._sink.append(min_interval_sec)
            return True

        def get_stats(self, current_prices=None):
            return {"capital": self.capital, "total_equity": self.capital, "total_trades": 0, "open_trades": 0}

        def get_open_trades(self):
            return []

    default_eng = _ContractEngine(calls_default)
    acct_eng = _ContractEngine(calls_acct)

    monkeypatch.setattr(svc, "_engine", default_eng)
    monkeypatch.setattr(svc, "_engines", {"default": default_eng, "alice": acct_eng})

    # First call sees uncached sync timestamp -> syncs immediately
    assert svc._get_engine() is default_eng
    assert len(calls_default) == 1
    assert calls_default[0] == 5.0

    # Immediate repeat calls within 5s TTL are throttled (no DB stampede)
    fake_now[0] = 1002.0
    assert svc._get_engine() is default_eng
    assert svc.get_engine_for_account("default") is default_eng
    assert len(calls_default) == 1

    # Isolated account engine also syncs independently and respects TTL
    assert svc.get_engine_for_account("alice") is acct_eng
    assert len(calls_acct) == 1
    fake_now[0] = 1003.0
    assert svc.get_engine_for_account("alice") is acct_eng
    assert len(calls_acct) == 1

    # Advancing past 5s TTL triggers sync again on next access
    fake_now[0] = 1006.0
    assert svc._get_engine() is default_eng
    assert len(calls_default) == 2

    # Lightweight refresh forces immediate sync (min_interval_sec=0.0) for ALL cached engines
    async def _noop_hydrate():
        return True

    monkeypatch.setattr(svc, "_hydrate_signals_cache_from_db", _noop_hydrate)
    fake_now[0] = 1006.5  # Within 5s TTL
    asyncio.run(svc._refresh_lightweight_state_inner())
    assert len(calls_default) == 3
    assert calls_default[-1] == 0.0
    assert len(calls_acct) == 2
    assert calls_acct[-1] == 0.0


def test_service_cross_process_paper_engine_fallback_load_and_endpoints(monkeypatch, tmp_path):
    """Simulate GH Actions writing a new trade to runtime_state while Render holds a stale cached engine."""
    state_key = f"test_pytest_sync_{uuid.uuid4().hex[:8]}"
    fake_now = [2000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(svc, "_ENGINE_SYNC_TTL_SEC", 5.0)

    # Render boots at T=0 with empty PaperTradingEngine
    render_engine = PaperTradingEngine(initial_capital=100_000.0, log_file=None, state_key=state_key)
    assert len(render_engine.open_trades) == 0
    monkeypatch.setattr(svc, "_engine", render_engine)
    monkeypatch.setattr(svc, "_engines", {"default": render_engine})
    svc._mark_engine_synced(render_engine, fake_now[0])

    # External GitHub Actions worker opens a trade against the same DB state_key
    worker_engine = PaperTradingEngine(initial_capital=100_000.0, log_file=None, state_key=state_key)
    trade = worker_engine.execute(
        symbol="RELIANCE",
        direction="LONG",
        entry=2500.0,
        sl=2450.0,
        tp=2600.0,
        atr=20.0,
        signal_type="AUTONOMOUS",
        regime="TRENDING",
    )
    assert trade is not None

    # Before TTL or lightweight refresh, Render still has stale in-memory view;
    # once TTL elapses, /api/stats, /api/portfolio, /api/paper/open, /api/trades, and Broadcaster pick it up.
    fake_now[0] = 2010.0

    # Avoid slow external yfinance lookups in valuation during unit test
    df_rel = pd.DataFrame(
        [
            {
                "open": 2500.0,
                "high": 2530.0,
                "low": 2495.0,
                "close": 2525.0,
                "timestamp": datetime.now(timezone.utc),
            }
        ]
    )
    monkeypatch.setattr(svc, "_market_data", {"RELIANCE": df_rel})

    client = TestClient(app)
    stats_resp = client.get("/api/stats")
    assert stats_resp.status_code == 200
    assert stats_resp.json()["open_trades"] == 1

    open_resp = client.get("/api/paper/open")
    assert open_resp.status_code == 200
    open_trades = open_resp.json()["open_trades"]
    assert len(open_trades) == 1
    assert open_trades[0]["symbol"] == "RELIANCE"

    portfolio_resp = client.get("/api/portfolio")
    assert portfolio_resp.status_code == 200
    assert portfolio_resp.json()["total_open"] == 1

    # Worker now closes the trade in DB and updates capital; lightweight refresh syncs Render immediately
    closed = worker_engine.close_manual(trade_id=trade.id, exit_price=2600.0)
    assert closed is not None

    async def _noop_hydrate():
        return True

    monkeypatch.setattr(svc, "_hydrate_signals_cache_from_db", _noop_hydrate)
    asyncio.run(svc._refresh_lightweight_state_inner())

    trades_resp = client.get("/api/trades")
    assert trades_resp.status_code == 200
    closed_rows = trades_resp.json()["trades"]
    assert len(closed_rows) == 1
    assert closed_rows[0]["status"] == "CLOSED_MANUAL"
    assert len(render_engine.open_trades) == 0
    assert render_engine.capital == pytest.approx(worker_engine.capital, rel=1e-6)

    # Broadcaster payload reflects updated closed trade & capital
    payload = asyncio.run(svc.broadcaster._build_payload())
    assert payload["stats"]["total_trades"] == 1
    assert payload["stats"]["open_trades"] == 0
    assert payload["stats"]["cash_capital"] == pytest.approx(worker_engine.capital, rel=1e-6)


def test_service_sync_handles_stub_engines_and_db_errors_gracefully(monkeypatch):
    """Stub engines without sync_from_db/_load and DB errors during sync must not crash endpoints."""
    class _StubEngine:
        capital = 100_000.0

        def get_stats(self, current_prices=None):
            return {"capital": 100_000.0, "total_equity": 100_000.0, "open_trades": 0}

        def get_open_trades(self):
            return []

    stub = _StubEngine()
    monkeypatch.setattr(svc, "_engine", stub)
    assert svc._get_engine() is stub

    class _BrokenEngine:
        def sync_from_db(self, *, min_interval_sec: float = 5.0) -> bool:
            raise RuntimeError("transient Postgres disconnect")

    broken = _BrokenEngine()
    monkeypatch.setattr(svc, "_engine", broken)
    assert svc._get_engine() is broken


# ── 2. AutonomousExecutionDaemon: record_decision & feed sync ───────────────


def test_daemon_record_decision_preserves_external_worker_entries_and_caps(isolated_feed_state):
    """EOD review on Render must merge with existing DB entries instead of overwriting them."""
    t_morning = "2026-12-02T09:20:00+05:30"
    t_midday_utc = "2026-12-02T06:00:00Z"  # 11:30 IST
    t_afternoon_ist = "2026-12-02T14:15:00+05:30"  # 08:45 UTC

    morning_entry = {
        "id": "dec-morning-boot",
        "timestamp": t_morning,
        "action": "SYSTEM_STANDBY",
        "symbol": "SYSTEM",
        "direction": "NEUTRAL",
        "price": 0.0,
        "reason": "Boot entry",
    }
    set_runtime_state("autonomous_feed:v1", [morning_entry])

    # Render boots and caches morning_entry in RAM
    render_daemon = AutonomousExecutionDaemon()
    assert [e["id"] for e in render_daemon.decision_log] == ["dec-morning-boot"]

    # External GitHub Actions worker writes two intraday decisions during the day
    gh_entry_1 = {
        "id": "sig-RELIANCE-gh-1",
        "timestamp": t_midday_utc,
        "action": "AUTO_ENTER",
        "symbol": "RELIANCE",
        "direction": "LONG",
        "price": 2500.0,
        "reason": "GH Actions entry",
    }
    gh_entry_2 = {
        "id": "sig-TCS-gh-2",
        "timestamp": t_afternoon_ist,
        "action": "SKIPPED",
        "symbol": "TCS",
        "direction": "LONG",
        "price": 3500.0,
        "reason": "GH Actions skip",
    }
    set_runtime_state("autonomous_feed:v1", [gh_entry_2, gh_entry_1, morning_entry])

    # Render runs EOD review at 15:46 IST and records EOD_LEARNING_REVIEW
    eod_entry = render_daemon.record_decision(
        action="EOD_LEARNING_REVIEW",
        symbol="ALL",
        direction="NEUTRAL",
        price=0.0,
        reason="EOD Review completed: 1 trades today",
        pnl_pct=1.25,
    )

    persisted = get_runtime_state("autonomous_feed:v1", [])
    persisted_ids = [item["id"] for item in persisted]
    assert eod_entry["id"] in persisted_ids
    assert "sig-TCS-gh-2" in persisted_ids
    assert "sig-RELIANCE-gh-1" in persisted_ids
    assert "dec-morning-boot" in persisted_ids

    # Must be ordered newest-first across mixed IST (+05:30) and UTC (Z) timestamps
    assert persisted_ids.index(eod_entry["id"]) < persisted_ids.index("sig-TCS-gh-2")
    assert persisted_ids.index("sig-TCS-gh-2") < persisted_ids.index("sig-RELIANCE-gh-1")
    assert persisted_ids.index("sig-RELIANCE-gh-1") < persisted_ids.index("dec-morning-boot")

    # Daemon status and feed reload cleanly in-memory too
    assert render_daemon.get_status()["recent_decisions_count"] == 4
    assert [x["id"] for x in render_daemon.get_decision_feed(10)] == persisted_ids


def test_daemon_record_decision_handles_same_ms_calls_db_failure_and_cap(isolated_feed_state, monkeypatch):
    """Rapid consecutive calls get unique IDs, DB read failures degrade safely, and cap at _max_log_entries."""
    seed = [
        {
            "id": f"ext-{i}",
            "timestamp": (datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc) + timedelta(minutes=i)).isoformat(),
            "action": "NO_TRADE",
            "symbol": "CYCLE",
            "direction": "NEUTRAL",
            "price": 0.0,
            "reason": f"entry {i}",
        }
        for i in range(105)
    ]
    set_runtime_state("autonomous_feed:v1", seed)

    daemon = AutonomousExecutionDaemon()
    assert len(daemon.decision_log) == 100

    # Two rapid back-to-back decisions must not collide on id
    e1 = daemon.record_decision("AUTO_ENTER", "INFY", "LONG", 1500.0, "Trade 1")
    e2 = daemon.record_decision("AUTO_ENTER", "HDFCBANK", "LONG", 1600.0, "Trade 2")
    assert e1["id"] != e2["id"]
    persisted = get_runtime_state("autonomous_feed:v1", [])
    assert len(persisted) == 100
    assert {e1["id"], e2["id"]}.issubset({item["id"] for item in persisted})

    # If pre-write DB read fails, local recording still succeeds without crashing
    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("DB read down")),
    )
    e3 = daemon.record_decision("STOP_LOSS", "INFY", "LONG", 1450.0, "Fallback local write")
    assert e3["action"] == "STOP_LOSS"
    assert any(item["id"] == e3["id"] for item in daemon.decision_log)


def test_daemon_get_decision_feed_reloads_external_but_respects_test_override(isolated_feed_state):
    """External DB updates appear on get_decision_feed/get_status unless caller explicitly reset decision_log."""
    set_runtime_state("autonomous_feed:v1", [])

    live_daemon = AutonomousExecutionDaemon()
    assert live_daemon.get_decision_feed(10) == []

    # External worker writes to runtime_state
    ext = {
        "id": "ext-live-1",
        "timestamp": "2026-12-02T11:00:00Z",
        "action": "AUTO_ENTER",
        "symbol": "SBIN",
        "direction": "LONG",
        "price": 800.0,
        "reason": "External entry",
    }
    set_runtime_state("autonomous_feed:v1", [ext])

    assert [x["id"] for x in live_daemon.get_decision_feed(10)] == ["ext-live-1"]
    assert live_daemon.get_status()["recent_decisions_count"] == 1

    # Unit-test isolation: explicit d.decision_log = [] stays isolated in-memory
    isolated_daemon = AutonomousExecutionDaemon()
    isolated_daemon.decision_log = []
    local_e = isolated_daemon.record_decision("AUTO_ENTER", "TCS", "LONG", 3500.0, "Local unit test")
    assert [x["id"] for x in isolated_daemon.get_decision_feed(10)] == [local_e["id"]]
    # Yet DB still preserved ext-live-1 alongside local_e!
    db_ids = {x["id"] for x in get_runtime_state("autonomous_feed:v1", [])}
    assert {"ext-live-1", local_e["id"]}.issubset(db_ids)


# ── 3. api/routers/admin.py: get_autonomous_feed() merges runtime_state + DB ─


def test_api_autonomous_feed_merges_stale_runtime_state_with_db_records(isolated_feed_state):
    """Entries in AutonomousDecisionRecord must appear even when autonomous_feed:v1 is stale."""
    sig_enter = f"sig-merge-enter-{uuid.uuid4().hex[:6]}"
    sig_skip = f"sig-merge-skip-{uuid.uuid4().hex[:6]}"
    sig_shared = f"sig-merge-shared-{uuid.uuid4().hex[:6]}"
    isolated_feed_state.extend([sig_enter, sig_skip, sig_shared])

    base_utc = datetime.now(timezone.utc) + timedelta(hours=1)
    base_naive = base_utc.replace(tzinfo=None)

    # Stale autonomous_feed:v1 only has consecutive MARKET_CLOSED entries + sig_shared (missing sig_enter & sig_skip)
    stale_runtime_feed = [
        {
            "id": "mc-stale-2",
            "timestamp": (base_utc + timedelta(minutes=10)).isoformat(),
            "action": "MARKET_CLOSED",
            "symbol": "NSE",
            "direction": "NEUTRAL",
            "price": 0.0,
            "reason": "Pre-market closed",
        },
        {
            "id": "mc-stale-1",
            "timestamp": (base_utc + timedelta(minutes=5)).isoformat(),
            "action": "MARKET_CLOSED",
            "symbol": "NSE",
            "direction": "NEUTRAL",
            "price": 0.0,
            "reason": "Overnight closed",
        },
        {
            "id": sig_shared,
            "timestamp": (base_utc + timedelta(minutes=20)).isoformat(),
            "action": "AUTO_ENTER",
            "symbol": "INFY",
            "direction": "LONG",
            "price": 1500.0,
            "pnl_pct": 1.5,
            "reason": "Shared entry",
        },
    ]
    set_runtime_state("autonomous_feed:v1", stale_runtime_feed)

    # AutonomousDecisionRecord has sig_shared + newer sig_enter + sig_skip missing from runtime_state
    with SessionLocal() as s:
        s.add_all([
            AutonomousDecisionRecord(
                signal_id=sig_shared,
                run_id="run-shared",
                timestamp=base_naive + timedelta(minutes=20),
                symbol="INFY",
                action="AUTO_ENTER",
                direction="LONG",
                entry_price=1500.0,
                quality_score=78.0,
                confluence_score=72.0,
                risk_reward=2.1,
                market_regime="TRENDING",
                source_freshness="LIVE",
                reason="Shared entry",
                meta_json=json.dumps({"posture": "OPEN"}),
            ),
            AutonomousDecisionRecord(
                signal_id=sig_enter,
                run_id="run-gh-2",
                timestamp=base_naive + timedelta(minutes=30),
                symbol="RELIANCE",
                action="AUTO_ENTER",
                direction="LONG",
                entry_price=2500.0,
                quality_score=84.0,
                confluence_score=79.0,
                risk_reward=2.5,
                market_regime="TRENDING",
                source_freshness="LIVE",
                reason="Cross-process DB entry",
                meta_json=json.dumps({"posture": "OPEN"}),
            ),
            AutonomousDecisionRecord(
                signal_id=sig_skip,
                run_id="run-gh-3",
                timestamp=base_naive + timedelta(minutes=45),
                symbol="TCS",
                action="SKIPPED",
                direction="LONG",
                entry_price=3500.0,
                reason="MAX_POSITIONS_SLOT_RANKED",
            ),
        ])
        s.commit()

    client = TestClient(app)
    resp = client.get("/api/autonomous/feed?limit=50")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True

    feed = body["feed"]
    ids = [item["id"] for item in feed]

    # Missing DB entries surfaced and ordered newest-first
    assert sig_skip in ids
    assert sig_enter in ids
    assert ids.count(sig_shared) == 1
    assert ids.index(sig_skip) < ids.index(sig_enter) < ids.index(sig_shared)

    # Merged shared entry preserves metadata from both sources
    shared_item = next(item for item in feed if item["id"] == sig_shared)
    assert shared_item.get("pnl_pct") == 1.5
    assert shared_item.get("meta", {}).get("posture") == "OPEN"

    # Consecutive MARKET_CLOSED entries remain collapsed into one
    mc_items = [item for item in feed if item["id"] in ("mc-stale-1", "mc-stale-2")]
    assert len(mc_items) == 1
    assert mc_items[0]["id"] == "mc-stale-2"


def test_api_autonomous_feed_respects_100_item_cap_across_merged_sources(isolated_feed_state):
    """Merged autonomous feed enforces 100-item upper bound even when >100 items exist across sources."""
    base_utc = datetime.now(timezone.utc) + timedelta(hours=1)
    base_naive = base_utc.replace(tzinfo=None)

    runtime_items = [
        {
            "id": f"rt-{i}",
            "timestamp": (base_utc + timedelta(minutes=i)).isoformat(),
            "action": "NO_TRADE",
            "symbol": "CYCLE",
            "direction": "NEUTRAL",
            "price": 0.0,
            "reason": f"rt {i}",
        }
        for i in range(70)
    ]
    set_runtime_state("autonomous_feed:v1", runtime_items)

    db_sigs = []
    with SessionLocal() as s:
        for i in range(60):
            sig_id = f"db-cap-{i}-{uuid.uuid4().hex[:4]}"
            db_sigs.append(sig_id)
            s.add(
                AutonomousDecisionRecord(
                    signal_id=sig_id,
                    run_id="run-cap",
                    timestamp=base_naive + timedelta(hours=2, minutes=i),
                    symbol="INFY",
                    action="SKIPPED",
                    direction="LONG",
                    entry_price=1500.0,
                    reason=f"db {i}",
                )
            )
        s.commit()
    isolated_feed_state.extend(db_sigs)

    client = TestClient(app)
    resp = client.get("/api/autonomous/feed?limit=150")
    assert resp.status_code == 200
    feed = resp.json()["feed"]
    assert len(feed) == 100
    # Newest DB record (base + 2h59m) should be at the top
    assert feed[0]["id"] == db_sigs[-1]


def test_api_autonomous_feed_degrades_gracefully_when_runtime_state_read_fails(
    isolated_feed_state, monkeypatch
):
    """If runtime_state read raises, /api/autonomous/feed still returns AutonomousDecisionRecord entries."""
    sig_only_db = f"sig-db-only-{uuid.uuid4().hex[:6]}"
    isolated_feed_state.append(sig_only_db)
    future_naive = (datetime.now(timezone.utc) + timedelta(hours=4)).replace(tzinfo=None)

    with SessionLocal() as s:
        s.add(
            AutonomousDecisionRecord(
                signal_id=sig_only_db,
                run_id="run-resilient",
                timestamp=future_naive,
                symbol="HDFCBANK",
                action="AUTO_ENTER",
                direction="LONG",
                entry_price=1650.0,
                quality_score=80.0,
                confluence_score=74.0,
                reason="DB fallback test",
            )
        )
        s.commit()

    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("runtime_state unavailable")),
    )

    client = TestClient(app)
    resp = client.get("/api/autonomous/feed?limit=25")
    assert resp.status_code == 200
    feed = resp.json()["feed"]
    assert any(item["id"] == sig_only_db for item in feed)
