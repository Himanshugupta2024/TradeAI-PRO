"""
Persistent Backtest Run History & Trade-Log Repository (Paper-Only).

Additive storage over `db.models.BacktestRun` and `db.models.BacktestTrade`.
Works across both SQLite (local `tradeai_local.db`) and PostgreSQL/Supabase.
Never overwrites historical run IDs and never fabricates trade logs for legacy snapshots.
Gracefully degrades to `persisted=False` when DB is read-only (e.g. Low-IL Windows ACLs).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import delete, func, select

logger = logging.getLogger(__name__)

_BUILD_SHA_CACHE: Optional[str] = None


def get_build_sha() -> str:
    global _BUILD_SHA_CACHE
    if _BUILD_SHA_CACHE is not None:
        return _BUILD_SHA_CACHE
    env_sha = (os.getenv("RENDER_GIT_COMMIT") or os.getenv("GIT_SHA") or "").strip()
    if env_sha:
        _BUILD_SHA_CACHE = env_sha[:12]
        return _BUILD_SHA_CACHE
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short=8", "HEAD"], stderr=subprocess.DEVNULL, timeout=2.0)
        _BUILD_SHA_CACHE = out.decode("utf-8", errors="ignore").strip() or "unknown"
    except Exception:
        _BUILD_SHA_CACHE = "unknown"
    return _BUILD_SHA_CACHE


def compute_params_hash(params: Dict[str, Any]) -> str:
    encoded = json.dumps(params or {}, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _ensure_tables() -> None:
    from db.connection import init_db
    init_db()


def _tag_split_bucket(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ordered = sorted(trades, key=lambda t: str(t.get("decision_ts") or ""))
    n = len(ordered)
    if n < 15:
        for t in ordered:
            t.setdefault("split_bucket", "FULL")
        return ordered
    i1 = int(n * 0.60)
    i2 = int(n * 0.80)
    for idx, t in enumerate(ordered):
        t["split_bucket"] = "IS" if idx < i1 else ("VAL" if idx < i2 else "OOS")
    return ordered


def save_backtest_run(
    run_meta: Dict[str, Any],
    trades_by_variant: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    *,
    max_runs: int = 200,
    max_trades_per_run: int = 500,
) -> Dict[str, Any]:
    """
    Persist one immutable backtest run snapshot and its individual simulated trades.
    Returns `{"persisted": True, "run_id": ...}` or `{"persisted": False, "run_id": ..., "storage_error": ...}`.
    """
    from db.connection import SessionLocal
    from db.models import BacktestRun, BacktestTrade

    run_id = str(run_meta.get("run_id") or f"bt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}")
    params = run_meta.get("params") or {}
    params_hash = run_meta.get("params_hash") or compute_params_hash(params)

    flat_trades: List[Dict[str, Any]] = []
    if trades_by_variant:
        for var, tlist in trades_by_variant.items():
            tagged = _tag_split_bucket([dict(x) for x in (tlist or [])])
            for t in tagged:
                t.setdefault("variant", str(var))
                flat_trades.append(t)
    # Keep newest/capped slice if huge
    if len(flat_trades) > max_trades_per_run:
        flat_trades = flat_trades[-max_trades_per_run:]

    try:
        _ensure_tables()
        with SessionLocal() as session:
            existing = session.get(BacktestRun, run_id)
            if existing is not None:
                return {"persisted": False, "run_id": run_id, "storage_error": "DUPLICATE_RUN_ID"}

            row = BacktestRun(
                run_id=run_id,
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                account_id=str(run_meta.get("account_id") or "default")[:64],
                run_kind=str(run_meta.get("run_kind") or "SINGLE")[:20],
                market=str(run_meta.get("market") or "UNKNOWN")[:32],
                exchange=str(run_meta.get("exchange") or "")[:32],
                symbol=str(run_meta.get("symbol") or "")[:120],
                requested_tf=str(run_meta.get("requested_tf") or "1h")[:16],
                effective_tf=(str(run_meta["effective_tf"])[:16] if run_meta.get("effective_tf") else None),
                date_start=(str(run_meta["date_start"])[:40] if run_meta.get("date_start") else None),
                date_end=(str(run_meta["date_end"])[:40] if run_meta.get("date_end") else None),
                bars_loaded=int(run_meta.get("bars_loaded") or 0),
                source=str(run_meta.get("source") or "UNKNOWN")[:64],
                data_hash=(str(run_meta["data_hash"])[:64] if run_meta.get("data_hash") else None),
                dq_score=(float(run_meta["dq_score"]) if run_meta.get("dq_score") is not None else None),
                dq_tag=(str(run_meta["dq_tag"])[:32] if run_meta.get("dq_tag") else None),
                exec_scenario=str(run_meta.get("exec_scenario") or "BASE")[:24],
                cost_model_json=json.dumps(run_meta.get("cost_model") or {}, default=str),
                params_json=json.dumps(params, default=str),
                params_hash=params_hash,
                code_sha=str(run_meta.get("code_sha") or get_build_sha())[:40],
                strategy_version=str(run_meta.get("strategy_version") or "bt_v2")[:40],
                model_version=str(run_meta.get("model_version") or "rule_only")[:40],
                n_trials=max(1, int(run_meta.get("n_trials") or 1)),
                trial_source=str(run_meta.get("trial_source") or "RUN_VARIANTS")[:40],
                status=str(run_meta.get("status") or "OK")[:32],
                rejection_reason=(str(run_meta["rejection_reason"]) if run_meta.get("rejection_reason") else None),
                metrics_json=json.dumps(run_meta.get("metrics") or {}, default=str),
                splits_json=json.dumps(run_meta.get("splits") or {}, default=str),
                variants_json=json.dumps(list((run_meta.get("metrics") or {}).keys()) if run_meta.get("run_kind", "SINGLE") == "SINGLE" else [], default=str),
                trade_count=len(flat_trades),
            )
            session.add(row)
            session.flush()

            for t in flat_trades:
                session.add(BacktestTrade(
                    run_id=run_id,
                    variant=str(t.get("variant") or t.get("scanner") or "DEFAULT")[:48],
                    symbol=str(t.get("symbol") or run_meta.get("symbol") or "")[:40],
                    market=str(t.get("market") or run_meta.get("market") or "")[:32],
                    direction=str(t.get("direction") or "")[:12],
                    regime=(str(t["regime"])[:32] if t.get("regime") else None),
                    split_bucket=str(t.get("split_bucket") or "FULL")[:12],
                    decision_ts=(str(t["decision_ts"])[:40] if t.get("decision_ts") else None),
                    entry_ts=(str(t.get("entry_ts") or t.get("entry_time") or "")[:40] or None),
                    exit_ts=(str(t.get("exit_ts") or t.get("exit_time") or "")[:40] or None),
                    planned_entry=_opt_float(t.get("planned_entry", t.get("entry"))),
                    entry_fill=_opt_float(t.get("fill", t.get("entry_price"))),
                    exit_fill=_opt_float(t.get("exit_fill", t.get("exit_price"))),
                    sl=_opt_float(t.get("sl", t.get("stop_loss"))),
                    tp1=_opt_float(t.get("tp1")),
                    tp2=_opt_float(t.get("tp2")),
                    qty=_opt_float(t.get("filled_qty", t.get("shares"))),
                    fees_bps=_opt_float(t.get("fees_bps_rt")),
                    spread_slip_bps=_opt_float(t.get("slippage_spread_bps_rt")),
                    funding_cost=_opt_float(t.get("funding_r", t.get("funding_cost"))),
                    gross_r=_opt_float(t.get("gross_r")),
                    cost_r=_opt_float(t.get("cost_r")),
                    net_r=_opt_float(t.get("net_r")),
                    net_pnl_inr=_opt_float(t.get("net_pnl_inr", t.get("net_pnl"))),
                    mae_r=_opt_float(t.get("mae_r")),
                    mfe_r=_opt_float(t.get("mfe_r")),
                    hold_bars=(int(t["hold_bars"]) if t.get("hold_bars") is not None else None),
                    exit_reason=(str(t["exit_reason"])[:40] if t.get("exit_reason") else None),
                    fill_status=(str(t.get("fill_status") or "FILLED")[:32]),
                ))

            # Prune oldest runs beyond retention cap (keeps Supabase/SQLite bounded)
            total_runs = session.execute(select(func.count(BacktestRun.run_id))).scalar() or 0
            if total_runs > max_runs:
                overflow = total_runs - max_runs
                old_ids = session.execute(
                    select(BacktestRun.run_id)
                    .order_by(BacktestRun.created_at.asc())
                    .limit(overflow)
                ).scalars().all()
                if old_ids:
                    session.execute(delete(BacktestTrade).where(BacktestTrade.run_id.in_(old_ids)))
                    session.execute(delete(BacktestRun).where(BacktestRun.run_id.in_(old_ids)))

            session.commit()
        return {"persisted": True, "run_id": run_id, "trade_count": len(flat_trades)}
    except Exception as exc:
        logger.warning("[BacktestRepo] Persist skipped for %s: %s", run_id, exc)
        return {"persisted": False, "run_id": run_id, "storage_error": str(exc)[:180]}


def _opt_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (f != f or abs(f) == float("inf")) else f
    except (TypeError, ValueError):
        return None


def _row_to_summary(row: Any) -> Dict[str, Any]:
    metrics = _safe_json(row.metrics_json, {})
    primary = {}
    if isinstance(metrics, dict):
        if "V3_DYNAMIC_SLTP" in metrics and isinstance(metrics["V3_DYNAMIC_SLTP"], dict):
            primary = metrics["V3_DYNAMIC_SLTP"]
        elif metrics and isinstance(next(iter(metrics.values())), dict):
            primary = next(iter(metrics.values()))
        else:
            primary = metrics
    return {
        "run_id": row.run_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "run_kind": row.run_kind,
        "market": row.market,
        "symbol": row.symbol,
        "requested_tf": row.requested_tf,
        "effective_tf": row.effective_tf,
        "date_start": row.date_start,
        "date_end": row.date_end,
        "bars_loaded": row.bars_loaded,
        "source": row.source,
        "data_hash": row.data_hash,
        "dq_score": row.dq_score,
        "dq_tag": row.dq_tag,
        "exec_scenario": row.exec_scenario,
        "code_sha": row.code_sha,
        "strategy_version": row.strategy_version,
        "model_version": row.model_version,
        "n_trials": row.n_trials,
        "trial_source": row.trial_source,
        "status": row.status,
        "trade_count": row.trade_count,
        "headline": {
            "trades": primary.get("trades", primary.get("taken_trades")),
            "expectancy_r": primary.get("expectancy_r"),
            "total_r": primary.get("total_r"),
            "max_dd_r": primary.get("max_dd_r", primary.get("max_drawdown_pct")),
            "dsr": primary.get("dsr"),
        },
    }


def _safe_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def list_backtest_runs(
    *,
    limit: int = 30,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    account_id: str = "default",
) -> List[Dict[str, Any]]:
    from db.connection import SessionLocal
    from db.models import BacktestRun

    try:
        _ensure_tables()
        with SessionLocal() as session:
            stmt = select(BacktestRun).where(BacktestRun.account_id == account_id)
            if market:
                stmt = stmt.where(BacktestRun.market == str(market).upper())
            if symbol:
                stmt = stmt.where(BacktestRun.symbol.ilike(f"%{symbol.strip().upper()}%"))
            stmt = stmt.order_by(BacktestRun.created_at.desc()).limit(max(1, min(100, int(limit))))
            rows = session.execute(stmt).scalars().all()
            return [_row_to_summary(r) for r in rows]
    except Exception as exc:
        logger.warning("[BacktestRepo] list_backtest_runs failed: %s", exc)
        return []


def get_backtest_run(
    run_id: str,
    *,
    include_trades: bool = True,
    variant: Optional[str] = None,
    offset: int = 0,
    limit: int = 200,
) -> Optional[Dict[str, Any]]:
    from db.connection import SessionLocal
    from db.models import BacktestRun, BacktestTrade

    try:
        _ensure_tables()
        with SessionLocal() as session:
            row = session.get(BacktestRun, run_id)
            if row is None:
                return None
            out = _row_to_summary(row)
            out.update({
                "exchange": row.exchange,
                "cost_model": _safe_json(row.cost_model_json, {}),
                "params": _safe_json(row.params_json, {}),
                "params_hash": row.params_hash,
                "rejection_reason": row.rejection_reason,
                "results": _safe_json(row.metrics_json, {}),
                "splits": _safe_json(row.splits_json, {}),
                "variants": _safe_json(row.variants_json, []),
                "trades": [],
                "paper_only": True,
            })
            if include_trades:
                stmt = select(BacktestTrade).where(BacktestTrade.run_id == run_id)
                if variant:
                    stmt = stmt.where(BacktestTrade.variant == str(variant))
                stmt = stmt.order_by(BacktestTrade.id.asc()).offset(max(0, int(offset))).limit(max(1, min(500, int(limit))))
                t_rows = session.execute(stmt).scalars().all()
                out["trades"] = [
                    {
                        "id": tr.id,
                        "variant": tr.variant,
                        "symbol": tr.symbol,
                        "market": tr.market,
                        "direction": tr.direction,
                        "regime": tr.regime,
                        "split_bucket": tr.split_bucket,
                        "decision_ts": tr.decision_ts,
                        "entry_ts": tr.entry_ts,
                        "exit_ts": tr.exit_ts,
                        "planned_entry": tr.planned_entry,
                        "entry_fill": tr.entry_fill,
                        "exit_fill": tr.exit_fill,
                        "sl": tr.sl,
                        "tp1": tr.tp1,
                        "tp2": tr.tp2,
                        "qty": tr.qty,
                        "fees_bps": tr.fees_bps,
                        "spread_slip_bps": tr.spread_slip_bps,
                        "funding_cost": tr.funding_cost,
                        "gross_r": tr.gross_r,
                        "cost_r": tr.cost_r,
                        "net_r": tr.net_r,
                        "net_pnl_inr": tr.net_pnl_inr,
                        "mae_r": tr.mae_r,
                        "mfe_r": tr.mfe_r,
                        "hold_bars": tr.hold_bars,
                        "exit_reason": tr.exit_reason,
                        "fill_status": tr.fill_status,
                    }
                    for tr in t_rows
                ]
            return out
    except Exception as exc:
        logger.warning("[BacktestRepo] get_backtest_run failed for %s: %s", run_id, exc)
        return None


def compare_backtest_runs(run_id_a: str, run_id_b: str) -> Optional[Dict[str, Any]]:
    a = get_backtest_run(run_id_a, include_trades=False)
    b = get_backtest_run(run_id_b, include_trades=False)
    if not a or not b:
        return None
    config_keys = ("market", "symbol", "requested_tf", "effective_tf", "exec_scenario", "source", "data_hash", "params_hash", "code_sha", "n_trials")
    config_diff = {
        k: {"a": a.get(k), "b": b.get(k)}
        for k in config_keys
        if a.get(k) != b.get(k)
    }
    ha, hb = a.get("headline") or {}, b.get("headline") or {}

    def _delta(k: str) -> Optional[float]:
        va, vb = ha.get(k), hb.get(k)
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
            return round(float(vb) - float(va), 4)
        return None

    return {
        "run_a": {k: a.get(k) for k in ("run_id", "created_at", "symbol", "market", "effective_tf", "exec_scenario", "headline")},
        "run_b": {k: b.get(k) for k in ("run_id", "created_at", "symbol", "market", "effective_tf", "exec_scenario", "headline")},
        "config_diff": config_diff,
        "metric_delta_b_minus_a": {
            "trades": _delta("trades"),
            "expectancy_r": _delta("expectancy_r"),
            "total_r": _delta("total_r"),
            "max_dd_r": _delta("max_dd_r"),
            "dsr": _delta("dsr"),
        },
        "reproducible_pair": (a.get("data_hash") is not None and a.get("data_hash") == b.get("data_hash")),
        "paper_only": True,
    }


def count_research_trials(market: Optional[str] = None) -> int:
    """Count distinct prior `(params_hash, exec_scenario)` configurations tested in DB."""
    from db.connection import SessionLocal
    from db.models import BacktestRun

    try:
        _ensure_tables()
        with SessionLocal() as session:
            stmt = select(func.count(func.distinct(BacktestRun.params_hash))).where(BacktestRun.params_hash.isnot(None))
            if market:
                stmt = stmt.where(BacktestRun.market == str(market).upper())
            cnt = session.execute(stmt).scalar() or 0
            return int(cnt)
    except Exception:
        return 0
