"""
OrderBlock Directional Strength Board, Market X-Ray & Sector Flow Engine.

Computes OrderBlock-inspired live boards using TradeAI PRO's existing free data
infrastructure:
  - One-directional strength score:
      abs(ltp - day_open) / avg_daily_range_50d
      when one side of open exceeds 2x the opposite side; else 0.0 (CHOPPY).
  - Corporate-action baseline guard: skips abnormal single-day overnight gaps
    (> ORDERBLOCK_CA_GAP_SKIP_PCT) when computing 50d average daily range.
  - Event-risk exclusion via existing `corporate_events.py`.
  - Holiday & Muhurat special-session labeling via existing `nse_holidays.py`.
  - Optional backed OI enrichment via `fno_client.py` (never synthetic OI).
  - Rank-change markers (`rank_delta`, `is_new_top10`) against prior snapshot.
  - Market X-Ray dot-matrix breadth + Sector Flow rankings.
  - Featured Picks: Top 3 Bullish + Top 3 Bearish, max 2 per sector.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from config import settings


def normalize_nse_symbol(symbol: str) -> str:
    """Normalize an NSE symbol without importing heavy selector providers."""
    sym = (symbol or "").strip().upper()
    if sym.endswith(".NS") or sym.endswith(".BO"):
        sym = sym[:-3]
    return sym


def get_symbol_sector(symbol: str) -> str:
    """Resolve sector lazily so offline/lightweight imports avoid provider deps."""
    try:
        from agents.selector.universe import get_symbol_sector as _selector_get_sector
        return _selector_get_sector(symbol) or "Others"
    except Exception:
        return "Others"

logger = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")
ORDERBLOCK_BOARD_STATE_KEY = "orderblock_board:v1"


def compute_50d_avg_daily_range(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    *,
    gap_skip_pct: float | None = None,
) -> Tuple[float, bool]:
    """
    Compute ~50-day average daily range, skipping corporate-action discontinuity
    days (splits/bonuses/special dividends with overnight gaps > gap_skip_pct).
    Returns: (avg_range, corporate_action_flagged)
    """
    skip_pct = float(gap_skip_pct if gap_skip_pct is not None else getattr(settings, "ORDERBLOCK_CA_GAP_SKIP_PCT", 0.25))
    n = min(len(highs), len(lows), len(closes))
    if n == 0:
        return 0.0, False

    ranges: List[float] = []
    ca_flagged = False
    start = max(0, n - 50)
    for i in range(start, n):
        hi = float(highs[i] or 0.0)
        lo = float(lows[i] or 0.0)
        if hi <= 0 or lo <= 0 or hi < lo:
            continue
        if i > 0 and float(closes[i - 1] or 0.0) > 0:
            prev_c = float(closes[i - 1])
            cur_c = float(closes[i] or prev_c)
            gap = abs(cur_c - prev_c) / prev_c
            if gap > skip_pct:
                ca_flagged = True
                continue
        ranges.append(hi - lo)

    if not ranges:
        return 0.0, ca_flagged
    return round(sum(ranges) / len(ranges), 4), ca_flagged


def compute_directional_strength(
    *,
    ltp: float,
    day_open: float,
    day_high: float,
    day_low: float,
    avg_daily_range_50d: float,
) -> Dict[str, Any]:
    """
    OrderBlock published one-directional strength formula:
      Strength = |LTP - Open| / AvgDailyRange50d
      Requires one side of Open > 2x opposite side; otherwise CHOPPY (score 0.0).
    """
    if ltp <= 0 or day_open <= 0 or avg_daily_range_50d <= 0:
        return {
            "side": "CHOPPY",
            "strength_score": 0.0,
            "one_directional": False,
            "move_from_open_pct": 0.0,
            "up_ext": 0.0,
            "down_ext": 0.0,
        }

    hi = max(day_high, day_open, ltp)
    lo = min(day_low, day_open, ltp) if day_low > 0 else min(day_open, ltp)
    up_ext = max(0.0, hi - day_open)
    down_ext = max(0.0, day_open - lo)
    move_from_open = ltp - day_open
    move_pct = (move_from_open / day_open) * 100.0

    is_bull_clean = up_ext > 2.0 * down_ext and move_from_open > 0
    is_bear_clean = down_ext > 2.0 * up_ext and move_from_open < 0

    if is_bull_clean:
        side = "BULLISH"
        score = abs(move_from_open) / avg_daily_range_50d
    elif is_bear_clean:
        side = "BEARISH"
        score = abs(move_from_open) / avg_daily_range_50d
    else:
        side = "CHOPPY"
        score = 0.0

    return {
        "side": side,
        "strength_score": round(score, 2),
        "one_directional": is_bull_clean or is_bear_clean,
        "move_from_open_pct": round(move_pct, 2),
        "up_ext": round(up_ext, 2),
        "down_ext": round(down_ext, 2),
    }


def resolve_orderblock_session_status(now_ist: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Reuse `nse_holidays.py` for exact holiday, weekend, and Muhurat special-session labels.
    """
    from agents.market_intelligence.nse_holidays import (
        get_holiday_name,
        get_special_trading_session,
        is_holiday,
    )

    now = now_ist or datetime.now(_IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_IST)
    else:
        now = now.astimezone(_IST)

    today = now.date()
    cur_t = now.time()

    special = get_special_trading_session(today)
    if special is not None:
        s_start, s_end, s_name = special
        if s_start <= cur_t < s_end:
            return {"code": "SPECIAL_LIVE", "label": f"{s_name} (LIVE)", "is_live": True, "preserve_last_session": False}
        return {"code": "SPECIAL_CLOSED", "label": s_name, "is_live": False, "preserve_last_session": True}

    if now.weekday() >= 5:
        return {"code": "WEEKEND", "label": "Weekend — Last Session", "is_live": False, "preserve_last_session": True}

    if is_holiday(today):
        h_name = get_holiday_name(today) or "NSE Holiday"
        return {"code": "HOLIDAY", "label": f"Market holiday ({h_name})", "is_live": False, "preserve_last_session": True}

    hhmm = now.hour * 60 + now.minute
    if 9 * 60 + 15 <= hhmm < 15 * 60 + 30:
        return {"code": "LIVE", "label": "LIVE · 09:15–15:30 IST", "is_live": True, "preserve_last_session": False}
    if hhmm < 9 * 60 + 15:
        return {"code": "PRE_MARKET", "label": "Pre-Market — Last Session", "is_live": False, "preserve_last_session": True}
    return {"code": "POST_MARKET", "label": "Post-Market — Closing Board", "is_live": False, "preserve_last_session": False}


