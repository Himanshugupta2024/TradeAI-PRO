"""Run the EOD self-learning review from the always-on API process.

Why this exists
---------------
The daily review (Bayesian weight adaptation) used to be reachable only from
inside ``scripts/autonomous_cycle.py``, which runs on a GitHub Actions schedule.
When GitHub drops those runs the cycle never executes, so the review never runs
either — even though closed trades are already sitting in the database. On
2026-11-09 the feed reported ``last_eod_review: null`` all day: the learning
loop had nothing to do with the market, it was simply never triggered.

This supervisor calls the same daemon method on a timer, so self-learning keeps
working independently of the scanner. It is deliberately cheap: a time-window
check every few minutes and one review per day, guarded by a database marker so
a restart cannot double-adapt the weights.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from config.logger import get_logger

log = get_logger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

TICK_SEC = 300
STATE_KEY = "eod_review:last_run:v1"

# Standard post-market review window: 15:45-16:30 IST on weekdays.
WINDOW_START_MIN = 15 * 60 + 45
WINDOW_END_MIN = 16 * 60 + 30


def _flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def should_run_review(now_ist: datetime, last_review_date: Optional[str], allow_catchup: Optional[bool] = None) -> tuple[bool, str]:
    """Decide whether the EOD review should run right now.

    Pure function so the window/day rules stay testable without a database or
    clock dependency.
    """
    if now_ist.weekday() >= 5:
        return False, "weekend"
    minutes = now_ist.hour * 60 + now_ist.minute
    if minutes < WINDOW_START_MIN:
        return False, "before_window"
    
    catchup_enabled = allow_catchup if allow_catchup is not None else (
        os.getenv("EOD_REVIEW_ALLOW_CATCHUP", "false").lower() in ("1", "true", "yes", "on")
    )
    if not catchup_enabled and minutes > WINDOW_END_MIN:
        return False, "after_window"
    today = now_ist.date().isoformat()
    if last_review_date == today:
        return False, "already_ran_today"
    return True, "in_window"


def should_run_market_review(
    market: str,
    now_utc: datetime,
    last_review_date: Optional[str],
) -> tuple[bool, str]:
    """Market-calendar-aware, idempotent review check (24/7 Crypto incl. weekends!)."""
    ref_utc = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    mkt = str(market or "").strip().upper()
    if mkt == "CRYPTO":
        today_utc = ref_utc.date().isoformat()
        if last_review_date == today_utc:
            return False, "already_ran_today"
        # Daily review after 00:10 UTC (catch-up allowed all day, 7 days/week)
        if (ref_utc.hour * 60 + ref_utc.minute) < 10:
            return False, "before_window"
        return True, "in_window"
    if mkt in ("FOREX", "COMMODITY"):
        # Mon-Fri UTC calendar (skip Saturday/Sunday closed market days)
        if ref_utc.weekday() >= 5:
            return False, "weekend"
        today_utc = ref_utc.date().isoformat()
        if last_review_date == today_utc:
            return False, "already_ran_today"
        if (ref_utc.hour * 60 + ref_utc.minute) < 15:
            return False, "before_window"
        return True, "in_window"
    # NSE-family markets (ORDERBLOCK, FNO, INDEX_MOVERS) use IST weekday post-close rules
    return should_run_review(ref_utc.astimezone(_IST), last_review_date, allow_catchup=(ref_utc.astimezone(_IST).hour >= 16))


def run_market_weight_reviews(now_utc: Optional[datetime] = None, state: Optional[dict] = None) -> dict[str, Any]:
    """Run due isolated per-market weight reviews (CRYPTO 24/7, FOREX/COMMODITY weekdays)."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    st = state if isinstance(state, dict) else {}
    by_mkt = st.setdefault("by_market", {})
    results: dict[str, Any] = {}
    try:
        from agents.analytics.feedback_loop import FeedbackAnalyser, WeightAdapter
        analyser = FeedbackAnalyser()
        adapter = WeightAdapter()
    except Exception as exc:
        return {"error": str(exc)}

    for mkt in ("CRYPTO", "FOREX", "COMMODITY"):
        last_dt = (by_mkt.get(mkt) or {}).get("last_review_date") if isinstance(by_mkt.get(mkt), dict) else None
        due, reason = should_run_market_review(mkt, ref_utc, last_dt)
        if not due:
            results[mkt] = {"ran": False, "reason": reason}
            continue
        try:
            ins = analyser.run(asset_class=mkt)
            new_w = adapter.update_market_weights(mkt, ins)
            day_str = ref_utc.date().isoformat()
            by_mkt[mkt] = {
                "last_review_date": day_str,
                "last_review_at": ref_utc.isoformat(),
                "total_trades": new_w.get("_total_trades", 0),
                "learning_state": new_w.get("_learning_state", "COLD_START"),
            }
            results[mkt] = {"ran": True, "reason": reason, "total_trades": new_w.get("_total_trades", 0)}
        except Exception as exc:
            results[mkt] = {"ran": False, "reason": f"error:{exc}"}
    return results


