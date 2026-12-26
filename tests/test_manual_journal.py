"""Unit tests for agents/analytics/manual_journal.py."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agents.analytics.manual_journal import (
    compute_pnl_inr,
    create_journal_entry,
    delete_journal_entry,
    import_closed_paper_trades,
    list_journal_entries,
    update_journal_entry,
)
from db.models import Base


def _make_session_factory():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


def test_decimal_pnl_and_full_crud_heatmap():
    sf = _make_session_factory()
    assert compute_pnl_inr("LONG", 10, 100.10, 105.35) == 52.50
    assert compute_pnl_inr("SHORT", 5, 200.00, 190.50) == 47.50

    e1 = create_journal_entry({
        "symbol": "RELIANCE.NS",
        "direction": "LONG",
        "quantity": 10,
        "entry_price": 1300.0,
        "exit_price": 1350.0,
        "entry_date": "2026-12-10",
        "exit_date": "2026-12-12",
        "setup_tag": "OB_RETEST",
        "habit_tag": "DISCIPLINED",
        "notes": "Clean completed 5m displacement",
    }, session_factory=sf)
    assert e1["symbol"] == "RELIANCE"
    assert e1["holding_days"] == 2
    assert e1["pnl_inr"] == 500.0

    e2 = create_journal_entry({
        "symbol": "INFY",
        "direction": "SHORT",
        "quantity": 10,
        "entry_price": 1500.0,
        "exit_price": 1520.0,
        "entry_date": "2026-12-12",
        "exit_date": "2026-12-12",
        "setup_tag": "BREAKOUT",
        "habit_tag": "FOMO",
    }, session_factory=sf)
    assert e2["pnl_inr"] == -200.0

    res = list_journal_entries(from_date="2026-12-11", to_date="2026-12-13", session_factory=sf)
    assert res["summary"]["total_trades"] == 2
    assert res["summary"]["total_pnl_inr"] == 300.0
    assert res["summary"]["win_rate_pct"] == 50.0
    assert res["summary"]["calendar_heatmap"]["2026-12-12"]["pnl_inr"] == 300.0
    assert len(res["summary"]["pnl_by_setup"]) == 2
    assert len(res["summary"]["pnl_by_habit"]) == 2

    upd = update_journal_entry(e2["id"], {"exit_price": 1490.0}, session_factory=sf)
    assert upd is not None and upd["pnl_inr"] == 100.0

    assert delete_journal_entry(e1["id"], session_factory=sf) is True
    assert delete_journal_entry(99999, session_factory=sf) is False


def test_import_paper_trades_idempotent_and_validation():
    sf = _make_session_factory()
    trades = [
        {"id": "pt-1", "symbol": "TCS", "direction": "LONG", "quantity": 2, "entry_price": 4000, "exit_price": 4100, "pnl_inr": 200, "entry_time": "2026-12-20T04:00:00Z", "exit_time": "2026-12-20T09:00:00Z", "signal_type": "SWING"},
    ]
    assert import_closed_paper_trades(trades, session_factory=sf) == 1
    assert import_closed_paper_trades(trades, session_factory=sf) == 0

    with pytest.raises(ValueError):
        create_journal_entry({
            "symbol": "SBIN",
            "direction": "LONG",
            "quantity": 1,
            "entry_price": 800,
            "exit_price": 810,
            "entry_date": "2026-12-22",
            "exit_date": "2026-12-20",
        }, session_factory=sf)


def test_fees_slippage_net_pnl_gross_only_and_mistake_tags():
    sf = _make_session_factory()
    e_net = create_journal_entry({
        "symbol": "HDFCBANK",
        "direction": "LONG",
        "quantity": 10,
        "entry_price": 1700.0,
        "exit_price": 1720.0,
        "fees_inr": 45.25,
        "slippage_inr": 14.75,
        "entry_date": "2026-12-21",
        "exit_date": "2026-12-21",
        "setup_tag": "OB_RETEST",
        "habit_tag": "DISCIPLINED",
        "mistake_tag": "NONE",
    }, session_factory=sf)
    assert e_net["gross_pnl_inr"] == 200.0
    assert e_net["net_pnl_inr"] == 140.0
    assert e_net["cost_status"] == "NET_OF_COSTS"

    e_gross = create_journal_entry({
        "symbol": "ICICIBANK",
        "direction": "SHORT",
        "quantity": 10,
        "entry_price": 1200.0,
        "exit_price": 1210.0,
        "entry_date": "2026-12-21",
        "exit_date": "2026-12-21",
        "setup_tag": "BREAKOUT",
        "habit_tag": "IMPULSIVE",
        "mistake_tag": "CHASING_ENTRY",
    }, session_factory=sf)
    assert e_gross["cost_status"] == "GROSS_ONLY"
    assert e_gross["net_pnl_inr"] == -100.0

    all_res = list_journal_entries(session_factory=sf)
    s = all_res["summary"]
    assert s["total_gross_pnl_inr"] == 100.0
    assert s["total_fees_inr"] == 45.25
    assert s["total_slippage_inr"] == 14.75
    assert s["total_net_pnl_inr"] == 40.0
    assert s["gross_only_count"] == 1
    assert len(s["pnl_by_mistake"]) == 2

    filt = list_journal_entries(mistake_tag="chasing_entry", session_factory=sf)
    assert len(filt["entries"]) == 1
    assert filt["entries"][0]["symbol"] == "ICICIBANK"

    with pytest.raises(ValueError):
        create_journal_entry({
            "symbol": "SBIN",
            "direction": "LONG",
            "quantity": 1,
            "entry_price": 800,
            "exit_price": 810,
            "fees_inr": -5.0,
        }, session_factory=sf)

