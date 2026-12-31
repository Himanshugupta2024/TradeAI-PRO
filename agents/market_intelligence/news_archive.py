"""
Durable Point-in-Time News & Economic Event Archive (Supabase PostgreSQL Primary).

Records timestamped live headlines and economic calendar events with BOTH
`published_at_utc` and `fetched_at_utc` so future backtests have genuine
point-in-time coverage that survives ephemeral Render redeploys.

Storage policy:
  - Production default (`archive_path is None` and `DEFAULT_ARCHIVE_PATH` unchanged):
    persists to Supabase PostgreSQL table `news_archive_items`.
  - Explicit `archive_path` (or test-monkeypatched `DEFAULT_ARCHIVE_PATH`):
    persists to that JSONL path for offline tests without touching live DB.

Safety contracts:
  - Strict `as_of_utc` filtering: replay returns ONLY rows where BOTH
    `published_at_utc <= as_of_utc` AND `fetched_at_utc <= as_of_utc`.
  - Deduplicates repeated headlines/events by SHA-256 of `(source_url, normalized_headline)`.
  - Never silently drops errors: reports `DB_WRITE_FAILED` / `WRITE_UNAVAILABLE` explicitly.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CANONICAL_JSONL_PATH = Path("reports/news_archive.jsonl")
DEFAULT_ARCHIVE_PATH = _CANONICAL_JSONL_PATH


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


def _dedup_hash(item: Dict[str, Any]) -> str:
    url, hl = _norm_key(item)
    return hashlib.sha256(f"{url}|{hl}".encode("utf-8")).hexdigest()


def _use_db_backend(archive_path: Optional[Path]) -> bool:
    """Use Supabase PostgreSQL unless caller explicitly directs output to a custom JSONL path."""
    if archive_path is not None:
        return False
    return Path(DEFAULT_ARCHIVE_PATH) == _CANONICAL_JSONL_PATH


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


def _normalize_records(
    items: Iterable[Dict[str, Any]],
    *,
    market: str,
    symbol: str,
    fetched_at_utc: Optional[datetime],
) -> Tuple[List[Dict[str, Any]], int]:
    ref = fetched_at_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ref_utc = ref.astimezone(timezone.utc)
    fetched_iso = ref_utc.isoformat()

    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    rows: List[Dict[str, Any]] = []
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
        pub_raw = str(raw.get("published_at_utc") or raw.get("pub_date") or fetched_iso).strip()
        pub_dt = _parse_utc(pub_raw) or ref_utc
        rel = raw.get("source_reliability")
        try:
            rel_f = float(rel) if rel is not None else None
        except (TypeError, ValueError):
            rel_f = None
        rows.append({
            "dedup_key": _dedup_hash({"source_url": url, "headline": headline}),
            "fetched_at_utc": fetched_iso,
            "published_at_utc": pub_dt.isoformat(),
            "_fetched_dt": ref_utc,
            "_published_dt": pub_dt,
            "market": str(raw.get("market") or mkt_u).strip().upper(),
            "symbol": str(raw.get("symbol") or sym_u).strip().upper(),
            "headline": headline,
            "source": src[:120],
            "source_url": url,
            "event_type": str(raw.get("event_type") or "HEADLINE").strip().upper()[:32],
            "impact": str(raw.get("impact") or "UNKNOWN").strip().upper()[:24],
            "sentiment": str(raw.get("sentiment") or "UNKNOWN").strip().upper()[:24],
            "source_reliability": rel_f,
        })
    return rows, skipped_invalid


def _append_to_db(rows: List[Dict[str, Any]], skipped_invalid: int) -> Dict[str, Any]:
    if not rows:
        return {"status": "NOOP", "written": 0, "skipped_dup": 0, "skipped_invalid": skipped_invalid, "backend": "SUPABASE_DB"}
    try:
        from sqlalchemy import select
        from db.connection import SessionLocal, init_db
        from db.models import NewsArchiveItem

        init_db()
        keys = [r["dedup_key"] for r in rows]
        seen_batch: set[str] = set()
        deduped_rows: List[Dict[str, Any]] = []
        skipped_dup = 0
        session = SessionLocal()
        try:
            existing_keys = set(
                session.execute(
                    select(NewsArchiveItem.dedup_key).where(NewsArchiveItem.dedup_key.in_(keys))
                ).scalars().all()
            )
            for r in rows:
                dk = r["dedup_key"]
                if dk in existing_keys or dk in seen_batch:
                    skipped_dup += 1
                    continue
                seen_batch.add(dk)
                deduped_rows.append(r)

            if not deduped_rows:
                return {
                    "status": "NOOP",
                    "written": 0,
                    "skipped_dup": skipped_dup,
                    "skipped_invalid": skipped_invalid,
                    "backend": "SUPABASE_DB",
                }

            values = [
                {
                    "dedup_key": r["dedup_key"],
                    "market": r["market"],
                    "symbol": r["symbol"],
                    "headline": r["headline"],
                    "source": r["source"],
                    "source_url": r["source_url"],
                    "event_type": r["event_type"],
                    "impact": r["impact"],
                    "sentiment": r["sentiment"],
                    "source_reliability": r["source_reliability"],
                    "published_at_utc": r["_published_dt"],
                    "fetched_at_utc": r["_fetched_dt"],
                }
                for r in deduped_rows
            ]
            dialect = session.bind.dialect.name if session.bind is not None else ""
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                stmt = pg_insert(NewsArchiveItem).values(values).on_conflict_do_nothing(
                    index_elements=["dedup_key"]
                ).returning(NewsArchiveItem.dedup_key)
                inserted = len(session.execute(stmt).scalars().all())
            elif dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                stmt = sqlite_insert(NewsArchiveItem).values(values).on_conflict_do_nothing(
                    index_elements=["dedup_key"]
                ).returning(NewsArchiveItem.dedup_key)
                inserted = len(session.execute(stmt).scalars().all())
            else:
                for val in values:
                    session.add(NewsArchiveItem(**val))
                inserted = len(values)
            session.commit()
            conflict_skips = max(0, len(deduped_rows) - inserted)
            return {
                "status": "OK" if inserted > 0 else "NOOP",
                "written": inserted,
                "skipped_dup": skipped_dup + conflict_skips,
                "skipped_invalid": skipped_invalid,
                "backend": "SUPABASE_DB",
            }
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    except Exception as exc:
        logger.warning("[NewsArchive] DB write failed: %s", exc)
        return {
            "status": "DB_WRITE_FAILED",
            "written": 0,
            "skipped_dup": 0,
            "skipped_invalid": skipped_invalid,
            "backend": "SUPABASE_DB",
            "error": str(exc)[:160],
        }


def append_news_snapshot(
    items: Iterable[Dict[str, Any]],
    *,
    market: str = "",
    symbol: str = "",
    fetched_at_utc: Optional[datetime] = None,
    archive_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Append deduplicated timestamped news items to Supabase PostgreSQL (or explicit JSONL path)."""
    norm_rows, skipped_invalid = _normalize_records(
        items, market=market, symbol=symbol, fetched_at_utc=fetched_at_utc
    )

    if _use_db_backend(archive_path):
        return _append_to_db(norm_rows, skipped_invalid)

    target_path = Path(archive_path) if archive_path is not None else Path(DEFAULT_ARCHIVE_PATH)
    existing = _load_existing_keys(target_path)
    rows_to_write: List[Dict[str, Any]] = []
    skipped_dup = 0
    for rec in norm_rows:
        key = _norm_key(rec)
        if key in existing:
            skipped_dup += 1
            continue
        existing.add(key)
        clean = {k: v for k, v in rec.items() if not k.startswith("_") and k != "dedup_key"}
        rows_to_write.append(clean)

    if not rows_to_write:
        return {
            "status": "NOOP",
            "written": 0,
            "skipped_dup": skipped_dup,
            "skipped_invalid": skipped_invalid,
            "backend": "JSONL",
            "archive_path": str(target_path),
        }

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("a", encoding="utf-8") as fh:
            for rec in rows_to_write:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        return {
            "status": "WRITE_UNAVAILABLE",
            "written": 0,
            "skipped_dup": skipped_dup,
            "skipped_invalid": skipped_invalid,
            "backend": "JSONL",
            "error": str(exc)[:120],
            "archive_path": str(target_path),
        }

    return {
        "status": "OK",
        "written": len(rows_to_write),
        "skipped_dup": skipped_dup,
        "skipped_invalid": skipped_invalid,
        "backend": "JSONL",
        "archive_path": str(target_path),
    }