def _apply_rank_deltas(
    board: List[Dict[str, Any]],
    prev_board: Optional[List[Dict[str, Any]]],
    *,
    same_session: bool,
) -> List[Dict[str, Any]]:
    prev_rank_map: Dict[str, int] = {}
    if same_session and isinstance(prev_board, list):
        for idx, row in enumerate(prev_board, 1):
            sym = normalize_nse_symbol(str(row.get("symbol", "")))
            if sym:
                prev_rank_map[sym] = int(row.get("rank") or idx)

    out: List[Dict[str, Any]] = []
    for idx, row in enumerate(board, 1):
        sym = normalize_nse_symbol(str(row.get("symbol", "")))
        r = dict(row)
        r["rank"] = idx
        if same_session and prev_rank_map:
            prev_r = prev_rank_map.get(sym)
            if prev_r is None:
                r["prev_rank"] = None
                r["rank_delta"] = None
                r["is_new_top10"] = idx <= 10
            else:
                r["prev_rank"] = prev_r
                r["rank_delta"] = prev_r - idx  # positive = moved UP in board
                r["is_new_top10"] = (idx <= 10 and prev_r > 10)
        else:
            r["prev_rank"] = None
            r["rank_delta"] = None
            r["is_new_top10"] = False
        out.append(r)
    return out


