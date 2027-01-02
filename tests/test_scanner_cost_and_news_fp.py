"""Regression tests for live scanner bugs:
1. crypto_mtf_scanner must size fees for risk-sized fractional qty, NOT 1 whole BTC.
2. Retrospective 'hack losses fall' summary must downgrade CRITICAL -> HIGH_IMPACT
   while keeping real hacks/exploits/outages CRITICAL.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agents.market_intelligence.news_sentiment import classify_news_item


def test_retrospective_hack_losses_summary_not_critical_blackout():
    r = classify_news_item("December crypto hack losses fall 25% to $206M, PeckShield says")
    assert r["impact"] == "HIGH_IMPACT"
    assert r["impact"] != "CRITICAL"

    # Real active hacks/exploits MUST remain CRITICAL
    for headline in (
        "Major DeFi protocol hacked for $50M in flash loan attack",
        "Bridge exploit drains $120M from cross-chain vault",
        "December crypto hack losses surge 80% to $400M",
        "SEC charges exchange with fraud and unregistered securities",
        "FOMC delivers surprise interest rate hike",
    ):
        real = classify_news_item(headline)
        assert real["impact"] == "CRITICAL", f"Expected CRITICAL for: {headline}, got {real['impact']}"


def test_crypto_mtf_scanner_uses_risk_sized_qty_not_one_whole_btc(monkeypatch):
    from agents.execution.currency import FXRateService
    from agents.market_intelligence import crypto_mtf_scanner as cms

    now_utc = datetime(2027, 1, 2, 9, 0, tzinfo=timezone.utc)
    start_ms = int((now_utc - timedelta(hours=80 * 4)).timestamp() * 1000)
    klines = []
    for i in range(80):
        t0 = start_ms + i * 4 * 3600 * 1000
        c = 49000.0 + i * 10.0
        klines.append([t0, c - 40.0, c + 120.0, c - 120.0, c, 1000.0, t0 + 4 * 3600 * 1000 - 1, 0, 0, 0, 0, 0])

    monkeypatch.setattr(
        cms,
        "analyze_orderblock_setup",
        lambda *a, **kw: {
            "active_setup": {
                "direction": "BEARISH",
                "z_level": 49515.6,
                "invalidation": 51131.2,
                "primary_target": 46284.3,
                "structure_event": "BOS",
            },
            "fvg_zones": [],
            "liquidity_levels": [],
            "last_structure_event": {"type": "BOS"},
            "market_structure": "BEARISH",
        },
    )
    monkeypatch.setattr(
        cms,
        "compute_htf_bias",
        lambda *a, **kw: {"htf_trend": "BEARISH", "d1": "BEARISH", "h4": "BEARISH"},
    )
    FXRateService.get_instance().set_test_rate("USD", "INR", "90.0")
    try:
        out = cms.evaluate_crypto_mtf_symbol(
            "BTCUSDT",
            mode="spot",
            exec_tf="4h",
            capital_inr=10000.0,
            spot_fetcher=lambda path, timeout: klines,
            deriv_fetcher=lambda sym: {"funding_rate": 0.0, "funding_signal": "NEUTRAL", "oi_mode": "UNKNOWN"},
            now_utc=now_utc,
        )
    finally:
        FXRateService.get_instance().clear_test_rates()

    rs = out["checklist"]["risk_summary"]
    step5 = next(s for s in out["checklist"]["steps"] if s["key"] == "risk_and_costs")
    # On ₹10,000 capital (1% default checklist risk = ₹100; ~0.000687 BTC),
    # round-trip fees MUST be ~₹6, NEVER ~₹8,622 for 1 whole BTC!
    assert rs["estimated_total_cost_inr"] > 0.0
    assert rs["estimated_total_cost_inr"] < 50.0, f"Whole-BTC fee bug: {rs['estimated_total_cost_inr']}"
    assert step5["status"] == "PASS", step5
    assert "net R:R" in step5["detail"]
    # Unit metadata stays preserved for 1 BTC
    assert rs["all_in_unit_cost_usd"] is not None
