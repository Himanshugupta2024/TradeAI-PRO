"""Economic Event Calendar & Configurable Pre/Post Event Risk Engine.

Zero fabricated events:
- Reads scheduled events strictly from caller-supplied list or optional local JSON
  file (`config/economic_events.json` if present) + live parsed headlines tagged
  as `BREAKING` (never pretends static guesses are official calendar dates).
- Distinguishes `SCHEDULED` vs `BREAKING`.
- Never widens existing SL or increases size for bullish news.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = _ROOT / "config" / "economic_events.json"

DEFAULT_WINDOWS_MIN: Dict[str, tuple[int, int]] = {
    "CRITICAL": (60, 45),
    "HIGH_IMPACT": (30, 30),
    "MEDIUM_IMPACT": (15, 15),
    "LOW_IMPACT": (0, 0),
}


@dataclass(frozen=True)
class EconomicEvent:
    event_id: str
    title: str
    event_type: str  # "SCHEDULED" | "BREAKING"
    impact: str      # "LOW_IMPACT" | "MEDIUM_IMPACT" | "HIGH_IMPACT" | "CRITICAL"
    timestamp_utc: str
    currencies: List[str]
    markets: List[str]
    source: str
    source_url: str = ""
    pre_window_min: int = 30
    post_window_min: int = 30


def _parse_iso_utc(val: Any) -> Optional[datetime]:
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


def load_configured_events(path: Path = DEFAULT_CALENDAR_PATH) -> tuple[List[EconomicEvent], str]:
    """Load verified user/config-supplied calendar events (never fabricates dates)."""
    if not path.exists():
        return [], "DATA_UNAVAILABLE"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.get("events", raw) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return [], "DATA_UNAVAILABLE"
        out: List[EconomicEvent] = []
        for idx, row in enumerate(items):
            if not isinstance(row, dict):
                continue
            ts = _parse_iso_utc(row.get("timestamp_utc"))
            if ts is None:
                continue
            imp = str(row.get("impact") or "HIGH_IMPACT").upper()
            if imp not in DEFAULT_WINDOWS_MIN:
                imp = "HIGH_IMPACT"
            pre_d, post_d = DEFAULT_WINDOWS_MIN[imp]
            out.append(
                EconomicEvent(
                    event_id=str(row.get("event_id") or f"evt-{idx}"),
                    title=str(row.get("title") or "Macro Event"),
                    event_type="SCHEDULED",
                    impact=imp,
                    timestamp_utc=ts.isoformat(),
                    currencies=[str(c).upper() for c in (row.get("currencies") or [])],
                    markets=[str(m).upper() for m in (row.get("markets") or [])],
                    source=str(row.get("source") or "CONFIG_CALENDAR"),
                    source_url=str(row.get("source_url") or ""),
                    pre_window_min=int(row.get("pre_window_min", pre_d)),
                    post_window_min=int(row.get("post_window_min", post_d)),
                )
            )
        return out, "LIVE_CONFIG"
    except Exception:
        return [], "DATA_UNAVAILABLE"


def evaluate_event_risk_window(
    *,
    market: str,
    symbol: str = "",
    as_of_utc: Optional[datetime] = None,
    events: Optional[Iterable[EconomicEvent | Dict[str, Any]]] = None,
    breaking_items: Optional[Iterable[Dict[str, Any]]] = None,
    news_available: bool = False,
) -> Dict[str, Any]:
    """
    Determine pre/post event risk action at `as_of_utc`.
    Actions: NORMAL_RISK | REDUCED_RISK | NO_NEW_TRADE | EVENT_BLACKOUT | DATA_UNAVAILABLE
    """
    ref = (as_of_utc or datetime.now(timezone.utc))
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ref = ref.astimezone(timezone.utc)

    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()

    if events is None:
        ev_list, cal_source = load_configured_events()
    else:
        ev_list = []
        for e in events:
            if isinstance(e, EconomicEvent):
                ev_list.append(e)
            elif isinstance(e, dict) and _parse_iso_utc(e.get("timestamp_utc")):
                imp = str(e.get("impact") or "HIGH_IMPACT").upper()
                pre_d, post_d = DEFAULT_WINDOWS_MIN.get(imp, (30, 30))
                ev_list.append(
                    EconomicEvent(
                        event_id=str(e.get("event_id") or "ext"),
                        title=str(e.get("title") or "Event"),
                        event_type=str(e.get("event_type") or "SCHEDULED").upper(),
                        impact=imp if imp in DEFAULT_WINDOWS_MIN else "HIGH_IMPACT",
                        timestamp_utc=_parse_iso_utc(e["timestamp_utc"]).isoformat(),
                        currencies=[str(c).upper() for c in (e.get("currencies") or [])],
                        markets=[str(m).upper() for m in (e.get("markets") or [])],
                        source=str(e.get("source") or "CALLER_SUPPLIED"),
                        source_url=str(e.get("source_url") or ""),
                        pre_window_min=int(e.get("pre_window_min", pre_d)),
                        post_window_min=int(e.get("post_window_min", post_d)),
                    )
                )
        cal_source = "CALLER_SUPPLIED"

    active_matches: List[Dict[str, Any]] = []
    upcoming: List[Dict[str, Any]] = []

    for ev in ev_list:
        ts = _parse_iso_utc(ev.timestamp_utc)
        if ts is None:
            continue
        # Market/currency relevance filter
        mkt_match = (not ev.markets) or (mkt_u in ev.markets) or ("ALL" in ev.markets)
        ccy_match = (not ev.currencies) or any(c in sym_u for c in ev.currencies)
        if not (mkt_match or ccy_match):
            continue

        mins_to_event = (ts - ref).total_seconds() / 60.0
        # Inside [ -post_window, +pre_window ]
        if -ev.post_window_min <= mins_to_event <= ev.pre_window_min:
            active_matches.append({**asdict(ev), "minutes_to_event": round(mins_to_event, 1)})
        elif 0 < mins_to_event <= 24 * 60:
            upcoming.append({**asdict(ev), "minutes_to_event": round(mins_to_event, 1)})

    # Check breaking live news items strictly published <= as_of_utc (zero look-ahead)
    breaking_risk = None
    breaking_hits: List[Dict[str, Any]] = []
    for item in (breaking_items or []):
        pub = _parse_iso_utc(item.get("published_at_utc"))
        if pub is None or pub > ref:
            continue
        age_min = (ref - pub).total_seconds() / 60.0
        imp = str(item.get("impact") or "LOW_IMPACT").upper()
        if imp in ("CRITICAL", "HIGH_IMPACT") and age_min <= 120:
            breaking_hits.append({
                "title": item.get("headline"),
                "impact": imp,
                "sentiment": item.get("sentiment"),
                "source": item.get("source"),
                "published_at_utc": pub.isoformat(),
                "event_type": "BREAKING",
                "age_minutes": round(age_min, 1),
            })
            if imp == "CRITICAL":
                breaking_risk = "EVENT_BLACKOUT"
            elif breaking_risk is None:
                breaking_risk = "REDUCED_RISK"

    if active_matches:
        top = sorted(active_matches, key=lambda x: {"CRITICAL": 0, "HIGH_IMPACT": 1, "MEDIUM_IMPACT": 2}.get(x["impact"], 3))[0]
        if top["impact"] == "CRITICAL":
            action = "EVENT_BLACKOUT"
        elif top["impact"] == "HIGH_IMPACT":
            action = "NO_NEW_TRADE" if abs(top["minutes_to_event"]) <= 15 else "REDUCED_RISK"
        else:
            action = "REDUCED_RISK"
        return {
            "action": action,
            "event_type": "SCHEDULED",
            "calendar_source": cal_source,
            "impact": top["impact"],
            "reason": f"Scheduled {top['impact']} event '{top['title']}' ({top['minutes_to_event']:+.0f}m from decision time).",
            "active_events": active_matches[:5],
            "upcoming_events": sorted(upcoming, key=lambda x: x["minutes_to_event"])[:5],
            "breaking_hits": breaking_hits[:3],
            "paper_only": True,
        }

    if breaking_risk:
        top_b = breaking_hits[0]
        return {
            "action": breaking_risk,
            "event_type": "BREAKING",
            "calendar_source": cal_source,
            "impact": top_b["impact"],
            "reason": f"Breaking {top_b['impact']} news from {top_b['source']} ({top_b['age_minutes']:.0f}m ago).",
            "active_events": [],
            "upcoming_events": sorted(upcoming, key=lambda x: x["minutes_to_event"])[:5],
            "breaking_hits": breaking_hits[:3],
            "paper_only": True,
        }

    if cal_source == "DATA_UNAVAILABLE" and not news_available:
        return {
            "action": "DATA_UNAVAILABLE",
            "event_type": "NONE",
            "calendar_source": cal_source,
            "impact": "UNKNOWN",
            "reason": "Neither configured economic calendar nor live news feed is available.",
            "active_events": [],
            "upcoming_events": [],
            "breaking_hits": [],
            "paper_only": True,
        }

    return {
        "action": "NORMAL_RISK",
        "event_type": "NONE",
        "calendar_source": cal_source,
        "impact": "LOW_IMPACT",
        "reason": "No active scheduled blackout or breaking critical news window.",
        "active_events": [],
        "upcoming_events": sorted(upcoming, key=lambda x: x["minutes_to_event"])[:5],
        "breaking_hits": [],
        "paper_only": True,
    }
