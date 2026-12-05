"""
Intraday Reselection, Hysteresis & Dynamic Selector Orchestrator.

Coordinates:
  - Phase detection (PRE_MARKET / OPEN_VALIDATION / ACTIVE_INTRADAY / MARKET_CLOSED)
  - 15-minute intraday refresh cadence during active session
  - Cooldown (30m) + hysteresis margin (+6.0 pts) to stop noisy rank flipping
  - Strict protection: open PaperTradingEngine positions are NEVER closed just
    because a symbol drops out of the top dynamic shortlist
  - End-to-end DynamicStockSelector pipeline (Universe -> Baseline -> Stage A -> B -> C)
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from agents.selector.baseline_store import build_daily_baselines_async
from agents.selector.ranking_engine import rank_and_select_final
from agents.selector.stage_a_screener import screen_broad_universe
from agents.selector.stage_b_analyzer import analyze_shortlist
from agents.selector.universe import normalize_nse_symbol, resolve_dynamic_nse_universe
from config import settings

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
DAILY_SELECTION_STATE_KEY = "daily_selection:v1"


def determine_selector_phase(now_ist: Optional[datetime] = None) -> tuple[str, bool, str]:
    """
    Determine dynamic selector operating phase and whether market is open/holiday.
    Returns: (phase, is_open_or_premarket_eligible, detail_reason)
    """
    now = now_ist or datetime.now(_IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_IST)
    else:
        now = now.astimezone(_IST)

    from agents.execution.session_guard import is_nse_market_open
    from agents.market_intelligence.nse_holidays import get_holiday_name, is_holiday

    if now.weekday() >= 5:
        return "MARKET_CLOSED", False, "NSE_WEEKEND"
    if is_holiday(now.date()):
        h_name = get_holiday_name(now.date()) or "NSE_HOLIDAY"
        return "MARKET_CLOSED", False, f"HOLIDAY:{h_name}"

    is_open, open_reason = is_nse_market_open(now)
    hhmm = now.hour * 60 + now.minute

    if 8 * 60 + 30 <= hhmm < 9 * 60 + 15:
        return "PRE_MARKET", True, "PRE_MARKET_WINDOW"
    if is_open:
        if hhmm < 9 * 60 + 30:
            return "OPEN_VALIDATION", True, "OPENING_RANGE_FORMATION"
        return "ACTIVE_INTRADAY", True, open_reason
    if hhmm >= 15 * 60 + 30:
        return "POST_MARKET", False, open_reason
    return "MARKET_CLOSED", False, open_reason


def _parse_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def apply_intraday_reselection_policy(
    new_result: dict[str, Any],
    prev_snapshot: Optional[dict[str, Any]],
    *,
    open_position_symbols: Iterable[str] = (),
    now_ist: Optional[datetime] = None,
    refresh_interval_min: int | None = None,
    cooldown_min: int | None = None,
    hysteresis_margin: float | None = None,
    max_selections: int | None = None,
    max_per_sector: int | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Apply cooldown & hysteresis rules when updating intraday selections.
    Preserves open paper positions even when a symbol drops from top_selections.
    """
    now_local = now_ist or datetime.now(_IST)
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=_IST)
    now_utc = now_local.astimezone(timezone.utc)
    today_str = now_local.date().isoformat()

    interval_m = int(refresh_interval_min if refresh_interval_min is not None else getattr(settings, "SELECTOR_REFRESH_INTERVAL_MIN", 15))
    cd_min = int(cooldown_min if cooldown_min is not None else getattr(settings, "SELECTOR_COOLDOWN_MINUTES", 30))
    hyst = float(hysteresis_margin if hysteresis_margin is not None else getattr(settings, "SELECTOR_HYSTERESIS_MARGIN", 6.0))
    cap = int(max_selections if max_selections is not None else getattr(settings, "SELECTOR_STAGE_C_MAX", 5))
    sec_cap = int(max_per_sector if max_per_sector is not None else getattr(settings, "SELECTOR_MAX_PER_SECTOR", 1))

    open_set = {normalize_nse_symbol(s) for s in open_position_symbols if s}
    prev = prev_snapshot if isinstance(prev_snapshot, dict) and prev_snapshot.get("selection_date") == today_str else {}

    # Throttle unnecessary re-churning inside refresh cadence if previous snapshot is healthy today
    prev_updated = _parse_utc(prev.get("updated_at"))
    prev_phase = prev.get("phase")
    new_phase = new_result.get("phase", "ACTIVE_INTRADAY")
    if (
        not force_refresh
        and prev
        and prev_updated is not None
        and prev_phase == new_phase
        and prev.get("status") in ("ACTIVE", "PRE_MARKET_WATCHLIST", "NO_TRADE")
        and (now_utc - prev_updated) < timedelta(minutes=interval_m)
    ):
        retained = dict(prev)
        retained["reselection_action"] = "THROTTLED_WITHIN_CADENCE"
        # Refresh execution_status flags dynamically against live open positions
        for item in retained.get("top_selections") or []:
            sym = normalize_nse_symbol(item.get("symbol", ""))
            item["execution_status"] = "CONFIRMED_ENTRY" if sym in open_set else "WATCHLIST_CANDIDATE"
        return retained

    cooldowns: dict[str, str] = {}
    for k, v in (prev.get("cooldowns") or {}).items():
        dt = _parse_utc(v)
        if dt is not None and (now_utc - dt) < timedelta(minutes=cd_min):
            cooldowns[normalize_nse_symbol(k)] = v

    prev_picks = {normalize_nse_symbol(p["symbol"]): p for p in (prev.get("top_selections") or []) if p.get("symbol")}
    cand_by_sym = {normalize_nse_symbol(p["symbol"]): p for p in (new_result.get("top_selections") or []) if p.get("symbol")}

    # If same active intraday date, enforce cooldown & hysteresis against churning marginal flips
    final_pool: dict[str, dict[str, Any]] = {}
    hysteresis_kept: list[str] = []

    # 1. Retain qualifying incumbents first unless cooled-down challenger exceeds by hysteresis margin
    for sym, new_item in cand_by_sym.items():
        if sym in prev_picks:
            item_copy = dict(new_item)
            item_copy["incumbent_retained"] = True
            final_pool[sym] = item_copy
        elif sym in cooldowns:
            # Recently dropped stock cannot immediately re-enter unless exceptional score delta
            if float(new_item.get("opportunity_score", 0.0)) >= float(getattr(settings, "SELECTOR_MIN_SCORE", 60.0)) + (hyst * 2.0):
                cooldowns.pop(sym, None)
                final_pool[sym] = dict(new_item)
        else:
            # Challenger check vs lowest qualifying incumbent if pool reaches cap
            final_pool[sym] = dict(new_item)

    # Sort with hysteresis bonus for incumbents so marginal score jitter does not churn list
    def _effective_rank_score(item: dict[str, Any]) -> float:
        base = float(item.get("opportunity_score", 0.0))
        return base + (hyst if item.get("incumbent_retained") else 0.0)

    ordered = sorted(final_pool.values(), key=_effective_rank_score, reverse=True)

    # Re-apply sector diversification cap cleanly after hysteresis merge
    chosen: list[dict[str, Any]] = []
    sec_counts: dict[str, int] = {}
    for item in ordered:
        if len(chosen) >= cap:
            break
        sec = str(item.get("sector") or "Others")
        if sec_counts.get(sec, 0) >= sec_cap:
            continue
        sec_counts[sec] = sec_counts.get(sec, 0) + 1
        sym = normalize_nse_symbol(item.get("symbol", ""))
        item["rank"] = len(chosen) + 1
        item["execution_status"] = "CONFIRMED_ENTRY" if sym in open_set else "WATCHLIST_CANDIDATE"
        if item.get("incumbent_retained"):
            hysteresis_kept.append(sym)
        chosen.append(item)

    chosen_syms = {normalize_nse_symbol(c["symbol"]) for c in chosen}
    dropped_syms: list[dict[str, Any]] = []
    for sym, old_item in prev_picks.items():
        if sym not in chosen_syms:
            cooldowns[sym] = now_utc.isoformat()
            held = sym in open_set
            dropped_syms.append({
                "symbol": sym,
                "prev_score": old_item.get("opportunity_score"),
                "open_position_preserved": held,
                "note": "Position kept open; risk manager remains in control" if held else "Dropped from shortlist after reselection",
            })

    out = dict(new_result)
    out["selection_date"] = today_str
    out["updated_at"] = now_utc.isoformat()
    out["top_selections"] = chosen
    out["intraday_rankings"] = chosen
    out["swing_rankings"] = [
        {**item, "execution_status": "CONFIRMED_ENTRY" if normalize_nse_symbol(item.get("symbol", "")) in open_set else "WATCHLIST_CANDIDATE"}
        for item in (new_result.get("swing_rankings") or [])
    ]
    out["swing_status"] = (
        ("PRE_MARKET_WATCHLIST" if new_phase == "PRE_MARKET" else "ACTIVE")
        if out["swing_rankings"]
        else (new_result.get("swing_status") or "NO_TRADE")
    )
    out["sector_counts"] = sec_counts
    out["cooldowns"] = cooldowns
    out["dropped_since_prev"] = dropped_syms
    out["hysteresis_retained"] = hysteresis_kept
    out["reselection_action"] = "UPDATED" if not prev else ("SWAPPED" if dropped_syms else "CONFIRMED")
    if not chosen and out.get("status") not in ("MARKET_CLOSED",):
        out["status"] = "NO_TRADE"
        out["intraday_status"] = "NO_TRADE"
        out["no_trade_reason"] = out.get("no_trade_reason") or "NO_QUALIFYING_OPPORTUNITIES"
    elif chosen and out.get("status") == "NO_TRADE":
        st_active = "PRE_MARKET_WATCHLIST" if new_phase == "PRE_MARKET" else "ACTIVE"
        out["status"] = st_active
        out["intraday_status"] = st_active
        out["no_trade_reason"] = None

    return out


