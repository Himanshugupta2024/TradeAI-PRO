"""
TradeAI-PRO — Autonomous Execution Daemon & Position Manager.

Handles:
  1. 100% Autonomous Zero-Click Paper Trade Execution during active market windows.
  2. Multi-Asset concurrency control (NSE Equities + Top Crypto majors, capped at 5).
  3. Dynamic trade management:
     - Breakeven trailing stop at +1R.
     - 50% partial profit booking at +1.5R.
     - EOD auto-square-off at 15:15 IST for intraday equities.
     - 24/7 ATR trailing stop for crypto assets.
  4. Decision feed logging & Telegram broadcast.
  5. Daily 15:45 IST Post-Market Self-Learning EOD Review.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from config import settings
from agents.execution.paper_trading import PaperTradingEngine, PaperTrade

log = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    return datetime.now(tz=_IST)


def _today_ist() -> str:
    return _now_ist().date().isoformat()


def _parse_decision_timestamp(ts_val: Any) -> float:
    """Parse an ISO/datetime feed timestamp into UTC epoch seconds for chronological sorting."""
    if not ts_val:
        return 0.0
    try:
        if isinstance(ts_val, datetime):
            dt = ts_val
        else:
            raw = str(ts_val).strip()
            if not raw:
                return 0.0
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return 0.0


def _merge_decision_entries(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    max_entries: int = 100,
) -> list[dict[str, Any]]:
    """Merge decision feed lists, deduplicate by `id`, sort newest-first, and cap length."""
    by_id: dict[str, tuple[int, float, dict[str, Any]]] = {}
    without_id: list[tuple[int, float, dict[str, Any]]] = []
    seq = 0

    for source in (primary or [], secondary or []):
        if not isinstance(source, list):
            continue
        for raw_item in source:
            if not isinstance(raw_item, dict):
                continue
            item = dict(raw_item)
            ts_num = _parse_decision_timestamp(item.get("timestamp"))
            raw_id = item.get("id")
            key = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else ""
            if not key:
                without_id.append((seq, ts_num, item))
                seq += 1
                continue
            if key not in by_id:
                by_id[key] = (seq, ts_num, item)
            else:
                prev_seq, prev_ts, prev_item = by_id[key]
                if ts_num > prev_ts:
                    merged = dict(prev_item)
                    for k, v in item.items():
                        if v is not None and v != "" and v != {}:
                            merged[k] = v
                    by_id[key] = (prev_seq, ts_num, merged)
                else:
                    merged = dict(item)
                    for k, v in prev_item.items():
                        if v is not None and v != "" and v != {}:
                            merged[k] = v
                    by_id[key] = (prev_seq, prev_ts, merged)
            seq += 1

    combined = list(by_id.values()) + without_id
    combined.sort(key=lambda rec: (rec[1], -rec[0]), reverse=True)
    return [rec[2] for rec in combined[: max(1, int(max_entries or 100))]]


def _resolve_knob_override(name: str, default: Any, caster):
    """Return the operator override for `name` if present, else `default`.

    Never raises — an unreadable override store falls back to configuration.
    Values are validated on write, so a plain cast is sufficient here.
    """
    try:
        from agents.execution.runtime_controls import get_override_state

        values = get_override_state().get("values") or {}
        if name in values:
            return caster(values[name])
    except Exception as exc:
        log.debug("Runtime override lookup failed for %s: %s", name, exc)
    return default


class AutonomousExecutionDaemon:
    """
    Autonomous Execution Daemon for TradeAI-PRO.
    Manages autonomous entry, live exit rules, learning triggers, and decision feeds.
    """

    def __init__(
        self,
        max_positions: int = 5,
        min_qs_score: float = 50.0,
        min_ai_confidence: float = 40.0,
        max_portfolio_heat: float = 0.15,
    ) -> None:
        # Configured defaults are captured once; the live accessors below layer
        # operator runtime overrides on top of them per decision.
        self._default_max_positions: int = int(os.getenv("AUTONOMOUS_MAX_POSITIONS", str(max_positions)))
        self._default_min_qs_score: float = float(os.getenv("AUTONOMOUS_MIN_QS_SCORE", str(min_qs_score)))
        self._default_min_ai_confidence: float = float(
            os.getenv("AUTONOMOUS_MIN_AI_CONFIDENCE", str(min_ai_confidence))
        )
        self.cost_filter_enabled: bool = os.getenv(
            "AUTONOMOUS_COST_FILTER_ENABLED",
            str(getattr(settings, "AUTONOMOUS_COST_FILTER_ENABLED", True)),
        ).strip().lower() in ("1", "true", "yes", "on")
        self.max_cost_r: float = float(
            os.getenv("AUTONOMOUS_MAX_COST_R", str(getattr(settings, "AUTONOMOUS_MAX_COST_R", 0.20)))
        )
        raw_q = os.getenv(
            "AUTONOMOUS_QUARANTINED_STRATEGIES",
            str(getattr(settings, "AUTONOMOUS_QUARANTINED_STRATEGIES", "PDH_BREAKOUT,EMA")),
        )
        self.quarantined_strategies: frozenset[str] = frozenset(
            s.strip().upper() for s in str(raw_q or "").split(",") if s.strip()
        )
        self.max_portfolio_heat: float = max_portfolio_heat
        self._max_log_entries: int = 100
        self._decision_log: list[dict[str, Any]] = []
        self._decision_log_overridden: bool = False
        self._last_feed_sync_mono: float = 0.0
        self._feed_sync_lock = threading.RLock()
        persisted_enabled = None
        try:
            from db.runtime_state import get_runtime_state
            persisted_enabled = get_runtime_state("autonomous_trading_enabled")
            raw_feed = get_runtime_state("autonomous_feed:v1", []) or []
            if isinstance(raw_feed, list):
                self._decision_log = _merge_decision_entries(
                    raw_feed, [], max_entries=self._max_log_entries
                )
                self._last_feed_sync_mono = time.monotonic()
        except Exception:
            self._decision_log = []
        if isinstance(persisted_enabled, bool):
            self.enabled = persisted_enabled
        else:
            self.enabled = os.getenv("AUTONOMOUS_TRADING_ENABLED", "true").lower() in ("1", "true", "yes")
        self.last_eod_review_date: Optional[str] = None
        self._last_scan_time: Optional[str] = None

    @property
    def decision_log(self) -> list[dict[str, Any]]:
        return self._decision_log

    @decision_log.setter
    def decision_log(self, value: list[dict[str, Any]]) -> None:
        with self._feed_sync_lock:
            self._decision_log = list(value) if isinstance(value, list) else []
            self._decision_log_overridden = True

    def sync_decision_log(
        self,
        *,
        force: bool = False,
        min_interval_sec: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Reload and merge persisted autonomous_feed:v1 entries into memory safely."""
        with self._feed_sync_lock:
            if self._decision_log_overridden and not force:
                return self._decision_log
            now_m = time.monotonic()
            if (
                not force
                and min_interval_sec > 0.0
                and (now_m - self._last_feed_sync_mono) < min_interval_sec
            ):
                return self._decision_log
            try:
                from db.runtime_state import get_runtime_state

                raw_persisted = get_runtime_state("autonomous_feed:v1", []) or []
            except Exception as exc:
                log.debug("Autonomous feed DB reload skipped: %s", exc)
                return self._decision_log
            self._last_feed_sync_mono = time.monotonic()
            if isinstance(raw_persisted, list):
                self._decision_log = _merge_decision_entries(
                    self._decision_log,
                    raw_persisted,
                    max_entries=self._max_log_entries,
                )
                if force:
                    self._decision_log_overridden = False
            return self._decision_log

    # ── Live operator-tunable thresholds ─────────────────────────────────────
    # These resolve through the operator override store on every read, so a
    # runtime knob change takes effect on the next daemon cycle without a
    # restart. Resolution order is: operator override → configured default
    # (env var if set, else the constructor argument captured in `__init__`).
    # If the override store is unreadable the configured default is used.
    @property
    def max_positions(self) -> int:
        return _resolve_knob_override("AUTONOMOUS_MAX_POSITIONS", self._default_max_positions, int)

    @max_positions.setter
    def max_positions(self, value: int) -> None:
        self._default_max_positions = int(value)

    @property
    def min_qs_score(self) -> float:
        return _resolve_knob_override("AUTONOMOUS_MIN_QS_SCORE", self._default_min_qs_score, float)

    @min_qs_score.setter
    def min_qs_score(self, value: float) -> None:
        self._default_min_qs_score = float(value)

    @property
    def min_ai_confidence(self) -> float:
        return _resolve_knob_override(
            "AUTONOMOUS_MIN_AI_CONFIDENCE", self._default_min_ai_confidence, float
        )

    @min_ai_confidence.setter
    def min_ai_confidence(self, value: float) -> None:
        self._default_min_ai_confidence = float(value)

    def record_decision(
        self,
        action: str,
        symbol: str,
        direction: str,
        price: float,
        reason: str,
        qs_score: float = 0.0,
        ai_confidence: float = 0.0,
        pnl_pct: Optional[float] = None,
        trade_id: Optional[int] = None,
        skip_reasons: Optional[dict[str, int]] = None,
    ) -> dict[str, Any]:
        """Record an autonomous action in the decision feed."""
        now_ist = _now_ist()
        entry = {
            "id": f"dec-{int(now_ist.timestamp() * 1000)}-{uuid.uuid4().hex[:6]}",
            "timestamp": now_ist.isoformat(),
            "action": action,
            "symbol": symbol,
            "direction": direction,
            "price": round(price, 2),
            "qs_score": round(qs_score, 1),
            "ai_confidence": round(ai_confidence, 1),
            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
            "trade_id": trade_id,
            "reason": reason,
            "asset_class": "CRYPTO" if "/" in symbol else "EQUITY",
        }
        if skip_reasons:
            entry["skip_reasons"] = dict(skip_reasons)
        with self._feed_sync_lock:
            persisted: list[dict[str, Any]] = []
            try:
                from db.runtime_state import get_runtime_state

                raw_persisted = get_runtime_state("autonomous_feed:v1", [])
                if isinstance(raw_persisted, list):
                    persisted = raw_persisted
            except Exception as exc:
                log.debug("Autonomous feed pre-write read failed (falling back to local log): %s", exc)

            local_plus_new = _merge_decision_entries(
                [entry],
                self._decision_log,
                max_entries=self._max_log_entries,
            )
            merged_to_persist = _merge_decision_entries(
                local_plus_new,
                persisted,
                max_entries=self._max_log_entries,
            )
            if self._decision_log_overridden:
                self._decision_log = local_plus_new
            else:
                self._decision_log = list(merged_to_persist)
            self._last_feed_sync_mono = time.monotonic()

            try:
                from db.runtime_state import set_runtime_state

                set_runtime_state("autonomous_feed:v1", merged_to_persist)
            except Exception as exc:
                log.debug("Autonomous feed runtime state persist failed: %s", exc)
        return entry

    def _get_regime_thresholds(self, regime: str) -> tuple[float, float]:
        """
        Dynamically scale quality score and AI confidence thresholds based on regime:
        - HIGH_VOLATILITY / CHOPPY / RANGING: Require higher quality score (60.0) and confidence (50.0%)
        - TRENDING / NORMAL: Base thresholds
        """
        reg = str(regime or "").upper()
        if reg in ("HIGH_VOLATILITY", "CHOPPY", "RANGING", "VOLATILE"):
            return max(self.min_qs_score, 60.0), max(self.min_ai_confidence, 50.0)
        return self.min_qs_score, self.min_ai_confidence

    def _is_feed_stale(
        self,
        symbol: str,
        timestamp_val: Any,
        max_nse_age_seconds: int = 600,     # 10 minutes
        max_crypto_age_seconds: int = 300,  # 5 minutes
    ) -> tuple[bool, str]:
        """
        Check whether the price feed timestamp is excessively stale for live autonomous execution.
        """
        if not timestamp_val:
            return True, "STALE_UNKNOWN (missing timestamp)"
        try:
            ts_str = str(timestamp_val).strip()
            if ts_str.isdigit():
                bar_dt = datetime.fromtimestamp(float(ts_str), tz=timezone.utc)
            else:
                bar_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if bar_dt.tzinfo is None:
                bar_dt = bar_dt.replace(tzinfo=_IST if "/" not in symbol else timezone.utc)
        except Exception:
            return True, "STALE_UNKNOWN (unparseable timestamp)"

        now_utc = datetime.now(timezone.utc)
        bar_utc = bar_dt.astimezone(timezone.utc)
        age_seconds = max(0.0, (now_utc - bar_utc).total_seconds())

        if "/" in symbol:
            if age_seconds > max_crypto_age_seconds:
                return True, f"Crypto feed stale ({int(age_seconds)}s > {max_crypto_age_seconds}s)"
            return False, "FRESH"

        # NSE Equities: only stale during active trading window
        try:
            from agents.execution.market_control import is_nse_activity_window_active
            is_active, _ = is_nse_activity_window_active()
        except Exception:
            is_active = True

        if is_active and age_seconds > max_nse_age_seconds:
            return True, f"NSE feed stale ({int(age_seconds)}s > {max_nse_age_seconds}s)"
        return False, "FRESH"

    def _record_gate_block(
        self,
        symbol: str,
        direction: str,
        entry: float,
        sl: float,
        tp: float,
        gate_reason: str,
        regime: str = "UNKNOWN",
    ) -> None:
        try:
            from agents.analytics.gate_ablation import get_ablation_tracker
            get_ablation_tracker().record_blocked_candidate(
                symbol=symbol,
                direction=direction,
                entry=entry,
                sl=sl,
                tp=tp,
                gate_reason=gate_reason,
                regime=regime,
            )
        except Exception as exc:
            log.debug("Gate ablation recording skipped for %s: %s", symbol, exc)

    def evaluate_signals(
        self,
        signals: list[dict[str, Any]],
        current_prices: dict[str, dict[str, Any]],
        engine: PaperTradingEngine,
    ) -> list[PaperTrade]:
        """
        Evaluate candidate signals and auto-execute top qualified setups.
        Enforces:
          - Max 8 concurrent positions across equity & crypto
          - QS Score >= 50.0 (dynamically scaled by regime)
          - AI Model Confidence >= 40.0% (dynamically scaled by regime)
          - Cooldown & correlation checks
          - Data staleness kill-switch
          - Shadow gate ablation recording
        """
        self._last_scan_time = _now_ist().isoformat()
        if not self.enabled:
            return []

        # Operator kill switch — blocks new entries only. Open positions stay
        # under the normal exit/review path so the operator can still flatten.
        try:
            from agents.execution.runtime_controls import is_trading_halted

            _halted, _halt_reason = is_trading_halted()
            if _halted:
                log.warning("[Autonomous] Cycle skipped — %s", _halt_reason)
                self.record_decision(
                    action="SKIP",
                    symbol="*",
                    direction="",
                    price=0.0,
                    reason=f"Kill switch engaged — {_halt_reason}",
                )
                return []
        except Exception as _ks_err:
            log.debug("[Autonomous] Kill switch check skipped: %s", _ks_err)

        # Resolve any pending shadow trades from earlier blocked candidates
        try:
            from agents.analytics.gate_ablation import get_ablation_tracker
            get_ablation_tracker().resolve_shadow_trades(current_prices)
        except Exception as _ab_err:
            log.debug("Shadow trade resolution skipped: %s", _ab_err)

        open_trades = engine.open_trades
        bucket_summary = (
            engine.get_slot_buckets_summary()
            if hasattr(engine, "get_slot_buckets_summary")
            else None
        )
        rem_total = max(0, self.max_positions - len(open_trades))
        if isinstance(bucket_summary, dict):
            rem_equity = min(int(bucket_summary["equity"]["remaining"]), rem_total)
            rem_global = min(int(bucket_summary["global"]["remaining"]), rem_total)
            rem_forex = min(int(bucket_summary["forex"]["remaining"]), rem_total)
        else:
            rem_equity = rem_total
            rem_global = rem_total
            rem_forex = rem_total

        if rem_equity <= 0 and rem_global <= 0:
            log.debug("[Autonomous] Max concurrent positions reached across all buckets (%d open)", len(open_trades))
            return []

        open_symbols = {engine._normalize_symbol(t.symbol) for t in open_trades}
        candidates = []

        for sig in signals:
            if not isinstance(sig, dict):
                continue

            symbol = sig.get("symbol")
            if not symbol:
                continue

            # Respect Admin Market Focus (e.g. skip NSE equities in Global-only mode)
            try:
                from agents.execution.currency import resolve_instrument_identity as _res_id
                from agents.execution.market_control import is_market_enabled as _mkt_on

                _ac, _, _ = _res_id(symbol)
                _ac_u = str(_ac or "").upper()
                _mkt_bucket = (
                    "CRYPTO" if _ac_u == "CRYPTO"
                    else "FOREX" if _ac_u == "FOREX"
                    else "COMMODITY" if _ac_u == "COMMODITY"
                    else "NSE"
                )
                if not _mkt_on(_mkt_bucket):
                    log.debug("[Autonomous] Skipping %s — market %s disabled", symbol, _mkt_bucket)
                    self.record_decision(
                        action="SKIP_MARKET_DISABLED",
                        symbol=symbol,
                        direction=str(sig.get("signal", sig.get("direction", ""))).upper(),
                        price=0.0,
                        reason=f"Market {_mkt_bucket} disabled in Admin Market Focus",
                    )
                    continue
            except Exception as _mc_err:
                log.debug("[Autonomous] Market focus check skipped for %s: %s", symbol, _mc_err)

            norm_sym = engine._normalize_symbol(symbol)
            if norm_sym in open_symbols:
                continue

            direction = str(sig.get("signal", sig.get("direction", sig.get("action", "HOLD")))).upper()
            if direction not in ("LONG", "SHORT", "BUY", "SELL"):
                continue

            norm_dir = "LONG" if direction in ("LONG", "BUY") else "SHORT"

            price_info = current_prices.get(symbol) or {}
            entry = float(sig.get("entry", sig.get("entry_price", price_info.get("close", 0.0))))
            sl = float(sig.get("stop_loss", sig.get("sl", 0.0)))
            tp = float(sig.get("target", sig.get("tp", 0.0)))

            cand_regime = str(sig.get("regime", "UNKNOWN"))

            # Data staleness check
            cand_ts = price_info.get("timestamp") or price_info.get("ts") or sig.get("timestamp")
            if cand_ts:
                is_stale, stale_msg = self._is_feed_stale(symbol, cand_ts)
                if is_stale:
                    self.record_decision(
                        action="SKIP_STALE_DATA",
                        symbol=symbol,
                        direction=norm_dir,
                        price=entry if math.isfinite(entry) else 0.0,
                        reason=stale_msg,
                    )
                    continue

            # Ensure valid geometry before gate checks
            if not math.isfinite(entry) or entry <= 0:
                continue
            if norm_dir == "LONG" and not (sl < entry < tp):
                continue
            if norm_dir == "SHORT" and not (tp < entry < sl):
                continue

            qs_score = float(sig.get("quant_score", sig.get("quality_score", sig.get("qs_score", sig.get("score", 0.0)))))
            ai_conf = float(sig.get("confidence", sig.get("ai_confidence", 0.0)))
            strategy_name = str(sig.get("strategy", sig.get("signal_type", "AUTONOMOUS")))

            # Config-switched strategy quarantine (shadow-logged, never silently dropped)
            if strategy_name.strip().upper() in getattr(self, "quarantined_strategies", frozenset()):
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_STRATEGY_QUARANTINED", cand_regime)
                self.record_decision(
                    action="SKIPPED",
                    symbol=symbol,
                    direction=norm_dir,
                    price=entry,
                    reason=f"Strategy {strategy_name.upper()} quarantined via AUTONOMOUS_QUARANTINED_STRATEGIES",
                    qs_score=qs_score,
                    ai_confidence=ai_conf,
                )
                continue

            # Cost-R guardrail: block high-drag setups using full RT fee+spread+slippage breakdown
            if bool(getattr(self, "cost_filter_enabled", True)):
                _risk_dist_cost = abs(entry - sl)
                if _risk_dist_cost > 0:
                    try:
                        from agents.execution.contract_specs import compute_roundtrip_cost_breakdown

                        _bd = compute_roundtrip_cost_breakdown(symbol)
                        _cost_r = (float(_bd.get("total_frac_rt") or 0.0) * entry) / _risk_dist_cost
                        _max_cr = float(getattr(self, "max_cost_r", 0.20))
                        if _cost_r > _max_cr + 1e-12:
                            self._record_gate_block(
                                symbol, norm_dir, entry, sl, tp, "GATE_COST_R_EXCEEDS_MAX", cand_regime
                            )
                            self.record_decision(
                                action="SKIPPED",
                                symbol=symbol,
                                direction=norm_dir,
                                price=entry,
                                reason=(
                                    f"COST_R_EXCEEDS_MAX: est. {_cost_r:.3f}R "
                                    f"({_bd.get('total_bps_rt', 0)} bps RT) > {_max_cr:.2f}R max"
                                ),
                                qs_score=qs_score,
                                ai_confidence=ai_conf,
                            )
                            continue
                    except Exception as _cost_chk_err:
                        log.debug("[Autonomous] Cost-R check skipped for %s: %s", symbol, _cost_chk_err)

            # Consult closed-loop learning policy adjustments (graceful fallback if unavailable)
            policy_adj: dict[str, Any] = {}
            try:
                from agents.analytics.feedback_loop import get_learning_policy_adjustments

                try:
                    policy_adj = get_learning_policy_adjustments(strategy_name, cand_regime, direction=norm_dir) or {}
                except TypeError:
                    policy_adj = get_learning_policy_adjustments(strategy_name, cand_regime) or {}
            except (ImportError, Exception):
                policy_adj = {}

            if isinstance(policy_adj, dict) and policy_adj.get("suppress"):
                pol_reason = str(policy_adj.get("reason") or "LEARNING_POLICY_SUPPRESSED")
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_LEARNING_SUPPRESSED", cand_regime)
                self.record_decision(
                    action="SKIPPED",
                    symbol=symbol,
                    direction=norm_dir,
                    price=entry,
                    reason=pol_reason,
                    qs_score=qs_score,
                    ai_confidence=ai_conf,
                )
                continue

            # Regime-conditional thresholds (+ optional learning policy penalty)
            eff_min_qs, eff_min_conf = self._get_regime_thresholds(cand_regime)
            try:
                raw_pen = (policy_adj or {}).get("penalty")
                if raw_pen is None:
                    raw_pen = (policy_adj or {}).get("quality_threshold_delta")
                pol_penalty = float(raw_pen or 0.0)
            except (TypeError, ValueError):
                pol_penalty = 0.0
            if pol_penalty > 0.0:
                eff_min_qs += pol_penalty
            try:
                conf_pen = float((policy_adj or {}).get("confidence_penalty") or 0.0)
            except (TypeError, ValueError):
                conf_pen = 0.0
            if conf_pen > 0.0:
                eff_min_conf += conf_pen

            try:
                pol_tp_scale = (policy_adj or {}).get("tp_scale")
                tp_scale_f = float(pol_tp_scale) if pol_tp_scale is not None else 1.0
            except (TypeError, ValueError):
                tp_scale_f = 1.0
            if 0.0 < tp_scale_f < 1.0:
                risk_dist = abs(entry - sl)
                pre_rr = (abs(tp - entry) / risk_dist) if risk_dist > 0 else 0.0
                _strat_u = str(strategy_name or "").upper()
                if "SWING" in _strat_u:
                    _min_rr_floor = float(getattr(settings, "SWING_MIN_RISK_REWARD", 1.5))
                elif any(k in _strat_u for k in ("INTRADAY", "ORB", "VWAP", "GAP", "CPR", "SUPERTREND")):
                    _min_rr_floor = float(getattr(settings, "INTRADAY_MIN_RISK_REWARD", 1.5))
                else:
                    _min_rr_floor = float(getattr(settings, "MIN_RISK_REWARD", 2.0))
                scaled_tp = entry + (tp - entry) * tp_scale_f
                if risk_dist > 0 and pre_rr >= _min_rr_floor and (abs(scaled_tp - entry) / risk_dist) < _min_rr_floor:
                    scaled_tp = (entry + _min_rr_floor * risk_dist) if norm_dir == "LONG" else (entry - _min_rr_floor * risk_dist)
                if (norm_dir == "LONG" and scaled_tp > entry) or (norm_dir == "SHORT" and scaled_tp < entry):
                    tp = scaled_tp

            # Threshold validation (skip quality_score gate when unvalidated per rule_switches)
            from agents.execution.dynamic_sl_tp import get_rule_switches as _get_rule_switches
            _qs_disabled = bool(_get_rule_switches().get("disable_quality_score_gating", True))
            if (not _qs_disabled) and qs_score < eff_min_qs:
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_LOW_QS_SCORE", cand_regime)
                continue
            if ai_conf < eff_min_conf:
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_LOW_AI_CONF", cand_regime)
                continue

            # Cooldown check (respects wall-clock expiry when supported)
            on_cd = (
                engine.is_symbol_on_cooldown(symbol)
                if hasattr(engine, "is_symbol_on_cooldown")
                else (engine._cooldowns.get(norm_sym, 0) > 0)
            )
            if on_cd:
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_COOLDOWN", cand_regime)
                continue

            # Correlation check
            if engine._has_correlated_open_position(symbol):
                self._record_gate_block(symbol, norm_dir, entry, sl, tp, "GATE_CORRELATION", cand_regime)
                continue

            candidates.append({
                "symbol": symbol,
                "direction": norm_dir,
                "entry": entry,
                "sl": sl,
                "tp": tp,
                "qs_score": qs_score,
                "ai_confidence": ai_conf,
                "atr": float(sig.get("atr", price_info.get("atr", 0.0))),
                "historical_atr": float(
                    sig.get("atr_avg", price_info.get("atr_avg", 0.0)) or 0.0
                ),
                "strategy": strategy_name,
                "regime": cand_regime,
                "rsi": sig.get("rsi_at_entry", sig.get("rsi", 50.0)),
                "volume_above_avg": bool(sig.get("volume_above_avg", False)),
                # Calibrated probability provenance; never inferred from the
                # 0-100 `confidence` heuristic.
                "p_calibrated": sig.get("p_calibrated"),
                "p_source": sig.get("p_source"),
                "calibration_active": sig.get("calibration_active"),
            })

        # Rank candidates by QS Score descending, then AI confidence per asset-class slot bucket
        from agents.execution.currency import resolve_instrument_identity
        from agents.execution.dynamic_sl_tp import get_rule_switches as _get_rule_switches
        if bool(_get_rule_switches().get("disable_quality_score_gating", True)):
            # Do not rank trades by unvalidated quality_score; sort deterministically by symbol
            candidates.sort(key=lambda c: str(c.get("symbol") or ""))
        else:
            candidates.sort(key=lambda c: (c["qs_score"], c["ai_confidence"]), reverse=True)
        selected = []
        eq_used = 0
        global_used = 0
        forex_used = 0
        for cand in candidates:
            ac, _, _ = resolve_instrument_identity(cand["symbol"])
            if ac == "EQUITY":
                if eq_used < rem_equity:
                    selected.append(cand)
                    eq_used += 1
            elif ac == "FOREX":
                if global_used < rem_global and forex_used < rem_forex:
                    selected.append(cand)
                    global_used += 1
                    forex_used += 1
            else:
                if global_used < rem_global:
                    selected.append(cand)
                    global_used += 1
        executed_trades = []

        from agents.execution.entry_gate import evaluate_entry_gate

        for cand in selected:
            try:
                from agents.ai_engine.calibrator import probability_from_signal
                _p_cal, _p_src = probability_from_signal(cand)
            except Exception:
                _p_cal, _p_src = None, "calibrator_unavailable"

            # Enforce unified fail-closed entry gate (15m block, negative-edge veto, BTC/ETH/SOL >1% cluster cap, combined risk)
            _cand_ac, _, _ = resolve_instrument_identity(cand["symbol"])
            _mkt_map = {"EQUITY": "NSE", "CRYPTO": "CRYPTO", "FOREX": "FOREX", "COMMODITY": "COMMODITY", "FUTURES": "FUTURES"}
            _c_mkt = _mkt_map.get(str(_cand_ac or "").upper(), "NSE")
            _c_tf = str(cand.get("timeframe") or "1h").strip().lower()
            _c_en = float(cand.get("entry") or 0.0)
            _c_sl = float(cand.get("sl") or 0.0)
            _c_tp = float(cand.get("tp") or 0.0)
            _c_rr = (abs(_c_tp - _c_en) / abs(_c_en - _c_sl)) if abs(_c_en - _c_sl) > 0 else 0.0

            def _daemon_risk_reader(_eng=engine) -> dict:
                from agents.execution.signal_lifecycle import read_lifecycle_risk_snapshot

                base_rs = _eng.get_risk_state()
                lc = read_lifecycle_risk_snapshot()
                open_list = list(getattr(_eng, "open_trades", []) or [])
                cap_v = float(getattr(_eng, "capital", 0.0) or getattr(_eng, "initial_capital", 0.0) or 1.0)
                detail = []
                for t in open_list:
                    t_sym = str(getattr(t, "symbol", "") or "").upper()
                    t_dir = str(getattr(t, "direction", "LONG") or "LONG").upper()
                    t_ac = str(getattr(t, "asset_class", "") or "").upper()
                    t_en = float(getattr(t, "entry_price", 0.0) or 0.0)
                    t_sl = float(getattr(t, "stop_loss", 0.0) or 0.0)
                    t_qty = float(getattr(t, "quantity", 0.0) or 0.0)
                    t_fx = float(getattr(t, "fx_rate_entry", 1.0) or 1.0)
                    if t_fx <= 0 or t_ac == "EQUITY":
                        t_fx = 1.0
                    t_rp = round((abs(t_en - t_sl) * t_qty * t_fx / cap_v) * 100.0, 4) if (t_en > 0 and t_sl > 0 and t_qty > 0 and cap_v > 0) else None
                    if t_sym:
                        detail.append({"symbol": t_sym, "direction": t_dir, "market": t_ac, "risk_pct": t_rp})
                for ad in (lc.get("open_alerts_detail") or []):
                    if isinstance(ad, dict) and ad.get("symbol"):
                        detail.append(dict(ad))
                return {
                    "open_positions_count": len(open_list) + int(lc.get("open_alerts_count") or 0),
                    "open_positions_detail": detail,
                    "max_open_positions": int(base_rs.get("max_open_positions") or self.max_positions or 5),
                    "consecutive_losses": max(int(base_rs.get("consecutive_losses") or 0), int(lc.get("consecutive_losses_today") or 0)),
                    "max_consecutive_losses": int(base_rs.get("max_consecutive_losses") or 3),
                    "daily_loss_pct": float(base_rs.get("daily_loss_pct") or 0.0),
                    "daily_loss_limit_pct": float(base_rs.get("daily_loss_limit_pct") or 3.0),
                    "circuit_breaker_active": bool(base_rs.get("circuit_breaker_active", False)),
                }

            _gate = evaluate_entry_gate(
                symbol=cand["symbol"],
                market=_c_mkt,
                direction=cand["direction"],
                timeframe=_c_tf,
                entry=_c_en,
                sl=_c_sl,
                tp1=_c_tp,
                strategy=str(cand.get("strategy") or ""),
                regime=str(cand.get("regime") or "UNKNOWN"),
                rr_at_fill=_c_rr,
                read_live_risk_state=True,
                risk_state_reader=_daemon_risk_reader,
            )
            if not _gate["allowed"]:
                self.record_decision(
                    action="SKIP",
                    symbol=cand["symbol"],
                    direction=cand["direction"],
                    price=_c_en,
                    reason=_gate["reason"],
                )
                continue

            try:
                trade = engine.execute(
                    symbol=cand["symbol"],
                    direction=cand["direction"],
                    entry=cand["entry"],
                    sl=cand["sl"],
                    tp=cand["tp"],
                    atr=cand["atr"],
                    historical_atr=cand.get("historical_atr", 0.0),
                    signal_type=cand["strategy"],
                    regime=cand["regime"],
                    rsi_at_entry=cand["rsi"],
                    volume_above_avg=cand["volume_above_avg"],
                    confidence=cand["ai_confidence"],
                    p_calibrated=_p_cal,
                    p_source=_p_src,
                )
                if trade:
                    executed_trades.append(trade)
                    open_symbols.add(engine._normalize_symbol(cand["symbol"]))
                    self.record_decision(
                        action="AUTO_ENTER",
                        symbol=cand["symbol"],
                        direction=cand["direction"],
                        price=cand["entry"],
                        reason=f"Top Setup (QS: {cand['qs_score']:.1f}, AI: {cand['ai_confidence']:.1f}%) passed all risk gates",
                        qs_score=cand["qs_score"],
                        ai_confidence=cand["ai_confidence"],
                        trade_id=trade.id,
                    )
                    log.info(
                        "🚀 [Autonomous] Auto-Entered %s %s #%d @ %.2f (QS: %.1f, AI: %.1f%%)",
                        cand["direction"], cand["symbol"], trade.id, cand["entry"], cand["qs_score"], cand["ai_confidence"]
                    )
                    # Broadcast telegram alert if configured and market enabled
                    try:
                        from agents.alerts.telegram_bot import send_signal_alert
                        send_signal_alert(
                            symbol=cand["symbol"],
                            direction=cand["direction"],
                            entry=cand["entry"],
                            stop_loss=cand["sl"],
                            target=cand["tp"],
                            confidence=cand["ai_confidence"],
                            trend=cand["regime"],
                            rsi=float(cand["rsi"] or 50.0),
                            regime=cand["regime"],
                        )
                    except Exception as tg_err:
                        log.debug("Telegram alert skipped for %s: %s", cand["symbol"], tg_err)
                else:
                    rej_reason = getattr(engine, "last_rejection_reason", "RISK_REJECTED") or "RISK_REJECTED"
                    self._record_gate_block(
                        cand["symbol"],
                        cand["direction"],
                        cand["entry"],
                        cand["sl"],
                        cand["tp"],
                        f"ENGINE_{rej_reason}",
                        cand["regime"],
                    )

            except Exception as exc:
                log.error("[Autonomous] Execution failed for %s: %s", cand["symbol"], exc)

        return executed_trades

    def manage_open_trades(
        self,
        engine: PaperTradingEngine,
        current_prices: dict[str, dict[str, Any]],
        atr_values: Optional[dict[str, float]] = None,
    ) -> list[PaperTrade]:
        """
        Monitor open trades for:
          1. Dynamic SL/TP and ATR trailing stop updates.
          2. Partial profit bookings (50% at +1.5R).
          3. Breakeven adjustments (+1R).
          4. Intraday equity 15:15 IST auto-square-off.
        """
        atr_values = atr_values or {}
        closed_trades: list[PaperTrade] = []

        # 1. Update prices against SL/TP & trailing stops
        closed = engine.update_prices(current_prices, atr_values)
        if closed:
            closed_trades.extend(closed)
            for t in closed:
                action_name = "TARGET_HIT" if "TP" in t.status else ("TRAILING_STOP" if "TRAIL" in t.status else "STOP_LOSS")
                self.record_decision(
                    action=action_name,
                    symbol=t.symbol,
                    direction=t.direction,
                    price=t.exit_price or 0.0,
                    reason=f"Position closed via {t.status} (PnL: {t.pnl_pct:+.2f}%)",
                    pnl_pct=t.pnl_pct,
                    trade_id=t.id,
                )

        # 2. Check 15:15 IST Intraday EOD squareoff for equities
        eod_closed = engine.check_eod_squareoff(current_prices)
        if eod_closed:
            closed_trades.extend(eod_closed)
            for t in eod_closed:
                self.record_decision(
                    action="EOD_SQUAREOFF",
                    symbol=t.symbol,
                    direction=t.direction,
                    price=t.exit_price or 0.0,
                    reason=f"15:15 IST Market Close Auto-Squareoff (PnL: {t.pnl_pct:+.2f}%)",
                    pnl_pct=t.pnl_pct,
                    trade_id=t.id,
                )

        return closed_trades

    def check_daily_eod_review(self) -> Optional[dict[str, Any]]:
        """
        Run EOD Self-Learning Review at 15:45 IST on weekdays.
        Calculates today's win rate, adapts Bayesian weights, and pushes a summary.
        """
        now = _now_ist()
        is_weekday = now.weekday() < 5
        ist_minutes = now.hour * 60 + now.minute
        today = _today_ist()

        # Target window: 15:45 IST to 23:59 IST on weekdays (post-close with evening catch-up)
        if not (is_weekday and ist_minutes >= (15 * 60 + 45)):
            return None

        if self.last_eod_review_date == today:
            return None  # Already run today

        try:
            from agents.analytics.feedback_loop import FeedbackAnalyser
            analyser = FeedbackAnalyser()
            review = analyser.run_daily_eod_review(today)
            self.last_eod_review_date = today

            _wr = review.get("today_win_rate")
            _wr_text = f"{_wr:.1f}%" if isinstance(_wr, (int, float)) else "n/a (no closed trades)"

            self.record_decision(
                action="EOD_LEARNING_REVIEW",
                symbol="ALL",
                direction="NEUTRAL",
                price=0.0,
                reason=f"EOD Review completed: {review.get('today_trade_count', 0)} trades today, WinRate {_wr_text}, Weights Adapted",
                pnl_pct=review.get("today_total_pnl_pct", 0.0),
            )

            # Broadcast summary to Telegram if available
            try:
                from agents.alerts.telegram_bot import send_daily_summary
                summary_stats = {
                    "total_trades": review.get("today_trade_count", 0),
                    # Keep None on purpose: a zero-trade day is not a 0% win rate.
                    "win_rate": _wr if isinstance(_wr, (int, float)) else None,
                    "total_pnl": review.get("today_total_pnl_pct", 0.0),
                    "best_strategy": review.get("best_signal_type", "UNKNOWN"),
                }
                send_daily_summary(summary_stats)
            except Exception as tg_err:
                log.debug("EOD telegram summary skipped: %s", tg_err)

            log.info("🧠 [Autonomous] Daily EOD Self-Learning Review completed for %s", today)
            return review

        except Exception as exc:
            log.error("[Autonomous] EOD Review failed: %s", exc)
            return None

    def get_status(
        self,
        engine: Optional[PaperTradingEngine] = None,
        *,
        refresh_feed: bool = True,
    ) -> dict[str, Any]:
        """Return the current autonomous daemon operational status."""
        if refresh_feed and not self._decision_log_overridden:
            self.sync_decision_log(force=True)
        open_count = len(engine.open_trades) if engine else 0
        from agents.execution.dynamic_sl_tp import get_rule_switches as _get_rule_switches
        qs_gating_on = not bool(_get_rule_switches().get("disable_quality_score_gating", True))
        return {
            "enabled": self.enabled,
            "mode": "100% Autonomous Zero-Click",
            "max_positions": self.max_positions,
            "open_positions": open_count,
            "min_qs_score": self.min_qs_score,
            "qs_gating_enabled": qs_gating_on,
            "min_ai_confidence": self.min_ai_confidence,
            "cost_filter_enabled": bool(getattr(self, "cost_filter_enabled", True)),
            "max_cost_r": float(getattr(self, "max_cost_r", 0.20)),
            "quarantined_strategies": sorted(getattr(self, "quarantined_strategies", frozenset())),
            "last_scan_time": self._last_scan_time,
            "last_eod_review": self.last_eod_review_date,
            "recent_decisions_count": len(self._decision_log),
        }

    def get_decision_feed(
        self,
        limit: int = 25,
        *,
        refresh_feed: bool = True,
    ) -> list[dict[str, Any]]:
        """Return recent decision feed items."""
        if refresh_feed and not self._decision_log_overridden:
            self.sync_decision_log(force=True)
        return list(self._decision_log[:limit])


# Global singleton instance
_daemon: Optional[AutonomousExecutionDaemon] = None


def get_autonomous_daemon() -> AutonomousExecutionDaemon:
    """Get or create the global AutonomousExecutionDaemon singleton."""
    global _daemon
    if _daemon is None:
        _daemon = AutonomousExecutionDaemon()
    return _daemon
