"""
Regression tests for:
1. PaperTradingEngine.sync_from_db() cross-process reload contract, cooldown,
   fingerprint change detection, error fail-safety, and thread safety.
2. TradeOutcomeLogger & PaperTradingEngine._close_trade() pt-{trade.id} epoch
   collision disambiguation vs true duplicate idempotency, ensuring EOD review
   never silently drops today's closed trades.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agents.analytics.feedback_loop import (
    FeedbackAnalyser,
    TradeOutcomeLogger,
    backfill_closed_paper_trades,
    build_canonical_paper_trade_id,
)
from agents.execution.paper_trading import PaperTrade, PaperTradingEngine
from db.connection import SessionLocal, init_db
from db.models import RuntimeState, TradeOutcome
from db.runtime_state import DatabaseStateError, get_runtime_state, set_runtime_state

_IST = timezone(timedelta(hours=5, minutes=30))
_TEST_SYMBOLS = {
    "COLL_RELIANCE",
    "COLL_OLDINFY",
    "COLL_TCS",
    "COLL_HDFCBANK",
    "COLL_WIPRO",
    "COLL_DUP",
    "COLL_BACKFILL_NEW",
    "COLL_BACKFILL_OLD",
    "SYNC_SYM_A",
    "SYNC_SYM_B",
}


@pytest.fixture(autouse=True)
def clean_collision_test_db():
    init_db()
    _cleanup_rows()
    yield
    _cleanup_rows()


def _cleanup_rows() -> None:
    with SessionLocal() as s:
        s.query(TradeOutcome).filter(TradeOutcome.symbol.in_(_TEST_SYMBOLS)).delete(
            synchronize_session=False
        )
        s.query(TradeOutcome).filter(TradeOutcome.trade_id.like("pt-coll-%")).delete(
            synchronize_session=False
        )
        s.query(RuntimeState).filter(
            RuntimeState.state_key.like("test_sync_collision_%")
        ).delete(synchronize_session=False)
        s.commit()


# ── Part 1: PaperTradingEngine.sync_from_db() ────────────────────────────────


def test_sync_from_db_reloads_when_external_worker_updates_state(tmp_path):
    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine_worker = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "worker.json"),
        state_key=state_key,
    )
    t1 = engine_worker.execute(
        symbol="SYNC_SYM_A",
        direction="LONG",
        entry=1000.0,
        sl=980.0,
        tp=1040.0,
        atr=15.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=75.0,
    )
    assert t1 is not None

    # Long-running API worker loads initial snapshot with 1 open trade
    engine_api = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "api.json"),
        state_key=state_key,
    )
    assert len(engine_api.open_trades) == 1
    assert engine_api.capital == pytest.approx(100_000.0)

    # External worker closes t1 for profit and opens t2
    closed_t1 = engine_worker.close_manual(t1.id, 1040.0)
    assert closed_t1 is not None
    t2 = engine_worker.execute(
        symbol="SYNC_SYM_B",
        direction="LONG",
        entry=500.0,
        sl=490.0,
        tp=520.0,
        atr=8.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=72.0,
    )
    assert t2 is not None

    # API worker still stale until sync_from_db runs
    assert len(engine_api.trades) == 1
    assert len(engine_api.open_trades) == 1

    reloaded = engine_api.sync_from_db(min_interval_sec=5.0)
    assert reloaded is True
    assert len(engine_api.trades) == 2
    assert len(engine_api.open_trades) == 1
    assert engine_api.open_trades[0].symbol == "SYNC_SYM_B"
    assert engine_api.capital == pytest.approx(engine_worker.capital)
    assert engine_api.get_stats()["total_trades"] == 1


def test_sync_from_db_respects_cooldown_and_unchanged_noop(monkeypatch, tmp_path):
    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine_worker = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "w2.json"),
        state_key=state_key,
    )
    engine_api = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "a2.json"),
        state_key=state_key,
    )

    # Initial sync sees identical empty state -> False
    assert engine_api.sync_from_db(min_interval_sec=5.0) is False

    # External worker executes a trade
    t1 = engine_worker.execute(
        symbol="SYNC_SYM_A",
        direction="LONG",
        entry=1000.0,
        sl=980.0,
        tp=1040.0,
        atr=15.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=75.0,
    )
    assert t1 is not None

    # Within 5s cooldown, sync_from_db must NOT even call get_runtime_state
    calls = {"count": 0}
    real_get = get_runtime_state

    def _counting_get(key, default=None):
        calls["count"] += 1
        return real_get(key, default)

    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", _counting_get)
    assert engine_api.sync_from_db(min_interval_sec=5.0) is False
    assert calls["count"] == 0
    assert len(engine_api.trades) == 0

    # min_interval_sec <= 0 bypasses cooldown and reloads
    assert engine_api.sync_from_db(min_interval_sec=0.0) is True
    assert calls["count"] == 1
    assert len(engine_api.trades) == 1

    # Immediate repeat with min_interval_sec=0 sees unchanged state -> False
    assert engine_api.sync_from_db(min_interval_sec=0.0) is False
    assert calls["count"] == 2


def test_sync_from_db_detects_in_place_close_with_same_len_and_counter(tmp_path):
    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine_worker = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "w3.json"),
        state_key=state_key,
    )
    t1 = engine_worker.execute(
        symbol="SYNC_SYM_A",
        direction="LONG",
        entry=1000.0,
        sl=980.0,
        tp=1040.0,
        atr=15.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=75.0,
    )
    assert t1 is not None

    engine_api = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "a3.json"),
        state_key=state_key,
    )
    assert len(engine_api.open_trades) == 1

    # Close at breakeven (entry_price == exit_price) so even capital stays ~unchanged,
    # and len(trades) / trade_counter stay identical.
    engine_worker.close_manual(t1.id, 1000.0)
    assert len(engine_worker.trades) == 1
    assert engine_api.sync_from_db(min_interval_sec=0.0) is True
    assert len(engine_api.open_trades) == 0
    assert engine_api.trades[0].status == "CLOSED_MANUAL"


def test_sync_from_db_fail_safe_on_db_error_and_malformed_payload(monkeypatch, tmp_path):
    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "safe.json"),
        state_key=state_key,
    )
    t1 = engine.execute(
        symbol="SYNC_SYM_A",
        direction="LONG",
        entry=1000.0,
        sl=980.0,
        tp=1040.0,
        atr=15.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=75.0,
    )
    assert t1 is not None

    # 1. DatabaseStateError must keep live state intact and return False
    def _failing_get(key, default=None):
        raise DatabaseStateError("Simulated DB blip")

    monkeypatch.setattr("agents.execution.paper_trading.get_runtime_state", _failing_get)
    assert engine.sync_from_db(min_interval_sec=0.0) is False
    assert len(engine.trades) == 1
    assert len(engine.open_trades) == 1
    assert engine.capital == pytest.approx(100_000.0)

    # 2. Empty dict / None / corrupt payload must never wipe live state
    for bad_payload in (None, {}, {"capital": "not-a-number", "trades": "bad"}):
        monkeypatch.setattr(
            "agents.execution.paper_trading.get_runtime_state",
            lambda key, default=None, _p=bad_payload: _p,
        )
        assert engine.sync_from_db(min_interval_sec=0.0) is False
        assert len(engine.trades) == 1
        assert len(engine.open_trades) == 1

    # 3. Recovery: valid external DB state reloads cleanly
    monkeypatch.undo()
    payload = get_runtime_state(state_key)
    payload["capital"] = 101_500.0
    set_runtime_state(state_key, payload)
    assert engine.sync_from_db(min_interval_sec=0.0) is True
    assert engine.capital == pytest.approx(101_500.0)


def test_sync_from_db_thread_safety_under_concurrent_reads_and_syncs(tmp_path):
    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "conc.json"),
        state_key=state_key,
    )
    t1 = engine.execute(
        symbol="SYNC_SYM_A",
        direction="LONG",
        entry=1000.0,
        sl=980.0,
        tp=1040.0,
        atr=15.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=75.0,
    )
    assert t1 is not None

    errors: list[Exception] = []
    stop_flag = threading.Event()

    def _sync_worker():
        i = 0
        while not stop_flag.is_set() and i < 20:
            try:
                engine.sync_from_db(min_interval_sec=0.0)
            except Exception as exc:
                errors.append(exc)
            i += 1

    def _reader_worker():
        while not stop_flag.is_set():
            try:
                stats = engine.get_stats()
                open_list = engine.get_open_trades()
                assert isinstance(stats, dict)
                assert isinstance(open_list, list)
            except Exception as exc:
                errors.append(exc)
                break

    threads = [
        threading.Thread(target=_sync_worker),
        threading.Thread(target=_sync_worker),
        threading.Thread(target=_reader_worker),
        threading.Thread(target=_reader_worker),
    ]
    for th in threads:
        th.start()
    threads[0].join(timeout=5.0)
    threads[1].join(timeout=5.0)
    stop_flag.set()
    threads[2].join(timeout=5.0)
    threads[3].join(timeout=5.0)

    assert not errors


# ── Part 2: pt-{trade.id} Epoch Collision vs True Duplicate Idempotency ──────


def test_close_trade_with_colliding_pt49_in_db_still_logs_and_shows_in_eod_review(tmp_path):
    # Pre-seed an old historical row with trade_id="pt-49" from an earlier epoch
    with SessionLocal() as s:
        s.add(
            TradeOutcome(
                trade_id="pt-49",
                symbol="COLL_OLDINFY",
                direction="LONG",
                signal_type="BREAKOUT",
                regime="TRENDING",
                entry_price=1400.0,
                exit_price=1380.0,
                pnl_pct=-1.43,
                result="LOSS",
                closed_at="2026-10-01T14:30:00+05:30",
                confidence=70.0,
                exit_reason="CLOSED_SL",
                asset_class="EQUITY",
                environment="PAPER_FORWARD",
                entry_time="2026-10-01T10:00:00+05:30",
                exit_time="2026-10-01T14:30:00+05:30",
            )
        )
        s.commit()

    state_key = f"test_sync_collision_{uuid.uuid4().hex[:8]}"
    engine = PaperTradingEngine(
        initial_capital=100_000.0,
        log_file=str(tmp_path / "pt49.json"),
        state_key=state_key,
    )
    # Force trade counter so the newly executed trade receives id=49 (simulating counter divergence)
    engine._trade_counter = 48
    trade = engine.execute(
        symbol="COLL_RELIANCE",
        direction="LONG",
        entry=2500.0,
        sl=2450.0,
        tp=2600.0,
        atr=30.0,
        signal_type="BREAKOUT",
        regime="TRENDING",
        confidence=78.0,
    )
    assert trade is not None
    assert trade.id == 49

    closed = engine.close_manual(49, 2600.0)
    assert closed is not None
    assert closed.status == "CLOSED_MANUAL"

    today_ist = datetime.now(tz=_IST).date().isoformat()
    with SessionLocal() as s:
        old_row = s.query(TradeOutcome).filter(TradeOutcome.trade_id == "pt-49").one()
        assert old_row.symbol == "COLL_OLDINFY"

        new_rows = (
            s.query(TradeOutcome)
            .filter(TradeOutcome.symbol == "COLL_RELIANCE")
            .all()
        )
        assert len(new_rows) == 1
        assert new_rows[0].trade_id != "pt-49"
        assert new_rows[0].trade_id.startswith("pt-49-")
        assert len(new_rows[0].trade_id) <= 128
        assert new_rows[0].environment == "PAPER_FORWARD"
        assert new_rows[0].closed_at.startswith(today_ist)

    review = FeedbackAnalyser().run_daily_eod_review(today_ist)
    assert review["today_trade_count"] >= 1
    assert review["today_win_rate"] is not None


def test_logger_disambiguates_direct_pt_id_epoch_collision_and_keeps_retry_idempotent():
    logger = TradeOutcomeLogger()
    today_ist = datetime.now(tz=_IST).date().isoformat()

    # 1. Seed historical pt-coll-49 (different symbol) and pt-coll-50 (same symbol, old date)
    id_old_49 = logger.log_closed_trade(
        trade_id="pt-coll-49",
        symbol="COLL_TCS",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=3500.0,
        exit_price=3570.0,
        pnl_pct=2.0,
        exit_reason="CLOSED_TP",
        confidence=76.0,
        entry_time="2026-10-15T10:00:00+05:30",
        exit_time="2026-10-15T14:00:00+05:30",
    )
    id_old_50 = logger.log_closed_trade(
        trade_id="pt-coll-50",
        symbol="COLL_WIPRO",
        direction="LONG",
        signal_type="RSI_BOUNCE",
        regime="RANGING",
        entry_price=500.0,
        exit_price=490.0,
        pnl_pct=-2.0,
        exit_reason="CLOSED_SL",
        confidence=72.0,
        entry_time="2026-10-15T10:15:00+05:30",
        exit_time="2026-10-15T12:15:00+05:30",
    )
    assert id_old_49 is not None
    assert id_old_50 is not None

    # 2. Direct call passing colliding pt-coll-49 for a different symbol today
    id_new_49 = logger.log_closed_trade(
        trade_id="pt-coll-49",
        symbol="COLL_HDFCBANK",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=1600.0,
        exit_price=1640.0,
        pnl_pct=2.5,
        exit_reason="CLOSED_TP",
        confidence=80.0,
        entry_time=f"{today_ist}T10:00:00+05:30",
        exit_time=f"{today_ist}T14:30:00+05:30",
    )
    assert id_new_49 is not None
    assert id_new_49 != id_old_49

    # 3. Direct call passing colliding pt-coll-50 for the SAME symbol in a NEW epoch
    id_new_50 = logger.log_closed_trade(
        trade_id="pt-coll-50",
        symbol="COLL_WIPRO",
        direction="LONG",
        signal_type="EMA_CROSS",
        regime="TRENDING",
        entry_price=550.0,
        exit_price=572.0,
        pnl_pct=4.0,
        exit_reason="CLOSED_TP",
        confidence=82.0,
        entry_time=f"{today_ist}T09:45:00+05:30",
        exit_time=f"{today_ist}T15:00:00+05:30",
    )
    assert id_new_50 is not None
    assert id_new_50 != id_old_50

    # 4. Retry of the exact same collided trade must still be idempotent
    id_new_50_retry = logger.log_closed_trade(
        trade_id="pt-coll-50",
        symbol="COLL_WIPRO",
        direction="LONG",
        signal_type="EMA_CROSS",
        regime="TRENDING",
        entry_price=550.0,
        exit_price=572.0,
        pnl_pct=4.0,
        exit_reason="CLOSED_TP",
        confidence=82.0,
        entry_time=f"{today_ist}T09:45:00+05:30",
        exit_time=f"{today_ist}T15:00:00+05:30",
    )
    assert id_new_50_retry == id_new_50

    with SessionLocal() as s:
        wipro_rows = s.query(TradeOutcome).filter(TradeOutcome.symbol == "COLL_WIPRO").all()
        assert len(wipro_rows) == 2
        assert all(len(r.trade_id or "") <= 128 for r in wipro_rows)
        hdfc_rows = s.query(TradeOutcome).filter(TradeOutcome.symbol == "COLL_HDFCBANK").all()
        assert len(hdfc_rows) == 1
        assert hdfc_rows[0].trade_id.startswith("pt-coll-49-")


def test_logger_preserves_true_duplicate_idempotency():
    logger = TradeOutcomeLogger()

    # Exact duplicate with timestamps
    id1 = logger.log_closed_trade(
        trade_id="pt-coll-dup-1",
        symbol="COLL_DUP",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=1200.0,
        exit_price=1230.0,
        pnl_pct=2.5,
        exit_reason="CLOSED_TP",
        confidence=75.0,
        entry_time="2026-12-02T10:00:00+05:30",
        exit_time="2026-12-02T14:00:00+05:30",
    )
    id2 = logger.log_closed_trade(
        trade_id="pt-coll-dup-1",
        symbol="COLL_DUP",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=1200.0,
        exit_price=1230.0,
        pnl_pct=2.5,
        exit_reason="CLOSED_TP",
        confidence=75.0,
        entry_time="2026-12-02T04:30:00+00:00",
        exit_time="2026-12-02T08:30:00+00:00",
    )
    assert id1 is not None
    assert id2 == id1

    # Exact duplicate without timestamps
    id3 = logger.log_closed_trade(
        trade_id="pt-coll-dup-2",
        symbol="COLL_DUP",
        direction="SHORT",
        signal_type="MACD_CROSS",
        regime="HIGH_VOLATILITY",
        entry_price=900.0,
        exit_price=880.0,
        pnl_pct=2.22,
        exit_reason="CLOSED_TP",
        confidence=74.0,
    )
    id4 = logger.log_closed_trade(
        trade_id="pt-coll-dup-2",
        symbol="COLL_DUP",
        direction="SHORT",
        signal_type="MACD_CROSS",
        regime="HIGH_VOLATILITY",
        entry_price=900.0,
        exit_price=880.0,
        pnl_pct=2.22,
        exit_reason="CLOSED_TP",
        confidence=74.0,
    )
    assert id3 is not None
    assert id4 == id3

    with SessionLocal() as s:
        assert s.query(TradeOutcome).filter(TradeOutcome.symbol == "COLL_DUP").count() == 2


def test_backfill_handles_canonical_ids_and_epoch_collisions():
    # 1. Existing canonical row (as written by PaperTradingEngine._close_trade)
    canonical_tid = build_canonical_paper_trade_id(
        trade_pk=8801,
        symbol="COLL_BACKFILL_NEW",
        direction="LONG",
        entry_time="2026-12-02T10:00:00+05:30",
        entry_price=500.0,
    )
    logger = TradeOutcomeLogger()
    existing_canon_id = logger.log_closed_trade(
        trade_id=canonical_tid,
        symbol="COLL_BACKFILL_NEW",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=500.0,
        exit_price=520.0,
        pnl_pct=4.0,
        exit_reason="CLOSED_TP",
        confidence=78.0,
        entry_time="2026-12-02T10:00:00+05:30",
        exit_time="2026-12-02T14:00:00+05:30",
    )
    assert existing_canon_id is not None

    # 2. Existing historical row under legacy pt-8802 for an older symbol
    old_8802_id = logger.log_closed_trade(
        trade_id="pt-8802",
        symbol="COLL_BACKFILL_OLD",
        direction="LONG",
        signal_type="BREAKOUT",
        regime="TRENDING",
        entry_price=300.0,
        exit_price=290.0,
        pnl_pct=-3.33,
        exit_reason="CLOSED_SL",
        confidence=70.0,
        entry_time="2026-10-01T10:00:00+05:30",
        exit_time="2026-10-01T14:00:00+05:30",
    )
    assert old_8802_id is not None

    trades_payload = [
        {
            "id": 8801,
            "symbol": "COLL_BACKFILL_NEW",
            "direction": "LONG",
            "signal_type": "BREAKOUT",
            "regime": "TRENDING",
            "confidence": 78.0,
            "entry_price": 500.0,
            "exit_price": 520.0,
            "pnl_pct": 4.0,
            "status": "CLOSED_TP",
            "entry_time": "2026-12-02T10:00:00+05:30",
            "exit_time": "2026-12-02T14:00:00+05:30",
            "total_pnl": 200.0,
            "quantity": 10.0,
        },
        {
            "id": 8802,
            "symbol": "COLL_BACKFILL_NEW",
            "direction": "SHORT",
            "signal_type": "EMA_CROSS",
            "regime": "TRENDING",
            "confidence": 74.0,
            "entry_price": 600.0,
            "exit_price": 580.0,
            "pnl_pct": 3.33,
            "status": "CLOSED_TP",
            "entry_time": "2026-12-02T11:00:00+05:30",
            "exit_time": "2026-12-02T14:30:00+05:30",
            "total_pnl": 200.0,
            "quantity": 10.0,
        },
    ]

    stats = backfill_closed_paper_trades(trades_payload)
    assert stats["already_exists"] == 1
    assert stats["genuine_forward"] == 1

    # Re-running backfill must now treat both as already_exists
    stats_rerun = backfill_closed_paper_trades(trades_payload)
    assert stats_rerun["already_exists"] == 2
    assert stats_rerun["genuine_forward"] == 0

    with SessionLocal() as s:
        assert s.query(TradeOutcome).filter(TradeOutcome.symbol == "COLL_BACKFILL_NEW").count() == 2
        assert s.query(TradeOutcome).filter(TradeOutcome.symbol == "COLL_BACKFILL_OLD").count() == 1
