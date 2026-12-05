"""
Daily Selection Outcome Tracking & Walk-Forward Validation Engine.

Records daily dynamic stock selections to PostgreSQL/SQLite (`daily_selection_outcomes`)
and evaluates actual forward performance using conservative SL-before-TP OHLCV simulation,
including out-of-sample walk-forward evaluation across rolling historical windows.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from agents.selector.ranking_engine import rank_and_select_final
from agents.selector.stage_a_screener import screen_broad_universe
from agents.selector.stage_b_analyzer import _analyze_single_candidate_sync
from agents.selector.baseline_store import extract_symbol_baseline
from config import settings
from data.providers.base import MarketQuote

logger = logging.getLogger(__name__)

METRICS_STATE_KEY = "daily_selection_metrics:v1"
_IST = ZoneInfo("Asia/Kolkata")


def _to_naive_ist_series(ts_series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(ts_series, errors="coerce")
    try:
        if getattr(parsed.dt, "tz", None) is not None:
            return parsed.dt.tz_convert(_IST).dt.tz_localize(None)
    except Exception:
        pass
    return parsed


def _parse_selection_ist(exchange_ts: Optional[str], sel_date_obj) -> Optional[pd.Timestamp]:
    if not exchange_ts:
        return None
    try:
        ts = pd.to_datetime(exchange_ts, errors="coerce")
        if pd.isna(ts):
            return None
        if ts.tzinfo is not None:
            ts = ts.tz_convert(_IST).tz_localize(None)
        if ts.date() != sel_date_obj:
            return None
        return ts
    except Exception:
        return None


def _slice_intraday_forward_5m(
    df_5m: Optional[pd.DataFrame],
    sel_date_obj,
    exchange_ts: Optional[str],
) -> pd.DataFrame:
    """Slice strictly same-day 5m bars at or after the selection timestamp to avoid pre-entry lookback."""
    if df_5m is None or df_5m.empty or "timestamp" not in df_5m.columns:
        return pd.DataFrame()
    work = df_5m.copy()
    work["_ist_ts"] = _to_naive_ist_series(work["timestamp"])
    work = work.dropna(subset=["_ist_ts"])
    same_day = work[work["_ist_ts"].dt.date == sel_date_obj]
    if same_day.empty:
        return pd.DataFrame()
    sel_ts = _parse_selection_ist(exchange_ts, sel_date_obj)
    if sel_ts is not None:
        # Step to bars closing strictly after signal issuance (skip the incomplete bar containing sel_ts)
        fwd = same_day[same_day["_ist_ts"] > sel_ts]
        if fwd.empty:
            return pd.DataFrame()
        return fwd.sort_values("_ist_ts").reset_index(drop=True)
    return same_day.sort_values("_ist_ts").reset_index(drop=True)


def _needs_5m_regrade(row) -> bool:
    if str(getattr(row, "horizon", "") or "INTRADAY").upper() != "INTRADAY":
        return False
    if not getattr(row, "exchange_timestamp", None):
        return False
    try:
        bd = json.loads(row.score_breakdown_json or "{}")
        if isinstance(bd, dict) and bd.get("_eval_mode") == "5m_post_entry":
            return False
    except Exception:
        pass
    return True


def _mark_5m_eval_mode(row) -> None:
    try:
        bd = json.loads(row.score_breakdown_json or "{}")
        if not isinstance(bd, dict):
            bd = {}
    except Exception:
        bd = {}
    bd["_eval_mode"] = "5m_post_entry"
    row.score_breakdown_json = json.dumps(bd)


def record_daily_selections(
    selection_result: dict[str, Any],
    *,
    run_id: Optional[str] = None,
) -> int:
    """Persist Stage C Intraday and Swing selections into daily_selection_outcomes (upserts per date+symbol+horizon)."""
    intraday_picks = selection_result.get("intraday_rankings")
    if intraday_picks is None:
        intraday_picks = selection_result.get("top_selections") or []
    swing_picks = selection_result.get("swing_rankings") or []

    batches: list[tuple[str, list[dict[str, Any]]]] = [
        ("INTRADAY", list(intraday_picks)),
        ("SWING", list(swing_picks)),
    ]
    if not any(b[1] for b in batches):
        return 0

    sel_date = str(selection_result.get("selection_date") or datetime.now(timezone.utc).date().isoformat())
    phase = str(selection_result.get("phase") or "ACTIVE_INTRADAY")
    recorded = 0

    try:
        from db.connection import SessionLocal, init_db
        from db.models import DailySelectionOutcome

        init_db()
        db = SessionLocal()
        try:
            for default_horizon, picks in batches:
                for item in picks:
                    sym = str(item.get("symbol") or "").upper()
                    if not sym:
                        continue
                    h_tag = str(item.get("horizon") or default_horizon).upper()[:16]
                    existing = (
                        db.query(DailySelectionOutcome)
                        .filter(
                            DailySelectionOutcome.selection_date == sel_date,
                            DailySelectionOutcome.symbol == sym,
                            DailySelectionOutcome.horizon == h_tag,
                        )
                        .first()
                    )
                    if existing is not None:
                        existing.rank = int(item.get("rank") or existing.rank)
                        existing.opportunity_score = float(item.get("opportunity_score") or existing.opportunity_score)
                        existing.execution_status = str(item.get("execution_status") or existing.execution_status)
                        existing.quote_freshness = str(item.get("quote_freshness") or existing.quote_freshness)
                        existing.ltp = float(item.get("ltp") or existing.ltp or 0.0)
                        existing.score_breakdown_json = json.dumps(item.get("score_breakdown") or {})
                        existing.selection_explanation = str(item.get("selection_explanation") or existing.selection_explanation or "")
                        continue

                    rec = DailySelectionOutcome(
                        selection_date=sel_date,
                        run_id=run_id,
                        phase=phase,
                        horizon=h_tag,
                        symbol=sym,
                        sector=str(item.get("sector") or "Others"),
                        rank=int(item.get("rank") or 1),
                        opportunity_score=float(item.get("opportunity_score") or 0.0),
                        direction=str(item.get("direction") or "LONG"),
                        strategy=str(item.get("strategy_name") or "DYNAMIC"),
                        entry_ref=float(item.get("entry_ref") or 0.0),
                        stop_loss=float(item.get("stop_loss") or 0.0),
                        target=float(item.get("target") or 0.0),
                        risk_reward=float(item.get("risk_reward") or 1.5),
                        relative_volume=float(item.get("relative_volume") or 0.0),
                        ltp=float(item.get("ltp") or 0.0),
                        quote_freshness=str(item.get("quote_freshness") or "UNKNOWN"),
                        exchange_timestamp=item.get("exchange_timestamp"),
                        execution_status=str(item.get("execution_status") or "WATCHLIST_CANDIDATE"),
                        score_breakdown_json=json.dumps(item.get("score_breakdown") or {}),
                        selection_explanation=str(item.get("selection_explanation") or ""),
                        outcome_status="OPEN",
                    )
                    db.add(rec)
                    recorded += 1
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.warning("[OutcomeTracker] Could not persist daily selections: %s", exc)
    return recorded


def evaluate_selection_forward_bars(
    entry: float,
    stop_loss: float,
    target: float,
    direction: str,
    forward_df: pd.DataFrame,
    max_hold_days: int = 5,
) -> dict[str, Any]:
    """
    Evaluate realized outcome on forward bars (conservative SL-before-TP order).
    Never mutates or uses future bars before emission date.
    """
    if forward_df is None or forward_df.empty or entry <= 0 or stop_loss <= 0 or target <= 0:
        return {"outcome_status": "OPEN", "realized_return_pct": None}

    bars = forward_df.head(max_hold_days)
    d = direction.upper()
    mfe = 0.0
    mae = 0.0

    for _, bar in bars.iterrows():
        hi = float(bar.get("high", bar.get("close", entry)))
        lo = float(bar.get("low", bar.get("close", entry)))
        if d == "LONG":
            mfe = max(mfe, ((hi - entry) / entry) * 100.0)
            mae = min(mae, ((lo - entry) / entry) * 100.0)
            if lo <= stop_loss:
                ret = ((stop_loss - entry) / entry) * 100.0
                return {"outcome_status": "SL_HIT", "exit_price": stop_loss, "realized_return_pct": round(ret, 2), "mfe_pct": round(mfe, 2), "mae_pct": round(mae, 2)}
            if hi >= target:
                ret = ((target - entry) / entry) * 100.0
                return {"outcome_status": "T1_HIT", "exit_price": target, "realized_return_pct": round(ret, 2), "mfe_pct": round(mfe, 2), "mae_pct": round(mae, 2)}
        else:
            mfe = max(mfe, ((entry - lo) / entry) * 100.0)
            mae = min(mae, ((entry - hi) / entry) * 100.0)
            if hi >= stop_loss:
                ret = ((entry - stop_loss) / entry) * 100.0
                return {"outcome_status": "SL_HIT", "exit_price": stop_loss, "realized_return_pct": round(ret, 2), "mfe_pct": round(mfe, 2), "mae_pct": round(mae, 2)}
            if lo <= target:
                ret = ((entry - target) / entry) * 100.0
                return {"outcome_status": "T1_HIT", "exit_price": target, "realized_return_pct": round(ret, 2), "mfe_pct": round(mfe, 2), "mae_pct": round(mae, 2)}

    last_close = float(bars.iloc[-1].get("close", entry))
    ret = ((last_close - entry) / entry * 100.0) if d == "LONG" else ((entry - last_close) / entry * 100.0)
    status = "EOD_CLOSE" if len(bars) >= max_hold_days else "OPEN"
    return {
        "outcome_status": status,
        "exit_price": round(last_close, 2),
        "realized_return_pct": round(ret, 2),
        "mfe_pct": round(mfe, 2),
        "mae_pct": round(mae, 2),
    }


def evaluate_selection_outcomes(
    daily_ohlcv_by_symbol: dict[str, pd.DataFrame] | None = None,
    *,
    intraday_5m_by_symbol: dict[str, pd.DataFrame] | None = None,
    max_hold_days: int = 5,
) -> dict[str, Any]:
    """Evaluate OPEN DailySelectionOutcome rows (and repair 1D lookback on recent Intraday rows using 5m bars)."""
    summary = {"evaluated": 0, "resolved": 0, "win_rate_pct": 0.0, "avg_return_pct": 0.0, "total_tracked": 0}
    try:
        from db.connection import SessionLocal, init_db
        from db.models import DailySelectionOutcome

        init_db()
        db = SessionLocal()
        try:
            all_candidates = db.query(DailySelectionOutcome).all()
            ohlcv_map = dict(daily_ohlcv_by_symbol or {})
            ohlcv_5m_map = dict(intraday_5m_by_symbol or {})

            for row in all_candidates:
                is_open = row.outcome_status == "OPEN"
                can_regrade_5m = (not is_open) and bool(ohlcv_5m_map) and _needs_5m_regrade(row)
                if not is_open and not can_regrade_5m:
                    continue

                sel_dt = pd.to_datetime(row.selection_date, errors="coerce")
                if pd.isna(sel_dt):
                    continue
                row_horizon = str(getattr(row, "horizon", None) or "INTRADAY").upper()

                fwd = pd.DataFrame()
                hold_cap = max_hold_days
                used_5m = False
                if row_horizon == "INTRADAY" and ohlcv_5m_map:
                    fwd_5m = _slice_intraday_forward_5m(
                        ohlcv_5m_map.get(row.symbol),
                        sel_dt.date(),
                        getattr(row, "exchange_timestamp", None),
                    )
                    if not fwd_5m.empty:
                        fwd = fwd_5m
                        hold_cap = len(fwd_5m)
                        used_5m = True

                if fwd.empty and is_open:
                    df = ohlcv_map.get(row.symbol)
                    if df is None or df.empty:
                        continue
                    work = df.copy()
                    work["timestamp"] = pd.to_datetime(work["timestamp"], errors="coerce")
                    if row_horizon == "INTRADAY":
                        fwd = work[work["timestamp"].dt.date >= sel_dt.date()].reset_index(drop=True)
                        hold_cap = 1
                    else:
                        fwd = work[work["timestamp"].dt.date > sel_dt.date()].reset_index(drop=True)
                        hold_cap = max_hold_days

                if fwd.empty:
                    continue
                summary["evaluated"] += 1
                res = evaluate_selection_forward_bars(
                    entry=row.entry_ref,
                    stop_loss=row.stop_loss,
                    target=row.target,
                    direction=row.direction,
                    forward_df=fwd,
                    max_hold_days=hold_cap,
                )
                if res["outcome_status"] != "OPEN":
                    row.outcome_status = res["outcome_status"]
                    row.exit_price = res.get("exit_price")
                    row.realized_return_pct = res.get("realized_return_pct")
                    row.mfe_pct = res.get("mfe_pct")
                    row.mae_pct = res.get("mae_pct")
                    row.evaluated_at = datetime.utcnow()
                    if used_5m:
                        _mark_5m_eval_mode(row)
                    summary["resolved"] += 1

            db.commit()

            all_rows = db.query(DailySelectionOutcome).order_by(DailySelectionOutcome.selection_date.desc(), DailySelectionOutcome.rank.asc()).all()
            summary["total_tracked"] = len(all_rows)
            closed = [r for r in all_rows if r.outcome_status != "OPEN" and r.realized_return_pct is not None]
            if closed:
                wins = sum(1 for r in closed if float(r.realized_return_pct) > 0)
                summary["win_rate_pct"] = round((wins / len(closed)) * 100.0, 1)
                summary["avg_return_pct"] = round(sum(float(r.realized_return_pct) for r in closed) / len(closed), 2)
                summary["resolved_count"] = len(closed)
            else:
                summary["resolved_count"] = 0
            summary["recent"] = [
                {
                    "selection_date": r.selection_date,
                    "rank": r.rank,
                    "symbol": r.symbol,
                    "sector": r.sector,
                    "horizon": str(getattr(r, "horizon", None) or "INTRADAY"),
                    "direction": r.direction,
                    "strategy": r.strategy,
                    "opportunity_score": r.opportunity_score,
                    "entry_ref": r.entry_ref,
                    "stop_loss": r.stop_loss,
                    "target": r.target,
                    "risk_reward": r.risk_reward,
                    "outcome_status": r.outcome_status,
                    "realized_return_pct": r.realized_return_pct,
                }
                for r in all_rows[:30]
            ]
        finally:
            db.close()

        from db.runtime_state import set_runtime_state
        set_runtime_state(METRICS_STATE_KEY, summary)
    except Exception as exc:
        logger.warning("[OutcomeTracker] Evaluation failed: %s", exc)
    return summary


async def resolve_open_selection_outcomes_async(max_symbols: int = 30) -> dict[str, Any]:
    """Fetch 5m & 1D OHLCV via central MarketDataRouter for open/unverified selections and resolve outcomes."""
    import asyncio
    from db.connection import SessionLocal, init_db
    from db.models import DailySelectionOutcome

    init_db()
    cutoff_date = (datetime.now(_IST).date() - timedelta(days=14)).isoformat()
    db = SessionLocal()
    try:
        rows = db.query(DailySelectionOutcome).order_by(DailySelectionOutcome.selection_date.desc()).all()
        open_syms: list[str] = []
        intraday_syms: list[str] = []
        seen_open: set[str] = set()
        seen_intra: set[str] = set()
        for r in rows:
            sym = str(r.symbol or "").upper()
            if not sym:
                continue
            if r.outcome_status == "OPEN" and sym not in seen_open:
                seen_open.add(sym)
                open_syms.append(sym)
            if (r.outcome_status == "OPEN" or (str(r.selection_date or "") >= cutoff_date and _needs_5m_regrade(r))) and str(getattr(r, "horizon", "") or "INTRADAY").upper() == "INTRADAY":
                if sym not in seen_intra:
                    seen_intra.add(sym)
                    intraday_syms.append(sym)
        open_syms = open_syms[:max_symbols]
        intraday_syms = intraday_syms[:max_symbols]
    finally:
        db.close()

    if not open_syms and not intraday_syms:
        return evaluate_selection_outcomes({})

    ohlcv_1d: dict[str, pd.DataFrame] = {}
    ohlcv_5m: dict[str, pd.DataFrame] = {}
    try:
        from data.router import get_default_router
        router = get_default_router()
        tasks = []
        keys = []
        if open_syms:
            tasks.append(router.get_batch_ohlcv(open_syms, period="1mo", interval="1d"))
            keys.append("1d")
        if intraday_syms:
            tasks.append(router.get_batch_ohlcv(intraday_syms, period="1mo", interval="5m"))
            keys.append("5m")
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for k, res in zip(keys, results):
            if isinstance(res, dict):
                if k == "1d":
                    ohlcv_1d = res
                else:
                    ohlcv_5m = res
    except Exception as exc:
        logger.warning("[OutcomeTracker] Batch router fetch for open selections failed: %s", exc)

    return evaluate_selection_outcomes(ohlcv_1d, intraday_5m_by_symbol=ohlcv_5m)


def resolve_open_selection_outcomes(max_symbols: int = 30) -> dict[str, Any]:
    """Synchronous wrapper to resolve open daily selection outcomes via MarketDataRouter."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            # Caller already in async context — caller should await resolve_open_selection_outcomes_async
            return evaluate_selection_outcomes({})
    except RuntimeError:
        pass
    return asyncio.run(resolve_open_selection_outcomes_async(max_symbols=max_symbols))


