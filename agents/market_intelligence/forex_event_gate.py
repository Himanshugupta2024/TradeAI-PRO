"""
Free Macro-RSS Event Blackout Gate for Paper-Only Forex Analysis.

Reuses `global_macro_fetcher` (keyless Google News RSS streams) to flag
high-impact central-bank / inflation headline windows without paid RapidAPI keys.

Honesty contracts:
  - Never flags `CLEAR` when live RSS failed and static fallback headlines loaded;
    returns `event_risk="UNAVAILABLE"` instead.
  - Only flags `EVENT_RISK_SKIP` when `feed_source == "LIVE"` AND a headline
    matching the pair's currency catalysts is dated within `lookback_hours`.
  - Strictly informational / paper-only (zero live broker integration).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

_CURRENCY_CATALYSTS: dict[str, tuple[str, ...]] = {
    "USD": ("fomc", "federal reserve", "fed rate", "powell", "us cpi", "nonfarm", "nfp", "payroll", "fed decision"),
    "INR": ("rbi", "repo rate", "monetary policy committee", "mpc", "india cpi", "india inflation", "reserve bank"),
    "EUR": ("ecb", "european central bank", "lagarde", "eurozone cpi", "euro area inflation"),
    "GBP": ("bank of england", "boe", "bailey", "uk cpi", "uk inflation"),
    "JPY": ("bank of japan", "boj", "ueda", "japan intervention", "yen intervention"),
    "AUD": ("reserve bank of australia", "rba", "australia cpi"),
    "CAD": ("bank of canada", "boc", "canada cpi"),
    "CHF": ("swiss national bank", "snb"),
}
_DEFAULT_GLOBAL_CATALYSTS: tuple[str, ...] = ("fomc", "fed rate", "federal reserve", "rbi", "repo rate", "cpi")


def _parse_headline_date(pub_date: str) -> Optional[datetime]:
    raw = str(pub_date or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ("%a, %d %b %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw[:16].strip(), fmt)
            return dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
    return None


def _extract_currencies(symbol: Optional[str]) -> List[str]:
    if not symbol:
        return []
    clean = str(symbol).strip().upper().replace("_", "/").replace("-", "/")
    if "/" in clean:
        parts = [p for p in clean.split("/") if len(p) == 3 and p.isalpha()]
        return parts[:2]
    if len(clean) == 6 and clean.isalpha():
        return [clean[:3], clean[3:]]
    return []


def assess_forex_event_blackout(
    symbol: Optional[str] = None,
    *,
    news_items: Optional[Iterable[Any]] = None,
    feed_source: Optional[str] = None,
    lookback_hours: float = 36.0,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Evaluate high-impact macro event risk for a Forex pair (or global USD/INR desk).
    Returns:
      event_risk: "CLEAR" | "EVENT_RISK_SKIP" | "UNAVAILABLE"
    """
    if news_items is None or feed_source is None:
        try:
            from agents.market_intelligence.global_macro_fetcher import get_global_macro_fetcher
            intel = get_global_macro_fetcher().get_intelligence(force_refresh=False)
            news_items = list(getattr(intel, "breaking_news", None) or [])
            feed_source = str(getattr(intel, "feed_source", "FALLBACK") or "FALLBACK").upper()
        except Exception as exc:
            logger.debug("[ForexEventGate] Macro fetcher unavailable: %s", exc)
            return {
                "event_risk": "UNAVAILABLE",
                "event_source": "RSS_FETCH_ERROR",
                "allow_paper_entry": True,
                "reason": "Live macro RSS unavailable; treat event risk manually before entry.",
                "matched_headlines": [],
                "paper_only": True,
            }

    src = str(feed_source or "FALLBACK").upper()
    if src != "LIVE":
        return {
            "event_risk": "UNAVAILABLE",
            "event_source": "FALLBACK_RSS",
            "allow_paper_entry": True,
            "reason": "Macro RSS returned fallback data; event blackout cannot be verified automatically.",
            "matched_headlines": [],
            "paper_only": True,
        }

    ccys = _extract_currencies(symbol)
    keywords: List[str] = []
    for c in ccys:
        keywords.extend(_CURRENCY_CATALYSTS.get(c, ()))
    if not keywords:
        keywords = list(_DEFAULT_GLOBAL_CATALYSTS)
    kw_set = tuple(dict.fromkeys(keywords))

    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    matched: List[Dict[str, str]] = []
    for item in news_items:
        title = item.get("title", "") if isinstance(item, dict) else getattr(item, "title", "")
        pub_raw = item.get("pub_date", "") if isinstance(item, dict) else getattr(item, "pub_date", "")
        category = item.get("category", "") if isinstance(item, dict) else getattr(item, "category", "")
        t_low = str(title or "").lower()
        if not t_low:
            continue
        hit_kw = next((kw for kw in kw_set if kw in t_low), None)
        if not hit_kw:
            continue
        pub_dt = _parse_headline_date(str(pub_raw or ""))
        if pub_dt is None:
            continue
        age_hours = (ref - pub_dt).total_seconds() / 3600.0
        if -12.0 <= age_hours <= float(lookback_hours):
            matched.append({
                "keyword": hit_kw.upper(),
                "category": str(category or "MACRO"),
                "title": str(title)[:180],
                "pub_date": str(pub_raw or "")[:24],
            })

    if matched:
        return {
            "event_risk": "EVENT_RISK_SKIP",
            "event_source": "GOOGLE_NEWS_RSS_LIVE",
            "allow_paper_entry": False,
            "reason": f"Recent high-impact macro catalyst ({matched[0]['keyword']}) detected within {int(lookback_hours)}h.",
            "matched_headlines": matched[:3],
            "paper_only": True,
        }

    return {
        "event_risk": "CLEAR",
        "event_source": "GOOGLE_NEWS_RSS_LIVE",
        "allow_paper_entry": True,
        "reason": "No recent central-bank or CPI catalyst headlines matched in live RSS.",
        "matched_headlines": [],
        "paper_only": True,
    }
