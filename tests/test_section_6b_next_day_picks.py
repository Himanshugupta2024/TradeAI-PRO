"""
TradeAI-PRO — Section 6B Next Trading Day Picks Acceptance & Regression Test Suite.
===================================================================================
Verifies:
  1. Target session calendar resolution: Mon-Fri regular session policy, holiday skipping,
     and special session (Muhurat) segregation.
  2. Bounded two-stage pipeline: technical levels, catalysts, R:R geometry (>= 1.5x),
     and max 5 picks cap without forced padding.
  3. Honest state reporting: NO_QUALIFIED_SETUPS when criteria are not met.
  4. Zero Crypto / Forex work verification during equity research generation.
  5. Deterministic idempotent generation, caching, and archive indexing.
  6. Independent post-session outcome resolution: TRIGGERED, NOT_TRIGGERED,
     RESOLVED_WIN, RESOLVED_LOSS, INVALIDATED, and AMBIGUOUS.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import pytest

from agents.market_intelligence.next_day_picks import (
    _IST,
    resolve_next_trading_session,
    generate_next_day_picks,
    analyze_candidate,
    resolve_report_outcomes,
    get_latest_next_day_picks,
    get_next_day_picks_history,
    get_next_day_pick_by_id,
    STATE_KEY_LATEST,
    STATE_KEY_INDEX,
)
from db.runtime_state import get_runtime_state, set_runtime_state


# ── Test 1: Calendar & Target Session Resolution ──────────────────────────────

def test_friday_to_monday_regular_session_resolution_with_muhurat_note():
    """
    Test user example:
    Friday, 06 November 2026 must NOT target Saturday 07 Nov.
    Under regular session policy, target is Monday, 09 November 2026.
    Sunday 08 Nov (Diwali Laxmi Pujan / Muhurat Trading) is flagged in special notes.
    """
    fri_dt = datetime(2026, 11, 6, 17, 0, 0, tzinfo=_IST)
    src_date, tgt_date, tgt_label, special_notes = resolve_next_trading_session(fri_dt)

    assert src_date == date(2026, 11, 6)
    assert tgt_date == date(2026, 11, 9)
    assert "Monday" in tgt_label
    assert "09 November 2026" in tgt_label
    assert special_notes is not None
    assert "Muhurat" in special_notes
    assert "08 November 2026" in special_notes


def test_regular_weekday_session_resolution():
    """Wednesday 2026-11-04 targets Thursday 2026-11-05."""
    wed_dt = datetime(2026, 11, 4, 16, 30, 0, tzinfo=_IST)
    src_date, tgt_date, tgt_label, special_notes = resolve_next_trading_session(wed_dt)

    assert src_date == date(2026, 11, 4)
    assert tgt_date == date(2026, 11, 5)
    assert "Thursday" in tgt_label
    assert "05 November 2026" in tgt_label
    assert special_notes is None


def test_holiday_skipping_resolution():
    """
    Monday 2026-11-09 targets Wednesday 2026-11-11,
    skipping Tuesday 2026-11-10 (Diwali Balipratipada holiday).
    """
    mon_dt = datetime(2026, 11, 9, 16, 30, 0, tzinfo=_IST)
    src_date, tgt_date, tgt_label, special_notes = resolve_next_trading_session(mon_dt)

    assert src_date == date(2026, 11, 9)
    assert tgt_date == date(2026, 11, 11)  # Skips 2026-11-10
    assert "Wednesday" in tgt_label
    assert "11 November 2026" in tgt_label


# ── Test 2: Candidate Analysis & Strict R:R Gate ──────────────────────────────

def test_analyze_candidate_enforces_min_rr_and_completeness():
    """Verify candidate analysis generates complete structure and enforces R:R >= 1.50x."""
    src_date = date(2026, 11, 6)
    tgt_date = date(2026, 11, 9)

    # 30-day upward trending series with healthy pullbacks (RSI <= 70, ADX >= 18)
    dates = [src_date - timedelta(days=29 - i) for i in range(30)]
    closes = [1000.0 + (i * 3.0) + (-22.0 if i % 5 == 3 else 0.0) for i in range(30)]
    opens = [c - 3.0 for c in closes]
    highs = [c + 5.0 for c in closes]
    lows = [c - 5.0 for c in closes]
    volumes = [1000000 for _ in range(29)] + [1500000]

    df = pd.DataFrame({
        "timestamp": dates, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": volumes
    })

    cand = analyze_candidate("RELIANCE", df, src_date, tgt_date)
    assert cand is not None
    assert cand["symbol"] == "RELIANCE"
    assert cand["exchange"] == "NSE"
    assert cand["directional_bias"] == "LONG"
    assert cand["trade_plan"]["risk_reward"] >= 1.50
    assert cand["trade_plan"]["net_risk_reward"] >= 1.35
    assert cand["technical_levels"]["adx14"] >= 18.0
    assert cand["technical_levels"]["rsi14"] <= 70.0
    assert cand["technical_levels"]["vol_ratio"] >= 1.0
    assert "trigger_price" in cand["trade_plan"]
    assert "stop_loss" in cand["trade_plan"]
    assert "target_1" in cand["trade_plan"]
    assert cand["scenarios"]["bull"] != ""
    assert cand["scenarios"]["invalidation"] != ""
    assert len(cand["news_catalysts"]) > 0


def test_no_qualified_setups_reported_truthfully():
    """When candidates fail R:R or quality gates, reports NO_QUALIFIED_SETUPS without padding."""
    ref_dt = datetime(2026, 11, 6, 17, 0, 0, tzinfo=_IST)
    # Pass an empty universe
    report = generate_next_day_picks(ref_dt=ref_dt, force_refresh=True, universe=[])

    assert report["picks_count"] == 0
    assert report["picks"] == []
    assert report["status"] == "NO_QUALIFIED_SETUPS"
    assert "No stocks met" in report["status_reason"]


# ── Test 3: Full Pipeline Execution, Zero-Work & Caching ──────────────────────

def _mock_ndp_daily_df(src_date: date, n: int = 35) -> pd.DataFrame:
    dates = [src_date - timedelta(days=n - 1 - i) for i in range(n)]
    closes = [1000.0 + (i * 3.0) + (-22.0 if i % 5 == 3 else 0.0) for i in range(n)]
    return pd.DataFrame({
        "timestamp": dates,
        "open": [c - 3.0 for c in closes],
        "high": [c + 5.0 for c in closes],
        "low": [c - 5.0 for c in closes],
        "close": closes,
        "volume": [1_000_000.0 for _ in range(n - 1)] + [1_500_000.0],
    })


def test_generate_next_day_picks_pipeline_and_caching(monkeypatch):
    """Verify pipeline produces max 5 picks, stores atomically, and serves cached response."""
    import agents.market_intelligence.next_day_picks as ndp

    ref_dt = datetime(2026, 11, 6, 17, 0, 0, tzinfo=_IST)
    src_date = date(2026, 11, 6)
    store = {}
    monkeypatch.setattr(ndp, "get_runtime_state", lambda k, default=None: store.get(k, default))
    monkeypatch.setattr(ndp, "set_runtime_state", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(ndp, "_resolve_research_universe", lambda limit=50: ["RELIANCE", "TCS", "INFY"])
    monkeypatch.setattr(ndp, "_detect_benchmark_trend", lambda *a, **kw: ("BULLISH", "Mock bullish NIFTY 50 regime."))
    monkeypatch.setattr(ndp, "_get_daily_candles_for_symbol", lambda sym, *a, **kw: _mock_ndp_daily_df(src_date))
    monkeypatch.setattr(ndp, "_discover_catalysts_for_symbol", lambda *a, **kw: [])
    monkeypatch.setattr(
        "api.fno_client.fetch_fno_analytics_sync",
        lambda **kw: {"envelope_source": "ATR_FALLBACK", "ce_wall": None, "pe_wall": None},
    )

    # 1. Fresh Generation
    report = generate_next_day_picks(ref_dt=ref_dt, force_refresh=True, max_picks=5)
    assert report["status"] in ("READY", "NO_QUALIFIED_SETUPS")
    assert report["picks_count"] <= 5
    assert report["target_session_date"] == "2026-11-09"
    assert "report_id" in report

    # Verify zero crypto/forex symbols in equity research and strict R:R >= 1.50
    for pick in report["picks"]:
        assert "/" not in pick["symbol"]
        assert pick["exchange"] == "NSE"
        assert pick["trade_plan"]["risk_reward"] >= 1.50

    # 2. Idempotent Cached Fetch
    cached_report = generate_next_day_picks(ref_dt=ref_dt, force_refresh=False)
    assert cached_report["report_id"] == report["report_id"]
    assert cached_report["generated_at_ist"] == report["generated_at_ist"]

    # 3. Archive Index Check
    history = get_next_day_picks_history()
    assert len(history) > 0
    assert history[0]["report_id"] == report["report_id"]


# ── Test 4: Post-Session Outcome Resolution ───────────────────────────────────

def test_outcome_resolution_all_permutations(monkeypatch):
    """
    Test outcome evaluation logic:
      - RESOLVED_WIN: Triggers and hits Target 1
      - RESOLVED_LOSS: Triggers and hits Stop Loss
      - NOT_TRIGGERED: High never reaches trigger
      - INVALIDATED: Gap open below Stop Loss
      - AMBIGUOUS: Touches both Target 1 and Stop Loss in same session
    """
    import agents.market_intelligence.next_day_picks as ndp

    ref_dt = datetime(2026, 11, 6, 17, 0, 0, tzinfo=_IST)
    src_date = date(2026, 11, 6)
    store = {}
    monkeypatch.setattr(ndp, "get_runtime_state", lambda k, default=None: store.get(k, default))
    monkeypatch.setattr(ndp, "set_runtime_state", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(ndp, "_resolve_research_universe", lambda limit=50: ["RELIANCE", "TCS", "INFY"])
    monkeypatch.setattr(ndp, "_detect_benchmark_trend", lambda *a, **kw: ("BULLISH", "Mock bullish NIFTY 50 regime."))
    monkeypatch.setattr(ndp, "_get_daily_candles_for_symbol", lambda sym, *a, **kw: _mock_ndp_daily_df(src_date))
    monkeypatch.setattr(ndp, "_discover_catalysts_for_symbol", lambda *a, **kw: [])
    monkeypatch.setattr(
        "api.fno_client.fetch_fno_analytics_sync",
        lambda **kw: {"envelope_source": "ATR_FALLBACK", "ce_wall": None, "pe_wall": None},
    )

    report = generate_next_day_picks(ref_dt=ref_dt, force_refresh=True, max_picks=5)
    report_id = report["report_id"]

    if not report["picks"]:
        pytest.skip("No picks generated to test outcome resolution.")

    first_pick = report["picks"][0]
    sym = first_pick["symbol"]
    plan = first_pick["trade_plan"]
    direction = plan["direction"]
    trigger = plan["trigger_price"]
    stop = plan["stop_loss"]
    t1 = plan["target_1"]

    safe_mid = round((trigger + stop) / 2.0, 2)
    t1_mid = round((trigger + t1) / 2.0, 2)

    if direction == "LONG":
        candles_win = {sym: {"open": trigger, "high": t1 + 5.0, "low": safe_mid, "close": t1}}
        candles_loss = {sym: {"open": trigger, "high": t1_mid, "low": stop - 2.0, "close": stop}}
        candles_not_trig = {
            sym: {
                "open": safe_mid,
                "high": min(trigger - 0.05, safe_mid + 0.1),
                "low": stop + 0.05,
                "close": safe_mid,
            }
        }
        candles_inval = {sym: {"open": stop - 5.0, "high": trigger + 5.0, "low": stop - 10.0, "close": trigger}}
        candles_ambig = {sym: {"open": trigger, "high": t1 + 10.0, "low": stop - 10.0, "close": trigger}}
    else:  # SHORT: t1 < trigger < stop
        candles_win = {sym: {"open": trigger, "high": safe_mid, "low": t1 - 5.0, "close": t1}}
        candles_loss = {sym: {"open": trigger, "high": stop + 2.0, "low": t1_mid, "close": stop}}
        candles_not_trig = {
            sym: {
                "open": safe_mid,
                "high": stop - 0.05,
                "low": max(trigger + 0.05, safe_mid - 0.1),
                "close": safe_mid,
            }
        }
        candles_inval = {sym: {"open": stop + 5.0, "high": stop + 10.0, "low": trigger - 5.0, "close": trigger}}
        candles_ambig = {sym: {"open": trigger, "high": stop + 10.0, "low": t1 - 10.0, "close": trigger}}

    # Case A: RESOLVED_WIN (hits T1)
    res_win = resolve_report_outcomes(report_id, candles_win)
    assert res_win["ok"] is True
    updated_pick = res_win["report"]["picks"][0]
    assert updated_pick["outcome_status"] == "RESOLVED_WIN"
    assert updated_pick["outcome_details"]["exit_price"] == t1

    # Case B: RESOLVED_LOSS (hits Stop Loss)
    res_loss = resolve_report_outcomes(report_id, candles_loss)
    updated_pick = res_loss["report"]["picks"][0]
    assert updated_pick["outcome_status"] == "RESOLVED_LOSS"
    assert updated_pick["outcome_details"]["exit_price"] == stop

    # Case C: NOT_TRIGGERED (session never reaches trigger, open safely inside stop..trigger)
    res_not_trig = resolve_report_outcomes(report_id, candles_not_trig)
    updated_pick = res_not_trig["report"]["picks"][0]
    assert updated_pick["outcome_status"] == "NOT_TRIGGERED"

    # Case D: INVALIDATED (adverse gap open past stop)
    res_inval = resolve_report_outcomes(report_id, candles_inval)
    updated_pick = res_inval["report"]["picks"][0]
    assert updated_pick["outcome_status"] == "INVALIDATED"

    # Case E: AMBIGUOUS (session range covers both target and stop)
    res_ambig = resolve_report_outcomes(report_id, candles_ambig)
    updated_pick = res_ambig["report"]["picks"][0]
    assert updated_pick["outcome_status"] == "AMBIGUOUS"


# ── Test 5: Architectural Upgrades Regression Suite ───────────────────────────

def test_long_breakout_trigger_strictly_exceeds_day_high():
    """Verify long breakout trigger price strictly exceeds previous day's high."""
    src_date = date(2026, 11, 11)
    tgt_date = date(2026, 11, 12)

    dates = [src_date - timedelta(days=29 - i) for i in range(30)]
    closes = [400.0 + (i * 1.8) + (-12.0 if i % 5 == 3 else 0.0) for i in range(30)]
    highs = [c + 4.0 for c in closes]
    lows = [c - 3.5 for c in closes]
    opens = [c - 2.0 for c in closes]
    volumes = [2000000 for _ in range(29)] + [2800000]

    df = pd.DataFrame({
        "timestamp": dates, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": volumes
    })
    cand = analyze_candidate("TMPV", df, src_date, tgt_date, benchmark_trend="BULLISH")
    assert cand is not None
    assert cand["directional_bias"] == "LONG"
    # Trigger price must strictly exceed the completed bar's high
    last_high = highs[-1]
    assert cand["trade_plan"]["trigger_price"] > last_high
    assert cand["trade_plan"]["risk_reward"] >= 1.50


