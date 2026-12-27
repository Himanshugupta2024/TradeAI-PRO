"""
Keyless Single-Exchange Crypto Orderflow / CVD Aggregator (Binance Public).

Lightweight, Render-Free-safe alternative to multi-exchange liquidation heatmaps:
  - Uses Binance public `aggTrades` (`limit=200` on Spot + USD-M Perp) via
    `binance_http` (auto mirror + HTTP 451 geo-block cooldown).
  - Computes Spot & Perp Buy/Sell Delta, bucketed Cumulative Volume Delta (CVD),
    Spot-vs-Perp Delta Divergence, and a compact recent aggressive trades tape.
  - Never fabricates flow when upstream is blocked or unavailable.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from agents.data_ingestion.binance_http import (
    fetch_binance_futures_json,
    fetch_binance_spot_json,
)
from agents.data_ingestion.crypto_derivatives import normalize_perp_symbol

logger = logging.getLogger(__name__)
_CACHE_LOCK = threading.Lock()
_CACHE: "OrderedDict[str, tuple[float, Dict[str, Any]]]" = OrderedDict()
_CACHE_MAX = 24
_TTL_SEC = 15.0


def reset_crypto_orderflow_cache() -> None:
    """Clear in-memory orderflow cache (for unit tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _aggregate_agg_trades(raw_trades: Any, *, num_buckets: int = 20) -> Optional[Dict[str, Any]]:
    """
    Parse Binance aggTrades list (`p`=price, `q`=qty, `m`=isBuyerMaker, `T`=ts_ms).
    In Binance aggTrades: `m == True` => seller was aggressor (market SELL);
                          `m == False` => buyer was aggressor (market BUY).
    """
    if not isinstance(raw_trades, list) or not raw_trades:
        return None

    parsed: List[Dict[str, Any]] = []
    buy_usd = 0.0
    sell_usd = 0.0
    for t in raw_trades:
        if not isinstance(t, dict):
            continue
        try:
            px = float(t["p"])
            qty = float(t["q"])
            ts_ms = int(t["T"])
            is_sell = bool(t.get("m", False))
        except (KeyError, TypeError, ValueError):
            continue
        usd = px * qty
        if is_sell:
            sell_usd += usd
        else:
            buy_usd += usd
        parsed.append({
            "price": round(px, 4),
            "qty": round(qty, 6),
            "usd_val": round(usd, 2),
            "side": "SELL" if is_sell else "BUY",
            "ts_ms": ts_ms,
        })

    if not parsed:
        return None

    parsed.sort(key=lambda x: x["ts_ms"])
    n_b = max(4, min(num_buckets, len(parsed)))
    chunk = max(1, len(parsed) // n_b)
    cvd = 0.0
    series: List[Dict[str, Any]] = []
    for i in range(0, len(parsed), chunk):
        grp = parsed[i : i + chunk]
        delta = sum(x["usd_val"] if x["side"] == "BUY" else -x["usd_val"] for x in grp)
        cvd += delta
        series.append({
            "ts_ms": grp[-1]["ts_ms"],
            "delta_usd": round(delta, 2),
            "cvd_usd": round(cvd, 2),
        })

    net_delta = buy_usd - sell_usd
    tape = list(reversed(parsed[-15:]))
    return {
        "trade_count": len(parsed),
        "buy_usd": round(buy_usd, 2),
        "sell_usd": round(sell_usd, 2),
        "net_delta_usd": round(net_delta, 2),
        "cvd_series": series,
        "tape": tape,
    }


def classify_cvd_divergence(spot_delta: Optional[float], perp_delta: Optional[float]) -> str:
    """Classify Spot-vs-Perp aggressive orderflow leadership without unreachable duplicates."""
    if spot_delta is None or perp_delta is None:
        return "UNAVAILABLE"
    if spot_delta > 0 and perp_delta < 0:
        return "SPOT_LED_BUY"
    if spot_delta < 0 and perp_delta > 0:
        return "PERP_LED_BUY" if abs(perp_delta) >= abs(spot_delta) else "SPOT_LED_SELL"
    if spot_delta > 0 and perp_delta > 0:
        return "ALIGNED_BUY"
    if spot_delta < 0 and perp_delta < 0:
        return "ALIGNED_SELL"
    return "NEUTRAL"


def fetch_crypto_orderflow_snapshot(
    symbol: str,
    *,
    limit: int = 200,
    force_refresh: bool = False,
    spot_fetcher: Optional[Callable[[str, float], Any]] = None,
    perp_fetcher: Optional[Callable[[str, float], Any]] = None,
) -> Dict[str, Any]:
    """Fetch keyless Binance Spot + Perp aggTrades CVD and aggressive print tape."""
    sym = normalize_perp_symbol(symbol)
    if not sym:
        return {
            "symbol": str(symbol or "").upper(),
            "status": "unavailable",
            "reason": "INVALID_SYMBOL",
            "spot": None,
            "perp": None,
            "divergence": "UNAVAILABLE",
            "availability_mask": {
                "spot": False,
                "perp": False,
                "cvd": False,
                "liquidation_zones": False,
            },
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    lim = max(50, min(500, int(limit or 200)))
    use_cache = (not force_refresh) and (spot_fetcher is None) and (perp_fetcher is None)
    now_mono = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            hit = _CACHE.get(sym)
            if hit and (now_mono - hit[0]) < _TTL_SEC:
                _CACHE.move_to_end(sym)
                return dict(hit[1])

    path_spot = f"/api/v3/aggTrades?symbol={sym}&limit={lim}"
    path_perp = f"/fapi/v1/aggTrades?symbol={sym}&limit={lim}"

    raw_spot = spot_fetcher(path_spot, 6.0) if spot_fetcher else fetch_binance_spot_json(path_spot, timeout=6.0, log=logger, context_label="orderflow_spot")
    raw_perp = perp_fetcher(path_perp, 6.0) if perp_fetcher else fetch_binance_futures_json(path_perp, timeout=6.0, log=logger, context_label="orderflow_perp")

    spot_agg = _aggregate_agg_trades(raw_spot)
    perp_agg = _aggregate_agg_trades(raw_perp)

    if spot_agg is None and perp_agg is None:
        return {
            "symbol": sym,
            "status": "unavailable",
            "spot_status": "unavailable",
            "perp_status": "unavailable",
            "reason": "UPSTREAM_UNAVAILABLE_OR_GEO_BLOCKED",
            "spot": None,
            "perp": None,
            "divergence": "UNAVAILABLE",
            "availability_mask": {
                "spot": False,
                "perp": False,
                "cvd": False,
                "liquidation_zones": False,
            },
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    spot_delta = spot_agg["net_delta_usd"] if spot_agg else None
    perp_delta = perp_agg["net_delta_usd"] if perp_agg else None
    payload = {
        "symbol": sym,
        "status": "live" if (spot_agg and perp_agg) else "partial",
        "spot_status": "live" if spot_agg else "unavailable",
        "perp_status": "live" if perp_agg else "unavailable",
        "source": "binance_public_aggTrades",
        "divergence": classify_cvd_divergence(spot_delta, perp_delta),
        "availability_mask": {
            "spot": spot_agg is not None,
            "perp": perp_agg is not None,
            "cvd": (spot_agg is not None and perp_agg is not None),
            "liquidation_zones": False,
        },
        "spot": spot_agg,
        "perp": perp_agg,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    if use_cache:
        with _CACHE_LOCK:
            _CACHE[sym] = (now_mono, payload)
            _CACHE.move_to_end(sym)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)

    return dict(payload)