def _load_from_db_as_of(
    ref: datetime,
    *,
    market: str,
    symbol: str,
    lookback_hours: float,
) -> List[Dict[str, Any]]:
    try:
        from sqlalchemy import select
        from db.connection import SessionLocal, init_db
        from db.models import NewsArchiveItem

        init_db()
        session = SessionLocal()
        try:
            stmt = select(NewsArchiveItem).where(
                NewsArchiveItem.published_at_utc <= ref,
                NewsArchiveItem.fetched_at_utc <= ref,
            )
            if lookback_hours > 0:
                cutoff = ref - timedelta(hours=float(lookback_hours))
                stmt = stmt.where(NewsArchiveItem.published_at_utc >= cutoff)
            if market:
                stmt = stmt.where(NewsArchiveItem.market == market)
            if symbol:
                stmt = stmt.where(NewsArchiveItem.symbol == symbol)
            stmt = stmt.order_by(NewsArchiveItem.published_at_utc.desc())
            items = session.execute(stmt).scalars().all()
            out: List[Dict[str, Any]] = []
            for row in items:
                pub_dt = row.published_at_utc
                fetch_dt = row.fetched_at_utc
                if pub_dt is not None and pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                if fetch_dt is not None and fetch_dt.tzinfo is None:
                    fetch_dt = fetch_dt.replace(tzinfo=timezone.utc)
                # Double-check anti-leakage in Python for SQLite naive datetime portability
                if pub_dt is None or fetch_dt is None or pub_dt > ref or fetch_dt > ref:
                    continue
                out.append({
                    "fetched_at_utc": fetch_dt.astimezone(timezone.utc).isoformat(),
                    "published_at_utc": pub_dt.astimezone(timezone.utc).isoformat(),
                    "market": row.market,
                    "symbol": row.symbol,
                    "headline": row.headline,
                    "source": row.source,
                    "source_url": row.source_url,
                    "event_type": row.event_type,
                    "impact": row.impact,
                    "sentiment": row.sentiment,
                    "source_reliability": row.source_reliability,
                })
            return out
        finally:
            session.close()
    except Exception as exc:
        logger.warning("[NewsArchive] DB read failed: %s", exc)
        return []


def load_news_archive_as_of(
    as_of_utc: datetime,
    *,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    lookback_hours: float = 72.0,
    archive_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Load strictly point-in-time news items with zero future leakage."""
    ref = as_of_utc.replace(tzinfo=timezone.utc) if as_of_utc.tzinfo is None else as_of_utc.astimezone(timezone.utc)
    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()

    if _use_db_backend(archive_path):
        return _load_from_db_as_of(ref, market=mkt_u, symbol=sym_u, lookback_hours=lookback_hours)

    target_path = Path(archive_path) if archive_path is not None else Path(DEFAULT_ARCHIVE_PATH)
    if not target_path.exists():
        return []
    out: List[Dict[str, Any]] = []
    try:
        with target_path.open("r", encoding="utf-8") as fh:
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
