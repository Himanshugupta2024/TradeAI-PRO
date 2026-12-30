"""
Trailing Stop-Loss Manager.

Dynamically adjusts stop-loss levels for open trades as price
moves favorably. Never loosens — only tightens.

Modes:
  - ATR trailing: SL follows price at N * ATR distance
  - Break-even: Once profit >= 1 ATR, SL moves to entry price

State is persisted to JSON file so trailing stops survive restarts.
"""

import json
import os
from dataclasses import dataclass, asdict
from config import settings
from config.logger import get_logger
from db.runtime_state import get_runtime_state, set_runtime_state

log = get_logger(__name__)

TRAILING_STATE_FILE = "trailing_sl_state.json"


@dataclass
class TrailingState:
    """Tracks the trailing SL state for a single trade."""
    original_sl: float
    current_sl: float
    highest_favorable: float  # Highest price for BUY, lowest for SELL
    breakeven_triggered: bool = False
    direction: str = "LONG"
    entry: float = 0.0
    trail_mode: str = "ATR"  # "ATR" | "STRUCTURE" | "EMA20"


class TrailingStopManager:
    """
    Manages trailing stop-loss for all open trades.

    Usage:
        tsm = TrailingStopManager()
        tsm.register(trade_id=1, direction="BUY", entry=65000, sl=64000, atr=500)
        new_sl = tsm.update(trade_id=1, direction="BUY", current_high=66500, current_low=65800, atr=500)
    """

    def __init__(
        self,
        trailing_atr_mult: float = settings.TRAILING_ATR_MULTIPLIER,
        breakeven_atr_threshold: float = settings.BREAKEVEN_ATR_THRESHOLD,
        state_file: str = TRAILING_STATE_FILE,
        trail_only_after_be: bool = True,
    ):
        self.trailing_atr_mult = trailing_atr_mult
        self.breakeven_threshold = breakeven_atr_threshold
        self.trail_only_after_be = bool(trail_only_after_be)
        self._states: dict[int, TrailingState] = {}
        self._state_file = state_file
        self._state_key = f"trailing_sl_state:{self._state_file}"
        self._load_state()

    def register(
        self,
        trade_id: int,
        direction: str,
        entry: float,
        sl: float,
        atr: float,
        trail_mode: str = "ATR",
    ):
        """Register a new trade for trailing SL tracking (persisting true entry)."""
        mode_u = str(trail_mode or "ATR").strip().upper()
        if mode_u not in ("ATR", "STRUCTURE", "EMA20"):
            mode_u = "ATR"
        self._states[trade_id] = TrailingState(
            original_sl=sl,
            current_sl=sl,
            highest_favorable=entry,
            direction=str(direction or "LONG").upper(),
            entry=float(entry or 0.0),
            trail_mode=mode_u,
        )
        self._save_state()

    def update(
        self,
        trade_id: int,
        direction: str,
        current_high: float,
        current_low: float,
        atr: float,
        target: float | None = None,
        ema20: float | None = None,
        swing_stop: float | None = None,
    ) -> float | None:
        """
        Update trailing SL for a trade based on latest price.
        Uses persisted true `entry` for breakeven (falling back to legacy ATR
        approximation only for pre-upgrade state records with `entry == 0`).
        Supports ATR, EMA20, and STRUCTURE modes — never loosens SL and
        never trails at or beyond `target`.
        """
        state = self._states.get(trade_id)
        if not state:
            return None

        dir_norm = str(direction or state.direction or "LONG").upper()
        state.direction = dir_norm
        mode_u = str(getattr(state, "trail_mode", "ATR") or "ATR").upper()
        true_entry = float(getattr(state, "entry", 0.0) or 0.0)

        if dir_norm in ("LONG", "BUY"):
            state.highest_favorable = max(state.highest_favorable, current_high)
            favorable_price = state.highest_favorable

            # Break-even check using true entry (legacy ATR fallback only if missing)
            if not state.breakeven_triggered and atr > 0:
                ref_entry = true_entry if true_entry > 0 else (state.original_sl + atr * settings.ATR_SL_MULTIPLIER)
                profit_atrs = (favorable_price - ref_entry) / atr
                if profit_atrs >= self.breakeven_threshold:
                    state.current_sl = max(state.current_sl, ref_entry)
                    state.breakeven_triggered = True
                    log.info("🔒 Trade #%d break-even triggered: SL → %.2f", trade_id, state.current_sl)

            candidates = []
            if (not getattr(self, "trail_only_after_be", True)) or state.breakeven_triggered:
                if mode_u == "EMA20" and ema20 is not None and ema20 > 0:
                    candidates.append(float(ema20))
                elif mode_u == "STRUCTURE" and swing_stop is not None and swing_stop > 0:
                    candidates.append(float(swing_stop))
                else:
                    candidates.append(favorable_price - (self.trailing_atr_mult * atr))
            # Never loosen: only tighten if candidate exceeds current_sl
            for cand in candidates:
                if cand > state.current_sl:
                    state.current_sl = cand
                    log.debug("📈 Trade #%d trailing SL (%s) tightened → %.2f", trade_id, mode_u, state.current_sl)

            # Never trail SL at or beyond TP
            if target is not None and target > state.original_sl:
                tick_buf = min(0.05, abs(target - state.original_sl) * 0.01)
                max_sl = max(state.original_sl, target - tick_buf)
                state.current_sl = min(state.current_sl, max_sl)

        elif dir_norm in ("SHORT", "SELL"):
            state.highest_favorable = min(state.highest_favorable, current_low)
            favorable_price = state.highest_favorable

            if not state.breakeven_triggered and atr > 0:
                ref_entry = true_entry if true_entry > 0 else (state.original_sl - atr * settings.ATR_SL_MULTIPLIER)
                profit_atrs = (ref_entry - favorable_price) / atr
                if profit_atrs >= self.breakeven_threshold:
                    state.current_sl = min(state.current_sl, ref_entry)
                    state.breakeven_triggered = True
                    log.info("🔒 Trade #%d break-even triggered: SL → %.2f", trade_id, state.current_sl)

            candidates = []
            if (not getattr(self, "trail_only_after_be", True)) or state.breakeven_triggered:
                if mode_u == "EMA20" and ema20 is not None and ema20 > 0:
                    candidates.append(float(ema20))
                elif mode_u == "STRUCTURE" and swing_stop is not None and swing_stop > 0:
                    candidates.append(float(swing_stop))
                else:
                    candidates.append(favorable_price + (self.trailing_atr_mult * atr))
            for cand in candidates:
                if cand < state.current_sl:
                    state.current_sl = cand
                    log.debug("📉 Trade #%d trailing SL (%s) tightened → %.2f", trade_id, mode_u, state.current_sl)

            if target is not None and 0 < target < state.original_sl:
                tick_buf = min(0.05, abs(state.original_sl - target) * 0.01)
                min_sl = min(state.original_sl, target + tick_buf)
                state.current_sl = max(state.current_sl, min_sl)

        self._save_state()
        return state.current_sl

    def get_sl(self, trade_id: int) -> float | None:
        """Get current trailing SL for a trade."""
        state = self._states.get(trade_id)
        return state.current_sl if state else None

    def remove(self, trade_id: int):
        """Remove a closed trade from tracking."""
        self._states.pop(trade_id, None)
        self._save_state()

    def tighten_to(self, trade_id: int, sl_level: float, direction: str | None = None):
        """Force-tighten current trailing SL (direction-aware, never loosens)."""
        state = self._states.get(trade_id)
        if not state:
            return
        prev = state.current_sl
        dir_norm = str(direction or getattr(state, "direction", "LONG") or "LONG").upper()
        if dir_norm in ("SHORT", "SELL"):
            if sl_level < state.current_sl:
                state.current_sl = sl_level
        else:
            if sl_level > state.current_sl:
                state.current_sl = sl_level
        self._save_state()
        if state.current_sl != prev:
            log.debug("🔧 Trade #%d trailing SL force-tightened → %.2f", trade_id, state.current_sl)

    def _save_state(self):
        """Persist trailing SL state to DB runtime state."""
        try:
            data = {}
            for tid, state in self._states.items():
                data[str(tid)] = asdict(state)
            set_runtime_state(self._state_key, data)
        except Exception as e:
            log.error("Failed to save trailing SL state: %s", e)

    def _load_state(self):
        """Restore trailing SL state from DB runtime state, then legacy JSON."""
        data = get_runtime_state(self._state_key)
        if isinstance(data, dict):
            try:
                for tid_str, state_dict in data.items():
                    self._states[int(tid_str)] = TrailingState(**state_dict)
                log.info("Restored %d trailing SL states from DB runtime state", len(self._states))
                return
            except Exception as e:
                log.error("Failed to load trailing SL DB state: %s", e)

        if not os.path.exists(self._state_file):
            return
        try:
            with open(self._state_file) as f:
                data = json.load(f)
            for tid_str, state_dict in data.items():
                self._states[int(tid_str)] = TrailingState(**state_dict)
            set_runtime_state(self._state_key, data)
            log.info("Restored %d trailing SL states from %s", len(self._states), self._state_file)
        except (json.JSONDecodeError, TypeError, KeyError) as e:
            log.error("Failed to load trailing SL state: %s — starting fresh", e)
