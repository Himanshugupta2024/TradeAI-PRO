"""Regression tests for low-price crypto tick rounding (DOGE -0.16x bug),
STALE_PRICE guard, combined rejection reasons (incl. 4h veto), and Fix TP1 rules.
"""
from __future__ import annotations

from decimal import Decimal
import pytest

from agents.execution.contract_specs import (
    _CRYPTO_SPOT_SPEC,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.execution import signal_lifecycle as slc
from agents.backtester.execution_simulator import simulate_order_fill


def test_doge_and_pepe_tick_precision_not_corrupted():
    spec = resolve_contract_spec("DOGEUSDT", market_hint="CRYPTO")
    assert spec.tick_size == Decimal("0.00001")

    fill = simulate_realistic_fill("LONG", 0.04645, spec=spec, is_entry=True, symbol="DOGEUSDT")
    assert fill["fill_price"] == pytest.approx(0.04648, abs=1e-6)
    assert fill["fill_price"] != 0.05
    assert fill["tick_size_used"] == "0.00001"
    assert fill["quote_mode"] == "ESTIMATED_SPREAD"
    assert fill["timestamp_utc"]

    # Backtester path with bare _CRYPTO_SPOT_SPEC must also guard low-price crypto
    bt_fill = simulate_order_fill(
        direction="LONG",
        reference_price=0.04645,
        symbol="DOGEUSDT",
        market="CRYPTO",
        quantity=100.0,
        spec=_CRYPTO_SPOT_SPEC,
        is_entry=True,
    )
    assert bt_fill["fill_price"] < 0.047
    assert bt_fill["fill_price"] > 0.0464

    # Sub-cent meme coin must never collapse to 0.00
    pepe_fill = simulate_realistic_fill("LONG", 0.00001234, spec=_CRYPTO_SPOT_SPEC, is_entry=True, symbol="PEPEUSDT")
    assert pepe_fill["fill_price"] > 0.0000123
    assert pepe_fill["fill_price"] < 0.0000124


def test_doge_4h_combined_rejection_reasons_include_4h_veto(monkeypatch):
    slc.reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.entry_gate.read_live_combined_risk_state", lambda: {
        "open_positions_count": 0,
        "max_open_positions": 5,
        "consecutive_losses": 0,
        "max_consecutive_losses": 3,
        "daily_loss_pct": 0.0,
        "daily_loss_limit_pct": 3.0,
        "circuit_breaker_active": False,
        "circuit_breaker_reason": "",
    })

    with pytest.raises(ValueError) as exc_info:
        slc.track_paper_signal({
            "symbol": "DOGEUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "4h",
            "entry": 0.04645,
            "sl": 0.044768,
            "tp1": 0.049141,
            "tp2": 0.050654,
            "strategy_variant": "MANUAL",
        })
    msg = str(exc_info.value)
    assert "NET_RR_BELOW_MIN" in msg
    assert "NEGATIVE_BACKTEST_EDGE" in msg
    assert "FILL_RR_BELOW_MIN" not in msg  # real DOGE fill R:R is ~1.55x, NOT -0.16x


def test_stale_fill_deviation_reports_stale_price_not_negative_fill_rr(monkeypatch):
    slc.reset_lifecycle_memory()
    monkeypatch.setattr("agents.execution.entry_gate.read_live_combined_risk_state", lambda: {
        "open_positions_count": 5,
        "max_open_positions": 5,
        "consecutive_losses": 0,
        "max_consecutive_losses": 3,
        "daily_loss_pct": 0.0,
        "daily_loss_limit_pct": 3.0,
        "circuit_breaker_active": False,
        "circuit_breaker_reason": "",
    })
    monkeypatch.setattr(slc, "simulate_realistic_fill", lambda *a, **kw: {
        "fill_price": 0.05,
        "quote_mode": "ESTIMATED_SPREAD",
        "tick_size_used": "0.01",
        "timestamp_utc": "2027-01-01T07:00:00+00:00",
    })

    with pytest.raises(ValueError) as exc_info:
        slc.track_paper_signal({
            "symbol": "DOGEUSDT",
            "market": "CRYPTO",
            "direction": "LONG",
            "timeframe": "4h",
            "entry": 0.04645,
            "sl": 0.044768,
            "tp1": 0.049141,
            "tp2": 0.050654,
            "strategy_variant": "MANUAL",
        })
    msg = str(exc_info.value)
    assert "STALE_PRICE" in msg
    assert "FILL_RR_BELOW_MIN" not in msg
    assert "NET_RR_BELOW_MIN" in msg
    assert "MAX_OPEN_POSITIONS" in msg
    assert "NEGATIVE_BACKTEST_EDGE" in msg
