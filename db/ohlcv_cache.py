"""
SQLite OHLCV cache helpers.

This module provides a lightweight cache path for market data fetchers:
1) Read cached candles quickly.
2) Determine latest cached timestamp for incremental fetch.
3) Upsert new candles from external sources.
"""

from __future__ import annotations

import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, TypeVar

import pandas as pd

from config.settings import DATABASE_URL

_T = TypeVar("_T")

_SQLITE_TIMEOUT_SEC = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30000
_SQLITE_MAX_ATTEMPTS = 5
_SQLITE_RETRY_BASE_DELAY_SEC = 0.05

_WAL_LOCK = threading.Lock()
_WAL_INITIALIZED_PATHS: dict[str, tuple[int, int, int]] = {}

_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: dict[str, tuple[int, int, int]] = {}

_OHLCV_DDL = (
    """
    CREATE TABLE IF NOT EXISTS ohlcv_cache (
        symbol     TEXT NOT NULL,
        timeframe  TEXT NOT NULL,
        timestamp  TEXT NOT NULL,
        open       REAL,
        high       REAL,
        low        REAL,
        close      REAL,
        volume     REAL,
        source     TEXT DEFAULT 'yfinance',
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (symbol, timeframe, timestamp)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ohlcv_sym_tf
    ON ohlcv_cache(symbol, timeframe, timestamp)
    """,
)


def _sqlite_db_path() -> Path:
    """Resolve sqlite path from SQLAlchemy DATABASE_URL."""
    # Supported examples:
    # sqlite:///./trading.db
    # sqlite:////absolute/path/trading.db
    if not DATABASE_URL.startswith("sqlite:///"):
        return Path("trading.db")
    raw = DATABASE_URL.replace("sqlite:///", "", 1)
    return Path(raw).resolve()


def _is_memory_target(db_path: str | Path) -> bool:
    raw = str(db_path).strip()
    lower = raw.lower()
    return raw == ":memory:" or lower.startswith("file::memory:") or (
        lower.startswith("file:") and "mode=memory" in lower
    )


def _normalize_db_target(db_path: str | Path) -> tuple[str, Optional[Path]]:
    """Return canonical target string and resolved filesystem Path (None for :memory:)."""
    raw = str(db_path).strip()
    if _is_memory_target(raw):
        return raw, None
    resolved = Path(db_path).resolve()
    return str(resolved), resolved


def _file_identity(path: Optional[Path]) -> Optional[tuple[int, int, int]]:
    """Return stable OS file identity (dev, ino, birthtime_ns) or None if missing."""
    if path is None:
        return None
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    birthtime_ns = getattr(st, "st_birthtime_ns", 0)
    return (st.st_dev, st.st_ino, birthtime_ns)


def is_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True when exc is a transient SQLite lock/busy OperationalError."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def run_sqlite_with_retry(
    fn: Callable[[], _T],
    *,
    max_attempts: int = _SQLITE_MAX_ATTEMPTS,
    base_delay: float = _SQLITE_RETRY_BASE_DELAY_SEC,
) -> _T:
    """Execute a SQLite operation with bounded jittered backoff on lock/busy errors."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not is_sqlite_lock_error(exc) or attempt >= attempts - 1:
                raise
            delay = base_delay * (2 ** attempt) + random.uniform(0.0, base_delay * (attempt + 1))
            time.sleep(delay)
    raise RuntimeError("unreachable")


def invalidate_sqlite_init_cache(
    db_path: str | Path,
    initialized_paths: Optional[dict[str, tuple[int, int, int]]] = None,
) -> None:
    """Clear cached WAL and schema initialization state for a DB path."""
    target, resolved = _normalize_db_target(db_path)
    if resolved is None:
        return
    with _WAL_LOCK:
        _WAL_INITIALIZED_PATHS.pop(target, None)
    if initialized_paths is not None:
        initialized_paths.pop(target, None)


def connect_sqlite(
    db_path: str | Path,
    *,
    timeout: float = _SQLITE_TIMEOUT_SEC,
    row_factory: Any = sqlite3.Row,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open a SQLite connection with busy_timeout and serialized one-time WAL setup."""
    target, resolved = _normalize_db_target(db_path)
    busy_ms = max(1, int(timeout * 1000))
    if resolved is None:
        conn = sqlite3.connect(target, timeout=timeout, check_same_thread=check_same_thread)
        if row_factory is not None:
            conn.row_factory = row_factory
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        return conn

    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=timeout, check_same_thread=check_same_thread)
    try:
        if row_factory is not None:
            conn.row_factory = row_factory
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        conn.execute("PRAGMA synchronous=NORMAL")

        with _WAL_LOCK:
            file_id = _file_identity(resolved)
            if file_id is None or _WAL_INITIALIZED_PATHS.get(target) != file_id:
                def _enable_wal() -> None:
                    mode_row = conn.execute("PRAGMA journal_mode").fetchone()
                    current_mode = str(mode_row[0]).lower() if mode_row else ""
                    if current_mode != "wal":
                        conn.execute("PRAGMA journal_mode=WAL")

                run_sqlite_with_retry(_enable_wal)
                new_id = _file_identity(resolved)
                if new_id is not None:
                    _WAL_INITIALIZED_PATHS[target] = new_id
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def sqlite_session(
    db_path: str | Path,
    *,
    immediate: bool = False,
    timeout: float = _SQLITE_TIMEOUT_SEC,
    row_factory: Any = sqlite3.Row,
    connect_fn: Optional[Callable[[], sqlite3.Connection]] = None,
) -> Iterator[sqlite3.Connection]:
    """Yield a transactional SQLite connection and always close it on exit."""
    conn = (
        connect_fn()
        if connect_fn is not None
        else connect_sqlite(db_path, timeout=timeout, row_factory=row_factory)
    )
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield conn
    finally:
        conn.close()


