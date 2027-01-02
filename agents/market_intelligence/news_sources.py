"""Zero-Cost Official & Public RSS News Source Adapters (TLS Verified).

Never scrapes restricted pages or uses paid APIs. Reuses existing
`global_macro_fetcher` and `corporate_events` where available; fails closed
to empty results + explicit provider status when offline/blocked.
"""
from __future__ import annotations

import logging
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import httpx

logger = logging.getLogger(__name__)

# Per-source backoff cooldown (e.g. CoinDesk HTTP 429) so rate limits don't spam warnings/calls
_SOURCE_COOLDOWN_UNTIL: Dict[str, float] = {}
_COOLDOWN_429_SEC = 600.0
_RSS_CACHE_LOCK = threading.Lock()
_RSS_URL_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]], str]] = {}
_RSS_CACHE_TTL_SEC = 300.0
_RSS_CACHE_MAX = 64


def reset_rss_url_cache() -> None:
    """Clear per-URL RSS cache and 429 cooldowns (for unit tests)."""
    with _RSS_CACHE_LOCK:
        _RSS_URL_CACHE.clear()
        _SOURCE_COOLDOWN_UNTIL.clear()

_GOOGLE_QUERY_HINTS: Dict[str, str] = {
    "BTCUSDT": "Bitcoin BTC crypto",
    "BTC/USDT": "Bitcoin BTC crypto",
    "ETHUSDT": "Ethereum ETH crypto",
    "ETH/USDT": "Ethereum ETH crypto",
    "SOLUSDT": "Solana SOL crypto",
    "BNBUSDT": "Binance BNB crypto",
    "XRPUSDT": "Ripple XRP crypto",
    "GOLD": "Gold XAU bullion price",
    "GC=F": "Gold XAU bullion price",
    "SILVER": "Silver XAG price",
    "SI=F": "Silver XAG price",
    "CRUDEOIL": "Crude Oil WTI Brent OPEC",
    "CL=F": "Crude Oil WTI Brent OPEC",
    "NATURALGAS": "Natural Gas LNG storage price",
    "NG=F": "Natural Gas LNG storage price",
    "EUR/USD": "EUR USD forex ECB Fed",
    "GBP/USD": "GBP USD forex BOE Fed",
    "USD/INR": "USD INR rupee RBI forex",
    "USD/JPY": "USD JPY yen BOJ forex",
    "^NSEI": "NIFTY 50 NSE India stock market",
    "^NSEBANK": "Bank Nifty NSE India banking",
}

