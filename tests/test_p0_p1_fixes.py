"""Regression tests for P0/P1 live-audit fixes (FX rates coalescing, holiday sessions, signals TTL cache, UI fixes)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agents.data_ingestion import forex_fetcher as ff


def test_forex_session_intelligence_marks_new_years_day_closed(monkeypatch):
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2027, 1, 1, 14, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(ff, "datetime", _FixedDatetime)
    res = ff.compute_session_intelligence()
    assert res["holiday"] == "New Year's Day"
    assert res["active_sessions"] == []
    for name in ("ASIAN", "LONDON", "NEWYORK", "NSE_INR"):
        assert res["sessions"][name]["open"] is False
        assert res["sessions"][name]["holiday"] == "New Year's Day"
    assert "New Year's Day" in res["overlap"]


def test_get_all_forex_rates_cooldown_avoids_upstream_stampede(monkeypatch):
    calls: list[list[str]] = []

    def _fake_batch(syms: list[str]) -> dict[str, float]:
        calls.append(list(syms))
        return {}

    monkeypatch.setattr(ff, "_fetch_rates_yfinance_batch", _fake_batch)
    monkeypatch.setattr(ff, "is_twelve_data_backed_off", lambda: True)
    monkeypatch.setattr(ff, "_rate_cache", {"EUR/USD": {"rate": 1.055, "fetched_at": 0.0}})
    monkeypatch.setattr(ff, "_last_rates_attempt_ts", 0.0)

    r1 = ff.get_all_forex_rates()
    r2 = ff.get_all_forex_rates()
    assert r1["EUR/USD"] == pytest.approx(1.055)
    assert r2["EUR/USD"] == pytest.approx(1.055)
    assert len(calls) == 1  # 2nd call hit cooldown instead of re-hammering Yahoo


def test_journal_currency_prefix_uses_dollar_for_usd_pairs():
    src = Path("dashboard/orderblock.js").read_text(encoding="utf-8")
    assert "isUsdQuote" in src
    assert "${pxSym}${fmtNum(e.entry_price, pxDec)} → ${pxSym}${fmtNum(e.exit_price, pxDec)}" in src
    assert "₹${fmtNum(e.entry_price)} → ₹${fmtNum(e.exit_price)}" not in src


def test_commodity_terminal_decouples_overview_from_mtf_with_timeout():
    src = Path("dashboard/terminals.js").read_text(encoding="utf-8")
    assert "_fetchWithTimeout" in src
    assert "renderOverview(res)" in src
    assert "renderMtf(res)" in src
    assert "Promise.allSettled([ovReq, mtfReq])" in src


def test_signals_all_persisted_db_cache_reduces_repeat_db_hits():
    src = Path("api/routers/market.py").read_text(encoding="utf-8")
    assert "_PERSISTED_SIGNALS_DB_CACHE" in src
    assert "_PERSISTED_SIGNALS_DB_TTL_SEC = 30.0" in src
    assert "_PERSISTED_SIGNALS_DB_LOCK" in src
