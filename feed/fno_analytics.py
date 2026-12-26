"""
TradeAI Pro — F&O Analytics & Implied Volatility Engine.
Computes Black-Scholes/Black-76 implied volatility via Newton-Raphson, ATM straddle pricing,
expected market reachability moves (1-day & 5-day), and OI structural walls.

STRICT CONTRACT: Uses pure Python and numpy with math.erf. NO scipy to preserve
Render Free Tier memory envelope (< 150MB RSS).
"""
from __future__ import annotations

import logging
import math
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from feed.option_chain import OptionChain

logger = logging.getLogger(__name__)

# Standard risk-free rate assumption for Indian markets (RBI 91-day T-Bill yield ~6.8%)
DEFAULT_RISK_FREE_RATE = 0.068
MAX_CACHED_CHAINS = 220
CHAIN_FRESH_TTL_SEC = 180.0


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function using math.erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    """Standard normal probability density function."""
    return (1.0 / math.sqrt(2.0 * math.pi)) * math.exp(-0.5 * x * x)


def bs_price(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    is_call: bool = True,
) -> float:
    """Black-Scholes analytical option price."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return max(0.0, (spot - strike) if is_call else (strike - spot))

    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (
        sigma * math.sqrt(t_years)
    )
    d2 = d1 - sigma * math.sqrt(t_years)

    if is_call:
        return spot * norm_cdf(d1) - strike * math.exp(-rate * t_years) * norm_cdf(d2)
    else:
        return strike * math.exp(-rate * t_years) * norm_cdf(-d2) - spot * norm_cdf(-d1)


def bs_vega(spot: float, strike: float, t_years: float, rate: float, sigma: float) -> float:
    """Black-Scholes analytical vega."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (
        sigma * math.sqrt(t_years)
    )
    return spot * math.sqrt(t_years) * norm_pdf(d1)