def ensure_sqlite_table(
    db_path: str | Path,
    table_name: str,
    ddl_statements: Sequence[str],
    *,
    initialized_paths: dict[str, tuple[int, int, int]],
    lock: threading.Lock,
    verify_table: bool = False,
    timeout: float = _SQLITE_TIMEOUT_SEC,
    connect_fn: Optional[Callable[[], sqlite3.Connection]] = None,
) -> None:
    """Create a SQLite table/indexes once per DB path (thread-safe, re-checks if deleted/missing)."""
    target, resolved = _normalize_db_target(db_path)

    def _run_ddl() -> None:
        def _apply() -> None:
            with sqlite_session(
                db_path,
                immediate=True,
                timeout=timeout,
                connect_fn=connect_fn,
            ) as conn:
                for stmt in ddl_statements:
                    conn.execute(stmt)

        run_sqlite_with_retry(_apply)
        if resolved is not None:
            new_id = _file_identity(resolved)
            if new_id is not None:
                initialized_paths[target] = new_id

    if resolved is None:
        _run_ddl()
        return

    with lock:
        file_id = _file_identity(resolved)
        if file_id is None or initialized_paths.get(target) != file_id:
            _run_ddl()
            return

    if not verify_table:
        return

    def _table_exists() -> bool:
        with sqlite_session(
            db_path,
            immediate=False,
            timeout=timeout,
            connect_fn=connect_fn,
        ) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            return row is not None

    if run_sqlite_with_retry(_table_exists):
        return

    with lock:
        if not run_sqlite_with_retry(_table_exists):
            with _WAL_LOCK:
                _WAL_INITIALIZED_PATHS.pop(target, None)
            _run_ddl()


def run_sqlite_for_table(
    db_path: str | Path,
    *,
    ensure_fn: Callable[[bool], None],
    op_fn: Callable[[], _T],
    initialized_paths: dict[str, tuple[int, int, int]],
) -> _T:
    """Run a table operation with fast-path init, lock retry, and missing-table recovery."""
    ensure_fn(False)
    try:
        return run_sqlite_with_retry(op_fn)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        invalidate_sqlite_init_cache(db_path, initialized_paths)
        ensure_fn(True)
        return run_sqlite_with_retry(op_fn)


def _connect() -> sqlite3.Connection:
    return connect_sqlite(_sqlite_db_path())


def _ensure_ohlcv_initialized(verify_table: bool = False) -> None:
    ensure_sqlite_table(
        _sqlite_db_path(),
        "ohlcv_cache",
        _OHLCV_DDL,
        initialized_paths=_INITIALIZED_PATHS,
        lock=_INIT_LOCK,
        verify_table=verify_table,
        connect_fn=_connect,
    )


def ensure_ohlcv_cache_table() -> None:
    """Create cache table/index if missing (safe to call repeatedly)."""
    _ensure_ohlcv_initialized(verify_table=True)


