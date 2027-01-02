"""Stop-loss enforcement: gap-aware fills and missed-bar reconciliation.

Regression cover for the INDUSINDBK short that blew through its stop and stayed
OPEN because the refresh loop never evaluated the bar that breached it.
"""

import os
import tempfile

import pandas as pd
import pytest

from agents.execution.paper_trading import PaperTradingEngine


def _engine():
    tf = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
    tf.close()
    return PaperTradingEngine(initial_capital=100_000, log_file=tf.name), tf.name


class TestBarConstruction:
    """fetch_ohlcv returns a RangeIndex plus a `timestamp` column."""

    def _frame(self):
        return pd.DataFrame(
            {
                "timestamp": ["2026-11-05 00:00:00", "2026-11-06 00:00:00"],
                "open": [858.0, 905.0],
                "high": [865.0, 915.0],
                "low": [850.0, 900.0],
                "close": [860.0, 910.25],
                "volume": [1000, 2000],
            }
        )

    def test_uses_timestamp_column_not_row_index(self):
        from agents.execution.reconcile_bars import bars_from_frame

        bars = bars_from_frame(self._frame())
        assert len(bars) == 2
        assert bars[0]["timestamp"].startswith("2026-11-05")
        assert bars[-1]["timestamp"].startswith("2026-11-06")
        # The failure mode: row numbers ending up as timestamps.
        assert all(not b["timestamp"].isdigit() for b in bars)

    def test_rejects_frame_without_any_timestamps(self):
        from agents.execution.reconcile_bars import bars_from_frame

        frame = self._frame().drop(columns=["timestamp"])
        assert bars_from_frame(frame) == []

    def test_empty_frame(self):
        from agents.execution.reconcile_bars import bars_from_frame

        assert bars_from_frame(pd.DataFrame()) == []
        assert bars_from_frame(None) == []


class TestGapAwareFills:
    def test_short_stop_gap_fills_at_open(self):
        engine, path = _engine()
        try:
            engine.execute("GAPSHORT", "SHORT", 100.0, 105.0, 89.0)
            closed = engine.update_prices(
                {"GAPSHORT": {"open": 110.0, "high": 112.0, "low": 108.0, "close": 111.0}}
            )
            assert len(closed) == 1
            assert closed[0].status == "CLOSED_SL"
            # Filled at the open, not the untouched stop.
            assert closed[0].exit_price == pytest.approx(110.0)
        finally:
            os.unlink(path)

    def test_short_stop_without_gap_fills_at_stop(self):
        engine, path = _engine()
        try:
            engine.execute("SHORT2", "SHORT", 100.0, 105.0, 89.0)
            closed = engine.update_prices(
                {"SHORT2": {"open": 101.0, "high": 106.0, "low": 99.0, "close": 104.0}}
            )
            assert len(closed) == 1
            assert closed[0].exit_price == pytest.approx(105.0)
        finally:
            os.unlink(path)

    def test_long_stop_gap_fills_at_open(self):
        engine, path = _engine()
        try:
            engine.execute("GAPLONG", "LONG", 100.0, 95.0, 111.0)
            closed = engine.update_prices(
                {"GAPLONG": {"open": 90.0, "high": 91.0, "low": 89.0, "close": 90.5}}
            )
            assert len(closed) == 1
            assert closed[0].exit_price == pytest.approx(90.0)
        finally:
            os.unlink(path)

    def test_missing_open_keeps_stop_price(self):
        engine, path = _engine()
        try:
            engine.execute("NOOPEN", "SHORT", 100.0, 105.0, 89.0)
            closed = engine.update_prices({"NOOPEN": {"high": 106.0, "low": 99.0, "close": 104.0}})
            assert len(closed) == 1
            assert closed[0].exit_price == pytest.approx(105.0)
        finally:
            os.unlink(path)


