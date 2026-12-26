"""Unit tests for Phase C market-specific intelligence upgrades."""
from __future__ import annotations

import pandas as pd
import pytest

from agents.data_ingestion.crypto_derivatives import (
    classify_basis_divergence,
    fetch_crypto_derivatives_snapshot,
    reset_crypto_derivatives_cache,
)
from agents.market_intelligence.forex_correlation import (
    compute_dxy_beta,
    compute_pair_correlation_matrix,
)
from feed.fno_analytics import bs_greeks


def test_bs_greeks_put_call_parity_and_bounds():
    call_g = bs_greeks(spot=24000.0, strike=24000.0, t_years=5 / 365.0, rate=0.068, sigma=0.14, is_call=True)
    put_g = bs_greeks(spot=24000.0, strike=24000.0, t_years=5 / 365.0, rate=0.068, sigma=0.14, is_call=False)
    assert 0.45 < call_g["delta"] < 0.60
    assert -0.55 < put_g["delta"] < -0.40
    assert (call_g["delta"] - put_g["delta"]) == pytest.approx(1.0, abs=0.002)
    assert call_g["gamma"] > 0 and call_g["gamma"] == put_g["gamma"]
    assert call_g["theta_daily"] < 0
    assert call_g["vega_1pct"] > 0


def test_crypto_basis_divergence_classification():
    assert classify_basis_divergence(0.35) == "PERP_PREMIUM_EXTREME"
    assert classify_basis_divergence(-0.30) == "PERP_DISCOUNT_EXTREME"
    assert classify_basis_divergence(0.05) == "ALIGNED"
    assert classify_basis_divergence(None) == "UNAVAILABLE"

    reset_crypto_derivatives_cache()
    snap = fetch_crypto_derivatives_snapshot(
        "BTCUSDT",
        force_refresh=True,
        fetcher=lambda u, t: (
            {"lastFundingRate": "0.0001", "markPrice": "95300", "indexPrice": "95000"}
            if "premiumIndex" in u
            else {"openInterest": "10000"}
        ),
    )
    assert snap["basis_divergence"] == "PERP_PREMIUM_EXTREME"
    assert snap["oi_trend"] == "UNAVAILABLE"


def test_forex_correlation_and_dxy_beta_honesty():
    idx = pd.date_range("2026-11-01", periods=30, freq="D")
    base = pd.Series([100.0 + i * 0.5 + (i % 3) * 0.2 for i in range(30)], index=idx)
    inv = pd.Series([100.0 - i * 0.5 - (i % 3) * 0.2 for i in range(30)], index=idx)
    mat = compute_pair_correlation_matrix({"EUR/USD": base, "USD/CHF": inv}, min_periods=15)
    assert mat["EUR/USD"]["USD/CHF"] is not None
    assert mat["EUR/USD"]["USD/CHF"] < -0.9

    beta = compute_dxy_beta(inv, base, min_periods=15)
    assert beta is not None and beta["corr_to_dxy"] < -0.9

    short_mat = compute_pair_correlation_matrix({"EUR/USD": base.head(5), "USD/CHF": inv.head(5)}, min_periods=15)
    assert short_mat["EUR/USD"]["USD/CHF"] is None
    assert compute_dxy_beta(inv.head(5), base.head(5), min_periods=15) is None
