"""Deterministic, Explainable News Sentiment & Impact Scorer (No Paid APIs)."""
from __future__ import annotations

import re
from typing import Any, Dict, List


def _word_pos(text: str, phrase: str) -> int:
    m = re.search(rf"\b{re.escape(phrase)}\b", text)
    return m.start() if m else -1


def _has_word(text: str, phrase: str) -> bool:
    return _word_pos(text, phrase) >= 0

_BULLISH_TERMS: Dict[str, float] = {
    "rally": 0.45, "rallies": 0.45, "surge": 0.5, "surges": 0.5, "soar": 0.5, "soars": 0.5,
    "breakout": 0.45, "beats estimate": 0.55, "beats expectations": 0.55, "rebound": 0.4, "rebounds": 0.4,
    "jump": 0.4, "jumps": 0.4, "climb": 0.35, "climbs": 0.35, "record high": 0.45, "all-time high": 0.5,
    "rate cut": 0.5, "cuts rates": 0.5, "dovish": 0.4, "inflow": 0.35, "inflows": 0.4, "approval": 0.5,
    "etf approved": 0.65, "spot etf": 0.3, "upgrade": 0.4, "buyback": 0.4, "strong earnings": 0.55,
    "guidance raised": 0.55, "accumulation": 0.35, "short squeeze": 0.45, "bullish": 0.4,
    "cooling inflation": 0.4, "disinflation": 0.35, "growth accelerates": 0.4, "profit jumps": 0.5,
    "partnership": 0.3, "adoption": 0.3, "recovery": 0.35, "gains": 0.3,
}

_BEARISH_TERMS: Dict[str, float] = {
    "crash": 0.6, "crashes": 0.6, "plunge": 0.55, "plunges": 0.55, "dump": 0.5, "tumble": 0.5, "tumbles": 0.5,
    "selloff": 0.45, "sell-off": 0.45, "decline": 0.4, "declines": 0.4, "slump": 0.45, "slumps": 0.45,
    "drop": 0.35, "drops": 0.35, "falls": 0.35, "falling": 0.35, "hawkish": 0.45, "rate hike": 0.5,
    "hack": 0.75, "hacked": 0.75, "exploit": 0.75, "liquidation": 0.45, "liquidations": 0.5,
    "outage": 0.55, "halted": 0.55, "lawsuit": 0.5, "sec charges": 0.65, "fraud": 0.75,
    "insolvency": 0.8, "bankruptcy": 0.85, "resignation": 0.45, "misses estimate": 0.55,
    "profit falls": 0.5, "guidance cut": 0.55, "downgrade": 0.45, "ban": 0.6, "crackdown": 0.55,
    "sanctions": 0.5, "tariff": 0.4, "tariffs": 0.4, "inflation rises": 0.45, "outflow": 0.35,
    "outflows": 0.4, "bearish": 0.4, "sebi order": 0.6, "forensic": 0.65, "delisting": 0.6,
    "breakdown": 0.45, "warning": 0.3,
}

_CRITICAL_IMPACT_TERMS: tuple[str, ...] = (
    "fomc", "federal open market committee", "interest rate", "rate decision", "rate hike", "rate cut", "rbi policy", "repo rate", "mpc",
    "hack", "hacked", "exploit", "bankruptcy", "insolvency", "sebi order", "sec charges", "emergency",
    "war", "halt", "exchange outage", "ban", "cpi", "nfp", "nonfarm", "gdp", "ppi", "inflation",
)

_RETROSPECTIVE_HACK_SUMMARY_RE = re.compile(
    r"\b(?:hack|exploit)\s+losses\s+(?:fall|fell|drop|dropped|decline|declined|slip|slipped|ease|eased|down)\b",
    re.IGNORECASE,
)

# Relief phrasing where a bearish noun (selling/outflows/losses) is declining rather than worsening
_EASING_PRESSURE_RE = re.compile(
    r"\b(?:selling|outflows?|losses?|liquidations?|pressure)\s+(?:fall|falls|fell|drop|drops|dropped|decline|declines|declined|ease|eases|eased|slow|slows|slowed|cool|cools|cooled)\b",
    re.IGNORECASE,
)

_HIGH_IMPACT_TERMS: tuple[str, ...] = (
    "earnings", "quarterly results", "guidance", "etf", "opec", "eia inventory", "boe",
    "ecb", "boj", "powell", "rbi", "resignation", "merger", "delisting", "regulation",
    "tariff", "tariffs", "liquidation", "liquidations", "sanctions", "inflows", "outflows",
)

_MEDIUM_IMPACT_TERMS: tuple[str, ...] = (
    "upgrade", "downgrade", "buyback", "dividend", "inflow", "outflow", "analyst",
    "launch", "partnership", "listing", "forecast", "split", "bonus",
)


