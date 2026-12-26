"""
Stage A — Lightweight Market-Relative Broad Screening (~500 NSE Stocks -> 15–20).

Evaluates the entire dynamic NIFTY 500 universe using vectorized/batch quotes
plus pre-built daily baselines across 8 market-relative discovery dimensions:
  - Liquidity & Traded Value
  - Session-Adjusted Relative Volume (RVOL)
  - Price Momentum (Intraday + 5D)
  - Opening Gap-Up / Gap-Down % & Continuation
  - ATR & Volatility Suitability
  - Relative Strength vs NIFTY 50
  - Prev-Day High / Low Breakouts
  - Sector Momentum
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from agents.selector.data_quality import QuoteFreshnessAssessment, assess_quote_freshness
from agents.selector.universe import get_symbol_sector, normalize_nse_symbol
from config import settings
from data.providers.base import MarketQuote

_IST = ZoneInfo("Asia/Kolkata")


@dataclass
class StageACandidate:
    symbol: str
    sector: str
    ltp: float
    open_price: float
    high_price: float
    low_price: float
    prev_close: float
    prev_high: float
    prev_low: float
    change_pct: float
    gap_pct: float
    volume: float
    avg_volume_20d: float
    traded_value: float
    avg_traded_value_20d: float
    rvol: float
    atr_pct: float
    rs_vs_nifty: float
    pdh_pdl_break: str  # ABOVE_PDH | BELOW_PDL | NEAR_PDH | NEAR_PDL | INSIDE
    sector_momentum: float
    direction_bias: str  # BULLISH | BEARISH | NEUTRAL
    stage_a_score: float
    freshness: QuoteFreshnessAssessment
    baseline: dict[str, Any] = field(default_factory=dict)
    raw_metrics: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def _session_elapsed_fraction(now_ist: datetime) -> float:
    """Return fraction of 375-min NSE session elapsed (floored at 0.10 to prevent open spikes)."""
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=_IST)
    else:
        now_ist = now_ist.astimezone(_IST)
    start = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    end = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
    if now_ist <= start:
        return 1.0  # Pre-market or post-close baseline uses full day volume
    if now_ist >= end:
        return 1.0
    elapsed_min = (now_ist - start).total_seconds() / 60.0
    return max(0.10, min(1.0, elapsed_min / 375.0))


def _percentile_ranks(values: list[float]) -> list[float]:
    """Compute cross-sectional percentile rank (0.0 to 100.0) handling ties."""
    n = len(values)
    if n == 0:
        return []
    if n == 1:
        return [50.0]
    indexed = sorted(enumerate(values), key=lambda kv: kv[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_pos = (i + j) / 2.0
        pct = (avg_pos / (n - 1)) * 100.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = pct
        i = j + 1
    return ranks


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s)
    mid = m // 2
    if m % 2 == 1:
        return float(s[mid])
    return float((s[mid - 1] + s[mid]) / 2.0)


def _volatility_suitability_score(atr_pct: float, range_expansion: float) -> float:
    """Favor tradable volatility (1.0%-4.5% daily ATR) and penalize dead/chaotic extremes."""
    if atr_pct <= 0.3:
        base = 5.0
    elif atr_pct < 1.0:
        base = 20.0 + ((atr_pct - 0.3) / 0.7) * 50.0
    elif atr_pct <= 4.5:
        base = 80.0 + (1.0 - abs(atr_pct - 2.3) / 2.2) * 20.0
    elif atr_pct <= 8.0:
        base = max(30.0, 80.0 - (atr_pct - 4.5) * 14.0)
    else:
        base = 15.0
    exp_bonus = min(15.0, max(0.0, (range_expansion - 0.8) * 10.0))
    return min(100.0, max(0.0, base * 0.85 + exp_bonus))


def screen_broad_universe(
    symbols: Iterable[str],
    baselines: dict[str, dict[str, Any]],
    quotes: dict[str, MarketQuote],
    *,
    benchmark_quote: Optional[MarketQuote] = None,
    sector_map: dict[str, str] | None = None,
    now_ist: Optional[datetime] = None,
    premarket_mode: bool = False,
    enforce_live_freshness: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """
    Execute Stage A broad screening across all eligible NSE stocks.

    Returns dict containing:
      - candidates: list[StageACandidate] sorted descending (up to limit)
      - stats: universe & exclusion telemetry
      - sector_momentum: dict[sector -> float]
      - benchmark: dict with NIFTY 50 snapshot
    """
    now_local = now_ist or datetime.now(_IST)
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=_IST)
    now_utc = now_local.astimezone(ZoneInfo("UTC"))

    stage_b_limit = int(limit or getattr(settings, "SELECTOR_STAGE_B_LIMIT", 18))
    min_price = float(getattr(settings, "SELECTOR_MIN_PRICE", 50.0))
    min_avg_val = float(getattr(settings, "SELECTOR_MIN_AVG_TRADED_VALUE_INR", 100_000_000.0))
    min_avg_vol = int(getattr(settings, "SELECTOR_MIN_AVG_VOLUME", 100_000))

    elapsed_frac = 1.0 if premarket_mode else _session_elapsed_fraction(now_local)

    nifty_base = baselines.get("NIFTY 50") or {}
    nifty_prev_close = float(nifty_base.get("prev_close") or 0.0)
    nifty_chg_pct = 0.0
    if benchmark_quote and benchmark_quote.is_valid():
        if benchmark_quote.change_pct is not None:
            nifty_chg_pct = float(benchmark_quote.change_pct)
        elif benchmark_quote.prev_close and benchmark_quote.prev_close > 0:
            nifty_chg_pct = ((benchmark_quote.price - benchmark_quote.prev_close) / benchmark_quote.prev_close) * 100.0
        elif nifty_prev_close > 0:
            nifty_chg_pct = ((benchmark_quote.price - nifty_prev_close) / nifty_prev_close) * 100.0
    nifty_ret_5d = float(nifty_base.get("ret_5d") or 0.0)

    stats = {
        "universe_total": 0,
        "eligible_count": 0,
        "skipped_missing": 0,
        "skipped_stale": 0,
        "skipped_illiquid": 0,
        "skipped_no_baseline": 0,
    }

    preliminary: list[dict[str, Any]] = []
    sector_changes: dict[str, list[float]] = {}

    for raw_sym in symbols:
        sym = normalize_nse_symbol(raw_sym)
        if not sym:
            continue
        stats["universe_total"] += 1

        base = baselines.get(sym)
        quote = quotes.get(sym)
        if premarket_mode and quote is None and base:
            # Premarket EOD baseline mode builds initial watchlist using verified prior session close
            freshness = assess_quote_freshness(sym, None, now_utc=now_utc, premarket_mode=True)
        else:
            freshness = assess_quote_freshness(
                sym,
                quote,
                now_utc=now_utc,
                premarket_mode=premarket_mode or not enforce_live_freshness,
            )

        if not freshness.eligible_for_screening:
            if freshness.freshness_status == "STALE":
                stats["skipped_stale"] += 1
            else:
                stats["skipped_missing"] += 1
            continue

        if base is None and quote is None:
            stats["skipped_no_baseline"] += 1
            continue

        ltp = float(quote.price) if quote is not None else float((base or {}).get("prev_close") or 0.0)
        if not math.isfinite(ltp) or ltp < min_price:
            stats["skipped_illiquid"] += 1
            continue

        prev_close = float(
            (quote.prev_close if quote and quote.prev_close else None)
            or (base or {}).get("prev_close")
            or ltp
        )
        prev_high = float((base or {}).get("prev_high") or (quote.high if quote and quote.high else ltp))
        prev_low = float((base or {}).get("prev_low") or (quote.low if quote and quote.low else ltp))
        open_px = float((quote.open if quote and quote.open else None) or (base or {}).get("prev_open") or ltp)
        high_px = float((quote.high if quote and quote.high else None) or max(ltp, open_px))
        low_px = float((quote.low if quote and quote.low else None) or min(ltp, open_px))

        vol = float(quote.volume) if (quote and quote.volume is not None) else float((base or {}).get("avg_volume_20d") or 0.0)
        avg_vol_20d = float((base or {}).get("avg_volume_20d") or vol or 0.0)
        avg_val_20d = float((base or {}).get("avg_traded_value_20d") or (ltp * avg_vol_20d))
        traded_val = ltp * vol

        if avg_vol_20d < min_avg_vol or avg_val_20d < min_avg_val or vol <= 0:
            stats["skipped_illiquid"] += 1
            continue

        chg_pct = (
            float(quote.change_pct)
            if (quote and quote.change_pct is not None)
            else (((ltp - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0)
        )
        # Skip extreme likely bad-tick or circuit-frozen anomalies
        if abs(chg_pct) > 20.0:
            stats["skipped_missing"] += 1
            continue

        gap_pct = ((open_px - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
        expected_cum_vol = max(avg_vol_20d * elapsed_frac, 1.0)
        rvol = (vol / expected_cum_vol) if not premarket_mode else max(1.0, vol / max(avg_vol_20d, 1.0))

        atr_daily = float((base or {}).get("atr_14_daily") or max(high_px - low_px, ltp * 0.015))
        atr_pct = float((base or {}).get("atr_pct_daily") or ((atr_daily / ltp) * 100.0 if ltp > 0 else 1.5))
        if atr_pct <= 0.15:
            stats["skipped_illiquid"] += 1
            continue

        range_exp = (high_px - low_px) / max(atr_daily, 1e-6)
        ret_5d = float((base or {}).get("ret_5d") or chg_pct)
        rs_today = chg_pct - nifty_chg_pct
        rs_5d = ret_5d - nifty_ret_5d
        rs_combined = rs_today * 0.70 + rs_5d * 0.30

        # PDH / PDL breakout detection
        pdh_pdl_break = "INSIDE"
        breakout_raw = 0.0
        if ltp > prev_high > 0:
            pdh_pdl_break = "ABOVE_PDH"
            breakout_raw = min(3.0, ((ltp - prev_high) / max(atr_daily, 1e-6)) + 1.0)
        elif ltp < prev_low and prev_low > 0:
            pdh_pdl_break = "BELOW_PDL"
            breakout_raw = min(3.0, ((prev_low - ltp) / max(atr_daily, 1e-6)) + 1.0)
        elif prev_high > 0 and abs(prev_high - ltp) / max(atr_daily, 1e-6) <= 0.35:
            pdh_pdl_break = "NEAR_PDH"
            breakout_raw = 0.75
        elif prev_low > 0 and abs(ltp - prev_low) / max(atr_daily, 1e-6) <= 0.35:
            pdh_pdl_break = "NEAR_PDL"
            breakout_raw = 0.75

        sec = get_symbol_sector(sym, sector_map)
        sector_changes.setdefault(sec, []).append(chg_pct)

        # Directional bias combining intraday move, RS, and 20/50 DMA position
        above_20 = bool((base or {}).get("above_20dma", chg_pct >= 0))
        if chg_pct >= 0.4 or (rs_combined > 0.5 and above_20):
            bias = "BULLISH"
        elif chg_pct <= -0.4 or (rs_combined < -0.5 and not above_20):
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"

        momentum_mag = abs(chg_pct) * 0.65 + (abs(ret_5d) * 0.35 if math.copysign(1.0, ret_5d) == math.copysign(1.0, chg_pct) else 0.0)
        gap_score_raw = abs(gap_pct) * (1.2 if math.copysign(1.0, gap_pct) == math.copysign(1.0, chg_pct) else 0.6)

        stats["eligible_count"] += 1
        preliminary.append({
            "symbol": sym,
            "sector": sec,
            "ltp": round(ltp, 2),
            "open_price": round(open_px, 2),
            "high_price": round(high_px, 2),
            "low_price": round(low_px, 2),
            "prev_close": round(prev_close, 2),
            "prev_high": round(prev_high, 2),
            "prev_low": round(prev_low, 2),
            "change_pct": round(chg_pct, 2),
            "gap_pct": round(gap_pct, 2),
            "volume": vol,
            "avg_volume_20d": avg_vol_20d,
            "traded_value": traded_val,
            "avg_traded_value_20d": avg_val_20d,
            "rvol": round(rvol, 2),
            "atr_pct": round(atr_pct, 2),
            "range_exp": round(range_exp, 2),
            "rs_vs_nifty": round(rs_combined, 2),
            "rs_abs": abs(rs_combined),
            "momentum_mag": momentum_mag,
            "gap_score_raw": gap_score_raw,
            "breakout_raw": breakout_raw,
            "pdh_pdl_break": pdh_pdl_break,
            "direction_bias": bias,
            "freshness": freshness,
            "baseline": base or {},
        })

    if not preliminary:
        return {
            "candidates": [],
            "stats": stats,
            "sector_momentum": {},
            "benchmark": {"symbol": "NIFTY 50", "change_pct": round(nifty_chg_pct, 2), "ret_5d": round(nifty_ret_5d, 2)},
        }

    sector_momentum = {sec: round(_median(vals), 2) for sec, vals in sector_changes.items()}
    for row in preliminary:
        sec_mom = sector_momentum.get(row["sector"], 0.0)
        row["sector_mom"] = sec_mom
        # Directional sector alignment magnitude
        if row["direction_bias"] == "BULLISH":
            row["sector_align_raw"] = max(0.0, sec_mom) + 0.2 * abs(sec_mom)
        elif row["direction_bias"] == "BEARISH":
            row["sector_align_raw"] = max(0.0, -sec_mom) + 0.2 * abs(sec_mom)
        else:
            row["sector_align_raw"] = abs(sec_mom) * 0.5

    # Market-relative cross-sectional percentile ranks (0-100)
    liq_pcts = _percentile_ranks([math.log1p(r["avg_traded_value_20d"]) for r in preliminary])
    rvol_pcts = _percentile_ranks([r["rvol"] for r in preliminary])
    mom_pcts = _percentile_ranks([r["momentum_mag"] for r in preliminary])
    gap_pcts = _percentile_ranks([r["gap_score_raw"] for r in preliminary])
    rs_pcts = _percentile_ranks([r["rs_abs"] for r in preliminary])
    brk_pcts = _percentile_ranks([r["breakout_raw"] for r in preliminary])
    sec_pcts = _percentile_ranks([r["sector_align_raw"] for r in preliminary])

    candidates: list[StageACandidate] = []
    for idx, row in enumerate(preliminary):
        vol_suit = _volatility_suitability_score(row["atr_pct"], row["range_exp"])
        open_px = float(row["open_price"] or 0.0)
        high_px = float(row["high_price"] or 0.0)
        low_px = float(row["low_price"] or 0.0)
        ltp_px = float(row["ltp"] or 0.0)
        avg_range_50 = float(row["baseline"].get("avg_range_50d") or (row["prev_close"] * row["atr_pct"] / 100.0) or 0.0)
        up_ext = max(0.0, high_px - open_px) if open_px > 0 else 0.0
        down_ext = max(0.0, open_px - low_px) if open_px > 0 else 0.0
        one_dir = bool(open_px > 0 and ((up_ext > 2.0 * down_ext) or (down_ext > 2.0 * up_ext)))
        dir_strength = round(abs(ltp_px - open_px) / avg_range_50, 2) if (one_dir and avg_range_50 > 0) else 0.0
        score_a = (
            0.22 * rvol_pcts[idx]
            + 0.20 * mom_pcts[idx]
            + 0.18 * rs_pcts[idx]
            + 0.14 * brk_pcts[idx]
            + 0.10 * liq_pcts[idx]
            + 0.08 * sec_pcts[idx]
            + 0.05 * vol_suit
            + 0.03 * gap_pcts[idx]
        )

        reasons: list[str] = []
        if row["rvol"] >= 1.4:
            reasons.append(f"RVOL {row['rvol']:.1f}x")
        if abs(row["rs_vs_nifty"]) >= 0.8:
            reasons.append(f"RS {row['rs_vs_nifty']:+.1f}% vs NIFTY")
        if row["pdh_pdl_break"] in ("ABOVE_PDH", "BELOW_PDL"):
            reasons.append(row["pdh_pdl_break"])
        if abs(row["gap_pct"]) >= 1.0:
            reasons.append(f"Gap {row['gap_pct']:+.1f}%")

        candidates.append(
            StageACandidate(
                symbol=row["symbol"],
                sector=row["sector"],
                ltp=row["ltp"],
                open_price=row["open_price"],
                high_price=row["high_price"],
                low_price=row["low_price"],
                prev_close=row["prev_close"],
                prev_high=row["prev_high"],
                prev_low=row["prev_low"],
                change_pct=row["change_pct"],
                gap_pct=row["gap_pct"],
                volume=row["volume"],
                avg_volume_20d=row["avg_volume_20d"],
                traded_value=row["traded_value"],
                avg_traded_value_20d=row["avg_traded_value_20d"],
                rvol=row["rvol"],
                atr_pct=row["atr_pct"],
                rs_vs_nifty=row["rs_vs_nifty"],
                pdh_pdl_break=row["pdh_pdl_break"],
                sector_momentum=row["sector_mom"],
                direction_bias=row["direction_bias"],
                stage_a_score=round(score_a, 2),
                freshness=row["freshness"],
                baseline=row["baseline"],
                raw_metrics={
                    "liq_pct": round(liq_pcts[idx], 1),
                    "rvol_pct": round(rvol_pcts[idx], 1),
                    "mom_pct": round(mom_pcts[idx], 1),
                    "rs_pct": round(rs_pcts[idx], 1),
                    "brk_pct": round(brk_pcts[idx], 1),
                    "sec_pct": round(sec_pcts[idx], 1),
                    "vol_suit": round(vol_suit, 1),
                    "gap_pct_rank": round(gap_pcts[idx], 1),
                    "directional_strength": dir_strength,
                    "is_one_directional": 1.0 if one_dir else 0.0,
                },
                reasons=reasons,
            )
        )

    candidates.sort(key=lambda c: c.stage_a_score, reverse=True)
    return {
        "candidates": candidates[:stage_b_limit],
        "stats": stats,
        "sector_momentum": sector_momentum,
        "benchmark": {
            "symbol": "NIFTY 50",
            "change_pct": round(nifty_chg_pct, 2),
            "ret_5d": round(nifty_ret_5d, 2),
        },
    }