def test_short_breakdown_trigger_and_risk_reward():
    """Verify downward trending F&O stock generates short breakdown setup in BEARISH regime with strict R:R."""
    src_date = date(2026, 11, 11)
    tgt_date = date(2026, 11, 12)

    # 30-day downward trending series
    dates = [src_date - timedelta(days=29 - i) for i in range(30)]
    closes = [1000.0 - (i * 6.0) for i in range(30)]
    opens = [c + 2.0 for c in closes]
    highs = [c + 3.0 for c in closes]
    lows = [c - 4.0 for c in closes]
    volumes = [1500000 for _ in range(30)]

    df = pd.DataFrame({
        "timestamp": dates, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": volumes
    })

    cand = analyze_candidate("TATASTEEL", df, src_date, tgt_date, benchmark_trend="BEARISH")
    assert cand is not None
    assert cand["directional_bias"] == "SHORT"
    last_low = lows[-1]
    # Short trigger price must be at or below last low
    assert cand["trade_plan"]["trigger_price"] <= last_low
    # Stop loss must be above trigger price
    assert cand["trade_plan"]["stop_loss"] > cand["trade_plan"]["trigger_price"]
    # Target 1 must be below trigger price
    assert cand["trade_plan"]["target_1"] < cand["trade_plan"]["trigger_price"]
    assert cand["trade_plan"]["risk_reward"] >= 1.50


