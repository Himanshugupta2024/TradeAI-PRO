"""Zero-look-ahead tests for Step-3 entry ideas A (daily SMA200), B (volume), C (retest)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scripts.evaluate_signal_edge import (
    _build_closed_daily_sma_table,
    _check_volume_reliability,
    _lookup_last_closed_daily_trend,
    _simulate_step3_series,
)


def test_idea_a_uses_only_last_closed_daily_candle():
    t0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
    # 205 daily bars rising from 100 -> 304 (strictly above SMA200), then a huge crash on day 205
    ts = [t0 + timedelta(days=i) for i in range(206)]
    closes = [100.0 + i for i in range(205)] + [1.0]
    ep, tr = _build_closed_daily_sma_table({"t": ts, "c": closes}, period=200)
    # Hourly bar mid-day on day 205 (opens 205T12:00, closes 205T13:00): day 205 has NOT closed yet!
    mid_day = t0 + timedelta(days=205, hours=12)
    assert _lookup_last_closed_daily_trend(mid_day, "1h", ep, tr) == "LONG"
    # Hourly bar closing at end of day 205 (opens 205T23:00, closes 206T00:00): day 205 IS closed!
    end_day = t0 + timedelta(days=205, hours=23)
    assert _lookup_last_closed_daily_trend(end_day, "1h", ep, tr) == "SHORT"


def test_idea_b_skips_forex_and_zero_volume():
    ok_fx, zf_fx, r_fx = _check_volume_reliability([100.0] * 100, "FOREX")
    assert ok_fx is False
    assert r_fx == "NO_CENTRALIZED_FX_VOLUME"

    ok_z, zf_z, _ = _check_volume_reliability([0.0] * 50 + [100.0] * 50, "COMMODITY")
    assert ok_z is False
    assert zf_z == 0.5

    ok_c, zf_c, r_c = _check_volume_reliability([1000.0] * 100, "CRYPTO")
    assert ok_c is True
    assert zf_c == 0.0
    assert r_c == "RELIABLE"


def test_idea_c_retest_has_zero_lookahead_and_stays_in_split():
    t0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
    n = 320
    o, h, l, c, v, ts = [], [], [], [], [], []
    px = 50000.0
    for i in range(n):
        ts.append(t0 + timedelta(hours=i))
        if i == 215:
            o.append(px); h.append(52000.0); l.append(px - 200.0); c.append(px + 50.0); v.append(1000.0)
        elif i == 225:
            o.append(px); h.append(51200.0); l.append(px - 200.0); c.append(px + 50.0); v.append(1000.0)
        elif i == 232:
            o.append(px); h.append(51400.0); l.append(px - 100.0); c.append(51000.0); v.append(2500.0)
            px = 51000.0
        elif i == 234:
            # Retest touch and hold close above ~50640
            o.append(px); h.append(px + 200.0); l.append(50400.0); c.append(50900.0); v.append(1500.0)
            px = 50900.0
        else:
            o.append(px); h.append(px + 220.0); l.append(px - 220.0); c.append(px + 10.0); v.append(1000.0)
            px += 10.0
    bars = {"t": ts, "o": o, "h": h, "l": l, "c": c, "v": v}
    mutated = {k: list(val) for k, val in bars.items()}
    for i in range(280, n):
        mutated["h"][i] = 90000.0
        mutated["l"][i] = 10000.0
        mutated["c"][i] = 85000.0

    for idea in ("BASELINE", "IDEA_B_VOLUME", "IDEA_C_RETEST"):
        t1, _, _ = _simulate_step3_series(bars, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", idea=idea, max_hold=24)
        t2, _, _ = _simulate_step3_series(mutated, market="CRYPTO", symbol="BTCUSDT", timeframe="1h", idea=idea, max_hold=24)
        assert [x for x in t1 if x["idx"] <= 240] == [x for x in t2 if x["idx"] <= 240]