# Official / primary RSS feeds (free, public, read-only, live HTTP 200 verified)
PUBLIC_RSS_SOURCES: Tuple[Dict[str, Any], ...] = (
    {
        "name": "Federal Reserve Press",
        "url": "https://www.federalreserve.gov/feeds/press_monetary.xml",
        "category": "CENTRAL_BANK",
        "reliability": 0.98,
        "markets": ("FOREX", "COMMODITY", "CRYPTO", "GLOBAL", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS"),
    },
    {
        "name": "RBI Press Releases",
        "url": "https://www.rbi.org.in/pressreleases_rss.xml",
        "category": "CENTRAL_BANK",
        "reliability": 0.98,
        "markets": ("NSE_EQUITY", "INDEX_FUTURES", "FOREX", "ORDERBLOCK", "FNO", "INDEX_MOVERS"),
    },
    {
        "name": "ECB Press",
        "url": "https://www.ecb.europa.eu/rss/press.html",
        "category": "CENTRAL_BANK",
        "reliability": 0.97,
        "markets": ("FOREX", "GLOBAL"),
    },
    {
        "name": "Bank of England News",
        "url": "https://www.bankofengland.co.uk/rss/news",
        "category": "CENTRAL_BANK",
        "reliability": 0.96,
        "markets": ("FOREX", "GLOBAL"),
    },
    {
        "name": "FXStreet News",
        "url": "https://www.fxstreet.com/rss/news",
        "category": "FOREX_NEWS",
        "reliability": 0.86,
        "markets": ("FOREX", "GLOBAL"),
    },
    {
        "name": "Yahoo Finance S&P 500",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=^GSPC&region=US&lang=en-US",
        "category": "GLOBAL_MACRO",
        "reliability": 0.85,
        "markets": ("GLOBAL",),
    },
    {
        "name": "Cointelegraph RSS",
        "url": "https://cointelegraph.com/rss",
        "category": "CRYPTO_NEWS",
        "reliability": 0.84,
        "markets": ("CRYPTO",),
    },
    {
        "name": "Decrypt RSS",
        "url": "https://decrypt.co/feed",
        "category": "CRYPTO_NEWS",
        "reliability": 0.82,
        "markets": ("CRYPTO",),
    },
    {
        "name": "Yahoo Finance BTC",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=BTC-USD&region=US&lang=en-US",
        "category": "CRYPTO_NEWS",
        "reliability": 0.85,
        "markets": ("CRYPTO",),
    },
    {
        "name": "CoinDesk RSS",
        "url": "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "category": "CRYPTO_NEWS",
        "reliability": 0.80,
        "markets": ("CRYPTO",),
        "optional": True,
    },
    {
        "name": "EIA Today in Energy",
        "url": "https://www.eia.gov/rss/todayinenergy.xml",
        "category": "COMMODITY_INVENTORY",
        "reliability": 0.96,
        "markets": ("COMMODITY",),
    },
    {
        "name": "Yahoo Finance Gold",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC=F&region=US&lang=en-US",
        "category": "COMMODITY_NEWS",
        "reliability": 0.84,
        "markets": ("COMMODITY",),
    },
    {
        "name": "Yahoo Finance WTI Crude",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=CL=F&region=US&lang=en-US",
        "category": "COMMODITY_NEWS",
        "reliability": 0.85,
        "markets": ("COMMODITY", "GLOBAL"),
    },
    {
        "name": "Yahoo Finance Silver",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=SI=F&region=US&lang=en-US",
        "category": "COMMODITY_NEWS",
        "reliability": 0.84,
        "markets": ("COMMODITY",),
    },
)


def parse_pubdate_utc(raw: str) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:25], fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            continue
    return None


def _parse_rss_xml(xml_text: str, source_name: str, category: str, reliability: float, max_items: int = 12) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    root = ET.fromstring(xml_text)
    # Support both RSS <item> and Atom <entry>
    nodes = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for node in nodes[:max_items]:
        title = (
            node.findtext("title")
            or node.findtext("{http://www.w3.org/2005/Atom}title")
            or ""
        ).strip()
        link = (node.findtext("link") or "").strip()
        if not link:
            link_el = node.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = str(link_el.attrib.get("href") or "").strip()
        pub_raw = (
            node.findtext("pubDate")
            or node.findtext("updated")
            or node.findtext("{http://www.w3.org/2005/Atom}updated")
            or node.findtext("{http://www.w3.org/2005/Atom}published")
            or node.findtext("{http://purl.org/dc/elements/1.1/}date")
            or ""
        ).strip()
        desc = (
            node.findtext("description")
            or node.findtext("{http://www.w3.org/2005/Atom}summary")
            or ""
        ).strip()
        if not title or not link:
            continue
        items.append({
            "headline": title[:260],
            "summary": desc[:400],
            "source": source_name,
            "source_url": link,
            "published_at_utc": parse_pubdate_utc(pub_raw),
            "category": category,
            "source_reliability": reliability,
            "verification_status": "PRIMARY_RSS" if reliability >= 0.90 else "SECONDARY_RSS",
        })
    return items


