"""Concurrency, WAL/DDL caching, and transient-lock retry tests for SQLite helpers."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

import agents.ai_engine.ensemble as ensemble
import agents.ai_engine.shadow_evaluator as shadow_mod
import db.ohlcv_cache as ohlcv_cache


def _sample_df(start_offset_days: int = 0, rows: int = 4) -> pd.DataFrame:
    base = datetime(2026, 4, 1, 9, 15) + timedelta(days=start_offset_days)
    return pd.DataFrame(
        {
            "timestamp": [base + timedelta(minutes=5 * i) for i in range(rows)],
            "open": [100.0 + i for i in range(rows)],
            "high": [101.0 + i for i in range(rows)],
            "low": [99.0 + i for i in range(rows)],
            "close": [100.5 + i for i in range(rows)],
            "volume": [1000.0 + 10 * i for i in range(rows)],
        }
    )


def _force_ensemble_sqlite_fallback(monkeypatch, db_path: Path) -> None:
    """Point ensemble SQLite helpers at db_path and bypass SQLAlchemy SessionLocal."""
    import db.connection as db_conn

    def _failing_session():
        raise RuntimeError("Force SQLite fallback in concurrency test")

    monkeypatch.setattr(db_conn, "SessionLocal", _failing_session)
    monkeypatch.setattr(ensemble, "_db_path", lambda: db_path)


def test_cold_start_concurrent_threads_no_database_locked(tmp_path, monkeypatch):
    """12 threads hitting cache, ensemble, and shadow SQLite helpers on a brand-new DB succeed with 0 lock errors."""
    temp_db = tmp_path / "cold_start_concurrent.db"
    monkeypatch.setattr(ohlcv_cache, "_sqlite_db_path", lambda: temp_db)
    _force_ensemble_sqlite_fallback(monkeypatch, temp_db)

    saved_history = {k: list(v) for k, v in ensemble._tracker._history.items()}
    try:
        n_threads = 12
        barrier = threading.Barrier(n_threads)
        errors: list[BaseException] = []
        errors_lock = threading.Lock()
        shadow_ids: list[int] = []
        shadow_lock = threading.Lock()

        def _cache_worker(idx: int) -> None:
            sym = f"SYM{idx}"
            try:
                barrier.wait(timeout=10)
                ohlcv_cache.ensure_ohlcv_cache_table()
                df = _sample_df(start_offset_days=idx, rows=5)
                written = ohlcv_cache.upsert_ohlcv(sym, "5m", df)
                assert written == 5
                cached = ohlcv_cache.read_cached_ohlcv(sym, "5m")
                assert len(cached) == 5
                latest = ohlcv_cache.get_latest_timestamp(sym, "5m")
                assert latest is not None
                if idx == 0:
                    ohlcv_cache.upsert_ohlcv("PURGE_ME", "5m", df)
                    removed = ohlcv_cache.purge_ohlcv_cache("PURGE_ME")
                    assert removed == 5
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with errors_lock:
                    errors.append(exc)

        def _ensemble_worker(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                ensemble._ensure_model_performance_table()
                for step in range(4):
                    ensemble._persist_prediction_outcome(
                        "statistical",
                        "UP" if (idx + step) % 2 == 0 else "DOWN",
                        "UP",
                    )
                ensemble._warm_start_tracker()
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with errors_lock:
                    errors.append(exc)

        def _shadow_worker(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                evaluator = shadow_mod.ShadowEvaluator(db_path=str(temp_db))
                v1 = {"direction": "UP", "confidence": 72.0}
                v2 = {
                    "direction": "UP",
                    "calibrated_trade_win_probability": 66.0,
                    "raw_ensemble_score": 78.0,
                    "trend_regime": "BULL",
                    "volatility_regime": "NORMAL",
                    "anomaly_tier": "CLEAN",
                    "is_vetoed": False,
                }
                for step in range(3):
                    sig_id = evaluator.record_shadow_signal(f"SHD{idx}_{step}", v1, v2)
                    assert sig_id > 0
                    evaluator.resolve_outcome(sig_id, 1 if step % 2 == 0 else 0)
                    with shadow_lock:
                        shadow_ids.append(sig_id)
                summary = evaluator.get_summary_metrics()
                assert "error" not in summary
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with errors_lock:
                    errors.append(exc)

        threads: list[threading.Thread] = []
        for i in range(4):
            threads.append(threading.Thread(target=_cache_worker, args=(i,)))
        for i in range(4):
            threads.append(threading.Thread(target=_ensemble_worker, args=(i,)))
        for i in range(4):
            threads.append(threading.Thread(target=_shadow_worker, args=(i,)))

        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            assert not t.is_alive(), "Worker thread timed out"

        assert errors == [], f"Unexpected concurrent SQLite errors: {errors!r}"
        assert len(shadow_ids) == 12

        with sqlite3.connect(str(temp_db)) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
            perf_count = conn.execute("SELECT COUNT(*) FROM model_performance").fetchone()[0]
            shadow_count = conn.execute("SELECT COUNT(*) FROM shadow_signals").fetchone()[0]
            cache_count = conn.execute("SELECT COUNT(*) FROM ohlcv_cache").fetchone()[0]

        assert perf_count == 16
        assert shadow_count == 12
        assert cache_count == 20
    finally:
        for k, vals in saved_history.items():
            ensemble._tracker._history[k].clear()
            ensemble._tracker._history[k].extend(vals)


def test_wal_and_ddl_run_once_and_reinit_on_delete_or_drop(tmp_path, monkeypatch):
    """PRAGMA journal_mode=WAL & DDL execute once per DB file, and re-run if file removed or table dropped."""
    temp_db = tmp_path / "wal_once.db"
    monkeypatch.setattr(ohlcv_cache, "_sqlite_db_path", lambda: temp_db)

    recorded_sql: list[str] = []
    real_connect = sqlite3.connect

    class _TrackingConn(sqlite3.Connection):
        def execute(self, sql: str, *args, **kwargs):
            recorded_sql.append(" ".join(sql.split()).upper())
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql: str, *args, **kwargs):
            recorded_sql.append(" ".join(sql.split()).upper())
            return super().executemany(sql, *args, **kwargs)

    monkeypatch.setattr(
        ohlcv_cache.sqlite3,
        "connect",
        lambda *args, **kwargs: real_connect(*args, factory=_TrackingConn, **kwargs),
    )

    df = _sample_df(rows=3)
    ohlcv_cache.ensure_ohlcv_cache_table()
    for _ in range(5):
        ohlcv_cache.ensure_ohlcv_cache_table()
        ohlcv_cache.upsert_ohlcv("RELIANCE", "5m", df)
        out = ohlcv_cache.read_cached_ohlcv("RELIANCE", "5m")
        assert len(out) == 3
        assert ohlcv_cache.get_latest_timestamp("RELIANCE", "5m") is not None

    wal_sets = [s for s in recorded_sql if "PRAGMA JOURNAL_MODE=WAL" in s]
    ddl_creates = [s for s in recorded_sql if "CREATE TABLE IF NOT EXISTS OHLCV_CACHE" in s]
    busy_pragmas = [s for s in recorded_sql if "PRAGMA BUSY_TIMEOUT=30000" in s]

    assert len(wal_sets) == 1
    assert len(ddl_creates) == 1
    assert len(busy_pragmas) >= 1
    assert str(temp_db.resolve()) in ohlcv_cache._INITIALIZED_PATHS

    # Scenario A: DB file deleted (and sidecars), then replaced with an empty DB -> re-initializes cleanly.
    recorded_sql.clear()
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{temp_db}{suffix}")
        if p.exists():
            p.unlink()
    empty_conn = real_connect(str(temp_db))
    empty_conn.close()

    ohlcv_cache.ensure_ohlcv_cache_table()
    assert len([s for s in recorded_sql if "CREATE TABLE IF NOT EXISTS OHLCV_CACHE" in s]) == 1

    # Cross-module sharing: ensemble & shadow_evaluator on the SAME DB must reuse WAL without re-running PRAGMA journal_mode=WAL.
    recorded_sql.clear()
    _force_ensemble_sqlite_fallback(monkeypatch, temp_db)
    ensemble._ensure_model_performance_table()
    ensemble._persist_prediction_outcome("statistical", "UP", "UP")
    shd = shadow_mod.ShadowEvaluator(db_path=str(temp_db))
    shd.record_shadow_signal(
        "RELIANCE",
        {"direction": "UP", "confidence": 75.0},
        {"direction": "UP", "calibrated_trade_win_probability": 70.0, "raw_ensemble_score": 80.0},
    )
    assert [s for s in recorded_sql if "PRAGMA JOURNAL_MODE=WAL" in s] == []

    # Scenario B: Table manually dropped without removing DB file -> ensure_ohlcv_cache_table recreates it.
    with real_connect(str(temp_db)) as raw:
        raw.execute("DROP TABLE ohlcv_cache")
        raw.commit()

    recorded_sql.clear()
    ohlcv_cache.ensure_ohlcv_cache_table()
    assert len([s for s in recorded_sql if "CREATE TABLE IF NOT EXISTS OHLCV_CACHE" in s]) == 1

    # Scenario C: Table dropped and read_cached_ohlcv called directly -> auto-recovers without error.
    with real_connect(str(temp_db)) as raw:
        raw.execute("DROP TABLE ohlcv_cache")
        raw.commit()

    recovered = ohlcv_cache.read_cached_ohlcv("RELIANCE", "5m")
    assert recovered.empty


def test_transient_lock_retry_recovers_and_non_lock_errors_propagate(tmp_path, monkeypatch):
    """Transient locked/busy OperationalError retries cleanly; non-lock OperationalError fails fast."""
    temp_db = tmp_path / "retry.db"
    monkeypatch.setattr(ohlcv_cache, "_sqlite_db_path", lambda: temp_db)
    _force_ensemble_sqlite_fallback(monkeypatch, temp_db)
    monkeypatch.setattr(ohlcv_cache.time, "sleep", lambda _sec: None)

    ohlcv_cache.ensure_ohlcv_cache_table()
    ensemble._ensure_model_performance_table()
    evaluator = shadow_mod.ShadowEvaluator(db_path=str(temp_db))

    real_session = ohlcv_cache.sqlite_session
    lock_injections = {"remaining": 2}

    from contextlib import contextmanager

    @contextmanager
    def _flaky_session(*args, **kwargs):
        if lock_injections["remaining"] > 0:
            lock_injections["remaining"] -= 1
            raise sqlite3.OperationalError("database is locked")
        with real_session(*args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(ohlcv_cache, "sqlite_session", _flaky_session)
    monkeypatch.setattr(ensemble, "sqlite_session", _flaky_session)
    monkeypatch.setattr(shadow_mod, "sqlite_session", _flaky_session)

    df = _sample_df(rows=2)
    lock_injections["remaining"] = 2
    assert ohlcv_cache.upsert_ohlcv("TCS", "5m", df) == 2

    lock_injections["remaining"] = 2
    assert len(ohlcv_cache.read_cached_ohlcv("TCS", "5m")) == 2

    lock_injections["remaining"] = 2
    assert ohlcv_cache.get_latest_timestamp("TCS", "5m") is not None

    lock_injections["remaining"] = 2
    assert ohlcv_cache.purge_ohlcv_cache("TCS") == 2

    lock_injections["remaining"] = 2
    ensemble._persist_prediction_outcome("xgboost", "UP", "UP")

    lock_injections["remaining"] = 2
    sig_id = evaluator.record_shadow_signal(
        "INFY",
        {"direction": "UP", "confidence": 70.0},
        {"direction": "UP", "calibrated_trade_win_probability": 65.0, "raw_ensemble_score": 74.0},
    )
    assert sig_id > 0

    # Non-lock OperationalError must not be swallowed or retried as a lock error.
    calls = {"count": 0}

    def _syntax_fail():
        calls["count"] += 1
        raise sqlite3.OperationalError("near 'BADSQL': syntax error")

    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        ohlcv_cache.run_sqlite_with_retry(_syntax_fail, max_attempts=5)
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_async_semaphore_cold_start_simulation(tmp_path, monkeypatch):
    """Simulate autonomous_cycle.py asyncio.Semaphore(4) cold-start symbol scans against a fresh DB."""
    temp_db = tmp_path / "async_cold_start.db"
    monkeypatch.setattr(ohlcv_cache, "_sqlite_db_path", lambda: temp_db)
    _force_ensemble_sqlite_fallback(monkeypatch, temp_db)

    sem = asyncio.Semaphore(4)
    symbols = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "LT", "ITC"]

    async def _scan(idx: int, sym: str) -> str:
        async with sem:
            def _work() -> str:
                ohlcv_cache.ensure_ohlcv_cache_table()
                _ = ohlcv_cache.read_cached_ohlcv(sym, "5m", period="5d")
                _ = ohlcv_cache.get_latest_timestamp(sym, "5m")
                df = _sample_df(start_offset_days=idx, rows=3)
                ohlcv_cache.upsert_ohlcv(sym, "5m", df)
                ensemble._persist_prediction_outcome("statistical", "UP", "UP")
                shadow_mod.ShadowEvaluator(db_path=str(temp_db)).record_shadow_signal(
                    sym,
                    {"direction": "UP", "confidence": 65.0},
                    {"direction": "UP", "calibrated_trade_win_probability": 62.0, "raw_ensemble_score": 68.0},
                )
                return sym

            return await asyncio.to_thread(_work)

    results = await asyncio.gather(*[_scan(i, s) for i, s in enumerate(symbols)])
    assert results == symbols


def test_shadow_evaluator_memory_and_singleton_thread_safety(monkeypatch, tmp_path):
    """In-memory ShadowEvaluator and thread-safe get_shadow_evaluator() singleton remain compatible."""
    mem_eval = shadow_mod.ShadowEvaluator(db_path=":memory:")
    sig_id = mem_eval.record_shadow_signal(
        "SBIN",
        {"direction": "UP", "confidence": 75.0},
        {"direction": "UP", "calibrated_trade_win_probability": 68.0, "raw_ensemble_score": 80.0},
    )
    assert sig_id > 0
    mem_eval.resolve_outcome(sig_id, 1)
    assert mem_eval.get_summary_metrics()["total_logged"] == 1

    # Test thread-safe singleton initialization on a fresh temp path.
    singleton_db = tmp_path / "singleton.db"
    monkeypatch.setattr(shadow_mod, "_SHADOW_EVALUATOR", None)
    monkeypatch.setattr(shadow_mod, "DEFAULT_DB_PATH", str(singleton_db))
    orig_init = shadow_mod.ShadowEvaluator.__init__
    monkeypatch.setattr(
        shadow_mod.ShadowEvaluator,
        "__init__",
        lambda self, db_path=str(singleton_db), conn=None: orig_init(self, db_path=db_path, conn=conn),
    )

    barrier = threading.Barrier(8)
    instances: list[shadow_mod.ShadowEvaluator] = []
    lock = threading.Lock()

    def _get_inst():
        barrier.wait(timeout=10)
        inst = shadow_mod.get_shadow_evaluator()
        with lock:
            instances.append(inst)

    threads = [threading.Thread(target=_get_inst) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(instances) == 8
    assert len({id(inst) for inst in instances}) == 1
