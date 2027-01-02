"""Unified News & Event Intelligence Engine (Paper-Only, Zero Fabricated Data).

Features:
- Collects & normalizes headlines from verified free public RSS sources.
- Deduplicates repeated headlines via normalized token fingerprint.
- Scores deterministic sentiment, impact, relevance, freshness, reliability.
- Maps news to markets/symbols (`news_asset_mapping.py`).
- Evaluates scheduled & breaking event risk windows (`economic_calendar.py`).
- Strictly enforces point-in-time `as_of_utc` filtering (prevents future news
  leakage during historical backtesting).
- Cached in memory (`TTL=300s`) so risk/chart paths never block on HTTP.
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from agents.market_intelligence.economic_calendar import (
    EconomicEvent,
    evaluate_event_risk_window,
)
from agents.market_intelligence.news_asset_mapping import map_headline_to_assets
from agents.market_intelligence.news_sentiment import classify_news_item
from agents.market_intelligence.news_sources import fetch_public_rss_news

_CACHE_LOCK = threading.Lock()
_NEWS_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
DEFAULT_CACHE_TTL_SEC = 300.0
MAX_CACHE_ENTRIES = 64
DEFAULT_STALE_HOURS = 72.0


# Filter personal-finance inheritance stories & retail clickbait so trader news stays signal-dense
_LOW_SIGNAL_FLUFF_RE = re.compile(
    r"(?:\bher late (?:mother|father|brother|sister|husband|wife|uncle|aunt)\b"
    r"|\bhis late (?:mother|father|brother|sister|husband|wife|uncle|aunt)\b"
    r"|\bcould\s+\$[\d,]+(?:\.\d+)?\s+in\s+.{1,45}\s+become\s+\$[\d,]+"
    r"|\bif you (?:had\s+)?invested\s+\$[\d,]+"
    r"|\$1 million for ten years\b"
    r"|\bkept\s+\d+\s+gold coins in a box\b)",
    re.IGNORECASE,
)


def _is_low_signal_fluff(headline: str) -> bool:
    return bool(_LOW_SIGNAL_FLUFF_RE.search(str(headline or "")))


def _fingerprint(headline: str) -> str:
    clean = re.sub(r"[^a-z0-9\s]", "", str(headline or "").lower())
    tokens = [t for t in clean.split() if len(t) > 2 and t not in ("the", "and", "for", "with", "from", "that", "into")]
    return " ".join(tokens[:10])


def _parse_dt(val: Any) -> Optional[datetime]:
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def normalize_and_verify_news(
    raw_items: Iterable[Dict[str, Any]],
    *,
    market: str = "",
    symbol: str = "",
    as_of_utc: Optional[datetime] = None,
    stale_hours: float = DEFAULT_STALE_HOURS,
) -> Dict[str, Any]:
    """
    Deduplicate, verify timestamps/URLs, score sentiment/impact, and strictly
    exclude any item published after `as_of_utc` (zero future leakage).
    """
    ref = as_of_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ref = ref.astimezone(timezone.utc)
    collected_iso = ref.isoformat()

    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    seen_fp: set[str] = set()
    verified_items: List[Dict[str, Any]] = []
    skipped_invalid = 0
    skipped_future = 0
    skipped_dup = 0
    noise_filtered = 0

    for row in raw_items or []:
        if not isinstance(row, dict):
            skipped_invalid += 1
            continue
        headline = str(row.get("headline") or row.get("title") or "").strip()
        src = str(row.get("source") or "").strip()
        url = str(row.get("source_url") or row.get("link") or "").strip()
        if not headline or not src or not url or not url.startswith(("http://", "https://")):
            skipped_invalid += 1
            continue
        if _is_low_signal_fluff(headline):
            noise_filtered += 1
            continue

        pub_dt = _parse_dt(row.get("published_at_utc") or row.get("pub_date"))
        if pub_dt is not None and pub_dt > ref:
            skipped_future += 1
            continue

        fp = _fingerprint(headline)
        if fp and fp in seen_fp:
            skipped_dup += 1
            continue
        if fp:
            seen_fp.add(fp)

        age_hours: Optional[float] = (ref - pub_dt).total_seconds() / 3600.0 if pub_dt is not None else None
        is_stale = (age_hours is None) or (age_hours > stale_hours)

        mapped = map_headline_to_assets(
            f"{headline} {row.get('summary') or ''}",
            default_symbol=sym_u,
            default_market=mkt_u,
        )
        _ALIAS_GROUPS = {
            "GC=F": {"GOLD", "GC=F", "XAUUSDT"},
            "SI=F": {"SILVER", "SI=F", "XAGUSDT"},
            "CL=F": {"CRUDEOIL", "CL=F", "CLUSDT"},
            "BZ=F": {"BRENT", "CRUDEOIL", "BZ=F", "BZUSDT"},
            "NG=F": {"NATURALGAS", "NG=F", "NATGASUSDT"},
            "HG=F": {"COPPER", "HG=F", "COPPERUSDT"},
            "^NSEI": {"NIFTY", "^NSEI"},
            "^NSEBANK": {"BANKNIFTY", "NIFTY", "^NSEBANK"},
        }
        mapped_assets = set(mapped["assets"])
        sym_aliases = set(_ALIAS_GROUPS.get(sym_u, ()))
        if "/" in sym_u:
            sym_aliases.update(p.strip() for p in sym_u.split("/") if len(p.strip()) >= 3)
        sym_matched = (
            (not sym_u)
            or (sym_u in mapped_assets)
            or bool(sym_aliases & mapped_assets)
            or any(sym_u.startswith(a[:3]) for a in mapped_assets if len(a) >= 3 and a not in ("UNKNOWN", "CRYPTO_MARKET"))
        )
        rel = float(row.get("source_reliability") or 0.70)
        scored = classify_news_item(
            headline,
            str(row.get("summary") or ""),
            source_reliability=rel,
            age_hours=age_hours,
            symbol_matched=sym_matched,
        )

        verified_items.append({
            "headline": headline,
            "source": src,
            "source_url": url,
            "published_at_utc": pub_dt.isoformat() if pub_dt is not None else None,
            "collected_at_utc": collected_iso,
            "event_timestamp_utc": row.get("event_timestamp_utc"),
            "markets": mapped["markets"],
            "assets": mapped["assets"],
            "category": str(row.get("category") or "GENERAL").upper(),
            "impact": scored["impact"],
            "impact_score": scored["impact_score"],
            "sentiment": scored["sentiment"],
            "sentiment_score": scored["sentiment_score"],
            "relevance_score": scored["relevance_score"],
            "source_reliability": round(rel, 3),
            "freshness_score": scored["freshness_score"],
            "confidence": scored["confidence"],
            "verification_status": str(row.get("verification_status") or "UNVERIFIED").upper(),
            "is_stale": is_stale,
            "symbol_matched": bool(sym_matched),
            "age_hours": round(age_hours, 1) if age_hours is not None else None,
            "reason": scored["reason"],
        })

    # Sort freshest & highest-priority headlines first
    verified_items.sort(
        key=lambda x: (
            1 if x["is_stale"] else 0,
            -(float(x["impact_score"]) * float(x["relevance_score"]) * max(0.15, float(x["freshness_score"])) * float(x["source_reliability"])),
        )
    )

    # Prefer symbol-matched fresh headlines for aggregation so unrelated coin/macro news does not dilute sentiment.
    fresh_items = [it for it in verified_items if not it["is_stale"]]
    matched_fresh = [it for it in fresh_items if it.get("symbol_matched")]
    agg_source = matched_fresh if (sym_u and matched_fresh) else fresh_items
    aggregation_scope = "SYMBOL_MATCHED" if (sym_u and matched_fresh) else ("MARKET_WIDE_FALLBACK" if fresh_items else "NONE")
    if not agg_source:
        agg_sentiment = "UNKNOWN"
        agg_score = 0.0
        agg_impact = "UNKNOWN"
    else:
        pos_n = sum(1 for it in agg_source if it["sentiment"] == "BULLISH")
        neg_n = sum(1 for it in agg_source if it["sentiment"] == "BEARISH")
        w_sum = 0.0
        ws_sum = 0.0
        for it in agg_source:
            wt = max(
                0.05,
                (0.5 + 0.5 * float(it["impact_score"]))
                * (0.5 + 0.5 * float(it["relevance_score"]))
                * max(0.25, float(it["freshness_score"]))
                * max(0.3, float(it["source_reliability"])),
            )
            w_sum += wt
            ws_sum += wt * float(it["sentiment_score"])
        avg_s = (ws_sum / w_sum) if w_sum > 0 else 0.0
        agg_score = round(avg_s, 3)
        if pos_n > 0 and neg_n > 0 and abs(avg_s) < 0.25:
            agg_sentiment = "MIXED"
        elif avg_s >= 0.18:
            agg_sentiment = "BULLISH"
        elif avg_s <= -0.18:
            agg_sentiment = "BEARISH"
        else:
            agg_sentiment = "NEUTRAL"

        rank = {"CRITICAL": 0, "HIGH_IMPACT": 1, "MEDIUM_IMPACT": 2, "LOW_IMPACT": 3}
        agg_impact = sorted(agg_source, key=lambda x: rank.get(x["impact"], 4))[0]["impact"]

    return {
        "items": verified_items,
        "count": len(verified_items),
        "fresh_count": len(fresh_items),
        "symbol_matched_count": len(matched_fresh),
        "aggregation_scope": aggregation_scope,
        "aggregate_sentiment": agg_sentiment,
        "aggregate_sentiment_score": agg_score,
        "aggregate_impact": agg_impact,
        "dedup_skipped": skipped_dup,
        "invalid_skipped": skipped_invalid,
        "future_leak_blocked": skipped_future,
        "noise_filtered": noise_filtered,
        "as_of_utc": collected_iso,
        "paper_only": True,
    }


def get_market_news_intelligence(
    *,
    market: str = "CRYPTO",
    symbol: str = "",
    as_of_utc: Optional[datetime] = None,
    force_refresh: bool = False,
    raw_items_override: Optional[Iterable[Dict[str, Any]]] = None,
    events_override: Optional[Iterable[EconomicEvent | Dict[str, Any]]] = None,
    cache_ttl_sec: float = DEFAULT_CACHE_TTL_SEC,
) -> Dict[str, Any]:
    """
    Unified cached entry point returning news + sentiment + economic event risk.
    Gracefully returns `DATA_UNAVAILABLE` if live providers fail — zero mock data.
    """
    mkt_u = str(market or "CRYPTO").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    cache_key = (mkt_u, sym_u)

    if raw_items_override is None and as_of_utc is None and not force_refresh:
        with _CACHE_LOCK:
            hit = _NEWS_CACHE.get(cache_key)
            if hit and (time.monotonic() - hit[0]) < cache_ttl_sec:
                return hit[1]

    if raw_items_override is not None:
        raw_items = list(raw_items_override)
        source_health = {"OVERRIDE": "OK"}
        news_available = True
    else:
        try:
            raw_items, source_health = fetch_public_rss_news(market=mkt_u, symbol=sym_u)
            news_available = any(v == "OK" for v in source_health.values())
        except Exception as exc:
            raw_items = []
            source_health = {"RSS_ERROR": str(exc)[:80]}
            news_available = False

    norm = normalize_and_verify_news(
        raw_items,
        market=mkt_u,
        symbol=sym_u,
        as_of_utc=as_of_utc,
    )
    event_risk = evaluate_event_risk_window(
        market=mkt_u,
        symbol=sym_u,
        as_of_utc=as_of_utc,
        events=events_override,
        breaking_items=norm["items"],
        news_available=news_available and norm["fresh_count"] > 0,
    )

    if raw_items_override is None and as_of_utc is None and (
        event_risk.get("action") == "EVENT_BLACKOUT" or str(event_risk.get("impact") or "").upper() == "CRITICAL"
    ):
        import os as _os

        if not _os.getenv("PYTEST_CURRENT_TEST") or _os.getenv("TELEGRAM_USE_OUTBOX_IN_TESTS") == "1":
            try:
                from agents.notifications.monitors import notify_news_risk

                active_evs = event_risk.get("active_events") or []
                breaking = event_risk.get("breaking_hits") or []
                top_headline = ""
                if active_evs and isinstance(active_evs[0], dict):
                    top_headline = str(active_evs[0].get("title") or "").strip()
                elif breaking and isinstance(breaking[0], dict):
                    top_headline = str(breaking[0].get("headline") or breaking[0].get("title") or "").strip()
                if not top_headline:
                    top_headline = str(event_risk.get("reason") or "Critical event blackout").strip()
                notify_news_risk(
                    symbol=sym_u or mkt_u,
                    market=mkt_u,
                    headline=top_headline[:220],
                    impact=str(event_risk.get("impact") or "CRITICAL").upper(),
                    dispatch_now=False,
                )
            except Exception as _nr_exc:
                logger.debug("[NewsEngine] notify_news_risk skipped: %s", _nr_exc)

    archive_status = "SKIPPED_OVERRIDE"
    if raw_items_override is None and as_of_utc is None:
        try:
            from agents.market_intelligence.news_archive import append_news_snapshot

            now_fetch = datetime.now(timezone.utc)
            to_archive = list(norm["items"])
            # Also archive upcoming/active calendar events with published + fetched UTC timestamps
            for ev in (event_risk.get("upcoming_events") or event_risk.get("events") or []):
                if not isinstance(ev, dict):
                    continue
                ev_title = str(ev.get("title") or ev.get("event") or "").strip()
                ev_src = str(ev.get("source") or event_risk.get("calendar_source") or "CALENDAR").strip()
                ev_url = str(ev.get("source_url") or ev.get("url") or f"calendar://{mkt_u}/{ev_title[:48]}").strip()
                if ev_title:
                    to_archive.append({
                        "headline": ev_title,
                        "source": ev_src,
                        "source_url": ev_url,
                        "published_at_utc": str(ev.get("event_time_utc") or ev.get("published_at_utc") or now_fetch.isoformat()),
                        "event_type": "CALENDAR_EVENT",
                        "impact": str(ev.get("impact") or "HIGH").upper(),
                        "sentiment": "NEUTRAL",
                        "market": mkt_u,
                        "symbol": sym_u,
                    })
            if to_archive:
                from agents.market_intelligence import news_archive as _na_mod
                _arch_arg = None if _na_mod._use_db_backend(None) else _na_mod.DEFAULT_ARCHIVE_PATH
                arch_res = append_news_snapshot(
                    to_archive,
                    market=mkt_u,
                    symbol=sym_u,
                    fetched_at_utc=now_fetch,
                    archive_path=_arch_arg,
                )
                archive_status = str(arch_res.get("status") or "OK")
        except Exception:
            archive_status = "ARCHIVE_ERROR"

    payload = {
        "status": "OK" if (news_available or event_risk["calendar_source"] != "DATA_UNAVAILABLE") else "DATA_UNAVAILABLE",
        "market": mkt_u,
        "symbol": sym_u,
        "source_health": source_health,
        "sentiment": norm["aggregate_sentiment"],
        "sentiment_score": norm["aggregate_sentiment_score"],
        "aggregation_scope": norm["aggregation_scope"],
        "impact": norm["aggregate_impact"],
        "event_risk": event_risk,
        "items": norm["items"][:20],
        "stats": {
            "total_verified": norm["count"],
            "fresh_count": norm["fresh_count"],
            "symbol_matched_count": norm["symbol_matched_count"],
            "dedup_skipped": norm["dedup_skipped"],
            "invalid_skipped": norm["invalid_skipped"],
            "future_leak_blocked": norm["future_leak_blocked"],
            "noise_filtered": norm.get("noise_filtered", 0),
            "archive_status": archive_status,
        },
        "as_of_utc": norm["as_of_utc"],
        "disclaimer": "Deterministic keyword/rule classification on public RSS; not probability of trade success.",
        "paper_only": True,
    }

    if raw_items_override is None and as_of_utc is None:
        with _CACHE_LOCK:
            if len(_NEWS_CACHE) >= MAX_CACHE_ENTRIES and cache_key not in _NEWS_CACHE:
                oldest_key = min(_NEWS_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _NEWS_CACHE.pop(oldest_key, None)
            _NEWS_CACHE[cache_key] = (time.monotonic(), payload)
    return payload