def fetch_public_rss_news(
    *,
    market: str = "",
    symbol: str = "",
    timeout_sec: float = 5.0,
) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Fetch public RSS feeds synchronously with strict TLS and per-source health tracking."""
    mkt_u = str(market or "").strip().upper()
    collected: List[Dict[str, Any]] = []
    source_health: Dict[str, str] = {}

    sym_u = str(symbol or "").strip().upper()
    sources = [s for s in PUBLIC_RSS_SOURCES if (not mkt_u or mkt_u in s["markets"])]
    # Keep RBI Press Releases off non-INR global FX pairs (e.g. EUR/USD, GBP/USD, USD/JPY)
    if mkt_u == "FOREX" and "INR" not in sym_u:
        sources = [s for s in sources if s["name"] != "RBI Press Releases"]
    # Keep BTC-specific Yahoo feed off non-BTC crypto symbols (e.g. ETHUSDT, SOLUSDT, DOGEUSDT)
    if mkt_u == "CRYPTO" and sym_u and not sym_u.startswith("BTC"):
        sources = [s for s in sources if s["name"] != "Yahoo Finance BTC"]
    _MARKET_GNEWS_QUERIES = {
        "GLOBAL": ("S&P 500 Nasdaq Federal Reserve markets when:3d", "US", "US:en"),
        "FOREX": ("EUR USD forex DXY dollar central bank when:3d", "US", "US:en"),
        "COMMODITY": ("gold crude oil OPEC silver copper natural gas when:3d", "US", "US:en"),
        "CRYPTO": ("Bitcoin Ethereum crypto ETF when:2d", "US", "US:en"),
    }
    if mkt_u in ("NSE_EQUITY", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS") or sym_u or mkt_u in _MARKET_GNEWS_QUERIES:
        clean_hint = _GOOGLE_QUERY_HINTS.get(sym_u)
        if clean_hint:
            query = f"{clean_hint} when:7d"
            gl, ceid = ("IN", "IN:en") if mkt_u in ("NSE_EQUITY", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS") else ("US", "US:en")
        elif mkt_u in ("NSE_EQUITY", "ORDERBLOCK", "FNO") and sym_u:
            query = f"{sym_u.replace('.NS', '')} NSE stock India when:7d"
            gl, ceid = "IN", "IN:en"
        elif sym_u:
            query = f"{sym_u} market news when:7d"
            gl, ceid = ("IN", "IN:en") if mkt_u in ("NSE_EQUITY", "INDEX_FUTURES", "ORDERBLOCK", "FNO", "INDEX_MOVERS") else ("US", "US:en")
        elif mkt_u in _MARKET_GNEWS_QUERIES:
            query, gl, ceid = _MARKET_GNEWS_QUERIES[mkt_u]
        else:
            query = "RBI NIFTY India markets when:7d"
            gl, ceid = "IN", "IN:en"
        sources.append({
            "name": "Google News RSS",
            "url": f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-{gl}&gl={gl}&ceid={ceid}",
            "category": "AGGREGATED_NEWS",
            "reliability": 0.72,
            "markets": ("ALL",),
        })

    now_mono = time.monotonic()
    headers = {"User-Agent": "Mozilla/5.0 TradeAI-PRO/1.2 (paper-research-reader)"}
    for src in sources:
        name = src["name"]
        url = src["url"]
        cd_until = _SOURCE_COOLDOWN_UNTIL.get(name, 0.0)
        if cd_until > now_mono:
            source_health[name] = "COOLDOWN_429"
            continue
        with _RSS_CACHE_LOCK:
            cached = _RSS_URL_CACHE.get(url)
            if cached and (now_mono - cached[0]) < _RSS_CACHE_TTL_SEC:
                collected.extend(cached[1])
                source_health[name] = cached[2]
                continue
        try:
            resp = httpx.get(url, headers=headers, timeout=timeout_sec, follow_redirects=True, verify=True)
            if resp.status_code == 429:
                _SOURCE_COOLDOWN_UNTIL[name] = now_mono + _COOLDOWN_429_SEC
                source_health[name] = "HTTP_429_COOLDOWN"
                continue
            if resp.status_code != 200 or not resp.text:
                source_health[name] = f"HTTP_{resp.status_code}"
                continue
            parsed = _parse_rss_xml(resp.text, name, src["category"], float(src["reliability"]))
            status_val = "OK" if parsed else "EMPTY"
            with _RSS_CACHE_LOCK:
                if len(_RSS_URL_CACHE) >= _RSS_CACHE_MAX and url not in _RSS_URL_CACHE:
                    oldest_url = min(_RSS_URL_CACHE.items(), key=lambda kv: kv[1][0])[0]
                    _RSS_URL_CACHE.pop(oldest_url, None)
                _RSS_URL_CACHE[url] = (now_mono, parsed, status_val)
            collected.extend(parsed)
            source_health[name] = status_val
        except Exception as exc:
            logger.debug("[NewsSources] %s failed: %s", name, exc)
            source_health[name] = "UNAVAILABLE"

    return collected, source_health
