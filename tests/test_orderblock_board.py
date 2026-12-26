"""Unit tests for agents/market_intelligence/orderblock_board.py."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from agents.market_intelligence.orderblock_board import (
    build_orderblock_board_from_inputs,
    compute_50d_avg_daily_range,
    compute_directional_strength,
    resolve_orderblock_session_status,
)

_IST = ZoneInfo("Asia/Kolkata")


def test_directional_strength_one_directional_vs_choppy():
    bull = compute_directional_strength(ltp=104.0, day_open=100.0, day_high=104.5, day_low=99.5, avg_daily_range_50d=2.0)
    assert bull["side"] == "BULLISH"
    assert bull["one_directional"] is True
    assert bull["strength_score"] == 2.0

    chop = compute_directional_strength(ltp=101.0, day_open=100.0, day_high=102.0, day_low=98.2, avg_daily_range_50d=2.0)
    assert chop["side"] == "CHOPPY"
    assert chop["one_directional"] is False
    assert chop["strength_score"] == 0.0

    bear = compute_directional_strength(ltp=95.0, day_open=100.0, day_high=100.5, day_low=94.5, avg_daily_range_50d=2.5)
    assert bear["side"] == "BEARISH"
    assert bear["strength_score"] == 2.0


def test_corporate_action_gap_skipped_in_50d_range():
    highs = [102.0] * 10 + [52.0] * 5
    lows = [98.0] * 10 + [48.0] * 5
    closes = [100.0] * 10 + [50.0] * 5  # 50% overnight split jump at index 10
    avg_rng, flagged = compute_50d_avg_daily_range(highs, lows, closes, gap_skip_pct=0.25)
    assert flagged is True
    assert avg_rng == 4.0


def test_board_sector_cap_event_risk_rank_deltas_and_oi_honesty():
    now_ist = datetime(2026, 12, 24, 11, 0, tzinfo=_IST)
    rows = [
        {"symbol": "SBIN", "sector": "Banking", "ltp": 860, "day_open": 820, "day_high": 862, "day_low": 818, "prev_close": 820, "avg_daily_range_50d": 15, "rvol": 2.0},
        {"symbol": "HDFCBANK", "sector": "Banking", "ltp": 1760, "day_open": 1700, "day_high": 1765, "day_low": 1698, "prev_close": 1700, "avg_daily_range_50d": 25, "rvol": 1.8},
        {"symbol": "ICICIBANK", "sector": "Banking", "ltp": 1245, "day_open": 1200, "day_high": 1248, "day_low": 1198, "prev_close": 1200, "avg_daily_range_50d": 20, "rvol": 1.7},
        {"symbol": "TITAN", "sector": "Consumer", "ltp": 3600, "day_open": 3500, "day_high": 3610, "day_low": 3495, "prev_close": 3500, "avg_daily_range_50d": 55, "rvol": 1.6},
        {"symbol": "EVENTCO", "sector": "IT", "ltp": 1060, "day_open": 1000, "day_high": 1062, "day_low": 999, "prev_close": 1000, "avg_daily_range_50d": 12, "rvol": 2.5},
        {"symbol": "INFY", "sector": "IT", "ltp": 1440, "day_open": 1500, "day_high": 1505, "day_low": 1435, "prev_close": 1500, "avg_daily_range_50d": 25, "rvol": 2.0},
        {"symbol": "CHOP", "sector": "Auto", "ltp": 502, "day_open": 500, "day_high": 510, "day_low": 491, "prev_close": 500, "avg_daily_range_50d": 10, "rvol": 1.0},
    ]
    prev_snap = {
        "session_date": "2026-12-24",
        "bullish_board": [
            {"symbol": "TITAN", "rank": 1},
            {"symbol": "SBIN", "rank": 4},
        ],
    }

    board = build_orderblock_board_from_inputs(
        rows,
        prev_snapshot=prev_snap,
        high_risk_symbols={"EVENTCO"},
        now_ist=now_ist,
        oi_mode="PRICE_VOLUME_ONLY",
    )

    assert board["oi_mode"] == "PRICE_VOLUME_ONLY"
    assert board["choppy_count"] == 1
    assert board["bearish_count"] == 1

    feat_bull = [p["symbol"] for p in board["featured_picks"]["bullish"]]
    assert "EVENTCO" not in feat_bull
    assert len(feat_bull) == 3
    banking_in_feat = sum(1 for p in board["featured_picks"]["bullish"] if p["sector"] == "Banking")
    assert banking_in_feat <= 2

    sbin_row = next(r for r in board["bullish_board"] if r["symbol"] == "SBIN")
    assert sbin_row["rank_delta"] is not None
    assert sbin_row["oi_buildup"] is None
    assert len(board["market_xray"]["dots"]) == len(rows)


def test_holiday_and_weekend_session_labels():
    sat = datetime(2026, 12, 26, 12, 0, tzinfo=_IST)
    st_sat = resolve_orderblock_session_status(sat)
    assert st_sat["code"] == "WEEKEND"
    assert st_sat["preserve_last_session"] is True

    hol_day = datetime(2026, 10, 2, 11, 0, tzinfo=_IST)
    with patch("agents.market_intelligence.nse_holidays.get_special_trading_session", return_value=None), \
         patch("agents.market_intelligence.nse_holidays.is_holiday", return_value=True), \
         patch("agents.market_intelligence.nse_holidays.get_holiday_name", return_value="Gandhi Jayanti"):
        st_hol = resolve_orderblock_session_status(hol_day)
    assert st_hol["code"] == "HOLIDAY"
    assert "Market holiday" in st_hol["label"]
    assert st_hol["preserve_last_session"] is True
