"""Unit tests for agents/market_intelligence/orderblock_engine.py."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup


def _make_bullish_ob_bars(include_forming_bar: bool = False) -> pd.DataFrame:
    start = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
    rows = []
    px = 100.0
    # 16 calm bars establishing median body ~0.3
    for i in range(16):
        o = px
        c = px + (0.25 if i % 2 == 0 else -0.25)
        rows.append({
            "timestamp": start + timedelta(minutes=5 * i),
            "open": o,
            "high": max(o, c) + 0.15,
            "low": min(o, c) - 0.15,
            "close": c,
            "volume": 10000.0,
        })
        px = c
    # Bearish Order Block candle (bar 16)
    rows.append({
        "timestamp": start + timedelta(minutes=5 * 16),
        "open": 100.1,
        "high": 100.2,
        "low": 99.6,
        "close": 99.7,
        "volume": 18000.0,
    })
    # Strong bullish displacement impulse breaking swing high (bar 17)
    rows.append({
        "timestamp": start + timedelta(minutes=5 * 17),
        "open": 99.7,
        "high": 102.2,
        "low": 99.65,
        "close": 102.0,
        "volume": 50000.0,
    })
    # Follow-through bars with equal highs (liquidity pool)
    for k, (o, h, l, c) in enumerate([
        (102.0, 103.5, 101.8, 103.0),
        (103.0, 103.1, 101.9, 102.2),
        (102.2, 102.5, 101.5, 101.7),
        (101.7, 103.52, 101.6, 103.1),
        (103.1, 103.2, 102.4, 102.8),
    ], start=18):
        rows.append({
            "timestamp": start + timedelta(minutes=5 * k),
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 20000.0,
        })
    if include_forming_bar:
        rows.append({
            "timestamp": start + timedelta(minutes=5 * 23),
            "open": 102.8,
            "high": 109.0,
            "low": 95.0,
            "close": 96.0,
            "volume": 999.0,
        })
    return pd.DataFrame(rows)


def test_orderblock_detects_confirmed_zone_and_liquidity():
    df = _make_bullish_ob_bars()
    res = analyze_orderblock_setup("RELIANCE", df, drop_incomplete=False)
    assert res["status"] == "CONFIRMED"
    setup = res["active_setup"]
    assert setup is not None
    assert setup["direction"] == "BULLISH"
    assert setup["ob_low"] == 99.6
    assert setup["ob_high"] == 100.2
    assert setup["z_level"] == 99.9
    assert setup["invalidation_label"] == "S1"
    assert setup["invalidation"] < setup["ob_low"]
    assert setup["risk_reward"] >= 1.5
    assert res["vwap"] is not None
    assert len(res["secondary_levels"]) <= 3
    assert len(res["session_zones"]) >= 1


def test_orderblock_drops_incomplete_forming_5m_bar():
    df = _make_bullish_ob_bars(include_forming_bar=True)
    forming_ts = df["timestamp"].iloc[-1].to_pydatetime()
    # 60 seconds into the forming bar -> must be dropped
    res = analyze_orderblock_setup("RELIANCE", df, drop_incomplete=True, now_utc=forming_ts + timedelta(seconds=60))
    assert res["completed_bars"] == len(df) - 1
    assert res["status"] == "CONFIRMED"


def test_orderblock_rejects_choppy_bars_without_displacement():
    start = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(25):
        o = 100.0 + (0.1 if i % 2 == 0 else -0.1)
        c = 100.0 + (-0.1 if i % 2 == 0 else 0.1)
        rows.append({"timestamp": start + timedelta(minutes=5 * i), "open": o, "high": 100.3, "low": 99.7, "close": c, "volume": 1000.0})
    res = analyze_orderblock_setup("TCS", pd.DataFrame(rows), drop_incomplete=False)
    assert res["status"] == "NO_SETUP"
    assert res["active_setup"] is None


def test_orderblock_no_lookahead_on_historical_zone_start():
    df_short = _make_bullish_ob_bars()
    r1 = analyze_orderblock_setup("INFY", df_short, drop_incomplete=False)
    extra = pd.DataFrame([
        {
            "timestamp": df_short["timestamp"].iloc[-1] + timedelta(minutes=5),
            "open": 102.8,
            "high": 104.0,
            "low": 102.5,
            "close": 103.8,
            "volume": 15000.0,
        }
    ])
    r2 = analyze_orderblock_setup("INFY", pd.concat([df_short, extra], ignore_index=True), drop_incomplete=False)
    assert r1["session_zones"][0]["ob_low"] == r2["session_zones"][0]["ob_low"]
    assert r1["session_zones"][0]["start_ts"] == r2["session_zones"][0]["start_ts"]


def test_orderblock_choch_fvg_and_volume_profile():
    df = _make_bullish_ob_bars()
    res = analyze_orderblock_setup("SBIN", df, drop_incomplete=False)
    assert res["market_structure"] == "BULLISH"
    assert res["last_structure_event"] is not None
    assert res["last_structure_event"]["type"] in ("BOS", "CHoCH")
    assert len(res["fvg_zones"]) >= 1
    vp = res["volume_profile"]
    assert vp is not None
    assert vp["val"] <= vp["poc"] <= vp["vah"]
    assert vp["total_volume"] > 0

    # Append a bearish reversal impulse to trigger CHoCH
    start = df["timestamp"].iloc[-1] + timedelta(minutes=5)
    rev_rows = [
        {"timestamp": start, "open": 102.8, "high": 103.0, "low": 102.7, "close": 102.95, "volume": 12000.0},
        {"timestamp": start + timedelta(minutes=5), "open": 102.95, "high": 103.0, "low": 98.5, "close": 98.8, "volume": 80000.0},
    ]
    res_rev = analyze_orderblock_setup("SBIN", pd.concat([df, pd.DataFrame(rev_rows)], ignore_index=True), drop_incomplete=False)
    assert res_rev["market_structure"] == "BEARISH"
    assert any(ev["type"] == "CHoCH" and ev["direction"] == "BEARISH" for ev in res_rev["structure_events"])
    assert res_rev["volume_profile"]["poc"] > 0


def test_orderblock_wick_breach_mitigates_zone():
    """A wick sweeping through OB invalidation must mitigate the zone even if close recovers."""
    df = _make_bullish_ob_bars()
    start = df["timestamp"].iloc[-1] + timedelta(minutes=5)
    wick_sweep = pd.DataFrame([
        {
            "timestamp": start,
            "open": 102.8,
            "high": 102.9,
            "low": 99.0,  # sweeps below OB invalidation (~99.50)
            "close": 101.5,  # recovers above OB low
            "volume": 35000.0,
        }
    ])
    res = analyze_orderblock_setup("RELIANCE", pd.concat([df, wick_sweep], ignore_index=True), drop_incomplete=False)
    assert res["session_zones"][0]["mitigated"] is True
    assert res["status"] == "NO_SETUP"
    assert res["active_setup"] is None