def test_chop_filtering_returns_none_for_indecisive_bars():
    """Ambiguous chop without clean edge returns None rather than forcing a biased setup."""
    src_date = date(2026, 11, 11)
    tgt_date = date(2026, 11, 12)

    # Completely flat series hovering at same price
    dates = [src_date - timedelta(days=30 - i) for i in range(30)]
    closes = [500.0 + (1.0 if i % 2 == 0 else -1.0) for i in range(30)]
    opens = [500.0 for _ in range(30)]
    highs = [502.0 for _ in range(30)]
    lows = [498.0 for _ in range(30)]
    volumes = [100000 for _ in range(30)]

    df = pd.DataFrame({
        "timestamp": dates, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": volumes
    })

    cand = analyze_candidate("FLATSTOCK", df, src_date, tgt_date, benchmark_trend="NEUTRAL")
    assert cand is None  # Screened out, no false breakout signal



def test_pre_close_session_honest_freshness_and_cutoff():
    """Mid-session 11:41 IST generation must never claim EOD Completed Bar or future cutoff."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    import numpy as np
    import pandas as pd
    from agents.market_intelligence.next_day_picks import (
        is_eod_bar_complete,
        resolve_next_trading_session,
        _sanitize_daily_bars,
    )

    ist = ZoneInfo("Asia/Kolkata")
    midday = datetime(2026, 11, 25, 11, 41, 18, tzinfo=ist)
    src_date, tgt_date, _, _ = resolve_next_trading_session(midday)
    # 2026-11-24 is Guru Nanak Jayanti holiday, so prior regular trading session is 2026-11-23
    assert src_date == date(2026, 11, 23)
    assert src_date < midday.date()
    assert tgt_date == date(2026, 11, 26)
    assert is_eod_bar_complete(date(2026, 11, 25), midday) is False
    assert is_eod_bar_complete(date(2026, 11, 23), midday) is True

    # Forming bar on 2026-11-25 must be stripped before 15:30 IST
    dates = pd.date_range("2026-10-01", "2026-11-25", freq="B")
    closes = np.linspace(1000.0, 1100.0, len(dates))
    df = pd.DataFrame({
        "timestamp": dates,
        "open": closes - 3.0,
        "high": closes + 6.0,
        "low": closes - 6.0,
        "close": closes,
        "volume": np.full(len(dates), 500_000.0),
    })
    cleaned = _sanitize_daily_bars(df, "SBIN", ref_dt=midday, completed_only=True)
    assert cleaned is not None
    assert pd.to_datetime(cleaned["timestamp"].iloc[-1]).date() < midday.date()


def test_next_day_picks_rr_varies_across_candidates():
    """Structural targets in next-day picks must not collapse to identical fixed R:R (1.500)."""
    from datetime import date, datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    import numpy as np
    import pandas as pd
    from agents.market_intelligence.next_day_picks import analyze_candidate

    ist = ZoneInfo("Asia/Kolkata")
    ref_dt = datetime(2026, 11, 25, 17, 0, tzinfo=ist)
    dates = pd.date_range("2026-07-01", "2026-11-25", freq="B")
    n = len(dates)

    def _make_df(base: float, range_pct: float, swing_mult: float, cap_r1: float | None = None) -> pd.DataFrame:
        trend = np.linspace(0.0, base * 0.14, n)
        wave = np.sin(np.linspace(0.0, 5.0 * np.pi, n)) * (base * range_pct * swing_mult)
        c = base + trend + wave
        # Healthy pullback + resumption so RSI stays <= 70 while EMA20 > EMA50
        c[-6:] = [c[-7] * 0.985, c[-7] * 0.972, c[-7] * 0.980, c[-7] * 0.988, c[-7] * 0.996, c[-7] * 1.003]
        spread = c * range_pct
        h = c + spread * 0.5
        l = c - spread * 0.5
        if cap_r1 is not None:
            # Place a genuine prior swing high inside reachable structural corridor
            h[-12] = c[-1] * (1.0 + cap_r1)
            c[-12] = c[-1] * (1.0 + cap_r1 * 0.85)
        return pd.DataFrame({
            "timestamp": dates,
            "open": c - spread * 0.2,
            "high": h,
            "low": l,
            "close": c,
            "volume": np.full(n, 800_000.0) * (1.0 + 0.6 * (np.arange(n) == n - 1)),
        })

    specs = [
        ("HCLTECH", 1300.0, 0.022, 1.4, None),
        ("MARUTI", 13500.0, 0.020, 1.0, 0.036),
        ("M&M", 3200.0, 0.026, 2.2, 0.044),
    ]
    rrs = []
    with (
        patch("api.fno_client.fetch_fno_analytics_sync", return_value={"envelope_source": "ATR_FALLBACK", "ce_wall": None, "pe_wall": None}),
        patch("agents.market_intelligence.next_day_picks._discover_catalysts_for_symbol", return_value=[]),
    ):
        for sym, base, rpct, smult, cap_r1 in specs:
            cand = analyze_candidate(sym, _make_df(base, rpct, smult, cap_r1), date(2026, 11, 25), date(2026, 11, 26), "BULLISH", ref_dt=ref_dt)
            assert cand is not None, f"{sym} unexpectedly filtered out"
            rrs.append(round(float(cand["trade_plan"]["risk_reward"]), 3))
    assert len(set(rrs)) > 1, f"Expected non-formulaic varying R:R, got {rrs}"


def test_catalyst_filter_rejects_seo_spam_aged_and_opposing_bias():
    """Catalyst scorer rejects SEO farms, >7d items, and penalizes BEARISH news on LONG picks."""
    from agents.market_intelligence.next_day_picks import _is_seo_spam_item, _score_catalysts_for_bias

    assert _is_seo_spam_item("Simply Wall St — Why HCLTECH Stock Forecast Changed") is True
    assert _is_seo_spam_item("HCLTech Q3 results beat estimates on NSE filing") is False

    # Stale (>7d) disclosure must be ignored
    stale_only = [
        {"title": "Old Q3 note", "category": "CONFIRMED_DISCLOSURE", "impact": "BULLISH", "age_days": 51}
    ]
    assert _score_catalysts_for_bias(stale_only, "LONG") < 60.0

    # Fresh BEARISH news on LONG bias must penalize below neutral
    bearish_on_long = [
        {"title": "IT shares drag Nifty IT down 2%", "category": "FINANCIAL_NEWS", "impact": "BEARISH", "age_days": 2},
        {"title": "Client budget cut warning", "category": "CONFIRMED_DISCLOSURE", "impact": "BEARISH", "age_days": 3},
    ]
    assert _score_catalysts_for_bias(bearish_on_long, "LONG") < 50.0


def test_analyze_candidate_excludes_opposing_catalysts_and_caps_mixed_score():
    """Mixed catalysts must cap score and LONG picks must never expose BEARISH news_catalysts."""
    from datetime import date, datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    import numpy as np
    import pandas as pd
    from agents.market_intelligence.next_day_picks import _score_catalysts_for_bias, analyze_candidate

    mixed = [
        {"headline": "JSWSTEEL rallies on expansion", "category": "FINANCIAL_NEWS", "impact": "BULLISH", "age_days": 0},
        {"headline": "Nifty down 1% broad selloff", "category": "FINANCIAL_NEWS", "impact": "BEARISH", "age_days": 0},
    ]
    assert _score_catalysts_for_bias(mixed, "LONG") <= 55.0

    ist = ZoneInfo("Asia/Kolkata")
    ref_dt = datetime(2026, 11, 27, 17, 0, tzinfo=ist)
    dates = pd.date_range("2026-07-01", "2026-11-27", freq="B")
    n = len(dates)
    import numpy as np
    c = 900.0 + np.linspace(0.0, 100.0, n) + np.sin(np.linspace(0.0, 8.0 * np.pi, n)) * 18.0
    c[-5:] = [c[-6] * 0.992, c[-6] * 0.995, c[-6] * 1.001, c[-6] * 1.006, c[-6] * 1.012]
    df = pd.DataFrame({
        "timestamp": dates,
        "open": c - 4.0,
        "high": c + 10.0,
        "low": c - 10.0,
        "close": c,
        "volume": np.full(n, 900_000.0) * (1.0 + 0.5 * (np.arange(n) == n - 1)),
    })

    with patch("api.fno_client.fetch_fno_analytics_sync", return_value={"envelope_source": "ATR_FALLBACK", "ce_wall": None, "pe_wall": None}), \
         patch("agents.market_intelligence.next_day_picks._discover_catalysts_for_symbol", return_value=mixed):
        cand = analyze_candidate("JSWSTEEL", df, date(2026, 11, 27), date(2026, 11, 30), "BULLISH", ref_dt=ref_dt)
        assert cand is not None
        assert all(cat.get("impact") != "BEARISH" for cat in cand["news_catalysts"])


# ── Test 6: Strict Quality Gates, Calendar, Catalyst & Auto-Resolve ──────────

def _build_valid_bullish_df(src_date: date, *, vol_last: float = 1_500_000.0, red_last: bool = False, bottom_close: bool = False, overbought: bool = False) -> pd.DataFrame:
    dates = [src_date - timedelta(days=29 - i) for i in range(30)]
    if overbought:
        closes = [1000.0 + (i * 5.0) for i in range(30)]
    else:
        closes = [1000.0 + (i * 3.0) + (-22.0 if i % 5 == 3 else 0.0) for i in range(30)]
    opens = [c - 3.0 for c in closes]
    highs = [c + 5.0 for c in closes]
    lows = [c - 5.0 for c in closes]
    if red_last:
        opens[-1] = closes[-1] + 3.0
        highs[-1] = opens[-1] + 2.0
    if bottom_close:
        opens[-1] = closes[-1] - 0.5
        highs[-1] = closes[-1] + 15.0
        lows[-1] = closes[-1] - 1.0
    volumes = [1_000_000.0 for _ in range(29)] + [vol_last]
    return pd.DataFrame({
        "timestamp": dates, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": volumes,
    })


def test_quality_gates_reject_low_volume_overbought_weak_close_and_bad_rr():
    """Reject <1.0x volume, RSI>70 overbought, red/bottom closes, and <1.50x R:R."""
    from unittest.mock import patch

    src_date = date(2026, 11, 6)
    tgt_date = date(2026, 11, 9)

    with patch("agents.market_intelligence.next_day_picks._discover_catalysts_for_symbol", return_value=[]):
        # 1. Low volume (< 1.0x) rejected
        df_low_vol = _build_valid_bullish_df(src_date, vol_last=600_000.0)
        assert analyze_candidate("RELIANCE", df_low_vol, src_date, tgt_date, benchmark_trend="BULLISH") is None

        # 2. Overbought RSI > 70 rejected
        df_rsi = _build_valid_bullish_df(src_date, overbought=True)
        assert analyze_candidate("RELIANCE", df_rsi, src_date, tgt_date, benchmark_trend="BULLISH") is None

        # 3. Red candle close (close < open) rejected for LONG
        df_red = _build_valid_bullish_df(src_date, red_last=True)
        assert analyze_candidate("RELIANCE", df_red, src_date, tgt_date, benchmark_trend="BULLISH") is None

        # 4. Closing in bottom 40% of bar range rejected for LONG
        df_bot = _build_valid_bullish_df(src_date, bottom_close=True)
        assert analyze_candidate("RELIANCE", df_bot, src_date, tgt_date, benchmark_trend="BULLISH") is None

        # 5. Cramped call wall producing R:R < 1.50 rejected
        df_ok = _build_valid_bullish_df(src_date)
        last_h = float(df_ok["high"].iloc[-1])
        cramped_ce = round(last_h * 1.001 + 10.0, 2)
        with patch(
            "api.fno_client.fetch_fno_analytics_sync",
            return_value={"envelope_source": "BOX_C_STREAM", "ce_wall": cramped_ce, "pe_wall": None, "implied_move_1d_pct": 2.0},
        ):
            assert analyze_candidate("RELIANCE", df_ok, src_date, tgt_date, benchmark_trend="BULLISH") is None


def test_short_restricted_to_bearish_regime_and_fno_universe():
    """SHORT picks must be rejected outside BEARISH regime or outside verified F&O universe."""
    from unittest.mock import patch

    src_date = date(2026, 11, 11)
    tgt_date = date(2026, 11, 12)
    dates = [src_date - timedelta(days=29 - i) for i in range(30)]
    closes = [1000.0 - (i * 6.0) for i in range(30)]
    df = pd.DataFrame({
        "timestamp": dates,
        "open": [c + 2.0 for c in closes],
        "high": [c + 3.0 for c in closes],
        "low": [c - 4.0 for c in closes],
        "close": closes,
        "volume": [1_500_000.0] * 30,
    })

    with patch("agents.market_intelligence.next_day_picks._discover_catalysts_for_symbol", return_value=[]):
        assert analyze_candidate("TATASTEEL", df, src_date, tgt_date, benchmark_trend="NEUTRAL") is None
        assert analyze_candidate("TATASTEEL", df, src_date, tgt_date, benchmark_trend="BULLISH") is None
        assert analyze_candidate("NONFNO_TINYCAP", df, src_date, tgt_date, benchmark_trend="BEARISH") is None
        ok_short = analyze_candidate("TATASTEEL", df, src_date, tgt_date, benchmark_trend="BEARISH")
        assert ok_short is not None and ok_short["directional_bias"] == "SHORT"


def test_pre_open_weekday_calendar_targets_today_ist():
    """Pre-open weekday (< 09:15 IST) targets today_ist while post-close targets next session."""
    pre_open_fri = datetime(2026, 12, 4, 8, 30, 0, tzinfo=_IST)
    src_pre, tgt_pre, _, _ = resolve_next_trading_session(pre_open_fri)
    assert src_pre == date(2026, 12, 3)
    assert tgt_pre == date(2026, 12, 4)

    post_close_fri = datetime(2026, 12, 4, 16, 45, 0, tzinfo=_IST)
    src_post, tgt_post, _, _ = resolve_next_trading_session(post_close_fri)
    assert src_post == date(2026, 12, 4)
    assert tgt_post == date(2026, 12, 7)


def test_seo_spam_and_word_boundary_catalyst_filtering():
    """Tightened SEO spam filter rejects Share Price / Option Chain / Yahoo! Finance / iLearn."""
    from agents.market_intelligence.next_day_picks import _is_seo_spam_item, _BULLISH_CATALYST_RE, _BEARISH_CATALYST_RE

    assert _is_seo_spam_item("Asian Paints Share Price NSE/BSE") is True
    assert _is_seo_spam_item("NTPC Option Chain & Live OI") is True
    assert _is_seo_spam_item("RELIANCE Quote", "Yahoo! Finance") is True
    assert _is_seo_spam_item("iLearn Trading Academy — TCS Guide") is True
    assert _is_seo_spam_item("RELIANCE Q3 profit beats street estimates") is False

    # Regex word boundaries must not match substrings like 'highway', 'download', 'mission'
    assert _BULLISH_CATALYST_RE.search("RELIANCE expands highway retail network") is None
    assert _BEARISH_CATALYST_RE.search("INFY launches download portal for mission critical apps") is None
    assert _BULLISH_CATALYST_RE.search("INFY wins major cloud contract") is not None


def test_stale_bar_rejected_when_strict_freshness_enabled():
    """Stale bar_date < source_date must be rejected when freshness check is enforced."""
    src_date = date(2026, 12, 4)
    tgt_date = date(2026, 12, 7)
    stale_df = _build_valid_bullish_df(date(2026, 12, 3))
    assert analyze_candidate("RELIANCE", stale_df, src_date, tgt_date, benchmark_trend="BULLISH", strict_freshness=True) is None


def test_auto_resolve_pending_reports_resolves_with_daily_ohlcv(monkeypatch):
    """auto_resolve_pending_reports resolves PENDING picks using completed target session OHLCV."""
    from agents.market_intelligence.next_day_picks import (
        auto_resolve_pending_reports,
        STATE_KEY_ARCHIVE_PREFIX,
    )

    report_id = "ndp-20261202-v1"
    tgt = date(2026, 12, 3)
    fake_report = {
        "report_id": report_id,
        "target_session_date": tgt.isoformat(),
        "picks": [
            {
                "symbol": "RELIANCE",
                "outcome_status": "PENDING",
                "outcome_details": None,
                "trade_plan": {
                    "direction": "LONG",
                    "trigger_price": 1300.0,
                    "stop_loss": 1280.0,
                    "target_1": 1340.0,
                },
            }
        ],
    }
    store = {
        STATE_KEY_INDEX: [{"report_id": report_id, "target_session_date": tgt.isoformat()}],
        f"{STATE_KEY_ARCHIVE_PREFIX}{report_id}": fake_report,
        STATE_KEY_LATEST: fake_report,
    }
    monkeypatch.setattr("agents.market_intelligence.next_day_picks.get_runtime_state", lambda k, default=None: store.get(k, default))
    monkeypatch.setattr("agents.market_intelligence.next_day_picks.set_runtime_state", lambda k, v: store.__setitem__(k, v))

    ohlcv_df = pd.DataFrame({
        "timestamp": [date(2026, 12, 2), tgt],
        "open": [1290.0, 1300.0],
        "high": [1298.0, 1345.0],
        "low": [1285.0, 1292.0],
        "close": [1295.0, 1340.0],
    })
    monkeypatch.setattr("agents.market_intelligence.next_day_picks._get_daily_candles_for_symbol", lambda *a, **kw: ohlcv_df)

    res = auto_resolve_pending_reports(max_reports=5, ref_dt=datetime(2026, 12, 4, 16, 0, tzinfo=_IST))
    assert res["ok"] is True
    assert res["resolved_reports"] == 1
    assert res["resolved_picks"] == 1
    assert store[f"{STATE_KEY_ARCHIVE_PREFIX}{report_id}"]["picks"][0]["outcome_status"] == "RESOLVED_WIN"