def _read_state() -> dict:
    try:
        from db.runtime_state import get_runtime_state

        state = get_runtime_state(STATE_KEY)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state(STATE_KEY, state)
    except Exception as exc:
        log.debug("[eod-review] state persist skipped: %s", exc)


def _run_review() -> Optional[dict]:
    """Execute the daemon review synchronously (call via asyncio.to_thread)."""
    from agents.execution.autonomous_daemon import get_autonomous_daemon

    return get_autonomous_daemon().check_daily_eod_review()


def _fetch_daily_candle_for_date(symbol: str, target_date: str, fetch_ohlcv_fn=None) -> Optional[dict[str, float]]:
    """Fetch {open, high, low, close} for `symbol` on `target_date` (YYYY-MM-DD)."""
    try:
        import pandas as pd
        if fetch_ohlcv_fn is not None:
            df = fetch_ohlcv_fn(symbol)
        else:
            from agents.market_intelligence.nse_fetcher import fetch_arbitrary_symbol
            df = fetch_arbitrary_symbol(symbol, "1mo", "1d")
        if df is None or df.empty:
            return None

        work = df.copy()
        if "timestamp" in work.columns:
            dates = pd.to_datetime(work["timestamp"], errors="coerce").dt.strftime("%Y-%m-%d")
        elif isinstance(work.index, pd.DatetimeIndex):
            dates = work.index.to_series().dt.strftime("%Y-%m-%d")
        else:
            return None

        match = work[dates == target_date]
        if match.empty:
            return None
        row = match.iloc[-1]
        return {
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
        }
    except Exception as exc:
        log.debug("[eod-review] daily candle fetch skipped for %s@%s: %s", symbol, target_date, exc)
        return None


def _resolve_next_day_picks_eod(today_ist: str, fetch_ohlcv_fn=None) -> dict[str, Any]:
    """Resolve matured Next-Day Picks reports post-close using daily OHLCV."""
    try:
        from agents.market_intelligence import next_day_picks as ndp
    except ImportError as exc:
        log.debug("[eod-review] next_day_picks unavailable: %s", exc)
        return {"status": "unavailable", "resolved_reports": 0, "resolved_picks": 0}

    auto_fn = getattr(ndp, "auto_resolve_pending_reports", None)
    if callable(auto_fn):
        try:
            res = auto_fn()
            return res if isinstance(res, dict) else {"status": "ok", "result": res}
        except Exception as exc:
            log.warning("[eod-review] auto_resolve_pending_reports failed: %s", exc)
            return {"status": "error", "error": str(exc), "resolved_reports": 0}

    resolve_fn = getattr(ndp, "resolve_report_outcomes", None)
    if not callable(resolve_fn):
        return {"status": "unavailable", "resolved_reports": 0, "resolved_picks": 0}

    candidate_ids: list[str] = []
    try:
        history = ndp.get_next_day_picks_history() or []
        for entry in history:
            if isinstance(entry, dict) and entry.get("report_id"):
                candidate_ids.append(str(entry["report_id"]))
    except Exception:
        pass

    try:
        from db.runtime_state import get_runtime_state
        latest = get_runtime_state(getattr(ndp, "STATE_KEY_LATEST", "next_day_picks:latest:v1"))
        if isinstance(latest, dict) and latest.get("report_id"):
            rid = str(latest["report_id"])
            if rid not in candidate_ids:
                candidate_ids.insert(0, rid)
    except Exception:
        pass

    resolved_reports = 0
    resolved_picks = 0
    for rid in candidate_ids[:10]:
        try:
            rep = ndp.get_next_day_pick_by_id(rid)
            if not isinstance(rep, dict):
                continue
            target_dt = str(rep.get("target_session_date") or "")
            if not target_dt or target_dt > today_ist:
                continue
            picks = rep.get("picks") or []
            pending_syms = [
                str(p["symbol"])
                for p in picks
                if isinstance(p, dict)
                and p.get("symbol")
                and str(p.get("outcome_status") or "PENDING").upper() in ("", "PENDING")
            ]
            if not pending_syms:
                continue

            candles: dict[str, dict[str, float]] = {}
            for sym in pending_syms:
                c = _fetch_daily_candle_for_date(sym, target_dt, fetch_ohlcv_fn=fetch_ohlcv_fn)
                if c:
                    candles[sym] = c
            if not candles:
                continue

            out = resolve_fn(rid, candles)
            if isinstance(out, dict) and out.get("ok"):
                resolved_reports += 1
                resolved_picks += int(out.get("resolved_count", 0) or 0)
        except Exception as exc:
            log.debug("[eod-review] report resolution skipped for %s: %s", rid, exc)

    return {
        "status": "ok",
        "resolved_reports": resolved_reports,
        "resolved_picks": resolved_picks,
    }


