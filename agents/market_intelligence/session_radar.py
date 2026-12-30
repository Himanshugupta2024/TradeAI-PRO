"""
TradeAI PRO — Session Radar (Time-Aware Cross-Market Scanner, Paper-Only).
========================================================================
Answers one operational question for the current IST clock:
  "Which enabled markets are open / in peak liquidity right now, and what
   are the top Gatekeeper-approved paper setups (or honest STAND_DOWN)?"

Modular Worker Contracts:
  - Session Clock (`get_session_matrix`):
      Goal: DST-aware open/peak/off-peak/closed state for admin-enabled markets.
      Inputs: dt_utc, market_focus state, settings.COMMODITY_ENABLED.
      Outputs: Filtered markets[] ordered PEAK -> LIVE -> OFF_PEAK -> CLOSED.
      Constraints: Zero network I/O, <5ms, excludes disabled markets completely.
      Failure: Safe UNKNOWN status without fabricating live flags.
  - Cross-Market Ranker (`run_session_radar_scan`):
      Goal: Bounded sequential scan of active markets returning Top 3-5
            approved setups or honest STAND_DOWN + blocked reasons.
      Inputs: Enabled open markets, cached/bounded scanner providers, risk state.
      Outputs: {posture, markets, top_setups, blocked_setups, errors, ...}.
      Constraints: Render 512MB RAM friendly, cache-first Forex (Twelve Data cap),
                   excludes 15m crypto/commodity disabled signals, paper-only.
      Failure: Partial provider error degrades only that market entry.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dtime, timezone
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from config import settings

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_LONDON = ZoneInfo("Europe/London")
_NEW_YORK = ZoneInfo("America/New_York")

RADAR_STATE_KEY = "session_radar:latest:v1"
COOLDOWN_SEC = 60.0
MIN_RR_GATE = 1.5
MAX_TOP_SETUPS = 5
MAX_BLOCKED_SETUPS = 16
MAX_BLOCKED_PER_MARKET = 5
MAX_4H_FALLBACK_PER_MARKET = 4
MAX_ENTRY_DIST_PCT = 5.0
NSE_STALE_MAX_MIN = float(getattr(settings, "SESSION_RADAR_NSE_STALE_MINUTES", 30.0))
FX_STALE_MAX_MIN = max(60.0, 2.0 * float(getattr(settings, "FOREX_CACHE_MINUTES", 30)))

_STATUS_RANK = {"PEAK": 0, "LIVE": 1, "OFF_PEAK": 2, "CLOSED": 3, "UNKNOWN": 4}
_MARKET_ORDER = {"FOREX": 0, "COMMODITY": 1, "CRYPTO": 2, "NSE": 3}

_SCAN_LOCK = threading.Lock()
_LAST_SCAN_MONO = 0.0
_LAST_SNAPSHOT: Optional[Dict[str, Any]] = None


def reset_session_radar_state() -> None:
    """Reset in-memory cooldown and snapshot cache (for unit tests)."""
    global _LAST_SCAN_MONO, _LAST_SNAPSHOT
    with _SCAN_LOCK:
        _LAST_SCAN_MONO = 0.0
        _LAST_SNAPSHOT = None


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _in_range(t: dtime, start: dtime, end: dtime) -> bool:
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def _safe_float(val: Any) -> Optional[float]:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return n


def _extract_focus_visibility(
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    from agents.execution.market_control import get_market_focus_state, is_market_enabled

    if focus_state is None:
        try:
            focus_state = get_market_focus_state()
        except Exception as exc:
            logger.warning("[SessionRadar] market_focus read failed: %s", exc)
            focus_state = {
                "active_focus": "all",
                "nse_enabled": True,
                "crypto_enabled": True,
                "forex_enabled": True,
            }

    active_focus = str(focus_state.get("active_focus") or "all").strip().lower()
    if active_focus not in ("nse", "crypto", "forex", "all"):
        active_focus = "all"

    nse_on = is_market_enabled("NSE", focus_state)
    crypto_on = is_market_enabled("CRYPTO", focus_state)
    forex_on = is_market_enabled("FOREX", focus_state)
    if commodity_enabled is None:
        commodity_on = is_market_enabled("COMMODITY", focus_state)
    else:
        commodity_on = bool(commodity_enabled) and bool(focus_state.get("commodity_enabled", True)) and active_focus == "all"

    return {
        "active_focus": active_focus,
        "nse": nse_on,
        "crypto": crypto_on,
        "forex": forex_on,
        "commodity": commodity_on,
    }


def _dst_overlap_flags(now_utc: datetime) -> Dict[str, Any]:
    """Compute DST-aware London & New York trading-session booleans."""
    now_ist = now_utc.astimezone(_IST)
    now_lon = now_utc.astimezone(_LONDON)
    now_ny = now_utc.astimezone(_NEW_YORK)

    lon_weekday = now_lon.weekday() < 5
    ny_weekday = now_ny.weekday() < 5
    ist_weekday = now_ist.weekday() < 5

    # Weekend closure mirrors global FX/COMEX (Sat closed; Sun closed until 17:00 NY / ~23:00-03:30 IST).
    # Conservative check: Mon-Fri active, plus Sun >= 17:00 America/New_York re-open.
    global_open = now_ny.weekday() < 5 or (now_ny.weekday() == 6 and now_ny.hour >= 17)
    # Specifically London core & NY core only on local weekdays.
    lon_t = dtime(now_lon.hour, now_lon.minute)
    ny_t = dtime(now_ny.hour, now_ny.minute)
    ist_t = dtime(now_ist.hour, now_ist.minute)

    london_fx = lon_weekday and _in_range(lon_t, dtime(8, 0), dtime(16, 30))
    ny_fx = ny_weekday and _in_range(ny_t, dtime(8, 0), dtime(17, 0))
    asian_fx = global_open and _in_range(ist_t, dtime(5, 30), dtime(14, 30))
    ny_comex = ny_weekday and _in_range(ny_t, dtime(8, 20), dtime(17, 0))
    nse_inr_fx = ist_weekday and _in_range(ist_t, dtime(9, 0), dtime(17, 0))

    return {
        "now_ist": now_ist,
        "now_lon": now_lon,
        "now_ny": now_ny,
        "global_open": global_open,
        "london_fx": london_fx,
        "ny_fx": ny_fx,
        "asian_fx": asian_fx,
        "ny_comex": ny_comex,
        "nse_inr_fx": nse_inr_fx,
    }


def _next_local_time_ist(target_tz: ZoneInfo, hh: int, mm: int, ref_utc: datetime) -> str:
    local_now = ref_utc.astimezone(target_tz)
    cand = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= local_now:
        from datetime import timedelta

        cand = cand + timedelta(days=1)
    while cand.weekday() >= 5:
        from datetime import timedelta

        cand = cand + timedelta(days=1)
    return cand.astimezone(_IST).strftime("%a %H:%M IST")


def _match_cached_event_caution(market_key: str, now_utc: datetime) -> Dict[str, Any]:
    """Read-only lookup of already-cached high-impact macro events (zero HTTP I/O)."""
    try:
        from agents.market_intelligence.economic_calendar import get_cached_live_events

        events, src = get_cached_live_events()
    except Exception:
        return {"status": "UNAVAILABLE", "title": None, "impact": None, "starts_in_min": None}
    if not events or src == "DATA_UNAVAILABLE":
        return {"status": "UNAVAILABLE", "title": None, "impact": None, "starts_in_min": None}

    mkt_aliases = {
        "FOREX": {"FOREX", "ALL"},
        "CRYPTO": {"CRYPTO", "ALL"},
        "COMMODITY": {"COMMODITY", "ALL"},
        "NSE": {"NSE", "NSE_EQUITY", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS", "ALL"},
    }.get(market_key, {market_key, "ALL"})

    best: Optional[Dict[str, Any]] = None
    best_abs = 1e9
    for ev in events:
        imp = str(getattr(ev, "impact", "") or "").upper()
        if imp not in ("HIGH_IMPACT", "CRITICAL"):
            continue
        ev_mkts = {str(x).upper() for x in (getattr(ev, "markets", None) or [])}
        if not (ev_mkts & mkt_aliases):
            continue
        raw_ts = str(getattr(ev, "timestamp_utc", "") or "").replace("Z", "+00:00")
        try:
            ev_dt = datetime.fromisoformat(raw_ts)
            if ev_dt.tzinfo is None:
                ev_dt = ev_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        diff_min = (ev_dt - now_utc).total_seconds() / 60.0
        pre_w = float(getattr(ev, "pre_window_min", 30) or 30)
        post_w = float(getattr(ev, "post_window_min", 30) or 30)
        if -post_w <= diff_min <= pre_w and abs(diff_min) < best_abs:
            best_abs = abs(diff_min)
            best = {
                "status": "EVENT_CAUTION",
                "title": str(getattr(ev, "title", "") or "High-impact event")[:80],
                "impact": imp,
                "starts_in_min": int(round(diff_min)),
            }
    return best or {"status": "CLEAR", "title": None, "impact": None, "starts_in_min": None}


def get_session_matrix(
    dt_utc: Optional[datetime] = None,
    *,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Build DST-aware session status for all admin-enabled markets.
    Disabled markets (e.g. NSE when admin turns nse_enabled=False) are omitted completely.
    """
    now_utc = _ensure_utc(dt_utc)
    vis = _extract_focus_visibility(focus_state=focus_state, commodity_enabled=commodity_enabled)
    flags = _dst_overlap_flags(now_utc)
    now_ist: datetime = flags["now_ist"]

    markets: List[Dict[str, Any]] = []

    if vis["forex"]:
        if not flags["global_open"]:
            fx_status, fx_label, fx_pairs = "CLOSED", "Global FX Closed (Weekend)", []
            fx_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
        elif flags["london_fx"] and flags["ny_fx"]:
            fx_status = "PEAK"
            fx_label = "London + NY Overlap (Peak Liquidity)"
            fx_pairs = ["EUR/USD", "GBP/USD", "USD/CAD"]
            fx_next = f"Overlap ends {_next_local_time_ist(_LONDON, 16, 30, now_utc)}"
        elif flags["london_fx"]:
            fx_status = "LIVE"
            fx_label = "London Session Active"
            fx_pairs = ["EUR/USD", "GBP/USD"]
            fx_next = f"NY overlap {_next_local_time_ist(_NEW_YORK, 8, 0, now_utc)}"
        elif flags["ny_fx"]:
            fx_status = "LIVE"
            fx_label = "New York Session Active"
            fx_pairs = ["EUR/USD", "USD/CAD", "GBP/USD"]
            fx_next = f"NY ends {_next_local_time_ist(_NEW_YORK, 17, 0, now_utc)}"
        elif flags["asian_fx"]:
            fx_status = "OFF_PEAK"
            fx_label = "Asian Session (Lower Volatility)"
            fx_pairs = ["USD/JPY", "AUD/USD"]
            fx_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"
        else:
            fx_status = "OFF_PEAK"
            fx_label = "Global FX Rollover / Transition"
            fx_pairs = ["USD/JPY", "EUR/USD"]
            fx_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"

        inr_note = "INR pairs active (09:00–17:00 IST)" if flags["nse_inr_fx"] else "INR pairs closed (17:00 IST)"
        markets.append({
            "market": "FOREX",
            "label": "Forex",
            "status": fx_status,
            "is_open": flags["global_open"],
            "session_label": fx_label,
            "sub_note": inr_note,
            "best_symbols": fx_pairs,
            "default_timeframes": ["1h", "4h"],
            "next_transition": fx_next,
            "data_source": "Yahoo v8 / Twelve Data (cache-first)",
            "data_delay_note": "Paper-only · zero live broker · free API quota protected",
            "target_tab": "forex",
            "target_url": "/#forex",
        })

    if vis["commodity"]:
        try:
            from agents.data_ingestion.commodity_fetcher import get_mcx_session_status

            mcx = get_mcx_session_status(now_ist)
        except Exception as exc:
            logger.debug("[SessionRadar] MCX status unavailable: %s", exc)
            mcx = {"is_open": False, "label": "MCX Ref Unavailable"}

        if not flags["global_open"]:
            c_status, c_label, c_syms = "CLOSED", "COMEX / LBMA Closed (Weekend)", []
            c_next = _next_local_time_ist(_LONDON, 8, 0, now_utc)
        elif flags["london_fx"] and flags["ny_comex"]:
            c_status = "PEAK"
            c_label = "London + COMEX Overlap (Peak)"
            c_syms = ["GOLD", "SILVER", "CRUDEOIL"]
            c_next = f"Overlap ends {_next_local_time_ist(_LONDON, 16, 30, now_utc)}"
        elif flags["ny_comex"]:
            c_status = "LIVE"
            c_label = "NY / COMEX Session Active"
            c_syms = ["GOLD", "CRUDEOIL", "NATURALGAS"]
            c_next = f"COMEX closes {_next_local_time_ist(_NEW_YORK, 17, 0, now_utc)}"
        elif flags["london_fx"]:
            c_status = "LIVE"
            c_label = "London Bullion Session Active"
            c_syms = ["GOLD", "SILVER", "BRENT"]
            c_next = f"COMEX overlap {_next_local_time_ist(_NEW_YORK, 8, 20, now_utc)}"
        elif mcx.get("is_open"):
            c_status = "LIVE"
            c_label = "MCX Session Active (Ref)"
            c_syms = ["GOLD", "SILVER", "CRUDEOIL"]
            c_next = "MCX closes 23:30 IST (ref)"
        else:
            c_status = "OFF_PEAK"
            c_label = "Asia / Globex Off-Peak"
            c_syms = ["GOLD", "CRUDEOIL"]
            c_next = f"London {_next_local_time_ist(_LONDON, 8, 0, now_utc)}"

        markets.append({
            "market": "COMMODITY",
            "label": "Commodities",
            "status": c_status,
            "is_open": bool(flags["global_open"] or mcx.get("is_open")),
            "session_label": c_label,
            "sub_note": str(mcx.get("label") or "MCX ref hours"),
            "best_symbols": c_syms,
            "default_timeframes": ["1h", "4h"],
            "next_transition": c_next,
            "data_source": "Yahoo COMEX/NYMEX Proxy",
            "data_delay_note": "Delayed ~10–15m proxy · MCX parity excludes duty/GST/basis",
            "target_tab": "commodity",
            "target_url": "/#commodity",
        })

    if vis["crypto"]:
        if flags["london_fx"] and flags["ny_fx"]:
            cr_status = "PEAK"
            cr_label = "24/7 Live · EU+US Overlap Flow"
        else:
            cr_status = "LIVE"
            cr_label = "24/7 Live Spot Structure"
        markets.append({
            "market": "CRYPTO",
            "label": "Crypto",
            "status": cr_status,
            "is_open": True,
            "session_label": cr_label,
            "sub_note": "15m auto OFF · min 30m (maker) · focus 1H / 4H",
            "best_symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
            "default_timeframes": ["30m", "1h", "4h"],
            "next_transition": "Always open (24/7)",
            "data_source": "Binance Spot / MTF Gatekeeper",
            "data_delay_note": "Paper-only · perp/Delta wicks differ",
            "target_tab": "crypto",
            "target_url": "/crypto",
        })

    if vis["nse"]:
        try:
            from agents.execution.market_control import is_nse_activity_window_active

            nse_open, nse_reason = is_nse_activity_window_active(now_ist)
        except Exception as exc:
            logger.debug("[SessionRadar] NSE activity check failed: %s", exc)
            nse_open, nse_reason = False, "Schedule unavailable"

        ist_t = dtime(now_ist.hour, now_ist.minute)
        if nse_open:
            is_peak_nse = _in_range(ist_t, dtime(9, 15), dtime(11, 0)) or _in_range(ist_t, dtime(14, 0), dtime(15, 30))
            n_status = "PEAK" if is_peak_nse else "LIVE"
            n_label = "NSE Open (Peak Opening/Closing Flow)" if is_peak_nse else "NSE Cash Session Live"
            n_next = "Closes 15:30 IST"
        else:
            n_status = "CLOSED"
            n_label = "NSE Closed · EOD Swing View"
            n_next = f"Opens {_next_local_time_ist(_IST, 9, 15, now_utc)}"

        markets.append({
            "market": "NSE",
            "label": "NSE Equities",
            "status": n_status,
            "is_open": bool(nse_open),
            "session_label": n_label,
            "sub_note": str(nse_reason or "09:15–15:30 IST Mon–Fri"),
            "best_symbols": ["NIFTY 50", "BANKNIFTY", "RELIANCE"],
            "default_timeframes": ["1d", "swing"],
            "next_transition": n_next,
            "data_source": "NSE Cached Intelligence",
            "data_delay_note": "Delayed ~15m Yahoo fallback when live feed inactive",
            "target_tab": "overview",
            "target_url": "/#screener",
        })

    for m in markets:
        m["event_risk"] = _match_cached_event_caution(m["market"], now_utc)
    markets.sort(key=lambda m: (_STATUS_RANK.get(m["status"], 9), _MARKET_ORDER.get(m["market"], 9)))
    return {
        "as_of_utc": now_utc.isoformat(),
        "as_of_ist": now_ist.strftime("%d %b %Y, %H:%M IST"),
        "ist_clock": now_ist.strftime("%H:%M IST"),
        "active_focus": vis["active_focus"],
        "visibility": {k: vis[k] for k in ("forex", "commodity", "crypto", "nse")},
        "markets": markets,
    }


