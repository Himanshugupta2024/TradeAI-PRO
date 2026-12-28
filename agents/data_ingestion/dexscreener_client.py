"""
DexScreener API Integration for Meme Coin Rug Filters.

Provides on-chain liquidity, volume, and pair data from decentralized exchanges
to filter out new, illiquid, or wash-traded meme coins before execution.
"""

import asyncio
import httpx
import logging
import time
from typing import Optional, Dict, Any
from urllib.parse import quote_plus

logger = logging.getLogger(__name__)

DEXSCREENER_API_URL = "https://api.dexscreener.com/latest/dex/search"
_ALLOWED_QUOTE_TOKENS = frozenset({
    "USDT", "USDC", "DAI", "USD1", "WETH", "ETH", "WSOL", "SOL", "WBNB", "BNB", "BUSD",
})
_DEX_CLIENT: Optional[httpx.AsyncClient] = None
_DEX_CLIENT_LOOP: Optional[asyncio.AbstractEventLoop] = None
_DEX_PAIR_CACHE: Dict[str, tuple[float, Optional[Dict[str, Any]]]] = {}
_DEX_CACHE_HIT_TTL_SEC = 600.0
_DEX_CACHE_MISS_TTL_SEC = 300.0
_DEX_CACHE_MAX_ENTRIES = 200


def _get_dex_client() -> httpx.AsyncClient:
    """Return a shared pooled AsyncClient bound to the active event loop."""
    global _DEX_CLIENT, _DEX_CLIENT_LOOP
    loop = asyncio.get_running_loop()
    if _DEX_CLIENT is None or _DEX_CLIENT.is_closed or _DEX_CLIENT_LOOP is not loop:
        _DEX_CLIENT = httpx.AsyncClient(
            timeout=10.0,
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=6),
        )
        _DEX_CLIENT_LOOP = loop
    return _DEX_CLIENT


async def fetch_dex_pair_data(symbol_base: str) -> Optional[Dict[str, Any]]:
    """
    Fetch the most liquid trading pair for a given base symbol from DexScreener.

    Args:
        symbol_base: The base asset ticker (e.g., 'PEPE', 'WIF', 'BONK')

    Returns:
        The top pair data dictionary or None if not found.
    """
    try:
        # Search by symbol (URL-encoded)
        clean_base = str(symbol_base or "").strip().upper()
        if not clean_base:
            return None

        now_ts = time.monotonic()
        cached = _DEX_PAIR_CACHE.get(clean_base)
        if cached and now_ts < cached[0]:
            return cached[1]

        url = f"{DEXSCREENER_API_URL}?q={quote_plus(clean_base)}"
        client = _get_dex_client()
        t_dx = time.perf_counter()
        response = await client.get(url)
        try:
            from utils.profiler import record_provider
            record_provider("dexscreener", (time.perf_counter() - t_dx) * 1000.0, error=(response.status_code != 200))
        except Exception:
            pass

        if response.status_code != 200:
            logger.warning(f"DexScreener API returned status {response.status_code} for {clean_base}")
            return None

        data = response.json()
        pairs = data.get("pairs", [])

        if not pairs:
            logger.debug(f"No on-chain pairs found for {clean_base}")
            if len(_DEX_PAIR_CACHE) >= _DEX_CACHE_MAX_ENTRIES:
                _DEX_PAIR_CACHE.clear()
            _DEX_PAIR_CACHE[clean_base] = (now_ts + _DEX_CACHE_MISS_TTL_SEC, None)
            return None

        # Filter for pairs where our symbol is the base token
        # and it's trading against a major stablecoin or native asset
        valid_pairs = []
        for pair in pairs:
            base_token = pair.get("baseToken", {}).get("symbol", "").upper()
            quote_token = pair.get("quoteToken", {}).get("symbol", "").upper()

            if base_token == clean_base and quote_token in _ALLOWED_QUOTE_TOKENS:
                valid_pairs.append(pair)

        if not valid_pairs:
            if len(_DEX_PAIR_CACHE) >= _DEX_CACHE_MAX_ENTRIES:
                _DEX_PAIR_CACHE.clear()
            _DEX_PAIR_CACHE[clean_base] = (now_ts + _DEX_CACHE_MISS_TTL_SEC, None)
            return None

        # Sort by highest liquidity to avoid fake/scam pairs hijacking the ticker
        valid_pairs.sort(key=lambda x: float(x.get("liquidity", {}).get("usd", 0) or 0), reverse=True)

        top_pair = valid_pairs[0]
        if len(_DEX_PAIR_CACHE) >= _DEX_CACHE_MAX_ENTRIES:
            _DEX_PAIR_CACHE.clear()
        _DEX_PAIR_CACHE[clean_base] = (now_ts + _DEX_CACHE_HIT_TTL_SEC, top_pair)
        return top_pair

    except Exception as e:
        logger.error(f"Error fetching DexScreener data for {symbol_base}: {e}")
        return None


