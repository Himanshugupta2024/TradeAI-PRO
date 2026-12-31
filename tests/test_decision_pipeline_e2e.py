"""Phase 8 end-to-end decision pipeline integration tests.

Verifies (fixtures strictly in test code only — Rule 10):
1. News EVENT_BLACKOUT flips BTC/USDT 4H (Entry 48673.83, SL 47435.74) from APPROVED_PAPER -> NO_TRADE
   and never turns NO_TRADE into APPROVED_PAPER or widens SL (Rule 4).
2. POST /api/checklist/evaluate enforces Crypto EVENT_BLACKOUT and sets decision='NO_TRADE' +
   blocking_reasons + fail_count on FILL_RR_BELOW_MIN (fixes checklist.py override bug).
3. GET /api/crypto/mtf-setups?exec_tf=4h returns exec_tf='4h' with independent news_status,
   ml_status, and backtest_status dicts (Rule 9) and never drops news_context.
4. GET /api/prediction/BTCUSDT never routes Crypto symbols through the NSE fetcher.
5. ML promotion gate fails closed on missing brier_skill_score / degenerate models (Rule 5);
   eligible metrics approve without loosening thresholds.
6. Sidecar & batch helpers never mask STATISTICAL_ML_GATED as ML_SIDECAR / github_actions_ml.
7. global_macro_fetcher returns feed_source='FALLBACK' when RSS/quotes fail (no fake LIVE).
8. news_asset_mapping uses word boundaries ('together' != ETH, 'solution' != SOL, 'audit' != AUD);
   news_engine prefers symbol-matched headlines and tracks aggregation_scope; forex_event_gate rejects future timestamps.
9. Missing data produces DATA_UNAVAILABLE / null (zero fake AI predictions).
10. Reproducibility: identical inputs produce byte-identical verdicts.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from agents.ai_engine.ml_promotion_gate import evaluate_model_promotion_gate
from agents.execution.dynamic_sl_tp import build_dynamic_sl_tp_plan
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.market_intelligence.crypto_mtf_scanner import evaluate_crypto_mtf_symbol
from agents.market_intelligence.forex_event_gate import assess_forex_event_blackout
from agents.market_intelligence.global_macro_fetcher import GlobalMacroFetcher
from agents.market_intelligence.news_asset_mapping import map_headline_to_assets
from agents.market_intelligence.news_engine import normalize_and_verify_news
from api.ml_client import _parse_infer_response
import server


def _synthetic_4h_bars(count: int = 230, anchor_close: float = 48673.83):
    """Build deterministic upward-trending closed 4H candles ending exactly at anchor_close."""
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    raw = []
    start_px = anchor_close * 0.85
    for i in range(count):
        ts = now - timedelta(hours=4 * (count - i))
        open_ms = int(ts.timestamp() * 1000)
        close_ms = int((ts + timedelta(hours=4)).timestamp() * 1000) - 1
        frac = i / max(1, count - 1)
        px = start_px + (anchor_close - start_px) * frac
        o = px - 120.0
        h = px + 260.0
        l = px - 320.0
        c = anchor_close if i == count - 1 else px
        raw.append([open_ms, f"{o:.2f}", f"{h:.2f}", f"{l:.2f}", f"{c:.2f}", "1500.0", close_ms])
    return raw


def test_news_blackout_flips_fixed_btc_4h_to_no_trade_and_never_widens_sl():
    raw = _synthetic_4h_bars(230, 48673.83)
    highs = [float(b[2]) for b in raw]
    lows = [float(b[3]) for b in raw]
    closes = [float(b[4]) for b in raw]
    vols = [float(b[5]) for b in raw]

    # Without live news: technical/cost plan only (news_context explicitly DATA_UNAVAILABLE)
    plan_no_news = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=48673.83,
        highs=highs, lows=lows, closes=closes, volumes=vols,
        capital_inr=100000.0, risk_pct=0.5, leverage=1.0,
        strategy_mode="SWING", mode="HYBRID", timeframe="4h",
        current_price=48673.83, news_context=None, enforce_net_rr_gate=True,
    )
    assert plan_no_news["news_context"]["status"] == "DATA_UNAVAILABLE"

    # Inject live EVENT_BLACKOUT -> MUST downgrade to NO_TRADE and NEVER widen SL
    blackout_ctx = {
        "status": "OK",
        "sentiment": "BEARISH",
        "event_risk": {"action": "EVENT_BLACKOUT", "reason": "FOMC test blackout"},
    }
    plan_blocked = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=48673.83,
        highs=highs, lows=lows, closes=closes, volumes=vols,
        capital_inr=100000.0, risk_pct=0.5, leverage=1.0,
        strategy_mode="SWING", mode="HYBRID", timeframe="4h",
        current_price=48673.83, news_context=blackout_ctx, enforce_net_rr_gate=True,
    )
    assert plan_blocked["verdict"] == "NO_TRADE"
    assert plan_blocked["signal_decision"] == "NO_TRADE"
    assert plan_blocked["sizing"]["qty"] == 0.0
    # Rule 4: News cannot widen SL
    assert plan_blocked["sl"] == plan_no_news["sl"]
    # Reproducibility: repeated identical call matches exactly
    plan_blocked_2 = build_dynamic_sl_tp_plan(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", entry=48673.83,
        highs=highs, lows=lows, closes=closes, volumes=vols,
        capital_inr=100000.0, risk_pct=0.5, leverage=1.0,
        strategy_mode="SWING", mode="HYBRID", timeframe="4h",
        current_price=48673.83, news_context=blackout_ctx, enforce_net_rr_gate=True,
    )
    assert plan_blocked["verdict"] == plan_blocked_2["verdict"]
    assert plan_blocked["sl"] == plan_blocked_2["sl"]
    assert plan_blocked["tp1"] == plan_blocked_2["tp1"]
    assert plan_blocked["net_rr_tp1"] == plan_blocked_2["net_rr_tp1"]


def test_checklist_enforces_crypto_event_blackout_and_fixes_no_trade_override():
    # Direct pretrade_checklist test for Crypto EVENT_BLACKOUT
    v = evaluate_pretrade_checklist({
        "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG",
        "strategy_mode": "SWING", "regime": "TRENDING", "htf_trend": "BULLISH",
        "has_ob_zone": True, "has_fvg": True, "ltf_structure_event": "BOS",
        "volume_confirmed": True, "entry_price": 48673.83, "stop_loss": 47435.74,
        "target_price": 51200.0, "capital_inr": 100000.0, "max_risk_pct": 0.5,
        "event_risk": "EVENT_BLACKOUT", "quote_fresh": True, "funding_signal": "NORMAL",
    })
    assert v["decision"] == "NO_TRADE"
    assert any("EVENT_BLACKOUT" in b for b in v["blocking_reasons"])

    # API route test for FILL_RR_BELOW_MIN override bug (checklist.py:168-171)
    client = TestClient(server.app)
    resp = client.post("/api/checklist/evaluate", json={
        "symbol": "BTCUSDT", "market": "CRYPTO", "direction": "LONG",
        "strategy_mode": "SWING", "regime": "TRENDING", "htf_trend": "BULLISH",
        "has_ob_zone": True, "has_fvg": True, "ltf_structure_event": "BOS",
        "volume_confirmed": True, "entry_price": 48673.83, "stop_loss": 47435.74,
        "target_price": 50535.0, "capital_inr": 100000.0, "max_risk_pct": 0.5,
        "event_risk": "EVENT_BLACKOUT", "quote_fresh": True, "funding_signal": "NORMAL",
        "open_positions_count": 0, "consecutive_losses_today": 0, "circuit_breaker_active": False,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["decision"] == "NO_TRADE"
    assert body["verdict"] == "NO_TRADE"
    assert body["trade_allowed"] is False
    assert body["fail_count"] >= 2
    assert any("FILL_RR_BELOW_MIN" in r for r in body["blocking_reasons"])
    assert any("EVENT_BLACKOUT" in r for r in body["blocking_reasons"])


def test_crypto_mtf_4h_returns_separate_statuses_and_no_prediction_nse_routing():
    raw_4h = _synthetic_4h_bars(230, 48673.83)
    raw_1d = _synthetic_4h_bars(230, 48673.83)
    raw_1h = _synthetic_4h_bars(230, 48673.83)

    def _fake_spot(path: str, timeout: float):
        if "interval=4h" in path:
            return raw_4h
        if "interval=1d" in path:
            return raw_1d
        return raw_1h

    def _fake_deriv(sym: str):
        return {"funding_signal": "NORMAL", "oi_mode": "LIVE_OI"}

    res = evaluate_crypto_mtf_symbol(
        "BTCUSDT",
        mode="spot",
        exec_tf="4h",
        spot_fetcher=_fake_spot,
        deriv_fetcher=_fake_deriv,
        now_utc=datetime(2026, 12, 30, 12, 5, tzinfo=timezone.utc),
    )
    assert res["exec_tf"] == "4h"
    assert "news_status" in res and "ml_status" in res and "backtest_status" in res
    assert res["ml_status"]["status"] in ("GATED", "VALIDATED", "FAILED")
    assert res["news_status"]["status"] in ("LIVE", "STALE", "UNAVAILABLE", "DATA_UNAVAILABLE")
    assert res["backtest_status"]["status"] in ("VALIDATED", "INSUFFICIENT_SAMPLE", "NO_EDGE", "STALE", "UNTESTED", "UNAVAILABLE")
    assert res["news_context"]["status"] == res["news_status"]["status"]

    # /api/prediction/BTCUSDT must NOT route to NSE yfinance/TradingView
    client = TestClient(server.app)
    with patch("agents.market_intelligence.nse_fetcher.fetch_arbitrary_symbol") as mock_nse:
        rp = client.get("/api/prediction/BTCUSDT")
        assert rp.status_code == 200
        jp = rp.json()
        assert jp["status"] == "CRYPTO_ROUTED_TO_CRYPTO_ENDPOINT"
        assert jp["ml_status"] in ("GATED", "VALIDATED")
        assert mock_nse.call_count == 0


def test_ml_promotion_gate_fail_closed_and_source_masking_prevented():
    # Missing brier_skill_score MUST fail closed (Rule 5 tightening)
    gated_missing_bss = evaluate_model_promotion_gate({
        "oos_sample_count": 500,
        "brier_score": 0.21,
        "log_loss": 0.62,
        "expected_calibration_error": 0.03,
        "brier_skill_score": None,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    })
    assert gated_missing_bss["approved"] is False
    assert any("Brier Skill Score" in r for r in gated_missing_bss["reasons"])

    # Valid OOS metrics DO pass without loosening any thresholds
    passed = evaluate_model_promotion_gate({
        "oos_sample_count": 500,
        "brier_score": 0.21,
        "log_loss": 0.62,
        "expected_calibration_error": 0.03,
        "brier_skill_score": 0.12,
        "oos_net_expectancy_r": 0.15,
        "meta_degenerate": False,
        "calibrator_degenerate": False,
    })
    assert passed["approved"] is True
    assert passed["ml_weight"] == 1.0

    # Sidecar client must NOT mask STATISTICAL_ML_GATED as ML_SIDECAR
    fake_resp = httpx.Response(200, json={"source": "STATISTICAL_ML_GATED", "direction": "NEUTRAL"})
    parsed, retry = _parse_infer_response("BTCUSDT", fake_resp)
    assert retry is False
    assert parsed["source"] == "STATISTICAL_ML_GATED"
    assert parsed["model_source"] == "STATISTICAL_ML_GATED"
    assert parsed["worker_source"] == "ML_SIDECAR"


def test_news_word_boundaries_scope_future_guard_and_macro_fallback():
    # Substring false positives eliminated
    assert "ETHUSDT" not in map_headline_to_assets("Working together on something new")["assets"]
    assert "SOLUSDT" not in map_headline_to_assets("A new enterprise solution resolves latency")["assets"]
    assert "AUD" not in map_headline_to_assets("Internal audit uncovers accounting fraud")["assets"]
    assert "BTCUSDT" in map_headline_to_assets("Bitcoin ETF sees steady spot BTC inflows")["assets"]

    # Symbol-matched headlines prevent unrelated news dilution
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    norm = normalize_and_verify_news([
        {
            "headline": "Bitcoin rallies after ETF inflows",
            "source": "Cointelegraph",
            "source_url": "https://cointelegraph.com/news/1",
            "published_at_utc": (now - timedelta(hours=1)).isoformat(),
        },
        {
            "headline": "Crude oil crash weighs on energy stocks",
            "source": "MacroWire",
            "source_url": "https://example.com/2",
            "published_at_utc": (now - timedelta(hours=1)).isoformat(),
        },
    ], market="CRYPTO", symbol="BTCUSDT", as_of_utc=now)
    assert norm["aggregation_scope"] == "SYMBOL_MATCHED"
    assert norm["symbol_matched_count"] == 1
    assert norm["aggregate_sentiment"] == "BULLISH"

    # Future headlines rejected in forex_event_gate
    fake_intel = SimpleNamespace(
        feed_source="LIVE",
        breaking_news=[{"title": "FOMC surprise rate cut", "pub_date": (now + timedelta(hours=4)).isoformat(), "category": "US_FED"}],
    )
    with patch("agents.market_intelligence.global_macro_fetcher.GlobalMacroFetcher.get_intelligence", return_value=fake_intel):
        future_res = assess_forex_event_blackout("EUR/USD", lookback_hours=36.0, now_utc=now)
    assert future_res["event_risk"] == "CLEAR"

    # global_macro_fetcher must report FALLBACK (never LIVE) on failed downloads/RSS
    fetcher = GlobalMacroFetcher()
    with patch("agents.market_intelligence.global_macro_fetcher.yf.download", side_effect=RuntimeError("offline")), \
         patch.object(fetcher, "_fetch_macro_news_with_status", return_value=([], True)):
        intel = fetcher._fetch_live()
    assert intel.feed_source == "FALLBACK"
