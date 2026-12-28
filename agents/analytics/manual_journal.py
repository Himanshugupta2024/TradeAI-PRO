"""
Manual Trading Journal Service (Multi-Day Holding + Setup/Habit Tags + Heatmap).

Distinct from `agents/analytics/trade_journal.py` (which tracks automated signal
outcomes). Stores discretionary and imported paper trades in SQLAlchemy
`JournalEntry` with a durable `runtime_state` mirror for Render Free ephemeral
SQLite disks.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from db.connection import SessionLocal
from db.models import JournalEntry

logger = logging.getLogger(__name__)
_BACKUP_STATE_KEY = "journal_entries_backup:v1"
_META_STATE_KEY = "journal_meta:v1"
_META_MEM: Dict[str, Dict[str, Any]] = {}
_META_FIELDS = (
    "signal_id",
    "trade_id",
    "strategy_version",
    "market",
    "timeframe",
    "regime",
    "planned_sl",
    "planned_tp1",
    "planned_r",
    "realized_r",
    "entry_hour_ist",
    "pre_trade_review",
    "post_trade_review",
)


def _load_meta_store() -> Dict[str, Dict[str, Any]]:
    try:
        from db.runtime_state import get_runtime_state
        raw = get_runtime_state(_META_STATE_KEY)
        if isinstance(raw, dict):
            return dict(raw)
    except Exception:
        pass
    return dict(_META_MEM)


def _save_meta_store(store: Dict[str, Dict[str, Any]]) -> None:
    copy_store = dict(store)
    _META_MEM.clear()
    _META_MEM.update(copy_store)
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(_META_STATE_KEY, copy_store)
    except Exception as exc:
        logger.debug("[ManualJournal] Meta snapshot persist skipped: %s", exc)


def _extract_meta_patch(payload: Dict[str, Any]) -> Dict[str, Any]:
    patch: Dict[str, Any] = {}
    for k in _META_FIELDS:
        if k in payload and payload[k] is not None:
            patch[k] = payload[k]
    return patch


def compute_pnl_inr(direction: str, quantity: float, entry_price: float, exit_price: float) -> float:
    """Compute realized P&L in INR using Decimal precision."""
    d = str(direction or "LONG").strip().upper()
    qty = Decimal(str(quantity))
    ep = Decimal(str(entry_price))
    xp = Decimal(str(exit_price))
    diff = (xp - ep) if d in ("LONG", "BUY") else (ep - xp)
    pnl = (diff * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(pnl)


def compute_net_pnl_inr(
    gross_pnl_inr: float,
    fees_inr: Optional[float],
    slippage_inr: Optional[float],
) -> tuple[float, str]:
    """Compute net INR P&L after fees & slippage using Decimal; flags GROSS_ONLY when omitted."""
    gross = Decimal(str(gross_pnl_inr or 0.0))
    has_cost = (fees_inr is not None) or (slippage_inr is not None)
    fees = Decimal(str(fees_inr or 0.0))
    slip = Decimal(str(slippage_inr or 0.0))
    net = (gross - fees - slip).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(net), ("NET_OF_COSTS" if has_cost else "GROSS_ONLY")


def _parse_optional_cost(val: Any, field_name: str) -> Optional[float]:
    if val is None or val == "":
        return None
    f = float(val)
    if f < 0:
        raise ValueError(f"{field_name} cannot be negative")
    return round(f, 2)


def _row_to_dict(row: JournalEntry) -> Dict[str, Any]:
    holding_days = 0
    try:
        d0 = datetime.strptime(str(row.entry_date), "%Y-%m-%d").date()
        d1 = datetime.strptime(str(row.exit_date), "%Y-%m-%d").date()
        holding_days = max(0, (d1 - d0).days)
    except Exception:
        holding_days = 0
    gross_pnl = round(float(row.pnl_inr), 2)
    fees_val = round(float(row.fees_inr), 2) if row.fees_inr is not None else None
    slip_val = round(float(row.slippage_inr), 2) if row.slippage_inr is not None else None
    net_pnl, cost_status = compute_net_pnl_inr(gross_pnl, fees_val, slip_val)
    return {
        "id": row.id,
        "symbol": row.symbol,
        "direction": row.direction,
        "quantity": row.quantity,
        "entry_price": round(float(row.entry_price), 4),
        "exit_price": round(float(row.exit_price), 4),
        "gross_pnl_inr": gross_pnl,
        "fees_inr": fees_val,
        "slippage_inr": slip_val,
        "net_pnl_inr": net_pnl,
        "pnl_inr": net_pnl,
        "cost_status": cost_status,
        "entry_date": row.entry_date,
        "exit_date": row.exit_date,
        "holding_days": holding_days,
        "setup_tag": row.setup_tag,
        "habit_tag": row.habit_tag,
        "mistake_tag": row.mistake_tag or "NONE",
        "notes": row.notes or "",
        "source": row.source,
        "external_ref": row.external_ref,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        **({k: v for k, v in (_load_meta_store().get(str(row.id)) or {}).items() if k != "edit_history"}),
        "edit_history": list((_load_meta_store().get(str(row.id)) or {}).get("edit_history") or []),
    }


def _sync_backup_snapshot(db) -> None:
    try:
        from db.runtime_state import set_runtime_state
        rows = db.query(JournalEntry).order_by(JournalEntry.exit_date.desc(), JournalEntry.id.desc()).limit(500).all()
        set_runtime_state(_BACKUP_STATE_KEY, [_row_to_dict(r) for r in rows])
    except Exception as exc:
        logger.debug("[ManualJournal] Backup snapshot skipped: %s", exc)


def create_journal_entry(payload: Dict[str, Any], *, session_factory=SessionLocal) -> Dict[str, Any]:
    symbol = str(payload.get("symbol") or "").strip().upper().replace(".NS", "")
    direction = str(payload.get("direction") or "LONG").strip().upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    qty = float(payload.get("quantity") or 0.0)
    entry_px = float(payload.get("entry_price") or 0.0)
    exit_px = float(payload.get("exit_price") or 0.0)
    if not symbol or qty <= 0 or entry_px <= 0 or exit_px <= 0:
        raise ValueError("symbol, quantity, entry_price, and exit_price must be positive")

    entry_date = str(payload.get("entry_date") or datetime.now(timezone.utc).date().isoformat())[:10]
    exit_date = str(payload.get("exit_date") or entry_date)[:10]
    if exit_date < entry_date:
        raise ValueError("exit_date cannot be before entry_date")

    pnl_inr = (
        round(float(payload["pnl_inr"]), 2)
        if payload.get("pnl_inr") is not None
        else compute_pnl_inr(direction, qty, entry_px, exit_px)
    )
    fees_inr = _parse_optional_cost(payload.get("fees_inr"), "fees_inr")
    slippage_inr = _parse_optional_cost(payload.get("slippage_inr"), "slippage_inr")
    row = JournalEntry(
        symbol=symbol,
        direction=direction,
        quantity=qty,
        entry_price=entry_px,
        exit_price=exit_px,
        pnl_inr=pnl_inr,
        fees_inr=fees_inr,
        slippage_inr=slippage_inr,
        entry_date=entry_date,
        exit_date=exit_date,
        setup_tag=str(payload.get("setup_tag") or "GENERAL").strip().upper()[:64],
        habit_tag=str(payload.get("habit_tag") or "DISCIPLINED").strip().upper()[:64],
        mistake_tag=str(payload.get("mistake_tag") or "NONE").strip().upper()[:64],
        notes=str(payload.get("notes") or "")[:2000],
        source=str(payload.get("source") or "MANUAL").strip().upper()[:24],
        external_ref=payload.get("external_ref"),
    )
    with session_factory() as db:
        db.add(row)
        db.commit()
        db.refresh(row)
        meta_patch = _extract_meta_patch(payload)
        if meta_patch:
            store = _load_meta_store()
            store[str(row.id)] = {**meta_patch, "edit_history": []}
            _save_meta_store(store)
        _sync_backup_snapshot(db)
        return _row_to_dict(row)


def update_journal_entry(entry_id: int, payload: Dict[str, Any], *, session_factory=SessionLocal) -> Optional[Dict[str, Any]]:
    with session_factory() as db:
        row = db.query(JournalEntry).filter(JournalEntry.id == int(entry_id)).first()
        if not row:
            return None
        prev_snapshot = {
            "setup_tag": row.setup_tag,
            "habit_tag": row.habit_tag,
            "mistake_tag": row.mistake_tag,
            "notes": row.notes,
            "exit_price": row.exit_price,
            "fees_inr": row.fees_inr,
            "slippage_inr": row.slippage_inr,
        }
        if "symbol" in payload and payload["symbol"]:
            row.symbol = str(payload["symbol"]).strip().upper().replace(".NS", "")
        if "direction" in payload and payload["direction"]:
            d = str(payload["direction"]).strip().upper()
            if d not in ("LONG", "SHORT"):
                raise ValueError("direction must be LONG or SHORT")
            row.direction = d
        if "quantity" in payload and payload["quantity"] is not None:
            row.quantity = float(payload["quantity"])
        if "entry_price" in payload and payload["entry_price"] is not None:
            row.entry_price = float(payload["entry_price"])
        if "exit_price" in payload and payload["exit_price"] is not None:
            row.exit_price = float(payload["exit_price"])
        if "entry_date" in payload and payload["entry_date"]:
            row.entry_date = str(payload["entry_date"])[:10]
        if "exit_date" in payload and payload["exit_date"]:
            row.exit_date = str(payload["exit_date"])[:10]
        if row.exit_date < row.entry_date:
            raise ValueError("exit_date cannot be before entry_date")
        if "setup_tag" in payload and payload["setup_tag"] is not None:
            row.setup_tag = str(payload["setup_tag"]).strip().upper()[:64] or "GENERAL"
        if "habit_tag" in payload and payload["habit_tag"] is not None:
            row.habit_tag = str(payload["habit_tag"]).strip().upper()[:64] or "DISCIPLINED"
        if "mistake_tag" in payload and payload["mistake_tag"] is not None:
            row.mistake_tag = str(payload["mistake_tag"]).strip().upper()[:64] or "NONE"
        if "fees_inr" in payload:
            row.fees_inr = _parse_optional_cost(payload["fees_inr"], "fees_inr")
        if "slippage_inr" in payload:
            row.slippage_inr = _parse_optional_cost(payload["slippage_inr"], "slippage_inr")
        if "notes" in payload and payload["notes"] is not None:
            row.notes = str(payload["notes"])[:2000]
        row.pnl_inr = compute_pnl_inr(row.direction, row.quantity, row.entry_price, row.exit_price)
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        db.refresh(row)

        # Append-only audit trail in runtime_state['journal_meta:v1']
        changed: Dict[str, Any] = {}
        for k, old_val in prev_snapshot.items():
            new_val = getattr(row, k)
            if old_val != new_val:
                changed[k] = {"old": old_val, "new": new_val}
        meta_patch = _extract_meta_patch(payload)
        if changed or meta_patch:
            store = _load_meta_store()
            cur = dict(store.get(str(row.id)) or {})
            hist = list(cur.get("edit_history") or [])
            cur.update(meta_patch)
            hist.append({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "changed_fields": sorted(set(changed.keys()) | set(meta_patch.keys())),
                "previous_values": {k: v["old"] for k, v in changed.items()},
            })
            cur["edit_history"] = hist[-25:]
            store[str(row.id)] = cur
            _save_meta_store(store)

        _sync_backup_snapshot(db)
        return _row_to_dict(row)


def delete_journal_entry(entry_id: int, *, session_factory=SessionLocal) -> bool:
    with session_factory() as db:
        row = db.query(JournalEntry).filter(JournalEntry.id == int(entry_id)).first()
        if not row:
            return False
        db.delete(row)
        db.commit()
        _sync_backup_snapshot(db)
        return True


def build_journal_analytics(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute P&L calendar heatmap, net/gross cost totals, setup/habit/mistake buckets."""
    heatmap: Dict[str, Dict[str, Any]] = {}
    by_setup: Dict[str, List[float]] = defaultdict(list)
    by_habit: Dict[str, List[float]] = defaultdict(list)
    by_mistake: Dict[str, List[float]] = defaultdict(list)
    by_regime: Dict[str, List[float]] = defaultdict(list)
    by_hour: Dict[str, List[float]] = defaultdict(list)
    mistake_freq: Dict[str, int] = defaultdict(int)
    rule_violation_count = 0
    planned_rs: List[float] = []
    realized_rs: List[float] = []
    total_gross = Decimal("0.00")
    total_fees = Decimal("0.00")
    total_slippage = Decimal("0.00")
    total_net = Decimal("0.00")
    gross_only_count = 0
    wins = 0
    losses = 0

    for e in entries:
        gross = Decimal(str(e.get("gross_pnl_inr") if e.get("gross_pnl_inr") is not None else (e.get("pnl_inr") or 0.0)))
        fees = Decimal(str(e.get("fees_inr") or 0.0))
        slip = Decimal(str(e.get("slippage_inr") or 0.0))
        net = Decimal(str(e.get("net_pnl_inr") if e.get("net_pnl_inr") is not None else (gross - fees - slip)))
        if e.get("cost_status") == "GROSS_ONLY" or (e.get("fees_inr") is None and e.get("slippage_inr") is None):
            gross_only_count += 1
        total_gross += gross
        total_fees += fees
        total_slippage += slip
        total_net += net
        pnl_f = float(net)
        if pnl_f > 0:
            wins += 1
        elif pnl_f < 0:
            losses += 1

        day = str(e.get("exit_date") or e.get("entry_date") or "")[:10]
        if day:
            slot = heatmap.setdefault(day, {"pnl_inr": 0.0, "trades": 0, "wins": 0, "losses": 0})
            slot["pnl_inr"] = round(float(Decimal(str(slot["pnl_inr"])) + net), 2)
            slot["trades"] += 1
            if pnl_f > 0:
                slot["wins"] += 1
            elif pnl_f < 0:
                slot["losses"] += 1

        by_setup[str(e.get("setup_tag") or "GENERAL")].append(pnl_f)
        by_habit[str(e.get("habit_tag") or "DISCIPLINED")].append(pnl_f)
        m_tag = str(e.get("mistake_tag") or "NONE").upper()
        by_mistake[m_tag].append(pnl_f)
        if m_tag not in ("NONE", ""):
            mistake_freq[m_tag] += 1
            rule_violation_count += 1
        if e.get("regime"):
            by_regime[str(e["regime"]).upper()].append(pnl_f)
        if e.get("entry_hour_ist") is not None:
            by_hour[str(e["entry_hour_ist"])].append(pnl_f)
        if e.get("planned_r") is not None:
            try:
                planned_rs.append(float(e["planned_r"]))
            except (TypeError, ValueError):
                pass
        if e.get("realized_r") is not None:
            try:
                realized_rs.append(float(e["realized_r"]))
            except (TypeError, ValueError):
                pass

    def _agg_bucket(bucket: Dict[str, List[float]], key_name: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for tag, vals in bucket.items():
            cnt = len(vals)
            w = sum(1 for v in vals if v > 0)
            tot = round(sum(vals), 2)
            rows.append({
                key_name: tag,
                "trades": cnt,
                "wins": w,
                "win_rate_pct": round((w / cnt) * 100.0, 1) if cnt else 0.0,
                "total_pnl_inr": tot,
                "avg_pnl_inr": round(tot / cnt, 2) if cnt else 0.0,
            })
        rows.sort(key=lambda x: x["total_pnl_inr"], reverse=True)
        return rows

    total_trades = len(entries)
    return {
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / total_trades) * 100.0, 1) if total_trades else 0.0,
        "total_gross_pnl_inr": float(total_gross.quantize(Decimal("0.01"))),
        "total_fees_inr": float(total_fees.quantize(Decimal("0.01"))),
        "total_slippage_inr": float(total_slippage.quantize(Decimal("0.01"))),
        "total_net_pnl_inr": float(total_net.quantize(Decimal("0.01"))),
        "total_pnl_inr": float(total_net.quantize(Decimal("0.01"))),
        "gross_only_count": gross_only_count,
        "calendar_heatmap": heatmap,
        "pnl_by_setup": _agg_bucket(by_setup, "setup_tag"),
        "pnl_by_habit": _agg_bucket(by_habit, "habit_tag"),
        "pnl_by_mistake": _agg_bucket(by_mistake, "mistake_tag"),
        "pnl_by_regime": _agg_bucket(by_regime, "regime"),
        "pnl_by_hour_ist": _agg_bucket(by_hour, "hour_ist"),
        "mistake_frequency": dict(sorted(mistake_freq.items(), key=lambda kv: -kv[1])),
        "rule_violation_count": rule_violation_count,
        "rule_violation_rate_pct": round((rule_violation_count / total_trades) * 100.0, 1) if total_trades else 0.0,
        "avg_planned_r": round(sum(planned_rs) / len(planned_rs), 2) if planned_rs else None,
        "avg_realized_r": round(sum(realized_rs) / len(realized_rs), 2) if realized_rs else None,
    }