def run_walk_forward_validate(
    daily_ohlcv_by_symbol: dict[str, pd.DataFrame],
    evaluation_dates: list[str],
    *,
    sector_map: dict[str, str] | None = None,
    benchmark_symbol: str = "NIFTY 50",
    min_score: float = 55.0,
    max_hold_days: int = 3,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Point-in-time walk-forward backtest of the Dynamic Daily Stock Selector.
    For each historical date D:
      - Uses ONLY bars <= D to build Stage A baselines & Day D quotes
      - Selects 0–5 Stage C opportunities (allowing NO_TRADE days)
      - Evaluates realized outcome ONLY on bars > D (zero lookahead)
    """
    trade_returns: list[float] = []
    wins = 0
    losses = 0
    no_trade_days = 0
    sample_days: list[dict[str, Any]] = []

    norm_dfs: dict[str, pd.DataFrame] = {}
    for sym, df in daily_ohlcv_by_symbol.items():
        if df is not None and not df.empty and "timestamp" in df.columns:
            copy_df = df.copy()
            copy_df["timestamp"] = pd.to_datetime(copy_df["timestamp"], errors="coerce")
            copy_df = copy_df.dropna(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
            norm_dfs[sym] = copy_df

    for date_str in evaluation_dates:
        cur_date = pd.to_datetime(date_str).date()
        baselines: dict[str, dict[str, Any]] = {}
        quotes: dict[str, MarketQuote] = {}
        history_upto_d: dict[str, pd.DataFrame] = {}

        for sym, df in norm_dfs.items():
            sub_prior = df[df["timestamp"].dt.date < cur_date]
            sub_today = df[df["timestamp"].dt.date == cur_date]
            if len(sub_prior) < 20 or sub_today.empty:
                continue

            base = extract_symbol_baseline(sym, sub_prior, sector=(sector_map or {}).get(sym))
            if base:
                baselines[sym] = base

            bar = sub_today.iloc[-1]
            c_val = float(bar["close"])
            prev_c = float(sub_prior.iloc[-1]["close"])
            dt_utc = datetime.combine(cur_date, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
            q = MarketQuote(
                symbol=sym,
                price=c_val,
                open=float(bar["open"]),
                high=float(bar["high"]),
                low=float(bar["low"]),
                close=c_val,
                volume=float(bar["volume"]),
                source="WALK_FORWARD_EOD",
                fetched_at=dt_utc,
                regular_market_time=dt_utc,
                prev_close=prev_c,
                change_pct=round(((c_val - prev_c) / prev_c) * 100.0, 2) if prev_c > 0 else 0.0,
                data_age_seconds=0.0,
            )
            quotes[sym] = q
            history_upto_d[sym] = df[df["timestamp"].dt.date <= cur_date]

        symbols_pool = [s for s in baselines if s != benchmark_symbol]
        if not symbols_pool:
            continue

        stage_a_out = screen_broad_universe(
            symbols_pool,
            baselines=baselines,
            quotes=quotes,
            benchmark_quote=quotes.get(benchmark_symbol),
            sector_map=sector_map,
            premarket_mode=False,
            enforce_live_freshness=False,
        )
        stage_b_list = []
        for a_cand in stage_a_out["candidates"]:
            b_cand = _analyze_single_candidate_sync(a_cand, None, history_upto_d.get(a_cand.symbol))
            if b_cand is not None:
                stage_b_list.append(b_cand)

        stage_c = rank_and_select_final(
            stage_b_list,
            weights=weights,
            min_score=min_score,
            universe_stats=stage_a_out["stats"],
        )

        picks = stage_c.get("top_selections") or []
        if not picks:
            no_trade_days += 1
            sample_days.append({"date": date_str, "status": "NO_TRADE", "picks": []})
            continue

        day_records: list[dict[str, Any]] = []
        for p in picks:
            df_full = norm_dfs.get(p["symbol"])
            if df_full is None:
                continue
            fwd = df_full[df_full["timestamp"].dt.date > cur_date].reset_index(drop=True)
            res = evaluate_selection_forward_bars(
                entry=float(p["entry_ref"]),
                stop_loss=float(p["stop_loss"]),
                target=float(p["target"]),
                direction=str(p["direction"]),
                forward_df=fwd,
                max_hold_days=max_hold_days,
            )
            ret = res.get("realized_return_pct")
            if ret is not None:
                trade_returns.append(float(ret))
                if float(ret) > 0:
                    wins += 1
                elif float(ret) < 0:
                    losses += 1
            day_records.append({
                "symbol": p["symbol"],
                "sector": p["sector"],
                "score": p["opportunity_score"],
                "direction": p["direction"],
                "outcome": res.get("outcome_status"),
                "return_pct": ret,
            })
        sample_days.append({"date": date_str, "status": stage_c["status"], "picks": day_records})

    total_trades = len(trade_returns)
    gross_profit = sum(r for r in trade_returns if r > 0)
    gross_loss = abs(sum(r for r in trade_returns if r < 0))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    return {
        "evaluated_days": len(sample_days),
        "trade_days": len(sample_days) - no_trade_days,
        "no_trade_days": no_trade_days,
        "total_picks": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0,
        "avg_return_pct": round(sum(trade_returns) / total_trades, 2) if total_trades > 0 else 0.0,
        "profit_factor": profit_factor,
        "sample_days": sample_days[-10:],
    }
