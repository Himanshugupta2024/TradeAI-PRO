"""
Trade Journal — records every LONG/SHORT signal and its outcome,
then computes a multi-dimensional scorecard.

Persistence: trade_journal.json (same pattern as tradeflow_history.json)

Outcome values:
   1  WIN     — price hit TP within OUTCOME_FORWARD_BARS
  -1  LOSS    — price hit SL before TP
   0  TIMEOUT — neither hit (time-out / SKIP label)
  -2  PENDING — outcome not yet determined

False signal reason codes (set on LOSS / TIMEOUT outcomes):
  AGAINST_TREND      — signal direction opposed higher timeframe trend
  LOW_VOLUME         — volume confirmation was weak
  REGIME_MISMATCH    — regime did not suit the signal type
  POOR_SR_POSITION   — entered far from support/resistance
  WEAK_MOMENTUM      — RSI / MACD / ROC were not aligned
  NO_FOLLOW_THROUGH  — setup looked ok but price didn't move (timeout)
  BAD_SESSION        — signal fired outside optimal session hours
  UNKNOWN            — outcome not yet analysed
"""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Dict, List, Optional
from utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

_JOURNAL_FILE = os.path.join(
    os.path.dirname(__file__), "..", "..", "trade_journal.json"
)

# Pending outcome marker
_PENDING = -2


# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SignalOutcome:
    symbol:         str
    timestamp:      str            # ISO datetime string from signal bar
    signal:         str            # "LONG" | "SHORT"
    quality_score:  int            # 0-100
    quality_grade:  str            # A/B/C/D
    regime:         str            # TRENDING / RANGING / HIGH_VOLATILITY
    hour_ist:       int            # 9, 10, 11 ... (IST hour, 0-23)
    confidence:     float          # ai_confidence at signal bar
    data_quality:   float          # DataQualityReport.quality_pct (0-100)
    outcome:        int   = _PENDING   # 1/-1/0/-2
    false_reason:   str   = "UNKNOWN"
    mfe_r:          float = 0.0
    mae_r:          float = 0.0
    realized_r:     float = 0.0


# ─────────────────────────────────────────────────────────────────────────────

