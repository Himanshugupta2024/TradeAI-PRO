"""
TradeAI Pro — Option Chain & Open Interest Analytics.
Aggregates ticks into strike-indexed option chains, computes CE/PE OI resistance/support walls,
Put-Call Ratios (PCR), ATM straddles, and Max Pain.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class OptionChain:
    """Manages real-time strike-indexed option chain for a single underlying symbol."""

    def __init__(self, symbol: str):
        self.symbol = symbol.strip().upper().replace(".NS", "")
        # strike -> {"strike": float, "ce": dict, "pe": dict}
        self.strikes: Dict[float, Dict[str, Any]] = {}
        # token -> (strike, opt_type)
        self.token_map: Dict[str, Tuple[float, str]] = {}

    def register_strike(self, strike: float, opt_type: str, token: str) -> None:
        """Register strike slot and token mapping."""
        k = round(float(strike), 2)
        otype = opt_type.strip().lower()
        if k not in self.strikes:
            self.strikes[k] = {
                "strike": k,
                "ce": {"token": "", "ltp": 0.0, "oi": 0, "volume": 0, "prev_oi": 0},
                "pe": {"token": "", "ltp": 0.0, "oi": 0, "volume": 0, "prev_oi": 0},
            }
        if otype in ("ce", "pe"):
            self.strikes[k][otype]["token"] = str(token)
            self.token_map[str(token)] = (k, otype)

    def update_tick(
        self,
        token: str,
        ltp: Optional[float] = None,
        oi: Optional[int] = None,
        volume: Optional[int] = None,
    ) -> bool:
        """Update live quote data by token."""
        t = str(token)
        if t not in self.token_map:
            return False
        strike, otype = self.token_map[t]
        slot = self.strikes[strike][otype]
        if ltp is not None and ltp > 0:
            slot["ltp"] = round(float(ltp), 2)
        if oi is not None and oi >= 0:
            slot["prev_oi"] = slot["oi"]
            slot["oi"] = int(oi)
        if volume is not None and volume >= 0:
            slot["volume"] = int(volume)
        return True

    def update_by_strike(
        self,
        strike: float,
        opt_type: str,
        ltp: Optional[float] = None,
        oi: Optional[int] = None,
        volume: Optional[int] = None,
    ) -> None:
        """Direct update by strike and option type."""
        k = round(float(strike), 2)
        otype = opt_type.strip().lower()
        if k not in self.strikes:
            self.register_strike(k, otype, "")
        slot = self.strikes[k][otype]
        if ltp is not None and ltp > 0:
            slot["ltp"] = round(float(ltp), 2)
        if oi is not None and oi >= 0:
            slot["prev_oi"] = slot["oi"]
            slot["oi"] = int(oi)
        if volume is not None and volume >= 0:
            slot["volume"] = int(volume)

    def get_walls(self) -> Tuple[Optional[float], Optional[float]]:
        """
        Identify Call OI Wall (resistance) and Put OI Wall (support).
        Returns (ce_wall, pe_wall); ignores zero-OI placeholder strikes.
        """
        if not self.strikes:
            return None, None

        max_ce_oi = 0
        ce_wall = None
        max_pe_oi = 0
        pe_wall = None

        for k, data in self.strikes.items():
            ce_oi = data["ce"]["oi"]
            pe_oi = data["pe"]["oi"]
            if ce_oi > max_ce_oi:
                max_ce_oi = ce_oi
                ce_wall = k
            if pe_oi > max_pe_oi:
                max_pe_oi = pe_oi
                pe_wall = k

        return ce_wall, pe_wall

    def get_pcr(self) -> Dict[str, Optional[float] | int]:
        """Compute Put-Call Ratio for Open Interest and Volume (None when CE denominator is 0 and PE > 0)."""
        total_ce_oi = sum(s["ce"]["oi"] for s in self.strikes.values())
        total_pe_oi = sum(s["pe"]["oi"] for s in self.strikes.values())
        total_ce_vol = sum(s["ce"]["volume"] for s in self.strikes.values())
        total_pe_vol = sum(s["pe"]["volume"] for s in self.strikes.values())

        if total_ce_oi > 0:
            pcr_oi: Optional[float] = round(total_pe_oi / total_ce_oi, 2)
        elif total_pe_oi == 0:
            pcr_oi = 0.0
        else:
            pcr_oi = None

        if total_ce_vol > 0:
            pcr_vol: Optional[float] = round(total_pe_vol / total_ce_vol, 2)
        elif total_pe_vol == 0:
            pcr_vol = 0.0
        else:
            pcr_vol = None

        return {
            "pcr_oi": pcr_oi,
            "pcr_volume": pcr_vol,
            "total_ce_oi": total_ce_oi,
            "total_pe_oi": total_pe_oi,
        }

    def get_max_pain(self) -> Optional[float]:
        """
        Calculate Max Pain strike: the strike price at which total payout
        to option buyers across all calls and puts is minimized.
        Returns None when fewer than 3 strikes or zero total OI exist.
        """
        if len(self.strikes) < 3:
            return None
        total_oi = sum(
            int(s["ce"]["oi"]) + int(s["pe"]["oi"])
            for s in self.strikes.values()
        )
        if total_oi <= 0:
            return None

        strike_keys = sorted(self.strikes.keys())
        min_payout = float("inf")
        best_strike = None

        for expiry_price in strike_keys:
            total_loss = 0.0
            for k in strike_keys:
                ce_oi = self.strikes[k]["ce"]["oi"]
                pe_oi = self.strikes[k]["pe"]["oi"]
                # Call payout if expired at expiry_price: max(0, expiry_price - k) * ce_oi
                if expiry_price > k:
                    total_loss += (expiry_price - k) * ce_oi
                # Put payout: max(0, k - expiry_price) * pe_oi
                elif expiry_price < k:
                    total_loss += (k - expiry_price) * pe_oi

            if total_loss < min_payout:
                min_payout = total_loss
                best_strike = expiry_price

        return best_strike

    def get_atm_straddle(self, spot: float) -> Dict[str, Any]:
        """
        Find nearest ATM strike and calculate straddle premium (CE LTP + PE LTP).
        """
        if not self.strikes or spot <= 0:
            return {
                "atm_strike": None,
                "ce_ltp": 0.0,
                "pe_ltp": 0.0,
                "straddle_price": 0.0,
            }

        sorted_strikes = sorted(self.strikes.keys())
        # Find closest strike
        atm_strike = min(sorted_strikes, key=lambda k: abs(k - spot))
        slot = self.strikes[atm_strike]
        ce_ltp = slot["ce"]["ltp"]
        pe_ltp = slot["pe"]["ltp"]
        straddle_price = round(ce_ltp + pe_ltp, 2)

        return {
            "atm_strike": atm_strike,
            "ce_ltp": ce_ltp,
            "pe_ltp": pe_ltp,
            "straddle_price": straddle_price,
        }

    def build_matrix(
        self,
        spot: float,
        atm_strike: Optional[float] = None,
        *,
        t_years: float = 5.0 / 365.0,
        rate: float = 0.068,
        wings: int = 10,
    ) -> Dict[str, Any]:
        """
        Build a symmetric Call <-> Strike <-> Put option-chain matrix centered on
        ATM ± `wings` strikes with OI change and analytical Black-Scholes Greeks.
        """
        if not self.strikes:
            return {"symbol": self.symbol, "atm_strike": atm_strike, "rows": [], "max_oi": 0}

        from feed.fno_analytics import bs_greeks, calculate_implied_volatility

        sorted_k = sorted(self.strikes.keys())
        eff_atm = atm_strike
        if eff_atm is None or eff_atm not in self.strikes:
            eff_atm = min(sorted_k, key=lambda k: abs(k - (spot if spot > 0 else sorted_k[len(sorted_k) // 2])))

        idx = sorted_k.index(eff_atm)
        w = max(1, min(25, int(wings)))
        sliced_k = sorted_k[max(0, idx - w) : min(len(sorted_k), idx + w + 1)]

        max_oi = 0
        max_vol = 0
        rows: List[Dict[str, Any]] = []
        for k in sliced_k:
            slot = self.strikes[k]
            ce = slot["ce"]
            pe = slot["pe"]
            ce_oi = int(ce.get("oi") or 0)
            pe_oi = int(pe.get("oi") or 0)
            ce_vol = int(ce.get("volume") or 0)
            pe_vol = int(pe.get("volume") or 0)
            max_oi = max(max_oi, ce_oi, pe_oi)
            max_vol = max(max_vol, ce_vol, pe_vol)

            ce_ltp = float(ce.get("ltp") or 0.0)
            pe_ltp = float(pe.get("ltp") or 0.0)
            ce_iv = (
                calculate_implied_volatility(ce_ltp, spot, k, t_years, rate=rate, is_call=True)
                if (spot > 0 and ce_ltp > 0 and t_years > 0)
                else None
            )
            pe_iv = (
                calculate_implied_volatility(pe_ltp, spot, k, t_years, rate=rate, is_call=False)
                if (spot > 0 and pe_ltp > 0 and t_years > 0)
                else None
            )
            ce_g = bs_greeks(spot, k, t_years, rate, ce_iv, is_call=True) if ce_iv else None
            pe_g = bs_greeks(spot, k, t_years, rate, pe_iv, is_call=False) if pe_iv else None

            rows.append({
                "strike": k,
                "is_atm": k == eff_atm,
                "ce": {
                    "ltp": round(ce_ltp, 2),
                    "oi": ce_oi,
                    "oi_chg": ce_oi - int(ce.get("prev_oi") or 0),
                    "volume": ce_vol,
                    "iv_pct": round(ce_iv * 100.0, 2) if ce_iv is not None else None,
                    "greeks": ce_g,
                },
                "pe": {
                    "ltp": round(pe_ltp, 2),
                    "oi": pe_oi,
                    "oi_chg": pe_oi - int(pe.get("prev_oi") or 0),
                    "volume": pe_vol,
                    "iv_pct": round(pe_iv * 100.0, 2) if pe_iv is not None else None,
                    "greeks": pe_g,
                },
            })

        return {
            "symbol": self.symbol,
            "atm_strike": eff_atm,
            "rows": rows,
            "max_oi": max_oi,
            "max_vol": max_vol,
        }

    def to_dict(self) -> Dict[str, Any]:
        """Serializes current option chain snapshot."""
        return {
            "symbol": self.symbol,
            "strike_count": len(self.strikes),
            "strikes": self.strikes,
        }