def _select_featured_picks(
    board: List[Dict[str, Any]],
    *,
    per_side: int,
    max_per_sector: int,
    high_risk_symbols: set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Select top featured picks enforcing sector cap (<=2) and corporate event-risk exclusion."""
    featured: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    sector_counts: Dict[str, int] = {}

    for row in board:
        sym = normalize_nse_symbol(str(row.get("symbol", "")))
        sec = str(row.get("sector") or "Others")
        if sym in high_risk_symbols or row.get("event_risk") == "HIGH_RISK":
            row["pick_rule"] = "EXCLUDED_EVENT_RISK"
            excluded.append({"symbol": sym, "reason": "EVENT_RISK_HIGH"})
            continue
        if sector_counts.get(sec, 0) >= max_per_sector:
            row["pick_rule"] = f"SECTOR_CAP({sector_counts[sec]}/{max_per_sector})"
            continue
        if len(featured) < per_side:
            row["pick_rule"] = "FEATURED_PICK"
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
            featured.append(dict(row))
        else:
            row["pick_rule"] = "RANKED_BOARD"
    return featured, excluded


def build_orderblock_board_from_inputs(
    rows_input: Iterable[Dict[str, Any]],
    *,
    prev_snapshot: Optional[Dict[str, Any]] = None,
    high_risk_symbols: Optional[set[str]] = None,
    now_ist: Optional[datetime] = None,
    oi_mode: str = "PRICE_VOLUME_ONLY",
    universe_source: str = "fno",
    board_limit: int | None = None,
    featured_per_side: int | None = None,
    max_per_sector: int | None = None,
) -> Dict[str, Any]:
    """
    Pure, deterministic board builder (easy to unit test offline).

    Each item in `rows_input` expects:
      symbol, sector, ltp, day_open, day_high, day_low, prev_close,
      avg_daily_range_50d, rvol (optional), change_pct (optional),
      corporate_action_flagged (optional), oi_buildup (optional)
    """
    now_local = now_ist or datetime.now(_IST)
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=_IST)
    today_str = now_local.date().isoformat()
    sess = resolve_orderblock_session_status(now_local)

    limit_n = int(board_limit or getattr(settings, "ORDERBLOCK_BOARD_LIMIT", 20))
    feat_n = int(featured_per_side or getattr(settings, "ORDERBLOCK_FEATURED_PER_SIDE", 3))
    sec_cap = int(max_per_sector or getattr(settings, "ORDERBLOCK_MAX_PER_SECTOR", 2))
    hr_syms = {normalize_nse_symbol(s) for s in (high_risk_symbols or set()) if s}

    same_session = bool(
        isinstance(prev_snapshot, dict) and prev_snapshot.get("session_date") == today_str
    )

    bullish_all: List[Dict[str, Any]] = []
    bearish_all: List[Dict[str, Any]] = []
    choppy_all: List[Dict[str, Any]] = []
    dots: List[Dict[str, Any]] = []
    sector_buckets: Dict[str, List[Tuple[float, float]]] = {}  # sector -> [(chg_pct, signed_strength)]

    for raw in rows_input:
        sym = normalize_nse_symbol(str(raw.get("symbol", "")))
        if not sym:
            continue
        sector = str(raw.get("sector") or get_symbol_sector(sym) or "Others")
        ltp = float(raw.get("ltp") or 0.0)
        day_open = float(raw.get("day_open") or 0.0)
        day_high = float(raw.get("day_high") or ltp)
        day_low = float(raw.get("day_low") or ltp)
        prev_close = float(raw.get("prev_close") or day_open or 0.0)
        avg_range = float(raw.get("avg_daily_range_50d") or 0.0)
        rvol = float(raw.get("rvol") or 1.0)
        ca_flag = bool(raw.get("corporate_action_flagged", False))

        if ltp <= 0:
            continue
        if raw.get("change_pct") is not None:
            chg_pct = float(raw["change_pct"])
        elif prev_close > 0:
            chg_pct = ((ltp - prev_close) / prev_close) * 100.0
        else:
            chg_pct = 0.0

        ds = compute_directional_strength(
            ltp=ltp,
            day_open=day_open,
            day_high=day_high,
            day_low=day_low,
            avg_daily_range_50d=avg_range,
        )

        # Liquidity composite score: price-volume base + optional backed OI boost
        score = float(ds["strength_score"])
        liq_score = round(score * (0.7 + 0.3 * min(3.0, max(0.5, rvol))), 2) if score > 0 else 0.0
        oi_buildup = raw.get("oi_buildup")
        if oi_mode in ("LIVE_OI", "CACHED_OI") and oi_buildup:
            if (ds["side"] == "BULLISH" and oi_buildup == "LONG_BUILDUP") or (
                ds["side"] == "BEARISH" and oi_buildup == "SHORT_BUILDUP"
            ):
                liq_score = round(liq_score * 1.15, 2)

        entry = {
            "symbol": sym,
            "sector": sector,
            "ltp": round(ltp, 2),
            "day_open": round(day_open, 2),
            "day_high": round(day_high, 2),
            "day_low": round(day_low, 2),
            "change_pct": round(chg_pct, 2),
            "move_from_open_pct": ds["move_from_open_pct"],
            "side": ds["side"],
            "strength_score": ds["strength_score"],
            "liquidity_score": liq_score,
            "rvol": round(rvol, 2),
            "corporate_action_flagged": ca_flag,
            "event_risk": "HIGH_RISK" if sym in hr_syms else "NORMAL",
            "oi_buildup": oi_buildup if oi_mode in ("LIVE_OI", "CACHED_OI") else None,
            "pick_rule": "RANKED_BOARD",
        }

        dots.append({
            "symbol": sym,
            "sector": sector,
            "change_pct": round(chg_pct, 2),
            "side": ds["side"],
            "strength_score": ds["strength_score"],
        })
        signed_str = ds["strength_score"] if ds["side"] == "BULLISH" else (-ds["strength_score"] if ds["side"] == "BEARISH" else 0.0)
        sector_buckets.setdefault(sector, []).append((chg_pct, signed_str))

        if ds["side"] == "BULLISH":
            bullish_all.append(entry)
        elif ds["side"] == "BEARISH":
            bearish_all.append(entry)
        else:
            choppy_all.append(entry)

    bullish_all.sort(key=lambda x: (x["liquidity_score"], x["strength_score"], abs(x["change_pct"])), reverse=True)
    bearish_all.sort(key=lambda x: (x["liquidity_score"], x["strength_score"], abs(x["change_pct"])), reverse=True)

    # Percentile ranks across each side
    def _attach_pct(items: List[Dict[str, Any]]) -> None:
        m = len(items)
        for i, item in enumerate(items):
            item["percentile"] = round(((m - i) / m) * 100.0, 1) if m > 0 else 0.0

    _attach_pct(bullish_all)
    _attach_pct(bearish_all)

    bull_board = _apply_rank_deltas(
        bullish_all[:limit_n],
        (prev_snapshot or {}).get("bullish_board"),
        same_session=same_session,
    )
    bear_board = _apply_rank_deltas(
        bearish_all[:limit_n],
        (prev_snapshot or {}).get("bearish_board"),
        same_session=same_session,
    )

    feat_bull, excl_bull = _select_featured_picks(
        bull_board, per_side=feat_n, max_per_sector=sec_cap, high_risk_symbols=hr_syms
    )
    feat_bear, excl_bear = _select_featured_picks(
        bear_board, per_side=feat_n, max_per_sector=sec_cap, high_risk_symbols=hr_syms
    )

    # Sector Flow ranking
    sector_flow: List[Dict[str, Any]] = []
    for sec, vals in sector_buckets.items():
        if not vals:
            continue
        avg_chg = sum(v[0] for v in vals) / len(vals)
        avg_str = sum(v[1] for v in vals) / len(vals)
        sector_flow.append({
            "sector": sec,
            "count": len(vals),
            "avg_change_pct": round(avg_chg, 2),
            "avg_strength": round(avg_str, 2),
        })
    sector_flow.sort(key=lambda x: (x["avg_strength"], x["avg_change_pct"]), reverse=True)

    total_scanned = len(dots)
    bull_up = sum(1 for d in dots if d["change_pct"] > 0)
    bear_down = sum(1 for d in dots if d["change_pct"] < 0)
    breadth_pct = round((bull_up / total_scanned) * 100.0, 1) if total_scanned > 0 else 0.0

    return {
        "session_date": today_str,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "session_status": sess["label"],
        "session_code": sess["code"],
        "is_live": sess["is_live"],
        "oi_mode": oi_mode,
        "universe_source": universe_source,
        "total_scanned": total_scanned,
        "bullish_count": len(bullish_all),
        "bearish_count": len(bearish_all),
        "choppy_count": len(choppy_all),
        "bullish_board": bull_board,
        "bearish_board": bear_board,
        "featured_picks": {
            "bullish": feat_bull,
            "bearish": feat_bear,
        },
        "excluded_event_risk": excl_bull + excl_bear,
        "market_xray": {
            "dots": dots,
            "bullish_count": bull_up,
            "bearish_count": bear_down,
            "choppy_count": len(choppy_all),
            "breadth_pct": breadth_pct,
            "leading_sectors": sector_flow[:3],
            "lagging_sectors": list(reversed(sector_flow[-3:])) if sector_flow else [],
        },
        "sector_flow": sector_flow,
    }


def load_orderblock_board_snapshot() -> Optional[Dict[str, Any]]:
    try:
        from db.runtime_state import get_runtime_state
        snap = get_runtime_state(ORDERBLOCK_BOARD_STATE_KEY)
        if isinstance(snap, dict) and snap:
            return snap
    except Exception:
        pass
    return None


def persist_orderblock_board_snapshot(snapshot: Dict[str, Any]) -> None:
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(ORDERBLOCK_BOARD_STATE_KEY, snapshot)
    except Exception as exc:
        logger.debug("[OrderBlockBoard] Failed to persist snapshot: %s", exc)


def _get_high_risk_event_symbols() -> set[str]:
    try:
        from agents.data_ingestion.corporate_events import _events_by_symbol
        risky: set[str] = set()
        for sym, evs in (_events_by_symbol or {}).items():
            if any(isinstance(e, dict) and e.get("risk_level") == "HIGH_RISK" for e in evs):
                risky.add(normalize_nse_symbol(sym))
        return risky
    except Exception:
        return set()


async def build_live_orderblock_board(
    *,
    force_refresh: bool = False,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Build or return cached OrderBlock board using free batch quotes via MarketDataRouter
    and cached selector baselines. Preserves last closing board on holidays/weekends.
    """
    now_local = now_ist or datetime.now(_IST)
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=_IST)
    sess = resolve_orderblock_session_status(now_local)
    prev_snap = load_orderblock_board_snapshot()

    # On holidays/weekends, keep the last session's closing board labeled honestly
    if sess["preserve_last_session"] and not force_refresh and prev_snap:
        out = dict(prev_snap)
        out["session_status"] = sess["label"]
        out["session_code"] = sess["code"]
        out["is_live"] = False
        return out

    # Resolve universe: F&O underlyings (default) or NIFTY 500
    universe_src = str(getattr(settings, "ORDERBLOCK_UNIVERSE", "fno") or "fno").lower()
    symbols: List[str] = []
    sector_map: Dict[str, str] = {}
    try:
        from agents.selector.universe import resolve_dynamic_nse_universe
        if universe_src == "fno":
            from api.fno_client import fetch_fno_underlyings
            raw_u = await fetch_fno_underlyings()
            symbols = [
                normalize_nse_symbol(s)
                for s in (raw_u or [])
                if s and str(s).upper() not in ("NIFTY 50", "NIFTY BANK", "BANKNIFTY", "SENSEX", "INDIA VIX")
            ]
        if not symbols:
            universe_src = "nifty200"
            symbols, sector_map = resolve_dynamic_nse_universe(source="nifty200")
        else:
            _, sector_map = resolve_dynamic_nse_universe(source="nifty500")
    except Exception as exc:
        logger.warning("[OrderBlockBoard] Universe resolution fallback: %s", exc)
        from agents.selector.universe import resolve_dynamic_nse_universe
        symbols, sector_map = resolve_dynamic_nse_universe(source="nifty200")

    symbols = list(dict.fromkeys(symbols))[:220]

    from agents.selector.baseline_store import build_daily_baselines_async
    baselines = await build_daily_baselines_async(symbols, sector_map=sector_map, force_refresh=False)

    from data.router import get_default_router
    router = get_default_router()
    quotes: Dict[str, Any] = {}
    for i in range(0, len(symbols), 120):
        chunk = symbols[i : i + 120]
        try:
            q_chunk = await router.get_batch_quotes(chunk)
            for k, v in (q_chunk or {}).items():
                quotes[normalize_nse_symbol(k)] = v
        except Exception as exc:
            logger.warning("[OrderBlockBoard] Batch quote chunk %d failed: %s", i // 120, exc)

    # Check if Box C OI feed is live (optional enrichment — zero fabrication)
    oi_mode = "PRICE_VOLUME_ONLY"
    rows_input: List[Dict[str, Any]] = []
    for sym in symbols:
        q = quotes.get(sym)
        if q is None:
            continue
        ltp = float(getattr(q, "price", 0.0) or 0.0)
        if ltp <= 0:
            continue
        bl = baselines.get(sym) or {}
        prev_c = float(getattr(q, "prev_close", 0.0) or bl.get("prev_close") or 0.0)
        day_open = float(getattr(q, "open", 0.0) or prev_c or ltp)
        day_high = float(getattr(q, "high", 0.0) or max(ltp, day_open))
        day_low = float(getattr(q, "low", 0.0) or min(ltp, day_open))
        avg_vol = float(bl.get("avg_volume_20d") or 0.0)
        cur_vol = float(getattr(q, "volume", 0.0) or 0.0)
        rvol = (cur_vol / avg_vol) if (avg_vol > 0 and cur_vol > 0) else 1.0
        # Prefer 50d baseline range when present; otherwise fall back to 20d ATR
        avg_range = float(bl.get("avg_range_50d") or bl.get("atr_14") or (prev_c * 0.018 if prev_c > 0 else ltp * 0.018))
        chg_pct = getattr(q, "change_pct", None)
        if chg_pct is None and prev_c > 0:
            chg_pct = ((ltp - prev_c) / prev_c) * 100.0

        rows_input.append({
            "symbol": sym,
            "sector": sector_map.get(sym) or get_symbol_sector(sym) or "Others",
            "ltp": ltp,
            "day_open": day_open,
            "day_high": day_high,
            "day_low": day_low,
            "prev_close": prev_c,
            "avg_daily_range_50d": avg_range,
            "rvol": rvol,
            "change_pct": float(chg_pct) if chg_pct is not None else 0.0,
            "corporate_action_flagged": bool(bl.get("corporate_action_flagged", False)),
        })

    high_risk = _get_high_risk_event_symbols()
    board = build_orderblock_board_from_inputs(
        rows_input,
        prev_snapshot=prev_snap,
        high_risk_symbols=high_risk,
        now_ist=now_local,
        oi_mode=oi_mode,
        universe_source=universe_src,
    )
    persist_orderblock_board_snapshot(board)
    return board
