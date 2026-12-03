"""
Stage C — Configurable Multi-Factor Ranking Engine & NO_TRADE Gate (0–5 Picks).

Scores Stage B candidates across 9 configurable weighted factors, enforces
minimum quality & risk/reward standards, avoids sector over-concentration,
stores full transparent score breakdowns, and returns empty/NO_TRADE rather
than forcing trades on poor market days.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agents.selector.stage_b_analyzer import StageBCandidate
from config import settings


@dataclass
class RankedSelection:
    rank: int
    symbol: str
    sector: str
    opportunity_score: float
    direction: str
    strategy_name: str
    ltp: float
    relative_volume: float
    entry_ref: float
    stop_loss: float
    target: float
    risk_reward: float
    selection_explanation: str
    exchange_timestamp: Optional[str]
    backend_received_at: Optional[str]
    quote_freshness: str
    provider_source: str
    execution_status: str  # WATCHLIST_CANDIDATE | CONFIRMED_ENTRY
    eligible_for_live_entry: bool
    score_breakdown: dict[str, dict[str, float]] = field(default_factory=dict)
    indicators_snapshot: dict[str, Any] = field(default_factory=dict)
    agreeing_strategies: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "symbol": self.symbol,
            "sector": self.sector,
            "opportunity_score": round(self.opportunity_score, 1),
            "direction": self.direction,
            "strategy_name": self.strategy_name,
            "ltp": round(self.ltp, 2),
            "relative_volume": round(self.relative_volume, 2),
            "entry_ref": round(self.entry_ref, 2),
            "stop_loss": round(self.stop_loss, 2),
            "target": round(self.target, 2),
            "risk_reward": round(self.risk_reward, 2),
            "selection_explanation": self.selection_explanation,
            "exchange_timestamp": self.exchange_timestamp,
            "backend_received_at": self.backend_received_at,
            "quote_freshness": self.quote_freshness,
            "provider_source": self.provider_source,
            "execution_status": self.execution_status,
            "eligible_for_live_entry": self.eligible_for_live_entry,
            "score_breakdown": self.score_breakdown,
            "indicators_snapshot": self.indicators_snapshot,
            "agreeing_strategies": self.agreeing_strategies,
        }


def _normalized_weights(custom_weights: dict[str, float] | None = None) -> dict[str, float]:
    raw = dict(custom_weights or getattr(settings, "SELECTOR_WEIGHTS", {}) or {})
    defaults = {
        "trend_strength": 0.14,
        "momentum": 0.12,
        "relative_volume": 0.14,
        "relative_strength": 0.12,
        "breakout_confirmation": 0.12,
        "liquidity": 0.10,
        "risk_reward": 0.10,
        "volatility_suitability": 0.08,
        "sector_strength": 0.08,
    }
    merged = {k: max(0.0, float(raw.get(k, v))) for k, v in defaults.items()}
    total = sum(merged.values())
    if total <= 0:
        return defaults
    return {k: v / total for k, v in merged.items()}


def _score_rvol(rvol: float) -> float:
    if rvol <= 0.5:
        return 0.0
    if rvol < 1.0:
        return 20.0 + ((rvol - 0.5) / 0.5) * 25.0
    if rvol < 2.0:
        return 45.0 + (rvol - 1.0) * 35.0
    if rvol < 3.0:
        return 80.0 + (rvol - 2.0) * 15.0
    return 100.0


def _score_rs(rs_vs_nifty: float, direction: str) -> float:
    aligned = rs_vs_nifty if direction == "LONG" else (-rs_vs_nifty if direction == "SHORT" else abs(rs_vs_nifty))
    if aligned <= -1.0:
        return 10.0
    if aligned < 0.0:
        return 10.0 + (aligned + 1.0) * 25.0
    if aligned < 1.5:
        return 35.0 + (aligned / 1.5) * 40.0
    if aligned < 3.5:
        return 75.0 + ((aligned - 1.5) / 2.0) * 25.0
    return 100.0


def _score_rr(rr: float) -> float:
    if rr < 1.0:
        return 0.0
    if rr < 1.5:
        return 25.0
    if rr < 2.0:
        return 50.0 + ((rr - 1.5) / 0.5) * 25.0
    if rr < 3.0:
        return 75.0 + ((rr - 2.0) / 1.0) * 20.0
    return 100.0


def _score_sector_strength(sector_mom: float, direction: str) -> float:
    aligned = sector_mom if direction == "LONG" else (-sector_mom if direction == "SHORT" else abs(sector_mom))
    if aligned <= -1.5:
        return 15.0
    if aligned < 0.0:
        return 30.0 + (aligned + 1.5) * 10.0
    if aligned < 1.5:
        return 50.0 + (aligned / 1.5) * 35.0
    return min(100.0, 85.0 + (aligned - 1.5) * 10.0)


def rank_and_select_final(
    stage_b_candidates: list[StageBCandidate],
    *,
    weights: dict[str, float] | None = None,
    min_score: float | None = None,
    min_rr: float | None = None,
    max_selections: int | None = None,
    max_per_sector: int | None = None,
    nifty_trend: str = "NEUTRAL",
    phase: str = "ACTIVE_INTRADAY",
    universe_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Score Stage B candidates, apply quality/sector diversification gates, and return 0–5 picks.
    Returns status='NO_TRADE' when zero setups clear minimum thresholds.
    """
    w = _normalized_weights(weights)
    score_floor = float(getattr(settings, "SELECTOR_MIN_SCORE", 60.0) if min_score is None else min_score)
    rr_floor = float(getattr(settings, "SELECTOR_MIN_RR", 1.5) if min_rr is None else min_rr)
    top_cap = int(getattr(settings, "SELECTOR_STAGE_C_MAX", 5) if max_selections is None else max_selections)
    sec_cap = max(1, int(getattr(settings, "SELECTOR_MAX_PER_SECTOR", 1) if max_per_sector is None else max_per_sector))

    scored_pool: list[tuple[float, RankedSelection]] = []
    rejected: list[dict[str, Any]] = []

    for cand in stage_b_candidates:
        if cand.direction not in ("LONG", "SHORT"):
            rejected.append({"symbol": cand.symbol, "reason": "NO_DIRECTIONAL_EDGE"})
            continue
        if not cand.geometry_valid or cand.risk_reward < rr_floor:
            rejected.append({"symbol": cand.symbol, "reason": f"RR_{cand.risk_reward:.2f}_BELOW_{rr_floor:.2f}"})
            continue
        if cand.stage_a.freshness.freshness_status == "STALE":
            rejected.append({"symbol": cand.symbol, "reason": "STALE_QUOTE"})
            continue

        a_metrics = cand.stage_a.raw_metrics
        factor_scores = {
            "trend_strength": cand.trend_score,
            "momentum": cand.momentum_score,
            "relative_volume": _score_rvol(cand.stage_a.rvol),
            "relative_strength": _score_rs(cand.stage_a.rs_vs_nifty, cand.direction),
            "breakout_confirmation": cand.breakout_score,
            "liquidity": float(a_metrics.get("liq_pct", 50.0)),
            "risk_reward": _score_rr(cand.risk_reward),
            "volatility_suitability": float(a_metrics.get("vol_suit", 60.0)),
            "sector_strength": _score_sector_strength(cand.stage_a.sector_momentum, cand.direction),
        }

        breakdown: dict[str, dict[str, float]] = {}
        total_score = 0.0
        for name, sub_score in factor_scores.items():
            wt = w[name]
            contrib = round(sub_score * wt, 2)
            total_score += contrib
            breakdown[name] = {
                "score": round(sub_score, 1),
                "weight": round(wt, 3),
                "weighted": contrib,
            }

        # Macro NIFTY penalty if trading against clear benchmark trend
        if (cand.direction == "LONG" and nifty_trend == "BEARISH") or (
            cand.direction == "SHORT" and nifty_trend == "BULLISH"
        ):
            total_score = max(0.0, total_score - 8.0)

        total_score = round(min(100.0, max(0.0, total_score)), 1)
        if total_score < score_floor:
            rejected.append({"symbol": cand.symbol, "reason": f"SCORE_{total_score:.1f}_BELOW_{score_floor:.1f}"})
            continue

        expl_parts = [
            f"RVOL {cand.stage_a.rvol:.1f}x",
            f"RS {cand.stage_a.rs_vs_nifty:+.1f}%",
            *cand.technical_notes[:3],
            f"{cand.sector} {cand.stage_a.sector_momentum:+.1f}%",
        ]
        explanation = " • ".join(p for p in expl_parts if p)

        sel = RankedSelection(
            rank=0,
            symbol=cand.symbol,
            sector=cand.sector,
            opportunity_score=total_score,
            direction=cand.direction,
            strategy_name=cand.strategy_name,
            ltp=cand.stage_a.ltp,
            relative_volume=cand.stage_a.rvol,
            entry_ref=cand.entry_ref,
            stop_loss=cand.stop_loss,
            target=cand.target,
            risk_reward=cand.risk_reward,
            selection_explanation=explanation,
            exchange_timestamp=cand.stage_a.freshness.exchange_timestamp,
            backend_received_at=cand.stage_a.freshness.backend_received_at,
            quote_freshness=cand.stage_a.freshness.freshness_status,
            provider_source=cand.stage_a.freshness.provider_source,
            execution_status="WATCHLIST_CANDIDATE",
            eligible_for_live_entry=cand.stage_a.freshness.eligible_for_live_entry,
            score_breakdown=breakdown,
            indicators_snapshot={
                "rsi_14": cand.rsi_14,
                "adx_14": cand.adx_14,
                "atr": cand.atr,
                "vwap": cand.vwap,
                "ema_9": cand.ema_9,
                "ema_20": cand.ema_20,
                "ema_50": cand.ema_50,
                "supertrend": cand.supertrend_dir,
                "cpr_type": cand.cpr_type,
                "orb_breakout": cand.orb_breakout,
                "support": cand.support_level,
                "resistance": cand.resistance_level,
                "stage_a_score": cand.stage_a.stage_a_score,
            },
            agreeing_strategies=cand.agreeing_strategies,
        )
        scored_pool.append((total_score, sel))

    scored_pool.sort(key=lambda item: item[0], reverse=True)

    # Anti-concentration sector diversification pass
    selected: list[RankedSelection] = []
    sector_counts: dict[str, int] = {}
    for _, item in scored_pool:
        if len(selected) >= top_cap:
            break
        cur_sec_cnt = sector_counts.get(item.sector, 0)
        if cur_sec_cnt >= sec_cap:
            rejected.append({
                "symbol": item.symbol,
                "reason": f"SECTOR_CAP_REACHED({item.sector}:{cur_sec_cnt}/{sec_cap})",
            })
            continue
        sector_counts[item.sector] = cur_sec_cnt + 1
        item.rank = len(selected) + 1
        selected.append(item)

    status = "ACTIVE" if selected else "NO_TRADE"
    if selected and phase == "PRE_MARKET":
        status = "PRE_MARKET_WATCHLIST"

    return {
        "status": status,
        "phase": phase,
        "no_trade_reason": None if selected else "NO_QUALIFYING_OPPORTUNITIES",
        "top_selections": [s.to_dict() for s in selected],
        "sector_counts": sector_counts,
        "rejected": rejected[:25],
        "universe_stats": universe_stats or {},
    }
