"""
Comprehensive verification suite for Dynamic Daily Stock Selection Engine:
  - Dynamic NIFTY 500 + configurable universe (non-Tier-1 eligibility)
  - Stage A market-relative discovery & missing/stale/illiquid exclusions
  - Exchange timestamp vs backend receipt separation & data quality gates
  - Stage B deep technical indicators & Stage C 9-factor scoring + sector caps
  - NO_TRADE when zero opportunities qualify
  - Intraday reselection cooldown, hysteresis, and open position protection
  - NSE holiday / pre-market behavior
  - Autonomous cycle & PaperTradingEngine risk-manager compatibility
  - Outcome tracking & walk-forward backtest validation + API routes
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from agents.selector.data_quality import assess_quote_freshness
from agents.selector.outcome_tracker import evaluate_selection_forward_bars, run_walk_forward_validate
from agents.selector.ranking_engine import rank_and_select_final
from agents.selector.reselector import (
    DynamicStockSelector,
    apply_intraday_reselection_policy,
    determine_selector_phase,
)
from agents.selector.stage_a_screener import screen_broad_universe
from agents.selector.stage_b_analyzer import analyze_shortlist
from agents.selector.universe import get_symbol_sector, resolve_dynamic_nse_universe
from data.providers.base import MarketQuote

_IST = ZoneInfo("Asia/Kolkata")


def _make_daily_df(
    base_price: float = 1000.0,
    n_bars: int = 45,
    drift_pct: float = 0.004,
    volume: float = 800_000.0,
    end_date: str = "2026-12-03",
) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=n_bars)
    closes = [base_price * ((1.0 + drift_pct) ** i) for i in range(n_bars)]
    rows = []
    for i, dt in enumerate(dates):
        c = closes[i]
        o = c * (1.0 - drift_pct * 0.6)
        h = max(o, c) * 1.012
        l = min(o, c) * 0.992
        rows.append({
            "timestamp": dt.to_pydatetime(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": volume * (1.5 if i >= n_bars - 2 else 1.0),
        })
    return pd.DataFrame(rows)


def _make_5m_df(
    prev_close: float = 1000.0,
    trend: str = "LONG",
    today_date: str = "2026-12-03",
    volume: float = 120_000.0,
) -> pd.DataFrame:
    rows = []
    # Previous day 30 bars
    prev_day = (pd.Timestamp(today_date) - pd.tseries.offsets.BDay(1)).strftime("%Y-%m-%d")
    prev_times = pd.date_range(f"{prev_day} 09:15:00", periods=30, freq="5min")
    for i, ts in enumerate(prev_times):
        px = prev_close * (0.992 + 0.0002 * i)
        rows.append({
            "timestamp": ts.to_pydatetime(),
            "open": round(px * 0.999, 2),
            "high": round(px * 1.003, 2),
            "low": round(px * 0.997, 2),
            "close": round(px, 2),
            "volume": volume * 0.6,
        })

    # Today's intraday bars from 09:15 with strong directional ORB/VWAP/EMA break
    cur_times = pd.date_range(f"{today_date} 09:15:00", periods=30, freq="5min")
    step = 0.0018 if trend == "LONG" else (-0.0018 if trend == "SHORT" else 0.0)
    for i, ts in enumerate(cur_times):
        px = prev_close * (1.005 if trend == "LONG" else (0.995 if trend == "SHORT" else 1.0)) * ((1.0 + step) ** i)
        if trend == "NEUTRAL":
            px = prev_close * (1.0 + (0.0005 if i % 2 == 0 else -0.0005))
        rows.append({
            "timestamp": ts.to_pydatetime(),
            "open": round(px * (0.998 if trend == "LONG" else 1.002), 2),
            "high": round(px * 1.003, 2),
            "low": round(px * 0.997, 2),
            "close": round(px, 2),
            "volume": volume * (2.2 if i >= 6 else 1.0),
        })
    return pd.DataFrame(rows)


def _baseline(sym: str, sector: str, prev_close: float = 1000.0, avg_vol: float = 500_000.0) -> dict:
    return {
        "symbol": sym,
        "sector": sector,
        "prev_close": prev_close,
        "prev_high": round(prev_close * 1.01, 2),
        "prev_low": round(prev_close * 0.99, 2),
        "prev_open": prev_close,
        "avg_volume_20d": avg_vol,
        "avg_traded_value_20d": prev_close * avg_vol,
        "atr_14_daily": round(prev_close * 0.02, 2),
        "atr_pct_daily": 2.0,
        "ret_5d": 2.5,
        "ret_20d": 6.0,
        "ema_20_daily": prev_close * 0.98,
        "ema_50_daily": prev_close * 0.95,
        "above_20dma": True,
        "above_50dma": True,
    }


def _quote(sym: str, price: float, chg_pct: float, vol: float, now_utc: datetime, stale: bool = False, has_exch_ts: bool = True) -> MarketQuote:
    prev_c = round(price / (1.0 + chg_pct / 100.0), 2)
    return MarketQuote(
        symbol=sym,
        price=price,
        open=round(prev_c * (1.0 + (chg_pct * 0.3) / 100.0), 2),
        high=round(max(price, prev_c) * 1.004, 2),
        low=round(min(price, prev_c) * 0.997, 2),
        close=price,
        volume=vol,
        source="TRADINGVIEW_LIVE",
        fetched_at=now_utc,
        regular_market_time=(now_utc - timedelta(seconds=15)) if has_exch_ts else None,
        prev_close=prev_c,
        change_pct=chg_pct,
        data_age_seconds=15.0 if has_exch_ts else None,
        stale=stale,
    )


def test_dynamic_universe_and_extra_nse_eligibility(tmp_path, monkeypatch):
    """Non-Tier-1 NIFTY 500 & configured extra equities resolve cleanly with industries."""
    sample_csv = (
        "Company Name,Industry,Symbol,Series,ISIN Code\n"
        "CDSL Ltd.,Financial Services,CDSL,EQ,INE736A01011\n"
        "\"Kaynes Technology India, Ltd.\",Capital Goods,KAYNES,EQ,INE918Z01012\n"
        "Trent Ltd.,Consumer Services,TRENT,EQ,INE849A01020\n"
        "Nifty 50,Index,NIFTY 50,EQ,INDEX\n"
    )

    class _Resp:
        text = sample_csv
        def raise_for_status(self): pass

    monkeypatch.setattr("agents.selector.universe._INMEM_UNIVERSE_CACHE", {})
    monkeypatch.setattr("agents.selector.universe._LOCAL_CACHE_PATH", tmp_path / "u.json")
    monkeypatch.setattr("agents.selector.universe._persist_universe_cache", lambda *a, **k: None)
    monkeypatch.setattr("agents.selector.universe._read_cached_universe", lambda: None)

    with patch("agents.selector.universe.requests.get", return_value=_Resp()):
        syms, sec_map = resolve_dynamic_nse_universe(
            source="nifty500",
            extra_symbols=["CUSTOMEX"],
            exclude_symbols=["EXCLUDEME"],
            force_refresh=True,
        )

    assert "NIFTY 50" not in syms
    assert "CDSL" in syms
    assert "KAYNES" in syms
    assert "TRENT" in syms
    assert "CUSTOMEX" in syms
    assert sec_map["CDSL"] == "Banking"
    assert sec_map["KAYNES"] == "Capital Goods"
    assert sec_map["TRENT"] == "Consumer"


def test_stage_a_market_relative_filtering_and_liquidity_exclusions():
    """Stage A scores liquid active leaders above quiet peers and excludes missing/stale/illiquid stocks."""
    now_ist = datetime(2026, 12, 3, 11, 15, tzinfo=_IST)
    now_utc = now_ist.astimezone(timezone.utc)

    symbols = ["KAYNES", "CDSL", "RELIANCE", "PENNYLOW", "STALECO", "MISSINGCO"]
    baselines = {
        "NIFTY 50": _baseline("NIFTY 50", "Index", 25000.0, 1.0),
        "KAYNES": _baseline("KAYNES", "Capital Goods", 4500.0, 400_000.0),
        "CDSL": _baseline("CDSL", "Banking", 1500.0, 600_000.0),
        "RELIANCE": _baseline("RELIANCE", "Energy", 1350.0, 2_000_000.0),
        "PENNYLOW": _baseline("PENNYLOW", "Metals", 18.0, 50_000.0),  # below min price & traded value
        "STALECO": _baseline("STALECO", "IT", 1000.0, 400_000.0),
        "MISSINGCO": _baseline("MISSINGCO", "Auto", 900.0, 400_000.0),
    }
    quotes = {
        "NIFTY 50": _quote("NIFTY 50", 25050.0, 0.2, 100_000.0, now_utc),
        "KAYNES": _quote("KAYNES", 4680.0, 4.0, 900_000.0, now_utc),  # Strong leader outside Tier-1
        "CDSL": _quote("CDSL", 1545.0, 3.0, 1_100_000.0, now_utc),    # Strong leader outside Tier-1
        "RELIANCE": _quote("RELIANCE", 1352.0, 0.15, 350_000.0, now_utc),  # Quiet large cap
        "PENNYLOW": _quote("PENNYLOW", 19.0, 5.5, 60_000.0, now_utc),
        "STALECO": MarketQuote(
            symbol="STALECO",
            price=1050.0,
            open=1010.0,
            high=1060.0,
            low=1005.0,
            volume=900_000.0,
            source="TRADINGVIEW_LIVE",
            fetched_at=now_utc,
            regular_market_time=now_utc - timedelta(minutes=45),
            data_age_seconds=2700.0,
            stale=False,
        ),
    }

    out = screen_broad_universe(
        symbols,
        baselines=baselines,
        quotes=quotes,
        benchmark_quote=quotes["NIFTY 50"],
        sector_map={k: v["sector"] for k, v in baselines.items()},
        now_ist=now_ist,
        enforce_live_freshness=True,
        limit=10,
    )

    stats = out["stats"]
    assert stats["skipped_stale"] == 1
    assert stats["skipped_missing"] == 1
    assert stats["skipped_illiquid"] == 1
    cands = [c.symbol for c in out["candidates"]]
    assert "PENNYLOW" not in cands
    assert "STALECO" not in cands
    assert "MISSINGCO" not in cands
    assert cands[0] in ("KAYNES", "CDSL")
    assert cands.index("KAYNES") < cands.index("RELIANCE")


def test_data_quality_separates_exchange_and_backend_timestamps():
    """Exchange timestamp is preserved separately from backend receipt and unverified timestamps are gated."""
    now_utc = datetime(2026, 12, 3, 5, 45, tzinfo=timezone.utc)
    live_q = _quote("KAYNES", 4600.0, 2.5, 500_000.0, now_utc, has_exch_ts=True)
    live_assess = assess_quote_freshness("KAYNES", live_q, now_utc=now_utc)
    assert live_assess.freshness_status == "LIVE"
    assert live_assess.eligible_for_live_entry is True
    assert live_assess.exchange_timestamp != live_assess.backend_received_at

    unverified_q = _quote("CDSL", 1500.0, 2.0, 500_000.0, now_utc, has_exch_ts=False)
    unv_assess = assess_quote_freshness("CDSL", unverified_q, now_utc=now_utc)
    assert unv_assess.freshness_status == "UNVERIFIED_TIMESTAMP"
    assert unv_assess.exchange_timestamp is None
    assert unv_assess.eligible_for_live_entry is False


def test_stage_b_c_ranking_sector_cap_and_non_tier1_selection():
    """Stage B+C uses existing indicators, enforces max_per_sector=1, and picks qualified non-Tier-1 leaders."""
    now_ist = datetime(2026, 12, 3, 11, 30, tzinfo=_IST)
    now_utc = now_ist.astimezone(timezone.utc)

    # 3 strong Banking candidates + 1 Capital Goods + 1 Consumer (non-Tier-1)
    test_items = [
        ("CDSL", "Banking", 1500.0),
        ("KOTAKBANK", "Banking", 1800.0),
        ("HDFCBANK", "Banking", 1700.0),
        ("KAYNES", "Capital Goods", 4500.0),
        ("TRENT", "Consumer", 6200.0),
    ]
    baselines = {"NIFTY 50": _baseline("NIFTY 50", "Index", 25000.0, 1.0)}
    quotes = {"NIFTY 50": _quote("NIFTY 50", 25100.0, 0.4, 100_000.0, now_utc)}
    map_5m = {}
    map_1d = {}

    for i, (sym, sec, px) in enumerate(test_items):
        baselines[sym] = _baseline(sym, sec, px, 600_000.0)
        quotes[sym] = _quote(sym, round(px * (1.032 - i * 0.002), 2), round(3.2 - i * 0.2, 2), 1_200_000.0, now_utc)
        map_5m[sym] = _make_5m_df(prev_close=px, trend="LONG", today_date="2026-12-03")
        map_1d[sym] = _make_daily_df(base_price=px * 0.88, end_date="2026-12-03")

    stage_a = screen_broad_universe(
        [x[0] for x in test_items],
        baselines=baselines,
        quotes=quotes,
        benchmark_quote=quotes["NIFTY 50"],
        sector_map={k: v["sector"] for k, v in baselines.items()},
        now_ist=now_ist,
    )
    stage_b = asyncio.run(analyze_shortlist(stage_a["candidates"], ohlcv_5m_map=map_5m, ohlcv_1d_map=map_1d))
    assert len(stage_b) == 5

    stage_c = rank_and_select_final(
        stage_b,
        min_score=50.0,
        max_selections=5,
        max_per_sector=1,
        nifty_trend="BULLISH",
        universe_stats=stage_a["stats"],
    )

    assert stage_c["status"] == "ACTIVE"
    picked_syms = [p["symbol"] for p in stage_c["top_selections"]]
    picked_sectors = [p["sector"] for p in stage_c["top_selections"]]
    assert len(picked_syms) == 3  # Only 1 Banking allowed out of 3 + KAYNES + TRENT
    assert picked_sectors.count("Banking") == 1
    assert "KAYNES" in picked_syms
    assert "TRENT" in picked_syms
    # Transparent 9-factor score breakdown present
    first = stage_c["top_selections"][0]
    assert len(first["score_breakdown"]) == 9
    assert first["risk_reward"] >= 1.5
    assert first["selection_explanation"]
    for item in stage_c["top_selections"]:
        assert float(item["indicators_snapshot"]["rsi_14"]) != 50.0
        risk_dist = abs(float(item["entry_ref"]) - float(item["stop_loss"]))
        reward_dist = abs(float(item["target"]) - float(item["entry_ref"]))
        assert risk_dist > 0
        assert (reward_dist / risk_dist) == pytest.approx(float(item["risk_reward"]), abs=0.05)


def test_no_trade_when_no_qualifying_opportunities():
    """Flat, low-R:R, unaligned setups return status='NO_TRADE' and 0 forced picks."""
    now_ist = datetime(2026, 12, 3, 12, 0, tzinfo=_IST)
    now_utc = now_ist.astimezone(timezone.utc)
    baselines = {
        "NIFTY 50": _baseline("NIFTY 50", "Index", 25000.0, 1.0),
        "TCS": _baseline("TCS", "IT", 3900.0, 600_000.0),
    }
    quotes = {
        "NIFTY 50": _quote("NIFTY 50", 25000.0, 0.0, 100_000.0, now_utc),
        "TCS": _quote("TCS", 3901.0, 0.03, 450_000.0, now_utc),
    }
    stage_a = screen_broad_universe(["TCS"], baselines=baselines, quotes=quotes, now_ist=now_ist)
    stage_b = asyncio.run(analyze_shortlist(
        stage_a["candidates"],
        ohlcv_5m_map={"TCS": _make_5m_df(prev_close=3900.0, trend="NEUTRAL")},
        ohlcv_1d_map={"TCS": _make_daily_df(base_price=3900.0, drift_pct=0.0)},
    ))
    stage_c = rank_and_select_final(stage_b, min_score=60.0)
    assert stage_c["status"] == "NO_TRADE"
    assert stage_c["top_selections"] == []


def test_intraday_reselection_hysteresis_and_open_position_preservation():
    """Hysteresis retains incumbent under small delta, swaps on large delta, and keeps open positions safe."""
    now_ist = datetime(2026, 12, 3, 12, 0, tzinfo=_IST)
    t_prev = (now_ist.astimezone(timezone.utc) - timedelta(minutes=20)).isoformat()

    prev_snap = {
        "selection_date": "2026-12-03",
        "phase": "ACTIVE_INTRADAY",
        "status": "ACTIVE",
        "updated_at": t_prev,
        "top_selections": [
            {"rank": 1, "symbol": "KAYNES", "sector": "Capital Goods", "opportunity_score": 74.0},
        ],
        "cooldowns": {},
    }
    # Marginally higher challenger (+2.0 pts < +6.0 hysteresis margin) should NOT evict KAYNES
    new_marginal = {
        "status": "ACTIVE",
        "phase": "ACTIVE_INTRADAY",
        "top_selections": [
            {"rank": 1, "symbol": "DIXON", "sector": "Consumer", "opportunity_score": 76.0},
            {"rank": 2, "symbol": "KAYNES", "sector": "Capital Goods", "opportunity_score": 74.0},
        ],
    }
    res_kept = apply_intraday_reselection_policy(
        new_marginal,
        prev_snap,
        open_position_symbols=["KAYNES"],
        now_ist=now_ist,
        max_selections=1,
        hysteresis_margin=6.0,
    )
    assert res_kept["top_selections"][0]["symbol"] == "KAYNES"
    assert res_kept["top_selections"][0]["execution_status"] == "CONFIRMED_ENTRY"

    # Now KAYNES drops off candidates while we hold an open paper position in KAYNES
    new_rotated = {
        "status": "ACTIVE",
        "phase": "ACTIVE_INTRADAY",
        "top_selections": [
            {"rank": 1, "symbol": "TRENT", "sector": "Consumer", "opportunity_score": 88.0},
        ],
    }
    res_swapped = apply_intraday_reselection_policy(
        new_rotated,
        prev_snap,
        open_position_symbols=["KAYNES"],
        now_ist=now_ist,
        max_selections=1,
    )
    assert res_swapped["top_selections"][0]["symbol"] == "TRENT"
    assert res_swapped["top_selections"][0]["execution_status"] == "WATCHLIST_CANDIDATE"
    assert res_swapped["dropped_since_prev"][0]["symbol"] == "KAYNES"
    assert res_swapped["dropped_since_prev"][0]["open_position_preserved"] is True


def test_market_holiday_and_premarket_phase():
    """Holidays halt active discovery cleanly; 08:50 IST triggers PRE_MARKET mode."""
    pre_dt = datetime(2026, 12, 3, 8, 50, tzinfo=_IST)
    with patch("agents.market_intelligence.nse_holidays.is_holiday", return_value=False):
        phase, allowed, _ = determine_selector_phase(pre_dt)
    assert phase == "PRE_MARKET"
    assert allowed is True

    hol_dt = datetime(2026, 12, 3, 11, 0, tzinfo=_IST)
    with patch("agents.market_intelligence.nse_holidays.is_holiday", return_value=True), \
         patch("agents.market_intelligence.nse_holidays.get_holiday_name", return_value="TEST_HOLIDAY"):
        phase_h, allowed_h, reason_h = determine_selector_phase(hol_dt)
        sel_out = asyncio.run(DynamicStockSelector().select_daily_opportunities(now_ist=hol_dt, force_scan=False))
    assert phase_h == "MARKET_CLOSED"
    assert allowed_h is False
    assert "HOLIDAY" in reason_h
    assert sel_out["status"] == "MARKET_CLOSED"


def test_autonomous_cycle_dynamic_preserves_risk_controls(tmp_path, monkeypatch):
    """Autonomous cycle runs dynamic non-Tier-1 picks without bypassing paper risk or unknown-symbol handling."""
    import scripts.autonomous_cycle as ac
    from agents.execution.paper_trading import PaperTradingEngine

    monkeypatch.setenv("PAPER_TRADING_STATE_KEY", "test_dyn_paper_state_v1")
    engine = PaperTradingEngine(
        initial_capital=500000.0,
        log_file=str(tmp_path / "pt.json"),
        state_key="test_dyn_paper_state_v1",
    )
    engine.open_trades = []
    engine.closed_trades = []

    fake_sel = {
        "status": "ACTIVE",
        "phase": "ACTIVE_INTRADAY",
        "selection_date": "2026-12-03",
        "stage_a_count": 15,
        "stage_b_count": 10,
        "reselection_action": "UPDATED",
        "top_selections": [
            {
                "rank": 1,
                "symbol": "CDSL",  # outside TIER1_NSE and legacy NSE_SYMBOLS!
                "sector": "Banking",
                "opportunity_score": 82.0,
                "direction": "LONG",
                "strategy_name": "ORB",
                "ltp": 1550.0,
                "entry_ref": 1550.0,
                "stop_loss": 1520.0,
                "target": 1610.0,
                "risk_reward": 2.0,
            }
        ],
    }

    df_cdsl_5m = _make_5m_df(prev_close=1500.0, trend="LONG", today_date="2026-12-03")
    df_cdsl_1d = _make_daily_df(base_price=1400.0, end_date="2026-12-03")

    class _FakeLock:
        def acquire(self, *a, **k): return True
        def heartbeat(self, *a, **k): pass
        def release(self, *a, **k): pass

    with patch("agents.selector.reselector.DynamicStockSelector.select_daily_opportunities", return_value=fake_sel), \
         patch("agents.selector.outcome_tracker.record_daily_selections", return_value=1), \
         patch.object(ac, "DistributedLockManager", return_value=_FakeLock()), \
         patch.object(ac, "PaperTradingEngine", return_value=engine), \
         patch.object(ac, "evaluate_data_freshness", return_value=("LIVE", 10.0)), \
         patch.object(ac, "fetch_ohlcv", return_value=None), \
         patch.object(ac, "fetch_arbitrary_symbol", side_effect=lambda sym, p, i: df_cdsl_5m if i == "5m" else df_cdsl_1d) as mock_arb, \
         patch.object(ac, "is_nse_market_open", return_value=(True, "OPEN")), \
         patch("db.runtime_state.set_runtime_state"):
        res = asyncio.run(ac.run_single_autonomous_cycle(universe_arg="dynamic", force_scan=True, dry_run=True))

    assert res["ok"] is True
    assert res["symbols_scanned"] == 1
    assert any("CDSL.NS" in str(call.args[0]) for call in mock_arb.call_args_list)
    assert get_symbol_sector("CDSL") != ""


def test_outcome_tracking_and_walk_forward_validation():
    """Walk-forward validation evaluates historical selections without lookahead bias."""
    dfs = {
        "NIFTY 50": _make_daily_df(base_price=24500.0, n_bars=45, drift_pct=0.002, volume=100_000.0),
        "KAYNES": _make_daily_df(base_price=4200.0, n_bars=45, drift_pct=0.006, volume=700_000.0),
        "TRENT": _make_daily_df(base_price=5800.0, n_bars=45, drift_pct=0.005, volume=650_000.0),
    }
    dates = [pd.Timestamp(ts).date().isoformat() for ts in dfs["KAYNES"]["timestamp"].iloc[25:35]]
    wf = run_walk_forward_validate(
        dfs,
        dates,
        sector_map={"KAYNES": "Capital Goods", "TRENT": "Consumer", "NIFTY 50": "Index"},
        min_score=45.0,
        max_hold_days=3,
    )
    assert wf["evaluated_days"] == 10
    assert wf["total_picks"] >= 0
    assert "win_rate_pct" in wf
    assert "profit_factor" in wf

    # Direct forward evaluation checks SL conservatively before TP on ambiguous wide bars
    ambig_fwd = pd.DataFrame([
        {"open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0},
    ])
    ev = evaluate_selection_forward_bars(100.0, 95.0, 108.0, "LONG", ambig_fwd)
    assert ev["outcome_status"] == "SL_HIT"


def test_selector_api_and_paper_sector_guard(tmp_path, monkeypatch):
    """FastAPI /api/selector/* endpoints expose CONFIRMED_ENTRY vs WATCHLIST_CANDIDATE & PaperTradingEngine enforces NIFTY 500 sector limit."""
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    import server
    from agents.execution.paper_trading import PaperTradingEngine

    monkeypatch.setattr(
        "agents.selector.universe._INMEM_UNIVERSE_CACHE",
        {"nifty500": {"symbols": ["CDSL", "ANGELONE", "KAYNES"], "sector_map": {"CDSL": "Banking", "ANGELONE": "Banking", "KAYNES": "Capital Goods"}}},
    )
    engine = PaperTradingEngine(
        initial_capital=500000.0,
        log_file=str(tmp_path / "pt2.json"),
        state_key="test_dyn_sector_guard_v1",
    )
    engine.open_trades = [
        SimpleNamespace(symbol="CDSL", sector="Banking", trade_id="t-cdsl", entry_price=1500.0, quantity=5),
        SimpleNamespace(symbol="BSE", sector="Banking", trade_id="t-bse", entry_price=2200.0, quantity=3),
    ]
    with patch("agents.selector.universe.get_symbol_sector", side_effect=lambda s, *a, **k: "Banking" if s in ("CDSL", "BSE", "ANGELONE") else "Capital Goods"):
        # Attempting a 3rd Banking trade in a non-Tier-1 NIFTY 500 stock exceeds SWING_MAX_SECTOR_CONCENTRATION (2)
        blocked = engine.execute("ANGELONE", "LONG", 2500.0, 2400.0, 2700.0, atr=50.0, signal_type="ORB")
    assert blocked is None
    assert "Sector concentration limit" in engine.last_rejection_reason

    sample_snap = {
        "status": "ACTIVE",
        "phase": "ACTIVE_INTRADAY",
        "selection_date": "2026-12-03",
        "top_selections": [
            {"rank": 1, "symbol": "CDSL", "sector": "Banking", "opportunity_score": 81.5},
            {"rank": 2, "symbol": "KAYNES", "sector": "Capital Goods", "opportunity_score": 78.0},
        ],
    }

    with patch("agents.selector.reselector.load_daily_selection_snapshot", return_value=sample_snap), \
         patch("api.service._get_engine", return_value=engine), \
         patch("agents.selector.outcome_tracker.evaluate_selection_outcomes", return_value={"total_tracked": 2, "win_rate_pct": 50.0}):
        client = TestClient(server.app)
        res = client.get("/api/selector/daily")
        assert res.status_code == 200
        body = res.json()
        assert body["top_selections"][0]["execution_status"] == "CONFIRMED_ENTRY"
        assert body["top_selections"][1]["execution_status"] == "WATCHLIST_CANDIDATE"

        wf_res = client.get("/api/selector/walkforward")
        assert wf_res.status_code == 200
        assert wf_res.json()["total_tracked"] == 2


def test_separate_intraday_and_swing_rankings_and_non_tier1_discovery(tmp_path, monkeypatch):
    """Verify separate Intraday and Swing rankings (0-5 each) pick non-Tier-1 NIFTY 500 stocks and respect NO_TRADE."""
    now_ist = datetime(2026, 12, 4, 11, 30, tzinfo=_IST)
    now_utc = now_ist.astimezone(timezone.utc)

    # Purely non-Tier-1 NIFTY 500 symbols (outside fixed TOP_NSE_SYMBOLS)
    picks_input = [
        ("AZAD", "Capital Goods", 2400.0),
        ("FLUOROCHEM", "Chemicals", 4800.0),
        ("CDSL", "Banking", 1500.0),
    ]
    baselines = {"NIFTY 50": _baseline("NIFTY 50", "Index", 25000.0, 1.0)}
    quotes = {"NIFTY 50": _quote("NIFTY 50", 25120.0, 0.48, 100_000.0, now_utc)}
    map_5m = {}
    map_1d = {}

    for i, (sym, sec, px) in enumerate(picks_input):
        baselines[sym] = _baseline(sym, sec, px, 700_000.0)
        quotes[sym] = _quote(sym, round(px * 1.035, 2), 3.5 - i * 0.2, 1_500_000.0, now_utc)
        map_5m[sym] = _make_5m_df(prev_close=px, trend="LONG", today_date="2026-12-04")
        # Construct realistic 60-bar daily trend with natural pullbacks so RSI stays 58-68 & breaks 10D high
        dates_d = pd.bdate_range(end="2026-12-04", periods=60)
        d_rows = []
        for idx_b, dt_b in enumerate(dates_d):
            wave = -0.008 if idx_b % 3 == 2 else 0.004
            c_b = (px * 0.91) * ((1.0014) ** idx_b) * (1.0 + wave)
            if idx_b == 59:
                c_b = px * 1.035
            elif idx_b >= 52:
                pullbacks = [-0.006, -0.010, -0.004, -0.009, -0.005, 0.002, -0.001]
                c_b = px * (1.0 + pullbacks[idx_b - 52])
            d_rows.append({
                "timestamp": dt_b.to_pydatetime(),
                "open": round(c_b * 0.994, 2),
                "high": round(c_b * 1.010, 2),
                "low": round(c_b * 0.988, 2),
                "close": round(c_b, 2),
                "volume": 700_000.0 * (1.8 if idx_b == 59 else 1.0),
            })
        map_1d[sym] = pd.DataFrame(d_rows)

    stage_a = screen_broad_universe(
        [x[0] for x in picks_input],
        baselines=baselines,
        quotes=quotes,
        benchmark_quote=quotes["NIFTY 50"],
        sector_map={k: v["sector"] for k, v in baselines.items()},
        now_ist=now_ist,
    )
    stage_b = asyncio.run(analyze_shortlist(stage_a["candidates"], ohlcv_5m_map=map_5m, ohlcv_1d_map=map_1d))
    stage_c = rank_and_select_final(
        stage_b,
        min_score=50.0,
        max_selections=5,
        max_per_sector=1,
        nifty_trend="BULLISH",
        universe_stats=stage_a["stats"],
    )

    assert stage_c["intraday_status"] == "ACTIVE"
    assert stage_c["swing_status"] == "ACTIVE"
    assert 1 <= len(stage_c["intraday_rankings"]) <= 5
    assert 1 <= len(stage_c["swing_rankings"]) <= 5

    intra_syms = {r["symbol"] for r in stage_c["intraday_rankings"]}
    swing_syms = {r["symbol"] for r in stage_c["swing_rankings"]}
    assert "AZAD" in intra_syms and "AZAD" in swing_syms
    assert all(r["horizon"] == "INTRADAY" and r["risk_reward"] >= 1.5 for r in stage_c["intraday_rankings"])
    assert all(r["horizon"] == "SWING" and r["risk_reward"] >= 1.5 for r in stage_c["swing_rankings"])

    # Also verify independent NO_TRADE: neutral 5m with bullish daily keeps Swing ACTIVE while Intraday is NO_TRADE
    map_5m_flat = {sym: _make_5m_df(prev_close=px, trend="NEUTRAL", today_date="2026-12-04") for sym, _, px in picks_input}
    sb_split = asyncio.run(analyze_shortlist(stage_a["candidates"], ohlcv_5m_map=map_5m_flat, ohlcv_1d_map=map_1d))
    sc_split = rank_and_select_final(sb_split, min_score=50.0, nifty_trend="BULLISH", universe_stats=stage_a["stats"])
    assert sc_split["intraday_status"] == "NO_TRADE"
    assert sc_split["intraday_rankings"] == []
    assert sc_split["swing_status"] == "ACTIVE"
    assert len(sc_split["swing_rankings"]) >= 1


def test_dynamic_priority_symbols_and_screener_freshness_gate(monkeypatch, tmp_path):
    """Verify api.service merges non-Tier-1 picks ahead of legacy Tier-1 and stock_screener rejects stale/illiquid bars."""
    from api import service as svc_mod
    from agents import stock_screener

    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda k, default=None: {
            "intraday_rankings": [{"symbol": "AZAD"}],
            "swing_rankings": [{"symbol": "FLUOROCHEM"}],
        } if k == "daily_selection:v1" else default,
    )
    merged = svc_mod.get_dynamic_priority_symbols(["RELIANCE", "TCS"])
    assert merged[:2] == ["AZAD", "FLUOROCHEM"]
    assert "RELIANCE" in merged

    # Stale >7d bar or illiquid penny bar must be rejected
    from datetime import datetime, timedelta
    recent_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    stale_df = _make_daily_df(base_price=500.0, end_date="2025-01-10")
    illiquid_df = _make_daily_df(base_price=12.0, end_date=recent_date)
    fresh_liquid_df = _make_daily_df(base_price=500.0, end_date=recent_date)
    assert stock_screener._is_bar_fresh_and_liquid(stale_df) is False
    assert stock_screener._is_bar_fresh_and_liquid(illiquid_df) is False
    assert stock_screener._is_bar_fresh_and_liquid(fresh_liquid_df) is True


def test_horizon_outcome_resolution_via_router(tmp_path, monkeypatch):
    """Verify record_daily_selections + resolve_open_selection_outcomes_async resolves INTRADAY and SWING picks."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db import connection as db_conn
    from db.models import Base
    from agents.selector.outcome_tracker import record_daily_selections, resolve_open_selection_outcomes_async

    db_file = tmp_path / "sel_horizon.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    monkeypatch.setattr(db_conn, "SessionLocal", TestSession)
    monkeypatch.setattr(db_conn, "init_db", lambda: None)
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda *a, **kw: None)

    payload = {
        "selection_date": "2026-12-03",
        "phase": "ACTIVE_INTRADAY",
        "intraday_rankings": [{
            "rank": 1, "symbol": "AZAD", "sector": "Capital Goods", "horizon": "INTRADAY",
            "opportunity_score": 81.0, "direction": "LONG", "strategy_name": "VWAP_EMA_MOMENTUM",
            "entry_ref": 2600.0, "stop_loss": 2560.0, "target": 2680.0, "risk_reward": 2.0,
            "relative_volume": 2.4, "ltp": 2600.0, "quote_freshness": "LIVE",
        }],
        "swing_rankings": [{
            "rank": 1, "symbol": "AZAD", "sector": "Capital Goods", "horizon": "SWING",
            "opportunity_score": 82.0, "direction": "LONG", "strategy_name": "SWING_10D_BREAKOUT",
            "entry_ref": 2600.0, "stop_loss": 2500.0, "target": 2800.0, "risk_reward": 2.0,
            "relative_volume": 2.4, "ltp": 2600.0, "quote_freshness": "LIVE",
        }],
    }
    recorded = record_daily_selections(payload, run_id="test-dual-horizon")
    assert recorded == 2

    class _FakeRouter:
        async def get_batch_ohlcv(self, syms, period="1mo", interval="1d"):
            return {
                "AZAD": pd.DataFrame({
                    "timestamp": [pd.Timestamp("2026-12-03"), pd.Timestamp("2026-12-04")],
                    "open": [2600.0, 2690.0],
                    "high": [2695.0, 2820.0],
                    "low": [2590.0, 2680.0],
                    "close": [2685.0, 2810.0],
                    "volume": [1_000_000.0, 1_200_000.0],
                })
            }

    monkeypatch.setattr("data.router.get_default_router", lambda: _FakeRouter())
    res = asyncio.run(resolve_open_selection_outcomes_async())
    assert res["resolved_count"] == 2
    assert res["win_rate_pct"] == 100.0


def test_intraday_outcome_5m_no_lookahead_and_regrade(tmp_path, monkeypatch):
    """Intraday outcomes at 10:11 IST must never trigger false SL_HIT from 09:20 pre-entry bars."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db import connection as db_conn
    from db.models import Base
    from agents.selector.outcome_tracker import record_daily_selections, evaluate_selection_outcomes

    db_file = tmp_path / "sel_5m_regrade.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    monkeypatch.setattr(db_conn, "SessionLocal", TestSession)
    monkeypatch.setattr(db_conn, "init_db", lambda: None)
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda *a, **kw: None)

    payload = {
        "selection_date": "2026-12-04",
        "phase": "ACTIVE_INTRADAY",
        "intraday_rankings": [{
            "rank": 1, "symbol": "COFORGE", "sector": "IT", "horizon": "INTRADAY",
            "opportunity_score": 77.5, "direction": "LONG", "strategy_name": "PDH_BREAKOUT",
            "entry_ref": 2102.0, "stop_loss": 2085.33, "target": 2135.34, "risk_reward": 2.0,
            "relative_volume": 1.4, "ltp": 2102.0, "quote_freshness": "LIVE",
            "exchange_timestamp": "2026-12-04T04:41:20+00:00",  # 10:11:20 IST
        }],
    }
    assert record_daily_selections(payload, run_id="test-5m-regrade") == 1

    # 1D bar includes 09:20 morning low (2069.9 < SL 2085.33) -> simulates prior false SL_HIT
    df_1d = {
        "COFORGE": pd.DataFrame({
            "timestamp": [pd.Timestamp("2026-12-04")],
            "open": [2076.0], "high": [2123.7], "low": [2069.9], "close": [2122.0], "volume": [1_000_000.0],
        })
    }
    res_1d = evaluate_selection_outcomes(df_1d)
    assert res_1d["recent"][0]["outcome_status"] == "SL_HIT"

    # Now regrade with true post-10:11 5m bars (post-entry low 2089.3 > SL 2085.33, closes 2122.0)
    df_5m = {
        "COFORGE": pd.DataFrame({
            "timestamp": [
                pd.Timestamp("2026-12-04 09:20:00"),
                pd.Timestamp("2026-12-04 10:10:00"),
                pd.Timestamp("2026-12-04 10:15:00"),
                pd.Timestamp("2026-12-04 15:25:00"),
            ],
            "open": [2075.0, 2100.0, 2102.0, 2118.0],
            "high": [2082.0, 2103.0, 2110.0, 2123.7],
            "low": [2069.9, 2096.0, 2089.3, 2115.0],
            "close": [2079.0, 2101.0, 2108.0, 2122.0],
            "volume": [100_000.0, 120_000.0, 150_000.0, 200_000.0],
        })
    }
    res_5m = evaluate_selection_outcomes(df_1d, intraday_5m_by_symbol=df_5m)
    assert res_5m["recent"][0]["outcome_status"] == "EOD_CLOSE"
    assert res_5m["recent"][0]["realized_return_pct"] > 0.9


def test_intraday_sl_noise_floor_preserves_rr():
    """Verify _apply_intraday_sl_floor widens razor-thin stops while keeping R:R >= 1.5."""
    from agents.selector.stage_b_analyzer import _apply_intraday_sl_floor

    sl, tp, rr = _apply_intraday_sl_floor(
        entry_ref=2100.0,
        stop_loss=2090.0,  # 0.47% too tight
        target=2120.0,
        direction="LONG",
        daily_atr=60.0,    # 0.35 * 60 = 21.0 vs 1.1% * 2100 = 23.1 -> 23.1 buffer
        min_rr=1.5,
    )
    assert (2100.0 - sl) / 2100.0 >= 0.0109
    assert rr >= 1.5
    assert tp > 2120.0


def test_fno_client_circuit_breaker_and_provenance(monkeypatch):
    """Verify fno_client surfaces honest ATR_FALLBACK reason and short-circuits repeat failures."""
    from api import fno_client

    monkeypatch.setenv("FEED_SERVICE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(fno_client, "_FNO_CACHE", {})
    monkeypatch.setattr(fno_client, "_FNO_CIRCUIT_UNTIL", 0.0)
    monkeypatch.setattr(fno_client, "_FNO_NO_CHAIN_UNTIL", 0.0)
    monkeypatch.setattr(fno_client, "_load_cached_fno_snapshot_sync", lambda *a, **kw: None)

    calls = {"n": 0}

    class _FailClient:
        async def get(self, *a, **kw):
            calls["n"] += 1
            raise RuntimeError("connect error")

    monkeypatch.setattr(fno_client, "_get_async_client", lambda *_a: _FailClient())

    d1 = asyncio.run(fno_client.fetch_fno_analytics("NIFTY 50", spot=25600.0, atr=300.0))
    d2 = asyncio.run(fno_client.fetch_fno_analytics("RELIANCE", spot=1380.0, atr=22.0))
    assert d1["envelope_source"] == "ATR_FALLBACK"
    assert d1["feed_status"] == "ATR_FALLBACK"
    assert d1["feed_reason"]
    assert d2["envelope_source"] == "ATR_FALLBACK"
    assert calls["n"] == 1  # Second call short-circuited cleanly


def test_prediction_persisted_cache_excludes_vetoed(monkeypatch):
    """Verify prediction_cache:v1 loads clean PREDICTION_ACTIVE and skips vetoed payloads."""
    import time
    from agents.ai_engine import prediction_engine as pe

    store = {}
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: store.get(k))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: store.__setitem__(k, v))

    now_ts = time.time()
    pe._save_persisted_prediction_sync(
        "NIFTY 50",
        {"status": "PREDICTION_ACTIVE", "is_vetoed": False, "_cached_at": now_ts, "direction": "UP"},
    )
    pe._save_persisted_prediction_sync(
        "BADSYM",
        {"status": "PREDICTION_ACTIVE", "is_vetoed": True, "_cached_at": now_ts, "direction": "SKIP"},
    )
    loaded = pe._load_persisted_prediction_sync("NIFTY 50")
    assert loaded is not None and loaded["direction"] == "UP"
    assert pe._load_persisted_prediction_sync("BADSYM") is None



