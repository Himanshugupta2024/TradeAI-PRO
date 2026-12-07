"""The EOD self-learning review must run even when the scanner cycle never fires.

On 2026-11-09 the feed reported ``last_eod_review: null`` for the whole session:
the review was only reachable from the GitHub-scheduled cycle, so when those
runs were dropped the weights never adapted. These tests pin the window/day
rules that make the API-side supervisor safe to run every few minutes.
"""

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.learning_scheduler import _IST, should_run_review  # noqa: E402


def _ist(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=_IST)


def test_runs_inside_the_weekday_window():
    now = _ist(2026, 11, 9, 15, 50)  # Monday
    assert should_run_review(now, None) == (True, "in_window")


def test_skips_before_the_window():
    now = _ist(2026, 11, 9, 15, 30)
    assert should_run_review(now, None) == (False, "before_window")


def test_skips_after_the_window():
    now = _ist(2026, 11, 9, 17, 0)
    assert should_run_review(now, None) == (False, "after_window")


def test_skips_weekends():
    now = _ist(2026, 11, 7, 15, 50)  # Saturday
    assert should_run_review(now, None) == (False, "weekend")


def test_does_not_run_twice_in_a_day():
    now = _ist(2026, 11, 9, 16, 10)
    assert should_run_review(now, "2026-11-09") == (False, "already_ran_today")


def test_runs_again_the_next_day():
    now = _ist(2026, 11, 10, 15, 50)
    assert should_run_review(now, "2026-11-09") == (True, "in_window")


def test_next_day_picks_universe_prioritizes_dynamic_selector(monkeypatch):
    from agents.market_intelligence import next_day_picks as ndp

    fake_snap = {
        "swing_rankings": [{"symbol": "WOCKPHARMA"}, {"symbol": "FLUOROCHEM"}],
        "intraday_rankings": [{"symbol": "CUPID"}],
    }
    monkeypatch.setattr("agents.selector.reselector.load_daily_selection_snapshot", lambda: fake_snap)
    monkeypatch.setattr("db.swing_store.load_latest_scan", lambda: None)
    monkeypatch.setattr("agents.selector.universe.resolve_dynamic_nse_universe", lambda: (["RELIANCE", "WOCKPHARMA"], {}))

    pool = ndp._resolve_research_universe(limit=10)
    assert pool[:3] == ["WOCKPHARMA", "FLUOROCHEM", "CUPID"]


def test_overview_fallback_uses_dynamic_selector_when_swing_stale(monkeypatch):
    import api.service as svc

    today_str = datetime.now(_IST).date().isoformat()
    stale_swing = {"scan_date": "2026-01-01", "setups": [{"symbol": "OLD"}]}
    dyn_snap = {
        "selection_date": today_str,
        "swing_rankings": [{
            "symbol": "WOCKPHARMA",
            "direction": "LONG",
            "horizon": "SWING",
            "opportunity_score": 85.8,
            "entry_ref": 2508.2,
            "stop_loss": 2350.48,
            "target": 2792.1,
            "risk_reward": 1.8,
            "selection_explanation": "10D Breakout",
        }],
    }
    monkeypatch.setattr(svc, "_swing_cache", stale_swing)
    res = svc._ensure_top_setups_fallback({"top_setups": [], "dynamic_selector": dyn_snap})
    assert len(res["top_setups"]) == 1
    assert res["top_setups"][0]["symbol"] == "WOCKPHARMA"
    assert res["ranking_meta"]["fallback_source"] == "dynamic_selector"
    assert res["ranking_meta"]["stale_scan_rejected"] is False


def test_eod_feeds_freshness_dispatches_stale_nightly_swing(monkeypatch):
    import asyncio
    from api import cycle_scheduler
    from api.learning_scheduler import ensure_post_close_eod_feeds_fresh

    dispatched = []

    async def _fake_dispatch(wf, inputs=None):
        dispatched.append((wf, inputs))
        return {"ok": True}

    monkeypatch.setattr("db.swing_store.load_latest_scan", lambda: {"scan_date": "2026-12-03"})
    monkeypatch.setattr(cycle_scheduler, "dispatch_workflow", _fake_dispatch)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: {"source_session_date": "2026-12-07"})
    val_calls = []
    monkeypatch.setattr(
        "agents.ai_engine.backtest_validator.precompute_validation_summaries",
        lambda *a, **kw: (val_calls.append(True) or {"ok": True, "updated": 8, "symbols": ["RELIANCE"]}),
    )

    state = {}
    now = _ist(2026, 12, 7, 16, 15)
    changed = asyncio.run(ensure_post_close_eod_feeds_fresh(now, state))
    assert changed is True
    assert dispatched == [("nightly_swing_scan.yml", {"universe": "nifty500", "ignore_holiday": "false"})]
    assert state["last_swing_dispatch_date"] == "2026-12-07"
    assert state["last_validation_precompute_date"] == "2026-12-07"
    assert val_calls == [True]

