"""Smoke & link-integrity tests for the TradeAI PRO Knowledge Center."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient

from api.app import create_app

_REPO = Path(__file__).resolve().parent.parent


def test_knowledge_center_routes_serve_html_no_store():
    app = create_app()
    client = TestClient(app)
    for path in ("/knowledge-center", "/knowledge-center/", "/knowledge-center.html", "/learn", "/learn/"):
        res = client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}"
        assert "Master TradeAI PRO" in res.text
        assert "no-store" in res.headers.get("cache-control", "").lower()
        assert 'href="#"' not in res.text

    for path in ("/track-record", "/track-record/", "/track-record.html"):
        res = client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}"
        assert "Public Track Record" in res.text


def test_knowledge_center_assets_screenshots_and_links():
    html = (_REPO / "dashboard" / "knowledge-center.html").read_text(encoding="utf-8")
    data_js = (_REPO / "dashboard" / "knowledge-data.js").read_text(encoding="utf-8")
    index_html = (_REPO / "dashboard" / "index.html").read_text(encoding="utf-8")

    # Every staged screenshot exists and is non-empty
    shots = re.findall(r"/static/assets/kc/([a-z0-9\-]+\.png)", data_js)
    assert len(shots) >= 6
    for fname in shots:
        p = _REPO / "dashboard" / "assets" / "kc" / fname
        assert p.is_file() and p.stat().st_size > 10_000, f"Missing/empty screenshot {p}"

    # Every /#tab deep-link maps to a real <section id="...Tab"> or data-tab="..." inside index.html
    tabs = set(re.findall(r"/#([a-z0-9\-]+)", data_js + html))
    for tab in sorted(tabs):
        assert (f'data-tab="{tab}"' in index_html or f'id="{tab}Tab"' in index_html), f"Broken tab link /#{tab}"

    # Required 28 glossary terms present
    terms = set(re.findall(r"term:\s*'([^']+)'", data_js))
    required = {
        "ATR", "RSI", "MACD", "EMA", "VWAP", "OHLCV", "Order Block", "Market Structure",
        "Liquidity", "Funding Rate", "Open Interest", "MAE", "MFE", "Sharpe Ratio",
        "Sortino Ratio", "Profit Factor", "Expectancy", "Maximum Drawdown", "Brier Score",
        "Log Loss", "Calibration", "Walk-forward Testing", "Out-of-sample Testing",
        "Monte Carlo", "Paper Trading", "Slippage", "Leverage", "Liquidation",
    }
    assert required.issubset(terms), f"Missing glossary terms: {required - terms}"

    # All 6 Performance Lab modules documented honestly
    for label in ("Performance", "Scorecard", "AI Learning", "Journal", "Backtest Lab", "Track Record"):
        assert label in data_js

    # All 6 status categories represented
    for st in ("AVAILABLE", "PARTIALLY AVAILABLE", "BETA", "EXPERIMENTAL", "DISABLED", "PLANNED"):
        assert f"status: '{st}'" in data_js

    # Verify bar & chart pattern coverage matches chart_patterns.py identifiers (11 candle + 18 chart = 29)
    cp_src = (_REPO / "agents" / "market_intelligence" / "chart_patterns.py").read_text(encoding="utf-8")
    candle_ids = {
        "HAMMER_BULL_REJECTION", "HANGING_MAN", "SHOOTING_STAR_BEAR_REJECTION",
        "DOJI_INDECISION", "SPINNING_TOP", "BULLISH_ENGULFING", "BEARISH_ENGULFING",
        "MORNING_STAR", "EVENING_STAR", "THREE_WHITE_SOLDIERS", "THREE_BLACK_CROWS",
    }
    chart_ids = {
        "DOUBLE_BOTTOM", "DOUBLE_TOP", "HEAD_AND_SHOULDERS", "INVERSE_HEAD_AND_SHOULDERS",
        "TRIPLE_TOP", "TRIPLE_BOTTOM", "RISING_WEDGE", "FALLING_WEDGE",
        "ASCENDING_TRIANGLE", "DESCENDING_TRIANGLE", "SYMMETRICAL_TRIANGLE",
        "BULL_FLAG", "BEAR_FLAG", "BULL_PENNANT", "BEAR_PENNANT",
        "BULLISH_RECTANGLE", "BEARISH_RECTANGLE", "CONSOLIDATION_RANGE",
    }
    for pid in candle_ids | chart_ids:
        assert f'"{pid}"' in cp_src, f"Pattern {pid} missing from chart_patterns.py"
        assert f"id: '{pid}'" in data_js, f"Pattern {pid} missing from knowledge-data.js"