def _filter_snapshot_by_visibility(
    snapshot: Dict[str, Any],
    matrix: Dict[str, Any],
) -> Dict[str, Any]:
    """Ensure cached rows for admin-disabled markets disappear immediately."""
    allowed = {m["market"] for m in matrix.get("markets", [])}
    top = [r for r in (snapshot.get("top_setups") or []) if r.get("market") in allowed]
    blocked = [r for r in (snapshot.get("blocked_setups") or []) if r.get("market") in allowed]
    errors = {k: v for k, v in (snapshot.get("errors") or {}).items() if k in allowed}
    mkt_sum = [m for m in (snapshot.get("market_summary") or []) if m.get("market") in allowed]
    posture = "ACTIONABLE" if top else ("STAND_DOWN" if snapshot.get("scanned_at_utc") else "IDLE")
    return {
        **matrix,
        "posture": posture,
        "paper_only": True,
        "scanned_at_utc": snapshot.get("scanned_at_utc"),
        "scanned_at_ist": snapshot.get("scanned_at_ist"),
        "top_setups": top[:MAX_TOP_SETUPS],
        "blocked_setups": blocked[:MAX_BLOCKED_SETUPS],
        "market_summary": mkt_sum,
        "errors": errors,
        "summary": {
            "enabled_markets": len(matrix.get("markets", [])),
            "open_markets": sum(1 for m in matrix.get("markets", []) if m.get("is_open")),
            "actionable_count": len(top[:MAX_TOP_SETUPS]),
            "blocked_count": len(blocked),
        },
        "cooldown_remaining_sec": _cooldown_remaining(),
        "throttled": False,
    }


