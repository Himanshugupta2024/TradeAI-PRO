"""Market cache eviction & RSS reporting helper (zero lazy-import penalty).

Clears in-memory DataFrames/dicts ONLY for modules already loaded in
`sys.modules`, then invokes `api.service._force_free_memory()` if loaded
(else `gc.collect()`). Never fabricates RSS metrics.
"""
from __future__ import annotations

import gc
import logging
import os
import sys
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger(__name__)


def _read_rss_mb() -> Optional[float]:
    try:
        import psutil  # type: ignore

        return round(float(psutil.Process(os.getpid()).memory_info().rss) / (1024 * 1024), 1)
    except Exception:
        pass
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    kb = float(line.split()[1])
                    return round(kb / 1024.0, 1)
    except Exception:
        pass
    return None


def _is_crypto_symbol_key(sym: str) -> bool:
    u = str(sym or "").strip().upper()
    return ("/" in u and ("USD" in u or "BTC" in u or "ETH" in u)) or u.endswith("USDT") or u.endswith("USDC")


def _clear_dict_attr(mod: Any, attr: str) -> int:
    obj = getattr(mod, attr, None)
    if isinstance(obj, dict):
        n = len(obj)
        obj.clear()
        return n
    return 0


def evict_market_caches(markets: Iterable[str]) -> Dict[str, Any]:
    """Evict in-memory caches for newly disabled markets without importing new modules."""
    targets = sorted({str(m or "").strip().upper() for m in markets if str(m or "").strip()})
    rss_before = _read_rss_mb()
    cleared: Dict[str, int] = {}

    svc = sys.modules.get("api.service")
    if svc is not None:
        md = getattr(svc, "_market_data", None)
        if isinstance(md, dict):
            if "NSE" in targets:
                nse_keys = [k for k in list(md.keys()) if not _is_crypto_symbol_key(k)]
                for k in nse_keys:
                    md.pop(k, None)
                if nse_keys:
                    cleared["nse_market_data"] = len(nse_keys)
            if "CRYPTO" in targets:
                cr_keys = [k for k in list(md.keys()) if _is_crypto_symbol_key(k)]
                for k in cr_keys:
                    md.pop(k, None)
                if cr_keys:
                    cleared["crypto_market_data"] = len(cr_keys)

        if "NSE" in targets:
            for name in ("_daily_data_cache", "_derivatives_context"):
                n = _clear_dict_attr(svc, name)
                if n:
                    cleared[name] = n
            htf = getattr(svc, "_htf_daily_cache", None)
            if isinstance(htf, dict) and isinstance(htf.get("dfs"), dict):
                n = len(htf["dfs"])
                htf["dfs"].clear()
                htf["ts"] = 0.0
                if n:
                    cleared["_htf_daily_cache"] = n

        if "CRYPTO" in targets:
            for name in ("_crypto_futures_cache", "_crypto_htf4_trend"):
                n = _clear_dict_attr(svc, name)
                if n:
                    cleared[name] = n

    if "FOREX" in targets:
        fx_scan = sys.modules.get("agents.market_intelligence.forex_scanner")
        if fx_scan is not None and isinstance(getattr(fx_scan, "_scan_cache", None), dict):
            sc = fx_scan._scan_cache
            prev = len(sc.get("setups") or [])
            sc["setups"] = []
            sc["fetched_at"] = 0.0
            if prev:
                cleared["forex_scan_cache"] = prev
        fx_fetch = sys.modules.get("agents.data_ingestion.forex_fetcher")
        if fx_fetch is not None:
            for name in ("_ohlcv_cache", "_live_quote_cache"):
                n = _clear_dict_attr(fx_fetch, name)
                if n:
                    cleared[f"forex_{name}"] = n

    if "COMMODITY" in targets:
        comm = sys.modules.get("agents.market_intelligence.commodity_scanner")
        if comm is not None:
            for name in ("_cache", "_scan_cache"):
                n = _clear_dict_attr(comm, name)
                if n:
                    cleared[f"commodity_{name}"] = n

    if "NSE" in targets:
        sw = sys.modules.get("agents.market_intelligence.swing_scanner")
        if sw is not None:
            for name in ("_cache", "_ohlcv_cache"):
                n = _clear_dict_attr(sw, name)
                if n:
                    cleared[f"swing_{name}"] = n

    if svc is not None and callable(getattr(svc, "_force_free_memory", None)):
        try:
            svc._force_free_memory()
        except Exception:
            gc.collect()
    else:
        gc.collect()

    rss_after = _read_rss_mb()
    ml_loaded = bool(
        "NSE" in targets
        and any(m in sys.modules for m in ("xgboost", "lightgbm", "agents.ai_engine.model_registry"))
    )
    total_entries = sum(cleared.values())
    if targets:
        logger.info(
            "[MarketLifecycle] Evicted %d cache entries for %s (RSS %s -> %s MB)",
            total_entries,
            targets,
            rss_before,
            rss_after,
        )
    return {
        "evicted_markets": targets,
        "entries_cleared": cleared,
        "total_entries_cleared": total_entries,
        "rss_before_mb": rss_before,
        "rss_after_mb": rss_after,
        "restart_recommended_for_full_rss": ml_loaded,
    }
