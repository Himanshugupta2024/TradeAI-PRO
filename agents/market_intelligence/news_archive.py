"""
Append-Only Point-in-Time News & Economic Event Archive (Zero Future Leakage).

Records timestamped live headlines/events as they are fetched so future
backtests gain genuine point-in-time news coverage without fabricating past data.

Safety contracts:
  - Strict `as_of_utc` filtering: replay returns only rows where BOTH
    `published_at_utc <= as_of_utc` AND `fetched_at_utc <= as_of_utc`.
  - Deduplicates repeated headlines by `(source_url, normalized_headline)`.
  - Gracefully returns `{status: "WRITE_UNAVAILABLE"}` on read-only filesystems.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

DEFAULT_ARCHIVE_PATH = Path("reports/news_archive.jsonl")


def _parse_utc(value: Any) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _norm_key(item: Dict[str, Any]) -> Tuple[str, str]:
    url = str(item.get("source_url") or item.get("link") or "").strip().lower()
    hl = re.sub(r"[^a-z0-9\s]", "", str(item.get("headline") or item.get("title") or "").lower())
    hl_compact = " ".join(hl.split()[:12])
    return url, hl_compact


def _load_existing_keys(archive_path: Path) -> set[Tuple[str, str]]:
    keys: set[Tuple[str, str]] = set()
    if not archive_path.exists():
        return keys
    try:
        with archive_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        keys.add(_norm_key(row))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return keys
    return keys


def append_news_snapshot(
    items: Iterable[Dict[str, Any]],
    *,
    market: str = "",
    symbol: str = "",
    fetched_at_utc: Optional[datetime] = None,
    archive_path: Path = DEFAULT_ARCHIVE_PATH,
) -> Dict[str, Any]:
    """Append deduplicated timestamped news items to an append-only JSONL archive."""
    ref = fetched_at_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    fetched_iso = ref.astimezone(timezone.utc).isoformat()

    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    existing = _load_existing_keys(archive_path)

    rows_to_write: List[Dict[str, Any]] = []
    skipped_dup = 0
    skipped_invalid = 0

    for raw in items or []:
        if not isinstance(raw, dict):
            skipped_invalid += 1
            continue
        headline = str(raw.get("headline") or raw.get("title") or "").strip()
        url = str(raw.get("source_url") or raw.get("link") or "").strip()
        src = str(raw.get("source") or "").strip()
        if not headline or not url or not src:
            skipped_invalid += 1
            continue
        rec = {
            "fetched_at_utc": fetched_iso,
            "published_at_utc": str(raw.get("published_at_utc") or raw.get("pub_date") or fetched_iso).strip(),
            "market": str(raw.get("market") or mkt_u).strip().upper(),
            "symbol": str(raw.get("symbol") or sym_u).strip().upper(),
            "headline": headline,
            "source": src,
            "source_url": url,
            "event_type": str(raw.get("event_type") or "HEADLINE").strip().upper(),
            "impact": str(raw.get("impact") or "UNKNOWN").strip().upper(),
            "sentiment": str(raw.get("sentiment") or "UNKNOWN").strip().upper(),
            "source_reliability": raw.get("source_reliability"),
        }
        key = _norm_key(rec)
        if key in existing:
            skipped_dup += 1
            continue
        existing.add(key)
        rows_to_write.append(rec)

    if not rows_to_write:
        return {
            "status": "NOOP",
            "written": 0,
            "skipped_dup": skipped_dup,
            "skipped_invalid": skipped_invalid,
            "archive_path": str(archive_path),
        }

    try:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        with archive_path.open("a", encoding="utf-8") as fh:
            for rec in rows_to_write:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        return {
            "status": "WRITE_UNAVAILABLE",
            "written": 0,
            "skipped_dup": skipped_dup,
            "skipped_invalid": skipped_invalid,
            "error": str(exc)[:120],
            "archive_path": str(archive_path),
        }

    return {
        "status": "OK",
        "written": len(rows_to_write),
        "skipped_dup": skipped_dup,
        "skipped_invalid": skipped_invalid,
        "archive_path": str(archive_path),
    }


def load_news_archive_as_of(
    as_of_utc: datetime,
    *,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    lookback_hours: float = 72.0,
    archive_path: Path = DEFAULT_ARCHIVE_PATH,
) -> List[Dict[str, Any]]:
    """Load strictly point-in-time news items with zero future leakage."""
    if not archive_path.exists():
        return []
    ref = as_of_utc.replace(tzinfo=timezone.utc) if as_of_utc.tzinfo is None else as_of_utc.astimezone(timezone.utc)
    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    out: List[Dict[str, Any]] = []
    try:
        with archive_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                pub_dt = _parse_utc(row.get("published_at_utc"))
                fetch_dt = _parse_utc(row.get("fetched_at_utc"))
                if pub_dt is None or fetch_dt is None:
                    continue
                # Strict anti-leakage: both publish AND ingest time must precede as_of_utc
                if pub_dt > ref or fetch_dt > ref:
                    continue
                if lookback_hours > 0 and (ref - pub_dt).total_seconds() / 3600.0 > lookback_hours:
                    continue
                if mkt_u and row.get("market") and str(row.get("market")).upper() != mkt_u:
                    continue
                if sym_u and row.get("symbol") and str(row.get("symbol")).upper() != sym_u:
                    continue
                out.append(row)
    except OSError:
        return []
    out.sort(key=lambda r: str(r.get("published_at_utc") or ""), reverse=True)
    return out