def _cooldown_remaining() -> int:
    if _LAST_SCAN_MONO <= 0:
        return 0
    rem = COOLDOWN_SEC - (time.monotonic() - _LAST_SCAN_MONO)
    return int(round(rem)) if rem > 0 else 0


def _load_persisted_snapshot() -> Optional[Dict[str, Any]]:
    if _LAST_SNAPSHOT is not None:
        return _LAST_SNAPSHOT
    try:
        from db.runtime_state import get_runtime_state

        snap = get_runtime_state(RADAR_STATE_KEY)
        if isinstance(snap, dict):
            return snap
    except Exception as exc:
        logger.debug("[SessionRadar] runtime_state read skipped: %s", exc)
    return None


def _persist_snapshot(snapshot: Dict[str, Any]) -> None:
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state(RADAR_STATE_KEY, snapshot)
    except Exception as exc:
        logger.warning("[SessionRadar] runtime_state write skipped: %s", exc)


_VALID_MARKET_REGIMES = {
    "TRENDING", "RANGING", "CHOPPY", "HIGH_VOLATILITY", "LOW_VOLATILITY", "BREAKOUT", "EVENT_DRIVEN",
}


def _build_risk_gate_summary(risk_state: Optional[Dict[str, Any]] = None, *, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    rs = risk_state if isinstance(risk_state, dict) else {}
    try:
        max_losses = int(rs.get("max_consecutive_losses") or getattr(settings, "MAX_CONSECUTIVE_LOSSES", 3) or 3)
    except (TypeError, ValueError):
        max_losses = 3
    try:
        engine_consec = int(rs.get("consecutive_losses_today") if rs.get("consecutive_losses_today") is not None else (rs.get("consecutive_losses") or 0))
    except (TypeError, ValueError):
        engine_consec = 0
    if "radar_consecutive_losses" in rs and rs.get("radar_consecutive_losses") is not None:
        try:
            radar_consec = int(rs.get("radar_consecutive_losses") or 0)
        except (TypeError, ValueError):
            radar_consec = 0
    else:
        try:
            from agents.execution.signal_lifecycle import count_today_radar_consecutive_losses

            radar_consec = int(count_today_radar_consecutive_losses(now_utc=now_utc) or 0)
        except Exception:
            radar_consec = 0
    consec = max(engine_consec, radar_consec)
    return {
        "daily_halt_active": consec >= max_losses,
        "consecutive_losses": consec,
        "engine_consecutive_losses": engine_consec,
        "radar_consecutive_losses": radar_consec,
        "max_consecutive_losses": max_losses,
        "circuit_breaker_active": bool(rs.get("circuit_breaker_active")),
        "auto_track_enabled": _is_auto_track_enabled(),
        "resets_at_ist": "00:00 IST",
    }


def build_session_radar_snapshot(
    dt_utc: Optional[datetime] = None,
    *,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Zero-network-cost snapshot for initial dashboard render."""
    matrix = get_session_matrix(
        dt_utc=dt_utc,
        focus_state=focus_state,
        commodity_enabled=commodity_enabled,
    )
    cached = _load_persisted_snapshot() or {}
    out = _filter_snapshot_by_visibility(cached, matrix)
    out["risk_gate"] = _build_risk_gate_summary(_default_risk_state())
    return out


def _rank_score(market_status: str, base_score: float, rr: Optional[float], *, event_caution: bool = False) -> float:
    sess_w = 0.85 if event_caution else {"PEAK": 1.15, "LIVE": 1.0, "OFF_PEAK": 0.75, "CLOSED": 0.5}.get(market_status, 0.5)
    rr_bonus = min(max((rr or 0.0) - 1.5, 0.0), 2.0) * 10.0
    return round(min(100.0, (base_score + rr_bonus) * sess_w), 1)


def _normalize_forex_rows(
    raw_setups: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    *,
    cache_age_min: Optional[float] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    max_stale = max(60.0, 2.0 * float(getattr(settings, "FOREX_CACHE_MINUTES", 30)))
    is_stale = cache_age_min is not None and cache_age_min > max_stale
    ev_caution = ((market_info.get("event_risk") or {}).get("status") == "EVENT_CAUTION")
    age_out = int(round(cache_age_min)) if cache_age_min is not None else None
    for s in raw_setups:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        rr = _safe_float(s.get("rr_ratio"))
        status = str(s.get("status") or "SKIP").upper()
        skip_reason = str(s.get("skip_reason") or "").strip()
        reasons: List[str] = [skip_reason] if skip_reason else []
        if rr is None or rr < MIN_RR_GATE:
            reasons.append(f"R:R {rr if rr is not None else '—'} < {MIN_RR_GATE}x")
        if is_stale:
            reasons.append(f"FX_CACHE_STALE ({age_out}m > {int(max_stale)}m)")
        cost_blocked = any(("COST_R_EXCEEDS_MAX" in r or "Fill R:R" in r) for r in reasons)
        is_approved = (
            status == "QUALIFIED"
            and market_info["is_open"]
            and not is_stale
            and not cost_blocked
            and rr is not None
            and rr >= MIN_RR_GATE
        )
        fresh_lbl = "CLOSED" if not market_info["is_open"] else ("STALE" if is_stale else "CACHED")
        row = {
            "market": "FOREX",
            "symbol": sym,
            "direction": str(s.get("direction") or "—").upper(),
            "timeframe": "4h",
            "entry": _safe_float(s.get("entry") or s.get("entry_price")),
            "sl": _safe_float(s.get("sl") or s.get("stop_loss")),
            "tp1": _safe_float(s.get("tp1") or s.get("take_profit")),
            "tp2": _safe_float(s.get("tp2") or s.get("target_2")),
            "rr": round(rr, 2) if rr is not None else None,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], float(s.get("strength_score") or 50.0), rr, event_caution=ev_caution),
            "reason_codes": [] if is_approved else reasons,
            "cache_age_min": age_out,
            "badges": ["STALE"] if is_stale else (["EVENT"] if ev_caution else []),
            "data_source": "Yahoo v8 / Twelve Data (cached)",
            "freshness": fresh_lbl,
            "session_status": market_info["status"],
            "target_tab": "forex",
            "target_url": "/#forex",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _normalize_mtf_rows(
    market_key: str,
    raw_setups: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    data_source: str,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for s in raw_setups:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        checklist = s.get("checklist") or {}
        rs = checklist.get("risk_summary") or {}
        decision = str(s.get("decision") or "NO_TRADE").upper()
        reasons = [str(r) for r in (checklist.get("blocking_reasons") or []) if r]
        if s.get("status") == "unavailable" and s.get("reason"):
            reasons.insert(0, str(s.get("reason")))
        active = (s.get("ltf_15m") or {}).get("active_setup") or {}
        rr = _safe_float(rs.get("risk_reward") or rs.get("rr_ratio") or active.get("rr"))
        entry = _safe_float(rs.get("entry_price") or active.get("entry") or active.get("z_level") or s.get("ltp") or s.get("ltp_usd"))
        ltp_ref = _safe_float(s.get("ltp") if market_key == "CRYPTO" else s.get("ltp_usd"))
        sl = _safe_float(rs.get("stop_loss") or active.get("sl") or active.get("invalidation"))
        tp1 = _safe_float(rs.get("target_price") or active.get("tp1") or active.get("primary_target"))
        tp2 = _safe_float(rs.get("target_2") or rs.get("tp2") or active.get("tp2") or active.get("secondary_target"))
        raw_dir = str(active.get("direction") or checklist.get("direction") or "—").upper()
        direction = "LONG" if raw_dir in ("LONG", "BULLISH") else ("SHORT" if raw_dir in ("SHORT", "BEARISH") else raw_dir)
        dist_pct = (abs(entry - ltp_ref) / ltp_ref * 100.0) if (entry is not None and ltp_ref is not None and ltp_ref > 0) else None
        far_from_ltp = dist_pct is not None and dist_pct > MAX_ENTRY_DIST_PCT
        if far_from_ltp:
            reasons.insert(0, f"FAR_FROM_LTP ({dist_pct:.1f}% away from LTP {ltp_ref:g} — old pullback OB zone)")
        exec_tf = str(s.get("exec_tf") or "15m").lower()
        is_15m_blocked = any("TIMEFRAME_15M_DISABLED" in r for r in reasons)
        tf_label = "15m/MTF" if (is_15m_blocked or exec_tf == "15m") else exec_tf
        is_approved = (
            decision == "APPROVED_PAPER"
            and market_info["is_open"]
            and not is_15m_blocked
            and not far_from_ltp
            and rr is not None
            and rr >= MIN_RR_GATE
        )
        fresh = str(((s.get("data_quality") or {}).get("freshness")) or ("UNAVAILABLE" if s.get("status") == "unavailable" else "DELAYED")).upper()
        dyn = s.get("dynamic_plan") or rs.get("dynamic_plan") or {}
        tc = dyn.get("trend_context") if isinstance(dyn, dict) else {}
        ec = dyn.get("execution_cost_comparison") if isinstance(dyn, dict) else {}
        tc = tc if isinstance(tc, dict) else {}
        ec = ec if isinstance(ec, dict) else {}
        warns = [str(w) for w in (dyn.get("warnings") or []) if w] if isinstance(dyn, dict) else []
        badges: List[str] = []
        if tc.get("counter_trend_ema50"):
            badges.append("COUNTER_EMA50")
        if tc.get("tp1_crosses_ema50") or tc.get("tp2_crosses_ema50"):
            badges.append("EMA50_BARRIER")
        if any("FEE_SENSITIVE" in w for w in warns):
            badges.append("FEE_SENSITIVE")
        ev_caution = ((market_info.get("event_risk") or {}).get("status") == "EVENT_CAUTION")
        if ev_caution:
            badges.append("EVENT")
        if far_from_ltp:
            badges.append("FAR_OB")
        base_score = 72.0 if is_approved else (40.0 if s.get("status") == "ok" else 10.0)
        row = {
            "market": market_key,
            "symbol": sym,
            "direction": direction if direction in ("LONG", "SHORT") else "WATCH",
            "timeframe": tf_label,
            "entry": entry,
            "ltp_ref": ltp_ref,
            "dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "rr": round(rr, 2) if rr is not None else None,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], base_score, rr, event_caution=ev_caution),
            "reason_codes": reasons[:3] if not is_approved else [],
            "badges": badges,
            "trend_stack": tc.get("trend_stack"),
            "counter_trend_ema50": tc.get("counter_trend_ema50"),
            "taker_net_rr1": ec.get("taker_net_rr1"),
            "maker_net_rr1": ec.get("maker_net_rr1"),
            "data_source": data_source,
            "freshness": fresh,
            "session_status": market_info["status"],
            "target_tab": "crypto" if market_key == "CRYPTO" else "commodity",
            "target_url": "/crypto" if market_key == "CRYPTO" else "/#commodity",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _normalize_nse_rows(
    intel: Dict[str, Any],
    market_info: Dict[str, Any],
    *,
    now_utc: Optional[datetime] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    is_open = bool(market_info["is_open"])
    max_stale = float(getattr(settings, "SESSION_RADAR_NSE_STALE_MINUTES", NSE_STALE_MAX_MIN) or NSE_STALE_MAX_MIN)
    ref_now = _ensure_utc(now_utc)
    raw_ts = intel.get("updated_at") or intel.get("generated_at") or intel.get("timestamp") or intel.get("as_of_utc")
    age_min: Optional[float] = None
    if raw_ts:
        try:
            snap_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if snap_dt.tzinfo is None:
                snap_dt = snap_dt.replace(tzinfo=timezone.utc)
            age_min = (ref_now - snap_dt.astimezone(timezone.utc)).total_seconds() / 60.0
        except (TypeError, ValueError):
            age_min = None
    is_stale = is_open and (age_min is None or age_min > max_stale)
    age_out = int(round(age_min)) if age_min is not None else None
    stale_reason = (
        f"NSE_SNAPSHOT_STALE ({age_out}m > {int(max_stale)}m)"
        if (is_stale and age_out is not None)
        else "NSE_SNAPSHOT_STALE (missing updated_at)"
    )

    for s in (intel.get("top_setups") or [])[:5]:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            continue
        rr = _safe_float(s.get("rr_ratio") or s.get("risk_reward") or s.get("rr"))
        score = float(s.get("composite_score") or s.get("confluence_score") or s.get("rank_score") or 60.0)
        is_approved = is_open and (not is_stale) and rr is not None and rr >= MIN_RR_GATE
        if is_approved:
            reasons: List[str] = []
        elif not is_open:
            reasons = ["NSE_CLOSED_EOD_ONLY"]
        elif is_stale:
            reasons = [stale_reason]
        else:
            reasons = [f"R:R {rr if rr is not None else '—'} < {MIN_RR_GATE}x"]
        row = {
            "market": "NSE",
            "symbol": sym,
            "direction": str(s.get("direction") or s.get("signal") or "LONG").upper(),
            "timeframe": "1d/swing",
            "entry": _safe_float(s.get("entry") or s.get("entry_price") or s.get("price")),
            "sl": _safe_float(s.get("sl") or s.get("stop_loss")),
            "tp1": _safe_float(s.get("tp1") or s.get("target") or s.get("target_price")),
            "tp2": _safe_float(s.get("tp2") or s.get("target_2")),
            "rr": round(rr, 2) if rr is not None else None,
            "verdict": "APPROVED_PAPER" if is_approved else "NO_TRADE",
            "score": _rank_score(market_info["status"], score, rr),
            "reason_codes": reasons,
            "cache_age_min": age_out,
            "badges": ["STALE"] if is_stale else [],
            "data_source": "NSE Cached Intelligence",
            "freshness": ("STALE" if is_stale else "LIVE") if is_open else "EOD_CLOSED",
            "session_status": market_info["status"],
            "target_tab": "overview",
            "target_url": "/#screener",
        }
        if is_approved:
            top.append(row)
        else:
            blocked.append(row)
    return top, blocked


def _default_forex_provider_with_meta() -> tuple[List[Dict[str, Any]], Optional[float]]:
    from agents.market_intelligence.forex_scanner import _scan_cache, scan_all_forex

    cache_min = float(getattr(settings, "FOREX_CACHE_MINUTES", 30))
    fetched_at = float(_scan_cache.get("fetched_at") or 0.0)
    age_min = (time.time() - fetched_at) / 60.0 if fetched_at > 0 else 1e9

    if _scan_cache.get("setups") and age_min < cache_min:
        return [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in _scan_cache["setups"]], age_min

    stale_db_rows: List[Dict[str, Any]] = []
    stale_db_age: Optional[float] = None
    try:
        from db.runtime_state import get_runtime_state

        db_fx = get_runtime_state("latest_forex_scan:v1")
        if isinstance(db_fx, dict) and isinstance(db_fx.get("setups"), list) and db_fx["setups"]:
            rows = [dict(r) for r in db_fx["setups"]]
            upd_raw = str(db_fx.get("updated_at") or "").replace("Z", "+00:00")
            upd_age_min = 1e9
            if upd_raw:
                try:
                    upd_dt = datetime.fromisoformat(upd_raw)
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                    upd_age_min = (datetime.now(timezone.utc) - upd_dt).total_seconds() / 60.0
                except ValueError:
                    upd_age_min = 1e9
            if upd_age_min < cache_min:
                return rows, upd_age_min
            stale_db_rows = rows
            stale_db_age = upd_age_min if upd_age_min < 1e8 else None
            logger.info("[SessionRadar] latest_forex_scan:v1 stale (age=%.1fm >= %.1fm); refreshing cache-first", upd_age_min, cache_min)
    except Exception as exc:
        logger.debug("[SessionRadar] latest_forex_scan read skipped: %s", exc)

    # Bounded cache-first fallback: never passes force_refresh=True
    setups = scan_all_forex(force_refresh=False)
    if setups:
        new_fetched = float(_scan_cache.get("fetched_at") or 0.0)
        new_age = ((time.time() - new_fetched) / 60.0) if new_fetched > 0 else stale_db_age
        return [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in setups], new_age
    return stale_db_rows, stale_db_age


def _default_forex_provider() -> List[Dict[str, Any]]:
    rows, _ = _default_forex_provider_with_meta()
    return rows


def _default_risk_state() -> Dict[str, Any]:
    try:
        from api.routers.checklist import _hydrate_engine_risk_state

        return _hydrate_engine_risk_state({})
    except Exception:
        return {}


def _default_crypto_provider(
    risk_state: Dict[str, Any],
    *,
    exec_tf: str = "1h",
    symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from agents.market_intelligence.crypto_mtf_scanner import scan_crypto_mtf_setups

    return scan_crypto_mtf_setups(
        symbols or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT"],
        mode="spot",
        exec_tf=exec_tf,
        risk_state=risk_state,
        force_refresh=False,
    )


def _default_commodity_provider(
    risk_state: Dict[str, Any],
    *,
    exec_tf: str = "1h",
    symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from agents.market_intelligence.commodity_scanner import scan_commodity_mtf_setups

    return scan_commodity_mtf_setups(
        symbols or ["GOLD", "SILVER", "CRUDEOIL", "BRENT", "NATURALGAS", "COPPER"],
        exec_tf=exec_tf,
        force_refresh=False,
        risk_state=risk_state,
    )


def _short_blocker_text(reason: str) -> str:
    txt = str(reason or "").strip()
    for prefix in ("Step 5 (Risk, R:R & Costs): ", "Step 2 (HTF Structure (1D / 4H)): ", "MTF Discipline Gate: ", "SKIP — "):
        if txt.startswith(prefix):
            txt = txt[len(prefix):]
    return txt[:56]


def _pick_4h_fallback_symbols(raw_setups: List[Dict[str, Any]]) -> List[str]:
    """Select up to MAX_4H_FALLBACK_PER_MARKET non-approved 1h symbols eligible for 4h retry."""
    out: List[str] = []
    for s in raw_setups:
        if len(out) >= MAX_4H_FALLBACK_PER_MARKET:
            break
        if str(s.get("status") or "").lower() != "ok":
            continue
        if str(s.get("decision") or "").upper() == "APPROVED_PAPER":
            continue
        reasons = " ".join(str(r) for r in ((s.get("checklist") or {}).get("blocking_reasons") or []))
        if "EVENT_BLACKOUT" in reasons or "MTF_HARD_CONFLICT" in reasons or "CIRCUIT_BREAKER" in reasons:
            continue
        sym = str(s.get("symbol") or "").upper()
        if sym and sym not in out:
            out.append(sym)
    return out


def _apply_4h_fallback(
    market_key: str,
    raw_1h: List[Dict[str, Any]],
    t_1h: List[Dict[str, Any]],
    b_1h: List[Dict[str, Any]],
    market_info: Dict[str, Any],
    data_source: str,
    fallback_fn: Callable[[List[str]], Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    retry_syms = _pick_4h_fallback_symbols(raw_1h)
    if not retry_syms:
        return t_1h, b_1h
    try:
        res_4h = fallback_fn(retry_syms)
        raw_4h = list((res_4h or {}).get("setups") or [])
        t_4h, b_4h = _normalize_mtf_rows(market_key, raw_4h, market_info, data_source)
    except Exception as exc:
        logger.debug("[SessionRadar] %s 4h fallback skipped: %s", market_key, exc)
        return t_1h, b_1h

    approved_by_sym = {r["symbol"]: r for r in t_4h}
    blocked_4h_by_sym = {r["symbol"]: r for r in b_4h}
    new_top = list(t_1h)
    new_blocked: List[Dict[str, Any]] = []
    for row in b_1h:
        sym = row["symbol"]
        if sym in approved_by_sym:
            new_top.append(approved_by_sym[sym])
            continue
        alt = blocked_4h_by_sym.get(sym)
        if alt is not None and float(alt.get("score") or 0.0) > float(row.get("score") or 0.0):
            new_blocked.append(alt)
        else:
            new_blocked.append(row)
    return new_top, new_blocked


def _summarize_market(
    m_info: Dict[str, Any],
    t_rows: List[Dict[str, Any]],
    b_rows: List[Dict[str, Any]],
    err: Optional[str] = None,
) -> Dict[str, Any]:
    top_blocker = ""
    if not t_rows and b_rows:
        best_b = sorted(b_rows, key=lambda r: (1 if r.get("direction") in ("LONG", "SHORT") else 0, float(r.get("score") or 0.0)), reverse=True)[0]
        reasons = best_b.get("reason_codes") or []
        short_r = _short_blocker_text(reasons[0]) if reasons else "filtered"
        top_blocker = f"{best_b['symbol']}: {short_r}"
    return {
        "market": m_info["market"],
        "label": m_info.get("label") or m_info["market"],
        "scanned": len(t_rows) + len(b_rows),
        "approved": len(t_rows),
        "blocked": len(b_rows),
        "top_blocker": top_blocker,
        "error": err or "",
    }


def _default_nse_provider(is_open: bool = False) -> Dict[str, Any]:
    """Prefer cached DB snapshot to protect Render Free 512MB RAM; skip heavy compute when closed."""
    try:
        from db.runtime_state import get_runtime_state

        cached = get_runtime_state("latest_overview_intelligence:v1")
        if isinstance(cached, dict) and (cached.get("top_setups") or not is_open):
            return cached
    except Exception as exc:
        logger.debug("[SessionRadar] cached overview read skipped: %s", exc)
    if not is_open:
        return {"top_setups": []}
    from api import service as svc

    return svc._compute_overview_intelligence(False)


def run_session_radar_scan(
    *,
    dt_utc: Optional[datetime] = None,
    focus_state: Optional[Dict[str, Any]] = None,
    commodity_enabled: Optional[bool] = None,
    forex_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    crypto_provider: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    crypto_4h_provider: Optional[Callable[[List[str], Dict[str, Any]], Dict[str, Any]]] = None,
    commodity_provider: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    commodity_4h_provider: Optional[Callable[[List[str], Dict[str, Any]], Dict[str, Any]]] = None,
    nse_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    risk_state_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ignore_cooldown: bool = False,
) -> Dict[str, Any]:
    """
    Sequentially scan enabled, open markets with a 60s per-process cooldown.
    Stays inside Render Free 512MB RAM and Twelve Data daily quota.
    """
    global _LAST_SCAN_MONO, _LAST_SNAPSHOT
    now_utc = _ensure_utc(dt_utc)
    matrix = get_session_matrix(
        dt_utc=now_utc,
        focus_state=focus_state,
        commodity_enabled=commodity_enabled,
    )

    with _SCAN_LOCK:
        rem = 0 if ignore_cooldown else _cooldown_remaining()
        if rem > 0 and _LAST_SNAPSHOT is not None:
            out = _filter_snapshot_by_visibility(_LAST_SNAPSHOT, matrix)
            out["throttled"] = True
            out["cooldown_remaining_sec"] = rem
            return out

        risk_state = (risk_state_provider or _default_risk_state)()
        top: List[Dict[str, Any]] = []
        blocked: List[Dict[str, Any]] = []
        market_summary: List[Dict[str, Any]] = []
        errors: Dict[str, str] = {}

        for m in matrix["markets"]:
            mkey = m["market"]
            try:
                if mkey == "FOREX":
                    if not m["is_open"]:
                        market_summary.append(_summarize_market(m, [], []))
                        continue
                    if forex_provider is not None:
                        fx_rows, fx_age = forex_provider(), None
                    else:
                        fx_rows, fx_age = _default_forex_provider_with_meta()
                    t, b = _normalize_forex_rows(fx_rows, m, cache_age_min=fx_age)
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "COMMODITY":
                    if not m["is_open"]:
                        market_summary.append(_summarize_market(m, [], []))
                        continue
                    c_res = (commodity_provider or _default_commodity_provider)(risk_state)
                    raw_c = list((c_res or {}).get("setups") or [])
                    t, b = _normalize_mtf_rows("COMMODITY", raw_c, m, "Yahoo COMEX/NYMEX Proxy")
                    if commodity_4h_provider is not None:
                        t, b = _apply_4h_fallback("COMMODITY", raw_c, t, b, m, "Yahoo COMEX/NYMEX Proxy", lambda syms: commodity_4h_provider(syms, risk_state))
                    elif commodity_provider is None:
                        t, b = _apply_4h_fallback("COMMODITY", raw_c, t, b, m, "Yahoo COMEX/NYMEX Proxy", lambda syms: _default_commodity_provider(risk_state, exec_tf="4h", symbols=syms))
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "CRYPTO":
                    cr_res = (crypto_provider or _default_crypto_provider)(risk_state)
                    raw_cr = list((cr_res or {}).get("setups") or [])
                    t, b = _normalize_mtf_rows("CRYPTO", raw_cr, m, "Binance Spot / MTF Gatekeeper")
                    if crypto_4h_provider is not None:
                        t, b = _apply_4h_fallback("CRYPTO", raw_cr, t, b, m, "Binance Spot / MTF Gatekeeper", lambda syms: crypto_4h_provider(syms, risk_state))
                    elif crypto_provider is None:
                        t, b = _apply_4h_fallback("CRYPTO", raw_cr, t, b, m, "Binance Spot / MTF Gatekeeper", lambda syms: _default_crypto_provider(risk_state, exec_tf="4h", symbols=syms))
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
                elif mkey == "NSE":
                    # Only runs when NSE is enabled (already omitted from matrix when disabled)
                    nse_res = nse_provider() if nse_provider is not None else _default_nse_provider(is_open=bool(m["is_open"]))
                    t, b = _normalize_nse_rows(dict(nse_res or {}), m, now_utc=now_utc)
                    top.extend(t)
                    blocked.extend(b)
                    market_summary.append(_summarize_market(m, t, b))
            except Exception as exc:
                msg = str(exc)[:180]
                if "451" in msg:
                    msg = f"UNAVAILABLE_REGION_451: {msg}"
                logger.warning("[SessionRadar] %s scan degraded: %s", mkey, msg)
                errors[mkey] = msg
                market_summary.append(_summarize_market(m, [], [], err=msg))

        top.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        blocked.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        balanced_blocked: List[Dict[str, Any]] = []
        per_mkt_cnt: Dict[str, int] = {}
        for row in blocked:
            mk = str(row.get("market") or "")
            if per_mkt_cnt.get(mk, 0) >= MAX_BLOCKED_PER_MARKET:
                continue
            per_mkt_cnt[mk] = per_mkt_cnt.get(mk, 0) + 1
            balanced_blocked.append(row)
            if len(balanced_blocked) >= MAX_BLOCKED_SETUPS:
                break

        now_ist = now_utc.astimezone(_IST)
        snapshot = {
            "scanned_at_utc": now_utc.isoformat(),
            "scanned_at_ist": now_ist.strftime("%d %b, %H:%M IST"),
            "top_setups": top[:MAX_TOP_SETUPS],
            "blocked_setups": balanced_blocked,
            "market_summary": market_summary,
            "errors": errors,
            "risk_gate": _build_risk_gate_summary(risk_state, now_utc=now_utc),
        }
        _LAST_SNAPSHOT = snapshot
        _LAST_SCAN_MONO = time.monotonic()

    _persist_snapshot(snapshot)
    out = _filter_snapshot_by_visibility(snapshot, matrix)
    out["risk_gate"] = snapshot["risk_gate"]
    out["cooldown_remaining_sec"] = int(COOLDOWN_SEC) if not ignore_cooldown else 0
    return out


def _is_auto_track_enabled(override: Optional[bool] = None) -> bool:
    if override is not None:
        return bool(override)
    import os

    return os.getenv("SESSION_RADAR_AUTO_TRACK", "true").strip().lower() not in {"0", "false", "no", "off"}


def dispatch_session_radar_side_effects(
    snapshot: Dict[str, Any],
    *,
    auto_track: Optional[bool] = None,
    send_telegram: bool = True,
    dedup_minutes: Optional[int] = None,
    max_open_global: Optional[int] = None,
    max_open_per_market_dir: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Dispatch APPROVED_PAPER Session Radar setups to Telegram and optional paper lifecycle tracking.

    Strictly skips when snapshot is throttled, market is admin-disabled, open cap (default 5)
    is reached, or matching (market, symbol, direction) is already open.
    """
    result: Dict[str, Any] = {
        "sent": 0,
        "skipped_dedup": 0,
        "auto_tracked": 0,
        "skipped_track": [],
        "errors": [],
        "tracked_ids": {},
    }
    if not isinstance(snapshot, dict) or snapshot.get("throttled"):
        result["skipped_reason"] = "throttled_or_empty"
        return result

    def _maybe_send_halt_notice() -> None:
        rg = snapshot.get("risk_gate") or {}
        if not (send_telegram and rg.get("daily_halt_active")):
            return
        halted_cands = [
            b for b in (snapshot.get("blocked_setups") or [])
            if isinstance(b, dict)
            and any("daily halt active" in str(rc).lower() for rc in (b.get("reason_codes") or []))
            and (_safe_float(b.get("rr")) or 0.0) >= MIN_RR_GATE
        ]
        if not halted_cands:
            return
        try:
            from agents.notifications.telegram_alerts import send_session_radar_halt_notice

            date_key = datetime.now(_IST).strftime("%Y-%m-%d")
            hn = send_session_radar_halt_notice(
                halted_cands,
                consecutive_losses=int(rg.get("consecutive_losses") or 0),
                max_consecutive_losses=int(rg.get("max_consecutive_losses") or 3),
                date_ist_key=date_key,
            )
            result["halt_notice_sent"] = bool(hn.get("sent"))
        except Exception as h_exc:
            result["errors"].append(f"halt_notice: {str(h_exc)[:120]}")

    top_setups = [dict(r) for r in (snapshot.get("top_setups") or []) if isinstance(r, dict)]
    if not top_setups:
        _maybe_send_halt_notice()
        return result

    import os
    from agents.execution.market_control import is_market_enabled

    eligible: List[Dict[str, Any]] = []
    scanned_at_utc = snapshot.get("scanned_at_utc")
    for row in top_setups:
        if str(row.get("verdict") or "").upper() != "APPROVED_PAPER":
            continue
        if str(row.get("freshness") or "").upper() == "STALE":
            continue
        mkey = str(row.get("market") or "").upper()
        try:
            if not is_market_enabled(mkey):
                continue
        except Exception:
            continue
        if scanned_at_utc and not row.get("scanned_at_utc"):
            row["scanned_at_utc"] = scanned_at_utc
        eligible.append(row)

    if not eligible:
        _maybe_send_halt_notice()
        return result

    tracked_ids: Dict[str, str] = {}
    rg_live = snapshot.get("risk_gate") if isinstance(snapshot.get("risk_gate"), dict) else {}
    halt_active = bool(rg_live.get("daily_halt_active")) or bool(rg_live.get("circuit_breaker_active"))
    if not halt_active:
        try:
            from agents.execution.signal_lifecycle import count_today_radar_consecutive_losses

            max_l = int(rg_live.get("max_consecutive_losses") or getattr(settings, "MAX_CONSECUTIVE_LOSSES", 3) or 3)
            rc = int(count_today_radar_consecutive_losses() or 0)
            if rc >= max_l:
                halt_active = True
                rg_live = dict(rg_live)
                rg_live["daily_halt_active"] = True
                rg_live["consecutive_losses"] = max(int(rg_live.get("consecutive_losses") or 0), rc)
                rg_live["max_consecutive_losses"] = max_l
        except Exception:
            pass
    if halt_active:
        result["skipped_track"].append("daily_halt_or_circuit_breaker")
        if send_telegram and rg_live.get("daily_halt_active"):
            try:
                from agents.notifications.telegram_alerts import send_session_radar_halt_notice

                date_key = datetime.now(_IST).strftime("%Y-%m-%d")
                hn = send_session_radar_halt_notice(
                    eligible,
                    consecutive_losses=int(rg_live.get("consecutive_losses") or 0),
                    max_consecutive_losses=int(rg_live.get("max_consecutive_losses") or 3),
                    date_ist_key=date_key,
                )
                result["halt_notice_sent"] = bool(hn.get("sent"))
            except Exception as h_exc:
                result["errors"].append(f"halt_notice: {str(h_exc)[:120]}")
    elif _is_auto_track_enabled(auto_track):
        try:
            from agents.execution.signal_lifecycle import (
                compute_pending_expiry_iso,
                list_paper_alerts,
                track_paper_signal,
            )

            cap = max(1, int(max_open_global if max_open_global is not None else os.getenv("PAPER_MAX_OPEN_GLOBAL", "5")))
            dir_cap = max(
                1,
                int(
                    max_open_per_market_dir
                    if max_open_per_market_dir is not None
                    else getattr(settings, "SESSION_RADAR_MAX_OPEN_PER_MARKET_DIR", 2)
                ),
            )
            open_rows = [
                a for a in (list_paper_alerts(limit=50).get("alerts") or [])
                if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT")
            ]
            open_count = len(open_rows)
            open_keys = {
                (
                    str(a.get("market") or "").upper(),
                    str(a.get("symbol") or "").upper(),
                    str(a.get("direction") or "").upper(),
                )
                for a in open_rows
            }
            radar_dir_counts: Dict[tuple[str, str], int] = {}
            for a in open_rows:
                if str(a.get("strategy_variant") or "").strip().upper() != "SESSION_RADAR":
                    continue
                dk = (str(a.get("market") or "").upper(), str(a.get("direction") or "").upper())
                radar_dir_counts[dk] = radar_dir_counts.get(dk, 0) + 1
            for row in eligible:
                mkey = str(row.get("market") or "").upper()
                sym = str(row.get("symbol") or "").upper()
                direction = str(row.get("direction") or "").upper()
                if direction not in ("LONG", "SHORT"):
                    continue
                key = (mkey, sym, direction)
                if key in open_keys:
                    result["skipped_track"].append(f"{sym}:already_open")
                    continue
                if open_count >= cap:
                    result["skipped_track"].append(f"{sym}:max_open_cap({cap})")
                    continue
                dk = (mkey, direction)
                if radar_dir_counts.get(dk, 0) >= dir_cap:
                    result["skipped_track"].append(f"{sym}:max_radar_dir_cap({mkey}:{direction}:{dir_cap})")
                    continue
                entry_v = _safe_float(row.get("entry"))
                sl_v = _safe_float(row.get("sl"))
                tp1_v = _safe_float(row.get("tp1"))
                if entry_v is None or sl_v is None or tp1_v is None:
                    result["skipped_track"].append(f"{sym}:missing_levels")
                    continue
                tf_raw = str(row.get("timeframe") or "1h").lower().split("/")[0]
                if tf_raw not in ("15m", "30m", "1h", "4h", "1d"):
                    tf_raw = "1h"
                raw_reg = str(row.get("regime") or "").strip().upper()
                clean_reg = raw_reg if raw_reg in _VALID_MARKET_REGIMES else "UNKNOWN"
                payload: Dict[str, Any] = {
                    "symbol": sym,
                    "market": mkey,
                    "direction": direction,
                    "timeframe": tf_raw,
                    "entry": entry_v,
                    "sl": sl_v,
                    "tp1": tp1_v,
                    "strategy_variant": "SESSION_RADAR",
                    "regime_at_entry": clean_reg,
                    "session_status": str(row.get("session_status") or "UNKNOWN"),
                    "expires_at": compute_pending_expiry_iso(scanned_at_utc, tf_raw),
                }
                tp2_v = _safe_float(row.get("tp2"))
                if tp2_v is not None and tp2_v > 0:
                    payload["tp2"] = tp2_v
                ltp_ref = _safe_float(row.get("ltp_ref"))
                if ltp_ref is not None and ltp_ref > 0:
                    payload["current_price"] = ltp_ref
                try:
                    alert = track_paper_signal(payload)
                    aid = str(alert.get("id") or "")
                    if aid:
                        tracked_ids[f"{mkey}:{sym}:{direction}"] = aid
                    open_keys.add(key)
                    radar_dir_counts[dk] = radar_dir_counts.get(dk, 0) + 1
                    open_count += 1
                    result["auto_tracked"] += 1
                except ValueError as val_exc:
                    result["skipped_track"].append(f"{sym}:{str(val_exc)[:80]}")
        except Exception as tr_exc:
            result["errors"].append(f"auto_track: {str(tr_exc)[:120]}")
            logger.warning("[SessionRadar] Auto-track batch error: %s", tr_exc)

    result["tracked_ids"] = tracked_ids
    if send_telegram and not halt_active:
        try:
            from agents.notifications.telegram_alerts import send_session_radar_batch

            dd_min = int(dedup_minutes if dedup_minutes is not None else os.getenv("SESSION_RADAR_TG_DEDUP_MINUTES", "180"))
            tg_res = send_session_radar_batch(eligible, dedup_minutes=dd_min, tracked_ids=tracked_ids)
            result["sent"] = int(tg_res.get("sent") or 0)
            result["skipped_dedup"] = int(tg_res.get("skipped_dedup") or 0)
            if tg_res.get("errors"):
                result["errors"].extend(tg_res["errors"])
        except Exception as tg_exc:
            result["errors"].append(f"telegram: {str(tg_exc)[:120]}")
            logger.warning("[SessionRadar] Telegram dispatch error: %s", tg_exc)

    return result