async def analyze_meme_coin_risk(symbol_base: str) -> dict:
    """
    Run 3 specific rug-pull/manipulation checks on a meme coin:
    1. Liquidity to Volume Ratio (Wash trading detection)
    2. Minimum Liquidity (Honey pot protection)
    3. Pair Age (Rug pull protection on brand new contracts)
    
    Returns:
        dict: {
            "passed_filters": bool,
            "risk_score": int (0-100, higher is safer),
            "warnings": list[str]
        }
    """
    pair_data = await fetch_dex_pair_data(symbol_base)
    
    if not pair_data:
        return {
            "passed_filters": False,
            "risk_score": 0,
            "warnings": ["No valid on-chain liquidity pool found (high rug risk)."]
        }
        
    warnings = []
    score = 100
    
    # Check 1: Minimum Liquidity ($100k min to avoid extreme slippage/honey pots)
    liquidity_usd = float(pair_data.get("liquidity", {}).get("usd", 0) or 0)
    if liquidity_usd < 100_000:
        warnings.append(f"Dangerously low liquidity (${liquidity_usd:,.0f}).")
        score -= 40
        
    # Check 2: Volume to Liquidity Ratio (Wash Trading Detection)
    # If 24h volume is 10x higher than total liquidity, it's almost certainly wash trading bots.
    volume_24h = float(pair_data.get("volume", {}).get("h24", 0) or 0)
    
    if liquidity_usd > 0:
        vol_liq_ratio = volume_24h / liquidity_usd
        if vol_liq_ratio > 10.0:
            warnings.append(f"Abnormal Volume/Liquidity ratio ({vol_liq_ratio:.1f}x). High wash trading risk.")
            score -= 50
        elif vol_liq_ratio > 5.0:
            warnings.append("Elevated Wash Trading risk (Volume > 5x Liquidity).")
            score -= 20
            
    # Check 3: Age / Trust (use pairCreatedAt when provided, plus FDV/Liquidity ratio)
    pair_age_hours = None
    created_at_ms = pair_data.get("pairCreatedAt")
    if created_at_ms:
        try:
            pair_age_hours = max(0.0, (time.time() * 1000.0 - float(created_at_ms)) / 3_600_000.0)
            if pair_age_hours < 24.0:
                warnings.append(f"Very new liquidity pool ({pair_age_hours:.1f}h old). High rug-pull risk.")
                score -= 30
            elif pair_age_hours < 168.0:
                warnings.append(f"Young liquidity pool ({pair_age_hours / 24.0:.1f}d old). Exercise caution.")
                score -= 10
        except (TypeError, ValueError):
            pair_age_hours = None

    fdv = float(pair_data.get("fdv", 0) or 0)
    if liquidity_usd > 0 and fdv > 0:
        fdv_liq_ratio = fdv / liquidity_usd
        if fdv_liq_ratio > 100:
            warnings.append(f"FDV is {fdv_liq_ratio:.0f}x larger than liquidity. Extreme manipulation risk.")
            score -= 30
            
    passed = score >= 60 and liquidity_usd >= 100_000
    
    return {
        "passed_filters": passed,
        "risk_score": max(0, score),
        "warnings": warnings,
        "liquidity_usd": liquidity_usd,
        "volume_24h": volume_24h,
        "pair_age_hours": round(pair_age_hours, 1) if pair_age_hours is not None else None,
        "dex": pair_data.get("dexId", "unknown"),
        "network": pair_data.get("chainId", "unknown")
    }
