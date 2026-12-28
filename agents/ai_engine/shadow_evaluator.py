"""
Phase 5: Paper-Trading Shadow Mode Evaluator.

Allows TradeAI Ensemble V2 to run concurrently alongside V1 in paper trading:
  - V1 generates and executes real/paper trades as primary.
  - V2 runs silently in shadow mode, recording its predictions, calibrated win
    probabilities, two-axis regimes, and anomaly vetos to SQLite 'shadow_signals'.
  - Evaluates actual outcomes (1R:2R) over time to track Brier score, expectancy,
    and the quality of anomaly vetoes before promoting V2 to primary.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

import numpy as np

from db.ohlcv_cache import (
    connect_sqlite,
    ensure_sqlite_table,
    run_sqlite_for_table,
    sqlite_session,
)

log = logging.getLogger(__name__)

DEFAULT_DB_PATH = "trading.db"

_SHADOW_INIT_LOCK = threading.Lock()
_SHADOW_INITIALIZED_PATHS: dict[str, tuple[int, int, int]] = {}
_SHADOW_SINGLETON_LOCK = threading.Lock()

_SHADOW_DDL = (
    """
    CREATE TABLE IF NOT EXISTS shadow_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        symbol TEXT NOT NULL,
        v1_direction TEXT,
        v1_confidence REAL,
        v2_direction TEXT,
        v2_calibrated_win_prob REAL,
        v2_raw_score REAL,
        trend_regime TEXT,
        volatility_regime TEXT,
        anomaly_tier TEXT,
        is_vetoed INTEGER DEFAULT 0,
        actual_outcome INTEGER DEFAULT NULL,
        resolved_at TEXT DEFAULT NULL,
        p_tp1 REAL DEFAULT NULL,
        p_tp2 REAL DEFAULT NULL,
        p_tp3 REAL DEFAULT NULL,
        p_sl_first REAL DEFAULT NULL,
        expected_net_r REAL DEFAULT NULL,
        realized_net_r REAL DEFAULT NULL,
        mae_r REAL DEFAULT NULL,
        mfe_r REAL DEFAULT NULL,
        failure_tag TEXT DEFAULT NULL,
        regime_unified TEXT DEFAULT NULL,
        portfolio_heat_pct REAL DEFAULT NULL,
        p_source TEXT DEFAULT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_shadow_symbol ON shadow_signals(symbol);",
    "CREATE INDEX IF NOT EXISTS idx_shadow_time ON shadow_signals(timestamp);",
)


def _ensure_shadow_db(db_path: str = DEFAULT_DB_PATH, verify_table: bool = True) -> None:
    ensure_sqlite_table(
        db_path,
        "shadow_signals",
        _SHADOW_DDL,
        initialized_paths=_SHADOW_INITIALIZED_PATHS,
        lock=_SHADOW_INIT_LOCK,
        verify_table=verify_table,
    )


def init_shadow_db(db_path: str = DEFAULT_DB_PATH) -> None:
    """Initialize the shadow_signals table in SQLite if not present."""
    try:
        _ensure_shadow_db(db_path, verify_table=True)
    except Exception as exc:
        log.warning("[ShadowEvaluator] Failed to initialize DB table: %s", exc)


