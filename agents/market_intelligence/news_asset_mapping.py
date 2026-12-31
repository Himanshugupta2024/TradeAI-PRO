"""Asset & Market Mapping for News & Economic Event Intelligence."""
from __future__ import annotations

import re
from typing import Dict, List, Set

_CRYPTO_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "BTCUSDT": ("bitcoin", "btc", "spot btc", "halving", "satoshi"),
    "ETHUSDT": ("ethereum", "eth", "ether", "vitalik", "erc-20"),
    "SOLUSDT": ("solana", "sol", "sol outage"),
    "BNBUSDT": ("bnb", "binance coin", "binance smart chain"),
    "XRPUSDT": ("ripple", "xrp", "sec ripple"),
    "PAXGUSDT": ("paxg", "pax gold", "tokenized gold"),
}

_COMMODITY_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "GOLD": ("gold", "xau", "bullion", "comex gold", "mcx gold"),
    "SILVER": ("silver", "xag", "comex silver", "mcx silver"),
    "CRUDEOIL": ("crude", "wti", "brent", "opec", "eia inventory", "oil price", "petroleum"),
    "NATURALGAS": ("natural gas", "lng", "henry hub", "gas storage"),
    "COPPER": ("copper", "hg=f", "lme copper"),
}

_FOREX_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "USD": ("usd", "dollar", "dxy", "fomc", "federal reserve", "fed rate", "powell", "us cpi", "us ppi", "nonfarm", "nfp"),
    "INR": ("inr", "rupee", "rbi", "repo rate", "mpc", "india cpi", "india gdp", "reserve bank"),
    "EUR": ("eur", "euro", "ecb", "lagarde", "eurozone cpi"),
    "GBP": ("gbp", "pound", "sterling", "bank of england", "boe", "uk cpi"),
    "JPY": ("jpy", "yen", "bank of japan", "boj", "ueda"),
    "AUD": ("aud", "rba", "australian dollar"),
    "CAD": ("cad", "bank of canada", "boc"),
}

_INDEX_KEYWORDS: tuple[str, ...] = (
    "nifty", "banknifty", "sensex", "sebi", "rbi", "india gdp", "fii", "dii", "union budget", "fomc", "us cpi",
)

_MACRO_EXCHANGE_KEYWORDS: tuple[str, ...] = (
    "binance", "coinbase", "exchange outage", "maintenance", "delisting", "hack", "exploit", "sec ", "cftc", "fiu-ind",
)


def _has_keyword(text_lower: str, kw: str) -> bool:
    """Match keyword on word boundaries so 'eth'/'sol'/'aud'/'cad' do not match inside unrelated words."""
    k = kw.strip().lower()
    if not k:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", text_lower) is not None


def map_headline_to_assets(text: str, *, default_symbol: str = "", default_market: str = "") -> Dict[str, List[str]]:
    """Map headline/summary text to markets and symbol identifiers deterministically."""
    t = f" {str(text or '').lower()} "
    markets: Set[str] = set()
    assets: Set[str] = set()

    for sym, kws in _CRYPTO_KEYWORDS.items():
        if any(_has_keyword(t, kw) for kw in kws):
            markets.add("CRYPTO")
            assets.add(sym)
    if any(_has_keyword(t, kw) for kw in _MACRO_EXCHANGE_KEYWORDS):
        markets.add("CRYPTO")
        assets.add("CRYPTO_MARKET")

    for sym, kws in _COMMODITY_KEYWORDS.items():
        if any(_has_keyword(t, kw) for kw in kws):
            markets.add("COMMODITY")
            assets.add(sym)

    for ccy, kws in _FOREX_KEYWORDS.items():
        if any(_has_keyword(t, kw) for kw in kws):
            markets.add("FOREX")
            assets.add(ccy)

    if any(_has_keyword(t, kw) for kw in _INDEX_KEYWORDS):
        markets.add("INDEX_FUTURES")
        markets.add("NSE_EQUITY")
        assets.add("NIFTY")

    if default_symbol:
        ds = str(default_symbol).strip().upper().replace(".NS", "")
        bare = re.sub(r"(USDT|USD|INR|/|_|-)", "", ds)
        if _has_keyword(t, ds.lower()) or (len(bare) >= 3 and _has_keyword(t, bare.lower())):
            assets.add(ds)
            if default_market:
                markets.add(default_market.upper())

    if not assets and default_symbol:
        assets.add("UNKNOWN")
    if not markets and default_market:
        markets.add("UNKNOWN")

    return {"markets": sorted(markets), "assets": sorted(assets)}
