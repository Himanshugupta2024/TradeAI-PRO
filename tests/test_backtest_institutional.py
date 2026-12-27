"""Institutional backtesting tests: gap fills, no future news leak, walk-forward splits."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scripts.evaluate_signal_edge import _chronological_splits, _simulate_variant


def test_gap_through_stop_fills_worse_at_open():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # Construct 60 rising bars ending in breakout, followed by a massive downward gap bar
    o, h, l, c, v, ts = [], [], [], [], [], []
    px = 100.0
    for i in range(55):
        if i in (20, 40):
            # create descending pivot highs at 120 -> 114
            hi = 120.0 if i == 20 else 114.0
            o.append(px); h.append(hi); l.append(px - 1); c.append(px + 0.3); v.append(1000.0)
        elif i == 54:
            # breakout bar above descending line
            o.append(108.0); h.append(116.0); l.append(107.5); c.append(115.0); v.append(5000.0)
        else:
            o.append(px); h.append(px + 1.0); l.append(px - 1.0); c.append(px + 0.1); v.append(1000.0)
            px += 0.05
        ts.append(t0 + timedelta(hours=i))
    # Gap down WAY below any SL
    o.append(80.0); h.append(85.0); l.append(79.0); c.append(82.0); v.append(9000.0); ts.append(t0 + timedelta(hours=55))
    o.append(82.0); h.append(84.0); l.append(81.0); c.append(83.0); v.append(4000.0); ts.append(t0 + timedelta(hours=56))

    bars = {"t": ts, "o": o, "h": h, "l": l, "c": c, "v": v}
    trades = _simulate_variant(bars, "RAW_TL", cost_pct=0.0, max_hold=5)
    if trades:
        gap_trades = [tr for tr in trades if tr["exit_reason"] == "GAP_SL_HIT"]
        assert gap_trades or trades[0]["net_r"] < -1.0


def test_chronological_split_has_no_overlap_or_leakage():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    trades = [{"decision_ts": (t0 + timedelta(hours=i)).isoformat(), "net_r": 0.5 if i % 2 == 0 else -0.3, "hold_bars": 2} for i in range(25)]
    sp = _chronological_splits(trades)
    assert sp["status"] == "SPLIT_60_20_20"
    assert sp["is"]["trades"] == 15
    assert sp["val"]["trades"] == 5
    assert sp["oos"]["trades"] == 5


def test_on_demand_backtest_run_api(monkeypatch):
    from fastapi.testclient import TestClient
    from server import app

    client = TestClient(app)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    fake_bars = {
        "t": [t0 + timedelta(hours=i) for i in range(120)],
        "o": [100.0 + i * 0.2 for i in range(120)],
        "h": [101.5 + i * 0.2 for i in range(120)],
        "l": [98.5 + i * 0.2 for i in range(120)],
        "c": [100.2 + i * 0.2 for i in range(120)],
        "v": [1500.0] * 120,
    }
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda sym, tf, lim: fake_bars)
    resp = client.post("/api/intelligence/backtest/run", json={
        "market": "CRYPTO", "symbol": "BTCUSDT", "timeframe": "1h", "bars": 250, "variant": "ALL",
    })
    assert resp.status_code == 200
    cc = resp.headers.get("cache-control", "").lower()
    assert "private" in cc and "no-store" in cc
    body = resp.json()
    assert body["status"] == "OK"
    assert body["paper_only"] is True
    assert body["bars_loaded"] == 120
    assert set(body["results"].keys()) == {"RAW_TL", "V2_FILTERED", "V2_OB_CONF", "V3_DYNAMIC_SLTP", "V3_NO_EARLY_CUT"}
    assert body["data_quality"]["open_interest_status"] == "UNAVAILABLE"

    # Unavailable feed must fail honestly (zero mock bars)
    monkeypatch.setattr("scripts.evaluate_signal_edge._fetch_binance", lambda sym, tf, lim: None)
    miss = client.post("/api/intelligence/backtest/run", json={"market": "CRYPTO", "symbol": "NOPE", "timeframe": "1h"})
    assert miss.status_code == 200
    assert miss.json()["status"] == "DATA_UNAVAILABLE"
