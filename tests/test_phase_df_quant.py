"""Unit tests for Phase D contract specs/costs and Phase F quant validation."""
from __future__ import annotations

from decimal import Decimal

from agents.backtester.validation_stats import analyze_false_positives, compute_deflated_sharpe
from agents.execution.contract_specs import (
    estimate_market_all_in_costs,
    quantize_price_to_tick,
    quantize_qty_to_step,
    resolve_contract_spec,
    simulate_realistic_fill,
)


def test_contract_specs_quantization_and_realistic_fills():
    nifty = resolve_contract_spec("NIFTY", market_hint="FUTURES")
    assert nifty.lot_size == Decimal("75")
    assert quantize_qty_to_step(160, nifty.lot_size) == Decimal("150")
    assert quantize_price_to_tick(24001.13, nifty.tick_size) == Decimal("24001.15")

    buy_fill = simulate_realistic_fill("LONG", 1000.0, spec=nifty, is_entry=True)
    sell_fill = simulate_realistic_fill("LONG", 1000.0, spec=nifty, is_entry=False)
    assert buy_fill["fill_price"] > 1000.0
    assert sell_fill["fill_price"] < 1000.0
    assert buy_fill["paper_only"] is True

    # Explicit bid/ask quote wins over estimated spread
    ba = simulate_realistic_fill("LONG", 100.0, spec=resolve_contract_spec("BTCUSDT"), is_entry=True, bid=99.9, ask=100.1, slippage_bps=0.0)
    assert ba["quote_mode"] == "BID_ASK_LIVE"
    assert ba["fill_price"] == 100.1


def test_all_in_market_costs_include_funding_and_rollover():
    perp = estimate_market_all_in_costs(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=95000.0,
        exit_price=95000.0,
        quantity=0.1,
        market_hint="CRYPTO_PERP",
        holding_hours=24.0,
        funding_rate_8h=0.0005,
    )
    assert perp["cost_basis"] == "ESTIMATED_FEE_PROFILE:CRYPTO_PERP"
    assert perp["trading_fee"] > 0
    assert perp["funding_cost"] > 0  # 3 funding windows paid by LONG

    nse = estimate_market_all_in_costs(
        symbol="TCS",
        direction="LONG",
        entry_price=4000.0,
        exit_price=4050.0,
        quantity=10,
        signal_type="SWING",
        rollover_bps=4.0,
    )
    assert nse["cost_basis"].startswith("NSE_STATUTORY:")
    assert nse["rollover_cost"] > 0


def test_deflated_sharpe_and_false_positive_attribution():
    low_n = compute_deflated_sharpe(2.0, n_obs=5, n_trials=10)
    assert low_n["status"] == "INSUFFICIENT_SAMPLE"
    assert low_n["dsr"] is None

    single = compute_deflated_sharpe(0.20, n_obs=100, n_trials=1)
    many = compute_deflated_sharpe(0.20, n_obs=100, n_trials=200)
    assert single["dsr"] > many["dsr"]
    assert single["psr"] > 0.95
    assert many["overfit_risk"] in ("MODERATE", "HIGH")

    fp = analyze_false_positives([
        {"signal_type": "ORB", "regime": "TREND", "confidence": 75, "net_pnl": 500},
        {"signal_type": "ORB", "regime": "SIDEWAYS", "confidence": 80, "net_pnl": -300},
        {"signal_type": "ORB", "regime": "SIDEWAYS", "confidence": 72, "net_pnl": -200},
        {"signal_type": "SWING", "regime": "TREND", "confidence": 50, "net_pnl": -100},  # below threshold
    ], confidence_threshold=65.0)
    assert fp["high_conf_signals"] == 3
    assert fp["false_positives"] == 2
    assert fp["breakdown"][0]["setup"] == "ORB" and fp["breakdown"][0]["regime"] == "SIDEWAYS"
    assert fp["breakdown"][0]["false_positive_rate_pct"] == 100.0