class ShadowEvaluator:
    """Logs and tracks shadow evaluation metrics between V1 and V2."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH, conn: sqlite3.Connection | None = None):
        self.db_path = db_path
        self._conn = conn
        self._conn_lock = threading.Lock()
        if self._conn is None and db_path == ":memory:":
            self._conn = connect_sqlite(":memory:", timeout=30.0, row_factory=None, check_same_thread=False)

        if self._conn is not None:
            with self._conn_lock:
                self._init_conn(self._conn)
        else:
            init_shadow_db(db_path)

    def _init_conn(self, conn: sqlite3.Connection) -> None:
        for stmt in _SHADOW_DDL:
            conn.execute(stmt)
        # Idempotent column migration for pre-existing shadow_signals tables
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(shadow_signals)").fetchall()}
        extra_cols = [
            ("p_tp1", "REAL DEFAULT NULL"),
            ("p_tp2", "REAL DEFAULT NULL"),
            ("p_tp3", "REAL DEFAULT NULL"),
            ("p_sl_first", "REAL DEFAULT NULL"),
            ("expected_net_r", "REAL DEFAULT NULL"),
            ("realized_net_r", "REAL DEFAULT NULL"),
            ("mae_r", "REAL DEFAULT NULL"),
            ("mfe_r", "REAL DEFAULT NULL"),
            ("failure_tag", "TEXT DEFAULT NULL"),
            ("regime_unified", "TEXT DEFAULT NULL"),
            ("portfolio_heat_pct", "REAL DEFAULT NULL"),
            ("p_source", "TEXT DEFAULT NULL"),
            ("dataset_split", "TEXT DEFAULT 'shadow_replay'"),
            ("market_bucket", "TEXT DEFAULT NULL"),
            ("timeframe", "TEXT DEFAULT NULL"),
            ("strategy", "TEXT DEFAULT NULL"),
            ("decision", "TEXT DEFAULT NULL"),
            ("rejection_reason", "TEXT DEFAULT NULL"),
            ("entry_price", "REAL DEFAULT NULL"),
            ("sl_price", "REAL DEFAULT NULL"),
            ("tp1_price", "REAL DEFAULT NULL"),
            ("tp2_price", "REAL DEFAULT NULL"),
            ("tp3_price", "REAL DEFAULT NULL"),
            ("atr", "REAL DEFAULT NULL"),
            ("rsi", "REAL DEFAULT NULL"),
            ("macd_hist", "REAL DEFAULT NULL"),
            ("ema_bias", "TEXT DEFAULT NULL"),
            ("vwap_dist_pct", "REAL DEFAULT NULL"),
            ("news_sentiment", "TEXT DEFAULT NULL"),
            ("event_risk", "TEXT DEFAULT NULL"),
            ("model_version", "TEXT DEFAULT NULL"),
            ("feature_schema_version", "TEXT DEFAULT NULL"),
            ("outcome_label", "TEXT DEFAULT NULL"),
            ("expires_at", "TEXT DEFAULT NULL"),
        ]
        for col_name, col_def in extra_cols:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE shadow_signals ADD COLUMN {col_name} {col_def}")
        conn.commit()

    def _run_file_op(self, op_fn: Any) -> Any:
        return run_sqlite_for_table(
            self.db_path,
            ensure_fn=lambda verify: _ensure_shadow_db(self.db_path, verify_table=verify),
            op_fn=op_fn,
            initialized_paths=_SHADOW_INITIALIZED_PATHS,
        )

    def record_shadow_signal(
        self,
        symbol: str,
        v1_result: dict[str, Any],
        v2_result: dict[str, Any],
        timestamp: str | None = None,
    ) -> int:
        """Log a parallel signal from both V1 and V2 including outcome-model & portfolio fields."""
        ts = timestamp or datetime.now(timezone.utc).isoformat()
        query = """
            INSERT INTO shadow_signals (
                timestamp, symbol, v1_direction, v1_confidence,
                v2_direction, v2_calibrated_win_prob, v2_raw_score,
                trend_regime, volatility_regime, anomaly_tier, is_vetoed,
                p_tp1, p_tp2, p_tp3, p_sl_first, expected_net_r,
                regime_unified, portfolio_heat_pct, p_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (
            ts,
            symbol,
            v1_result.get("direction", "NEUTRAL"),
            float(v1_result.get("confidence", 0.0)),
            v2_result.get("direction", "NEUTRAL"),
            float(v2_result.get("calibrated_trade_win_probability", 50.0)),
            float(v2_result.get("raw_ensemble_score", 50.0)),
            v2_result.get("trend_regime", "RANGING"),
            v2_result.get("volatility_regime", "NORMAL"),
            v2_result.get("anomaly_tier", "CLEAN"),
            1 if v2_result.get("is_vetoed", False) else 0,
            v2_result.get("p_tp1_before_sl"),
            v2_result.get("p_tp2_before_sl"),
            v2_result.get("p_tp3_before_sl"),
            v2_result.get("p_sl_first"),
            v2_result.get("expected_net_r"),
            v2_result.get("regime_unified"),
            v2_result.get("portfolio_heat_pct"),
            v2_result.get("p_source"),
        )
        try:
            if self._conn is not None:
                with self._conn_lock:
                    cursor = self._conn.cursor()
                    cursor.execute(query, params)
                    self._conn.commit()
                    return cursor.lastrowid or 0

            def _insert() -> int:
                with sqlite_session(self.db_path, immediate=True, row_factory=None) as conn:
                    cursor = conn.cursor()
                    cursor.execute(query, params)
                    return cursor.lastrowid or 0

            return self._run_file_op(_insert)
        except Exception as exc:
            log.debug("[ShadowEvaluator] Record signal failed: %s", exc)
            return 0

    def record_candidate_signal(self, snapshot: dict[str, Any]) -> int:
        """
        Immutable Layer-1 Trade Experience Store entry (taken OR NO_TRADE/rejected).
        Strictly separates `actual_paper` vs `shadow_replay` via `dataset_split`.
        """
        ts = str(snapshot.get("timestamp") or datetime.now(timezone.utc).isoformat())
        split = "actual_paper" if str(snapshot.get("dataset_split") or "").lower() == "actual_paper" else "shadow_replay"
        query = """
            INSERT INTO shadow_signals (
                timestamp, symbol, v1_direction, v1_confidence,
                v2_direction, v2_calibrated_win_prob, v2_raw_score,
                trend_regime, volatility_regime, anomaly_tier, is_vetoed,
                p_tp1, p_tp2, p_tp3, p_sl_first, expected_net_r,
                realized_net_r, mae_r, mfe_r, failure_tag,
                regime_unified, portfolio_heat_pct, p_source,
                dataset_split, market_bucket, timeframe, strategy,
                decision, rejection_reason,
                entry_price, sl_price, tp1_price, tp2_price, tp3_price,
                atr, rsi, macd_hist, ema_bias, vwap_dist_pct,
                news_sentiment, event_risk, model_version, feature_schema_version,
                outcome_label, expires_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """
        dec = str(snapshot.get("decision") or "NO_TRADE").upper()
        params = (
            ts,
            str(snapshot.get("symbol") or "").upper(),
            str(snapshot.get("direction") or dec),
            float(snapshot.get("confidence") or 0.0),
            str(snapshot.get("direction") or dec),
            snapshot.get("p_tp1_before_sl"),
            snapshot.get("quality_score"),
            str(snapshot.get("regime") or "UNKNOWN"),
            str(snapshot.get("volatility_regime") or "NORMAL"),
            str(snapshot.get("anomaly_tier") or "CLEAN"),
            1 if dec in ("NO_TRADE", "SKIP", "REJECTED") else 0,
            snapshot.get("p_tp1_before_sl"),
            snapshot.get("p_tp2_before_sl"),
            snapshot.get("p_tp3_before_sl"),
            snapshot.get("p_sl_first"),
            snapshot.get("expected_net_r"),
            snapshot.get("realized_net_r"),
            snapshot.get("mae_r"),
            snapshot.get("mfe_r"),
            snapshot.get("failure_tag"),
            snapshot.get("regime"),
            snapshot.get("portfolio_heat_pct"),
            snapshot.get("p_source"),
            split,
            snapshot.get("market_bucket"),
            snapshot.get("timeframe"),
            snapshot.get("strategy"),
            dec,
            snapshot.get("rejection_reason"),
            snapshot.get("entry_price"),
            snapshot.get("sl_price"),
            snapshot.get("tp1_price"),
            snapshot.get("tp2_price"),
            snapshot.get("tp3_price"),
            snapshot.get("atr"),
            snapshot.get("rsi"),
            snapshot.get("macd_hist"),
            snapshot.get("ema_bias"),
            snapshot.get("vwap_dist_pct"),
            snapshot.get("news_sentiment"),
            snapshot.get("event_risk"),
            snapshot.get("model_version"),
            snapshot.get("feature_schema_version"),
            snapshot.get("outcome_label"),
            snapshot.get("expires_at"),
        )
        try:
            if self._conn is not None:
                with self._conn_lock:
                    cur = self._conn.cursor()
                    cur.execute(query, params)
                    self._conn.commit()
                    return int(cur.lastrowid or 0)

            def _ins() -> int:
                with sqlite_session(self.db_path, immediate=True, row_factory=None) as conn:
                    cur = conn.cursor()
                    cur.execute(query, params)
                    return int(cur.lastrowid or 0)

            return int(self._run_file_op(_ins) or 0)
        except Exception as exc:
            log.debug("[ShadowEvaluator] record_candidate_signal failed: %s", exc)
            return 0

    def get_experience_summary(self) -> dict[str, Any]:
        """Return strictly separated actual_paper vs shadow_replay counts & failure-tag histogram."""
        def _query(conn: sqlite3.Connection) -> dict[str, Any]:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(shadow_signals)").fetchall()}
            if "dataset_split" not in cols:
                total = conn.execute("SELECT COUNT(*) FROM shadow_signals").fetchone()[0]
                return {"available": True, "actual_paper": 0, "shadow_replay": int(total), "failure_tags": {}}
            actual = conn.execute("SELECT COUNT(*) FROM shadow_signals WHERE dataset_split = 'actual_paper'").fetchone()[0]
            shadow = conn.execute("SELECT COUNT(*) FROM shadow_signals WHERE dataset_split != 'actual_paper' OR dataset_split IS NULL").fetchone()[0]
            rows = conn.execute("SELECT failure_tag, COUNT(*) FROM shadow_signals WHERE failure_tag IS NOT NULL AND failure_tag != '' GROUP BY failure_tag").fetchall()
            tags = {str(r[0]): int(r[1]) for r in rows}
            return {"available": True, "actual_paper": int(actual), "shadow_replay": int(shadow), "failure_tags": tags}

        try:
            if self._conn is not None:
                with self._conn_lock:
                    return _query(self._conn)

            def _read() -> dict[str, Any]:
                with sqlite_session(self.db_path, immediate=False, row_factory=None) as conn:
                    return _query(conn)

            return self._run_file_op(_read)
        except Exception as exc:
            return {"available": False, "actual_paper": 0, "shadow_replay": 0, "failure_tags": {}, "error": str(exc)}

    def resolve_outcome(
        self,
        signal_id: int,
        outcome: int,
        *,
        realized_net_r: float | None = None,
        mae_r: float | None = None,
        mfe_r: float | None = None,
        failure_tag: str | None = None,
    ) -> None:
        """
        Record actual trade outcome (1 = TP1 before SL, 0 = SL first, -1 = TIMEOUT)
        plus optional MAE/MFE, net realized R, and failure taxonomy tag.
        """
        now = datetime.now(timezone.utc).isoformat()
        query = """
            UPDATE shadow_signals
            SET actual_outcome = ?, resolved_at = ?,
                realized_net_r = COALESCE(?, realized_net_r),
                mae_r = COALESCE(?, mae_r),
                mfe_r = COALESCE(?, mfe_r),
                failure_tag = COALESCE(?, failure_tag)
            WHERE id = ?
        """
        params = (outcome, now, realized_net_r, mae_r, mfe_r, failure_tag, signal_id)
        try:
            if self._conn is not None:
                with self._conn_lock:
                    self._conn.execute(query, params)
                    self._conn.commit()
                return

            def _update() -> None:
                with sqlite_session(self.db_path, immediate=True, row_factory=None) as conn:
                    conn.execute(query, params)

            self._run_file_op(_update)
        except Exception as exc:
            log.debug("[ShadowEvaluator] Resolve outcome failed: %s", exc)

    def get_summary_metrics(self) -> dict[str, Any]:
        """Compute parallel comparison metrics between V1 and V2."""
        try:
            if self._conn is not None:
                with self._conn_lock:
                    return self._compute_metrics_from_conn(self._conn)

            def _read() -> dict[str, Any]:
                with sqlite_session(self.db_path, immediate=False, row_factory=None) as conn:
                    return self._compute_metrics_from_conn(conn)

            return self._run_file_op(_read)
        except Exception as exc:
            log.debug("[ShadowEvaluator] Metric summary failed: %s", exc)
            return {"error": str(exc)}

    def _compute_metrics_from_conn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM shadow_signals")
        total_logged = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM shadow_signals WHERE actual_outcome IS NOT NULL")
        total_resolved = cursor.fetchone()[0]

        if total_resolved < 5:
            return {
                "total_logged": total_logged,
                "total_resolved": total_resolved,
                "status": "accumulating_samples",
                "min_required": 50,
            }

        cursor.execute("""
            SELECT v2_calibrated_win_prob, actual_outcome, is_vetoed,
                   p_tp1, realized_net_r, failure_tag
            FROM shadow_signals
            WHERE actual_outcome IN (0, 1)
            ORDER BY id ASC
        """)
        rows = cursor.fetchall()

        if not rows:
            return {"total_logged": total_logged, "total_resolved": total_resolved}

        probs = np.array([
            float(r[3]) if r[3] is not None else (float(r[0]) / 100.0)
            for r in rows
        ], dtype=float)
        outcomes = np.array([r[1] for r in rows], dtype=float)
        vetoes = np.array([r[2] for r in rows], dtype=int)

        # 1. TP1-before-SL rate & 2. Accepted-signal precision
        tp1_rate = float(np.mean(outcomes))
        accepted_mask = vetoes == 0
        precision = float(np.mean(outcomes[accepted_mask])) if np.any(accepted_mask) else None

        # 3. Brier score & Brier Skill Score vs constant base rate
        brier_score = float(np.mean((probs - outcomes) ** 2))
        base_brier = float(tp1_rate * (1.0 - tp1_rate))
        brier_skill_score = (1.0 - brier_score / base_brier) if base_brier > 1e-6 else 0.0

        # 4-6. Net expectancy (R), Profit Factor, Max Drawdown (R) on accepted signals with realized_net_r
        acc_rs = [float(r[4]) for r in rows if r[2] == 0 and r[4] is not None]
        net_expectancy_r = float(np.mean(acc_rs)) if acc_rs else None
        profit_factor = None
        max_drawdown_r = None
        if acc_rs:
            wins = sum(x for x in acc_rs if x > 0)
            losses = abs(sum(x for x in acc_rs if x < 0))
            profit_factor = round(wins / losses, 2) if losses > 0 else 99.9
            eq = np.cumsum(acc_rs)
            peaks = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
            max_drawdown_r = round(float(np.max(peaks - eq)), 4)

        fail_counts: dict[str, int] = {}
        for r in rows:
            if r[5]:
                tag = str(r[5])
                fail_counts[tag] = fail_counts.get(tag, 0) + 1

        veto_mask = vetoes == 1
        veto_success_rate = float(np.mean(outcomes[veto_mask] == 0)) * 100.0 if np.any(veto_mask) else None

        return {
            "total_logged": total_logged,
            "total_resolved": total_resolved,
            "tp1_before_sl_rate": round(tp1_rate, 4),
            "precision": round(precision, 4) if precision is not None else None,
            "v2_brier_score": round(brier_score, 4),
            "base_rate_brier": round(base_brier, 4),
            "brier_skill_score": round(brier_skill_score, 4),
            "net_expectancy_r": round(net_expectancy_r, 4) if net_expectancy_r is not None else None,
            "profit_factor": profit_factor,
            "max_drawdown_r": max_drawdown_r,
            "veto_quality_pct": round(veto_success_rate, 1) if veto_success_rate is not None else None,
            "failure_taxonomy": fail_counts,
            "status": "ready_for_review" if total_resolved >= 100 else "evaluating",
        }


_SHADOW_EVALUATOR: ShadowEvaluator | None = None


def get_shadow_evaluator() -> ShadowEvaluator:
    global _SHADOW_EVALUATOR
    if _SHADOW_EVALUATOR is None:
        with _SHADOW_SINGLETON_LOCK:
            if _SHADOW_EVALUATOR is None:
                _SHADOW_EVALUATOR = ShadowEvaluator()
    return _SHADOW_EVALUATOR
