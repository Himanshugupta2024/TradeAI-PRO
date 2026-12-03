"""
Centralized Quote & Candle Freshness Validation for Dynamic Stock Selection.

Separates exchange timestamps from backend receipt timestamps, integrates
directly with MarketDataRouter, and refuses stale or fabricated quotes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from config import settings
from data.providers.base import MarketQuote


@dataclass(slots=True)
class QuoteFreshnessAssessment:
    symbol: str
    exchange_timestamp: Optional[str]
    backend_received_at: Optional[str]
    quote_age_seconds: Optional[float]
    freshness_status: str  # LIVE | DELAYED | PREMARKET_BASELINE | STALE | UNVERIFIED_TIMESTAMP | MISSING
    provider_source: str
    eligible_for_screening: bool
    eligible_for_live_entry: bool
    rejection_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "exchange_timestamp": self.exchange_timestamp,
            "backend_received_at": self.backend_received_at,
            "quote_age_seconds": round(self.quote_age_seconds, 1) if self.quote_age_seconds is not None else None,
            "freshness_status": self.freshness_status,
            "provider_source": self.provider_source,
            "eligible_for_screening": self.eligible_for_screening,
            "eligible_for_live_entry": self.eligible_for_live_entry,
            "rejection_reason": self.rejection_reason,
        }


def _to_utc_iso(dt: datetime | None) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def assess_quote_freshness(
    symbol: str,
    quote: Optional[MarketQuote],
    *,
    now_utc: datetime | None = None,
    premarket_mode: bool = False,
) -> QuoteFreshnessAssessment:
    """
    Evaluate quote validity & timestamp integrity without fabricating exchange times.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    if quote is None:
        if premarket_mode:
            return QuoteFreshnessAssessment(
                symbol=symbol,
                exchange_timestamp=None,
                backend_received_at=now.isoformat(),
                quote_age_seconds=None,
                freshness_status="PREMARKET_BASELINE",
                provider_source="EOD_BASELINE",
                eligible_for_screening=True,
                eligible_for_live_entry=False,
                rejection_reason="PREMARKET_NO_LIVE_EXECUTION",
            )
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=None,
            backend_received_at=now.isoformat(),
            quote_age_seconds=None,
            freshness_status="MISSING",
            provider_source="UNAVAILABLE",
            eligible_for_screening=False,
            eligible_for_live_entry=False,
            rejection_reason="NO_QUOTE_DATA",
        )

    if not quote.is_valid() or not math.isfinite(quote.price) or quote.price <= 0:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=_to_utc_iso(quote.regular_market_time),
            backend_received_at=_to_utc_iso(quote.fetched_at) or now.isoformat(),
            quote_age_seconds=quote.data_age_seconds,
            freshness_status="MISSING",
            provider_source=str(quote.source or "UNKNOWN"),
            eligible_for_screening=False,
            eligible_for_live_entry=False,
            rejection_reason="INVALID_QUOTE_PRICE_OR_RANGE",
        )

    exch_iso = _to_utc_iso(quote.regular_market_time)
    recv_iso = _to_utc_iso(quote.fetched_at) or now.isoformat()

    age_sec = quote.data_age_seconds
    if age_sec is None and quote.regular_market_time is not None:
        reg_dt = quote.regular_market_time
        if reg_dt.tzinfo is None:
            reg_dt = reg_dt.replace(tzinfo=timezone.utc)
        age_sec = max(0.0, (now - reg_dt.astimezone(timezone.utc)).total_seconds())

    source_u = str(quote.source or "UNKNOWN").upper()
    max_live_age = float(getattr(settings, "SELECTOR_MAX_LIVE_QUOTE_AGE_SEC", 180.0))
    max_delayed_age = float(getattr(settings, "SELECTOR_MAX_DELAYED_QUOTE_AGE_SEC", 1200.0))
    allow_delayed_watch = bool(getattr(settings, "SELECTOR_ALLOW_DELAYED_FOR_WATCHLIST", True))
    require_live_entry = bool(getattr(settings, "SELECTOR_REQUIRE_LIVE_FOR_CONFIRMED_ENTRY", False))

    if quote.stale or "STALE" in source_u:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=exch_iso,
            backend_received_at=recv_iso,
            quote_age_seconds=age_sec,
            freshness_status="STALE",
            provider_source=source_u,
            eligible_for_screening=False,
            eligible_for_live_entry=False,
            rejection_reason="STALE_CACHE_OR_FEED",
        )

    if premarket_mode:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=exch_iso,
            backend_received_at=recv_iso,
            quote_age_seconds=age_sec,
            freshness_status="PREMARKET_BASELINE",
            provider_source=source_u,
            eligible_for_screening=True,
            eligible_for_live_entry=False,
            rejection_reason="PREMARKET_WATCHLIST_ONLY",
        )

    if exch_iso is None or age_sec is None:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=None,
            backend_received_at=recv_iso,
            quote_age_seconds=None,
            freshness_status="UNVERIFIED_TIMESTAMP",
            provider_source=source_u,
            eligible_for_screening=allow_delayed_watch,
            eligible_for_live_entry=False,
            rejection_reason="MISSING_EXCHANGE_TIMESTAMP",
        )

    if age_sec > max_delayed_age:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=exch_iso,
            backend_received_at=recv_iso,
            quote_age_seconds=age_sec,
            freshness_status="STALE",
            provider_source=source_u,
            eligible_for_screening=False,
            eligible_for_live_entry=False,
            rejection_reason=f"QUOTE_AGE_{int(age_sec)}S_EXCEEDS_{int(max_delayed_age)}S",
        )

    is_delayed_feed = ("YAHOO" in source_u or "DELAYED" in source_u or age_sec > max_live_age)
    if is_delayed_feed:
        return QuoteFreshnessAssessment(
            symbol=symbol,
            exchange_timestamp=exch_iso,
            backend_received_at=recv_iso,
            quote_age_seconds=age_sec,
            freshness_status="DELAYED",
            provider_source=source_u,
            eligible_for_screening=allow_delayed_watch,
            eligible_for_live_entry=not require_live_entry,
            rejection_reason=None if not require_live_entry else "DELAYED_FEED_BLOCKED_FOR_ENTRY",
        )

    return QuoteFreshnessAssessment(
        symbol=symbol,
        exchange_timestamp=exch_iso,
        backend_received_at=recv_iso,
        quote_age_seconds=age_sec,
        freshness_status="LIVE",
        provider_source=source_u,
        eligible_for_screening=True,
        eligible_for_live_entry=True,
        rejection_reason=None,
    )
