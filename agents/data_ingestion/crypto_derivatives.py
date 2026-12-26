"""
Keyless Binance USD-M Futures Public Context (Funding Rate + Open Interest + Basis).

Zero-cost, read-only market intelligence enrichment for Crypto Spot/Perp analysis:
  - Uses `/fapi/v1/premiumIndex` and `/fapi/v1/openInterest` via `binance_http`
    (respects geo-block cooldown when deployed on US-egress servers like Render).
  - Never fabricates funding rate, OI, or basis: returns `status="unavailable"`
    and `oi_mode="PRICE_VOLUME_ONLY"` when upstream is blocked or unreachable.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from agents.data_ingestion.binance_http import fetch_binance_futures_json

logger = logging.getLogger(__name__)
_SYM_RE = re.compile(r"^[A-Z0-9]{4,16}$")
_CACHE_LOCK = threading.Lock()
_CACHE: "OrderedDict[str, tuple[float, Dict[str, Any]]]" = OrderedDict()
_CACHE_MAX = 40
_DEFAULT_TTL_SEC = 120.0
_EXTREME_FUNDING_ABS = 0.0005  # 0.05% per 8h interval


def normalize_perp_symbol(symbol: str) -> str:
    """Normalize BTC, BTC/USDT, or BTC-USDT into Binance USD-M ticker BTCUSDT."""
    raw = str(symbol or "").strip().upper().replace("/", "").replace("-", "").replace("_", "")
    if not raw:
        return ""
    if raw.endswith("USDT") or raw.endswith("FDUSD"):
        return raw if _SYM_RE.match(raw) else ""
    candidate = f"{raw}USDT"
    return candidate if _SYM_RE.match(candidate) else ""


def classify_funding_signal(funding_rate: Optional[float]) -> str:
    """Classify crowding risk from 8h perpetual funding rate."""
    if funding_rate is None:
        return "UNAVAILABLE"
    if funding_rate >= _EXTREME_FUNDING_ABS:
        return "LONG_CROWDED_VETO"
    if funding_rate <= -_EXTREME_FUNDING_ABS:
        return "SHORT_CROWDED_SQUEEZE_WATCH"
    return "NEUTRAL"


def classify_basis_divergence(basis_pct: Optional[float]) -> str:
    """Classify spot-vs-perp divergence from mark/index basis percent."""
    if basis_pct is None:
        return "UNAVAILABLE"
    if basis_pct >= 0.25:
        return "PERP_PREMIUM_EXTREME"
    if basis_pct <= -0.25:
        return "PERP_DISCOUNT_EXTREME"
    return "ALIGNED"


def reset_crypto_derivatives_cache() -> None:
    """Clear in-memory derivatives cache (for unit tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _unavailable_payload(symbol: str, reason: str) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "status": "unavailable",
        "oi_mode": "PRICE_VOLUME_ONLY",
        "source": "binance_fapi_public",
        "reason": reason,
        "funding_rate": None,
        "funding_rate_pct": None,
        "funding_annualized_pct": None,
        "funding_signal": "UNAVAILABLE",
        "next_funding_time_ms": None,
        "mark_price": None,
        "index_price": None,
        "basis_pct": None,
        "basis_divergence": "UNAVAILABLE",
        "open_interest_base": None,
        "open_interest_usd": None,
        "oi_change_pct": None,
        "oi_trend": "UNAVAILABLE",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _safe_float(val: Any) -> Optional[float]:
    try:
        if val is None or val == "":
            return None
        f = float(val)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def fetch_crypto_derivatives_snapshot(
    symbol: str,
    *,
    ttl_sec: float = _DEFAULT_TTL_SEC,
    force_refresh: bool = False,
    fetcher: Optional[Callable[[str, float], Any]] = None,
) -> Dict[str, Any]:
    """
    Fetch keyless funding rate, mark/index basis, and open interest for a USDT perp.
    Returns honest `status="unavailable"` (`oi_mode="PRICE_VOLUME_ONLY"`) on failure.
    """
    perp = normalize_perp_symbol(symbol)
    if not perp:
        return _unavailable_payload(str(symbol or "").upper(), "INVALID_SYMBOL")

    now_mono = time.monotonic()
    if not force_refresh and fetcher is None:
        with _CACHE_LOCK:
            hit = _CACHE.get(perp)
            if hit and (now_mono - hit[0]) < ttl_sec:
                _CACHE.move_to_end(perp)
                return dict(hit[1])

    prem = fetch_binance_futures_json(
        f"/fapi/v1/premiumIndex?symbol={perp}",
        timeout=6.0,
        fetcher=fetcher,
        log=logger,
        context_label="funding",
    )
    oi = fetch_binance_futures_json(
        f"/fapi/v1/openInterest?symbol={perp}",
        timeout=6.0,
        fetcher=fetcher,
        log=logger,
        context_label="open_interest",
    )

    if not isinstance(prem, dict) and not isinstance(oi, dict):
        return _unavailable_payload(perp, "UPSTREAM_UNAVAILABLE_OR_GEO_BLOCKED")

    funding_rate = _safe_float(prem.get("lastFundingRate")) if isinstance(prem, dict) else None
    mark_price = _safe_float(prem.get("markPrice")) if isinstance(prem, dict) else None
    index_price = _safe_float(prem.get("indexPrice")) if isinstance(prem, dict) else None
    next_funding_ms = prem.get("nextFundingTime") if isinstance(prem, dict) else None
    oi_base = _safe_float(oi.get("openInterest")) if isinstance(oi, dict) else None

    basis_pct = None
    if mark_price is not None and index_price is not None and index_price > 0:
        basis_pct = round(((mark_price - index_price) / index_price) * 100.0, 4)

    oi_usd = None
    if oi_base is not None and mark_price is not None and mark_price > 0:
        oi_usd = round(oi_base * mark_price, 2)

    funding_rate_pct = round(funding_rate * 100.0, 5) if funding_rate is not None else None
    funding_ann_pct = round(funding_rate * 3.0 * 365.0 * 100.0, 2) if funding_rate is not None else None
    has_oi = oi_base is not None
    has_funding = funding_rate is not None
    status = "live" if (has_oi and has_funding) else "partial"

    prev_oi_base: Optional[float] = None
    with _CACHE_LOCK:
        prev_hit = _CACHE.get(perp)
        if prev_hit and isinstance(prev_hit[1], dict):
            prev_oi_base = _safe_float(prev_hit[1].get("open_interest_base"))

    oi_change_pct: Optional[float] = None
    oi_trend = "UNAVAILABLE"
    if oi_base is not None and prev_oi_base is not None and prev_oi_base > 0:
        oi_change_pct = round(((oi_base - prev_oi_base) / prev_oi_base) * 100.0, 3)
        oi_trend = "RISING" if oi_change_pct > 0.2 else ("FALLING" if oi_change_pct < -0.2 else "FLAT")

    payload: Dict[str, Any] = {
        "symbol": perp,
        "status": status,
        "oi_mode": "LIVE_OI" if has_oi else "PRICE_VOLUME_ONLY",
        "source": "binance_fapi_public",
        "reason": None if status == "live" else "PARTIAL_UPSTREAM_DATA",
        "funding_rate": funding_rate,
        "funding_rate_pct": funding_rate_pct,
        "funding_annualized_pct": funding_ann_pct,
        "funding_signal": classify_funding_signal(funding_rate),
        "next_funding_time_ms": int(next_funding_ms) if isinstance(next_funding_ms, (int, float)) else None,
        "mark_price": round(mark_price, 6) if mark_price is not None else None,
        "index_price": round(index_price, 6) if index_price is not None else None,
        "basis_pct": basis_pct,
        "basis_divergence": classify_basis_divergence(basis_pct),
        "open_interest_base": round(oi_base, 4) if oi_base is not None else None,
        "open_interest_usd": oi_usd,
        "oi_change_pct": oi_change_pct,
        "oi_trend": oi_trend,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    if fetcher is None:
        with _CACHE_LOCK:
            _CACHE[perp] = (now_mono, payload)
            _CACHE.move_to_end(perp)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)

    return dict(payload)