class TestReconciliation:
    def test_replays_missed_bars_and_closes_on_breach(self):
        engine, path = _engine()
        try:
            trade = engine.execute("INDUSINDBK", "SHORT", 856.75, 872.61, 645.085)
            assert trade is not None and trade.status == "OPEN"
            # Opened Thu 05 Nov, as it was live; bars after entry are eligible.
            trade.entry_time = "2026-11-05T10:25:08+05:30"

            bars = [
                # Bar the loop did evaluate: no breach.
                {"timestamp": "2026-11-05T15:30:00+05:30", "open": 858.0, "high": 865.0, "low": 850.0, "close": 860.0},
                # Bar that arrived while the process was down: gapped through the stop.
                {"timestamp": "2026-11-06T15:30:00+05:30", "open": 905.0, "high": 915.0, "low": 900.0, "close": 910.25},
            ]
            closed = engine.reconcile_open_trades({"INDUSINDBK": bars})

            assert len(closed) == 1, "position sitting past its stop must be closed"
            assert closed[0].status == "CLOSED_SL"
            assert closed[0].exit_price == pytest.approx(905.0), "must fill at the gapped open"
            assert closed[0].exit_time == "2026-11-06T15:30:00+05:30", "exit must be stamped with the breaching bar"
            assert closed[0].pnl < 0
            assert engine.open_trades == []
        finally:
            os.unlink(path)

    def test_last_checked_advances_and_second_pass_is_noop(self):
        engine, path = _engine()
        try:
            trade = engine.execute("NOWHERE", "SHORT", 100.0, 105.0, 89.0)
            trade.entry_time = "2026-11-04T10:25:00+05:30"
            bars = [
                {"timestamp": "2026-11-05T15:30:00+05:30", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
                {"timestamp": "2026-11-06T15:30:00+05:30", "open": 101.0, "high": 102.0, "low": 100.0, "close": 101.0},
            ]
            assert engine.reconcile_open_trades({"NOWHERE": bars}) == []
            open_trade = engine.open_trades[0]
            assert open_trade.last_checked_bar_ts == "2026-11-06T15:30:00+05:30"

            # Replaying the same bars closes nothing.
            assert engine.reconcile_open_trades({"NOWHERE": bars}) == []
            assert len(engine.open_trades) == 1
        finally:
            os.unlink(path)

    def test_reconciles_naive_daily_bar_after_entry(self):
        engine, path = _engine()
        try:
            trade = engine.execute("NAIVE", "SHORT", 100.0, 105.0, 89.0)
            trade.entry_time = "2026-11-05T10:25:08.238963+05:30"
            bars = [
                {"timestamp": "2026-11-06 00:00:00", "open": 106.0, "high": 108.0, "low": 105.0, "close": 107.0}
            ]
            closed = engine.reconcile_open_trades({"NAIVE": bars})
            assert len(closed) == 1, "naive daily bar must not be dropped by format mismatch"
            assert closed[0].exit_price == pytest.approx(106.0)
        finally:
            os.unlink(path)

    def test_bar_before_entry_is_ignored(self):
        engine, path = _engine()
        try:
            trade = engine.execute("PREENTRY", "SHORT", 100.0, 105.0, 89.0)
            trade.entry_time = "2026-11-06T09:00:00+05:30"
            bars = [
                # Before entry — must never close a trade that did not exist yet.
                {"timestamp": "2026-11-05T15:30:00+05:30", "open": 120.0, "high": 130.0, "low": 119.0, "close": 125.0}
            ]
            assert engine.reconcile_open_trades({"PREENTRY": bars}) == []
            assert len(engine.open_trades) == 1
        finally:
            os.unlink(path)

    def test_reconcile_refuses_without_anchor(self):
        engine, path = _engine()
        try:
            trade = engine.execute("NOANCHOR", "SHORT", 100.0, 105.0, 89.0)
            trade.entry_time = ""  # no trustworthy lower bound
            bars = [
                {"timestamp": "2026-09-01T00:00:00+05:30", "open": 120.0, "high": 130.0, "low": 119.0, "close": 125.0}
            ]
            # Unanchored replay used to close at prices from months before entry.
            assert engine.reconcile_open_trades({"NOANCHOR": bars}) == []
            assert len(engine.open_trades) == 1
        finally:
            os.unlink(path)

    def test_reconcile_skips_unknown_symbol(self):
        engine, path = _engine()
        try:
            engine.execute("MISSING", "SHORT", 100.0, 105.0, 89.0)
            assert engine.reconcile_open_trades({"OTHER": []}) == []
            assert len(engine.open_trades) == 1
        finally:
            os.unlink(path)

    def test_reconcile_ignores_malformed_bars(self):
        engine, path = _engine()
        try:
            engine.execute("JUNK", "SHORT", 100.0, 105.0, 89.0)
            engine.open_trades[0].entry_time = "2026-11-04T10:25:00+05:30"
            bars = [
                {"timestamp": "2026-11-05T15:30:00+05:30", "open": None, "high": None, "low": None, "close": None},
                {"timestamp": "2026-11-06T15:30:00+05:30", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
            ]
            assert engine.reconcile_open_trades({"JUNK": bars}) == []
            assert len(engine.open_trades) == 1
        finally:
            os.unlink(path)


def test_paper_engine_blocks_inverted_geometry_and_quarantines_legacy(monkeypatch):
    """execute() rejects inverted SL/TP at entry and _load_from_payload quarantines corrupt legacy rows."""
    import uuid
    from agents.execution.paper_trading import PaperTradingEngine, validate_trade_geometry

    ok_l, _ = validate_trade_geometry("LONG", 1266.10, 1291.33, 1320.0)
    assert ok_l is False
    ok_s, _ = validate_trade_geometry("SHORT", 2265.96, 2263.14, 2200.0)
    assert ok_s is False

    engine = PaperTradingEngine(state_key=f"test_geom_{uuid.uuid4().hex[:8]}", log_file=None)
    engine.trades = []
    engine.open_trades = []
    engine.capital = 100000.0
    engine.initial_capital = 100000.0

    # Inverted LONG SL (sl > entry) must be blocked
    res_l = engine.execute(symbol="RELIANCE", direction="LONG", entry=1266.10, sl=1291.33, tp=1340.0, atr=10.0)
    assert res_l is None
    assert "GEOMETRY" in (engine.last_rejection_reason or "").upper() or "INVALID" in (engine.last_rejection_reason or "").upper()

    # Inverted SHORT SL (sl < entry) must be blocked
    res_s = engine.execute(symbol="SBIN", direction="SHORT", entry=840.0, sl=830.0, tp=800.0, atr=10.0)
    assert res_s is None

    # Legacy payload hydration must quarantine corrupt rows and keep them out of get_stats()
    payload = {
        "capital": 100000.0,
        "initial_capital": 100000.0,
        "trades": [
            {
                "id": 30,
                "symbol": "RELIANCE",
                "direction": "LONG",
                "entry_price": 1266.10,
                "stop_loss": 1291.33,
                "target": 1286.77,
                "stop_raw": 0.0,
                "status": "CLOSED_SL",
                "exit_price": 1260.0,
                "exit_time": "2026-11-05T15:00:00+05:30",
                "total_pnl": -500.0,
            },
            {
                "id": 34,
                "symbol": "INDUSINDBK",
                "direction": "SHORT",
                "entry_price": 856.75,
                "stop_loss": 872.61,
                "target": 645.0,
                "stop_raw": 0.0,
                "status": "CLOSED_SL",
                "exit_price": 907.85,
                "exit_time": "2026-11-06T00:00:00",
                "total_pnl": -1500.0,
            },
        ],
    }
    engine._load_from_payload(payload)
    assert all(t.data_quality == "LEGACY_EXCLUDED" for t in engine.trades)
    assert engine.get_stats()["total_trades"] == 0


def test_reconcile_open_trades_books_partial_tp1_and_labels_trail_exit(tmp_path, monkeypatch):
    """Startup replay must mirror live partial TP1 booking and label trailed stops honestly."""
    from agents.execution import paper_trading as pt_mod
    from agents.execution import dynamic_sl_tp as _dsl

    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    monkeypatch.setattr(pt_mod, "set_runtime_state", lambda *a, **kw: None)
    monkeypatch.setattr(pt_mod, "get_runtime_state", lambda *a, **kw: None)
    eng = PaperTradingEngine(initial_capital=100_000.0, log_file=str(tmp_path / "rec_tp1.json"))
    eng.trades = []
    eng.open_trades = []
    eng.capital = 100_000.0
    eng.initial_capital = 100_000.0

    trade = eng.execute("BTC/USDT", "LONG", 50_000.0, 49_000.0, 54_000.0, atr=500.0)
    assert trade is not None
    trade.entry_time = "2026-12-30T10:00:00+00:00"
    trade.partial_target = 52_000.0
    trade.quantity = 2.0
    trade.initial_quantity = 2.0
    trade.quote_currency = "USDT"
    trade.fx_rate_entry = 84.0
    orig_qty = trade.quantity

    bars = [
        # Bar 1: hits partial TP1 (52,000), does not hit SL (49,000) or final TP (54,000)
        {"timestamp": "2026-12-30T10:01:00+00:00", "open": 51_500.0, "high": 52_200.0, "low": 51_400.0, "close": 52_100.0},
        # Bar 2: pulls back to raised stop (at/above entry -> CLOSED_TRAIL, NOT CLOSED_SL!)
        {"timestamp": "2026-12-30T10:02:00+00:00", "open": 51_900.0, "high": 51_950.0, "low": 49_900.0, "close": 50_100.0},
    ]
    closed = eng.reconcile_open_trades({"BTC/USDT": bars})
    assert len(closed) == 1
    assert closed[0].partial_taken is True
    assert closed[0].partial_closed_qty > 0
    assert closed[0].partial_closed_qty < orig_qty
    assert closed[0].status == "CLOSED_TRAIL"


def test_fetch_crypto_completed_bars_paginates_and_dedupes(monkeypatch):
    """Forward start_ms pagination merges pages, deduplicates open_ms, and skips forming bars."""
    import time
    from agents.execution.paper_trading import fetch_crypto_completed_bars
    import agents.data_ingestion.binance_http as bn_http

    now_ms = int(time.time() * 1000)
    t0 = now_ms - 2000 * 1000
    calls = []

    def _fake_fetch(path, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            # 1000 rows forces second page; include overlapping boundary row on page 2
            return [
                [t0 + i * 1000, "100", "101", "99", "100.5", "10", t0 + i * 1000 + 999]
                for i in range(1000)
            ]
        return [
            # Duplicate last row from page 1
            [t0 + 999 * 1000, "100", "101", "99", "100.5", "10", t0 + 999 * 1000 + 999],
            # Completed newer bar
            [t0 + 1000 * 1000, "101", "102", "100", "101.5", "12", t0 + 1000 * 1000 + 999],
            # Still-forming future-close bar (must be dropped!)
            [now_ms, "102", "103", "101", "102.5", "5", now_ms + 60_000],
        ]

    monkeypatch.setattr(bn_http, "fetch_binance_spot_json", _fake_fetch)
    bars = fetch_crypto_completed_bars("BTC/USDT", "1m", limit=1000, start_ms=t0, max_pages=3)
    assert len(calls) == 2
    assert "interval=1m" in calls[0] and f"startTime={t0}" in calls[0]
    assert len(bars) == 1001  # 1000 + 1 deduped, forming bar dropped
    assert bars[0]["open"] == 100.0
    assert bars[-1]["close"] == 101.5


@pytest.mark.asyncio
async def test_startup_reconcile_replays_forex_and_closes_stale_tp_hit(monkeypatch):
    """Startup/cron reconciliation must fetch completed 1h FX bars (not skip FOREX) and close hit targets."""
    import api.service as svc
    import agents.execution.signal_lifecycle as sl_mod
    from datetime import datetime, timezone

    t_pre = int(datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
    t_tp = int(datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)

    class _FakeTrade:
        id = 52
        symbol = "GBP/USD"
        direction = "SHORT"
        entry_time = "2026-12-05T18:50:18+05:30"
        last_checked_bar_ts = ""
        entry_price = 1.2988
        stop_loss = 1.3026
        target = 1.2930

    reconciled: dict = {}

    class _FakeEngine:
        open_trades = [_FakeTrade()]

        def reconcile_open_trades(self, bars_by_symbol):
            reconciled.update(bars_by_symbol)
            return []

    fetch_calls = []

    def _fake_fx_fetch(symbol, timeframe="1h", market="FOREX", *, limit=100, source=None):
        fetch_calls.append((symbol, timeframe, market, limit))
        return [
            {"open_ms": t_pre, "open": 1.3000, "high": 1.3050, "low": 1.2980, "close": 1.2990},
            {"open_ms": t_tp, "open": 1.2945, "high": 1.2950, "low": 1.2915, "close": 1.2920},
        ]

    monkeypatch.setattr(svc, "_get_engine", lambda: _FakeEngine())
    monkeypatch.setattr(sl_mod, "fetch_market_completed_bars_for_replay", _fake_fx_fetch)
    await svc._reconcile_open_positions_on_startup()

    assert fetch_calls == [("GBP/USD", "1h", "FOREX", 1500)]
    assert "GBP/USD" in reconciled
    assert len(reconciled["GBP/USD"]) == 2
    assert reconciled["GBP/USD"][1]["low"] == 1.2915
    assert reconciled["GBP/USD"][1]["timestamp"].startswith("2026-12-08T12:00:00")


def test_fetch_market_replay_allows_over_200_bars_for_long_fx_gaps(monkeypatch):
    import httpx
    from datetime import datetime, timedelta, timezone
    from agents.execution import signal_lifecycle as sl_mod

    now = datetime.now(timezone.utc)
    n = 450
    ts = [int((now - timedelta(hours=n - i + 2)).timestamp()) for i in range(n)]

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "chart": {
                    "result": [{
                        "timestamp": ts,
                        "indicators": {"quote": [{"open": [1.08] * n, "high": [1.09] * n, "low": [1.07] * n, "close": [1.085] * n}]},
                    }]
                }
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: _Resp())
    bars = sl_mod.fetch_market_completed_bars_for_replay("EUR/USD", "1h", "FOREX", limit=1500)
    assert len(bars) == n