def run_post_close_learning_cycle(
    now_ist: Optional[datetime] = None,
    *,
    fetch_ohlcv_fn=None,
) -> dict[str, Any]:
    """
    Execute the full post-close EOD learning loop:
      1. TradeOutcome delta backfill + WeightAdapter Bayesian update (daemon review)
      2. Prediction outcome resolution (`prediction_outcomes:v1` -> `ensemble.record_prediction_outcome`)
      3. Next-Day Picks outcome resolution (`next_day_picks.resolve_report_outcomes`)
    """
    ref_ist = now_ist or datetime.now(_IST)
    today_ist = ref_ist.date().isoformat()

    review: Optional[dict] = None
    try:
        review = _run_review()
    except Exception as exc:
        log.warning("[eod-review] daemon review failed: %s", exc)

    pred_res: dict[str, Any] = {"symbols_checked": 0, "resolved_count": 0, "ensemble_updates": 0}
    try:
        from agents.ai_engine.prediction_engine import resolve_pending_prediction_outcomes
        pred_res = resolve_pending_prediction_outcomes(fetch_ohlcv_fn=fetch_ohlcv_fn)
    except Exception as exc:
        log.warning("[eod-review] prediction outcome resolution skipped: %s", exc)
        pred_res = {"status": "error", "error": str(exc)}

    picks_res: dict[str, Any] = {"resolved_reports": 0, "resolved_picks": 0}
    try:
        picks_res = _resolve_next_day_picks_eod(today_ist, fetch_ohlcv_fn=fetch_ohlcv_fn)
    except Exception as exc:
        log.warning("[eod-review] next-day picks outcome resolution skipped: %s", exc)
        picks_res = {"status": "error", "error": str(exc)}

    selector_res: dict[str, Any] = {"evaluated": 0, "resolved": 0}
    try:
        from agents.selector.outcome_tracker import resolve_open_selection_outcomes

        if fetch_ohlcv_fn is None:
            selector_res = resolve_open_selection_outcomes()
    except Exception as exc:
        log.warning("[eod-review] dynamic selector outcome resolution skipped: %s", exc)
        selector_res = {"status": "error", "error": str(exc)}

    return {
        "review": review,
        "prediction_resolution": pred_res,
        "picks_resolution": picks_res,
        "selector_resolution": selector_res,
    }