def list_journal_entries(
    *,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    setup_tag: Optional[str] = None,
    habit_tag: Optional[str] = None,
    mistake_tag: Optional[str] = None,
    session_factory=SessionLocal,
) -> Dict[str, Any]:
    with session_factory() as db:
        q = db.query(JournalEntry)
        if from_date:
            q = q.filter(JournalEntry.exit_date >= str(from_date)[:10])
        if to_date:
            q = q.filter(JournalEntry.entry_date <= str(to_date)[:10])
        if setup_tag:
            q = q.filter(JournalEntry.setup_tag == str(setup_tag).strip().upper())
        if habit_tag:
            q = q.filter(JournalEntry.habit_tag == str(habit_tag).strip().upper())
        if mistake_tag:
            q = q.filter(JournalEntry.mistake_tag == str(mistake_tag).strip().upper())
        rows = q.order_by(JournalEntry.exit_date.desc(), JournalEntry.id.desc()).all()
        items = [_row_to_dict(r) for r in rows]

    analytics = build_journal_analytics(items)
    return {"entries": items, "summary": analytics}


def import_closed_paper_trades(closed_trades: List[Dict[str, Any]], *, session_factory=SessionLocal) -> int:
    """Idempotently import closed PaperTrade records using canonical Net P&L parity."""
    from agents.analytics.performance_calculator import compute_trade_pnl, infer_trade_market

    imported = 0
    with session_factory() as db:
        existing_refs = {
            r[0]
            for r in db.query(JournalEntry.external_ref).filter(JournalEntry.external_ref.isnot(None)).all()
        }
        new_meta: List[tuple[JournalEntry, Dict[str, Any]]] = []
        for t in closed_trades or []:
            tid = str(t.get("id") or t.get("trade_id") or "").strip()
            if not tid:
                continue
            ref = f"paper:{tid}"
            if ref in existing_refs:
                continue
            b = compute_trade_pnl(t)
            if b.classification == "EXCLUDED":
                continue
            entry_ts = str(t.get("entry_time") or t.get("timestamp") or "")[:10]
            exit_ts = str(t.get("exit_time") or entry_ts)[:10]
            if not entry_ts:
                entry_ts = datetime.now(timezone.utc).date().isoformat()
            if not exit_ts:
                exit_ts = entry_ts
            fees_opt = b.fees_inr if b.cost_basis == "NET_MODELED" else None
            slip_opt = b.other_costs_inr if (b.cost_basis == "NET_MODELED" and b.other_costs_inr > 0) else None
            row = JournalEntry(
                symbol=str(t.get("symbol") or "").strip().upper().replace(".NS", ""),
                direction=str(t.get("direction") or "LONG").strip().upper(),
                quantity=float(t.get("quantity") or 1.0),
                entry_price=float(t.get("entry_price") or 0.0),
                exit_price=float(t.get("exit_price") or t.get("entry_price") or 0.0),
                pnl_inr=b.gross_pnl_inr,
                fees_inr=fees_opt,
                slippage_inr=slip_opt,
                entry_date=entry_ts,
                exit_date=exit_ts if exit_ts >= entry_ts else entry_ts,
                setup_tag=str(b.strategy or "PAPER_AUTO").strip().upper()[:64],
                habit_tag="AUTOMATED",
                notes=str(t.get("exit_reason") or t.get("status") or "Imported closed paper trade")[:2000],
                source="PAPER_IMPORT",
                external_ref=ref,
            )
            db.add(row)
            new_meta.append((row, {
                "trade_id": tid,
                "signal_id": str(t.get("signal_id") or ""),
                "market": infer_trade_market(t),
                "timeframe": str(t.get("timeframe") or ""),
                "regime": str(t.get("regime") or ""),
                "edit_history": [],
            }))
            existing_refs.add(ref)
            imported += 1
        if imported > 0:
            db.commit()
            store = _load_meta_store()
            for r, m in new_meta:
                db.refresh(r)
                store[str(r.id)] = m
            _save_meta_store(store)
            _sync_backup_snapshot(db)
    return imported


