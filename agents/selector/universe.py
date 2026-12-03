"""
Dynamic NSE Universe & Industry/Sector Resolver.

Primary candidate source is the NSE NIFTY 500 index constituent feed
(plus configurable extra NSE cash equities). Results and industry-to-sector
mappings are cached durably in runtime_state and local JSON so intraday
15-minute reselection runs without redundant network calls.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

import requests

from config import settings

logger = logging.getLogger(__name__)

_NSE_INDEX_URLS = {
    "nifty500": "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "nifty200": "https://archives.nseindia.com/content/indices/ind_nifty200list.csv",
    "nifty100": "https://archives.nseindia.com/content/indices/ind_nifty100list.csv",
}

_INDEX_BLACKLIST = frozenset({
    "NIFTY 50",
    "NIFTY",
    "NIFTY50",
    "BANKNIFTY",
    "BANK NIFTY",
    "SENSEX",
    "BSESN",
    "NIFTY IT",
    "NIFTY BANK",
    "FINNIFTY",
    "MIDCPNIFTY",
})

_CACHE_KEY = "nifty500_constituents:v1"
_LOCAL_CACHE_PATH = Path(__file__).resolve().parents[2] / "data" / "cache" / "nifty500_constituents.json"
_CACHE_TTL_HOURS = 168  # 7 days

_UNIVERSE_LOCK = threading.Lock()
_INMEM_UNIVERSE_CACHE: dict[str, object] = {}

_INDUSTRY_NORMALIZATION = {
    "financial services": "Banking",
    "banks": "Banking",
    "information technology": "IT",
    "oil gas & consumable fuels": "Energy",
    "power": "Energy",
    "metals & mining": "Metals",
    "automobile and auto components": "Auto",
    "healthcare": "Pharma",
    "pharmaceuticals": "Pharma",
    "fast moving consumer goods": "FMCG",
    "consumer durables": "Consumer",
    "consumer services": "Consumer",
    "textiles": "Consumer",
    "capital goods": "Capital Goods",
    "construction": "Infra",
    "construction materials": "Infra",
    "services": "Infra",
    "realty": "Realty",
    "telecommunication": "Telecom",
    "chemicals": "Chemicals",
    "media entertainment & publication": "Media",
    "forest materials": "Materials",
    "diversified": "Diversified",
}


def normalize_nse_symbol(symbol: str) -> str:
    """Normalize an NSE symbol to its clean uppercase cash ticker."""
    sym = (symbol or "").strip().upper()
    if sym.endswith(".NS") or sym.endswith(".BO"):
        sym = sym[:-3]
    return sym


def _normalize_industry_to_sector(industry: str) -> str:
    raw = (industry or "").strip()
    if not raw:
        return "Others"
    key = " ".join(raw.lower().replace(",", " ").split())
    if key in _INDUSTRY_NORMALIZATION:
        return _INDUSTRY_NORMALIZATION[key]
    for pattern, sector in _INDUSTRY_NORMALIZATION.items():
        if pattern in key:
            return sector
    return raw.title()


def _parse_nse_csv(csv_text: str) -> tuple[list[str], dict[str, str]]:
    """Parse NSE constituent CSV cleanly using csv.DictReader (handles quoted fields)."""
    symbols: list[str] = []
    sector_map: dict[str, str] = {}
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    for row in reader:
        sym = normalize_nse_symbol(str(row.get("Symbol") or row.get("SYMBOL") or ""))
        series = str(row.get("Series") or row.get("SERIES") or "EQ").strip().upper()
        if not sym or sym in _INDEX_BLACKLIST or "/" in sym:
            continue
        if series and series not in ("EQ", "BE", "SM", ""):
            continue
        if sym not in sector_map:
            symbols.append(sym)
            industry = str(row.get("Industry") or row.get("INDUSTRY") or "").strip()
            sector_map[sym] = _normalize_industry_to_sector(industry)
    return symbols, sector_map


def _fetch_nse_constituents_http(source: str = "nifty500", timeout: float = 12.0) -> tuple[list[str], dict[str, str]]:
    url = _NSE_INDEX_URLS.get(source, _NSE_INDEX_URLS["nifty500"])
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://www.nseindia.com/",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        symbols, sector_map = _parse_nse_csv(resp.text)
        if symbols:
            logger.info("[DynamicUniverse] Fetched %d NSE %s constituents", len(symbols), source.upper())
        return symbols, sector_map
    except Exception as exc:
        logger.warning("[DynamicUniverse] NSE %s CSV fetch failed (%s); falling back to cached/local universe", source.upper(), exc)
        return [], {}


def _is_cache_fresh(payload: dict) -> bool:
    if not isinstance(payload, dict) or not payload.get("symbols"):
        return False
    fetched_raw = payload.get("fetched_at")
    if not fetched_raw:
        return False
    try:
        dt = datetime.fromisoformat(str(fetched_raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
        return age < timedelta(hours=_CACHE_TTL_HOURS)
    except Exception:
        return False


def _load_local_fallback_universe() -> tuple[list[str], dict[str, str]]:
    """Build deterministic offline fallback from swing_history, TOP_200_NSE, and NSE_SYMBOLS."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw_sym: str) -> None:
        clean = normalize_nse_symbol(raw_sym)
        if not clean or clean in _INDEX_BLACKLIST or "/" in clean or clean in seen:
            return
        seen.add(clean)
        candidates.append(clean)

    swing_dir = Path(__file__).resolve().parents[2] / "data" / "swing_history"
    if swing_dir.is_dir():
        for json_file in sorted(swing_dir.glob("*.json")):
            _add(json_file.stem)

    try:
        from agents.stock_screener import TOP_200_NSE
        for sym in TOP_200_NSE:
            _add(sym)
    except Exception:
        pass

    try:
        from agents.market_intelligence.nse_fetcher import NSE_SYMBOLS
        for sym in NSE_SYMBOLS:
            _add(sym)
    except Exception:
        pass

    sector_map = {
        sym: _normalize_static_sector(sym)
        for sym in candidates
    }
    return candidates, sector_map


