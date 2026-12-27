"""SL Analytics, MAE/MFE, Counterfactual Post-SL, Gap-Through & Zero Look-Ahead Tests."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone

import pytest

from agents.execution.contract_specs import resolve_contract_spec
from scripts.evaluate_signal_edge import (
    CSV_COLUMNS,
    _drop_forming_bars,
    _evaluate_post_sl_outcome,
    _simulate_trade_path,
    _simulate_variant,
    _summarize,
    _write_signals_csv,
)


def _mk_bars(rows):
    """Build bar dict from (o, h, l, c, v) tuples."""
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {
        "t": [t0 + timedelta(hours=i) for i in range(len(rows))],
        "o": [float(r[0]) for r in rows],
        "h": [float(r[1]) for r in rows],
        "l": [float(r[2]) for r in rows],
        "c": [float(r[3]) for r in rows],
        "v": [float(r[4]) for r in rows],
    }


def _make_breakout_series(post_bars, n_total=260, idx_bo=220):
    """Deterministic series with descending pivot highs and breakout strictly at idx_bo."""
    rows = []
    px = 100.0
    for i in range(idx_bo):
        if i == idx_bo - 30:
            rows.append((px, 120.0, px - 1.0, px + 0.2, 1000.0))
        elif i == idx_bo - 12:
            rows.append((px, 114.0, px - 1.0, px + 0.2, 1000.0))
        else:
            rows.append((px, px + 0.8, px - 0.8, px + 0.05, 1000.0))
            px += 0.02
    # Breakout bar close above projected descending line (~110.0)
    rows.append((107.0, 113.0, 106.5, 112.5, 2500.0))
    rows.extend(post_bars)
    while len(rows) < n_total:
        last = rows[-1][3]
        rows.append((last, last + 0.5, last - 0.5, last, 1000.0))
    return _mk_bars(rows)


def test_exact_mae_mfe_long_sl_and_tp_bars():
    # Entry=100, SL=95 (risk=5), TP1=110, TP2=115
    o = [100.0, 100.0, 101.0, 104.0, 96.0]
    h = [100.0, 103.0, 106.0, 108.0, 111.0]
    l = [100.0, 97.0, 99.0, 94.0, 95.0]
    c = [100.0, 101.0, 104.0, 96.0, 110.5]

    res = _simulate_trade_path(
        o, h, l, c,
        idx=0, direction="LONG", entry=100.0, sl=95.0, tp1=110.0, tp2=115.0,
        max_hold=6, scale_pct=0, cost_pct=0.0,
    )
    assert res["exit_reason"] == "SL_HIT"
    assert res["exit_idx"] == 3
    assert res["bars_to_sl"] == 3
    assert res["bars_to_tp1"] is None
    assert res["bars_to_tp2"] is None
    # Conservative SL-first: bar 3's high=108 must NOT inflate MFE; MAE capped at SL=95 (5 pts = 1.0R)
    assert res["mae_price"] == pytest.approx(5.0)
    assert res["mae_r"] == pytest.approx(1.0)
    assert res["mfe_price"] == pytest.approx(6.0)
    assert res["mfe_r"] == pytest.approx(1.2)
    assert res["net_r"] == pytest.approx(-1.0)
    # Bar 4 hits original TP1=110 within remaining horizon!
    assert res["post_sl_outcome"] == "STOPPED_OUT_THEN_TARGET_REACHED"
    assert res["post_sl_tp1_bars"] == 1
    assert res["post_sl_bars_checked"] == 1


def test_exact_mae_mfe_short_tp1_then_tp2():
    # SHORT Entry=100, SL=105 (risk=5), TP1=90, TP2=85
    o = [100.0, 100.0, 96.0, 90.0]
    h = [100.0, 102.0, 97.0, 91.0]
    l = [100.0, 95.0, 89.0, 84.0]
    c = [100.0, 96.0, 90.0, 85.0]

    res = _simulate_trade_path(
        o, h, l, c,
        idx=0, direction="SHORT", entry=100.0, sl=105.0, tp1=90.0, tp2=85.0,
        max_hold=6, scale_pct=50, cost_pct=0.0,
    )
    assert res["exit_reason"] == "TP2_HIT"
    assert res["bars_to_sl"] is None
    assert res["bars_to_tp1"] == 2
    assert res["bars_to_tp2"] == 3
    assert res["mae_price"] == pytest.approx(2.0)
    assert res["mae_r"] == pytest.approx(0.4)
    # Bar 2 dipped to 89 (11 pts = 2.2R); bar 3 exited at TP2=85 (15 pts = 3.0R)
    assert res["mfe_price"] == pytest.approx(15.0)
    assert res["mfe_r"] == pytest.approx(3.0)
    # 50% @ +2R + 50% @ +3R = +2.5R
    assert res["net_r"] == pytest.approx(2.5)
    assert res["post_sl_outcome"] is None


def test_post_sl_counterfactual_classifications():
    # Original SL hit on bar 1 (idx=0, max_hold=5 -> remaining bars 2..5)
    h_reach = [100.0, 105.0, 102.0, 104.0, 110.5, 103.0]
    l_reach = [100.0, 94.0, 96.0, 97.0, 101.0, 100.0]
    out, rec, chk = _evaluate_post_sl_outcome(h_reach, l_reach, "LONG", 110.0, exit_idx=1, idx=0, max_hold=5)
    assert out == "STOPPED_OUT_THEN_TARGET_REACHED"
    assert rec == 3
    assert chk == 4

    # Same-bar SL & TP1 must NOT classify as recovered from the stopped bar itself
    h_same = [100.0, 115.0, 102.0, 103.0, 104.0, 105.0]
    l_same = [100.0, 94.0, 96.0, 97.0, 98.0, 99.0]
    out2, rec2, chk2 = _evaluate_post_sl_outcome(h_same, l_same, "LONG", 110.0, exit_idx=1, idx=0, max_hold=5)
    assert out2 == "STOPPED_OUT_AND_TRADE_INVALIDATED"
    assert rec2 is None
    assert chk2 == 4

    # Target reached only AFTER horizon expired -> INVALIDATED
    h_late = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 120.0]
    l_late = [100.0, 94.0, 95.0, 96.0, 97.0, 98.0, 100.0]
    out3, rec3, chk3 = _evaluate_post_sl_outcome(h_late, l_late, "LONG", 110.0, exit_idx=1, idx=0, max_hold=5)
    assert out3 == "STOPPED_OUT_AND_TRADE_INVALIDATED"
    assert rec3 is None
    assert chk3 == 4


def test_gap_through_sl_fill_and_mae_reflect_worse_open():
    # Entry=100, SL=95 (risk=5), Bar 1 opens at 88 (gap down past SL)
    o = [100.0, 88.0, 92.0, 111.0]
    h = [100.0, 91.0, 95.0, 112.0]
    l = [100.0, 86.0, 90.0, 108.0]
    c = [100.0, 90.0, 94.0, 110.0]

    res = _simulate_trade_path(
        o, h, l, c,
        idx=0, direction="LONG", entry=100.0, sl=95.0, tp1=110.0, tp2=115.0,
        max_hold=5, scale_pct=50, cost_pct=0.0,
    )
    assert res["exit_reason"] == "GAP_SL_HIT"
    assert res["exit_px"] == pytest.approx(88.0)
    assert res["bars_to_sl"] == 1
    assert res["mae_price"] == pytest.approx(12.0)
    assert res["mae_r"] == pytest.approx(2.4)
    assert res["mfe_r"] == pytest.approx(0.0)
    assert res["net_r"] == pytest.approx(-2.4)
    assert res["post_sl_outcome"] == "STOPPED_OUT_THEN_TARGET_REACHED"
    assert res["post_sl_tp1_bars"] == 2


def test_zero_look_ahead_on_future_bars_and_sl_summary():
    # Construct 300 bars with breakout at idx=220 and SL+recovery inside horizon (max_hold=24)
    post = [(111.5, 112.0, 104.0, 105.0, 1200.0)] * 3 + [(107.0, 125.0, 106.0, 124.0, 1500.0)] * 10
    base = _make_breakout_series(post, n_total=280, idx_bo=220)
    # Wildly mutate future bars strictly after idx=255 (past trade horizon 220+24=244)
    mutated = {k: list(v) for k, v in base.items()}
    for i in range(256, 280):
        mutated["o"][i] = 500.0
        mutated["h"][i] = 900.0
        mutated["l"][i] = 10.0
        mutated["c"][i] = 750.0
        mutated["v"][i] = 999999.0

    for var in ("CURRENT_TL", "ATR_ONLY_SL", "STRUCTURE_ONLY_SL", "HYBRID_SL", "HYBRID_REGIME_FILT", "HYBRID_ENTRY_CONF", "HYBRID_FULL"):
        t_base = [tr for tr in _simulate_variant(base, var, cost_pct=0.2, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", max_hold=24) if tr["idx"] <= 230]
        t_mut = [tr for tr in _simulate_variant(mutated, var, cost_pct=0.2, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", max_hold=24) if tr["idx"] <= 230]
        assert t_base == t_mut, f"Look-ahead detected in {var}"

    # Verify summary exposes all required SL analytics fields & breakdowns
    trades = _simulate_variant(base, "CURRENT_TL", cost_pct=0.2, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", max_hold=24)
    s = _summarize(trades, n_trials=7)
    for key in (
        "sl_hit_pct", "tp1_hit_pct", "tp2_hit_pct", "avg_time_to_sl", "avg_time_to_tp",
        "avg_mae_r", "avg_mfe_r", "stopped_then_tp_count", "stopped_invalidated_count",
        "by_symbol", "by_regime", "by_timeframe",
    ):
        assert key in s
    if trades:
        assert "BTCUSDT" in s["by_symbol"]
        assert "1h" in s["by_timeframe"]


def test_drop_forming_bars_and_same_candle_sl_first_with_fees_slippage_and_csv(tmp_path):
    now = datetime(2026, 6, 1, 12, 30, tzinfo=timezone.utc)
    bars = {
        "t": [
            datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),  # closes 13:00 > 12:30 -> forming
        ],
        "o": [100.0, 101.0, 102.0],
        "h": [102.0, 103.0, 104.0],
        "l": [99.0, 100.0, 101.0],
        "c": [101.0, 102.0, 103.0],
        "v": [10.0, 20.0, 5.0],
    }
    closed, dropped = _drop_forming_bars(bars, "1h", now_utc=now)
    assert dropped == 1
    assert len(closed["c"]) == 2

    # Same-candle SL + TP1 inside bar 1 -> MUST count as SL_HIT, never TP1_HIT
    # Planned LONG: entry=100, SL=98 (risk=2), TP1=103 (rr_planned=1.50)
    spec = resolve_contract_spec("BTCUSDT", market_hint="CRYPTO")
    res = _simulate_trade_path(
        [100.0, 100.0, 99.0],
        [100.5, 106.0, 100.0],
        [99.5, 97.0, 98.5],
        [100.0, 105.0, 99.0],
        idx=0, direction="LONG", entry=100.0, sl=98.0, tp1=103.0, tp2=106.0,
        max_hold=3, scale_pct=50, cost_pct=0.0, spec=spec, fee_bps_rt=20.0,
    )
    assert res["exit_reason"] == "SL_HIT"
    assert res["bars_to_tp1"] is None
    assert res["rr_planned"] == pytest.approx(1.5)
    assert res["fill"] > 100.0  # adverse buy fill (half-spread + slippage)
    assert res["exit_fill"] < 98.0  # adverse sell fill on stop
    assert res["rr_at_fill"] < 1.5  # fill slippage pushed R:R below 1.5
    assert res["net_r"] < -1.0  # worse than -1R after spread, slippage, and fees
    assert res["post_sl_outcome"] == "STOPPED_OUT_AND_TRADE_INVALIDATED"

    csv_path = tmp_path / "signals.csv"
    trade_row = {
        "decision_ts": "2026-06-01T11:00:00+00:00",
        "symbol": "BTCUSDT",
        "timeframe": "1h",
        "scanner": "HYBRID_SL",
        "direction": "LONG",
        "regime": "TRENDING",
        "quality_score": 72,
        "entry": 100.0,
        "sl": 98.0,
        "tp1": 103.0,
        "news_flag": "DATA_UNAVAILABLE",
        **res,
    }
    written = _write_signals_csv([trade_row], csv_path)
    assert written == 1
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == CSV_COLUMNS
        rows = list(reader)
    assert len(rows) == 1
    r0 = rows[0]
    assert r0["exit_reason"] == "SL_HIT"
    assert r0["tp1_reached_after_sl"] == "NO"
    assert float(r0["rr_at_fill"]) < 1.5
    assert float(r0["fill"]) > float(r0["planned_entry"])