def _resolve_alert_quote_currency(symbol: str, market: str = "") -> str:
    mkt_u = str(market or "").strip().upper()
    sym_u = str(symbol or "").strip().upper()
    if mkt_u in ("ORDERBLOCK", "FNO", "INDEX_MOVERS", "NSE", "NSE_EQUITY", "EQUITY"):
        return "INR"
    if mkt_u == "COMMODITY" and not sym_u.endswith("INR"):
        return "USD"
    from agents.execution.currency import resolve_instrument_identity

    _, quote_curr, _ = resolve_instrument_identity(sym_u)
    return quote_curr


def import_closed_paper_alerts(
    alerts: List[Dict[str, Any]],
    *,
    fx_service=None,
    session_factory=SessionLocal,
) -> int:
    """
    Idempotently import finalized SignalLifecycle paper alerts into `journal_entries`.

    Uses `external_ref = "alert:<id>"` and `source = "ALERT_IMPORT"` (zero DB migration).
    Converts native `points_booked` × reference `quantity` (default 1.0) into base INR
    via `FXRateService` + `quantize_inr`, never fabricating fees or slippage (`GROSS_ONLY`).
    """
    from agents.execution.currency import FXRateService, quantize_inr, to_decimal

    closed_ok = {"TP2_HIT", "SL_HIT", "BE_TRAIL_EXIT", "MANUAL_EXIT"}
    fx = fx_service or FXRateService.get_instance()
    imported = 0

    with session_factory() as db:
        existing_refs = {
            r[0]
            for r in db.query(JournalEntry.external_ref).filter(JournalEntry.external_ref.isnot(None)).all()
        }
        for a in alerts or []:
            aid = str(a.get("id") or "").strip()
            status = str(a.get("status") or "").strip().upper()
            if not aid or status not in closed_ok:
                continue
            pts = a.get("points_booked")
            if pts is None:
                continue
            ref = f"alert:{aid}"
            if ref in existing_refs:
                continue

            sym = str(a.get("symbol") or "").strip().upper()
            market = str(a.get("market") or "").strip().upper()
            direction = str(a.get("direction") or "LONG").strip().upper()
            entry = float(a.get("entry") or 0.0)
            if not sym or entry <= 0:
                continue
            qty = float(a.get("quantity") or 1.0)
            if qty <= 0:
                qty = 1.0

            pts_d = to_decimal(pts)
            exit_px = float(
                (to_decimal(entry) + pts_d)
                if direction == "LONG"
                else max(Decimal("0.000001"), to_decimal(entry) - pts_d)
            )
            quote_curr = _resolve_alert_quote_currency(sym, market)
            native_pnl = pts_d * to_decimal(qty)
            fx_note = "IDENTITY"
            try:
                fx_rec = fx.get_fx_rate(quote_curr, "INR", allow_stale=True)
                pnl_inr_d = quantize_inr(native_pnl * fx_rec.rate)
                fx_note = f"{quote_curr}->INR@{fx_rec.rate}({fx_rec.source})"
            except Exception as exc:
                pnl_inr_d = Decimal("0.00")
                fx_note = f"FX_UNAVAILABLE:{type(exc).__name__}"

            entry_ts = str(a.get("created_at") or "")[:10]
            exit_ts = str(a.get("updated_at") or entry_ts)[:10]
            if not entry_ts:
                entry_ts = datetime.now(timezone.utc).date().isoformat()
            if not exit_ts or exit_ts < entry_ts:
                exit_ts = entry_ts

            note_parts = [
                f"ALERT_IMPORT | {market or 'GLOBAL'} | {status}",
                f"{qty:g} unit ref · {float(native_pnl):+.5g} {quote_curr}",
                fx_note,
                "GROSS_ONLY",
            ]
            if a.get("sl_basis"):
                note_parts.append(f"SL:{a['sl_basis']}")

            row = JournalEntry(
                symbol=sym.replace(".NS", "")[:40],
                direction=direction if direction in ("LONG", "SHORT") else "LONG",
                quantity=qty,
                entry_price=round(entry, 6),
                exit_price=round(exit_px, 6),
                pnl_inr=float(pnl_inr_d),
                fees_inr=None,
                slippage_inr=None,
                entry_date=entry_ts,
                exit_date=exit_ts,
                setup_tag=str(a.get("strategy_variant") or "PAPER_ALERT").strip().upper()[:64],
                habit_tag="AUTOMATED",
                mistake_tag="NONE",
                notes=" | ".join(note_parts)[:2000],
                source="ALERT_IMPORT",
                external_ref=ref[:80],
            )
            db.add(row)
            existing_refs.add(ref)
            imported += 1

        if imported > 0:
            db.commit()
            _sync_backup_snapshot(db)
    return imported
