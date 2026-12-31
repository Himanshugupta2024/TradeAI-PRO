"""
Comprehensive Regression Tests for Performance Intelligence + Data Integrity Engine.

Covers all 14 plan criteria without touching live tradeai_local.db:
  1. Gross vs Net P&L consistency (fees never double-counted)
  2. Exact reproduction of local forensic scenario (DOGEUSDT unmodeled + 4 NSE trades)
  3. Equity ledger math (Initial + Deposits - Withdrawals + Net Realized + Unrealized)
  4. Capital adjustments (DEPOSIT / WITHDRAWAL without fake drawdown)
  5. UNRECONCILED_EQUITY detection on ₹10L seed vs ₹5L initial_capital + ₹1,592.10 drift
  6. Breakeven classification (SBIN gross 0.0 -> net -398.25 -> LOSS across metrics & distribution)
  7. Small-sample tiers (5, 30, 100, 250)
  8. Zero-loss Profit Factor (None + zero_loss_flag=True)
  9. Sharpe/Sortino separating trade count from daily return obs (Dec 8 DOGEUSDT attribution)
 10. Drawdown analyzer (max/current/peak/trough/longest)
 11. Outlier dominance detection
 12. PerfTracker rolling P50/P95/P99, cache hit rate, DB latency, error rate & EventLoopMonitor
 13. memory_profiler (collect_gc=False skips EmptyWorkingSet, bounded history)
 14. Admin authorization (403 without key, 200 with key) on /api/observability/*
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from agents.analytics.performance_calculator import aggregate_trades_pnl, compute_trade_pnl
from agents.analytics.equity_ledger import build_equity_ledger
from agents.analytics.drawdown_analyzer import analyze_drawdown
from agents.analytics.sample_quality import classify_sample_tier, evaluate_sample_quality
from agents.analytics.performance_reconciliation import reconcile_equity_state
from utils.profiler import (
    get_observability_snapshot,
    record_api_request,
    record_cache,
    record_db_op,
    record_provider,
    reset_observability_metrics,
)
from utils.event_loop_monitor import (
    get_event_loop_telemetry,
    record_lag_sample_ms,
    reset_event_loop_metrics,
)
from utils.memory_profiler import (
    check_memory_guardrail,
    get_memory_telemetry_extended,
    record_rss_sample,
    reset_memory_history,
)


def _local_forensic_trades():
    return [
        {
            "id": 1, "symbol": "DOGEUSDT", "status": "CLOSED_TP", "signal_type": "MANUAL",
            "entry_price": 0.07123, "exit_price": 0.04857, "quantity": 20645.630146,
            "pnl": 2.1057938, "total_pnl": 43475.44, "net_pnl": 43475.44,
            "estimated_costs": 0.0, "cost_profile": "NONE", "fx_status": "ACTIVE",
            "quote_currency": "USDT", "exit_time": "2026-12-08T00:00:00+00:00",
        },
        {
            "id": 2, "symbol": "BHARTIARTL", "status": "CLOSED_TRAIL", "signal_type": "AUTONOMOUS",
            "total_pnl": -303.04, "net_pnl": -700.87, "estimated_costs": 397.83,
            "cost_profile": "delivery", "fx_status": "ACTIVE", "quote_currency": "INR",
            "exit_time": "2026-12-28T19:27:55.268932+05:30",
        },
        {
            "id": 3, "symbol": "HINDUNILVR", "status": "CLOSED_SL", "signal_type": "AUTONOMOUS",
            "total_pnl": 0.0, "net_pnl": -398.25, "estimated_costs": 398.25,
            "cost_profile": "delivery", "fx_status": "ACTIVE", "quote_currency": "INR",
            "exit_time": "2026-12-28T19:40:21.407018+05:30",
        },
        {
            "id": 4, "symbol": "ICICIBANK", "status": "CLOSED_TRAIL", "signal_type": "AUTONOMOUS",
            "total_pnl": -345.64, "net_pnl": -743.41, "estimated_costs": 397.77,
            "cost_profile": "delivery", "fx_status": "ACTIVE", "quote_currency": "INR",
            "exit_time": "2026-12-28T19:27:55.400438+05:30",
        },
        {
            "id": 5, "symbol": "SBIN", "status": "CLOSED_SL", "signal_type": "AUTONOMOUS",
            "total_pnl": 0.0, "net_pnl": -398.25, "estimated_costs": 398.25,
            "cost_profile": "delivery", "fx_status": "ACTIVE", "quote_currency": "INR",
            "exit_time": "2026-12-28T19:40:21.422929+05:30",
        },
    ]


def test_canonical_pnl_consistency_and_no_double_count():
    trades = _local_forensic_trades()
    agg = aggregate_trades_pnl(trades, open_unrealized_inr=0.0)

    # Exact forensic totals: Gross = +42,826.76, Costs = 1,592.10, Net = +41,234.66
    assert agg["gross_pnl"] == 42826.76
    assert agg["total_costs"] == 1592.10
    assert agg["net_realized_pnl"] == 41234.66
    assert agg["cost_coverage"] == "PARTIAL_UNMODELED"
    assert agg["unmodeled_cost_trade_ids"] == [1]

    # SBIN & HINDUNILVR gross 0.0 become LOSS (-398.25 net) consistently
    assert agg["wins"] == 1
    assert agg["losses"] == 4
    assert agg["breakevens"] == 0

    # Aggregation sums must all equal net_realized_pnl
    monthly_sum = round(sum(m["pnl"] for m in agg["monthly_pnl"]), 2)
    sym_sum = round(sum(s["net_pnl"] for s in agg["symbol_breakdown"]), 2)
    strat_sum = round(sum(s["net_pnl"] for s in agg["strategy_breakdown"]), 2)
    assert monthly_sum == sym_sum == strat_sum == agg["net_realized_pnl"]

    # DOGEUSDT Dec 8 UTC -> 2026-12-08 IST (NOT lumped into 2026-12-28)
    assert "2026-12-08" in agg["daily_pnl"]
    assert "2026-12-28" in agg["daily_pnl"]
    assert agg["daily_pnl"]["2026-12-08"] == 43475.44
    assert agg["daily_pnl"]["2026-12-28"] == -2240.78


def test_single_trade_breakeven_and_funding_costs():
    b_be = compute_trade_pnl({
        "id": 9, "symbol": "TCS", "status": "CLOSED_SL",
        "total_pnl": 100.0, "estimated_costs": 90.0, "funding_inr": 10.0,
        "cost_profile": "intraday", "quote_currency": "INR",
    })
    assert b_be.gross_pnl_inr == 100.0
    assert b_be.total_costs_inr == 100.0
    assert b_be.net_pnl_inr == 0.0
    assert b_be.classification == "BREAKEVEN"


def test_equity_ledger_capital_events_and_reconciliation():
    trades = _local_forensic_trades()
    agg = aggregate_trades_pnl(trades)
    ledger = build_equity_ledger(
        initial_capital=500000.0,
        closed_trades=trades,
        capital_events=[
            {"type": "DEPOSIT", "amount": 50000.0, "timestamp": "2026-12-09T10:00:00+05:30"},
            {"type": "WITHDRAWAL", "amount": 20000.0, "timestamp": "2026-12-10T10:00:00+05:30"},
        ],
        unrealized_pnl=1000.0,
    )
    # 500,000 + 50,000 - 20,000 + 41,234.66 + 1,000 = 572,234.66
    assert ledger["ledger_equity"] == 572234.66
    assert ledger["cash_equity"] == 571234.66

    # Forensic unreconciled check (without capital_events)
    ledger_raw = build_equity_ledger(initial_capital=500000.0, closed_trades=trades)
    assert ledger_raw["cash_equity"] == 541234.66
    recon = reconcile_equity_state(
        ledger=ledger_raw,
        persisted_capital=542826.76,
        persisted_equity_history=[
            {"timestamp": "2026-12-07T18:55:40+05:30", "equity": 1000000.0},
            {"timestamp": "2026-12-08T00:00:00+00:00", "equity": 543475.44},
        ],
        persisted_daily_pnl={"2026-12-28": 42826.76},
        canonical_daily_pnl=agg["daily_pnl"],
        unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
    )
    assert recon["status"] == "UNRECONCILED_EQUITY"
    codes = {d["code"] for d in recon["discrepancies"]}
    assert "SEED_CAPITAL_MISMATCH" in codes
    assert "UNPOSTED_TRADING_COSTS" in codes
    assert "DAILY_PNL_DATE_MISMATCH" in codes
    assert "PARTIAL_UNMODELED_COSTS" in codes
    assert recon["cash_delta_inr"] == 1592.10


def test_drawdown_analyzer_from_authoritative_curve():
    curve = [
        {"timestamp": "2026-12-07T09:15:00+05:30", "event_type": "INITIAL_CAPITAL", "equity": 500000.0},
        {"timestamp": "2026-12-07T10:30:00+05:30", "event_type": "TRADE_CLOSE", "equity": 543475.44},
        {"timestamp": "2026-12-07T12:00:00+05:30", "event_type": "TRADE_CLOSE", "equity": 542774.57},
        {"timestamp": "2026-12-07T14:45:00+05:30", "event_type": "TRADE_CLOSE", "equity": 541234.66},
    ]
    dd = analyze_drawdown(curve)
    assert dd["peak_equity"] == 543475.44
    assert dd["max_drawdown_inr"] == 2240.78
    assert dd["current_drawdown_inr"] == 2240.78
    assert dd["longest_dd_trades"] == 2
    assert dd["peak_timestamp"] == "2026-12-07T10:30:00+05:30"
    assert dd["trough_timestamp"] == "2026-12-07T14:45:00+05:30"
    assert dd["excluded_malformed_count"] == 0


def test_sample_quality_tiers_zero_loss_and_outliers():
    assert classify_sample_tier(5) == "INSUFFICIENT_SAMPLE"
    assert classify_sample_tier(30) == "LOW_CONFIDENCE"
    assert classify_sample_tier(100) == "PROVISIONAL"
    assert classify_sample_tier(250) == "BETTER_VALIDATION_SAMPLE"

    # Zero-loss Profit Factor
    sq_zero = evaluate_sample_quality([100.0, 200.0], [100.0, 200.0], [], {"2026-12-01": 100.0, "2026-12-02": 200.0}, 100000.0)
    assert sq_zero["profit_factor"] is None
    assert sq_zero["zero_loss_flag"] is True

    # Outlier dominance (DOGEUSDT scenario)
    trades = _local_forensic_trades()
    agg = aggregate_trades_pnl(trades)
    sq = evaluate_sample_quality(
        net_pnls=agg["net_pnls"],
        win_pnls=agg["win_pnls"],
        loss_pnls=agg["loss_pnls"],
        daily_pnl_map=agg["daily_pnl"],
        initial_capital=500000.0,
        unmodeled_cost_count=1,
    )
    assert sq["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert sq["is_reliable"] is False
    assert sq["sample_size_trades"] == 5
    assert sq["return_observations_count"] == 2
    assert sq["sharpe_basis"] == "DAILY_ANNUALIZED_FEW_OBS"
    assert sq["sharpe_reliable"] is False
    assert sq["outlier_analysis"]["outlier_dominated"] is True
    assert sq["outlier_analysis"]["sign_flipped_without_best"] is True
    assert sq["outlier_analysis"]["net_pnl_excluding_best_trade_inr"] == -2240.78


def test_profiler_ring_buffers_and_event_loop_monitor():
    reset_observability_metrics()
    reset_event_loop_metrics()

    for ms in (10.0, 20.0, 30.0, 40.0, 200.0):
        record_api_request("/api/signals/all", 200 if ms < 200 else 500, ms)
    record_db_op("signals_runtime_state", 4.5, error=False)
    record_provider("dexscreener", 120.0, error=False)
    record_cache("signals_all", True)
    record_cache("signals_all", True)
    record_cache("signals_all", False)

    snap = get_observability_snapshot()
    assert snap["api"]["total_requests"] == 5
    assert snap["api"]["total_errors"] == 1
    assert snap["api"]["error_rate_pct"] == 20.0
    assert snap["api"]["slow_count"] == 1
    assert snap["api"]["p95_ms"] == 200.0
    assert snap["cache"]["hit_rate_pct"] == 66.7
    assert snap["database"]["p50_ms"] == 4.5
    assert snap["providers"]["dexscreener"]["p50_ms"] == 120.0

    record_lag_sample_ms(5.0)
    record_lag_sample_ms(125.0)
    loop = get_event_loop_telemetry()
    assert loop["samples"] == 2
    assert loop["stalls_over_100ms"] == 1
    assert loop["max_lag_ms"] == 125.0


def test_memory_profiler_non_gc_and_extended_history(monkeypatch):
    reset_memory_history()
    called_gc = []
    import utils.memory_profiler as mp

    monkeypatch.setattr(mp, "get_process_rss_mb", lambda collect_gc=True: (called_gc.append(collect_gc) or 195.5))
    guard = check_memory_guardrail(collect_gc=False)
    assert guard["current_rss_mb"] == 195.5
    assert guard["is_safe"] is True
    assert called_gc == [False]

    ext = get_memory_telemetry_extended()
    assert ext["peak_rss_mb"] == 195.5
    assert ext["caches"]["basis"] == "ENTRY_COUNTS_ONLY"
    assert len(ext["history"]) == 1


def test_observability_routes_require_admin_and_return_no_store(monkeypatch):
    from server import app

    monkeypatch.setenv("ADMIN_API_KEY", "obs_secret_key_99")
    client = TestClient(app)

    r_unauth = client.get("/api/observability/summary")
    assert r_unauth.status_code in (401, 403)
    assert "no-store" in (r_unauth.headers.get("Cache-Control") or "")

    r_mem_unauth = client.get("/api/observability/memory")
    assert r_mem_unauth.status_code in (401, 403)

    headers = {"X-Admin-Key": "obs_secret_key_99"}
    r_ok = client.get("/api/observability/summary", headers=headers)
    assert r_ok.status_code == 200
    assert "no-store" in (r_ok.headers.get("Cache-Control") or "")
    body = r_ok.json()
    assert "api" in body and "event_loop" in body and "memory" in body

    r_mem = client.get("/api/observability/memory", headers=headers)
    assert r_mem.status_code == 200
    assert r_mem.json()["limit_mb"] == 512.0

    # Trading performance & reconciliation endpoints remain read-only & consistent
    r_perf = client.get("/api/performance")
    assert r_perf.status_code == 200
    p = r_perf.json()
    assert p["metrics"]["losing_trades"] == p["trade_distribution"]["losses"]
    assert p["metrics"]["breakeven_trades"] == p["trade_distribution"]["breakevens"]
    assert p["metrics"]["winning_trades"] == p["trade_distribution"]["wins"]
    assert "sample_quality" in p and "equity_reconciliation" in p

    r_recon = client.get("/api/performance/reconciliation")
    assert r_recon.status_code == 200
    assert "no-store" in (r_recon.headers.get("Cache-Control") or "")
    assert "reconciliation" in r_recon.json()

    # Track Record & Performance Net P&L parity + admin export gate
    r_tr = client.get("/api/track-record")
    assert r_tr.status_code == 200
    tr = r_tr.json()
    assert tr["category"] == "PAPER_FORWARD"
    assert tr["net_pnl"] == p["metrics"]["net_pnl"]
    assert tr["max_drawdown"] == p["metrics"]["max_drawdown"]
    assert tr["reconciliation_status"] == p["equity_reconciliation"]["status"]

    r_exp_noauth = client.get("/api/track-record/export?format=csv")
    assert r_exp_noauth.status_code in (401, 403)
    r_exp_csv = client.get("/api/track-record/export?format=csv", headers=headers)
    assert r_exp_csv.status_code == 200
    assert "PAPER_TRADING_ONLY" in r_exp_csv.text

    # Filtered endpoint reconciles identically
    r_filt = client.get("/api/performance/filtered?outcome=LOSS")
    assert r_filt.status_code == 200
    f_body = r_filt.json()
    assert f_body["summary"]["wins"] == 0
    assert f_body["summary"]["losses"] == p["metrics"]["losing_trades"]