class DynamicStockSelector:
    """High-level coordinator executing Stage A -> B -> C + Reselection & Persistence."""

    def __init__(self, router=None):
        self.router = router

    async def select_daily_opportunities(
        self,
        *,
        source: str | None = None,
        extra_symbols: Iterable[str] | None = None,
        exclude_symbols: Iterable[str] | None = None,
        open_position_symbols: Iterable[str] = (),
        now_ist: Optional[datetime] = None,
        force_scan: bool = False,
        force_refresh: bool = False,
        premarket_override: bool = False,
        ohlcv_5m_map: dict[str, Any] | None = None,
        ohlcv_1d_map: dict[str, Any] | None = None,
        ohlcv_cache_out: dict[str, dict[str, Any]] | None = None,
        quotes_override: dict[str, Any] | None = None,
        baselines_override: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now_local = now_ist or datetime.now(_IST)
        if now_local.tzinfo is None:
            now_local = now_local.replace(tzinfo=_IST)

        phase, phase_allowed, phase_reason = determine_selector_phase(now_local)
        if premarket_override:
            phase = "PRE_MARKET"
            phase_allowed = True
            phase_reason = "PRE_MARKET_OVERRIDE"

        prev_snap = load_daily_selection_snapshot()

        if not phase_allowed and not force_scan:
            return {
                "status": "MARKET_CLOSED",
                "phase": phase,
                "reason": phase_reason,
                "selection_date": now_local.date().isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "top_selections": [],
                "intraday_rankings": [],
                "swing_rankings": [],
                "intraday_status": "MARKET_CLOSED",
                "swing_status": "MARKET_CLOSED",
                "stage_b_candidates": [],
                "universe_stats": {"universe_total": 0},
                "no_trade_reason": phase_reason,
                "previous_selections_preserved": len(prev_snap.get("top_selections") or []) if isinstance(prev_snap, dict) else 0,
            }

        # 1. Dynamic Configurable Universe
        symbols, sector_map = resolve_dynamic_nse_universe(
            source=source,
            extra_symbols=extra_symbols,
            exclude_symbols=exclude_symbols,
        )

        # 2. EOD Baselines (20D volume/value, PDH/PDL, ATR, 5D RS)
        if baselines_override is not None:
            baselines = baselines_override
        else:
            baselines = await build_daily_baselines_async(
                symbols,
                sector_map=sector_map,
                force_refresh=(phase == "PRE_MARKET" and force_refresh),
            )

        # 3. Vectorized Batch Live Quotes via Central MarketDataRouter
        quotes = dict(quotes_override or {})
        if not quotes_override:
            from data.router import get_default_router
            router = self.router or get_default_router()
            batch_targets = ["NIFTY 50"] + symbols
            for i in range(0, len(batch_targets), 120):
                chunk = batch_targets[i : i + 120]
                try:
                    q_chunk = await router.get_batch_quotes(chunk)
                    for k, v in (q_chunk or {}).items():
                        quotes[normalize_nse_symbol(k) if k != "NIFTY 50" else k] = v
                except Exception as exc:
                    logger.warning("[DynamicSelector] Batch quote chunk %d failed: %s", i // 120, exc)

        benchmark_q = quotes.get("NIFTY 50")
        is_premarket = phase == "PRE_MARKET"
        is_live_session = phase in ("OPEN_VALIDATION", "ACTIVE_INTRADAY")

        # 4. Stage A — Broad Screening (~500 -> ~15-20)
        stage_a_out = screen_broad_universe(
            symbols,
            baselines=baselines,
            quotes=quotes,
            benchmark_quote=benchmark_q,
            sector_map=sector_map,
            now_ist=now_local,
            premarket_mode=is_premarket,
            enforce_live_freshness=is_live_session and not force_scan,
        )
        stage_a_cands = stage_a_out["candidates"]

        # 5. Stage B — Deep Technical Analysis (only 15-20 candidates)
        working_5m_map = dict(ohlcv_5m_map or {})
        working_1d_map = dict(ohlcv_1d_map or {})
        stage_b_cands = await analyze_shortlist(
            stage_a_cands,
            ohlcv_5m_map=working_5m_map,
            ohlcv_1d_map=working_1d_map,
        )
        if isinstance(ohlcv_cache_out, dict):
            ohlcv_cache_out["5m"] = working_5m_map
            ohlcv_cache_out["1d"] = working_1d_map

        # 6. Stage C — Weighted Ranking & Anti-Concentration Diversification (0-5)
        bm_chg = float((stage_a_out.get("benchmark") or {}).get("change_pct") or 0.0)
        nifty_trend = "BULLISH" if bm_chg >= 0.25 else ("BEARISH" if bm_chg <= -0.25 else "NEUTRAL")
        ranked_out = rank_and_select_final(
            stage_b_cands,
            nifty_trend=nifty_trend,
            phase=phase,
            universe_stats=stage_a_out["stats"],
        )
        ranked_out["sector_momentum"] = stage_a_out.get("sector_momentum", {})
        ranked_out["benchmark"] = stage_a_out.get("benchmark", {})
        ranked_out["stage_a_count"] = len(stage_a_cands)
        ranked_out["stage_b_count"] = len(stage_b_cands)
        ranked_out["stage_b_preview"] = [
            {
                "symbol": b.symbol,
                "sector": b.sector,
                "direction": b.direction,
                "strategy": b.strategy_name,
                "rvol": b.stage_a.rvol,
                "ltp": b.stage_a.ltp,
                "rsi_14": b.rsi_14,
                "risk_reward": b.risk_reward,
            }
            for b in stage_b_cands[:20]
        ]

        # 7. Intraday Reselection Policy (Cooldown + Hysteresis + Open-Position Safety)
        final_out = apply_intraday_reselection_policy(
            ranked_out,
            prev_snap,
            open_position_symbols=open_position_symbols,
            now_ist=now_local,
            force_refresh=force_refresh or force_scan,
        )
        persist_daily_selection_snapshot(final_out)
        return final_out


def load_daily_selection_snapshot() -> Optional[dict[str, Any]]:
    try:
        from db.runtime_state import get_runtime_state
        snap = get_runtime_state(DAILY_SELECTION_STATE_KEY)
        if isinstance(snap, dict):
            return snap
    except Exception:
        pass
    return None


def persist_daily_selection_snapshot(snapshot: dict[str, Any]) -> None:
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(DAILY_SELECTION_STATE_KEY, snapshot)
    except Exception as exc:
        logger.debug("[DynamicSelector] Failed to persist snapshot: %s", exc)


async def run_daily_selection(**kwargs) -> dict[str, Any]:
    """Convenience entrypoint for API, CLI, and autonomous_cycle."""
    selector = DynamicStockSelector()
    return await selector.select_daily_opportunities(**kwargs)