def _normalize_static_sector(symbol: str) -> str:
    clean = normalize_nse_symbol(symbol)
    static_map = getattr(settings, "NSE_SECTOR_MAP", {}) or {}
    if clean in static_map:
        raw_sec = str(static_map[clean]).strip()
        return "Banking" if raw_sec in ("Finance", "Financial Services") else raw_sec
    return "Others"


def _persist_universe_cache(source: str, symbols: list[str], sector_map: dict[str, str]) -> None:
    payload = {
        "source": source,
        "symbols": symbols,
        "sector_map": sector_map,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(_CACHE_KEY, payload)
    except Exception as exc:
        logger.debug("[DynamicUniverse] runtime_state cache write skipped: %s", exc)
    try:
        _LOCAL_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _LOCAL_CACHE_PATH.write_text(json.dumps(payload), encoding="utf-8")
    except Exception as exc:
        logger.debug("[DynamicUniverse] Local JSON cache write skipped: %s", exc)


def _read_cached_universe() -> Optional[dict]:
    try:
        from db.runtime_state import get_runtime_state
        cached = get_runtime_state(_CACHE_KEY)
        if isinstance(cached, dict) and cached.get("symbols"):
            return cached
    except Exception:
        pass
    try:
        if _LOCAL_CACHE_PATH.exists():
            data = json.loads(_LOCAL_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("symbols"):
                return data
    except Exception:
        pass
    return None


def resolve_dynamic_nse_universe(
    source: str | None = None,
    extra_symbols: Iterable[str] | None = None,
    exclude_symbols: Iterable[str] | None = None,
    force_refresh: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """
    Resolve configurable NIFTY 500 cash-market universe and unified sector map.

    Order:
      1. In-memory / durable cache (unless force_refresh or expired)
      2. Live NSE constituent CSV (NIFTY 500 / NIFTY 200 / NIFTY 100)
      3. Local cached fallback (swing_history + TOP_200_NSE + NSE_SYMBOLS)
      4. Merge DYNAMIC_EXTRA_NSE_SYMBOLS & explicit extra_symbols, strip excludes & indices.
    """
    src = (source or getattr(settings, "DYNAMIC_UNIVERSE_SOURCE", "nifty500") or "nifty500").strip().lower()
    if src == "custom":
        symbols: list[str] = []
        sector_map: dict[str, str] = {}
    else:
        with _UNIVERSE_LOCK:
            cached = _INMEM_UNIVERSE_CACHE.get(src) if not force_refresh else None
            if not (isinstance(cached, dict) and _is_cache_fresh(cached)):
                cached = None if force_refresh else _read_cached_universe()
                if cached and cached.get("source") == src and _is_cache_fresh(cached):
                    _INMEM_UNIVERSE_CACHE[src] = cached
                else:
                    live_syms, live_sectors = _fetch_nse_constituents_http(src)
                    if live_syms:
                        # Merge known settings overrides so sector names remain consistent
                        for sym in live_syms:
                            static_sec = _normalize_static_sector(sym)
                            if static_sec != "Others" and live_sectors.get(sym, "Others") == "Others":
                                live_sectors[sym] = static_sec
                        cached = {
                            "source": src,
                            "symbols": live_syms,
                            "sector_map": live_sectors,
                            "fetched_at": datetime.now(timezone.utc).isoformat(),
                        }
                        _persist_universe_cache(src, live_syms, live_sectors)
                        _INMEM_UNIVERSE_CACHE[src] = cached
                    elif cached and cached.get("symbols"):
                        logger.info("[DynamicUniverse] Reusing stale cached %s universe (%d symbols)", src, len(cached["symbols"]))
                    else:
                        fb_syms, fb_sectors = _load_local_fallback_universe()
                        cached = {
                            "source": f"{src}_local_fallback",
                            "symbols": fb_syms,
                            "sector_map": fb_sectors,
                            "fetched_at": datetime.now(timezone.utc).isoformat(),
                        }

            symbols = [normalize_nse_symbol(s) for s in (cached or {}).get("symbols", [])]
            sector_map = {
                normalize_nse_symbol(k): str(v)
                for k, v in ((cached or {}).get("sector_map", {}) or {}).items()
            }

    configured_extra = list(getattr(settings, "DYNAMIC_EXTRA_NSE_SYMBOLS", []) or [])
    req_extra = list(extra_symbols or [])
    merged: list[str] = []
    seen: set[str] = set()

    excl = set(getattr(settings, "DYNAMIC_EXCLUDE_NSE_SYMBOLS", set()) or set())
    if exclude_symbols:
        excl |= {normalize_nse_symbol(s) for s in exclude_symbols}

    for raw in [*symbols, *configured_extra, *req_extra]:
        sym = normalize_nse_symbol(raw)
        if not sym or sym in _INDEX_BLACKLIST or sym in excl or "/" in sym or sym in seen:
            continue
        seen.add(sym)
        merged.append(sym)
        if sym not in sector_map:
            sector_map[sym] = _normalize_static_sector(sym)

    return merged, sector_map


def get_symbol_sector(symbol: str, sector_map: dict[str, str] | None = None) -> str:
    """Resolve sector bucket for any NSE equity using dynamic map + settings fallback."""
    clean = normalize_nse_symbol(symbol)
    if sector_map and clean in sector_map and sector_map[clean]:
        return str(sector_map[clean])

    # Check cached dynamic NIFTY 500 map without making HTTP calls on hot paths
    cached = _INMEM_UNIVERSE_CACHE.get("nifty500") or _read_cached_universe()
    if isinstance(cached, dict):
        cmap = cached.get("sector_map") or {}
        if clean in cmap and cmap[clean]:
            return str(cmap[clean])

    return _normalize_static_sector(clean)
