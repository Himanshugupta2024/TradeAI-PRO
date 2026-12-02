"""Regression tests for TATAMOTORS demerger alignment, TickSanityGate, and autonomous_cycle hygiene."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

_IST = ZoneInfo("Asia/Kolkata")


def test_tatamotors_symbol_aliases_and_yahoo_alignment():
    from config import settings
    from config.symbol_aliases import SYMBOL_ALIASES
    from data.providers.yahoo import _normalize_yahoo_symbol

    assert settings.NSE_TICKER_MAP["TATAMOTORS"] == "TMCV.NS"
    assert settings.NSE_TICKER_MAP["TMCV"] == "TMCV.NS"
    assert settings.NSE_TICKER_MAP["TMPV"] == "TMPV.NS"

    aliases = SYMBOL_ALIASES["TATAMOTORS"]
    assert aliases[0] == "TMCV.NS"
    assert "TATAMOTORS.NS" not in aliases
    assert "TMPV.NS" in aliases
    assert "TMPV" in aliases
    assert _normalize_yahoo_symbol("TATAMOTORS") == "TMCV.NS"


def test_tatamotors_live_tick_calibration_uses_tmcv_and_preserves_sanity_gate(monkeypatch):
    from agents.market_intelligence import nse_fetcher
    from api.feed_client import validate_live_tick

    assert nse_fetcher._resolve_live_tick_symbol("TATAMOTORS") == "TMCV"
    assert nse_fetcher._resolve_live_tick_symbol("TATAMOTORS.NS") == "TMCV"
    assert nse_fetcher._resolve_live_tick_symbol("TMPV.NS") == "TMPV"
    assert nse_fetcher._resolve_live_tick_symbol("NIFTY 50") == "NIFTY 50"

    # Sanity gate itself remains strict (>20% deviation rejected)
    assert validate_live_tick("TATAMOTORS", 269.85, 426.80) is False
    assert validate_live_tick("TMCV", 425.00, 426.80) is True

    monkeypatch.setenv("FEED_SERVICE_URL", "")

    tv_queried: list[str] = []

    class _FakeTVProvider:
        def __init__(self, timeout: float = 2.5):
            self.timeout = timeout

        def get_quote_sync(self, sym: str):
            tv_queried.append(sym)
            # Only TMCV returns the matching ~421 price; TATAMOTORS would return TMPV ~269
            price = 421.5 if sym == "TMCV" else 269.85
            return SimpleNamespace(price=price, prev_close=420.0, is_valid=lambda: True)

    import data.providers.tradingview as tv_mod

    monkeypatch.setattr(tv_mod, "TradingViewProvider", _FakeTVProvider)

    df = pd.DataFrame({
        "timestamp": [pd.Timestamp("2026-12-02 15:25:00")],
        "open": [419.0],
        "high": [420.5],
        "low": [418.5],
        "close": [420.0],
        "volume": [10_000.0],
    })
    calibrated = nse_fetcher._calibrate_latest_bar_with_tick(df.copy(), "TATAMOTORS")
    assert tv_queried == ["TMCV"]
    assert float(calibrated["close"].iloc[-1]) == 421.5


def test_fetch_ohlcv_box_c_5m_queries_tmcv_for_tatamotors(monkeypatch):
    from agents.market_intelligence import nse_fetcher
    import api.feed_client as feed_client

    monkeypatch.setenv("FEED_SERVICE_URL", "https://feed.example.test")
    monkeypatch.setattr(nse_fetcher, "ensure_ohlcv_cache_table", lambda: None)
    nse_fetcher._cache.clear()

    queried_symbols: list[list[str]] = []

    def _fake_snapshot(syms, timeout=2.0, allow_simulated=False):
        queried_symbols.append(list(syms))
        sym = syms[0]
        bars = [
            {"t": f"2026-12-02T10:{m:02d}:00+05:30", "o": 419.0, "h": 421.0, "l": 418.5, "c": 420.0, "v": 1000}
            for m in range(0, 60, 5)
        ]
        return {
            "source": "SHOONYA_LIVE",
            "quotes": {sym: {"lp": 421.0, "prev_close": 419.5}},
            "bars": {sym: bars},
        }

    monkeypatch.setattr(feed_client, "fetch_feed_snapshot_sync", _fake_snapshot)

    df = nse_fetcher.fetch_ohlcv("TATAMOTORS", period="5d", interval="5m")
    assert queried_symbols == [["TMCV"]]
    assert df is not None and len(df) == 12
    assert float(df["close"].iloc[-1]) == 421.0
    nse_fetcher._cache.clear()


def test_fetch_arbitrary_symbol_routes_tatamotors_case_and_keeps_tmpv_direct(monkeypatch):
    from agents.market_intelligence import nse_fetcher

    nse_fetcher._cache.clear()
    fetch_ohlcv_calls: list[str] = []
    yf_calls: list[str] = []

    def _fake_fetch_ohlcv(sym, period="5d", interval="5m"):
        fetch_ohlcv_calls.append(sym)
        return pd.DataFrame({"timestamp": [pd.Timestamp("2026-12-02 00:00:00")], "close": [420.0]})

    class _FakeTicker:
        def __init__(self, ticker):
            yf_calls.append(ticker)
            self.fast_info = SimpleNamespace(last_price=263.0, currency="INR", exchange="NSE")

        def history(self, **kwargs):
            return pd.DataFrame(
                {"Open": [260.0], "High": [264.0], "Low": [259.0], "Close": [263.0], "Volume": [1000]},
                index=pd.DatetimeIndex([pd.Timestamp("2026-12-02 00:00:00")], name="Date"),
            )

    monkeypatch.setattr(nse_fetcher, "fetch_ohlcv", _fake_fetch_ohlcv)
    monkeypatch.setattr(nse_fetcher.yf, "Ticker", _FakeTicker)
    monkeypatch.setattr(nse_fetcher, "_calibrate_latest_bar_with_tick", lambda df, sym: df)

    nse_fetcher.fetch_arbitrary_symbol("tatamotors", period="5d", interval="1d")
    nse_fetcher.fetch_arbitrary_symbol("TATAMOTORS.NS", period="5d", interval="1d")
    assert fetch_ohlcv_calls == ["TATAMOTORS", "TATAMOTORS"]
    assert yf_calls == []

    # TMPV.NS must fetch TMPV.NS directly rather than redirecting back to TMCV.NS
    tmpv_df = nse_fetcher.fetch_arbitrary_symbol("TMPV.NS", period="5d", interval="1d")
    assert tmpv_df is not None and float(tmpv_df["close"].iloc[-1]) == 263.0
    assert yf_calls == ["TMPV.NS"]

    # validate_nse_symbol should resolve TATAMOTORS.NS to TMCV.NS
    val = nse_fetcher.validate_nse_symbol("TATAMOTORS.NS")
    assert val is not None
    assert yf_calls[-1] == "TMCV.NS"
    nse_fetcher._cache.clear()


def test_autonomous_cycle_warms_ohlcv_cache_and_corporate_events_for_tatamotors(monkeypatch):
    from scripts import autonomous_cycle
    from agents.data_ingestion import corporate_events
    from agents.feature_engine.regime_detector import MarketRegime
    import agents.execution.market_control as mc
    import agents.execution.session_guard as sg
    import db.intraday_store as intraday_store

    events_order: list[str] = []

    def _fake_ensure_cache():
        events_order.append("ensure_ohlcv_cache_table")
        raise RuntimeError("simulated transient db unavailability")

    monkeypatch.setattr(autonomous_cycle, "ensure_ohlcv_cache_table", _fake_ensure_cache)
    monkeypatch.setattr(autonomous_cycle, "init_db", lambda: None)
    monkeypatch.setattr(autonomous_cycle, "is_nse_market_open", lambda dt=None: (True, "SESSION_ACTIVE"))
    monkeypatch.setattr(sg, "is_nse_market_open", lambda dt=None: (True, "SESSION_ACTIVE"))
    monkeypatch.setattr(mc, "is_crypto_forex_enabled", lambda: False)
    monkeypatch.setattr(autonomous_cycle, "evaluate_data_freshness", lambda df, sym: ("LIVE", 60.0))
    monkeypatch.setattr(autonomous_cycle, "record_autonomous_decision_to_db", lambda **kwargs: {})
    monkeypatch.setattr(autonomous_cycle, "set_runtime_state", lambda k, v: None)
    monkeypatch.setattr(autonomous_cycle, "detect_regime", lambda df: MarketRegime.TRENDING)
    monkeypatch.setattr(intraday_store, "save_scan", lambda *args, **kwargs: None)

    class _StubLockMgr:
        def __init__(self, **kwargs):
            pass

        def acquire(self, *args, **kwargs):
            return True

        def heartbeat(self, *args, **kwargs):
            return True

        def release(self, *args, **kwargs):
            return True

    class _StubDaemon:
        enabled = False
        max_positions = 8

        def manage_open_trades(self, *args, **kwargs):
            return []

        def record_decision(self, *args, **kwargs):
            return {}

        def check_daily_eod_review(self):
            return None

        def _get_regime_thresholds(self, regime):
            return 50.0, 40.0

    class _StubEngine:
        capital = 100_000.0
        open_trades = []

    monkeypatch.setattr(autonomous_cycle, "DistributedLockManager", _StubLockMgr)
    monkeypatch.setattr(autonomous_cycle, "get_autonomous_daemon", lambda: _StubDaemon())
    monkeypatch.setattr(autonomous_cycle, "PaperTradingEngine", lambda: _StubEngine())

    ts = pd.date_range("2026-12-02 09:15:00", periods=40, freq="5min")
    base = np.linspace(415.0, 422.0, 40)
    sample_5m = pd.DataFrame({
        "timestamp": ts,
        "open": base - 0.5,
        "high": base + 0.5,
        "low": base - 1.0,
        "close": base,
        "volume": np.full(40, 20_000.0),
    })

    def _fake_fetch_ohlcv(sym, period="5d", interval="5m"):
        events_order.append(f"fetch_ohlcv:{sym}:{interval}")
        return sample_5m.copy()

    monkeypatch.setattr(autonomous_cycle, "fetch_ohlcv", _fake_fetch_ohlcv)

    # Track corporate event lookups and ensure TATAMOTORS.NS is NEVER queried
    monkeypatch.setattr(corporate_events, "_event_days_cache", {})
    event_queries: list[str] = []

    def _fake_days(sym: str) -> int:
        event_queries.append(sym)
        if sym == "TMCV.NS":
            corporate_events._event_days_cache["TMCV"] = {"days": 14, "ts": 9e12, "ttl": 86400}
            return 14
        raise AssertionError(f"Unexpected unmapped event lookup for {sym}")

    monkeypatch.setattr(corporate_events, "get_symbol_days_to_next_event", _fake_days)

    def _fake_gen(df, symbol="", regime=None, **kwargs):
        ev = corporate_events.get_cached_days_to_next_event(symbol)
        out = df.copy()
        out["signal"] = "HOLD"
        out["days_to_next_event"] = ev if ev is not None else 99
        return out

    monkeypatch.setattr(autonomous_cycle, "generate_signals", _fake_gen)

    summary = asyncio.run(
        autonomous_cycle.run_single_autonomous_cycle(
            universe_arg="TATAMOTORS",
            force_scan=True,
            dry_run=True,
        )
    )

    assert summary["ok"] is True
    assert summary["symbols_scanned"] == 1
    assert events_order[0] == "ensure_ohlcv_cache_table"
    assert event_queries == ["TMCV.NS"]
    assert corporate_events.get_cached_days_to_next_event("TATAMOTORS") == 14


def test_autonomous_cycle_preserves_quality_score_and_logs_skip_reasons(monkeypatch, caplog):
    from scripts import autonomous_cycle
    from agents.feature_engine.regime_detector import MarketRegime
    import agents.execution.market_control as mc
    import agents.execution.session_guard as sg
    import agents.macro.risk_gauge as rg
    import api.service as api_svc
    import db.intraday_store as intraday_store

    monkeypatch.setattr(autonomous_cycle, "ensure_ohlcv_cache_table", lambda: None)
    monkeypatch.setattr(autonomous_cycle, "init_db", lambda: None)
    monkeypatch.setattr(autonomous_cycle, "is_nse_market_open", lambda dt=None: (True, "SESSION_ACTIVE"))
    monkeypatch.setattr(sg, "is_nse_market_open", lambda dt=None: (True, "SESSION_ACTIVE"))
    monkeypatch.setattr(mc, "is_crypto_forex_enabled", lambda: False)
    monkeypatch.setattr(autonomous_cycle, "evaluate_data_freshness", lambda df, sym: ("LIVE", 60.0))
    monkeypatch.setattr(autonomous_cycle, "is_signal_already_executed", lambda sig_id: False)
    monkeypatch.setattr(autonomous_cycle, "record_autonomous_decision_to_db", lambda **kwargs: {})
    monkeypatch.setattr(autonomous_cycle, "set_runtime_state", lambda k, v: None)
    monkeypatch.setattr(autonomous_cycle, "detect_regime", lambda df: MarketRegime.TRENDING)
    monkeypatch.setattr(intraday_store, "save_scan", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_svc, "_compute_overview_intelligence", lambda *args, **kwargs: {})
    monkeypatch.setattr(api_svc, "_get_news_spike_warning", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        rg,
        "RiskGauge",
        lambda: SimpleNamespace(
            fetch_risk_indicators=lambda: SimpleNamespace(posture="OPEN", vetoes=[])
        ),
    )

    class _StubLockMgr:
        def __init__(self, **kwargs):
            pass

        def acquire(self, *args, **kwargs):
            return True

        def heartbeat(self, *args, **kwargs):
            return True

        def release(self, *args, **kwargs):
            return True

    class _StubDaemon:
        enabled = True
        max_positions = 8

        def manage_open_trades(self, *args, **kwargs):
            return []

        def record_decision(self, *args, **kwargs):
            return {}

        def check_daily_eod_review(self):
            return None

        def _get_regime_thresholds(self, regime):
            return 52.0, 42.0

    executed_calls: list[dict] = []

    class _StubEngine:
        capital = 100_000.0
        open_trades = []
        last_rejection_reason = ""

        def get_slot_buckets_summary(self):
            return {
                "equity": {"remaining": 2, "max": 4},
                "global": {"remaining": 2, "max": 4},
                "forex": {"remaining": 1, "max": 2},
            }

        def execute(self, **kwargs):
            executed_calls.append(kwargs)
            return SimpleNamespace(id=101, quantity=5)

    monkeypatch.setattr(autonomous_cycle, "DistributedLockManager", _StubLockMgr)
    monkeypatch.setattr(autonomous_cycle, "get_autonomous_daemon", lambda: _StubDaemon())
    monkeypatch.setattr(autonomous_cycle, "PaperTradingEngine", lambda: _StubEngine())

    ts = pd.date_range("2026-12-02 09:15:00", periods=30, freq="5min")
    base = np.linspace(100.0, 110.0, 30)
    sample_df = pd.DataFrame({
        "timestamp": ts,
        "open": base - 0.3,
        "high": base + 0.5,
        "low": base - 0.5,
        "close": base,
        "volume": np.full(30, 50_000.0),
    })
    monkeypatch.setattr(autonomous_cycle, "fetch_ohlcv", lambda sym, period="5d", interval="5m": sample_df.copy())

    # RELIANCE: quality_score=76, confidence=48 (no quant_score col) -> MUST execute, not be misclassified BELOW_MIN_QS
    # TCS: quality_score=40, confidence=70 -> BELOW_MIN_QS
    # INFY: quality_score=75, confidence=35 -> BELOW_MIN_CONF
    # SBIN: quality_score=75, confidence=70, R:R=1.1 -> RR_1.10_BELOW_MIN_1.5
    # ITC: quality_score=75, confidence=70, invalid geometry (SL > Entry for LONG) -> INVALID_GEOMETRY
    def _fake_gen(df, symbol="", regime=None, **kwargs):
        out = df.copy()
        out["signal"] = "LONG"
        out["signal_type"] = "TEST_STRAT"
        out["days_to_next_event"] = 20
        if symbol == "RELIANCE":
            out["quality_score"] = 76.0
            out["confidence"] = 48.0
            out["stop_loss"] = 105.0
            out["target"] = 120.0
        elif symbol == "TCS":
            out["quality_score"] = 40.0
            out["confidence"] = 70.0
            out["stop_loss"] = 105.0
            out["target"] = 120.0
        elif symbol == "INFY":
            out["quality_score"] = 75.0
            out["confidence"] = 35.0
            out["stop_loss"] = 105.0
            out["target"] = 120.0
        elif symbol == "SBIN":
            out["quality_score"] = 75.0
            out["confidence"] = 70.0
            out["stop_loss"] = 100.0
            out["target"] = 121.0  # (121-110)/(110-100) = 1.1 < 1.5
        elif symbol == "ITC":
            out["quality_score"] = 75.0
            out["confidence"] = 70.0
            out["stop_loss"] = 115.0  # Invalid for LONG (SL > Entry)
            out["target"] = 130.0
        return out

    monkeypatch.setattr(autonomous_cycle, "generate_signals", _fake_gen)

    caplog.set_level(logging.INFO, logger="autonomous_cycle")
    summary = asyncio.run(
        autonomous_cycle.run_single_autonomous_cycle(
            universe_arg="RELIANCE,TCS,INFY,SBIN,ITC",
            force_scan=True,
            dry_run=False,
        )
    )

    assert summary["ok"] is True
    assert summary["signals_generated"] == 5
    assert summary["trades_executed"] == 1
    assert len(executed_calls) == 1
    assert executed_calls[0]["symbol"] == "RELIANCE"

    msgs = "\n".join(r.getMessage() for r in caplog.records if r.name == "autonomous_cycle")
    assert "SKIPPED LONG TCS: BELOW_MIN_QS" in msgs
    assert "SKIPPED LONG INFY: BELOW_MIN_CONF" in msgs
    assert "SKIPPED LONG SBIN: RR_1.10_BELOW_MIN_1.5" in msgs
    assert "SKIPPED LONG ITC: INVALID_GEOMETRY" in msgs


def test_extract_candle_dt_respects_asset_timezone():
    from scripts.autonomous_cycle import _extract_candle_dt

    df_nse = pd.DataFrame(
        {"close": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-02 10:15:00")]),
    )
    dt_nse = _extract_candle_dt(df_nse, is_crypto=False)
    assert dt_nse is not None
    assert dt_nse.utcoffset().total_seconds() == 5.5 * 3600

    df_crypto = pd.DataFrame({
        "timestamp": [pd.Timestamp("2026-12-02 10:15:00")],
        "close": [95000.0],
    })
    dt_crypto = _extract_candle_dt(df_crypto, is_crypto=True)
    assert dt_crypto is not None
    assert dt_crypto.tzinfo == timezone.utc