async def ensure_post_close_eod_feeds_fresh(now_ist: datetime, state: dict) -> bool:
    """After 16:05 IST on weekdays, dispatch stale Nightly Swing Scan and refresh Next-Day Picks."""
    if now_ist.weekday() >= 5 or (now_ist.hour * 60 + now_ist.minute) < (16 * 60 + 5):
        return False

    today_ist = now_ist.date().isoformat()
    changed = False

    # 1. Dispatch nightly_swing_scan.yml via GitHub API if SwingSpectrum DB scan is stale
    if state.get("last_swing_dispatch_date") != today_ist:
        try:
            def _load_swing_date() -> str:
                from db import swing_store
                latest = swing_store.load_latest_scan()
                return str((latest or {}).get("scan_date") or "")[:10]

            swing_date = await asyncio.to_thread(_load_swing_date)
            if swing_date == today_ist:
                state["last_swing_dispatch_date"] = today_ist
                changed = True
            else:
                from api.cycle_scheduler import dispatch_workflow
                res = await dispatch_workflow("nightly_swing_scan.yml", {"universe": "nifty500", "ignore_holiday": "false"})
                if res.get("ok"):
                    state["last_swing_dispatch_date"] = today_ist
                    state["last_swing_dispatch_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True
                    log.info("[eod-review] dispatched stale nightly_swing_scan.yml for %s (was %s)", today_ist, swing_date or "none")
        except Exception as exc:
            log.debug("[eod-review] nightly swing dispatch check skipped: %s", exc)

    # 2. Refresh Next-Day Picks snapshot cleanly if source_session_date is behind today_ist
    if state.get("last_picks_refresh_date") != today_ist:
        try:
            def _check_or_gen_picks() -> str:
                from db.runtime_state import get_runtime_state
                from agents.market_intelligence.next_day_picks import STATE_KEY_LATEST, generate_next_day_picks

                latest_ndp = get_runtime_state(STATE_KEY_LATEST)
                src_dt = str((latest_ndp or {}).get("source_session_date") or "")[:10] if isinstance(latest_ndp, dict) else ""
                if src_dt == today_ist:
                    return "already_fresh"
                rep = generate_next_day_picks(now_ist=now_ist, force_refresh=True)
                return str((rep or {}).get("status") or "generated")

            picks_stat = await asyncio.to_thread(_check_or_gen_picks)
            state["last_picks_refresh_date"] = today_ist
            state["last_picks_refresh_status"] = picks_stat
            changed = True
        except Exception as exc:
            log.debug("[eod-review] next-day picks auto-refresh skipped: %s", exc)

    # 3. Precompute & persist walk-forward validation summaries for LIGHTWEIGHT_API_MODE=true
    if state.get("last_validation_precompute_date") != today_ist:
        try:
            def _check_or_precompute_validation() -> str:
                from db.runtime_state import get_runtime_state
                from agents.ai_engine.backtest_validator import (
                    VALIDATION_SUMMARY_KEY,
                    precompute_validation_summaries,
                )

                stored = get_runtime_state(VALIDATION_SUMMARY_KEY)
                latest_eval = ""
                sym_count = 0
                if isinstance(stored, dict):
                    sym_count = len(stored.get("by_symbol") or {}) if isinstance(stored.get("by_symbol"), dict) else 0
                    latest = stored.get("latest")
                    if isinstance(latest, dict):
                        latest_eval = str(latest.get("evaluated_at") or "")[:10]
                if latest_eval == today_ist and sym_count >= 6:
                    return "already_fresh"
                res = precompute_validation_summaries()
                return f"updated:{int((res or {}).get('updated') or 0)}"

            val_stat = await asyncio.to_thread(_check_or_precompute_validation)
            state["last_validation_precompute_date"] = today_ist
            state["last_validation_precompute_status"] = val_stat
            changed = True
        except Exception as exc:
            log.debug("[eod-review] validation summary precompute skipped: %s", exc)

    return changed


async def run_review_scheduler_loop() -> None:
    """Check the review window every few minutes for the life of the process."""
    await asyncio.sleep(45)  # let startup hydration settle
    while True:
        try:
            if not _flag("EOD_REVIEW_SCHEDULER_ENABLED", True):
                await asyncio.sleep(TICK_SEC)
                continue

            now_ist = datetime.now(_IST)
            state = await asyncio.to_thread(_read_state)
            is_evening = now_ist.hour >= 16
            should_run, reason = should_run_review(now_ist, state.get("last_review_date"), allow_catchup=is_evening)

            if should_run:
                cycle_res: dict[str, Any] = await asyncio.to_thread(run_post_close_learning_cycle, now_ist)
                review = cycle_res.get("review")
                pred_res = cycle_res.get("prediction_resolution")
                picks_res = cycle_res.get("picks_resolution")

                if isinstance(review, dict) and review:
                    state.update(
                        {
                            "last_review_date": now_ist.date().isoformat(),
                            "last_review_at": datetime.now(timezone.utc).isoformat(),
                            "last_review": {
                                "trades": review.get("today_trade_count"),
                                "win_rate": review.get("today_win_rate"),
                                "pnl_pct": review.get("today_total_pnl_pct"),
                                "best_signal_type": review.get("best_signal_type"),
                            },
                            "prediction_resolution": pred_res,
                            "picks_resolution": picks_res,
                        }
                    )
                    await asyncio.to_thread(_write_state, state)
                    log.info(
                        "[eod-review] self-learning review completed: trades=%s win_rate=%s pred_resolved=%s picks_resolved=%s",
                        review.get("today_trade_count"),
                        review.get("today_win_rate"),
                        (pred_res or {}).get("resolved_count"),
                        (picks_res or {}).get("resolved_picks"),
                    )
                else:
                    state["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
                    state["last_attempt_reason"] = "no_review_returned"
                    state["prediction_resolution"] = pred_res
                    state["picks_resolution"] = picks_res
                    await asyncio.to_thread(_write_state, state)

            if await ensure_post_close_eod_feeds_fresh(now_ist, state):
                await asyncio.to_thread(_write_state, state)

            # 24/7 market-aware isolated learning reviews (Crypto runs Sat/Sun too!)
            mkt_res = await asyncio.to_thread(run_market_weight_reviews, datetime.now(timezone.utc), state)
            if any(isinstance(v, dict) and v.get("ran") for v in (mkt_res or {}).values()):
                await asyncio.to_thread(_write_state, state)
            # Outside the window there is nothing to persist: a write every tick
            # would just churn the runtime_state table.
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[eod-review] supervisor tick failed: %s", exc)

        await asyncio.sleep(TICK_SEC)
