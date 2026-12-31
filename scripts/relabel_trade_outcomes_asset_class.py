"""
Idempotent, audit-logged relabel script for `trade_outcomes_pg.asset_class`.

Fixes legacy rows (including #52 GBP/USD and #53 EUR/USD) where `"/" in symbol`
previously mislabeled FOREX pairs as CRYPTO.

Safety guarantees:
  - Read-only by default (`--dry-run`); pass `--apply` to persist updates.
  - Logs EVERY change to stdout and appends JSONL audit records to
    `reports/trade_outcomes_relabel_audit.jsonl`.
  - NEVER deletes any row from `trade_outcomes_pg`.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.execution.currency import resolve_instrument_identity  # noqa: E402

DEFAULT_AUDIT_PATH = ROOT / "reports" / "trade_outcomes_relabel_audit.jsonl"


def expected_asset_class(symbol: str, signal_type: str = "") -> str:
    """Resolve canonical asset_class using resolve_instrument_identity (preserving COMMODITY)."""
    sig_u = str(signal_type or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    try:
        from config import settings as _cfg

        comm_syms = {str(k).upper() for k in (getattr(_cfg, "COMMODITY_SYMBOLS", {}) or {}).keys()}
    except Exception:
        comm_syms = set()
    if sig_u.startswith("COMMODITY") or sym_u in comm_syms:
        return "COMMODITY"
    ac, _, _ = resolve_instrument_identity(sym_u)
    return str(ac or "EQUITY").strip().upper()


def relabel_trade_outcomes(
    *,
    apply: bool = False,
    audit_path: Optional[Path] = DEFAULT_AUDIT_PATH,
    session_factory: Any = None,
) -> Dict[str, Any]:
    """Scan `trade_outcomes_pg`, report/update mislabeled `asset_class` rows, delete nothing."""
    from db.connection import SessionLocal
    from db.models import TradeOutcome

    sf = session_factory or SessionLocal
    now_iso = datetime.now(timezone.utc).isoformat()
    changes: List[Dict[str, Any]] = []
    scanned = 0

    sess = sf()
    try:
        rows = sess.query(TradeOutcome).order_by(TradeOutcome.id.asc()).all()
        for row in rows:
            scanned += 1
            old_ac = str(getattr(row, "asset_class", "") or "").strip().upper()
            new_ac = expected_asset_class(getattr(row, "symbol", ""), getattr(row, "signal_type", ""))
            if old_ac == new_ac:
                continue
            entry = {
                "timestamp_utc": now_iso,
                "applied": bool(apply),
                "id": getattr(row, "id", None),
                "trade_id": getattr(row, "trade_id", None),
                "symbol": getattr(row, "symbol", None),
                "signal_type": getattr(row, "signal_type", None),
                "old_asset_class": old_ac,
                "new_asset_class": new_ac,
            }
            changes.append(entry)
            if apply:
                row.asset_class = new_ac

        if apply and changes:
            sess.commit()
    except Exception:
        sess.rollback()
        raise
    finally:
        sess.close()

    if changes and audit_path is not None:
        ap = Path(audit_path)
        ap.parent.mkdir(parents=True, exist_ok=True)
        with ap.open("a", encoding="utf-8") as fh:
            for item in changes:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "scanned": scanned,
        "changed": len(changes),
        "audit_path": str(audit_path) if (changes and audit_path is not None) else None,
        "changes": changes,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Relabel mislabeled asset_class rows in trade_outcomes_pg.")
    parser.add_argument("--apply", action="store_true", help="Commit updates (default is read-only dry-run).")
    parser.add_argument("--audit-log", default=str(DEFAULT_AUDIT_PATH), help="JSONL audit log path.")
    args = parser.parse_args(argv)

    try:
        from dotenv import load_dotenv

        env_file = ROOT / ".env"
        if env_file.exists():
            load_dotenv(env_file)
    except Exception:
        pass

    result = relabel_trade_outcomes(
        apply=bool(args.apply),
        audit_path=Path(args.audit_log) if args.audit_log else None,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
