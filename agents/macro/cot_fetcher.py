"""
CFTC Commitment of Traders (COT) data integration.

Fetches institutional positioning data from CFTC reports using the cot-reports
library. Implements 7-day cache with fallback to stale data on API failure.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config.settings import (
    EDGE_COT_CACHE_FILE,
    EDGE_COT_CACHE_TTL,
    EDGE_FALLBACK_ENABLED,
)

logger = logging.getLogger(__name__)
_COT_MEM_LOCK = threading.Lock()
_COT_MEM_CACHE: dict[str, "COTData"] = {}
_COT_FAIL_UNTIL: dict[str, float] = {}


@dataclass
class COTData:
    """CFTC Commitment of Traders data"""
    symbol: str
    commercial_long: int         # Commercial hedgers long contracts
    commercial_short: int        # Commercial hedgers short contracts
    non_commercial_long: int     # Large speculators long
    non_commercial_short: int    # Large speculators short
    net_position: int            # Net non-commercial position
    net_position_pct: float      # Net as % of open interest
    timestamp: datetime

    def to_dict(self) -> dict:
        """Convert to dict for JSON serialization"""
        data = asdict(self)
        data["timestamp"] = self.timestamp.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "COTData":
        """Create from dict (JSON deserialization)"""
        data["timestamp"] = datetime.fromisoformat(data["timestamp"])
        return cls(**data)


class COTFetcher:
    """Fetches COT data from CFTC with caching"""

    # Symbol to CFTC contract code mapping
    SYMBOL_MAP = {
        # Forex pairs (verified CFTC legacy futures codes)
        "EUR/USD": "099741",  # Euro FX (was wrongly 092741 = CHF)
        "EURUSD": "099741",
        "GBP/USD": "096742",  # British Pound
        "GBPUSD": "096742",
        "USD/JPY": "097741",  # Japanese Yen
        "USDJPY": "097741",
        "AUD/USD": "232741",  # Australian Dollar
        "AUDUSD": "232741",
        "USD/CAD": "090741",  # Canadian Dollar
        "USDCAD": "090741",
        "NZD/USD": "112741",  # New Zealand Dollar
        "NZDUSD": "112741",
        "USD/CHF": "092741",  # Swiss Franc
        "USDCHF": "092741",
        # Commodities
        "GOLD": "088691",     # Gold (COMEX)
        "XAUUSD": "088691",
        "XAU/USD": "088691",
        "SILVER": "084691",   # Silver (COMEX)
        "XAGUSD": "084691",
        "XAG/USD": "084691",
        "CRUDE": "067651",    # Crude Oil WTI (NYMEX)
        "CRUDEOIL": "067651",
        "WTI": "067651",
        "NATGAS": "023651",   # Natural Gas
        "NATURALGAS": "023651",
        "COPPER": "085692",   # Copper
    }

    def __init__(
        self,
        cache_file: str = EDGE_COT_CACHE_FILE,
        cache_ttl_seconds: int = EDGE_COT_CACHE_TTL,
        fallback_enabled: bool = EDGE_FALLBACK_ENABLED,
    ) -> None:
        """
        Initialize COT fetcher.

        Args:
            cache_file: Path to cache file
            cache_ttl_seconds: Cache TTL (default 7 days)
            fallback_enabled: Use stale cache on API failure
        """
        self.cache_file = Path(cache_file)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.fallback_enabled = fallback_enabled

    def fetch_cot_data(self, symbol: str) -> Optional[COTData]:
        """
        Fetch latest COT data from CFTC.

        CFTC publishes COT reports every Friday (3:30 PM ET) with data
        as of Tuesday close. Data is free via CFTC website download.

        Args:
            symbol: Trading symbol (e.g., "EUR/USD", "GOLD")

        Returns:
            COTData or None if symbol not tracked by CFTC
        """
        # Check if symbol has COT data
        cftc_code = self.map_symbol_to_cftc_code(symbol)
        if not cftc_code:
            logger.debug(f"No COT data available for symbol: {symbol}")
            return None

        # Try cache first
        cached = self._load_cache(symbol)
        if cached and self._is_cache_fresh(cached):
            logger.info(f"Using fresh COT data from cache for {symbol}")
            return cached

        # Cache miss or stale — fetch from API
        try:
            logger.info(f"Fetching COT data from CFTC for {symbol}")
            cot_data = self._fetch_from_cftc(symbol, cftc_code)
            if cot_data:
                self._save_cache(symbol, cot_data)
            return cot_data
        except Exception as e:
            logger.error(f"Failed to fetch COT data for {symbol}: {e}")
            if cached and self.fallback_enabled:
                logger.warning(f"Using stale cache as fallback for {symbol}")
                return cached
            return None

    def map_symbol_to_cftc_code(self, symbol: str) -> Optional[str]:
        """
        Map trading symbol to CFTC contract code.

        Examples:
        - "EUR/USD" → "099741" (Euro FX)
        - "USD/CHF" → "092741" (Swiss Franc)
        - "GBP/USD" → "096742" (British Pound)
        - "USD/JPY" → "097741" (Japanese Yen)
        - "GOLD" → "088691" (Gold)
        - "BTC/USDT" → None (no COT data for crypto)

        Args:
            symbol: Trading symbol

        Returns:
            CFTC contract code or None
        """
        if symbol is None:
            return None
        # Normalize symbol (remove spaces, uppercase)
        normalized = symbol.replace(" ", "").upper()
        return self.SYMBOL_MAP.get(normalized)

    def _fetch_from_cftc_socrata(self, symbol: str, cftc_code: str) -> Optional[COTData]:
        """Fetch latest Legacy Futures-Only COT row from official keyless CFTC Socrata API."""
        import urllib.request

        url = (
            "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
            f"?cftc_contract_market_code={cftc_code}"
            "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=1"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "TradeAI-PRO/1.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not rows:
            return None
        row = rows[0]
        oi = int(float(row.get("open_interest_all") or 0))
        comm_l = int(float(row.get("comm_positions_long_all") or 0))
        comm_s = int(float(row.get("comm_positions_short_all") or 0))
        nc_l = int(float(row.get("noncomm_positions_long_all") or 0))
        nc_s = int(float(row.get("noncomm_positions_short_all") or 0))
        if oi <= 0 or (comm_l + comm_s + nc_l + nc_s) <= 0:
            logger.warning("Ignoring empty/zero CFTC Socrata COT row for %s (%s)", symbol, cftc_code)
            return None
        raw_dt = str(row.get("report_date_as_yyyy_mm_dd") or "").strip()
        try:
            report_dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
            if report_dt.tzinfo is None:
                report_dt = report_dt.replace(tzinfo=timezone.utc)
            else:
                report_dt = report_dt.astimezone(timezone.utc)
        except Exception:
            report_dt = datetime.now(timezone.utc)
        net_pos = nc_l - nc_s
        net_pct = round((net_pos / oi) * 100.0, 2)
        return COTData(
            symbol=symbol,
            commercial_long=comm_l,
            commercial_short=comm_s,
            non_commercial_long=nc_l,
            non_commercial_short=nc_s,
            net_position=net_pos,
            net_position_pct=net_pct,
            timestamp=report_dt,
        )

    def _fetch_from_cftc(self, symbol: str, cftc_code: str) -> Optional[COTData]:
        """
        Fetch COT data from official CFTC Socrata API (primary, keyless, lightweight)
        with fallback to cot-reports library using verified column-name aliases.
        """
        try:
            socrata_data = self._fetch_from_cftc_socrata(symbol, cftc_code)
            if socrata_data is not None:
                return socrata_data
        except Exception as e:
            logger.warning("CFTC Socrata fetch failed for %s (%s): %s", symbol, cftc_code, e)

        try:
            # Import cot_reports library (lazy fallback to avoid startup overhead)
            from cot_reports import cot_year

            current_year = datetime.now(timezone.utc).year
            df = cot_year(current_year, cot_report_type="legacy_fut")
            code_col = "CFTC Contract Market Code"
            contract_data = df[df[code_col].astype(str).str.strip().str.zfill(6) == cftc_code]
            if contract_data.empty:
                logger.warning(f"No COT data found for CFTC code {cftc_code}")
                return None

            latest = contract_data.iloc[-1]

            def _pick(keys: tuple[str, ...]) -> int:
                for k in keys:
                    if k in latest and latest.get(k) is not None:
                        try:
                            return int(float(str(latest.get(k)).replace(",", "")))
                        except Exception:
                            continue
                return 0

            commercial_long = _pick(("Commercial Positions-Long (All)", "Commercial Long", "Comm_Positions_Long_All"))
            commercial_short = _pick(("Commercial Positions-Short (All)", "Commercial Short", "Comm_Positions_Short_All"))
            non_commercial_long = _pick(("Noncommercial Positions-Long (All)", "Noncommercial Long", "NonComm_Positions_Long_All"))
            non_commercial_short = _pick(("Noncommercial Positions-Short (All)", "Noncommercial Short", "NonComm_Positions_Short_All"))
            open_interest = _pick(("Open Interest (All)", "Open Interest", "Open_Interest_All"))
            if open_interest <= 0 or (commercial_long + commercial_short + non_commercial_long + non_commercial_short) <= 0:
                logger.warning("Ignoring zero-valued cot-reports row for %s (%s)", symbol, cftc_code)
                return None

            net_position = non_commercial_long - non_commercial_short
            net_position_pct = round((net_position / open_interest) * 100.0, 2)

            return COTData(
                symbol=symbol,
                commercial_long=commercial_long,
                commercial_short=commercial_short,
                non_commercial_long=non_commercial_long,
                non_commercial_short=non_commercial_short,
                net_position=net_position,
                net_position_pct=net_position_pct,
                timestamp=datetime.now(timezone.utc),
            )

        except ImportError:
            logger.error("cot-reports library not installed and CFTC Socrata unavailable")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch COT data from CFTC: {e}")
            return None

    def _uses_default_cache(self) -> bool:
        try:
            return self.cache_file.resolve() == Path(EDGE_COT_CACHE_FILE).resolve()
        except Exception:
            return str(self.cache_file) == str(EDGE_COT_CACHE_FILE)

    def _load_cache(self, symbol: str) -> Optional[COTData]:
        """Load COT data from in-memory cache (for default path) or JSON cache file."""
        sym_u = str(symbol or "").strip().upper()
        if self._uses_default_cache():
            with _COT_MEM_LOCK:
                mem = _COT_MEM_CACHE.get(sym_u)
            if mem is not None:
                return mem

        if not self.cache_file.exists():
            return None

        try:
            with open(self.cache_file, "r") as f:
                cache = json.load(f)

            symbol_data = cache.get(symbol) or cache.get(sym_u)
            if not symbol_data:
                return None

            return COTData.from_dict(dict(symbol_data))
        except Exception as e:
            logger.error(f"Failed to load cache for {symbol}: {e}")
            return None

    def _save_cache(self, symbol: str, cot_data: COTData) -> None:
        """Save COT data to in-memory cache (default path) and best-effort JSON cache file."""
        if (
            cot_data.commercial_long == 0
            and cot_data.commercial_short == 0
            and cot_data.non_commercial_long == 0
            and cot_data.non_commercial_short == 0
        ):
            logger.warning("Refusing to cache all-zero COT row for %s", symbol)
            return

        if self._uses_default_cache():
            with _COT_MEM_LOCK:
                _COT_MEM_CACHE[str(symbol or "").strip().upper()] = cot_data

        try:
            cache = {}
            if self.cache_file.exists():
                with open(self.cache_file, "r") as f:
                    cache = json.load(f)

            cache[symbol] = cot_data.to_dict()

            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_file, "w") as f:
                json.dump(cache, f, indent=2)

            logger.info(f"Saved COT data to cache for {symbol}: {self.cache_file}")
        except OSError as e:
            logger.warning(f"COT disk cache write skipped for {symbol} ({e}); serving from memory cache")
        except Exception as e:
            logger.error(f"Failed to save cache for {symbol}: {e}")

    def _is_cache_fresh(self, cot_data: COTData) -> bool:
        """Check if cached COT data is still fresh"""
        age_seconds = (datetime.now(timezone.utc) - cot_data.timestamp).total_seconds()
        return age_seconds < self.cache_ttl_seconds


def get_cached_cot_summary(symbol: str, *, allow_live_refresh: bool = False) -> dict:
    """Read-only CFTC COT summary from memory/disk cache (optional live Socrata refresh when allowed)."""
    sym_u = str(symbol or "").strip().upper()
    code = COTFetcher.SYMBOL_MAP.get(sym_u) or COTFetcher.SYMBOL_MAP.get(sym_u.replace("/", ""))
    if not code:
        return {"status": "UNAVAILABLE", "reason": "NO_CFTC_CONTRACT_MAPPING", "symbol": sym_u, "cftc_code": None}
    fetcher = COTFetcher()
    cached = fetcher._load_cache(sym_u) or fetcher._load_cache(sym_u.replace("/", ""))
    is_zero = cached is not None and (
        cached.commercial_long == 0
        and cached.commercial_short == 0
        and cached.non_commercial_long == 0
        and cached.non_commercial_short == 0
    )
    if allow_live_refresh and (cached is None or is_zero or not fetcher._is_cache_fresh(cached)):
        now_m = time.monotonic()
        with _COT_MEM_LOCK:
            blocked = now_m < _COT_FAIL_UNTIL.get(code, 0.0)
        if not blocked:
            try:
                live = fetcher._fetch_from_cftc(sym_u, code)
                if live is not None:
                    fetcher._save_cache(sym_u, live)
                    cached = live
                    is_zero = False
                else:
                    with _COT_MEM_LOCK:
                        _COT_FAIL_UNTIL[code] = now_m + 3600.0
            except Exception:
                with _COT_MEM_LOCK:
                    _COT_FAIL_UNTIL[code] = now_m + 3600.0
    if cached is None:
        return {"status": "UNAVAILABLE", "reason": "CACHE_EMPTY", "symbol": sym_u, "cftc_code": code}
    if is_zero:
        return {"status": "UNAVAILABLE", "reason": "INVALID_ZERO_CACHE", "symbol": sym_u, "cftc_code": code}
    return {
        "status": "CACHED",
        "symbol": sym_u,
        "cftc_code": code,
        "net_position": cached.net_position,
        "net_position_pct": cached.net_position_pct,
        "commercial_net": cached.commercial_long - cached.commercial_short,
        "bias": "SPEC_LONG" if cached.net_position_pct > 10 else ("SPEC_SHORT" if cached.net_position_pct < -10 else "NEUTRAL"),
        "report_ts": cached.timestamp.isoformat(),
        "report_date": cached.timestamp.strftime("%Y-%m-%d"),
        "source": "CFTC_LEGACY_WEEKLY",
        "stale": not fetcher._is_cache_fresh(cached),
    }


def refresh_global_cot_cache(symbols: Optional[list[str]] = None) -> dict:
    """Refresh local COT cache from official keyless CFTC Socrata API (never persists zero rows)."""
    targets = symbols or [
        "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF",
        "GOLD", "SILVER", "CRUDEOIL", "NATURALGAS", "COPPER",
    ]
    fetcher = COTFetcher()
    updated: dict[str, dict] = {}
    failed: dict[str, str] = {}
    for sym in targets:
        code = fetcher.map_symbol_to_cftc_code(sym)
        if not code:
            failed[sym] = "NO_CFTC_CODE"
            continue
        try:
            row = fetcher._fetch_from_cftc(sym, code)
            if row is None:
                failed[sym] = "EMPTY_OR_ZERO"
                continue
            fetcher._save_cache(sym, row)
            updated[sym] = {
                "cftc_code": code,
                "net_position": row.net_position,
                "net_position_pct": row.net_position_pct,
                "report_ts": row.timestamp.isoformat(),
            }
        except Exception as exc:
            failed[sym] = str(exc)[:80]
    return {"updated": updated, "failed": failed}