def get_latest_timestamp(symbol: str, timeframe: str) -> Optional[datetime]:
    """Return latest cached candle timestamp for a symbol/timeframe."""
    def _query() -> Optional[sqlite3.Row]:
        with sqlite_session(_sqlite_db_path(), connect_fn=_connect) as conn:
            return conn.execute(
                """
                SELECT MAX(timestamp) AS ts
                FROM ohlcv_cache
                WHERE symbol = ? AND timeframe = ?
                """,
                (symbol, timeframe),
            ).fetchone()

    row = run_sqlite_for_table(
        _sqlite_db_path(),
        ensure_fn=_ensure_ohlcv_initialized,
        op_fn=_query,
        initialized_paths=_INITIALIZED_PATHS,
    )
    ts = row["ts"] if row else None
    if not ts:
        return None
    try:
        return pd.to_datetime(ts, errors="coerce", format="mixed").to_pydatetime()
    except Exception:
        return None


def purge_ohlcv_cache(symbol: str) -> int:
    """Purge cached candles for a specific symbol (e.g. after corporate demerger or ticker migration)."""
    def _delete() -> int:
        with sqlite_session(_sqlite_db_path(), immediate=True, connect_fn=_connect) as conn:
            cursor = conn.execute(
                """
                DELETE FROM ohlcv_cache
                WHERE symbol = ?
                """,
                (symbol,),
            )
            return cursor.rowcount

    return run_sqlite_for_table(
        _sqlite_db_path(),
        ensure_fn=_ensure_ohlcv_initialized,
        op_fn=_delete,
        initialized_paths=_INITIALIZED_PATHS,
    )


def upsert_ohlcv(
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    source: str = "yfinance",
) -> int:
    """Upsert OHLCV candles into cache and return written row count."""
    if df is None or df.empty:
        return 0

    rows = []
    for _, r in df.iterrows():
        ts = pd.to_datetime(r["timestamp"]).isoformat()
        fetched_at = datetime.now(timezone.utc).isoformat()
        rows.append(
            (
                symbol,
                timeframe,
                ts,
                float(r.get("open", 0.0)),
                float(r.get("high", 0.0)),
                float(r.get("low", 0.0)),
                float(r.get("close", 0.0)),
                float(r.get("volume", 0.0)),
                source,
                fetched_at,
            )
        )

    def _write() -> int:
        with sqlite_session(_sqlite_db_path(), immediate=True, connect_fn=_connect) as conn:
            conn.executemany(
                """
                INSERT INTO ohlcv_cache (
                    symbol, timeframe, timestamp, open, high, low, close, volume, source, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, timeframe, timestamp)
                DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume,
                    source=excluded.source,
                    fetched_at=excluded.fetched_at
                """,
                rows,
            )
        return len(rows)

    return run_sqlite_for_table(
        _sqlite_db_path(),
        ensure_fn=_ensure_ohlcv_initialized,
        op_fn=_write,
        initialized_paths=_INITIALIZED_PATHS,
    )


def period_to_since_dt(period: str) -> Optional[datetime]:
    """Convert yfinance-style period string to a lower-bound datetime."""
    now = datetime.now()
    p = (period or "").strip().lower()
    if not p:
        return None

    try:
        if p.endswith("d"):
            return now - timedelta(days=int(p[:-1]))
        if p.endswith("mo"):
            return now - timedelta(days=int(p[:-2]) * 30)
        if p.endswith("y"):
            return now - timedelta(days=int(p[:-1]) * 365)
    except Exception:
        return None
    return None


def read_cached_ohlcv(
    symbol: str,
    timeframe: str,
    period: Optional[str] = None,
) -> pd.DataFrame:
    """Read cached candles by symbol/timeframe, optionally bounded by period."""
    since_dt = period_to_since_dt(period) if period else None

    query = (
        "SELECT timestamp, open, high, low, close, volume "
        "FROM ohlcv_cache WHERE symbol=? AND timeframe=?"
    )
    args: list[object] = [symbol, timeframe]
    if since_dt is not None:
        query += " AND timestamp >= ?"
        args.append(since_dt.isoformat())
    query += " ORDER BY timestamp ASC"

    def _query() -> list[sqlite3.Row]:
        with sqlite_session(_sqlite_db_path(), connect_fn=_connect) as conn:
            return conn.execute(query, args).fetchall()

    rows = run_sqlite_for_table(
        _sqlite_db_path(),
        ensure_fn=_ensure_ohlcv_initialized,
        op_fn=_query,
        initialized_paths=_INITIALIZED_PATHS,
    )

    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce", format="mixed")
    df = df.dropna(subset=["timestamp"]).reset_index(drop=True)
    return df