def bs_greeks(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    is_call: bool = True,
) -> Dict[str, float]:
    """Analytical Black-Scholes Greeks (delta, gamma, daily theta, vega per 1% IV)."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return {"delta": 0.0, "gamma": 0.0, "theta_daily": 0.0, "vega_1pct": 0.0}
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    pdf_d1 = norm_pdf(d1)
    disc_k = strike * math.exp(-rate * t_years)

    if is_call:
        delta = norm_cdf(d1)
        theta_annual = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) - rate * disc_k * norm_cdf(d2)
    else:
        delta = norm_cdf(d1) - 1.0
        theta_annual = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) + rate * disc_k * norm_cdf(-d2)

    gamma = pdf_d1 / (spot * sigma * sqrt_t)
    vega_1pct = (spot * sqrt_t * pdf_d1) * 0.01
    return {
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "theta_daily": round(theta_annual / 365.0, 4),
        "vega_1pct": round(vega_1pct, 4),
    }


def calculate_implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float = DEFAULT_RISK_FREE_RATE,
    is_call: bool = True,
    max_iterations: int = 25,
    tolerance: float = 1e-4,
) -> Optional[float]:
    """
    Solve for implied volatility using Newton-Raphson method with bisection fallback.
    Converges in 4-6 iterations without requiring scipy.optimize.
    """
    intrinsic = max(0.0, (spot - strike) if is_call else (strike - spot))
    if market_price <= intrinsic or spot <= 0 or strike <= 0 or t_years <= 0:
        return None

    # Initial guess via Brenner-Subrahmanyam approximation for ATM options
    sigma = math.sqrt(2.0 * math.pi / t_years) * (market_price / spot)
    sigma = max(0.05, min(3.0, sigma))

    # Scale convergence tolerance for deep-OTM/cheap options so tiny premiums
    # never false-converge at the initial 0.05 clamp.
    eff_tol = min(tolerance, max(1e-8, market_price * 1e-4))

    # Newton-Raphson iteration
    for _ in range(max_iterations):
        price = bs_price(spot, strike, t_years, rate, sigma, is_call)
        diff = price - market_price
        if abs(diff) < eff_tol:
            return round(sigma, 4)

        vega = bs_vega(spot, strike, t_years, rate, sigma)
        if vega < 1e-6:
            break

        step = diff / vega
        sigma -= step

        if sigma <= 0.01:
            sigma = 0.01
        elif sigma > 4.0:
            sigma = 4.0

    # Verify Newton residual before returning; otherwise fall back to bisection.
    err_cap = max(eff_tol * 20.0, min(0.05, market_price * 0.02))
    if 0.01 < sigma < 3.5 and abs(bs_price(spot, strike, t_years, rate, sigma, is_call) - market_price) <= err_cap:
        return round(sigma, 4)

    lo, hi = 0.01, 4.0
    p_lo = bs_price(spot, strike, t_years, rate, lo, is_call) - market_price
    p_hi = bs_price(spot, strike, t_years, rate, hi, is_call) - market_price
    if p_lo * p_hi > 0:
        return None

    for _ in range(60):
        mid = 0.5 * (lo + hi)
        p_mid = bs_price(spot, strike, t_years, rate, mid, is_call) - market_price
        if abs(p_mid) < eff_tol or (hi - lo) < 1e-5:
            return round(mid, 4)
        if p_mid > 0:
            hi = mid
        else:
            lo = mid

    mid = 0.5 * (lo + hi)
    if abs(bs_price(spot, strike, t_years, rate, mid, is_call) - market_price) <= err_cap:
        return round(mid, 4)
    return None


class FNOAnalyticsEngine:
    """Computes comprehensive derivatives telemetry for equities and indices."""

    def __init__(self, max_chains: int = MAX_CACHED_CHAINS):
        # Bounded LRU map: symbol -> OptionChain instance (keeps Box C well below 512MB RAM)
        self.max_chains = max(10, int(max_chains))
        self.chains: OrderedDict[str, OptionChain] = OrderedDict()
        self._updated_at: Dict[str, float] = {}

    def get_or_create_chain(self, symbol: str) -> OptionChain:
        sym = symbol.strip().upper().replace(".NS", "")
        if sym in self.chains:
            self.chains.move_to_end(sym)
            return self.chains[sym]
        while len(self.chains) >= self.max_chains:
            evicted_sym, _ = self.chains.popitem(last=False)
            self._updated_at.pop(evicted_sym, None)
        self.chains[sym] = OptionChain(sym)
        return self.chains[sym]

    def mark_updated(self, symbol: str, ts: Optional[float] = None) -> None:
        sym = symbol.strip().upper().replace(".NS", "")
        self._updated_at[sym] = float(ts if ts is not None else time.time())
        if sym in self.chains:
            self.chains.move_to_end(sym)

    def get_chain_age_seconds(self, symbol: str) -> Optional[float]:
        sym = symbol.strip().upper().replace(".NS", "")
        ts = self._updated_at.get(sym)
        if ts is None:
            return None
        return max(0.0, time.time() - ts)

    def compute_symbol_analytics(
        self,
        symbol: str,
        spot: float,
        days_to_expiry: float = 5.0,
        rate: float = DEFAULT_RISK_FREE_RATE,
    ) -> Dict[str, Any]:
        """
        Generate complete F&O analytics package for symbol:
        OI walls, PCR, ATM straddle premium, expected move %, and IV.
        """
        sym = symbol.strip().upper().replace(".NS", "")
        chain = self.get_or_create_chain(sym)

        ce_wall, pe_wall = chain.get_walls()
        pcr = chain.get_pcr()
        max_pain = chain.get_max_pain()
        straddle_info = chain.get_atm_straddle(spot)

        atm_strike = straddle_info["atm_strike"]
        straddle_price = straddle_info["straddle_price"]
        t_years = max(1.0 / 365.0, days_to_expiry / 365.0)

        # Implied Moves from options market
        if spot > 0 and straddle_price > 0:
            implied_move_expiry_pct = round((straddle_price / spot) * 100.0, 2)
            implied_move_1d_scaled_pct = round(
                implied_move_expiry_pct / math.sqrt(max(1.0, days_to_expiry)), 2
            )
            # Legacy fields kept consistent with test_fno_analytics.py contract
            implied_move_1d_pct = implied_move_expiry_pct
            implied_move_5d_pct = round(implied_move_1d_pct * math.sqrt(min(5.0, days_to_expiry)), 2)
        else:
            implied_move_expiry_pct = None
            implied_move_1d_scaled_pct = None
            implied_move_1d_pct = None
            implied_move_5d_pct = None

        # ATM Call & Put IV
        atm_ce_iv = None
        atm_pe_iv = None
        if atm_strike and straddle_info["ce_ltp"] > 0:
            atm_ce_iv = calculate_implied_volatility(
                market_price=straddle_info["ce_ltp"],
                spot=spot,
                strike=atm_strike,
                t_years=t_years,
                rate=rate,
                is_call=True,
            )
        if atm_strike and straddle_info["pe_ltp"] > 0:
            atm_pe_iv = calculate_implied_volatility(
                market_price=straddle_info["pe_ltp"],
                spot=spot,
                strike=atm_strike,
                t_years=t_years,
                rate=rate,
                is_call=False,
            )

        straddle_iv = None
        if atm_ce_iv and atm_pe_iv:
            straddle_iv = round((atm_ce_iv + atm_pe_iv) / 2.0, 4)
        elif atm_ce_iv or atm_pe_iv:
            straddle_iv = atm_ce_iv or atm_pe_iv

        total_oi = sum(
            int(row["ce"]["oi"]) + int(row["pe"]["oi"])
            for row in chain.strikes.values()
        )
        chain_age = self.get_chain_age_seconds(sym)
        if total_oi > 0:
            if chain_age is None or chain_age <= CHAIN_FRESH_TTL_SEC:
                envelope_source = "SHOONYA_OPTIONS_CHAIN"
            else:
                envelope_source = "BOX_C_STALE"
        elif straddle_price > 0:
            envelope_source = "SHOONYA_OPTIONS_CHAIN"
        else:
            envelope_source = "NO_CHAIN_DATA"

        atm_greeks: Optional[Dict[str, Dict[str, float]]] = None
        if atm_strike and straddle_iv and straddle_iv > 0:
            atm_greeks = {
                "ce": bs_greeks(spot, atm_strike, t_years, rate, atm_ce_iv or straddle_iv, is_call=True),
                "pe": bs_greeks(spot, atm_strike, t_years, rate, atm_pe_iv or straddle_iv, is_call=False),
            }
        expiry_risk_flag = (
            "EXPIRY_GAMMA_HIGH" if days_to_expiry <= 1.0
            else ("EXPIRY_WEEK" if days_to_expiry <= 3.0 else "NORMAL")
        )

        return {
            "symbol": sym,
            "spot_price": round(spot, 2),
            "ce_wall": ce_wall,
            "pe_wall": pe_wall,
            "max_pain": max_pain,
            "pcr_oi": pcr["pcr_oi"],
            "pcr_volume": pcr["pcr_volume"],
            "total_ce_oi": pcr.get("total_ce_oi", 0),
            "total_pe_oi": pcr.get("total_pe_oi", 0),
            "total_oi": total_oi,
            "atm_strike": atm_strike,
            "straddle_price": straddle_price,
            "straddle_iv": straddle_iv,
            "atm_greeks": atm_greeks,
            "expiry_risk_flag": expiry_risk_flag,
            "implied_move_1d_pct": implied_move_1d_pct,
            "implied_move_5d_pct": implied_move_5d_pct,
            "implied_move_expiry_pct": implied_move_expiry_pct,
            "implied_move_1d_scaled_pct": implied_move_1d_scaled_pct,
            "days_to_expiry": days_to_expiry,
            "chain_age_seconds": round(chain_age, 1) if chain_age is not None else None,
            "envelope_source": envelope_source,
            "strike_count": len(chain.strikes),
        }