class TradeJournal:
    """
    Records signals and outcomes, computes multi-dimensional scorecard.
    Thread-safe for use inside async FastAPI server (single-process).
    """

    def __init__(self) -> None:
        self._records: List[SignalOutcome] = []
        self._loaded = False

    # ── I/O ──────────────────────────────────────────────────────────────────

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._load()
            self._loaded = True

    def _load(self) -> None:
        path = os.path.abspath(_JOURNAL_FILE)
        loaded_from_disk = False
        loaded_from_snapshot = False
        from dataclasses import fields as _dc_fields
        _valid_so_fields = {f.name for f in _dc_fields(SignalOutcome)}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                self._records = [SignalOutcome(**{k: v for k, v in r.items() if k in _valid_so_fields}) for r in raw]
                logger.info("Trade journal loaded: %d records from %s", len(self._records), path)
                loaded_from_disk = True
            except Exception as exc:
                logger.warning("Could not load trade journal from disk: %s", exc)

        if not loaded_from_disk:
            # Fallback to durable runtime_state snapshot
            try:
                from db.runtime_state import get_runtime_state
                raw_snap = get_runtime_state("trade_journal:snapshot")
                if raw_snap and isinstance(raw_snap, list):
                    self._records = [SignalOutcome(**{k: v for k, v in r.items() if k in _valid_so_fields}) for r in raw_snap]
                    logger.info("Trade journal loaded: %d records from runtime_state snapshot", len(self._records))
                    loaded_from_snapshot = True
            except Exception as exc:
                logger.debug("Trade journal runtime_state load skipped: %s", exc)

        if not loaded_from_disk and not loaded_from_snapshot:
            self._records = []

        # On ephemeral disks (e.g. Render free tier where trade_journal.json is absent),
        # hydrate from Postgres TradeOutcome and paper_trading_state:v1 so adaptive
        # thresholds, MFE/MAE diagnostics, and edge scoring work immediately.
        if not loaded_from_disk:
            added_pg = self._hydrate_from_trade_outcomes(save_snapshot=False)
            added_pt = self._hydrate_from_paper_trades(save_snapshot=False)
            if (added_pg + added_pt) > 0:
                self._save()

    def _save(self) -> None:
        data = [asdict(r) for r in self._records]
        path = os.path.abspath(_JOURNAL_FILE)
        try:
            atomic_write_json(path, data, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.warning("Could not save trade journal to disk: %s", exc)

        try:
            from db.runtime_state import set_runtime_state
            set_runtime_state("trade_journal:snapshot", data)
        except Exception as exc:
            logger.debug("Could not save trade journal to runtime_state: %s", exc)

    @staticmethod
    def _compute_realized_r(
        *,
        direction: str,
        entry_price: float,
        exit_price: float,
        stop_loss: Optional[float],
        outcome: int,
    ) -> float:
        if entry_price > 0 and exit_price > 0 and stop_loss is not None and stop_loss > 0:
            risk = abs(float(entry_price) - float(stop_loss))
            if risk > 1e-9:
                is_short = str(direction or "").upper() in ("SHORT", "SELL")
                diff = (float(entry_price) - float(exit_price)) if is_short else (float(exit_price) - float(entry_price))
                return round(max(-5.0, min(10.0, diff / risk)), 3)
        return 1.5 if outcome == 1 else (-1.0 if outcome == -1 else 0.0)

    def _hydrate_from_trade_outcomes(self, *, save_snapshot: bool = True) -> int:
        """Hydrate journal records from Postgres TradeOutcome table."""
        added = 0
        try:
            from datetime import timezone, timedelta
            from db.connection import SessionLocal
            from db.models import TradeOutcome

            ist = timezone(timedelta(hours=5, minutes=30))
            with SessionLocal() as session:
                rows = (
                    session.query(TradeOutcome)
                    .filter(
                        TradeOutcome.environment == "PAPER_FORWARD",
                        ~TradeOutcome.symbol.like("TEST%"),
                        ~TradeOutcome.symbol.like("MOCK%"),
                        ~TradeOutcome.symbol.like("DEMO%"),
                        ~TradeOutcome.symbol.like("SIM_%"),
                    )
                    .order_by(TradeOutcome.id.asc())
                    .all()
                )

            existing_keys = {(str(r.symbol).upper(), str(r.timestamp)) for r in self._records}
            for r in rows:
                ts_str = str(getattr(r, "entry_time", None) or getattr(r, "closed_at", None) or "")
                sym = str(getattr(r, "symbol", "") or "")
                if not sym or not ts_str:
                    continue
                key = (sym.upper(), ts_str)
                if key in existing_keys:
                    continue

                pnl_pct = float(getattr(r, "pnl_pct", 0.0) or 0.0)
                res_str = str(getattr(r, "result", "") or "").upper()
                outcome = 1 if (res_str == "WIN" or pnl_pct > 0) else (-1 if (res_str == "LOSS" or pnl_pct < 0) else 0)

                hour_ist = 10
                try:
                    dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    dt_ist = dt.astimezone(ist) if dt.tzinfo else dt
                    hour_ist = dt_ist.hour
                except Exception:
                    pass

                conf = float(getattr(r, "confidence", None) or 60.0)
                q_grade = "A" if conf >= 75 else ("B" if conf >= 55 else "C")
                exit_reason = str(getattr(r, "exit_reason", "") or "")
                false_reason = ""
                if outcome < 0:
                    false_reason = "POOR_SR_POSITION" if ("SL" in exit_reason or "STOP" in exit_reason) else "NO_FOLLOW_THROUGH"

                realized_r = self._compute_realized_r(
                    direction=str(getattr(r, "direction", "LONG") or "LONG"),
                    entry_price=float(getattr(r, "entry_price", 0.0) or 0.0),
                    exit_price=float(getattr(r, "exit_price", 0.0) or 0.0),
                    stop_loss=getattr(r, "stop_loss", None),
                    outcome=outcome,
                )

                rec = SignalOutcome(
                    symbol=sym,
                    timestamp=ts_str,
                    signal=str(getattr(r, "direction", "LONG") or "LONG").upper(),
                    quality_score=int(conf),
                    quality_grade=q_grade,
                    regime=str(getattr(r, "regime", None) or "RANGING").upper(),
                    hour_ist=hour_ist,
                    confidence=conf,
                    data_quality=100.0,
                    outcome=outcome,
                    false_reason=false_reason,
                    mfe_r=float(getattr(r, "mfe_r", None) or 0.0),
                    mae_r=float(getattr(r, "mae_r", None) or 0.0),
                    realized_r=realized_r,
                )
                self._records.append(rec)
                existing_keys.add(key)
                added += 1

            if added > 0 and save_snapshot:
                self._save()
            if added > 0:
                logger.info("Hydrated %d TradeOutcome rows into TradeJournal", added)
        except Exception as exc:
            logger.debug("Failed hydrating journal from TradeOutcome: %s", exc)
        return added

    def _hydrate_from_paper_trades(self, *, save_snapshot: bool = True) -> int:
        """Hydrate journal records from persistent paper trade state."""
        added = 0
        try:
            from datetime import timezone, timedelta
            from db.runtime_state import get_runtime_state
            ist = timezone(timedelta(hours=5, minutes=30))
            data = get_runtime_state("paper_trading_state:v1")
            if not data or not isinstance(data, dict):
                return 0
            trades = data.get("trades", [])
            existing_keys = {(str(r.symbol).upper(), str(r.timestamp)) for r in self._records}

            for t in trades:
                status_str = str(t.get("status") or "").upper()
                if status_str == "OPEN":
                    continue
                entry_dt_str = str(t.get("entry_time") or t.get("exit_time") or "")
                sym = str(t.get("symbol") or "")
                if not sym:
                    continue
                key = (sym.upper(), entry_dt_str)
                if key in existing_keys:
                    continue

                pnl = float(t.get("total_pnl") or t.get("pnl") or 0.0)
                outcome = 1 if pnl > 0 else (-1 if pnl < 0 else 0)
                hour_ist = 10
                if entry_dt_str:
                    try:
                        dt = datetime.fromisoformat(entry_dt_str.replace("Z", "+00:00"))
                        dt_ist = dt.astimezone(ist) if dt.tzinfo else dt
                        hour_ist = dt_ist.hour
                    except Exception:
                        pass

                conf = float(t.get("confidence") or 60.0)
                q_grade = "A" if conf >= 75 else ("B" if conf >= 55 else "C")
                false_reason = ""
                if outcome < 0:
                    if "SL" in status_str or "STOP" in status_str:
                        false_reason = "POOR_SR_POSITION"
                    else:
                        false_reason = "NO_FOLLOW_THROUGH"

                realized_r = self._compute_realized_r(
                    direction=str(t.get("direction", "LONG") or "LONG"),
                    entry_price=float(t.get("entry_price") or 0.0),
                    exit_price=float(t.get("exit_price") or 0.0),
                    stop_loss=t.get("stop_loss"),
                    outcome=outcome,
                )

                rec = SignalOutcome(
                    symbol=sym,
                    timestamp=entry_dt_str or datetime.now().isoformat(),
                    signal=str(t.get("direction", "LONG") or "LONG").upper(),
                    quality_score=int(conf),
                    quality_grade=q_grade,
                    regime=str(t.get("regime") or "RANGING").upper(),
                    hour_ist=hour_ist,
                    confidence=conf,
                    data_quality=100.0,
                    outcome=outcome,
                    false_reason=false_reason,
                    mfe_r=float(t.get("mfe_r") or 0.0),
                    mae_r=float(t.get("mae_r") or 0.0),
                    realized_r=realized_r,
                )
                self._records.append(rec)
                existing_keys.add(key)
                added += 1

            if added > 0 and save_snapshot:
                self._save()
                logger.info("Hydrated %d closed paper trades into TradeJournal", added)
        except Exception as exc:
            logger.debug("Failed hydrating journal from paper trades: %s", exc)
        return added

    # ── Recording ─────────────────────────────────────────────────────────────

    def record_signal(self, signal_data: dict, data_quality: float = 100.0) -> None:
        """
        Record a new LONG or SHORT signal.

        signal_data keys (from _get_signal_for_symbol / server):
          symbol, signal, timestamp, confidence, regime,
          quality_score, quality_grade
        """
        self._ensure_loaded()

        sig = signal_data.get("signal", "HOLD")
        if sig not in ("LONG", "SHORT"):
            return   # Only record actionable signals

        # Derive IST hour from timestamp
        try:
            ts = datetime.fromisoformat(signal_data.get("timestamp", ""))
            # Convert to IST (UTC+5:30)
            from datetime import timezone, timedelta
            IST = timezone(timedelta(hours=5, minutes=30))
            ts_ist = ts.astimezone(IST) if ts.tzinfo else ts
            hour_ist = ts_ist.hour
        except Exception:
            hour_ist = 0

        record = SignalOutcome(
            symbol       = str(signal_data.get("symbol", "")),
            timestamp    = str(signal_data.get("timestamp", "")),
            signal       = sig,
            quality_score= int(signal_data.get("quality_score", 0)),
            quality_grade= str(signal_data.get("quality_grade", "D")),
            regime       = str(signal_data.get("regime", "RANGING")),
            hour_ist     = hour_ist,
            confidence   = float(signal_data.get("confidence", 0)),
            data_quality = float(data_quality),
            outcome      = _PENDING,
            false_reason = "UNKNOWN",
        )
        self._records.append(record)
        self._save()

    def record_outcome(
        self,
        symbol: str,
        timestamp: str,
        outcome: int,
        false_reason: str = "UNKNOWN",
        mfe_r: float = 0.0,
        mae_r: float = 0.0,
        realized_r: float = 0.0,
    ) -> bool:
        """
        Update the outcome of a previously recorded signal.
        Returns True if the record was found and updated.
        """
        self._ensure_loaded()
        for rec in reversed(self._records):
            if rec.symbol == symbol and rec.timestamp == timestamp and rec.outcome == _PENDING:
                rec.outcome      = outcome
                rec.false_reason = false_reason if outcome != 1 else ""
                rec.mfe_r        = float(mfe_r)
                rec.mae_r        = float(mae_r)
                rec.realized_r   = float(realized_r)
                self._save()
                return True
        return False

    def get_mfe_mae_diagnostics(self) -> dict:
        """
        Compute empirical MFE/MAE distribution metrics for resolved trades:
        - median_mfe_r: Median favorable excursion reached
        - median_mae_r: Median adverse excursion experienced
        - tp_tuning_ratio: median_mfe_r / realized_r
        - sl_buffer_ratio: median_mae_r on winning trades
        """
        self._ensure_loaded()
        resolved = [
            r for r in self._records
            if r.outcome in (1, -1, 0) and (r.mfe_r > 0 or r.mae_r > 0 or r.realized_r != 0.0)
        ]
        if not resolved:
            return {
                "sample_size": 0,
                "median_mfe_r": 0.0,
                "median_mae_r": 0.0,
                "win_median_mae_r": 0.0,
                "tp_tuning_advice": "INSUFFICIENT_DATA",
                "sl_buffer_advice": "INSUFFICIENT_DATA",
            }
        import statistics
        mfe_vals = [r.mfe_r for r in resolved]
        mae_vals = [r.mae_r for r in resolved]
        med_mfe = statistics.median(mfe_vals) if mfe_vals else 0.0
        med_mae = statistics.median(mae_vals) if mae_vals else 0.0

        wins = [r for r in resolved if r.outcome == 1]
        win_mae = statistics.median([r.mae_r for r in wins]) if wins else med_mae

        tp_advice = "EXPAND_TP" if med_mfe > 2.0 else ("TIGHTEN_TP" if med_mfe < 1.0 else "OPTIMAL")
        sl_advice = "TIGHTEN_SL" if win_mae < 0.35 else "ADEQUATE"

        return {
            "sample_size": len(resolved),
            "median_mfe_r": round(float(med_mfe), 2),
            "median_mae_r": round(float(med_mae), 2),
            "win_median_mae_r": round(float(win_mae), 2),
            "tp_tuning_advice": tp_advice,
            "sl_buffer_advice": sl_advice,
        }

    def resolve_pending_outcomes(self, df: pd.DataFrame, symbol: str) -> int:
        """
        Attempt to resolve PENDING outcomes for `symbol` using the latest df.
        Uses label_1r2r_outcome internally.
        Returns count of resolved outcomes.
        """
        self._ensure_loaded()
        import pandas as pd
        from agents.feature_engine.label_generator import label_1r2r_outcome
        from config import settings

        pending = [r for r in self._records if r.symbol == symbol and r.outcome == _PENDING]
        if not pending:
            return 0

        labels = label_1r2r_outcome(df)
        resolved = 0

        for rec in pending:
            try:
                # Find the bar in df matching the signal timestamp
                if "timestamp" in df.columns:
                    ts_series = pd.to_datetime(df["timestamp"])
                elif isinstance(df.index, pd.DatetimeIndex):
                    ts_series = df.index.to_series()
                else:
                    continue

                signal_ts = pd.Timestamp(rec.timestamp)
                # Nearest match within 1 minute
                diffs = (ts_series - signal_ts).abs()
                nearest_pos = diffs.idxmin()
                if diffs[nearest_pos] > pd.Timedelta(minutes=2):
                    continue

                iloc_pos = df.index.get_loc(nearest_pos)
                label = int(labels.iloc[iloc_pos])

                if label == _PENDING:
                    continue   # Not yet resolvable

                reason = "UNKNOWN"
                if label == -1:
                    reason = _infer_false_reason(df.iloc[iloc_pos], rec.signal)
                elif label == 0:
                    reason = "NO_FOLLOW_THROUGH"

                rec.outcome      = label
                rec.false_reason = reason if label != 1 else ""
                resolved += 1

            except Exception as exc:
                logger.debug("Could not resolve outcome for %s@%s: %s", symbol, rec.timestamp, exc)

        if resolved:
            self._save()
            logger.info("Resolved %d pending outcomes for %s", resolved, symbol)

        return resolved

    # ── Scorecard ─────────────────────────────────────────────────────────────

    def get_scorecard(self) -> dict:
        """
        Compute multi-dimensional win-rate scorecard from all resolved records.
        Returns dict ready to JSON-serialise for /api/analytics/scorecard.
        """
        self._ensure_loaded()
        self._hydrate_from_paper_trades()

        resolved = [r for r in self._records if r.outcome in (1, -1, 0)]
        total    = len(resolved)

        if total == 0:
            return _empty_scorecard()

        # ── By regime ──
        by_regime = _group_winrate(resolved, lambda r: r.regime)

        # ── By symbol (top 15 by volume) ──
        by_symbol = _group_winrate(resolved, lambda r: r.symbol)
        # Sort by signal count descending, keep top 15
        by_symbol = dict(
            sorted(by_symbol.items(), key=lambda kv: kv[1]["total"], reverse=True)[:15]
        )

        # ── By hour (IST) ──
        by_hour = _group_winrate(resolved, lambda r: str(r.hour_ist))

        # ── By confidence bucket ──
        def conf_bucket(r: SignalOutcome) -> str:
            c = r.confidence
            if c < 30:   return "0-30"
            if c < 50:   return "30-50"
            if c < 70:   return "50-70"
            return "70-100"
        by_confidence = _group_winrate(resolved, conf_bucket)

        # ── By quality grade ──
        by_quality_grade = _group_winrate(resolved, lambda r: r.quality_grade)

        # ── False signal reasons (only LOSS/TIMEOUT records) ──
        false_reasons: Dict[str, int] = defaultdict(int)
        for r in resolved:
            if r.outcome in (-1, 0) and r.false_reason:
                false_reasons[r.false_reason] += 1
        false_reasons_sorted = dict(
            sorted(false_reasons.items(), key=lambda kv: kv[1], reverse=True)
        )

        # ── Overall stats ──
        wins = sum(1 for r in resolved if r.outcome == 1)
        losses = sum(1 for r in resolved if r.outcome == -1)
        timeouts = sum(1 for r in resolved if r.outcome == 0)
        decided = wins + losses
        pending = sum(1 for r in self._records if r.outcome == _PENDING)

        resolved_win_rate = round(wins / decided, 4) if decided > 0 else 0.0
        resolution_rate = round(decided / total, 4) if total > 0 else 0.0
        sample_status = "SUFFICIENT (n>=30)" if decided >= 30 else "INSUFFICIENT RESOLVED SAMPLE"

        # ── Institutional Expectancy & R-Multiple Attribution ──
        win_records = [r for r in resolved if r.outcome == 1]
        loss_records = [r for r in resolved if r.outcome == -1]

        win_r_list = [r.realized_r if r.realized_r > 0 else 2.0 for r in win_records]
        loss_r_list = [abs(r.realized_r) if r.realized_r < 0 else 1.0 for r in loss_records]

        total_gain_r = sum(win_r_list)
        total_loss_r = sum(loss_r_list)

        avg_win_r = round(total_gain_r / len(win_records), 2) if win_records else 0.0
        avg_loss_r = round(total_loss_r / len(loss_records), 2) if loss_records else 0.0

        if decided > 0:
            win_pct = wins / decided
            loss_pct = losses / decided
            expectancy_r = round((win_pct * avg_win_r) - (loss_pct * avg_loss_r), 3)
            profit_factor = round(total_gain_r / total_loss_r, 2) if total_loss_r > 0 else (99.0 if total_gain_r > 0 else 0.0)
            payoff_ratio = round(avg_win_r / avg_loss_r, 2) if avg_loss_r > 0 else 0.0
        else:
            expectancy_r = 0.0
            profit_factor = 0.0
            payoff_ratio = 0.0

        # Max consecutive losses & Max Drawdown in R-multiples
        consec_losses = 0
        max_consec_losses = 0
        cum_r = 0.0
        peak_r = 0.0
        max_dd_r = 0.0

        for r in resolved:
            if r.outcome == -1:
                consec_losses += 1
                max_consec_losses = max(max_consec_losses, consec_losses)
                trade_r = -(abs(r.realized_r) if r.realized_r < 0 else 1.0)
            elif r.outcome == 1:
                consec_losses = 0
                trade_r = r.realized_r if r.realized_r > 0 else 2.0
            else:
                trade_r = 0.0

            cum_r += trade_r
            if cum_r > peak_r:
                peak_r = cum_r
            dd = peak_r - cum_r
            if dd > max_dd_r:
                max_dd_r = dd

        mfe_mae_diag = self.get_mfe_mae_diagnostics()

        return {
            "total_signals":       total,
            "resolved":            decided,
            "pending_count":       pending,
            "wins":                wins,
            "losses":              losses,
            "timeouts":            timeouts,
            "resolved_win_rate":   resolved_win_rate,
            "overall_win_rate":    resolved_win_rate,  # Win rate strictly on resolved outcomes
            "resolution_rate":     resolution_rate,
            "sample_status":       sample_status,
            "expectancy_r":         expectancy_r,
            "profit_factor":        profit_factor,
            "payoff_ratio":         payoff_ratio,
            "avg_win_r":            avg_win_r,
            "avg_loss_r":           avg_loss_r,
            "max_consecutive_losses": max_consec_losses,
            "max_drawdown_r":       round(max_dd_r, 2),
            "mfe_mae_diagnostics":  mfe_mae_diag,
            "by_regime":           by_regime,
            "by_symbol":           by_symbol,
            "by_hour":             by_hour,
            "by_confidence":       by_confidence,
            "by_quality_grade":    by_quality_grade,
            "false_signal_reasons": false_reasons_sorted,
            "generated_at":        datetime.now().isoformat(),
        }

    # ── Adaptive Thresholds ───────────────────────────────────────────────────

    def get_adaptive_thresholds(self, min_signals: int = 20) -> dict[str, int]:
        """
        Compute quality threshold adjustments based on historical win rates.

        Analyses resolved outcomes per (regime, direction) tuple:
          - Win rate < 40% over last 30 signals → raise quality_threshold by +10
          - Win rate > 65% → lower quality_threshold by -5 (allow more signals)
          - Otherwise → no adjustment (0)

        Returns dict like:
          {"TRENDING_LONG": -5, "RANGING_SHORT": 10, "HIGH_VOLATILITY_LONG": 0, ...}
        """
        self._ensure_loaded()

        resolved = [r for r in self._records if r.outcome in (1, -1, 0)]
        if len(resolved) < min_signals:
            return {}   # Not enough data to adapt

        adjustments: dict[str, int] = {}

        # Group by (regime, direction)
        groups: dict[str, list] = defaultdict(list)
        for r in resolved:
            key = f"{r.regime}_{r.signal}"
            groups[key].append(r)

        for key, records in groups.items():
            # Use only the last 30 signals for recency
            recent = records[-30:]
            if len(recent) < 10:
                continue   # Not enough data for this key

            wins = sum(1 for r in recent if r.outcome == 1)
            win_rate = wins / len(recent)

            if win_rate < 0.40:
                adjustments[key] = 10    # Tighten: too many losers
            elif win_rate > 0.65:
                adjustments[key] = -5    # Loosen: missing good trades
            else:
                adjustments[key] = 0

        return adjustments

    def get_edge_score(
        self,
        symbol: str,
        regime: str = "UNKNOWN",
        hour_ist: Optional[int] = None,
    ) -> dict:
        """
        Evaluate statistical edge for a potential setup based on historical outcomes.
        Returns:
          - edge_rating: "STRONG_EDGE" | "MODERATE_EDGE" | "NEUTRAL" | "NEGATIVE_EXPECTANCY"
          - expectancy_r: float
          - win_rate: float
          - sample_size: int
          - recommended_action: "BOOST_SETUP" | "ALLOW" | "SUPPRESS_TO_HOLD"
          - rationale: str
        """
        self._ensure_loaded()
        resolved = [r for r in self._records if r.outcome in (1, -1)]

        sym_norm = str(symbol or "").upper().replace(".NS", "").replace("/", "")
        reg_norm = str(regime or "UNKNOWN").upper()

        sym_matching = [
            r for r in resolved
            if r.symbol.upper().replace(".NS", "").replace("/", "") == sym_norm
        ]
        if len(sym_matching) >= 5:
            matching = sym_matching
        else:
            reg_matching = [r for r in resolved if r.regime == reg_norm]
            if len(reg_matching) >= 5:
                matching = reg_matching
            else:
                matching = []

        if len(matching) < 5:
            # Cold-start baseline: allow execution with neutral edge
            return {
                "edge_rating": "NEUTRAL",
                "expectancy_r": 0.0,
                "win_rate": 0.5,
                "sample_size": len(matching),
                "recommended_action": "ALLOW",
                "rationale": "Sample size < 5; default neutral edge.",
            }

        wins = sum(1 for r in matching if r.outcome == 1)
        losses = sum(1 for r in matching if r.outcome == -1)
        decided = wins + losses
        wr = wins / decided if decided > 0 else 0.5

        gains = sum(r.realized_r if r.realized_r > 0 else 2.0 for r in matching if r.outcome == 1)
        costs = sum(abs(r.realized_r) if r.realized_r < 0 else 1.0 for r in matching if r.outcome == -1)

        avg_w = gains / wins if wins > 0 else 2.0
        avg_l = costs / losses if losses > 0 else 1.0
        exp_r = round((wr * avg_w) - ((1.0 - wr) * avg_l), 3)

        if exp_r < -0.15 or (wr < 0.40 and decided >= 6):
            return {
                "edge_rating": "NEGATIVE_EXPECTANCY",
                "expectancy_r": exp_r,
                "win_rate": round(wr, 3),
                "sample_size": decided,
                "recommended_action": "SUPPRESS_TO_HOLD",
                "rationale": f"Negative statistical edge ({exp_r:+.2f}R, {wr*100:.1f}% WR over n={decided}).",
            }
        elif exp_r >= 0.40 and wr >= 0.58 and decided >= 6:
            return {
                "edge_rating": "STRONG_EDGE",
                "expectancy_r": exp_r,
                "win_rate": round(wr, 3),
                "sample_size": decided,
                "recommended_action": "BOOST_SETUP",
                "rationale": f"Strong statistical edge ({exp_r:+.2f}R, {wr*100:.1f}% WR over n={decided}).",
            }
        else:
            return {
                "edge_rating": "MODERATE_EDGE",
                "expectancy_r": exp_r,
                "win_rate": round(wr, 3),
                "sample_size": decided,
                "recommended_action": "ALLOW",
                "rationale": f"Acceptable statistical edge ({exp_r:+.2f}R, {wr*100:.1f}% WR over n={decided}).",
            }

    # ── Utility ───────────────────────────────────────────────────────────────

    def get_recent_signals(self, limit: int = 50) -> list[dict]:
        """Return the most recent `limit` recorded signals as dicts."""
        self._ensure_loaded()
        return [asdict(r) for r in self._records[-limit:]]

    def total_count(self) -> int:
        self._ensure_loaded()
        return len(self._records)


# ─────────────────────────────────────────────────────────────────────────────
# Module-level singleton — one journal for the whole server process
# ─────────────────────────────────────────────────────────────────────────────

_journal: TradeJournal | None = None


def get_journal() -> TradeJournal:
    global _journal
    if _journal is None:
        _journal = TradeJournal()
    return _journal


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _group_winrate(
    records: list[SignalOutcome],
    key_fn,
) -> dict:
    """Aggregate win/loss/total/rate, expectancy, and profit factor by a key function."""
    groups: dict[str, dict] = defaultdict(
        lambda: {"win": 0, "loss": 0, "timeout": 0, "total": 0, "gain_r": 0.0, "loss_r": 0.0}
    )
    for r in records:
        k = key_fn(r)
        groups[k]["total"] += 1
        if r.outcome == 1:
            groups[k]["win"] += 1
            gain = r.realized_r if r.realized_r > 0 else 2.0
            groups[k]["gain_r"] += gain
        elif r.outcome == -1:
            groups[k]["loss"] += 1
            loss = abs(r.realized_r) if r.realized_r < 0 else 1.0
            groups[k]["loss_r"] += loss
        else:
            groups[k]["timeout"] += 1

    out = {}
    for k, v in groups.items():
        t = v["total"]
        decided = v["win"] + v["loss"]
        wr = round(v["win"] / decided, 4) if decided > 0 else 0.0
        avg_w = v["gain_r"] / v["win"] if v["win"] > 0 else 0.0
        avg_l = v["loss_r"] / v["loss"] if v["loss"] > 0 else 0.0
        exp_r = round((wr * avg_w) - ((1.0 - wr) * avg_l), 3) if decided > 0 else 0.0
        pf = round(v["gain_r"] / v["loss_r"], 2) if v["loss_r"] > 0 else (99.0 if v["gain_r"] > 0 else 0.0)

        out[k] = {
            "win":                  v["win"],
            "loss":                 v["loss"],
            "timeout":              v["timeout"],
            "resolved":             decided,
            "total":                t,
            "resolved_win_rate":    wr,
            "win_rate":             wr,
            "resolution_rate":      round(decided / t, 4) if t > 0 else 0.0,
            "expectancy_r":         exp_r,
            "profit_factor":        pf,
            "avg_win_r":            round(avg_w, 2),
            "avg_loss_r":           round(avg_l, 2),
        }
    return out


def _infer_false_reason(row, signal: str) -> str:
    """Heuristic: guess the primary reason a signal failed."""
    htf = str(row.get("htf_trend", "")).upper()
    is_long = signal == "LONG"

    if is_long and "BEAR" in htf:
        return "AGAINST_TREND"
    if not is_long and "BULL" in htf:
        return "AGAINST_TREND"

    vol_ratio = row.get("volume_ratio_20")
    if vol_ratio is not None and float(vol_ratio or 0) < 0.5:
        return "LOW_VOLUME"

    session_q = row.get("session_quality")
    if session_q is not None and float(session_q or 1) < 0.5:
        return "BAD_SESSION"

    return "NO_FOLLOW_THROUGH"


def _empty_scorecard() -> dict:
    return {
        "total_signals":        0,
        "resolved":             0,
        "overall_win_rate":     0.0,
        "resolved_win_rate":    0.0,
        "resolution_rate":      0.0,
        "expectancy_r":         0.0,
        "profit_factor":        0.0,
        "payoff_ratio":         0.0,
        "avg_win_r":            0.0,
        "avg_loss_r":           0.0,
        "max_consecutive_losses": 0,
        "max_drawdown_r":       0.0,
        "sample_status":        "NO DATA",
        "wins":                 0,
        "losses":               0,
        "timeouts":             0,
        "by_regime":            {},
        "by_symbol":            {},
        "by_hour":              {},
        "by_confidence":        {},
        "by_quality_grade":     {},
        "false_signal_reasons": {},
        "pending_count":        0,
        "generated_at":         datetime.now().isoformat(),
        "message":              "No resolved signals yet. Scorecard builds as trades complete.",
    }


# Needed inside the class methods
import pandas as pd  # noqa: E402 (placed after class to avoid circular import issues)
