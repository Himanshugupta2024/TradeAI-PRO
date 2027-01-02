import sys
import tempfile
import uuid
"""
Paper Trading Engine.

Simulates live trade execution without real money.
Records virtual trades, tracks PnL, and enforces
all risk management rules in real-time.

Upgrades:
  - Trailing stop-loss integration
  - Position sizing (risk-based)
  - Cooldown timer per symbol
"""

import functools
import json
import os
import threading
import time
from pathlib import Path
from datetime import datetime, date, timezone, timedelta
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field, asdict

from config import settings
import math
from collections import deque
from db.runtime_state import get_runtime_state, set_runtime_state, DatabaseStateError

_IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist_isoformat() -> str:
    """Return current time as ISO string in IST."""
    return datetime.now(tz=_IST).isoformat()


def _today_ist() -> str:
    """Return today's date string in IST (YYYY-MM-DD)."""
    return datetime.now(tz=_IST).date().isoformat()


def _parse_ist_ts(value) -> Optional[datetime]:
    """Parse a bar/trade timestamp to an IST-aware datetime, or None.

    Bar indexes arrive as naive dates ("2026-11-06 00:00:00"), offset-aware ISO
    strings, or plain dates. Comparing them as strings mis-orders mixed formats,
    so reconciliation compares real datetimes and only falls back to lexical
    order when parsing fails.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_IST)
    return parsed.astimezone(_IST)
from config.logger import get_logger
from agents.execution.trailing_sl import TrailingStopManager, TRAILING_STATE_FILE
from agents.execution.position_sizing import (
    calculate_position_size,
    compute_risk_pct,
    edge_stats_from_pnls,
    kelly_criterion,
)

log = get_logger(__name__)

# ── Singleton outcome logger (lazy-initialised) ───────────────────────────────
_outcome_logger = None

def _get_outcome_logger():
    global _outcome_logger
    if _outcome_logger is None:
        try:
            from agents.analytics.feedback_loop import TradeOutcomeLogger
            _outcome_logger = TradeOutcomeLogger()
        except Exception as e:
            log.warning("TradeOutcomeLogger unavailable: %s — self-learning disabled", e)
            _outcome_logger = _NoopLogger()
    return _outcome_logger


class _NoopLogger:
    """Fallback when feedback_loop is unavailable — silently does nothing."""
    def log_closed_trade(self, **_kwargs): pass



def _slot_bucket(symbol: str) -> str:
    """Partition symbols into EQUITY (NSE) vs GLOBAL (Crypto/Forex) risk-slot buckets."""
    from agents.execution.currency import resolve_instrument_identity

    asset_class, _, _ = resolve_instrument_identity(symbol)
    if asset_class in ("CRYPTO", "FOREX"):
        return "GLOBAL"
    return "EQUITY"


def _asset_class_for_slot(symbol: str) -> str:
    from agents.execution.currency import resolve_instrument_identity

    asset_class, _, _ = resolve_instrument_identity(symbol)
    return asset_class


_VALID_BINANCE_KLINE_INTERVALS = frozenset({
    "1m", "3m", "5m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w",
})


def _to_binance_spot_symbol(symbol: str) -> str:
    """Return compact Binance Spot symbol (e.g. DOGEUSDT) for Crypto instruments, else ''."""
    from agents.execution.currency import resolve_instrument_identity

    asset_class, _, _ = resolve_instrument_identity(symbol)
    if asset_class != "CRYPTO":
        return ""
    clean = str(symbol or "").strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    return clean if clean and clean.isalnum() else ""


def fetch_crypto_completed_bars(
    symbol: str,
    interval: str = "1m",
    limit: int = 1000,
    *,
    start_ms: Optional[int] = None,
    max_pages: Optional[int] = None,
    timeout: float = 8.0,
) -> list[dict]:
    """Fetch completed Binance Spot OHLCV bars via keyless REST, dropping the forming bar.

    Supports unbounded forward pagination via `start_ms` (`max_pages=None`) so restart
    reconciliation replays every completed `1m` candle missed regardless of gap length.
    Returns [] on errors.
    """
    bsym = _to_binance_spot_symbol(symbol)
    if not bsym:
        return []
    tf = str(interval or "1d").strip().lower()
    if tf not in _VALID_BINANCE_KLINE_INTERVALS:
        tf = "1d"

    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    now_ms = int(time.time() * 1000)
    seen_open: set[int] = set()
    bars: list[dict] = []

    def _parse_chunk(rows: Any) -> int:
        last_open = 0
        if not isinstance(rows, list):
            return last_open
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            if len(row) > 6 and row[6] is not None:
                try:
                    if int(row[6]) > now_ms:
                        continue
                except (TypeError, ValueError):
                    continue
            try:
                open_ms = int(row[0])
                o = float(row[1])
                h = float(row[2])
                l = float(row[3])
                c = float(row[4])
                v = float(row[5])
            except (TypeError, ValueError):
                continue
            if open_ms > last_open:
                last_open = open_ms
            if open_ms in seen_open:
                continue
            if not (
                math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)
                and o > 0 and h > 0 and l > 0 and c > 0 and l <= h
            ):
                continue
            seen_open.add(open_ms)
            bars.append({
                "timestamp": datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc).isoformat(),
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v if math.isfinite(v) and v >= 0 else 0.0,
            })
        return last_open

    try:
        if start_ms is not None and int(start_ms) > 0:
            cursor = int(start_ms)
            page_limit = max(1, int(max_pages)) if max_pages is not None else None
            page_idx = 0
            while page_limit is None or page_idx < page_limit:
                page_idx += 1
                raw = fetch_binance_spot_json(
                    f"/api/v3/klines?symbol={bsym}&interval={tf}&startTime={cursor}&limit=1000",
                    timeout=timeout,
                    log=log,
                    context_label=f"crypto_bars:{bsym}:{tf}:p{page_idx}",
                )
                if not isinstance(raw, list) or not raw:
                    break
                last_open = _parse_chunk(raw)
                if len(raw) < 1000 or last_open < cursor:
                    break
                cursor = last_open + 1
                if cursor > now_ms:
                    break
        else:
            req_limit = min(max(int(limit) + 1, 2), 1000)
            raw = fetch_binance_spot_json(
                f"/api/v3/klines?symbol={bsym}&interval={tf}&limit={req_limit}",
                timeout=timeout,
                log=log,
                context_label=f"crypto_bars:{bsym}",
            )
            if not isinstance(raw, list) or len(raw) < 2:
                return []
            _parse_chunk(raw[:-1])  # always drop the trailing forming candle
    except Exception as exc:
        log.debug("Binance Spot kline fetch failed for %s: %s", bsym, exc)
        return []

    bars.sort(key=lambda b: b["timestamp"])
    return bars


def validate_trade_geometry(direction: str, entry: float, stop_loss: float, target: float) -> tuple[bool, str]:
    """Enforce strict directional stop/target geometry (LONG: SL < entry < TP, SHORT: TP < entry < SL)."""
    for name, val in (("entry", entry), ("stop_loss", stop_loss), ("target", target)):
        if val is None or not math.isfinite(float(val)) or float(val) <= 0.0:
            return False, f"Non-positive or non-finite {name}={val}"
    d = str(direction or "").strip().upper()
    if d in ("LONG", "BUY"):
        if not (stop_loss < entry < target):
            return False, f"LONG geometry violation: stop_loss ({stop_loss}) < entry ({entry}) < target ({target}) required"
        return True, ""
    if d in ("SHORT", "SELL"):
        if not (target < entry < stop_loss):
            return False, f"SHORT geometry violation: target ({target}) < entry ({entry}) < stop_loss ({stop_loss}) required"
        return True, ""
    return False, f"Invalid direction '{direction}'"


def classify_legacy_trade(trade: Any) -> tuple[str, str]:
    """
    Classify historical/loaded trade integrity so compromised pre-fix rows
    (inverted stops without initial stop provenance, extreme outlier R:R / breached stops,
    unconverted non-INR FX, or uncosted zeroed-net legacy rows) are quarantined as LEGACY_EXCLUDED.
    """
    if isinstance(trade, dict):
        get = trade.get
    else:
        get = lambda k, default=None: getattr(trade, k, default)

    if str(get("data_quality") or "").upper() == "LEGACY_EXCLUDED":
        return "LEGACY_EXCLUDED", str(get("exclusion_reason") or "LEGACY_EXCLUDED")

    qc = get("quote_currency") or ("USDT" if "/" in str(get("symbol") or "") else "INR")
    if str(get("fx_status") or "ACTIVE").upper() == "LEGACY_UNCONVERTED" and qc != "INR":
        return "LEGACY_EXCLUDED", "LEGACY_UNCONVERTED_FX"

    status = str(get("status") or "").upper()
    if status == "OPEN":
        return "VALID", ""

    entry = float(get("entry_price") or 0.0)
    sl = float(get("stop_loss") or 0.0)
    tp = float(get("target") or 0.0)
    stop_raw = float(get("stop_raw") or 0.0)
    init_sl = float(get("initial_stop_loss") or 0.0)
    direction = str(get("direction") or "LONG").upper()
    has_initial_sl = (stop_raw > 0.0) or (init_sl > 0.0)

    if entry > 0 and sl > 0:
        if not has_initial_sl:
            # Missing stop_raw + stop on wrong side of entry (or past target) -> indistinguishable from inverted entry SL
            if direction in ("LONG", "BUY") and (sl >= entry or (tp > 0 and sl >= tp)):
                return "LEGACY_EXCLUDED", "INVERTED_OR_CROSSED_STOP_LEGACY"
            if direction in ("SHORT", "SELL") and (sl <= entry or (tp > 0 and sl <= tp)):
                return "LEGACY_EXCLUDED", "INVERTED_OR_CROSSED_STOP_LEGACY"

            # Un-reconciled midnight EOD breach or outlier 10+ R:R legacy anomaly (e.g. INDUSINDBK id 34)
            risk = abs(entry - sl)
            reward = abs(tp - entry) if tp > 0 else 0.0
            if risk > 0 and (reward / risk) > 10.0:
                return "LEGACY_EXCLUDED", "OUTLIER_RR_OR_UNENFORCED_STOP_LEGACY"
            exit_p = float(get("exit_price") or 0.0)
            exit_t = str(get("exit_time") or "")
            if status == "CLOSED_SL" and exit_p > 0 and exit_t.endswith("T00:00:00"):
                breach = ((entry - exit_p) / entry) if direction in ("LONG", "BUY") else ((exit_p - entry) / entry)
                sl_dist = abs(entry - sl) / entry
                if breach > sl_dist + 0.02:
                    return "LEGACY_EXCLUDED", "UNENFORCED_STOP_EOD_BREACH_LEGACY"

            total_pnl_val = float(get("total_pnl") or 0.0)
            net_pnl_val = float(get("net_pnl") or 0.0)
            est_costs_val = float(get("estimated_costs") or 0.0)
            sym_str = str(get("symbol") or "")
            entry_t = str(get("entry_time") or "")
            if "/" not in sym_str and entry_t and abs(total_pnl_val) > 1e-6 and abs(net_pnl_val) < 1e-9 and abs(est_costs_val) < 1e-9:
                try:
                    from zoneinfo import ZoneInfo

                    dt_e = datetime.fromisoformat(entry_t.replace("Z", "+00:00"))
                    if dt_e.tzinfo is not None:
                        dt_e = dt_e.astimezone(ZoneInfo("Asia/Kolkata"))
                    hhmm = dt_e.hour * 60 + dt_e.minute
                    if hhmm < 9 * 60 or hhmm > 16 * 60:
                        return "LEGACY_EXCLUDED", "UNCOSTED_OFFHOURS_LEGACY"
                except Exception:
                    pass

    return "VALID", ""


@dataclass
class PaperTrade:
    """A single paper trade."""
    id: int
    symbol: str
    direction: str  # "LONG" or "SHORT"
    entry_price: float
    stop_loss: float
    target: float
    entry_time: str
    quantity: float = 1.0
    status: str = "OPEN"  # OPEN, CLOSED_TP, CLOSED_SL, CLOSED_TRAIL, CLOSED_MANUAL
    exit_price: float = 0.0
    exit_time: str = ""
    # Timestamp of the last bar this trade was evaluated against. Reconciliation
    # uses it to replay only bars that arrived while the process was down.
    last_checked_bar_ts: str = ""
    pnl: float = 0.0
    pnl_pct: float = 0.0
    total_pnl: float = 0.0
    initial_quantity: float = 0.0
    original_target: float = 0.0
    target_multiplier: float = 1.0
    partial_target: float = 0.0
    partial_taken: bool = False
    partial_exit_price: float = 0.0
    partial_exit_time: str = ""
    partial_closed_qty: float = 0.0
    realized_pnl: float = 0.0
    # ── Self-Learning metadata (captured at entry, stored with trade) ──────
    signal_type: str = "COMBINED"   # RSI_BOUNCE / MACD_CROSS / BREAKOUT / EMA_CROSS / DIVERGENCE
    regime: str = "UNKNOWN"         # TRENDING / RANGING / HIGH_VOLATILITY
    rsi_at_entry: float = 0.0       # RSI value at signal bar
    volume_above_avg: bool = False   # was volume > 1.5x avg at entry?
    confidence: float = 0.0         # AI confidence score at signal time
    # Calibrated win probability at entry (0-1). None when the ensemble ran
    # without a fitted calibrator. Kept separate from `confidence` so a 0-100
    # heuristic can never be reinterpreted as a probability downstream.
    p_calibrated: float | None = None
    p_source: str = ""              # e.g. ensemble_calibrator / unavailable
    # ── Raw vs Final Geometry Audit ───────────────────────────────────────
    entry_raw: float = 0.0
    stop_raw: float = 0.0
    target_raw: float = 0.0
    # ── Multi-Currency Accounting metadata ────────────────────────────────
    asset_class: str = "EQUITY"
    quote_currency: str = "INR"
    base_currency: str = "INR"
    fx_rate_entry: float = 1.0
    fx_rate_exit: float = 1.0
    fx_rate_source: str = "CANONICAL"
    fx_rate_timestamp: str = ""
    total_pnl_native: float = 0.0
    pnl_native: float = 0.0
    realized_pnl_native: float = 0.0
    fx_status: str = "ACTIVE" 
    # ── Cost-aware accounting (gross stays in total_pnl) ──────────────────
    estimated_costs: float = 0.0
    cost_profile: str = ""
    net_pnl: float = 0.0
    fees_posted_to_capital: bool = False
    fx_rate_partial: float = 0.0
    # ── MFE / MAE Extreme Tracking ────────────────────────────────────────
    mfe_price: float = 0.0
    mae_price: float = 0.0
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    # ── Dynamic sizing audit (post regime/ATR/Kelly adjustment) ───────────
    risk_pct_applied: float = 0.0
    # ── Initial stop preservation & legacy quarantine audit ───────────────
    initial_stop_loss: float = 0.0
    data_quality: str = "VALID"  # VALID | LEGACY_EXCLUDED
    exclusion_reason: str = ""
    # ── Signal Lifecycle linkage & notification dedup ─────────────────────
    external_alert_id: str = ""
    suppress_close_telegram: bool = False


def _with_state_lock(fn):
    """Serialize state reads/writes/sync on a PaperTradingEngine instance."""
    @functools.wraps(fn)
    def _locked(self, *args, **kwargs):
        with self._get_state_lock():
            return fn(self, *args, **kwargs)
    return _locked


class PaperTradingEngine:
    """
    Paper trading engine with full risk management.

    Features:
        - Virtual trade execution (BUY/SELL)
        - Position sizing based on risk percentage
        - Trailing stop-loss (ATR-based)
        - Cooldown timer per symbol
        - Real-time SL/TP monitoring against price updates
        - Consecutive loss circuit breaker
        - Daily loss limit
        - Trade history persistence (JSON file)
    """

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        log_file: str = "paper_trades.json",
        state_key: str | None = None,
        account_id: str = "default",
    ):
        self.account_id = (account_id or "default").strip().lower()
        self.initial_capital = initial_capital
        self.capital = initial_capital
        self.log_file = log_file
        log_dir = os.environ.get("LOG_DIR") or str(getattr(settings, "LOG_DIR", None) or "logs")
        default_state_paths = {
            os.path.abspath("paper_trades.json"),
            os.path.abspath("logs/paper_trades.json"),
            os.path.abspath(os.path.join(log_dir, "paper_trades.json")),
        }
        if state_key is not None:
            self._state_key = state_key
        elif self.account_id != "default":
            self._state_key = f"paper_trading_state:account:{self.account_id}"
            if log_file in ("paper_trades.json", "logs/paper_trades.json"):
                self.log_file = os.path.join(log_dir, f"paper_trades_{self.account_id}.json")
        elif log_file in ("paper_trades.json", "logs/paper_trades.json") or os.path.abspath(log_file) in default_state_paths:
            self._state_key = os.getenv("PAPER_TRADING_STATE_KEY", "paper_trading_state:v1")
        else:
            self._state_key = f"paper_trading_state:{os.path.abspath(log_file)}"
        self.trades: list[PaperTrade] = []
        self.open_trades: list[PaperTrade] = []
        self._trade_counter = 0
        self._consecutive_losses = 0
        self._daily_pnl: dict[str, float] = {}  # date_str (IST) → cumulative PnL
        self._last_trade_date: str = _today_ist()  # Track day for loss counter reset
        self._circuit_breaker_active = False
        self._circuit_breaker_reason = ""
        self.last_rejection_reason: str = ""

        # Trailing SL manager with account-isolated state file
        trailing_file = f"trailing_sl_state_{self.account_id}.json" if self.account_id != "default" else TRAILING_STATE_FILE
        self.trailing_manager = TrailingStopManager(state_file=trailing_file)

        # Cooldown tracker: symbol → candles remaining; wall-clock expiry in _cooldown_until (UTC ISO)
        self._cooldowns: dict[str, int] = {}
        self._cooldown_until: dict[str, str] = {}
        self._cooldowns_expired_on_load: bool = False
        self._last_outcome_ingest_error: str | None = None

        # Rolling ATR observations per symbol, used as a fallback historical ATR
        # when a caller passes current ATR but no explicit historical average.
        self._atr_history: dict[str, deque] = {}
        self._atr_last_bar_ts: dict[str, str] = {}

        # Equity history & capital events ledger for performance tracking
        self.equity_history: list[dict] = []
        self.capital_events: list[dict] = []

        # Thread synchronization & cross-process DB sync cooldown tracking
        self._state_lock = threading.RLock()
        self._last_db_sync_mono: float | None = None

        # Load existing history
        self._load()

    def _get_state_lock(self) -> threading.RLock:
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._state_lock = lock
        return lock

    # ── Public API ───────────────────────────────────────

    def find_trade_by_external_alert_id(self, alert_id: str) -> PaperTrade | None:
        """Return the most recent trade linked to a signal_lifecycle alert ID, or None."""
        clean_id = str(alert_id or "").strip()
        if not clean_id:
            return None
        for trade in reversed(self.trades):
            if str(getattr(trade, "external_alert_id", "") or "").strip() == clean_id:
                return trade
        return None

    @_with_state_lock
    def execute(
        self,
        symbol: str,
        direction: str,
        entry: float,
        sl: float,
        tp: float,
        atr: float = 0.0,
        historical_atr: float = 0.0,
        # ── Self-learning context (optional but recommended) ────────────────
        signal_type: str = "COMBINED",
        regime: str = "UNKNOWN",
        rsi_at_entry: float = 0.0,
        volume_above_avg: bool = False,
        confidence: float = 0.0,
        p_calibrated: float | None = None,
        p_source: str = "",
        min_rr: float | None = None,
        allow_duplicate_symbol: bool = False,
        timeframe: str = "1h",
        # ── Signal Lifecycle linkage (optional) ─────────────────────────────
        external_alert_id: str = "",
        exclude_alert_id: str = "",
        requested_risk_pct: float | None = None,
        entry_time_override: str | None = None,
        suppress_close_telegram: bool = False,
    ) -> PaperTrade | None:
        """
        Execute a paper trade if risk rules allow it.

        Extra keyword params (signal_type, regime, rsi_at_entry, volume_above_avg,
        confidence, p_calibrated, p_source) are stored on the trade and later
        forwarded to the feedback logger when the trade closes. `p_calibrated`
        stays None when no fitted calibrator produced a probability — it is not
        derived from the 0-100 `confidence` heuristic.

        Returns:
            PaperTrade if executed, None if blocked by risk rules.
        """
        self.last_rejection_reason = ""
        self._last_attempted_qty = 0

        # Idempotency: return existing trade if this lifecycle alert was already linked
        clean_ext_id = str(external_alert_id or "").strip()
        if clean_ext_id:
            existing_ext = self.find_trade_by_external_alert_id(clean_ext_id)
            if existing_ext is not None:
                return existing_ext

        # Daily reset: clear consecutive losses at start of new day (IST)
        today = _today_ist()
        prev_trade_date = self._last_trade_date
        if self._last_trade_date and self._last_trade_date != today:
            if self._consecutive_losses > 0:
                log.info("New trading day — resetting consecutive loss counter (%d → 0)",
                         self._consecutive_losses)
                self._consecutive_losses = 0
        self._last_trade_date = today

        # Expire any elapsed or prior-day symbol cooldowns even if tick_cooldowns() wasn't called
        if self._prune_expired_cooldowns(prev_trade_date=prev_trade_date):
            try:
                self._save()
            except Exception as cd_save_err:
                log.debug("Cooldown expiry save skipped: %s", cd_save_err)

        # Risk check: operator kill switch (authoritative, checked first)
        try:
            from agents.execution.runtime_controls import is_trading_halted

            halted, halt_reason = is_trading_halted()
            if halted:
                self.last_rejection_reason = f"Trading halted by operator — {halt_reason}"
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
        except Exception as ks_err:
            log.debug("Kill switch check skipped: %s", ks_err)

        # Safeguard: prevent trading with non-positive capital
        if self.capital <= 0:
            self.last_rejection_reason = f"Insufficient capital (current capital is {self.capital:.2f})"
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Risk check: consecutive losses
        from agents.execution.runtime_controls import effective_float, effective_int

        max_consec_losses = effective_int("MAX_CONSECUTIVE_LOSSES", int(settings.MAX_CONSECUTIVE_LOSSES))
        if self._consecutive_losses >= max_consec_losses:
            self.last_rejection_reason = (
                f"Max consecutive losses reached ({self._consecutive_losses}/{max_consec_losses}) - trading paused for today"
            )
            log.warning("BLOCKED: %d consecutive losses — pausing", self._consecutive_losses)
            return None

        # Risk check: circuit breaker drawdown gate (latched until reset)
        self._update_circuit_breaker_state()
        if self._circuit_breaker_active:
            self.last_rejection_reason = (
                f"Circuit breaker active ({self._circuit_breaker_reason or 'risk breach'})"
            )
            log.warning("BLOCKED: Circuit breaker active (%s)", self._circuit_breaker_reason or "risk breach")
            return None

        # Risk check: daily loss limit (only block on losses, not profitable days)
        today = _today_ist()
        daily = self._daily_pnl.get(today, 0.0)
        daily_loss_limit_pct = effective_float("DAILY_LOSS_LIMIT_PCT", float(settings.DAILY_LOSS_LIMIT_PCT))
        if daily < 0 and abs(daily) / max(self.capital, 1) >= daily_loss_limit_pct / 100:
            self.last_rejection_reason = (
                f"Daily loss limit hit ({daily:.2f} PnL, max {daily_loss_limit_pct}%)"
            )
            log.warning("BLOCKED: Daily loss limit hit (%.2f)", daily)
            return None

        # Risk check: partitioned max open positions per asset bucket (NSE Equity vs Global Crypto/Forex)
        bucket_limits = self.get_bucket_limits()
        sym_asset_class = _asset_class_for_slot(symbol)
        sym_bucket = "GLOBAL" if sym_asset_class in ("CRYPTO", "FOREX") else "EQUITY"
        bucket_counts = self.get_open_bucket_counts()
        if sym_bucket == "EQUITY":
            if bucket_counts["EQUITY"] >= bucket_limits["equity"]:
                self.last_rejection_reason = (
                    f"Maximum open NSE Equity positions limit ({bucket_counts['EQUITY']}/{bucket_limits['equity']}) reached"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
        else:
            if bucket_counts["GLOBAL"] >= bucket_limits["global"]:
                self.last_rejection_reason = (
                    f"Maximum open Global Crypto/Forex positions limit ({bucket_counts['GLOBAL']}/{bucket_limits['global']}) reached"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
            if sym_asset_class == "FOREX" and bucket_counts["FOREX"] >= bucket_limits["forex"]:
                self.last_rejection_reason = (
                    f"Maximum open Paper Forex positions limit ({bucket_counts['FOREX']}/{bucket_limits['forex']}) reached"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        # Risk check: duplicate open trade on the same symbol
        norm_sym = self._normalize_symbol(symbol)
        if not allow_duplicate_symbol and any(self._normalize_symbol(t.symbol) == norm_sym for t in self.open_trades):
            self.last_rejection_reason = f"An open position already exists for {symbol}"
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Risk check: Sector Concentration Guardrail (max N positions per sector, unified across NIFTY 500)
        _SECTOR_MAP = {
            "HDFCBANK": "Banking", "ICICIBANK": "Banking", "SBIN": "Banking", "KOTAKBANK": "Banking", "AXISBANK": "Banking",
            "TCS": "IT", "INFY": "IT", "WIPRO": "IT", "HCLTECH": "IT", "TECHM": "IT",
            "RELIANCE": "Energy", "ONGC": "Energy", "BPCL": "Energy",
            "TATAMOTORS": "Auto", "MARUTI": "Auto", "M&M": "Auto", "BAJAJ-AUTO": "Auto",
            "SUNPHARMA": "Pharma", "DRREDDY": "Pharma", "CIPLA": "Pharma",
            "TATASTEEL": "Metals", "JSWSTEEL": "Metals", "HINDALCO": "Metals", "VEDL": "Metals",
        }
        sym_clean = self._normalize_symbol(symbol).replace(".NS", "").replace("/", "")

        def _resolve_sector(raw_sym: str) -> Optional[str]:
            clean = self._normalize_symbol(raw_sym).replace(".NS", "").replace("/", "")
            try:
                from agents.selector.universe import get_symbol_sector
                sec = get_symbol_sector(clean)
                if sec and sec != "Others":
                    return sec
            except Exception:
                pass
            return _SECTOR_MAP.get(clean)

        sector = _resolve_sector(sym_clean)
        if sector:
            sec_count = sum(
                1 for t in self.open_trades
                if _resolve_sector(t.symbol) == sector
            )
            max_sec_allowed = int(getattr(settings, "SWING_MAX_SECTOR_CONCENTRATION", 1))
            if sec_count >= max_sec_allowed:
                self.last_rejection_reason = (
                    f"Sector concentration limit reached for {sector} ({sec_count}/{max_sec_allowed} positions open)"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        # Risk check: cooldown timer (normalized key check; already pruned above)
        norm_sym = self._normalize_symbol(symbol)
        if norm_sym in self._cooldowns and self._cooldowns[norm_sym] > 0:
            until_hint = self._cooldown_until.get(norm_sym)
            hint_suffix = f", until {until_hint}" if until_hint else ""
            self.last_rejection_reason = (
                f"{symbol} on cooldown ({self._cooldowns[norm_sym]} candles remaining{hint_suffix})"
            )
            log.warning("BLOCKED: %s on cooldown (%d candles remaining%s)",
                        symbol, self._cooldowns[norm_sym], hint_suffix)
            return None

        # Macro Sector Risk Gate Check (Crude / Yield / Global headwinds)
        try:
            from agents.market_intelligence.global_macro_fetcher import get_global_macro_fetcher
            macro_ok, macro_reason = get_global_macro_fetcher().evaluate_macro_sector_gate(symbol, direction)
            if not macro_ok:
                self.last_rejection_reason = macro_reason or "Macro Sector Risk Gate triggered"
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
        except Exception as m_err:
            log.debug("Macro sector gate check skipped: %s", m_err)

        # Normalize and validate direction
        if direction in ("LONG", "BUY"):
            direction = "LONG"
        elif direction in ("SHORT", "SELL"):
            direction = "SHORT"
        else:
            self.last_rejection_reason = f"Invalid direction '{direction}' for {symbol}"
            log.warning("BLOCKED: Invalid direction '%s' for %s", direction, symbol)
            return None

        from agents.intraday_engine.types import normalize_price_to_tick, format_price_by_magnitude

        entry_raw, sl_raw, tp_raw = float(entry), float(sl), float(tp)

        # Normalize execution prices strictly to instrument/exchange tick rules
        if direction == "LONG":
            entry = normalize_price_to_tick(symbol, entry_raw, "ROUND")
            sl = normalize_price_to_tick(symbol, sl_raw, "FLOOR")
            tp = normalize_price_to_tick(symbol, tp_raw, "CEIL")
            if not (sl < entry < tp):
                self.last_rejection_reason = (
                    f"SKIP_INVALID_GEOMETRY: Stop Loss ({sl}) < Entry ({entry}) < Target ({tp}) required for LONG on {symbol}"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
            risk = entry - sl
            reward = tp - entry
        else:  # SHORT
            entry = normalize_price_to_tick(symbol, entry_raw, "ROUND")
            sl = normalize_price_to_tick(symbol, sl_raw, "CEIL")
            tp = normalize_price_to_tick(symbol, tp_raw, "FLOOR")
            if not (tp < entry < sl):
                self.last_rejection_reason = (
                    f"SKIP_INVALID_GEOMETRY: Target ({tp}) < Entry ({entry}) < Stop Loss ({sl}) required for SHORT on {symbol}"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
            risk = sl - entry
            reward = entry - tp

        if risk <= 0:
            self.last_rejection_reason = f"Invalid SL (risk={risk:.2f} must be positive)"
            log.warning("BLOCKED: Invalid SL (risk=%.2f)", risk)
            return None

        rr = reward / risk
        if min_rr is not None and min_rr > 0:
            required_rr = float(min_rr)
        elif "SWING" in str(signal_type or "").upper():
            required_rr = float(getattr(settings, "SWING_MIN_RISK_REWARD", 1.5))
        elif any(k in str(signal_type or "").upper() for k in ("INTRADAY", "ORB", "VWAP", "GAP", "CPR", "SUPERTREND")):
            required_rr = float(getattr(settings, "INTRADAY_MIN_RISK_REWARD", 1.5))
        else:
            required_rr = float(getattr(settings, "MIN_RISK_REWARD", 2.0))

        if rr + 1e-9 < required_rr:
            self.last_rejection_reason = (
                f"RR {rr:.2f} below minimum required {required_rr:.1f} for {signal_type}"
            )
            log.warning("BLOCKED: RR %.2f below minimum %.1f", rr, required_rr)
            return None

        # Regime-aware target scaling for better exit fit across market states.
        target_multiplier = float(self._target_multiplier_for_regime(regime=regime, direction=direction))
        if target_multiplier <= 0.0:
            self.last_rejection_reason = (
                f"Adjusted RR 0.00 below minimum {required_rr:.2f} after regime scaling"
            )
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        adjusted_tp = self._scale_target(entry=entry, target=tp, direction=direction, multiplier=target_multiplier)
        adjusted_tp = normalize_price_to_tick(symbol, adjusted_tp, "CEIL" if direction == "LONG" else "FLOOR")

        # Recompute and validate RR & geometry after regime target scaling
        geom_ok, geom_msg = validate_trade_geometry(direction, entry, sl, adjusted_tp)
        if not geom_ok:
            self.last_rejection_reason = f"SKIP_INVALID_GEOMETRY: {geom_msg}"
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        if direction == "LONG":
            adjusted_reward = adjusted_tp - entry
        else:
            adjusted_reward = entry - adjusted_tp

        adjusted_rr = adjusted_reward / risk
        if adjusted_rr + 1e-9 < required_rr:
            # Pre-scale rr already passed >= required_rr; floor adjusted_tp so regime
            # scaling (e.g. 0.7x) preserves >= required_rr instead of self-rejecting.
            min_tp_raw = (entry + required_rr * risk) if direction == "LONG" else (entry - required_rr * risk)
            floored_tp = normalize_price_to_tick(symbol, min_tp_raw, "CEIL" if direction == "LONG" else "FLOOR")
            geom_ok_floor, geom_msg_floor = validate_trade_geometry(direction, entry, sl, floored_tp)
            if not geom_ok_floor:
                self.last_rejection_reason = f"SKIP_INVALID_GEOMETRY: {geom_msg_floor}"
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None
            adjusted_tp = floored_tp
            adjusted_reward = (adjusted_tp - entry) if direction == "LONG" else (entry - adjusted_tp)
            adjusted_rr = adjusted_reward / risk
            if adjusted_rr + 1e-9 < required_rr:
                self.last_rejection_reason = (
                    f"Adjusted RR {adjusted_rr:.2f} below minimum {required_rr:.2f} after regime scaling"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        partial_target = self._partial_target(entry=entry, target=adjusted_tp, direction=direction)

        # Safeguard: prevent trading with non-positive capital
        if self.capital <= 0:
            self.last_rejection_reason = f"Insufficient capital (current capital is {self.capital:.2f})"
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Safeguard: check for NaN / Inf
        for val_name, val_val in [("entry", entry), ("sl", sl), ("tp", tp), ("atr", atr)]:
            if math.isnan(val_val) or math.isinf(val_val):
                self.last_rejection_reason = f"Non-finite value in {val_name}"
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        # Safeguard: strictly validate trade geometry
        fmt = ".6f" if entry < 1.0 else (".4f" if entry < 10.0 else ".2f")
        if direction == "LONG" and not (sl < entry < tp):
            self.last_rejection_reason = (
                f"SKIP_INVALID_GEOMETRY: Invalid trade geometry for LONG — SL ({sl:{fmt}}) < entry ({entry:{fmt}}) < TP ({tp:{fmt}}) required"
            )
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None
        elif direction == "SHORT" and not (tp < entry < sl):
            self.last_rejection_reason = (
                f"SKIP_INVALID_GEOMETRY: Invalid trade geometry for SHORT — TP ({tp:{fmt}}) < entry ({entry:{fmt}}) < SL ({sl:{fmt}}) required"
            )
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Resolve instrument currency and FX rate
        from agents.execution.currency import (
            resolve_instrument_identity,
            FXRateService,
            MissingFXRateError,
            to_decimal,
            quantize_inr,
        )
        asset_class, quote_curr, base_curr = resolve_instrument_identity(symbol)
        try:
            fx_rec = FXRateService.get_instance().get_fx_rate(quote_curr, base_curr)
            fx_rate = float(fx_rec.rate)
            fx_source = fx_rec.source
            fx_ts = fx_rec.timestamp
        except MissingFXRateError as fx_err:
            self.last_rejection_reason = f"SKIP_MISSING_FX: Cannot resolve FX rate for {quote_curr}->{base_curr}: {fx_err}"
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Convert base capital to quote currency for position sizing
        capital_in_quote = float(to_decimal(self.capital) / to_decimal(fx_rate))

        # Dynamic risk: regime scaling → ATR vol-targeting → fractional-Kelly cap
        risk_plan = self._plan_risk_pct(symbol, regime=regime, atr=atr, historical_atr=historical_atr)
        risk_pct = float(risk_plan["risk_pct"])
        if requested_risk_pct is not None:
            try:
                req_r = float(requested_risk_pct)
                if math.isfinite(req_r) and req_r > 0:
                    max_r_cap = max(float(getattr(settings, "RISK_PER_TRADE_PCT", 1.0) or 1.0), 0.1)
                    clamped_req = min(req_r, max_r_cap)
                    risk_pct = min(risk_pct, clamped_req) if risk_pct > 0 else clamped_req
                    risk_plan["binding"] = f"{risk_plan.get('binding', 'base')}+requested({clamped_req:.2f}%)"
            except (TypeError, ValueError):
                pass
        if risk_pct <= 0:
            self.last_rejection_reason = (
                f"SKIP_INVALID_RISK: effective risk {risk_pct:.4f}% (binding={risk_plan['binding']})"
            )
            log.warning("BLOCKED: %s", self.last_rejection_reason)
            return None

        # Calculate position size in native quote units. Volatility scaling is
        # already folded into risk_pct, so ATR is not passed a second time.
        qty = calculate_position_size(
            capital=capital_in_quote,
            risk_pct=risk_pct,
            entry=entry,
            stop_loss=sl,
            max_leverage=getattr(settings, "MAX_POSITION_LEVERAGE", 1.0),
        )
        qty = self._apply_correlation_size_reduction(symbol, qty)
        self._last_attempted_qty = qty
        if qty <= 0:
            max_lev = getattr(settings, "MAX_POSITION_LEVERAGE", 1.0)
            if self.capital * max_lev >= entry:
                qty = 1.0
            else:
                self.last_rejection_reason = f"Insufficient purchasing power for minimum position (capital={self.capital:.2f}, entry={entry:.2f})"
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        # Risk check: portfolio-wide gross exposure limit (converted to base currency INR)
        current_exposure = sum(float(to_decimal(t.entry_price * t.quantity) * to_decimal(getattr(t, "fx_rate_entry", 1.0))) for t in self.open_trades)
        max_exposure = self.capital * float(getattr(settings, "MAX_PORTFOLIO_LEVERAGE", 1.0))
        new_exposure = float(to_decimal(abs(entry * qty)) * to_decimal(fx_rate))
        if current_exposure + new_exposure > max_exposure:
            remaining_exposure = max(max_exposure - current_exposure, 0.0)
            remaining_quote = remaining_exposure / max(fx_rate, 1e-9)
            if remaining_quote >= entry:
                qty = math.floor(remaining_quote / entry) if entry >= 10 else round(remaining_quote / entry, 4)
            else:
                self.last_rejection_reason = (
                    f"Portfolio leverage limit exceeded (current={current_exposure:.2f}, new={new_exposure:.2f}, max={max_exposure:.2f})"
                )
                log.warning("BLOCKED: %s", self.last_rejection_reason)
                return None

        # Risk check: portfolio heat (projected risk after this trade)
        projected_heat = self._projected_portfolio_heat_pct(entry, sl, qty, fx_rate=fx_rate)
        if projected_heat > settings.MAX_PORTFOLIO_HEAT_PCT:
            self.last_rejection_reason = (
                f"Portfolio heat {projected_heat * 100:.2f}% exceeds max {settings.MAX_PORTFOLIO_HEAT_PCT * 100:.2f}%"
            )
            log.warning(
                "BLOCKED: Portfolio heat %.2f%% exceeds max %.2f%%",
                projected_heat * 100,
                settings.MAX_PORTFOLIO_HEAT_PCT * 100,
            )
            return None

        # Enforce unified entry_gate inside engine.execute() for entries only
        # so /api/paper/trade, autonomous_daemon, and direct callers cannot bypass it.
        from agents.execution.entry_gate import evaluate_entry_gate

        _comm_syms = {str(k).upper() for k in (getattr(settings, "COMMODITY_SYMBOLS", {}) or {}).keys()}
        _sig_u = str(signal_type or "").upper()
        if str(asset_class or "").upper() == "COMMODITY" or _sig_u.startswith("COMMODITY") or str(symbol or "").upper() in _comm_syms:
            _gate_mkt = "COMMODITY"
            asset_class = "COMMODITY"
        elif str(asset_class or "").upper() == "EQUITY":
            _gate_mkt = "NSE"
        else:
            _gate_mkt = str(asset_class or "NSE").upper()

        _risk_u = abs(float(entry) - float(sl))
        _rr_entry = round(abs(float(adjusted_tp) - float(entry)) / _risk_u, 4) if _risk_u > 0 else 0.0

        def _self_risk_reader() -> dict:
            from agents.execution.signal_lifecycle import read_lifecycle_risk_snapshot

            open_list = list(self.open_trades)
            cap_v = max(float(self.capital or self.initial_capital or 0.0), 1.0)
            detail = []
            for t_o in open_list:
                t_en = float(getattr(t_o, "entry_price", 0.0) or 0.0)
                t_sl = float(getattr(t_o, "stop_loss", 0.0) or 0.0)
                t_qty = float(getattr(t_o, "quantity", 0.0) or 0.0)
                t_ac = str(getattr(t_o, "asset_class", "") or "").upper()
                t_fx = float(getattr(t_o, "fx_rate_entry", 1.0) or 1.0)
                if t_fx <= 0 or t_ac == "EQUITY":
                    t_fx = 1.0
                t_rp = round((abs(t_en - t_sl) * t_qty * t_fx / cap_v) * 100.0, 4) if (t_en > 0 and t_sl > 0 and t_qty > 0) else None
                if getattr(t_o, "symbol", ""):
                    detail.append({
                        "symbol": str(t_o.symbol).upper(),
                        "direction": str(getattr(t_o, "direction", "LONG") or "LONG").upper(),
                        "market": t_ac,
                        "risk_pct": t_rp,
                    })
            alerts_open = 0
            alerts_consec = 0
            alerts_loss = 0.0
            try:
                excl_aid = str(exclude_alert_id or clean_ext_id or "").strip() or None
                lc = read_lifecycle_risk_snapshot(exclude_alert_id=excl_aid)
                alerts_open = int(lc.get("open_alerts_count") or 0)
                alerts_consec = int(lc.get("consecutive_losses_today") or 0)
                alerts_loss = max(0.0, float(lc.get("daily_loss_inr_est") or 0.0))
                for ad in (lc.get("open_alerts_detail") or []):
                    if isinstance(ad, dict) and ad.get("symbol"):
                        detail.append(dict(ad))
            except Exception as lc_err:
                raise RuntimeError(f"lifecycle risk snapshot unavailable: {lc_err}") from lc_err
            today_d = _today_ist()
            eng_loss = abs(min(0.0, float(self._daily_pnl.get(today_d, 0.0) or 0.0)))
            max_open_lim = int(self._max_open_positions_limit() or 5)
            return {
                "open_positions_count": len(open_list) + alerts_open,
                "open_positions_detail": detail,
                "max_open_positions": max_open_lim,
                "consecutive_losses": max(int(self._effective_consecutive_losses()), alerts_consec),
                "max_consecutive_losses": int(effective_int("MAX_CONSECUTIVE_LOSSES", int(settings.MAX_CONSECUTIVE_LOSSES))),
                "daily_loss_pct": round(((eng_loss + alerts_loss) / cap_v) * 100.0, 4),
                "daily_loss_limit_pct": float(effective_float("DAILY_LOSS_LIMIT_PCT", float(settings.DAILY_LOSS_LIMIT_PCT))),
                "circuit_breaker_active": bool(self._circuit_breaker_active),
                "circuit_breaker_reason": str(self._circuit_breaker_reason or ""),
            }

        gate = evaluate_entry_gate(
            symbol=symbol,
            market=_gate_mkt,
            direction=direction,
            timeframe=str(timeframe or "1h"),
            entry=float(entry),
            sl=float(sl),
            tp1=float(adjusted_tp),
            strategy=str(signal_type or ""),
            regime=str(regime or "UNKNOWN"),
            risk_pct=float(risk_pct),
            rr_at_fill=_rr_entry,
            read_live_risk_state=True,
            risk_state_reader=_self_risk_reader,
        )
        if not gate["allowed"]:
            all_reasons = list(dict.fromkeys(str(r) for r in (gate.get("reasons") or []) if r))
            self.last_rejection_reason = " | ".join(all_reasons) if all_reasons else str(gate["reason"] or f"{gate['code']}: ENTRY_GATE_BLOCKED")
            log.warning("BLOCKED by entry_gate: %s", self.last_rejection_reason)
            return None

        # Hard invariant check right before creating PaperTrade
        assert (direction == "LONG" and sl < entry < adjusted_tp) or (
            direction == "SHORT" and adjusted_tp < entry < sl
        ), f"Entry geometry assertion failed for {symbol} {direction}: sl={sl}, entry={entry}, tp={adjusted_tp}"

        # Execute
        self._trade_counter += 1
        _parsed_entry_ts = _parse_ist_ts(entry_time_override) if entry_time_override else None
        _final_entry_time = _parsed_entry_ts.isoformat() if _parsed_entry_ts is not None else _now_ist_isoformat()
        trade = PaperTrade(
            id=self._trade_counter,
            symbol=symbol,
            direction=direction,
            entry_price=entry,
            stop_loss=sl,
            target=adjusted_tp,
            quantity=qty,
            initial_quantity=qty,
            original_target=tp,
            target_multiplier=target_multiplier,
            partial_target=partial_target,
            entry_time=_final_entry_time,
            signal_type=signal_type,
            regime=regime,
            rsi_at_entry=rsi_at_entry,
            volume_above_avg=volume_above_avg,
            confidence=confidence,
            p_calibrated=p_calibrated,
            p_source=p_source,
            entry_raw=entry_raw,
            stop_raw=sl_raw,
            target_raw=tp_raw,
            initial_stop_loss=sl,
            data_quality="VALID",
            exclusion_reason="",
            asset_class=asset_class,
            quote_currency=quote_curr,
            base_currency=base_curr,
            fx_rate_entry=fx_rate,
            fx_rate_exit=fx_rate,
            fx_rate_source=fx_source,
            fx_rate_timestamp=fx_ts,
            total_pnl_native=0.0,
            pnl_native=0.0,
            realized_pnl_native=0.0,
            fx_status="ACTIVE",
            mfe_price=entry,
            mae_price=entry,
            risk_pct_applied=risk_pct,
            external_alert_id=clean_ext_id,
            suppress_close_telegram=bool(suppress_close_telegram),
        )

        self.trades.append(trade)
        self.open_trades.append(trade)

        # Keep the rolling ATR window warm for the next entry on this symbol
        self._record_atr(symbol, atr)

        log.debug(
            "Sizing %s: base=%.2f%% regime=%.2f%% vol=%.2f%% kelly_cap=%s → %.2f%% (%s)",
            symbol,
            risk_plan["base_pct"],
            risk_plan["regime_pct"],
            risk_plan["vol_pct"],
            f"{risk_plan['kelly_cap_pct']:.2f}%" if risk_plan["kelly_cap_pct"] is not None else "n/a",
            risk_pct,
            risk_plan["binding"],
        )

        # Register with trailing SL manager
        if atr > 0:
            self.trailing_manager.register(
                trade_id=trade.id,
                direction=direction,
                entry=entry,
                sl=sl,
                atr=atr,
            )

        self._save()

        log.info(
            "✅ #%d %s %s @ %.2f | SL: %.2f | TP: %.2f (x%.2f) | RR: %.1f | Qty: %.4f",
            trade.id, direction, symbol, entry, sl, adjusted_tp, target_multiplier, rr, qty,
        )
        return trade

    @staticmethod
    def _was_stop_trailed(trade: PaperTrade) -> bool:
        """True only when stop_loss tightened strictly past initial_stop_loss / stop_raw."""
        init_sl = float(getattr(trade, "initial_stop_loss", 0.0) or getattr(trade, "stop_raw", 0.0) or 0.0)
        cur_sl = float(getattr(trade, "stop_loss", 0.0) or 0.0)
        if init_sl <= 0 or cur_sl <= 0:
            return False
        direction = str(getattr(trade, "direction", "LONG") or "LONG").upper()
        if direction in ("LONG", "BUY"):
            return cur_sl > init_sl + 1e-6
        if direction in ("SHORT", "SELL"):
            return cur_sl < init_sl - 1e-6
        return False

    @staticmethod
    def _stop_fill_price(direction: str, stop: float, bar_open) -> float:
        """Gap-aware stop fill.

        If the bar opened beyond the stop, the realistic fill is the open — the
        stop price was never available. Filling at the stop would silently erase
        the gap loss from the record.
        """
        try:
            opened = float(bar_open)
        except (TypeError, ValueError):
            return stop
        if not math.isfinite(opened) or opened <= 0:
            return stop
        if direction in ("LONG", "BUY"):
            return opened if opened < stop else stop
        return opened if opened > stop else stop

    @staticmethod
    def _target_fill_price(direction: str, target: float, bar_open) -> float:
        """Gap-aware target fill: a favourable gap fills at the open, not the target."""
        try:
            opened = float(bar_open)
        except (TypeError, ValueError):
            return target
        if not math.isfinite(opened) or opened <= 0:
            return target
        if direction in ("LONG", "BUY"):
            return opened if opened > target else target
        return opened if opened < target else target

    @_with_state_lock
    def update_prices(self, prices: dict[str, dict], atr_values: dict[str, float] = None) -> list[PaperTrade]:
        """
        Check open trades against current prices and close if SL/TP hit.

        Args:
            prices: {"BTC/USDT": {"high": ..., "low": ..., "close": ...}}
            atr_values: {"BTC/USDT": 500.0} — current ATR for trailing SL updates

        Returns:
            List of trades that were closed in this update.
        """
        closed = []
        state_changed = False
        atr_values = atr_values or {}

        # Keep the rolling ATR window warm even when no trade is open on the
        # symbol — the next entry needs a historical baseline for vol-targeting.
        for atr_symbol, atr_value in atr_values.items():
            price_info = prices.get(atr_symbol) or {}
            self._record_atr(
                atr_symbol,
                atr_value,
                bar_ts=price_info.get("timestamp") or price_info.get("ts"),
            )

        for trade in list(self.open_trades):
            # Linked lifecycle alerts replay timestamped completed bars via signal_lifecycle;
            # skip background update_prices() so exits/partials never double-fire or diverge.
            if str(getattr(trade, "external_alert_id", "") or "").strip():
                continue
            price = prices.get(trade.symbol)
            if not price:
                continue

            raw_high = price.get("high")
            raw_low = price.get("low")
            bar_open = price.get("open")
            bar_ts = str(price.get("timestamp") or price.get("ts") or "")

            try:
                high = float(raw_high)
                low = float(raw_low)
            except (TypeError, ValueError):
                log.warning("Skipping invalid price bar for %s: high=%s low=%s", trade.symbol, raw_high, raw_low)
                continue

            if (
                not math.isfinite(high)
                or not math.isfinite(low)
                or high <= 0
                or low <= 0
                or low > high
            ):
                log.warning(
                    "Skipping malformed price bar for %s: high=%s low=%s",
                    trade.symbol,
                    high,
                    low,
                )
                continue

            # Track running MFE / MAE extremes
            if trade.direction in ("LONG", "BUY"):
                trade.mfe_price = high if trade.mfe_price == 0.0 else max(trade.mfe_price, high)
                trade.mae_price = low if trade.mae_price == 0.0 else min(trade.mae_price, low)
            else:
                trade.mfe_price = low if trade.mfe_price == 0.0 else min(trade.mfe_price, low)
                trade.mae_price = high if trade.mae_price == 0.0 else max(trade.mae_price, high)

            # Update trailing SL if ATR is available
            atr = atr_values.get(trade.symbol, 0)
            if atr > 0:
                new_sl = self.trailing_manager.update(
                    trade_id=trade.id,
                    direction=trade.direction,
                    current_high=high,
                    current_low=low,
                    atr=atr,
                    target=trade.target,
                )
                if new_sl is not None and new_sl != trade.stop_loss:
                    if not (getattr(trade, "initial_stop_loss", 0.0) or getattr(trade, "stop_raw", 0.0)):
                        trade.initial_stop_loss = trade.stop_loss
                    trade.stop_loss = new_sl
                    state_changed = True

            if trade.direction in ("LONG", "BUY"):
                # Check SL
                if low <= trade.stop_loss:
                    exit_reason = "CLOSED_TRAIL" if self._was_stop_trailed(trade) else "CLOSED_SL"
                    fill = self._stop_fill_price(trade.direction, trade.stop_loss, bar_open)
                    self._close_trade(trade, fill, exit_reason)
                    closed.append(trade)
                else:
                    # Optional scale-out: book partial at mid-target and trail remainder.
                    partial_changed = self._maybe_take_partial_profit(trade, high=high, low=low, atr=atr, bar_open=bar_open)
                    if partial_changed:
                        state_changed = True
                    # Check TP
                    if high >= trade.target:
                        fill = self._target_fill_price(trade.direction, trade.target, bar_open)
                        self._close_trade(trade, fill, "CLOSED_TP")
                        closed.append(trade)

            elif trade.direction in ("SHORT", "SELL"):
                # Short: SL is above
                if high >= trade.stop_loss:
                    exit_reason = "CLOSED_TRAIL" if self._was_stop_trailed(trade) else "CLOSED_SL"
                    fill = self._stop_fill_price(trade.direction, trade.stop_loss, bar_open)
                    self._close_trade(trade, fill, exit_reason)
                    closed.append(trade)
                else:
                    partial_changed = self._maybe_take_partial_profit(trade, high=high, low=low, atr=atr, bar_open=bar_open)
                    if partial_changed:
                        state_changed = True
                    if low <= trade.target:
                        fill = self._target_fill_price(trade.direction, trade.target, bar_open)
                        self._close_trade(trade, fill, "CLOSED_TP")
                        closed.append(trade)

            if bar_ts and trade.status == "OPEN":
                trade.last_checked_bar_ts = bar_ts
                state_changed = True

        if closed or state_changed:
            self._save()

        return closed

    @_with_state_lock
    def reconcile_open_trades(self, bars_by_symbol: dict[str, list[dict]]) -> list[PaperTrade]:
        """Replay bars that arrived while this process was not running.

        ``update_prices`` only ever sees the newest bar handed to it. Every bar
        that lands during a restart, crash, or deploy window is therefore never
        evaluated, and a position can sit past its stop indefinitely. This walks
        the bars after ``last_checked_bar_ts`` in order and closes at the first
        breach, filling at the bar open when price gapped through the level.

        Args:
            bars_by_symbol: {symbol: [{"timestamp", "open", "high", "low", "close"}, ...]}
                Bars must be in ascending time order.

        Returns:
            Trades closed during reconciliation.
        """
        closed: list[PaperTrade] = []
        state_changed = False

        for trade in list(self.open_trades):
            bars = bars_by_symbol.get(trade.symbol)
            if not bars:
                norm_sym = self._normalize_symbol(trade.symbol)
                bars = bars_by_symbol.get(norm_sym)
                if not bars and norm_sym:
                    for key, val in bars_by_symbol.items():
                        if val and self._normalize_symbol(key) == norm_sym:
                            bars = val
                            break
            if not bars:
                continue

            start_raw = str(trade.last_checked_bar_ts or trade.entry_time or "")
            start_dt = _parse_ist_ts(start_raw)
            if start_dt is None:
                # Without a trustworthy anchor the replay window is unbounded and
                # would evaluate bars from before the trade existed. Refuse.
                log.warning(
                    "Reconciliation skipped for #%s %s: no parseable anchor timestamp (%r)",
                    trade.id, trade.symbol, start_raw,
                )
                continue
            is_long = trade.direction in ("LONG", "BUY")
            is_short = trade.direction in ("SHORT", "SELL")
            if not (is_long or is_short):
                continue

            for bar in bars:
                bar_ts = str(bar.get("timestamp") or "")
                if not bar_ts:
                    continue
                bar_dt = _parse_ist_ts(bar_ts)
                if bar_dt is None or bar_dt <= start_dt:
                    continue

                try:
                    high = float(bar.get("high"))
                    low = float(bar.get("low"))
                except (TypeError, ValueError):
                    continue
                if (
                    not math.isfinite(high)
                    or not math.isfinite(low)
                    or high <= 0
                    or low <= 0
                    or low > high
                ):
                    continue

                bar_open = bar.get("open")
                if is_long:
                    trade.mfe_price = high if trade.mfe_price == 0.0 else max(trade.mfe_price, high)
                    trade.mae_price = low if trade.mae_price == 0.0 else min(trade.mae_price, low)
                elif is_short:
                    trade.mfe_price = low if trade.mfe_price == 0.0 else min(trade.mfe_price, low)
                    trade.mae_price = high if trade.mae_price == 0.0 else max(trade.mae_price, high)

                hit_stop = (is_long and low <= trade.stop_loss) or (
                    is_short and high >= trade.stop_loss
                )
                if hit_stop:
                    fill = self._stop_fill_price(trade.direction, trade.stop_loss, bar_open)
                    at_or_beyond_be = (
                        (is_long and trade.stop_loss >= trade.entry_price - 1e-9)
                        or (is_short and trade.stop_loss <= trade.entry_price + 1e-9)
                    )
                    if at_or_beyond_be:
                        exit_reason = (
                            "CLOSED_TRAIL"
                            if (getattr(trade, "partial_taken", False) or int(getattr(trade, "trail_count", 0) or 0) > 0)
                            else "CLOSED_BE"
                        )
                    else:
                        exit_reason = "CLOSED_SL"
                    log.warning(
                        "🩹 Reconciliation: %s %s #%d breached SL %.2f (%s) on bar %s — closing at %.2f",
                        trade.direction, trade.symbol, trade.id, trade.stop_loss, exit_reason, bar_ts, fill,
                    )
                    self._close_trade(trade, fill, exit_reason, exit_time=bar_ts, is_replay=True)
                    closed.append(trade)
                    state_changed = True
                    break

                # Partial TP1 check (parity with update_prices; SL-first ordering preserved above).
                if self._maybe_take_partial_profit(trade, high=high, low=low, atr=0.0, bar_open=bar_open):
                    state_changed = True

                hit_target = (is_long and high >= trade.target) or (
                    is_short and low <= trade.target
                )
                if hit_target:
                    fill = self._target_fill_price(trade.direction, trade.target, bar_open)
                    self._close_trade(trade, fill, "CLOSED_TP", exit_time=bar_ts, is_replay=True)
                    closed.append(trade)
                    state_changed = True
                    break

                trade.last_checked_bar_ts = bar_ts
                state_changed = True

        if state_changed:
            self._save()

        return closed

    @_with_state_lock
    def check_eod_squareoff(self, prices: dict[str, dict] = None, dt: Optional[datetime] = None) -> list[PaperTrade]:
        """
        Auto-square-off open intraday equity trades at or after 15:15 IST (Mon-Fri).
        Prevents overnight gap-down risk for intraday setups.
        Crypto pairs (containing '/') are exempt and run 24/7 with ATR trailing stops.
        """
        prices = prices or {}
        closed = []
        now_ist = dt or datetime.now(tz=_IST)
        ist_minutes = now_ist.hour * 60 + now_ist.minute
        is_weekday = now_ist.weekday() < 5

        # Check if current IST time is >= 15:15 and <= 16:30 on weekdays
        if not (is_weekday and (15 * 60 + 15) <= ist_minutes <= (16 * 60 + 30)):
            return closed

        for trade in list(self.open_trades):
            # Crypto and forex pairs skip NSE 15:15 IST equity square-off
            sym_u = trade.symbol.upper()
            if "/" in sym_u or sym_u.endswith("USDT") or sym_u in ("BTC", "ETH", "SOL", "DOGE", "XRP", "BNB"):
                continue

            # Swing trades held deliberately across days skip intraday squareoff
            if str(getattr(trade, "signal_type", "")).upper() == "SWING":
                continue

            # Determine exit price from current bar, or fallback to entry price
            p_info = prices.get(trade.symbol) or {}
            exit_price = float(p_info.get("close") or trade.entry_price)
            if not math.isfinite(exit_price) or exit_price <= 0:
                exit_price = trade.entry_price

            log.info(
                "⏰ EOD Square-Off: Closing %s %s #%d @ %.2f (IST %02d:%02d)",
                trade.direction,
                trade.symbol,
                trade.id,
                exit_price,
                now_ist.hour,
                now_ist.minute,
            )
            self._close_trade(trade, exit_price, "CLOSED_EOD_SQUAREOFF")
            closed.append(trade)

        if closed:
            self._save()
        return closed

    @_with_state_lock
    def _normalize_cooldowns(
        self,
        raw_cooldowns: Any,
        raw_until: Any = None,
        *,
        last_trade_date: str | None = None,
        trades: list[PaperTrade] | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[dict[str, int], dict[str, str], bool]:
        """Normalize symbol cooldowns and expire elapsed or prior-day entries."""
        now_dt = now_utc or datetime.now(timezone.utc)
        today_ist = now_dt.astimezone(_IST).date().isoformat()
        cooldown_mins_per_candle = max(1, int(getattr(settings, "COOLDOWN_CANDLE_MINUTES", 20) or 20))

        latest_exit_by_sym: dict[str, datetime] = {}
        for tr in trades or []:
            if str(getattr(tr, "status", "OPEN")).upper() == "OPEN":
                continue
            ex_ts = _parse_ist_ts(getattr(tr, "exit_time", None))
            if ex_ts is None:
                continue
            nsym = self._normalize_symbol(getattr(tr, "symbol", ""))
            if not nsym:
                continue
            prev = latest_exit_by_sym.get(nsym)
            if prev is None or ex_ts > prev:
                latest_exit_by_sym[nsym] = ex_ts

        until_by_sym: dict[str, str] = {}
        if isinstance(raw_until, dict):
            for uk, uv in raw_until.items():
                nuk = self._normalize_symbol(str(uk))
                if nuk and uv:
                    until_by_sym[nuk] = str(uv)

        out_cd: dict[str, int] = {}
        out_until: dict[str, str] = {}
        expired_any = False

        if not isinstance(raw_cooldowns, dict):
            return out_cd, out_until, bool(until_by_sym)

        for k, v in raw_cooldowns.items():
            norm_k = self._normalize_symbol(str(k))
            if not norm_k:
                expired_any = True
                continue
            if isinstance(v, dict):
                try:
                    candles = int(v.get("candles") or 0)
                except (TypeError, ValueError):
                    candles = 0
                until_str = v.get("until") or v.get("cooldown_until") or until_by_sym.get(norm_k)
            else:
                try:
                    candles = int(v or 0)
                except (TypeError, ValueError):
                    candles = 0
                until_str = until_by_sym.get(norm_k)

            if candles <= 0:
                expired_any = True
                continue

            if until_str:
                until_dt = _parse_ist_ts(until_str)
                if until_dt is None or now_dt >= until_dt.astimezone(timezone.utc):
                    expired_any = True
                    continue
                out_cd[norm_k] = candles
                out_until[norm_k] = until_dt.astimezone(timezone.utc).isoformat()
            else:
                # Legacy integer-only cooldown without wall-clock until timestamp
                if last_trade_date and str(last_trade_date)[:10] < today_ist:
                    expired_any = True
                    continue
                exit_dt = latest_exit_by_sym.get(norm_k)
                if exit_dt is not None:
                    exit_utc = exit_dt.astimezone(timezone.utc)
                    exit_ist_date = exit_dt.astimezone(_IST).date().isoformat()
                    ttl = timedelta(minutes=max(1, candles) * cooldown_mins_per_candle)
                    if exit_ist_date < today_ist or now_dt >= (exit_utc + ttl):
                        expired_any = True
                        continue
                    out_cd[norm_k] = candles
                    out_until[norm_k] = (exit_utc + ttl).isoformat()
                else:
                    # Preserve same-day in-memory integer cooldown set directly by tests
                    out_cd[norm_k] = candles

        if len(until_by_sym) > len(out_until):
            expired_any = True

        return out_cd, out_until, expired_any

    @_with_state_lock
    def _prune_expired_cooldowns(
        self,
        *,
        prev_trade_date: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Remove elapsed/prior-day cooldowns from memory. Returns True if state changed."""
        if not self._cooldowns and not self._cooldown_until:
            return False
        norm_cd, norm_until, expired = self._normalize_cooldowns(
            self._cooldowns,
            self._cooldown_until,
            last_trade_date=prev_trade_date or self._last_trade_date,
            trades=self.trades,
            now_utc=now_utc,
        )
        changed = expired or (norm_cd != self._cooldowns) or (norm_until != self._cooldown_until)
        if changed:
            self._cooldowns = norm_cd
            self._cooldown_until = norm_until
        return changed

    @_with_state_lock
    def is_symbol_on_cooldown(self, symbol: str) -> bool:
        """Return True if symbol still has an active non-expired cooldown."""
        if self._prune_expired_cooldowns():
            try:
                self._save()
            except Exception:
                pass
        norm_sym = self._normalize_symbol(symbol)
        return int(self._cooldowns.get(norm_sym, 0) or 0) > 0

    @_with_state_lock
    def tick_cooldowns(self) -> bool:
        """Expire elapsed wall-clock cooldowns and decrement remaining candle timers by 1."""
        changed = self._prune_expired_cooldowns()
        for symbol in list(self._cooldowns):
            self._cooldowns[symbol] -= 1
            changed = True
            if self._cooldowns[symbol] <= 0:
                del self._cooldowns[symbol]
                self._cooldown_until.pop(symbol, None)
        return changed

    @_with_state_lock
    def close_manual(self, trade_id: int, exit_price: float) -> PaperTrade | None:
        """Manually close a trade at a specified price."""
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            log.warning("Invalid manual exit price '%s' for trade #%s", exit_price, trade_id)
            return None

        if not math.isfinite(exit_price) or exit_price <= 0:
            log.warning("Non-positive or non-finite manual exit price %s for trade #%s", exit_price, trade_id)
            return None

        for trade in self.open_trades:
            if trade.id == trade_id:
                self._close_trade(trade, exit_price, "CLOSED_MANUAL")
                self._save()
                return trade
        return None

    @_with_state_lock
    def get_open_trades(self, current_prices: dict = None) -> list[dict]:
        """Get all open trades as dicts with optional live pricing & unrealized PnL."""
        current_prices = current_prices or {}
        results = []
        for trade in self.open_trades:
            td = asdict(trade)
            price_info = current_prices.get(trade.symbol) or {}
            if isinstance(price_info, dict):
                cur_price = float(price_info.get("close", trade.entry_price))
            elif isinstance(price_info, (int, float)):
                cur_price = float(price_info)
            else:
                cur_price = trade.entry_price

            from agents.execution.currency import FXRateService, to_decimal, quantize_inr

            is_long = trade.direction in ("LONG", "BUY")
            qty = trade.quantity
            mult = 1.0 if is_long else -1.0
            unrealized_native = (cur_price - trade.entry_price) * qty * mult
            qc = str(getattr(trade, "quote_currency", "INR") or "INR").upper()
            if qc == "INR":
                fx_rate = 1.0
            elif unrealized_native == 0.0:
                fx_rate = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)
            else:
                try:
                    fx_rec = FXRateService.get_instance().get_fx_rate(qc, "INR")
                    fx_rate = float(fx_rec.rate)
                except Exception:
                    fx_rate = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)
            unrealized_inr = float(quantize_inr(to_decimal(unrealized_native) * to_decimal(fx_rate)))
            unrealized_pct = ((cur_price - trade.entry_price) / trade.entry_price * 100.0 * mult) if trade.entry_price > 0 else 0.0

            td["current_price"] = round(cur_price, 8 if abs(cur_price) < 0.001 else (5 if abs(cur_price) < 0.1 else (4 if abs(cur_price) < 10.0 else 2)))
            td["unrealized_pnl_native"] = round(unrealized_native, 4)
            td["unrealized_pnl"] = unrealized_inr
            td["unrealized_pnl_pct"] = round(unrealized_pct, 2)
            td["fx_rate_mtm"] = fx_rate
            results.append(td)
        return results

    @_with_state_lock
    def get_history(self, limit: int = 50) -> list[dict]:
        """Get closed trade history."""
        closed = [t for t in self.trades if t.status != "OPEN"]
        return [asdict(t) for t in closed[-limit:]]

    @_with_state_lock
    def get_equity_curve(self) -> list[dict]:
        """Get equity curve data points."""
        if not self.equity_history:
            # Rebuild from trades
            equity = self.initial_capital
            curve = [{"timestamp": "", "equity": equity}]
            for t in self.trades:
                if t.status != "OPEN":
                    equity += self._trade_total_pnl(t)
                    curve.append({"timestamp": t.exit_time, "equity": round(equity, 2)})
            return curve
        return self.equity_history

    @_with_state_lock
    def get_portfolio_equity(self, current_prices: dict = None) -> dict:
        """Calculate live equity including floating mark-to-market (MTM) of open trades."""
        current_prices = dict(current_prices or {})
        if not current_prices:
            try:
                from db.runtime_state import get_runtime_state
                snap = get_runtime_state("latest_market_snapshot", {}) or {}
                if isinstance(snap, dict) and "prices" in snap:
                    current_prices = dict(snap["prices"])
            except Exception:
                pass
        unrealized_pnl = 0.0
        deployed_margin = 0.0

        snap_prices = None
        for trade in self.open_trades:
            price_info = current_prices.get(trade.symbol)
            if not price_info:
                if snap_prices is None:
                    try:
                        from db.runtime_state import get_runtime_state
                        snap = get_runtime_state("latest_market_snapshot", {}) or {}
                        snap_prices = snap.get("prices", {}) if isinstance(snap, dict) else {}
                    except Exception:
                        snap_prices = {}
                price_info = snap_prices.get(trade.symbol)
            price_info = price_info or {}
            trade_cur = getattr(trade, "current_price", None) or trade.entry_price
            if isinstance(price_info, dict):
                cur_price = float(price_info.get("close", trade_cur) or trade_cur)
            elif isinstance(price_info, (int, float)):
                cur_price = float(price_info)
            else:
                cur_price = float(trade_cur)

            from agents.execution.currency import FXRateService, to_decimal, quantize_inr
            qty = trade.quantity
            if trade.direction in ("LONG", "BUY"):
                mtm_native = (cur_price - trade.entry_price) * qty
            else:
                mtm_native = (trade.entry_price - cur_price) * qty

            try:
                fx_rec = FXRateService.get_instance().get_fx_rate(getattr(trade, "quote_currency", "INR"), "INR")
                fx_rate = float(fx_rec.rate)
            except Exception:
                fx_rate = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)

            mtm_base = float(quantize_inr(to_decimal(mtm_native) * to_decimal(fx_rate)))
            margin_base = float(quantize_inr(to_decimal(trade.entry_price * qty) * to_decimal(fx_rate)))

            unrealized_pnl += mtm_base
            deployed_margin += margin_base

        total_equity = self.capital + unrealized_pnl
        closed = [t for t in self.trades if t.status != "OPEN"]
        def _is_excluded_trade(t):
            if getattr(t, "data_quality", "VALID") == "LEGACY_EXCLUDED":
                return True
            qc = getattr(t, "quote_currency", None) or ("USDT" if "/" in str(getattr(t, "symbol", "")) else "INR")
            return getattr(t, "fx_status", "ACTIVE") == "LEGACY_UNCONVERTED" and qc != "INR"

        inr_closed = [t for t in closed if not _is_excluded_trade(t)]
        realized_pnl = sum(self._trade_total_pnl(t) for t in inr_closed)

        return {
            "initial_capital": round(self.initial_capital, 2),
            "cash_capital": round(self.capital, 2),
            "total_equity": round(total_equity, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "realized_pnl": round(realized_pnl, 2),
            "deployed_margin": round(deployed_margin, 2),
            "free_cash": round(max(0.0, self.capital - deployed_margin), 2),
            "open_positions": len(self.open_trades),
        }

    @_with_state_lock
    def reset_account(self, new_capital: float = 100000.0, clear_trades: bool = False) -> dict:
        """Reset or reconfigure self-learning paper capital."""
        prev_cap = float(self.capital)
        prev_init = float(self.initial_capital)
        now_ts = _now_ist_isoformat()
        if new_capital > 0:
            self.initial_capital = float(new_capital)
            self.capital = float(new_capital)
        if clear_trades:
            self.trades.clear()
            self._daily_pnl.clear()
            self.capital_events = []
            self.equity_history = [{"timestamp": now_ts, "equity": self.capital}]
        elif new_capital > 0 and (abs(self.capital - prev_cap) > 1e-6 or abs(self.initial_capital - prev_init) > 1e-6):
            self.capital_events.append({
                "type": "RESET_REBASE",
                "timestamp": now_ts,
                "amount": round(self.capital - prev_cap, 2),
                "prev_capital": round(prev_cap, 2),
                "new_capital": round(self.capital, 2),
                "prev_initial_capital": round(prev_init, 2),
                "new_initial_capital": round(self.initial_capital, 2),
                "note": "reset_account(clear_trades=False)",
            })
        self._circuit_breaker_active = False
        self._circuit_breaker_reason = ""
        self._consecutive_losses = 0
        self._cooldowns.clear()
        self._cooldown_until.clear()
        self._cooldowns_expired_on_load = False
        self._save()
        return self.get_stats()

    def _max_open_positions_limit(self) -> int:
        """Resolve effective simultaneous NSE Equity open positions cap from runtime overrides or settings."""
        from agents.execution.runtime_controls import effective_int

        default_eq = int(getattr(settings, "PAPER_MAX_OPEN_EQUITY", getattr(settings, "PAPER_TRADING_MAX_OPEN", 5)))
        return effective_int("PAPER_TRADING_MAX_OPEN", default_eq)

    def get_bucket_limits(self) -> dict[str, int]:
        """Return partitioned slot limits for EQUITY, GLOBAL (Crypto+Forex), and FOREX."""
        eq_cap = max(1, self._max_open_positions_limit())
        global_cap = max(1, int(os.getenv("PAPER_MAX_OPEN_GLOBAL", str(getattr(settings, "PAPER_MAX_OPEN_GLOBAL", 4)))))
        forex_cap = min(global_cap, max(1, int(os.getenv("PAPER_MAX_OPEN_FOREX", str(getattr(settings, "PAPER_MAX_OPEN_FOREX", 2))))))
        return {"equity": eq_cap, "global": global_cap, "forex": forex_cap}

    @_with_state_lock
    def get_open_bucket_counts(self) -> dict[str, int]:
        """Count current open positions per bucket (EQUITY vs GLOBAL/CRYPTO/FOREX)."""
        counts = {"EQUITY": 0, "GLOBAL": 0, "CRYPTO": 0, "FOREX": 0}
        for t in self.open_trades:
            ac = _asset_class_for_slot(t.symbol)
            if ac in ("CRYPTO", "FOREX"):
                counts["GLOBAL"] += 1
                counts[ac] += 1
            else:
                counts["EQUITY"] += 1
        return counts

    @_with_state_lock
    def get_slot_buckets_summary(self) -> dict[str, Any]:
        limits = self.get_bucket_limits()
        counts = self.get_open_bucket_counts()
        return {
            "equity": {"open": counts["EQUITY"], "max": limits["equity"], "remaining": max(0, limits["equity"] - counts["EQUITY"])},
            "global": {"open": counts["GLOBAL"], "max": limits["global"], "remaining": max(0, limits["global"] - counts["GLOBAL"])},
            "forex": {"open": counts["FOREX"], "max": limits["forex"], "remaining": max(0, limits["forex"] - counts["FOREX"])},
            "crypto": {"open": counts["CRYPTO"]},
        }

    @_with_state_lock
    def get_stats(self, current_prices: dict = None) -> dict:
        """Get performance stats."""
        max_open = self._max_open_positions_limit()
        slot_buckets = self.get_slot_buckets_summary()
        equity_info = self.get_portfolio_equity(current_prices)
        closed = [t for t in self.trades if t.status != "OPEN"]
        if not closed:
            return {
                "total_trades": 0, "sample_size": 0, "capital": self.capital,
                "total_equity": equity_info["total_equity"],
                "unrealized_pnl": equity_info["unrealized_pnl"],
                "initial_capital": equity_info["initial_capital"],
                "deployed_margin": equity_info["deployed_margin"],
                "free_cash": equity_info["free_cash"],
                "total_pnl": 0, "win_rate": None, "consecutive_losses": 0,
                "sharpe_ratio": 0, "max_drawdown": 0, "max_drawdown_pct": 0,
                "profit_factor": 0, "avg_win": 0, "avg_loss": 0,
                "open_trades": len([t for t in self.trades if t.status == "OPEN"]),
                "max_open_positions": max_open,
                "slot_buckets": slot_buckets,
                "winning_trades": 0,
                "losing_trades": 0,
                "breakeven_trades": 0,
                "eligible_trades": 0,
                "excluded_legacy_trades_count": 0,
                "unconverted_legacy_trades": [],
            }

        # Route ALL P&L, win/loss/BE, daily buckets, equity ledger, drawdown, and sample
        # reliability through the single canonical analytics engine (NET_OF_MODELED_COSTS).
        from agents.analytics.performance_calculator import aggregate_trades_pnl
        from agents.analytics.equity_ledger import build_equity_ledger
        from agents.analytics.drawdown_analyzer import analyze_drawdown
        from agents.analytics.sample_quality import evaluate_sample_quality
        from agents.analytics.performance_reconciliation import reconcile_equity_state

        agg = aggregate_trades_pnl(closed, open_unrealized_inr=equity_info["unrealized_pnl"])
        ledger = build_equity_ledger(
            initial_capital=self.initial_capital,
            closed_trades=closed,
            capital_events=getattr(self, "capital_events", None),
            unrealized_pnl=equity_info["unrealized_pnl"],
        )
        dd_info = analyze_drawdown(ledger["curve"])
        sq = evaluate_sample_quality(
            net_pnls=agg["net_pnls"],
            win_pnls=agg["win_pnls"],
            loss_pnls=agg["loss_pnls"],
            daily_pnl_map=agg["daily_pnl"],
            initial_capital=self.initial_capital,
            unmodeled_cost_count=len(agg["unmodeled_cost_trade_ids"]),
        )
        recon = reconcile_equity_state(
            ledger=ledger,
            closed_trades=closed,
            persisted_capital=self.capital,
            persisted_equity_history=self.equity_history,
            persisted_daily_pnl=self._daily_pnl,
            canonical_daily_pnl=agg["daily_pnl"],
            unmodeled_cost_trade_ids=agg["unmodeled_cost_trade_ids"],
        )

        # Preserve excluded legacy lists for backward compatibility
        def _is_excluded_legacy(t):
            if getattr(t, "data_quality", "VALID") == "LEGACY_EXCLUDED":
                return True
            dq, _ = classify_legacy_trade(t)
            if dq == "LEGACY_EXCLUDED":
                return True
            qc = getattr(t, "quote_currency", None) or ("USDT" if "/" in str(getattr(t, "symbol", "")) else "INR")
            return getattr(t, "fx_status", "ACTIVE") == "LEGACY_UNCONVERTED" and qc != "INR"

        excluded_legacy = [t for t in closed if _is_excluded_legacy(t)]
        unconverted_legacy = [
            t for t in excluded_legacy
            if getattr(t, "fx_status", "ACTIVE") == "LEGACY_UNCONVERTED"
        ]

        today_key = _today_ist()
        return {
            "total_trades": agg["eligible_count"],
            "sample_size": agg["eligible_count"],
            "raw_closed_trades": len(closed),
            "winning_trades": agg["wins"],
            "losing_trades": agg["losses"],
            "breakeven_trades": agg["breakevens"],
            "eligible_trades": agg["eligible_count"],
            "excluded_legacy_trades_count": len(excluded_legacy),
            "win_rate": round(sq["win_rate_pct"], 1) if sq["win_rate_pct"] is not None else None,
            "capital": round(self.capital, 2),
            "authoritative_cash_equity": ledger["cash_equity"],
            "authoritative_total_equity": ledger["ledger_equity"],
            "total_equity": equity_info["total_equity"],
            "unrealized_pnl": equity_info["unrealized_pnl"],
            "initial_capital": equity_info["initial_capital"],
            "deployed_margin": equity_info["deployed_margin"],
            "free_cash": equity_info["free_cash"],
            "accounting_basis": agg["accounting_basis"],
            "gross_pnl": agg["gross_pnl"],
            "total_fees": agg["total_fees"],
            "total_funding": agg["total_funding"],
            "total_other_costs": agg["total_other_costs"],
            "total_costs": agg["total_costs"],
            "net_pnl": agg["net_realized_pnl"],
            "total_pnl": agg["net_realized_pnl"],
            "raw_total_pnl": round(self.capital - self.initial_capital, 2),
            "cost_coverage": agg["cost_coverage"],
            "unmodeled_cost_trade_ids": agg["unmodeled_cost_trade_ids"],
            "avg_pnl": sq["net_expectancy_inr"],
            "avg_win": sq["avg_win_inr"],
            "avg_loss": sq["avg_loss_inr"],
            "median_trade_pnl": sq["median_trade_pnl_inr"],
            "best_trade": sq["best_trade_inr"],
            "worst_trade": sq["worst_trade_inr"],
            "consecutive_losses": self._effective_consecutive_losses(),
            "last_trade_date": self._last_trade_date,
            "daily_pnl": round(agg["daily_pnl"].get(today_key, 0.0), 2),
            "sharpe_ratio": sq["sharpe_ratio"],
            "sortino_ratio": sq["sortino_ratio"],
            "sharpe_basis": sq["sharpe_basis"],
            "return_observations_count": sq["return_observations_count"],
            "max_drawdown": dd_info["max_drawdown_inr"],
            "max_drawdown_pct": dd_info["max_drawdown_pct"],
            "profit_factor": sq["profit_factor"],
            "sample_status": sq["sample_status"],
            "reconciliation_status": recon["status"],
            "open_trades": len([t for t in self.trades if t.status == "OPEN"]),
            "max_open_positions": max_open,
            "excluded_legacy_trades": [
                {
                    "id": t.id,
                    "symbol": t.symbol,
                    "data_quality": "LEGACY_EXCLUDED",
                    "exclusion_reason": getattr(t, "exclusion_reason", "") or classify_legacy_trade(t)[1],
                }
                for t in excluded_legacy
            ],
            "unconverted_legacy_trades": [
                {
                    "id": t.id,
                    "symbol": t.symbol,
                    "quote_currency": getattr(t, "quote_currency", "USDT"),
                    "total_pnl_native": getattr(t, "total_pnl_native", t.total_pnl),
                    "fx_status": getattr(t, "fx_status", "LEGACY_UNCONVERTED"),
                }
                for t in unconverted_legacy
            ],
        }

    @_with_state_lock
    def get_portfolio_heat_pct(self) -> float:
        """Current portfolio heat = open risk (converted to base currency) / capital."""
        if self.capital <= 0:
            return 0.0
        open_risk_base = 0.0
        for trade in self.open_trades:
            if trade.direction in ("LONG", "BUY"):
                risk_per_unit = max(trade.entry_price - trade.stop_loss, 0.0)
            else:
                risk_per_unit = max(trade.stop_loss - trade.entry_price, 0.0)
            native_risk = risk_per_unit * max(trade.quantity, 0.0)
            fx = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)
            open_risk_base += native_risk * fx
        return max(open_risk_base / self.capital, 0.0)

    def _effective_consecutive_losses(self) -> int:
        """Return today's IST consecutive-loss count without mutating disk on read-only paths."""
        if self._last_trade_date and self._last_trade_date != _today_ist():
            return 0
        return int(self._consecutive_losses)

    @_with_state_lock
    def get_risk_state(self) -> dict:
        """Expose live risk guard state for API consumers."""
        self._update_circuit_breaker_state()
        today_key = _today_ist()
        daily = self._daily_pnl.get(today_key, 0.0)
        drawdown_pct = 0.0
        if self.initial_capital > 0:
            drawdown_pct = max((self.initial_capital - self.capital) / self.initial_capital, 0.0)
        daily_loss_pct = abs(daily) / max(self.capital, 1.0)
        from agents.execution.runtime_controls import effective_float, effective_int

        raw_date = self._last_trade_date
        rolled_over = bool(raw_date and raw_date != today_key and self._consecutive_losses > 0)
        eff_consec = self._effective_consecutive_losses()

        return {
            "circuit_breaker_active": self._circuit_breaker_active,
            "circuit_breaker_reason": self._circuit_breaker_reason,
            "drawdown_pct": round(drawdown_pct, 6),
            "drawdown_threshold": float(settings.CIRCUIT_BREAKER_THRESHOLD),
            "portfolio_heat_pct": round(self.get_portfolio_heat_pct(), 6),
            "portfolio_heat_max": float(settings.MAX_PORTFOLIO_HEAT_PCT),
            "consecutive_losses": eff_consec,
            "last_trade_date": raw_date,
            "consecutive_losses_reset_on_new_day": rolled_over,
            "max_consecutive_losses": effective_int(
                "MAX_CONSECUTIVE_LOSSES", int(settings.MAX_CONSECUTIVE_LOSSES)
            ),
            "daily_loss_pct": round(daily_loss_pct, 6),
            "daily_loss_limit_pct": effective_float(
                "DAILY_LOSS_LIMIT_PCT", float(settings.DAILY_LOSS_LIMIT_PCT)
            ) / 100.0,
            "max_open_positions": self._max_open_positions_limit(),
            "slot_buckets": self.get_slot_buckets_summary(),
        }

    @_with_state_lock
    def reset_circuit_breaker(self, rebase_capital: bool = False) -> dict:
        """Manual risk reset; can optionally rebase initial capital to current capital."""
        if rebase_capital and self.capital > 0:
            prev_init = float(self.initial_capital)
            now_ts = _now_ist_isoformat()
            self.capital_events.append({
                "type": "REBASE",
                "timestamp": now_ts,
                "amount": 0.0,
                "prev_initial_capital": round(prev_init, 2),
                "new_initial_capital": round(float(self.capital), 2),
                "note": "reset_circuit_breaker(rebase_capital=True)",
            })
            self.initial_capital = self.capital
            self.equity_history = [{"timestamp": now_ts, "equity": self.capital}]

        self._circuit_breaker_active = False
        self._circuit_breaker_reason = ""
        self._consecutive_losses = 0
        self._save()
        return self.get_risk_state()

    def _target_multiplier_for_regime(self, regime: str, direction: str) -> float:
        """Return regime-aware target scaling multiplier."""
        if not getattr(settings, "REGIME_TARGET_SCALING_ENABLED", True):
            return 1.0
        rv = str(regime or "UNKNOWN").upper()
        direction = str(direction or "").upper()

        if rv in ("STRONG_TREND_UP", "STRONG_TREND_DOWN"):
            aligned = (rv.endswith("UP") and direction == "LONG") or (rv.endswith("DOWN") and direction == "SHORT")
            if aligned:
                return float(getattr(settings, "REGIME_TARGET_STRONG_TREND_MULT", 1.5))
            return float(getattr(settings, "REGIME_TARGET_WEAK_TREND_MULT", 0.7))

        if rv in ("TRENDING",):
            return float(getattr(settings, "REGIME_TARGET_STRONG_TREND_MULT", 1.5))
        if rv in ("WEAK_TREND",):
            return float(getattr(settings, "REGIME_TARGET_WEAK_TREND_MULT", 0.7))
        if rv in ("RANGING", "RANGE", "CHOP", "CHOPPY"):
            return float(getattr(settings, "REGIME_TARGET_RANGE_MULT", 0.7))
        if rv in ("HIGH_VOLATILITY", "HIGH_VOL", "VOLATILE"):
            return float(getattr(settings, "REGIME_TARGET_HIGH_VOL_MULT", 0.7))
        return 1.0

    @staticmethod
    def _scale_target(entry: float, target: float, direction: str, multiplier: float) -> float:
        """Scale target distance from entry by multiplier while preserving side."""
        m = max(0.1, float(multiplier))
        if direction in ("LONG", "BUY"):
            dist = max(0.0, float(target) - float(entry))
            return float(entry) + dist * m
        dist = max(0.0, float(entry) - float(target))
        return float(entry) - dist * m

    @staticmethod
    def _partial_target(entry: float, target: float, direction: str) -> float:
        """Compute partial-take-profit trigger between entry and final target."""
        frac = float(getattr(settings, "PARTIAL_TP_TRIGGER_FRACTION", 0.5))
        frac = min(0.9, max(0.1, frac))
        if direction in ("LONG", "BUY"):
            return float(entry) + (float(target) - float(entry)) * frac
        return float(entry) - (float(entry) - float(target)) * frac

    # ── Internal ─────────────────────────────────────────

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        s = (symbol or "").strip().upper().replace("/", "").replace("-", "").replace(" ", "")
        if s.endswith(".NS"):
            s = s[:-3]
        elif s.endswith(".BO"):
            s = s[:-3]
        return s

    def _has_correlated_open_position(self, symbol: str) -> bool:
        candidate = self._normalize_symbol(symbol)
        for group in settings.CORRELATION_GROUPS:
            normalized_group = {self._normalize_symbol(item) for item in group}
            if candidate not in normalized_group:
                continue
            for trade in self.open_trades:
                open_symbol = self._normalize_symbol(trade.symbol)
                if open_symbol in normalized_group and open_symbol != candidate:
                    return True
        return False

    def _apply_correlation_size_reduction(self, symbol: str, qty: float) -> float:
        if qty <= 0:
            return 0.0
        if self._has_correlated_open_position(symbol):
            return round(qty * 0.5, 6)
        return qty

    def _projected_portfolio_heat_pct(self, entry: float, stop_loss: float, qty: float, fx_rate: float = 1.0) -> float:
        if self.capital <= 0:
            return 1.0
        existing_risk_base = self.get_portfolio_heat_pct() * self.capital
        new_risk_native = abs(entry - stop_loss) * max(qty, 0.0)
        new_risk_base = new_risk_native * fx_rate
        return max((existing_risk_base + new_risk_base) / self.capital, 0.0)

    @staticmethod
    def _trade_total_pnl(trade: PaperTrade) -> float:
        total = float(getattr(trade, "total_pnl", 0.0) or 0.0)
        if abs(total) > 1e-12:
            return total
        return float(getattr(trade, "pnl", 0.0) or 0.0) * float(getattr(trade, "quantity", 0.0) or 0.0)

    # ── Dynamic sizing helpers ────────────────────────────────────────────

    @_with_state_lock
    def kelly_edge_stats(self) -> dict | None:
        """Empirical edge from this engine's own closed trades.

        Uses INR-converted realized PnL and skips legacy trades whose PnL was
        never currency-converted (mixing those would corrupt the payoff ratio).
        Returns ``None`` when the sample is too thin or one side is empty.
        """
        pnls: list[float] = []
        for trade in self.trades:
            if trade.status == "OPEN":
                continue
            if getattr(trade, "data_quality", "VALID") == "LEGACY_EXCLUDED" or classify_legacy_trade(trade)[0] == "LEGACY_EXCLUDED":
                continue
            quote_ccy = getattr(trade, "quote_currency", None) or (
                "USDT" if "/" in str(getattr(trade, "symbol", "")) else "INR"
            )
            if getattr(trade, "fx_status", "ACTIVE") == "LEGACY_UNCONVERTED" and quote_ccy != "INR":
                continue
            pnls.append(self._trade_total_pnl(trade))

        return edge_stats_from_pnls(
            pnls,
            lookback=int(getattr(settings, "KELLY_LOOKBACK_TRADES", 60)),
            min_sample=int(getattr(settings, "KELLY_MIN_SAMPLE", 30)),
        )

    def _plan_risk_pct(
        self,
        symbol: str,
        *,
        regime=None,
        atr: float = 0.0,
        historical_atr: float = 0.0,
    ) -> dict:
        """Resolve the effective per-trade risk percent with an audit breakdown.

        ``historical_atr`` wins when the caller (scanner/daemon) supplies it;
        otherwise the engine's own rolling window is used so vol-targeting still
        works for callers that only know current ATR.
        """
        current_atr = float(atr or 0.0)
        hist_atr = float(historical_atr or 0.0)
        if hist_atr <= 0 and current_atr > 0:
            hist_atr = self._rolling_atr_mean(symbol)

        kelly_fraction = None
        edge = self.kelly_edge_stats()
        if edge:
            kelly_fraction = kelly_criterion(
                win_rate=float(edge["win_rate"]),
                avg_win=float(edge["avg_win"]),
                avg_loss=float(edge["avg_loss"]),
                max_fraction=1.0,
            )

        return compute_risk_pct(
            base_risk_pct=float(getattr(settings, "RISK_PER_TRADE_PCT", 1.25)),
            regime=regime,
            current_atr=current_atr,
            historical_atr=hist_atr,
            kelly_fraction=kelly_fraction,
            kelly_fractionality=float(getattr(settings, "FRACTIONAL_KELLY", 0.5)),
            kelly_floor_ratio=float(getattr(settings, "KELLY_RISK_FLOOR_RATIO", 0.25)),
            max_risk_pct=float(getattr(settings, "MAX_RISK_PER_TRADE_PCT", 2.0)),
        )

    def _record_atr(self, symbol: str, atr: float, bar_ts: str | None = None) -> None:
        """Append one ATR observation to the per-symbol rolling window.

        The scanner re-emits the same bar on every cycle, so consecutive
        duplicates are dropped (by bar timestamp when supplied, by value
        otherwise) — without this the 60-slot window would fill with copies of
        the latest bar and the "historical" baseline would track the present.
        """
        try:
            value = float(atr)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value <= 0:
            return

        key = self._normalize_symbol(symbol)
        ts = str(bar_ts or "")
        if ts:
            if self._atr_last_bar_ts.get(key) == ts:
                return

        window = max(int(getattr(settings, "ATR_HISTORY_WINDOW", 60)), 1)
        bucket = self._atr_history.get(key)
        if bucket is None or bucket.maxlen != window:
            bucket = deque(maxlen=window)
            self._atr_history[key] = bucket

        if bucket and abs(bucket[-1] - value) <= 1e-9:
            if ts:
                self._atr_last_bar_ts[key] = ts
            return

        bucket.append(value)
        if ts:
            self._atr_last_bar_ts[key] = ts

    def _rolling_atr_mean(self, symbol: str) -> float:
        """Historical ATR baseline for vol-targeting, or 0.0 when too thin.

        The freshest observation is excluded: it is usually the bar that just
        printed (recorded by ``update_prices`` or a prior ``execute``), and
        including it would drag the current/historical ratio toward 1.0 and
        silently disable volatility targeting.
        """
        bucket = self._atr_history.get(self._normalize_symbol(symbol))
        if not bucket:
            return 0.0

        min_samples = max(int(getattr(settings, "ATR_HISTORY_MIN_SAMPLES", 10)), 2)
        values = list(bucket)
        if len(values) < min_samples:
            return 0.0

        history = values[:-1]
        if not history:
            return 0.0
        mean = sum(history) / len(history)
        return float(mean) if math.isfinite(mean) and mean > 0 else 0.0

    def _maybe_take_partial_profit(self, trade: PaperTrade, *, high: float, low: float, atr: float, bar_open=None) -> bool:
        """Take partial profit once and keep remainder running with tighter protection. Returns True if taken."""
        if not getattr(settings, "PARTIAL_TP_ENABLED", True):
            return False
        if trade.partial_taken or trade.status != "OPEN":
            return False
        if trade.quantity <= 0:
            return False

        trigger = float(trade.partial_target or 0.0)
        if trigger <= 0:
            return False

        if trade.direction in ("LONG", "BUY"):
            hit = high >= trigger
            fill_px = self._target_fill_price(trade.direction, trigger, bar_open) if hit else trigger
            pnl_per_unit = fill_px - trade.entry_price
        else:
            hit = low <= trigger
            fill_px = self._target_fill_price(trade.direction, trigger, bar_open) if hit else trigger
            pnl_per_unit = trade.entry_price - fill_px
        if not hit:
            return False

        frac = float(getattr(settings, "PARTIAL_TP_CLOSE_FRACTION", 0.5))
        frac = min(0.9, max(0.1, frac))
        close_qty = max(0.0, trade.quantity * frac)
        if close_qty <= 0:
            return False

        realized_native = pnl_per_unit * close_qty
        trade.partial_taken = True
        trade.partial_exit_price = fill_px
        trade.partial_exit_time = _now_ist_isoformat()
        trade.partial_closed_qty = close_qty
        trade.realized_pnl_native = float(getattr(trade, "realized_pnl_native", 0.0) or 0.0) + realized_native
        trade.total_pnl_native = trade.realized_pnl_native

        from agents.execution.currency import FXRateService, to_decimal, quantize_inr
        try:
            fx_rec = FXRateService.get_instance().get_fx_rate(
                getattr(trade, "quote_currency", "INR"),
                getattr(trade, "base_currency", "INR"),
            )
            fx_rate_partial = float(fx_rec.rate)
        except Exception:
            fx_rate_partial = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)

        realized_base = float(quantize_inr(to_decimal(realized_native) * to_decimal(fx_rate_partial)))
        trade.fx_rate_partial = float(fx_rate_partial)
        trade.realized_pnl = float(getattr(trade, "realized_pnl", 0.0) or 0.0) + realized_base
        trade.total_pnl = trade.realized_pnl
        trade.quantity = max(0.0, trade.quantity - close_qty)

        # Capital/equity updates in base currency INR
        self.capital += realized_base
        today = _today_ist()
        self._daily_pnl[today] = self._daily_pnl.get(today, 0.0) + realized_base
        self.equity_history.append({
            "timestamp": trade.partial_exit_time,
            "equity": round(self.capital, 2),
        })

        # Move stop to breakeven for the runner and tighten trailing state.
        if getattr(settings, "PARTIAL_TP_BREAKEVEN_ON_TRIGGER", True):
            if trade.direction in ("LONG", "BUY"):
                trade.stop_loss = max(trade.stop_loss, trade.entry_price)
            else:
                trade.stop_loss = min(trade.stop_loss, trade.entry_price)
            try:
                self.trailing_manager.tighten_to(trade.id, trade.stop_loss, direction=trade.direction)
            except Exception:
                pass

        log.info(
            "📌 #%d partial booked @ %.2f | qty=%.4f | realized=%+.2f | remaining=%.4f",
            trade.id,
            trigger,
            close_qty,
            realized_base,
            trade.quantity,
        )
        return True

    @_with_state_lock
    def apply_external_partial_exit(
        self,
        trade_id: int,
        exit_price: float,
        close_fraction: float,
        exit_time: str | None = None,
        move_sl_to: float | None = None,
    ) -> dict[str, Any]:
        """Apply an idempotent partial scale-out driven by signal_lifecycle (e.g. TP1_HIT)."""
        trade = next((t for t in self.trades if int(getattr(t, "id", -1)) == int(trade_id)), None)
        if trade is None:
            return {"ok": False, "reason": "NOT_FOUND", "realized_inr": 0.0, "remaining_qty": 0.0}
        if trade.status != "OPEN":
            return {"ok": False, "reason": "ALREADY_CLOSED", "realized_inr": 0.0, "remaining_qty": float(trade.quantity)}
        if trade.partial_taken:
            return {"ok": False, "reason": "ALREADY_PARTIAL", "realized_inr": 0.0, "remaining_qty": float(trade.quantity)}
        try:
            px = float(exit_price)
            frac = float(close_fraction)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "INVALID_INPUT", "realized_inr": 0.0, "remaining_qty": float(trade.quantity)}
        if not math.isfinite(px) or px <= 0 or not math.isfinite(frac) or frac <= 0:
            return {"ok": False, "reason": "INVALID_INPUT", "realized_inr": 0.0, "remaining_qty": float(trade.quantity)}
        frac = min(0.9, max(0.05, frac))
        close_qty = max(0.0, float(trade.quantity) * frac)
        if close_qty <= 0:
            return {"ok": False, "reason": "ZERO_QTY", "realized_inr": 0.0, "remaining_qty": float(trade.quantity)}

        if trade.direction in ("LONG", "BUY"):
            pnl_per_unit = px - float(trade.entry_price)
        else:
            pnl_per_unit = float(trade.entry_price) - px
        realized_native = pnl_per_unit * close_qty

        from agents.execution.currency import FXRateService, to_decimal, quantize_inr
        try:
            fx_rec = FXRateService.get_instance().get_fx_rate(
                getattr(trade, "quote_currency", "INR"),
                getattr(trade, "base_currency", "INR"),
            )
            fx_rate_partial = float(fx_rec.rate)
        except Exception:
            fx_rate_partial = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)

        realized_base = float(quantize_inr(to_decimal(realized_native) * to_decimal(fx_rate_partial)))
        parsed_ts = _parse_ist_ts(exit_time) if exit_time else None
        partial_ts = parsed_ts.isoformat() if parsed_ts is not None else _now_ist_isoformat()
        exit_day = parsed_ts.astimezone(_IST).strftime("%Y-%m-%d") if parsed_ts is not None else _today_ist()

        trade.partial_taken = True
        trade.partial_exit_price = px
        trade.partial_exit_time = partial_ts
        trade.partial_closed_qty = close_qty
        trade.fx_rate_partial = float(fx_rate_partial)
        trade.realized_pnl_native = float(getattr(trade, "realized_pnl_native", 0.0) or 0.0) + realized_native
        trade.total_pnl_native = trade.realized_pnl_native
        trade.realized_pnl = float(getattr(trade, "realized_pnl", 0.0) or 0.0) + realized_base
        trade.total_pnl = trade.realized_pnl
        trade.quantity = max(0.0, float(trade.quantity) - close_qty)

        self.capital = float(quantize_inr(to_decimal(self.capital) + to_decimal(realized_base)))
        self._daily_pnl[exit_day] = self._daily_pnl.get(exit_day, 0.0) + realized_base
        self.equity_history.append({
            "timestamp": partial_ts,
            "equity": round(self.capital, 2),
        })

        if move_sl_to is not None:
            try:
                sl_new = float(move_sl_to)
                if math.isfinite(sl_new) and sl_new > 0:
                    if trade.direction in ("LONG", "BUY"):
                        trade.stop_loss = max(float(trade.stop_loss), sl_new)
                    else:
                        trade.stop_loss = min(float(trade.stop_loss), sl_new)
                    self.trailing_manager.tighten_to(trade.id, trade.stop_loss, direction=trade.direction)
            except Exception:
                pass

        self._save()
        log.info(
            "📌 #%d external partial @ %.2f | qty=%.4f | realized=%+.2f | remaining=%.4f",
            trade.id, px, close_qty, realized_base, trade.quantity,
        )
        return {
            "ok": True,
            "reason": "PARTIAL_CLOSED",
            "realized_inr": realized_base,
            "remaining_qty": float(trade.quantity),
        }

    @_with_state_lock
    def close_trade_external(
        self,
        trade_id: int,
        exit_price: float,
        status: str,
        exit_time: str | None = None,
        is_replay: bool = False,
        suppress_telegram: bool = True,
    ) -> dict[str, Any]:
        """Idempotently close a linked trade using signal_lifecycle replay exit price and timestamp."""
        trade = next((t for t in self.trades if int(getattr(t, "id", -1)) == int(trade_id)), None)
        if trade is None:
            return {"ok": False, "reason": "NOT_FOUND", "status": "", "total_pnl_inr": 0.0, "fees_inr": 0.0}
        closed_set = ("CLOSED_TP", "CLOSED_SL", "CLOSED_TRAIL", "CLOSED_MANUAL", "CLOSED_EOD_SQUAREOFF")
        if trade.status in closed_set:
            return {
                "ok": False,
                "reason": "ALREADY_CLOSED",
                "status": trade.status,
                "total_pnl_inr": float(trade.net_pnl if trade.fees_posted_to_capital else trade.total_pnl),
                "fees_inr": float(trade.estimated_costs or 0.0),
            }
        status_map = {
            "TP2_HIT": "CLOSED_TP",
            "CLOSED_TP": "CLOSED_TP",
            "SL_HIT": "CLOSED_SL",
            "LIQUIDATED": "CLOSED_SL",
            "CLOSED_SL": "CLOSED_SL",
            "BE_TRAIL_EXIT": "CLOSED_TRAIL",
            "CLOSED_TRAIL": "CLOSED_TRAIL",
            "MANUAL_EXIT": "CLOSED_MANUAL",
            "CLOSED_MANUAL": "CLOSED_MANUAL",
        }
        mapped_status = status_map.get(str(status or "").strip().upper(), "CLOSED_MANUAL")
        trade.suppress_close_telegram = bool(suppress_telegram or getattr(trade, "suppress_close_telegram", False))
        self._close_trade(trade, float(exit_price), mapped_status, exit_time=exit_time, is_replay=is_replay)
        self._save()
        return {
            "ok": True,
            "reason": "CLOSED",
            "status": trade.status,
            "total_pnl_inr": float(trade.net_pnl if trade.fees_posted_to_capital else trade.total_pnl),
            "gross_pnl_inr": float(trade.total_pnl),
            "fees_inr": float(trade.estimated_costs or 0.0),
        }

    def _update_circuit_breaker_state(self) -> None:
        if self.initial_capital <= 0:
            return
        drawdown = max((self.initial_capital - self.capital) / self.initial_capital, 0.0)
        if drawdown >= settings.CIRCUIT_BREAKER_THRESHOLD:
            self._circuit_breaker_active = True
            self._circuit_breaker_reason = (
                f"drawdown {drawdown * 100:.2f}% >= {settings.CIRCUIT_BREAKER_THRESHOLD * 100:.2f}%"
            )

    @_with_state_lock
    def _close_trade(
        self,
        trade: PaperTrade,
        exit_price: float,
        status: str,
        exit_time: str | None = None,
        is_replay: bool = False,
    ):
        """Close a trade and update metrics.

        ``exit_time`` lets reconciliation stamp the bar timestamp that actually
        breached the stop instead of the wall-clock time the replay happened.
        """
        if trade.status in ("CLOSED_TP", "CLOSED_SL", "CLOSED_TRAIL", "CLOSED_MANUAL", "CLOSED_EOD_SQUAREOFF"):
            log.warning("Trade #%s is already closed (%s). Skipping duplicate close.", trade.id, trade.status)
            return

        trade.exit_price = exit_price
        trade.exit_time = exit_time or _now_ist_isoformat()
        trade.status = status

        if trade.direction in ("LONG", "BUY"):
            leg_pnl_per_unit = exit_price - trade.entry_price
        else:
            leg_pnl_per_unit = trade.entry_price - exit_price

        remaining_qty = max(float(trade.quantity), 0.0)
        remaining_leg_pnl = leg_pnl_per_unit * remaining_qty

        from agents.execution.currency import FXRateService, to_decimal, quantize_inr
        try:
            fx_rec = FXRateService.get_instance().get_fx_rate(
                getattr(trade, "quote_currency", "INR"),
                getattr(trade, "base_currency", "INR"),
            )
            fx_rate_exit = float(fx_rec.rate)
            fx_source = fx_rec.source
            fx_ts = fx_rec.timestamp
        except Exception:
            fx_rate_exit = float(getattr(trade, "fx_rate_entry", 1.0) or 1.0)
            fx_source = "ENTRY_RATE_FALLBACK"
            fx_ts = trade.exit_time

        trade.fx_rate_exit = fx_rate_exit
        trade.fx_rate_source = fx_source
        trade.fx_rate_timestamp = fx_ts

        total_pnl_native = float(getattr(trade, "realized_pnl_native", 0.0) or 0.0) + remaining_leg_pnl
        trade.total_pnl_native = round(total_pnl_native, 6)

        # Preserve prior partial-exit INR leg at its own FX rate instead of re-valuing at exit FX.
        prior_realized_base = quantize_inr(to_decimal(getattr(trade, "realized_pnl", 0.0) or 0.0))
        remaining_leg_pnl_base_dec = quantize_inr(to_decimal(remaining_leg_pnl) * to_decimal(fx_rate_exit))
        remaining_leg_pnl_base = float(remaining_leg_pnl_base_dec)
        total_pnl_base = float(quantize_inr(prior_realized_base + remaining_leg_pnl_base_dec))
        trade.total_pnl = total_pnl_base

        initial_qty = max(float(getattr(trade, "initial_quantity", 0.0) or 0.0), 1e-9)
        trade.pnl_native = trade.total_pnl_native / initial_qty
        trade.pnl = trade.total_pnl / initial_qty
        trade.pnl_pct = round((total_pnl_native / (trade.entry_price * initial_qty)) * 100, 3)

        # Cost-aware accounting: total_pnl stays gross; estimated_costs are costed
        # per exit leg (so partial exits aren't mis-costed at final exit_price).
        # Future closes deduct estimated_costs from self.capital exactly once and
        # set fees_posted_to_capital=True (legacy trades keep False — never rewritten).
        # Every new crypto close MUST deduct a modeled cost (deterministic fallback
        # from config/risk_profiles.json if primary estimator fails or returns 0).
        qc_up = str(getattr(trade, "quote_currency", "INR") or "INR").upper()
        sym_up = str(getattr(trade, "symbol", "") or "").upper()
        sig_up = str(getattr(trade, "signal_type", "") or "").upper()
        from agents.execution.currency import resolve_instrument_identity as _resolve_id
        _ac_close, _, _ = _resolve_id(sym_up)
        _comm_syms_close = {str(k).upper() for k in (getattr(settings, "COMMODITY_SYMBOLS", {}) or {}).keys()}
        if str(getattr(trade, "asset_class", "") or "").upper() == "COMMODITY" or sig_up.startswith("COMMODITY") or sym_up in _comm_syms_close:
            close_asset_class = "COMMODITY"
        else:
            close_asset_class = str(_ac_close or "EQUITY").upper()
        is_crypto_trade = close_asset_class == "CRYPTO"
        is_global_cost_trade = close_asset_class in ("CRYPTO", "FOREX", "COMMODITY")

        def _global_fallback_cost_native(ac_kind: str, ep: float, xp: float, q: float) -> float:
            nights = 0
            try:
                en_dt = _parse_ist_ts(getattr(trade, "entry_time", ""))
                ex_dt = _parse_ist_ts(getattr(trade, "exit_time", ""))
                if en_dt is not None and ex_dt is not None:
                    nights = max(0, (ex_dt.astimezone(timezone.utc).date() - en_dt.astimezone(timezone.utc).date()).days)
            except Exception:
                nights = 0
            if ac_kind == "FOREX":
                fee_rt = 1.0
                spread_bps = 1.5
                swap_bps = float(os.getenv("FOREX_SWAP_BPS_PER_DAY", "0.75")) * nights
            elif ac_kind == "COMMODITY":
                fee_rt = 5.0
                spread_bps = 3.0
                swap_bps = float(os.getenv("COMMODITY_SWAP_BPS_PER_DAY", "0.50")) * nights
            else:
                try:
                    import json as _json
                    from pathlib import Path as _Path
                    cfg = _json.loads((_Path(__file__).resolve().parents[2] / "config" / "risk_profiles.json").read_text(encoding="utf-8"))
                    fee_rt = max(float(((cfg.get("market_profiles") or {}).get("CRYPTO") or {}).get("roundtrip_cost_bps") or 20.0), 20.0)
                except Exception:
                    fee_rt = 20.0
                spread_bps = 0.0
                swap_bps = 0.0
            avg_notional = ((abs(ep) + abs(xp)) / 2.0) * max(abs(q), 0.0)
            return round(avg_notional * (fee_rt + spread_bps + swap_bps) / 10_000.0, 6)

        try:
            from agents.execution.trade_costs import estimate_trade_costs

            partial_qty = float(getattr(trade, "partial_closed_qty", 0.0) or 0.0)
            partial_px = float(getattr(trade, "partial_exit_price", 0.0) or 0.0)
            if getattr(trade, "partial_taken", False) and partial_qty > 0 and partial_px > 0:
                fx_part = float(getattr(trade, "fx_rate_partial", 0.0) or fx_rate_exit or 1.0)
                cost_leg1 = estimate_trade_costs(
                    entry_price=float(trade.entry_price),
                    exit_price=partial_px,
                    quantity=partial_qty,
                    symbol=str(trade.symbol),
                    signal_type=str(getattr(trade, "signal_type", "") or ""),
                    include_crypto_ref=True,
                    include_global_ref=True,
                    entry_time=str(getattr(trade, "entry_time", "") or ""),
                    exit_time=str(getattr(trade, "partial_exit_time", "") or trade.exit_time or ""),
                )
                cost_leg2 = estimate_trade_costs(
                    entry_price=float(trade.entry_price),
                    exit_price=float(exit_price),
                    quantity=max(0.0, float(remaining_qty)),
                    symbol=str(trade.symbol),
                    signal_type=str(getattr(trade, "signal_type", "") or ""),
                    include_crypto_ref=True,
                    include_global_ref=True,
                    entry_time=str(getattr(trade, "entry_time", "") or ""),
                    exit_time=str(trade.exit_time or ""),
                )
                l1_native = float(cost_leg1["total_cost"])
                l2_native = float(cost_leg2["total_cost"])
                prof_used = str(cost_leg2["profile"])
                if is_global_cost_trade and (l1_native <= 0 or l2_native <= 0 or prof_used in ("", "NONE", "UNAVAILABLE")):
                    if l1_native <= 0:
                        l1_native = _global_fallback_cost_native(close_asset_class, float(trade.entry_price), partial_px, partial_qty)
                    if l2_native <= 0 and remaining_qty > 0:
                        l2_native = _global_fallback_cost_native(close_asset_class, float(trade.entry_price), float(exit_price), float(remaining_qty))
                    prof_used = f"{close_asset_class}_ESTIMATED_REF_FALLBACK"
                if qc_up != "INR":
                    c1 = quantize_inr(to_decimal(l1_native) * to_decimal(fx_part))
                    c2 = quantize_inr(to_decimal(l2_native) * to_decimal(fx_rate_exit))
                    trade.estimated_costs = float(quantize_inr(c1 + c2))
                else:
                    trade.estimated_costs = round(l1_native + l2_native, 2)
                trade.cost_profile = prof_used
            else:
                q_cost = float(getattr(trade, "initial_quantity", 0.0) or remaining_qty or 1.0)
                cost_est = estimate_trade_costs(
                    entry_price=float(trade.entry_price),
                    exit_price=float(exit_price),
                    quantity=q_cost,
                    symbol=str(trade.symbol),
                    signal_type=str(getattr(trade, "signal_type", "") or ""),
                    include_crypto_ref=True,
                    include_global_ref=True,
                    entry_time=str(getattr(trade, "entry_time", "") or ""),
                    exit_time=str(trade.exit_time or ""),
                )
                cost_total_native = float(cost_est["total_cost"])
                prof_used = str(cost_est["profile"])
                if is_global_cost_trade and (cost_total_native <= 0 or prof_used in ("", "NONE", "UNAVAILABLE")):
                    cost_total_native = _global_fallback_cost_native(close_asset_class, float(trade.entry_price), float(exit_price), q_cost)
                    prof_used = f"{close_asset_class}_ESTIMATED_REF_FALLBACK"
                if qc_up != "INR" and fx_rate_exit > 0 and cost_total_native > 0:
                    trade.estimated_costs = float(quantize_inr(to_decimal(cost_total_native) * to_decimal(fx_rate_exit)))
                else:
                    trade.estimated_costs = round(cost_total_native, 2)
                trade.cost_profile = prof_used
            trade.net_pnl = round(float(trade.total_pnl) - trade.estimated_costs, 2)
        except Exception as cost_err:
            log.warning("Cost estimate failed for trade #%s (%s): %s", trade.id, trade.symbol, cost_err)
            if is_global_cost_trade:
                q_fb = float(getattr(trade, "initial_quantity", 0.0) or remaining_qty or 1.0)
                fb_native = _global_fallback_cost_native(close_asset_class, float(trade.entry_price), float(exit_price), q_fb)
                trade.estimated_costs = float(quantize_inr(to_decimal(fb_native) * to_decimal(fx_rate_exit))) if qc_up != "INR" else round(fb_native, 2)
                trade.cost_profile = f"{close_asset_class}_ESTIMATED_REF_FALLBACK"
                trade.net_pnl = round(float(trade.total_pnl) - trade.estimated_costs, 2)
            else:
                trade.estimated_costs = 0.0
                trade.cost_profile = "UNAVAILABLE"
                trade.net_pnl = float(trade.total_pnl)

        # Compute MFE / MAE metrics using initial risk per unit (before breakeven/trailing stops)
        init_sl = float(getattr(trade, "stop_raw", 0.0) or getattr(trade, "initial_stop_loss", 0.0) or 0.0)
        if init_sl > 0 and abs(float(trade.entry_price) - init_sl) > 1e-6:
            risk_per_unit = abs(float(trade.entry_price) - init_sl)
        elif abs(float(trade.entry_price) - float(trade.stop_loss)) > 1e-6:
            risk_per_unit = abs(float(trade.entry_price) - float(trade.stop_loss))
        else:
            risk_per_unit = max(float(trade.entry_price) * 0.01, 1.0)

        if trade.direction in ("LONG", "BUY"):
            mfe_p = max(float(trade.mfe_price or trade.entry_price), float(exit_price))
            mae_p = min(float(trade.mae_price or trade.entry_price), float(exit_price))
            mfe_delta = max(0.0, mfe_p - float(trade.entry_price))
            mae_delta = max(0.0, float(trade.entry_price) - mae_p)
        else:
            mfe_p = min(float(trade.mfe_price or trade.entry_price), float(exit_price))
            mae_p = max(float(trade.mae_price or trade.entry_price), float(exit_price))
            mfe_delta = max(0.0, float(trade.entry_price) - mfe_p)
            mae_delta = max(0.0, mae_p - float(trade.entry_price))

        trade.mfe_price = round(mfe_p, 4)
        trade.mae_price = round(mae_p, 4)
        trade.mfe_pct = round((mfe_delta / max(float(trade.entry_price), 1e-9)) * 100, 3)
        trade.mae_pct = round((mae_delta / max(float(trade.entry_price), 1e-9)) * 100, 3)
        trade.mfe_r = round(mfe_delta / risk_per_unit, 3)
        trade.mae_r = round(mae_delta / risk_per_unit, 3)

        # Capital & Daily PnL updated in base currency INR (deduct modeled costs once on new closes)
        posted_fee = float(quantize_inr(to_decimal(trade.estimated_costs))) if float(trade.estimated_costs or 0.0) > 0 else 0.0
        trade.fees_posted_to_capital = bool(posted_fee > 0 or str(trade.cost_profile or "") not in ("", "UNAVAILABLE", "NONE"))
        cash_delta_close = float(quantize_inr(to_decimal(remaining_leg_pnl_base) - to_decimal(posted_fee)))
        self.capital = float(quantize_inr(to_decimal(self.capital) + to_decimal(cash_delta_close)))
        if trade in self.open_trades:
            self.open_trades.remove(trade)

        # Remove from trailing manager
        self.trailing_manager.remove(trade.id)

        # Start cooldown for this symbol (key normalized + wall-clock expiry)
        norm_cd_sym = self._normalize_symbol(trade.symbol)
        cooldown_candles = max(0, int(getattr(settings, "COOLDOWN_CANDLES", 1) or 0))
        if cooldown_candles > 0:
            cooldown_mins = max(1, cooldown_candles * int(getattr(settings, "COOLDOWN_CANDLE_MINUTES", 20) or 20))
            self._cooldowns[norm_cd_sym] = cooldown_candles
            self._cooldown_until[norm_cd_sym] = (datetime.now(timezone.utc) + timedelta(minutes=cooldown_mins)).isoformat()
        else:
            self._cooldowns.pop(norm_cd_sym, None)
            self._cooldown_until.pop(norm_cd_sym, None)

        # Track daily PnL & consecutive losses on the ACTUAL exit date (IST),
        # so delayed replays never pollute today's loss limits or streak.
        today = _today_ist()
        try:
            exit_dt_parsed = _parse_ist_ts(trade.exit_time)
        except Exception:
            exit_dt_parsed = None
        exit_day = exit_dt_parsed.astimezone(_IST).strftime("%Y-%m-%d") if exit_dt_parsed is not None else today
        self._daily_pnl[exit_day] = self._daily_pnl.get(exit_day, 0.0) + cash_delta_close

        # Track equity history
        self.equity_history.append({
            "timestamp": trade.exit_time,
            "equity": round(self.capital, 2),
        })

        # Update today's live consecutive-loss streak ONLY for exits on today's IST date
        # (replayed prior-day exits stay attributed to their own exit date).
        if exit_day == today:
            if self._last_trade_date and self._last_trade_date != today:
                self._consecutive_losses = 0
            self._last_trade_date = today
            if trade.total_pnl < -1e-6:
                self._consecutive_losses += 1
            elif trade.total_pnl > 1e-6:
                self._consecutive_losses = 0

        if trade.total_pnl > 1e-6:
            log.info("🎯 #%d %s @ %.2f | Total PnL: %+.2f (%+.2f%%) | Qty: %.4f",
                     trade.id, status, exit_price, trade.total_pnl, trade.pnl_pct, initial_qty)
        elif trade.total_pnl < -1e-6:
            log.warning("❌ #%d %s @ %.2f | Total PnL: %+.2f (%+.2f%%) | Qty: %.4f",
                        trade.id, status, exit_price, trade.total_pnl, trade.pnl_pct, initial_qty)
        else:
            log.info("⚪ #%d %s @ %.2f | Breakeven PnL: +0.00 (+0.00%%) | Qty: %.4f",
                     trade.id, status, exit_price, initial_qty)

        # ── Self-learning: log outcome to PostgreSQL (trade_outcomes_pg) ──
        try:
            from agents.analytics.feedback_loop import build_canonical_paper_trade_id
            logger = _get_outcome_logger()
            asset_class = close_asset_class
            canonical_trade_id = build_canonical_paper_trade_id(
                trade_pk=trade.id,
                symbol=trade.symbol,
                direction=trade.direction,
                entry_time=trade.entry_time,
                entry_price=trade.entry_price,
                account_id=self.account_id,
            )
            outcome_id = logger.log_closed_trade(
                trade_id=canonical_trade_id,
                symbol=trade.symbol,
                direction=trade.direction,
                signal_type=getattr(trade, "signal_type", "COMBINED"),
                regime=getattr(trade, "regime", "UNKNOWN"),
                rsi_at_entry=getattr(trade, "rsi_at_entry", None),
                volume_above_avg=bool(getattr(trade, "volume_above_avg", False)),
                entry_price=trade.entry_price,
                exit_price=exit_price,
                pnl_pct=trade.pnl_pct,
                exit_reason=status,
                confidence=getattr(trade, "confidence", 0.0),
                p_calibrated=getattr(trade, "p_calibrated", None),
                p_source=getattr(trade, "p_source", ""),
                asset_class=asset_class,
                entry_time=trade.entry_time,
                exit_time=trade.exit_time,
                stop_loss=trade.stop_loss,
                target=trade.target,
                pnl=trade.total_pnl,
                quantity=getattr(trade, "initial_quantity", trade.quantity),
                environment="PAPER_FORWARD",
                mfe_r=getattr(trade, "mfe_r", 0.0),
                mae_r=getattr(trade, "mae_r", 0.0),
            )
            sym_u = str(trade.symbol or "").upper()
            is_quarantined_test = sym_u.startswith(("TEST", "MOCK", "DEMO", "SIM_"))
            if outcome_id is None and not is_quarantined_test and not isinstance(logger, _NoopLogger):
                err_msg = f"log_closed_trade returned None for trade #{trade.id} ({trade.symbol})"
                self._last_outcome_ingest_error = err_msg
                log.warning("Feedback logger failed: %s", err_msg)
                try:
                    set_runtime_state(
                        "learning_ingest_health:v1",
                        {
                            "status": "ERROR",
                            "last_error": err_msg,
                            "last_error_at": _now_ist_isoformat(),
                            "trade_id": trade.id,
                            "symbol": trade.symbol,
                        },
                    )
                except Exception:
                    pass
            elif outcome_id is not None:
                self._last_outcome_ingest_error = None
                try:
                    set_runtime_state(
                        "learning_ingest_health:v1",
                        {
                            "status": "OK",
                            "last_error": None,
                            "last_success_at": _now_ist_isoformat(),
                            "last_trade_id": trade.id,
                            "symbol": trade.symbol,
                        },
                    )
                except Exception:
                    pass
        except Exception as _fb_err:
            self._last_outcome_ingest_error = str(_fb_err)
            log.warning("Feedback logger failed for trade #%d (%s): %s", trade.id, trade.symbol, _fb_err)
            try:
                set_runtime_state(
                    "learning_ingest_health:v1",
                    {
                        "status": "ERROR",
                        "last_error": self._last_outcome_ingest_error,
                        "last_error_at": _now_ist_isoformat(),
                        "trade_id": trade.id,
                        "symbol": trade.symbol,
                    },
                )
            except Exception:
                pass

        delayed_replay = bool(is_replay) or (
            exit_dt_parsed is not None
            and (datetime.now(timezone.utc) - exit_dt_parsed.astimezone(timezone.utc)).total_seconds() > 2 * 3600
        )
        if not bool(getattr(trade, "suppress_close_telegram", False)):
            self._maybe_push_closed_trade_telegram(trade, status, delayed_replay=delayed_replay)

    def _maybe_push_closed_trade_telegram(self, trade: PaperTrade, status: str, *, delayed_replay: bool = False) -> None:
        """Best-effort daemon-thread Telegram profit/loss alert (never blocks state lock)."""
        if bool(getattr(trade, "suppress_close_telegram", False)):
            return
        sym_u = str(getattr(trade, "symbol", "") or "").upper()
        if not sym_u or sym_u.startswith(("TEST", "MOCK", "DEMO", "SIM_")):
            return
        try:
            import threading

            payload = asdict(trade)
            payload["status"] = status
            payload["account_id"] = self.account_id
            payload["delayed_replay"] = bool(delayed_replay)

            def _send() -> None:
                try:
                    from agents.notifications.telegram_alerts import send_paper_trade_closed_alert

                    send_paper_trade_closed_alert(payload)
                except Exception as exc:
                    log.debug("Telegram close alert skipped for #%s: %s", payload.get("id"), exc)

            if os.getenv("PYTEST_CURRENT_TEST"):
                return
            threading.Thread(target=_send, name=f"tg-close-{trade.id}", daemon=True).start()
        except Exception as exc:
            log.debug("Telegram close alert dispatch skipped: %s", exc)

    @_with_state_lock
    def _save(self):
        """Persist paper trading state to DB runtime state atomically with local backup."""
        data = {
            "capital": self.capital,
            "initial_capital": self.initial_capital,
            "consecutive_losses": self._consecutive_losses,
            "last_trade_date": self._last_trade_date,
            "daily_pnl": self._daily_pnl,
            "cooldowns": self._cooldowns,
            "cooldown_until": self._cooldown_until,
            "equity_history": self.equity_history[-500:],  # Keep last 500 points
            "capital_events": self.capital_events[-200:],
            "trades": [asdict(t) for t in self.trades],
            "circuit_breaker_active": self._circuit_breaker_active,
            "circuit_breaker_reason": self._circuit_breaker_reason,
        }
        set_runtime_state(self._state_key, data)
        if self.log_file:
            try:
                from utils.atomic_io import atomic_write_json

                atomic_write_json(self.log_file, data, indent=2, default=str)
            except Exception as f_err:
                log.debug("Atomic file backup skipped: %s", f_err)

    @_with_state_lock
    def _load_from_payload(self, data: dict) -> None:
        self.capital = data.get("capital", self.initial_capital)
        self.initial_capital = data.get("initial_capital", self.initial_capital)
        self._consecutive_losses = data.get("consecutive_losses", 0)
        self._last_trade_date = data.get("last_trade_date", _today_ist())
        self._daily_pnl = data.get("daily_pnl", {})
        raw_cooldowns = data.get("cooldowns", {})
        raw_cooldown_until = data.get("cooldown_until", {})
        self._cooldowns = {}
        self._cooldown_until = {}
        self._cooldowns_expired_on_load = False
        self._circuit_breaker_active = bool(data.get("circuit_breaker_active", False))
        self._circuit_breaker_reason = str(data.get("circuit_breaker_reason", ""))
        self.equity_history = data.get("equity_history", [])
        raw_cap_events = data.get("capital_events", [])
        self.capital_events = list(raw_cap_events) if isinstance(raw_cap_events, list) else []
        self.trades = []
        self.open_trades = []

        for td in data.get("trades", []):
            # Handle older trade format without quantity
            if "quantity" not in td:
                td["quantity"] = 1.0
            if "initial_quantity" not in td:
                td["initial_quantity"] = td.get("quantity", 1.0)
            if "original_target" not in td:
                td["original_target"] = td.get("target", 0.0)
            if "target_multiplier" not in td:
                td["target_multiplier"] = 1.0
            td.setdefault("direction", "LONG")
            if not td.get("entry_time"):
                td["entry_time"] = datetime.now().isoformat()
            td.setdefault("entry_price", 0.0)
            td.setdefault("stop_loss", 0.0)
            td.setdefault("target", 0.0)
            if "partial_target" not in td:
                try:
                    td["partial_target"] = self._partial_target(
                        float(td.get("entry_price", 0.0)),
                        float(td.get("target", 0.0)),
                        str(td.get("direction", "LONG")),
                    )
                except Exception:
                    td["partial_target"] = 0.0
            td.setdefault("direction", "LONG")
            td.setdefault("entry_time", datetime.now().isoformat())
            td.setdefault("partial_taken", False)
            td.setdefault("partial_exit_price", 0.0)
            td.setdefault("partial_exit_time", "")
            td.setdefault("partial_closed_qty", 0.0)
            td.setdefault("realized_pnl", 0.0)
            td.setdefault("total_pnl", 0.0)
            # Multi-currency legacy hydration
            if "quote_currency" not in td:
                from agents.execution.currency import resolve_instrument_identity
                ac, qc, bc = resolve_instrument_identity(td.get("symbol", ""))
                td["asset_class"] = ac
                td["quote_currency"] = qc
                td["base_currency"] = bc
                td["fx_rate_entry"] = 1.0
                td["fx_rate_exit"] = 1.0
                td["fx_rate_source"] = "LEGACY_PRE_MIGRATION"
                td["fx_rate_timestamp"] = ""
                td["total_pnl_native"] = td.get("total_pnl", 0.0)
                td["pnl_native"] = td.get("pnl", 0.0)
                td["realized_pnl_native"] = td.get("realized_pnl", 0.0)
                td["fx_status"] = "LEGACY_UNCONVERTED" if qc != "INR" else "ACTIVE"
            else:
                td.setdefault("asset_class", "EQUITY")
                td.setdefault("quote_currency", "INR")
                td.setdefault("base_currency", "INR")
                td.setdefault("fx_rate_entry", 1.0)
                td.setdefault("fx_rate_exit", 1.0)
                td.setdefault("fx_rate_source", "CANONICAL")
                td.setdefault("fx_rate_timestamp", "")
                td.setdefault("total_pnl_native", td.get("total_pnl", 0.0))
                td.setdefault("pnl_native", td.get("pnl", 0.0))
                td.setdefault("realized_pnl_native", td.get("realized_pnl", 0.0))
                td.setdefault("fx_status", "ACTIVE")
            if not td.get("initial_stop_loss") and float(td.get("stop_raw") or 0.0) > 0.0:
                td["initial_stop_loss"] = float(td["stop_raw"])
            dq, reason = classify_legacy_trade(td)
            td["data_quality"] = dq
            td["exclusion_reason"] = reason
            from dataclasses import fields as _dc_fields
            _valid_trade_fields = {f.name for f in _dc_fields(PaperTrade)}
            td_clean = {k: v for k, v in td.items() if k in _valid_trade_fields}
            trade = PaperTrade(**td_clean)
            self.trades.append(trade)
            if trade.status == "OPEN":
                self.open_trades.append(trade)

        self._trade_counter = max((t.id for t in self.trades), default=0)

        norm_cd, norm_until, cd_expired = self._normalize_cooldowns(
            raw_cooldowns,
            raw_cooldown_until,
            last_trade_date=self._last_trade_date,
            trades=self.trades,
        )
        self._cooldowns = norm_cd
        self._cooldown_until = norm_until
        self._cooldowns_expired_on_load = cd_expired

        # Restore trailing SL tracking for any reloaded open trades
        for trade in self.open_trades:
            if self.trailing_manager.get_sl(trade.id) is None:
                self.trailing_manager.register(
                    trade_id=trade.id,
                    direction=trade.direction,
                    entry=trade.entry_price,
                    sl=trade.stop_loss,
                    atr=0.0,
                )

    @_with_state_lock
    def _load(self):
        """Load state from DB runtime state, with automatic legacy key migration and fail-loud DB safety."""
        try:
            data = get_runtime_state(self._state_key)
        except DatabaseStateError as dse:
            log.critical("Failed to load paper trading state due to database connectivity error: %s", dse)
            raise RuntimeError(f"Database error while loading paper trading state: {dse}") from dse

        if data is None:
            if self.log_file:
                legacy_key = f"paper_trading_state:{os.path.abspath(self.log_file)}"
                try:
                    legacy_data = get_runtime_state(legacy_key)
                except DatabaseStateError as dse:
                    log.critical("Failed to read legacy paper trading state due to DB error: %s", dse)
                    raise RuntimeError(f"Database error while reading legacy paper trading state: {dse}") from dse

                if isinstance(legacy_data, dict):
                    data = legacy_data
                    try:
                        set_runtime_state(self._state_key, data)
                        log.info("Migrated paper trading state to logical key: %s", self._state_key)
                    except Exception as m_err:
                        log.warning("Could not persist migrated state: %s", m_err)

        if isinstance(data, dict):
            try:
                self._load_from_payload(data)
                log.debug("Loaded %d trades from DB runtime state", len(self.trades))
                return
            except Exception as exc:
                log.error("Could not load DB paper trading state: %s", exc)
                raise RuntimeError(f"Corrupt paper trading state in database: {exc}") from exc

        if not self.log_file or not os.path.exists(self.log_file):
            return

        try:
            with open(self.log_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            self._load_from_payload(data)
            set_runtime_state(self._state_key, data)
            log.debug("Loaded %d trades from %s", len(self.trades), self.log_file)
        except (json.JSONDecodeError, TypeError) as err:
            log.error("Could not load trade history from %s: %s", self.log_file, err)

    @staticmethod
    def _build_trade_fingerprint_tuple(
        *,
        trade_id: Any,
        symbol: Any,
        direction: Any,
        status: Any,
        entry_price: Any,
        stop_loss: Any,
        target: Any,
        quantity: Any,
        partial_taken: Any,
        exit_price: Any,
        exit_time: Any,
        total_pnl: Any,
        last_checked_bar_ts: Any,
    ) -> tuple:
        return (
            int(trade_id or 0),
            str(symbol or ""),
            str(direction or "LONG"),
            str(status or "OPEN"),
            round(float(entry_price or 0.0), 6),
            round(float(stop_loss or 0.0), 6),
            round(float(target or 0.0), 6),
            round(float(1.0 if quantity is None else quantity), 6),
            bool(partial_taken),
            round(float(exit_price or 0.0), 6),
            str(exit_time or ""),
            round(float(total_pnl or 0.0), 4),
            str(last_checked_bar_ts or ""),
        )

    def _memory_state_fingerprint(self) -> tuple:
        trade_sigs = tuple(
            self._build_trade_fingerprint_tuple(
                trade_id=t.id,
                symbol=t.symbol,
                direction=t.direction,
                status=t.status,
                entry_price=t.entry_price,
                stop_loss=t.stop_loss,
                target=t.target,
                quantity=t.quantity,
                partial_taken=t.partial_taken,
                exit_price=t.exit_price,
                exit_time=t.exit_time,
                total_pnl=t.total_pnl,
                last_checked_bar_ts=t.last_checked_bar_ts,
            )
            for t in self.trades
        )
        trade_counter = max((int(t.id or 0) for t in self.trades), default=0)
        daily_pnl_sig = tuple(
            sorted((str(k), round(float(v or 0.0), 4)) for k, v in (self._daily_pnl or {}).items())
        )
        cooldowns_sig = tuple(
            sorted((self._normalize_symbol(str(k)), int(v or 0)) for k, v in (self._cooldowns or {}).items())
        )
        cooldown_until_sig = tuple(
            sorted((self._normalize_symbol(str(k)), str(v or "")) for k, v in (self._cooldown_until or {}).items())
        )
        return (
            len(self.trades),
            trade_counter,
            round(float(self.capital or 0.0), 4),
            round(float(self.initial_capital or 0.0), 4),
            int(self._consecutive_losses or 0),
            bool(self._circuit_breaker_active),
            str(self._circuit_breaker_reason or ""),
            daily_pnl_sig,
            cooldowns_sig,
            cooldown_until_sig,
            trade_sigs,
        )

    def _payload_state_fingerprint(self, data: dict) -> tuple | None:
        try:
            trades_raw = data.get("trades") or []
            if not isinstance(trades_raw, list):
                return None
            trade_sigs = []
            max_id = 0
            for td in trades_raw:
                if not isinstance(td, dict):
                    return None
                tid = int(td.get("id") or 0)
                if tid > max_id:
                    max_id = tid
                qty_val = td["quantity"] if "quantity" in td else 1.0
                trade_sigs.append(
                    self._build_trade_fingerprint_tuple(
                        trade_id=tid,
                        symbol=td.get("symbol"),
                        direction=td.get("direction") or "LONG",
                        status=td.get("status") or "OPEN",
                        entry_price=td.get("entry_price"),
                        stop_loss=td.get("stop_loss"),
                        target=td.get("target"),
                        quantity=qty_val,
                        partial_taken=td.get("partial_taken", False),
                        exit_price=td.get("exit_price"),
                        exit_time=td.get("exit_time"),
                        total_pnl=td.get("total_pnl"),
                        last_checked_bar_ts=td.get("last_checked_bar_ts"),
                    )
                )
            cap = data.get("capital", self.initial_capital)
            init_cap = data.get("initial_capital", self.initial_capital)
            raw_daily = data.get("daily_pnl") or {}
            raw_cooldowns = data.get("cooldowns") or {}
            raw_cooldown_until = data.get("cooldown_until") or {}
            norm_cd, norm_until, _ = self._normalize_cooldowns(
                raw_cooldowns,
                raw_cooldown_until,
                last_trade_date=data.get("last_trade_date"),
            )
            return (
                len(trades_raw),
                max_id,
                round(float(self.initial_capital if cap is None else cap), 4),
                round(float(self.initial_capital if init_cap is None else init_cap), 4),
                int(data.get("consecutive_losses") or 0),
                bool(data.get("circuit_breaker_active", False)),
                str(data.get("circuit_breaker_reason") or ""),
                tuple(sorted((str(k), round(float(v or 0.0), 4)) for k, v in raw_daily.items())),
                tuple(sorted(norm_cd.items())),
                tuple(sorted(norm_until.items())),
                tuple(trade_sigs),
            )
        except (TypeError, ValueError):
            return None

    def _snapshot_mutable_state(self) -> dict[str, Any]:
        return {
            "capital": self.capital,
            "initial_capital": self.initial_capital,
            "consecutive_losses": self._consecutive_losses,
            "last_trade_date": self._last_trade_date,
            "daily_pnl": dict(self._daily_pnl),
            "cooldowns": dict(self._cooldowns),
            "cooldown_until": dict(self._cooldown_until),
            "circuit_breaker_active": self._circuit_breaker_active,
            "circuit_breaker_reason": self._circuit_breaker_reason,
            "equity_history": list(self.equity_history),
            "trades": list(self.trades),
            "open_trades": list(self.open_trades),
            "trade_counter": self._trade_counter,
            "trailing_states": dict(getattr(self.trailing_manager, "_states", {})),
        }

    def _restore_mutable_state(self, snap: dict[str, Any]) -> None:
        self.capital = snap["capital"]
        self.initial_capital = snap["initial_capital"]
        self._consecutive_losses = snap["consecutive_losses"]
        self._last_trade_date = snap["last_trade_date"]
        self._daily_pnl = snap["daily_pnl"]
        self._cooldowns = snap["cooldowns"]
        self._cooldown_until = snap["cooldown_until"]
        self._circuit_breaker_active = snap["circuit_breaker_active"]
        self._circuit_breaker_reason = snap["circuit_breaker_reason"]
        self.equity_history = snap["equity_history"]
        self.trades = snap["trades"]
        self.open_trades = snap["open_trades"]
        self._trade_counter = snap["trade_counter"]
        if hasattr(self.trailing_manager, "_states"):
            self.trailing_manager._states = snap["trailing_states"]

    @_with_state_lock
    def sync_from_db(self, *, min_interval_sec: float = 5.0) -> bool:
        """Thread-safely reload state from DB runtime_state if another worker updated it."""
        now_mono = time.monotonic()
        last_sync = getattr(self, "_last_db_sync_mono", None)
        if min_interval_sec > 0 and last_sync is not None and (now_mono - last_sync) < min_interval_sec:
            return False

        try:
            data = get_runtime_state(self._state_key)
        except DatabaseStateError as dse:
            log.warning(
                "sync_from_db failed for key=%s due to DB error (keeping live state): %s",
                self._state_key,
                dse,
            )
            return False
        except Exception as exc:
            log.warning(
                "sync_from_db unexpected read error for key=%s (keeping live state): %s",
                self._state_key,
                exc,
            )
            return False

        self._last_db_sync_mono = time.monotonic()

        if not isinstance(data, dict) or ("trades" not in data and "capital" not in data):
            return False

        incoming_fp = self._payload_state_fingerprint(data)
        if incoming_fp is None:
            log.warning("sync_from_db ignored malformed payload for key=%s", self._state_key)
            return False

        if self._memory_state_fingerprint() == incoming_fp:
            return False

        snapshot = self._snapshot_mutable_state()
        try:
            self._load_from_payload(data)
        except Exception as exc:
            self._restore_mutable_state(snapshot)
            log.error(
                "sync_from_db failed to apply payload for key=%s (restored live state): %s",
                self._state_key,
                exc,
            )
            return False

        log.info(
            "Synced PaperTradingEngine from DB key=%s: %d trades (%d open), capital=%.2f",
            self._state_key,
            len(self.trades),
            len(self.open_trades),
            self.capital,
        )
        return True