def classify_news_item(
    title: str,
    summary: str = "",
    *,
    source_reliability: float = 0.7,
    age_hours: float | None = None,
    symbol_matched: bool = False,
) -> Dict[str, Any]:
    """Classify sentiment, impact, relevance, freshness, and provide human-readable reasoning."""
    text = f"{str(title or '')} {str(summary or '')}".lower().strip()
    if not text:
        return {
            "sentiment": "UNKNOWN",
            "sentiment_score": 0.0,
            "impact": "LOW_IMPACT",
            "impact_score": 0.0,
            "relevance_score": 0.0,
            "freshness_score": 0.0,
            "confidence": 0.0,
            "matched_bullish": [],
            "matched_bearish": [],
            "reason": "Empty headline text.",
        }

    def _is_negated(term: str) -> bool:
        pos = _word_pos(text, term)
        if pos < 0:
            return False
        prefix = text[max(0, pos - 16) : pos]
        return any(neg in prefix for neg in ("not ", "no ", "avoids ", "avoid ", "denies ", "fails to ", "without ", "halts "))

    bull_hits: List[str] = []
    bear_hits: List[str] = []
    bull_sum = 0.0
    bear_sum = 0.0
    for k, wt in _BULLISH_TERMS.items():
        if _has_word(text, k):
            if _is_negated(k):
                bear_hits.append(f"not {k}")
                bear_sum += wt * 0.6
            else:
                bull_hits.append(k)
                bull_sum += wt
    for k, wt in _BEARISH_TERMS.items():
        if _has_word(text, k):
            if _is_negated(k):
                bull_hits.append(f"no {k}")
                bull_sum += wt * 0.5
            elif k in ("falls", "falling", "drop", "drops", "decline", "declines", "outflows", "outflow", "liquidations", "liquidation") and _EASING_PRESSURE_RE.search(text):
                bull_hits.append(f"{k} easing")
                bull_sum += 0.20
            else:
                bear_hits.append(k)
                bear_sum += wt

    net_raw = bull_sum - bear_sum
    net_score = round(max(-1.0, min(1.0, net_raw)), 3)

    if bull_hits and bear_hits and abs(net_raw) < 0.35:
        sentiment = "MIXED"
    elif net_raw >= 0.25:
        sentiment = "BULLISH"
    elif net_raw <= -0.25:
        sentiment = "BEARISH"
    else:
        sentiment = "NEUTRAL"

    crit_hits = [k for k in _CRITICAL_IMPACT_TERMS if _has_word(text, k)]
    is_retro_hack_drop = (
        bool(crit_hits)
        and all(k in ("hack", "exploit") for k in crit_hits)
        and bool(_RETROSPECTIVE_HACK_SUMMARY_RE.search(text))
    )
    if crit_hits and not is_retro_hack_drop:
        impact = "CRITICAL"
        impact_score = 0.95
    elif is_retro_hack_drop or any(_has_word(text, k) for k in _HIGH_IMPACT_TERMS):
        impact = "HIGH_IMPACT"
        impact_score = 0.75
    elif any(_has_word(text, k) for k in _MEDIUM_IMPACT_TERMS):
        impact = "MEDIUM_IMPACT"
        impact_score = 0.50
    else:
        impact = "LOW_IMPACT"
        impact_score = 0.25

    if age_hours is None:
        freshness = 0.0
    elif age_hours < 0:
        freshness = 0.0
    elif age_hours <= 6:
        freshness = 1.0
    elif age_hours <= 24:
        freshness = 0.75
    elif age_hours <= 72:
        freshness = 0.45
    else:
        freshness = 0.15

    rel = round(min(1.0, (0.55 if symbol_matched else 0.25) + impact_score * 0.45), 3)
    conf = round(min(0.95, max(0.0, source_reliability * 0.45 + (0.35 if (bull_hits or bear_hits) else 0.10) + freshness * 0.20)), 3)

    parts = []
    if bull_hits:
        parts.append(f"bullish cues ({', '.join(bull_hits[:3])})")
    if bear_hits:
        parts.append(f"bearish cues ({', '.join(bear_hits[:3])})")
    reason = f"Deterministic rule match: {'; '.join(parts)}." if parts else "No directional catalyst keywords matched."

    return {
        "sentiment": sentiment,
        "sentiment_score": net_score,
        "impact": impact,
        "impact_score": impact_score,
        "relevance_score": rel,
        "freshness_score": round(freshness, 3),
        "confidence": conf,
        "matched_bullish": bull_hits,
        "matched_bearish": bear_hits,
        "reason": reason,
    }
