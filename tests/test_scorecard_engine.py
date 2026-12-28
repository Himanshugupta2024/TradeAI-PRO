"""Tests for Batch 2: Pre-/Post-Trade Scorecard v2, zero replay mixing, and AI drift/weights."""
from __future__ import annotations

from starlette.testclient import TestClient

from agents.analytics.scorecard_engine import (
    build_scorecard_v2,
    score_post_trade,
    score_pre_trade,
)


def test_pre_trade_score_explainable_and_never_win_prob():
    res = score_pre_trade({
        "structure": 0.85,
        "trend_alignment": 0.80,
        "entry_quality": 0.70,
        "risk_reward": 0.90,
        "momentum": 0.35,
    })
    assert res["is_win_probability"] is False
    assert res["score_type"] == "PRE_TRADE_QUALITY"
    assert res["overall_score"] is not None
    assert "structure" not in res["missing_data"]
    assert "liquidity" in res["missing_data"]
    assert any("momentum" in n for n in res["negative_factors"])

    low_cov = score_pre_trade({"structure": 0.9})
    assert low_cov["eligibility"] == "INSUFFICIENT_DATA"


def test_post_trade_separates_discipline_from_profitability():
    # Profitable trade with rule violations -> UNDISCIPLINED_WIN
    undisc_win = score_post_trade(
        {
            "id": 1, "symbol": "TCS", "direction": "LONG", "status": "CLOSED_TP",
            "entry_price": 1000.0, "stop_loss": 980.0, "quantity": 10,
            "total_pnl": 500.0, "estimated_costs": 50.0, "cost_profile": "delivery", "quote_currency": "INR",
        },
        journal_meta={
            "mistake_tag": "MOVED_SL_WIDER",
            "post_trade_review": {"sl_respected": False, "sizing_ok": False, "entry_ok": True},
        },
    )
    assert undisc_win["classification"] == "WIN"
    assert undisc_win["is_disciplined"] is False
    assert undisc_win["quadrant"] == "UNDISCIPLINED_WIN"
    assert undisc_win["execution_score"] < 50.0
    assert undisc_win["is_win_probability"] is False

    # Losing trade with disciplined execution -> DISCIPLINED_LOSS
    disc_loss = score_post_trade(
        {
            "id": 2, "symbol": "INFY", "direction": "LONG", "status": "CLOSED_SL",
            "entry_price": 1000.0, "stop_loss": 980.0, "quantity": 10,
            "total_pnl": -200.0, "estimated_costs": 40.0, "cost_profile": "delivery", "quote_currency": "INR",
        },
        journal_meta={
            "mistake_tag": "NONE",
            "post_trade_review": {"sl_respected": True, "sizing_ok": True, "entry_ok": True, "targets_followed": True},
        },
    )
    assert disc_loss["classification"] == "LOSS"
    assert disc_loss["is_disciplined"] is True
    assert disc_loss["quadrant"] == "DISCIPLINED_LOSS"
    assert disc_loss["execution_score"] == 100.0
    assert disc_loss["realized_net_r"] == -1.2

    sc = build_scorecard_v2(
        [
            {"id": 1, "symbol": "TCS", "direction": "LONG", "status": "CLOSED_TP", "entry_price": 1000.0, "stop_loss": 980.0, "quantity": 10, "total_pnl": 500.0, "estimated_costs": 50.0, "cost_profile": "delivery", "quote_currency": "INR", "exit_time": "2026-12-20T15:00:00+05:30"},
            {"id": 2, "symbol": "INFY", "direction": "LONG", "status": "CLOSED_SL", "entry_price": 1000.0, "stop_loss": 980.0, "quantity": 10, "total_pnl": -200.0, "estimated_costs": 40.0, "cost_profile": "delivery", "quote_currency": "INR", "exit_time": "2026-12-21T15:00:00+05:30"},
        ],
        journal_entries=[
            {"external_ref": "paper:1", "mistake_tag": "MOVED_SL_WIDER", "post_trade_review": {"sl_respected": False, "sizing_ok": False}},
            {"external_ref": "paper:2", "mistake_tag": "NONE", "post_trade_review": {"sl_respected": True, "sizing_ok": True}},
        ],
    )
    assert sc["data_stream"] == "PAPER_FORWARD"
    assert sc["historical_replay_included"] is False
    assert sc["is_win_probability"] is False
    assert sc["net_pnl_inr"] == 210.0  # (500-50) + (-200-40)
    assert sc["discipline_vs_pnl_matrix"]["UNDISCIPLINED_WIN"] == 1
    assert sc["discipline_vs_pnl_matrix"]["DISCIPLINED_LOSS"] == 1


def test_scorecard_api_no_silent_bootstrap_and_drift_read_only(monkeypatch):
    from server import app

    boot_called = []

    async def _fake_boot(**kwargs):
        boot_called.append(kwargs)
        return 10

    monkeypatch.setattr("agents.analytics.scorecard_bootstrapper.bootstrap_scorecard_from_history", _fake_boot)
    client = TestClient(app)

    r_sc = client.get("/api/analytics/scorecard")
    assert r_sc.status_code == 200
    assert boot_called == []
    body = r_sc.json()
    assert body["historical_replay_included"] is False
    assert body["is_win_probability"] is False

    r_v2 = client.get("/api/analytics/scorecard/v2")
    assert r_v2.status_code == 200
    v2 = r_v2.json()
    assert v2["data_stream"] == "PAPER_FORWARD"
    assert v2["historical_replay_included"] is False
    assert v2["is_win_probability"] is False

    r_perf = client.get("/api/performance")
    assert v2["net_pnl_inr"] == r_perf.json()["metrics"]["net_pnl"]

    r_dr = client.get("/api/intelligence/drift")
    assert r_dr.status_code == 200
    dr = r_dr.json()
    assert dr["auto_mutates_weights"] is False
    mkts = {m["asset_class"] for m in dr["market_weight_stores"]}
    assert {"CRYPTO", "FOREX", "COMMODITY", "ORDERBLOCK", "FNO", "INDEX_MOVERS"}.issubset(mkts)
