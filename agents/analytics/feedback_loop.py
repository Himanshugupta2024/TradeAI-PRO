"""
Self-Learning Feedback Loop for TradeAI PRO.

Architecture
───────────
1. TradeOutcomeLogger  — writes one row per closed trade to `trade_outcomes_pg`
   table in PostgreSQL (persistent across Render restarts).
2. FeedbackAnalyser    — every N trades, queries the table and computes:
     - Win rate by signal_type    (RSI / MACD / BREAKOUT / EMA_CROSS / DIVERGENCE / OTHER)
     - Win rate by market_regime  (TRENDING / RANGING / HIGH_VOLATILITY)
     - Optimal RSI zone           (< 30 / 30-50 / 50-70 / > 70)
     - Volume impact              (above_avg vs below_avg)
3. WeightAdapter       — updates `config/learned_weights.json` based on above analysis.
   The signal_generator reads this file at startup (or every N minutes) to re-weight
   individual signal components without code changes.

Statistical Integrity:
- Only genuine PAPER_FORWARD trades are eligible for learning.
- Synthetic / mock / test trades are strictly quarantined.
- Trades with missing metadata are marked LEGACY_INCOMPLETE and excluded from learning.
- Sample < 100 trades is constrained to conservative bounds [0.75, 1.25].
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from utils.atomic_io import atomic_write_json
from typing import Optional, Any, Union
from config.settings import PAPER_TRADING_UNLOCK_MIN_TRADES

log = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))

# ── Paths & Runtime State Keys ────────────────────────────────────────────────
_WEIGHTS_PATH = Path("config/learned_weights.json")
_CRYPTO_WEIGHTS_PATH = Path("config/learned_weights_crypto.json")
CRYPTO_WEIGHTS_STATE_KEY = "learned_weights_crypto:v1"
MARKET_WEIGHTS_STORES: dict[str, tuple[str, Path]] = {
    "CRYPTO": (CRYPTO_WEIGHTS_STATE_KEY, _CRYPTO_WEIGHTS_PATH),
    "FOREX": ("learned_weights_forex:v1", Path("config/learned_weights_forex.json")),
    "COMMODITY": ("learned_weights_commodity:v1", Path("config/learned_weights_commodity.json")),
    "FNO": ("learned_weights_fno:v1", Path("config/learned_weights_fno.json")),
    "INDEX_MOVERS": ("learned_weights_index:v1", Path("config/learned_weights_index.json")),
    "ORDERBLOCK": ("learned_weights:v1", _WEIGHTS_PATH),
}
WEIGHT_HISTORY_STATE_KEY = "learning_weight_history:v1"
MAX_WEIGHT_HISTORY_ROWS = 50
INGEST_HEALTH_STATE_KEY = "learning_ingest_health:v1"
_INSIGHTS_CACHE_LOCK = threading.Lock()
_INSIGHTS_CACHE: dict[str, Any] = {"fetched_at": 0.0, "data": None}
_INSIGHTS_CACHE_TTL_SEC = 120.0

# ── Feedback trigger: analyse after every N closed trades ─────────────────────
ANALYSE_EVERY_N_TRADES = int(os.getenv("ANALYSE_EVERY_N_TRADES", str(PAPER_TRADING_UNLOCK_MIN_TRADES)))

# ── Learning stability knobs ───────────────────────────────────────────────────
RECENCY_HALF_LIFE_TRADES = 120
WEIGHT_PRIOR_STRENGTH = 12.0
WEIGHT_MIN_SAMPLE_TRADES = 5
WEIGHT_MAX_STEP_PER_UPDATE = 0.15

# ── Default signal weights (match signal_generator.py component labels) ───────
DEFAULT_WEIGHTS: dict[str, float] = {
    "RSI_BOUNCE":    1.0,   # RSI oversold/overbought bounce
    "MACD_CROSS":    1.0,   # MACD histogram crossover
    "BREAKOUT":      1.0,   # Price breakout from consolidation
    "EMA_CROSS":     1.0,   # EMA 20/50 crossover
    "DIVERGENCE":    1.0,   # RSI divergence (bullish / bearish)
    "VOLUME_SPIKE":  1.0,   # Above-average volume
    "COMBINED":      1.0,   # Multiple signals in agreement
}

# ── 2D Regime Prior Weights (Multi-Regime Baseline Matrix) ─────────────────────
DEFAULT_REGIME_WEIGHTS_2D: dict[str, dict[str, float]] = {
    "TRENDING": {
        "BREAKOUT":     1.30,
        "EMA_CROSS":    1.20,
        "MACD_CROSS":   1.15,
        "RSI_BOUNCE":   0.85,
        "DIVERGENCE":   1.10,
        "VOLUME_SPIKE": 1.20,
        "COMBINED":     1.10,
    },
    "RANGING": {
        "BREAKOUT":     0.70,
        "EMA_CROSS":    0.75,
        "MACD_CROSS":   0.80,
        "RSI_BOUNCE":   1.30,
        "DIVERGENCE":   1.20,
        "VOLUME_SPIKE": 0.90,
        "COMBINED":     1.00,
    },
    "HIGH_VOLATILITY": {
        "BREAKOUT":     0.90,
        "EMA_CROSS":    0.85,
        "MACD_CROSS":   1.05,
        "RSI_BOUNCE":   1.15,
        "DIVERGENCE":   1.15,
        "VOLUME_SPIKE": 1.15,
        "COMBINED":     1.05,
    },
    "CHOPPY": {
        "BREAKOUT":     0.60,
        "EMA_CROSS":    0.70,
        "MACD_CROSS":   0.75,
        "RSI_BOUNCE":   1.25,
        "DIVERGENCE":   1.15,
        "VOLUME_SPIKE": 0.85,
        "COMBINED":     0.95,
    },
    "UNKNOWN": {k: 1.0 for k in DEFAULT_WEIGHTS},
}


def get_ist_session_phase(dt: Optional[Union[datetime, str]] = None) -> str:
    """
    Map a timestamp to its IST Market Session Phase.
      - OPENING_MOMENTUM:  09:15 – 10:15 IST (Opening institutional volatility/expansion)
      - MORNING_EXPANSION: 10:15 – 11:30 IST (Initial trend continuation)
      - MIDDAY_CHOP:       11:30 – 13:30 IST (Low-volume midday lull, high fakeout rate)
      - AFTERNOON_SETUP:   13:30 – 14:15 IST (European open alignment & pre-closing setup)
      - CLOSING_TREND:     14:15 – 15:30 IST (Square-off & institutional closing momentum)
      - OFF_HOURS:         Outside 09:15–15:30 IST
    """
    if dt is None:
        parsed_dt = datetime.now(tz=_IST)
    elif isinstance(dt, datetime):
        if dt.tzinfo is None:
            parsed_dt = dt.replace(tzinfo=_IST)
        else:
            parsed_dt = dt.astimezone(_IST)
    elif isinstance(dt, str):
        clean_str = dt.strip().replace("Z", "+00:00")
        try:
            parsed_dt = datetime.fromisoformat(clean_str)
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=_IST)
            else:
                parsed_dt = parsed_dt.astimezone(_IST)
        except Exception:
            return "OFF_HOURS"
    else:
        return "OFF_HOURS"

    minutes = parsed_dt.hour * 60 + parsed_dt.minute
    if 555 <= minutes < 615:
        return "OPENING_MOMENTUM"
    elif 615 <= minutes < 690:
        return "MORNING_EXPANSION"
    elif 690 <= minutes < 810:
        return "MIDDAY_CHOP"
    elif 810 <= minutes < 855:
        return "AFTERNOON_SETUP"
    elif 855 <= minutes <= 930:
        return "CLOSING_TREND"
    else:
        return "OFF_HOURS"



MARKET_BUCKETS: tuple[str, ...] = (
    "ORDERBLOCK",
    "FNO",
    "CRYPTO",
    "FOREX",
    "COMMODITY",
    "INDEX_MOVERS",
)
MARKET_BUCKET_LABELS: dict[str, str] = {
    "ORDERBLOCK": "OrderBlock (SMC)",
    "FNO": "F&O Desk (OI)",
    "CRYPTO": "Crypto",
    "FOREX": "Forex",
    "COMMODITY": "Commodities (Global)",
    "INDEX_MOVERS": "Index Movers",
}
_COMMODITY_ROOTS = ("GC=F", "SI=F", "CL=F", "BZ=F", "NG=F", "HG=F", "GOLD", "SILVER", "CRUDEOIL", "BRENT", "NATURALGAS", "COPPER", "MCX")
_INDEX_ROOTS = ("^NSEI", "^NSEBANK", "^BSESN", "NIFTY50", "BANKNIFTY_IDX", "SENSEX")


def classify_market_bucket(
    *,
    asset_class: Optional[str] = None,
    symbol: str = "",
    signal_type: str = "",
) -> str:
    """Map any trade/alert metadata into one of the 6 canonical market terminal buckets."""
    ac = str(asset_class or "").strip().upper()
    sym = str(symbol or "").strip().upper()
    sig = str(signal_type or "").strip().upper()

    if ac in MARKET_BUCKETS:
        return ac
    if ac in ("SMC", "OB", "OB_SETUP", "ORDER_BLOCK"):
        return "ORDERBLOCK"
    if ac in ("FUTURES", "NSE_FUTURES", "INDEX_FUTURES", "OPTIONS", "F&O"):
        return "FNO"
    if ac in ("CRYPTO_SPOT", "CRYPTO_PERP"):
        return "CRYPTO"
    if ac in ("FX", "CURRENCY"):
        return "FOREX"
    if ac in ("MCX", "COMMODITIES", "METAL", "ENERGY"):
        return "COMMODITY"
    if ac in ("INDEX", "INDICES", "NSE_INDEX"):
        return "INDEX_MOVERS"

    if sym.endswith("USDT") or sym.endswith("FDUSD") or "/USDT" in sym:
        return "CRYPTO"
    if sym.endswith("=X") or (len(sym) == 7 and sym[3] in ("/", "_") and sym.replace("/", "").replace("_", "").isalpha()):
        return "FOREX"
    if any(k in sym for k in _COMMODITY_ROOTS):
        return "COMMODITY"
    if sym.endswith("FUT") or sym.endswith("OPT") or any(k in sig for k in ("FNO", "OPTION", "FUTURE")):
        return "FNO"
    if sym in _INDEX_ROOTS or "INDEX_MOVER" in sig:
        return "INDEX_MOVERS"
    if "OB" in sig or "ORDERBLOCK" in sig or "SMC" in sig:
        return "ORDERBLOCK"
    if ac in ("EQUITY", "NSE", "NSE_EQUITY"):
        return "ORDERBLOCK"
    return "ORDERBLOCK"


def _infer_asset_class(symbol: str, signal_type: str = "") -> str:
    sym = str(symbol or "").strip().upper()
    sig = str(signal_type or "").strip().upper()
    if sym.endswith("USDT") or "/USDT" in sym or sym.endswith("FDUSD"):
        return "CRYPTO"
    if sym.endswith("=X") or (len(sym) == 7 and sym[3] in ("/", "_") and sym.replace("/", "").replace("_", "").isalpha()):
        return "FOREX"
    if any(k in sym for k in _COMMODITY_ROOTS):
        return "COMMODITY"
    if sym.endswith("FUT") or sym.endswith("OPT") or any(k in sig for k in ("FNO", "OPTION", "FUTURE")):
        return "FNO"
    if sym in _INDEX_ROOTS or "INDEX_MOVER" in sig:
        return "INDEX_MOVERS"
    if "OB" in sig or "ORDERBLOCK" in sig or "SMC" in sig:
        return "ORDERBLOCK"
    return "EQUITY"


def _get_pg_session():
    """Return a new SQLAlchemy session bound to the main database engine."""
    from db.connection import SessionLocal
    return SessionLocal()


def _is_using_postgres() -> bool:
    """Check if the database is PostgreSQL (vs. local SQLite dev)."""
    from config.settings import DATABASE_URL
    url = DATABASE_URL or ""
    return "postgres" in url.lower()


def _parse_ts_ist(val: Optional[str]) -> Optional[datetime]:
    """Parse an ISO timestamp into an IST-aware datetime, or None if unparseable."""
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_IST)
        return dt.astimezone(_IST)
    except ValueError:
        return None


def _norm_ts_cmp(val: Optional[str]) -> Optional[str]:
    """Normalize ISO timestamps to UTC isoformat for cross-timezone equality checks."""
    if not val:
        return None
    dt = _parse_ts_ist(val)
    if dt is not None:
        return dt.astimezone(timezone.utc).isoformat()
    return str(val).strip() or None


def _compact_ts_tag(val: Optional[str]) -> str:
    """Format a timestamp string into a compact YYYYMMDDTHHMMSS tag for trade IDs."""
    dt = _parse_ts_ist(val)
    if dt is not None:
        return dt.strftime("%Y%m%dT%H%M%S")
    raw = str(val or "").strip()
    if raw:
        return re.sub(r"[^A-Za-z0-9]", "", raw)[:15] or "notime"
    return "notime"


def build_canonical_paper_trade_id(
    *,
    trade_pk: Any,
    symbol: str,
    direction: str,
    entry_time: Optional[str] = None,
    entry_price: float = 0.0,
    account_id: str = "default",
) -> str:
    """Build a deterministic, epoch-unique TradeOutcome.trade_id (<= 128 chars)."""
    acct = str(account_id or "default").strip().lower()
    sym = str(symbol or "").strip().upper()
    dir_norm = str(direction or "").strip().upper()
    entry_str = str(entry_time or "").strip()
    ts_part = _compact_ts_tag(entry_str)

    fingerprint_raw = (
        f"{acct}|{trade_pk}|{sym}|{dir_norm}|{entry_str}|{float(entry_price or 0.0):.6f}"
    )
    digest = hashlib.sha1(fingerprint_raw.encode("utf-8")).hexdigest()[:10]
    acct_prefix = f"{acct[:12]}-" if acct and acct != "default" else ""
    return f"pt-{acct_prefix}{trade_pk}-{ts_part}-{digest}"[:128]


def _same_date_and_prices(
    existing: Any,
    *,
    entry_price: float,
    exit_price: float,
    closed_at: str,
) -> bool:
    """Return True if existing row shares the same closed date and entry/exit prices."""
    ex_date = str(getattr(existing, "closed_at", "") or "")[:10]
    in_date = str(closed_at or "")[:10]
    if ex_date and in_date and ex_date != in_date:
        return False
    return (
        abs(float(getattr(existing, "entry_price", 0.0) or 0.0) - float(entry_price or 0.0)) <= 1e-4
        and abs(float(getattr(existing, "exit_price", 0.0) or 0.0) - float(exit_price or 0.0)) <= 1e-4
    )


def _same_trade_identity(
    existing: Any,
    *,
    symbol: str,
    direction: str,
    entry_time: Optional[str],
    exit_time: Optional[str],
    entry_price: float,
    exit_price: float,
    closed_at: str,
) -> bool:
    """Return True if an existing TradeOutcome row represents the same closed trade."""
    ex_sym = str(getattr(existing, "symbol", "") or "").strip().upper()
    in_sym = str(symbol or "").strip().upper()
    if ex_sym != in_sym:
        return False

    ex_dir = str(getattr(existing, "direction", "") or "").strip().upper()
    in_dir = str(direction or "").strip().upper()
    if ex_dir and in_dir and ex_dir != in_dir:
        return False

    ex_entry_t = _norm_ts_cmp(getattr(existing, "entry_time", None))
    in_entry_t = _norm_ts_cmp(entry_time)
    ex_exit_t = _norm_ts_cmp(getattr(existing, "exit_time", None))
    in_exit_t = _norm_ts_cmp(exit_time)

    if ex_entry_t and in_entry_t and ex_entry_t != in_entry_t:
        return False
    if ex_exit_t and in_exit_t and ex_exit_t != in_exit_t:
        return False

    if bool(ex_entry_t) != bool(in_entry_t):
        if ex_exit_t and in_exit_t:
            return True
        only_entry_dt = _parse_ts_ist(getattr(existing, "entry_time", None) or entry_time)
        ref_date = str(closed_at or "")[:10] if ex_entry_t else str(getattr(existing, "closed_at", "") or "")[:10]
        if only_entry_dt is not None and ref_date and only_entry_dt.date().isoformat() != ref_date:
            return False
        return _same_date_and_prices(
            existing, entry_price=entry_price, exit_price=exit_price, closed_at=closed_at
        )

    if not (ex_entry_t and in_entry_t) and not (ex_exit_t and in_exit_t):
        return _same_date_and_prices(
            existing, entry_price=entry_price, exit_price=exit_price, closed_at=closed_at
        )

    return True


def _disambiguate_trade_id(
    base_trade_id: str,
    *,
    symbol: str,
    direction: str,
    entry_time: Optional[str],
    exit_time: Optional[str],
    entry_price: float,
    exit_price: float,
    closed_at: str,
) -> str:
    """Create a deterministic, <= 128-char disambiguated trade_id on epoch collision."""
    ts_tag = _compact_ts_tag(entry_time or exit_time or closed_at)
    payload = (
        f"{base_trade_id}|{str(symbol or '').strip().upper()}|{str(direction or '').strip().upper()}|"
        f"{str(entry_time or '').strip()}|{str(exit_time or '').strip()}|"
        f"{float(entry_price or 0.0):.6f}|{float(exit_price or 0.0):.6f}"
    )
    if not entry_time and not exit_time:
        payload += f"|{str(closed_at or '')[:10]}"

    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:10]
    suffix = f"-{ts_tag}-{digest}"
    max_base = max(1, 128 - len(suffix))
    return f"{base_trade_id[:max_base]}{suffix}"


def _resolve_trade_id_for_insert(
    session: Any,
    outcome_cls: Any,
    trade_id: Optional[str],
    *,
    symbol: str,
    direction: str,
    entry_time: Optional[str],
    exit_time: Optional[str],
    entry_price: float,
    exit_price: float,
    closed_at: str,
) -> tuple[Optional[str], Optional[int]]:
    """Return (resolved_trade_id, existing_duplicate_id) handling epoch collisions."""
    if not trade_id:
        return trade_id, None

    identity_kwargs = dict(
        symbol=symbol,
        direction=direction,
        entry_time=entry_time,
        exit_time=exit_time,
        entry_price=entry_price,
        exit_price=exit_price,
        closed_at=closed_at,
    )
    existing = session.query(outcome_cls).filter(outcome_cls.trade_id == trade_id).first()
    if not existing:
        return trade_id, None

    if _same_trade_identity(existing, **identity_kwargs):
        log.debug("Outcome for trade_id=%s already exists (id=%s) — skipping duplicate", trade_id, existing.id)
        return None, existing.id

    candidate_id = _disambiguate_trade_id(trade_id, **identity_kwargs)
    log.warning(
        "trade_id epoch collision for %s (existing id=%s %s entry=%s vs incoming %s entry=%s) — disambiguating to %s",
        trade_id,
        existing.id,
        existing.symbol,
        existing.entry_time,
        symbol,
        entry_time,
        candidate_id,
    )
    candidates = [candidate_id] + [
        f"{candidate_id[:128 - len(f'-e{i}')]}-e{i}" for i in range(2, 16)
    ]
    for cand in candidates:
        row = session.query(outcome_cls).filter(outcome_cls.trade_id == cand).first()
        if row is None:
            return cand, None
        if _same_trade_identity(row, **identity_kwargs):
            log.debug("Outcome for disambiguated trade_id=%s already exists (id=%s) — skipping duplicate", cand, row.id)
            return None, row.id
    return candidates[-1], None


# ─────────────────────────────────────────────────────────────────────────────
# TradeOutcomeLogger  — called by paper_trading._close_trade()
# ─────────────────────────────────────────────────────────────────────────────

class TradeOutcomeLogger:
    """
    Logs each closed paper trade to the `trade_outcomes_pg` PostgreSQL table.
    Ensures strict idempotency via unique trade_id.
    """

    def __init__(self):
        self._trade_count = self._get_logged_count()
        log.info("TradeOutcomeLogger ready — %d genuine outcomes logged", self._trade_count)

    def _get_logged_count(self) -> int:
        try:
            session = _get_pg_session()
            try:
                from db.models import TradeOutcome
                count = session.query(TradeOutcome).filter(
                    TradeOutcome.environment == "PAPER_FORWARD",
                    ~TradeOutcome.symbol.like("TEST%"),
                    ~TradeOutcome.symbol.like("MOCK%"),
                    ~TradeOutcome.symbol.like("DEMO%"),
                    ~TradeOutcome.symbol.like("SIM_%"),
                ).count()
                return count
            finally:
                session.close()
        except Exception:
            return 0

    def log_closed_trade(
        self,
        *,
        symbol: str,
        direction: str,
        signal_type: str = "COMBINED",
        regime: str = "UNKNOWN",
        rsi_at_entry: Optional[float] = None,
        volume_above_avg: bool = False,
        entry_price: float,
        exit_price: float,
        pnl_pct: float,
        exit_reason: str = "",
        confidence: float = 0.0,
        trade_id: Optional[str] = None,
        asset_class: Optional[str] = None,
        entry_time: Optional[str] = None,
        exit_time: Optional[str] = None,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        pnl: Optional[float] = None,
        quantity: Optional[float] = None,
        environment: str = "PAPER_FORWARD",
        mfe_r: Optional[float] = None,
        mae_r: Optional[float] = None,
        p_calibrated: Optional[float] = None,
        p_source: Optional[str] = None,
    ) -> Optional[int]:
        """
        Log one closed trade outcome to PostgreSQL trade_outcomes_pg table.
        Returns outcome id or None if skipped/quarantined.
        """
        result = "WIN" if pnl_pct > 0 else "LOSS"
        closed_at = datetime.now(tz=_IST).isoformat()

        # Normalise signal_type
        signal_type = _normalise_signal_type(signal_type)

        # Calibrated probability provenance. Only a value inside (0, 1] is a
        # probability; 0-100 percentages are converted, anything else is dropped
        # rather than clipped, so a garbage value cannot look like a real one.
        prob: Optional[float] = None
        prob_source: Optional[str] = (p_source or "").strip() or None
        if p_calibrated is not None:
            try:
                candidate: Optional[float] = float(p_calibrated)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and 1.0 < candidate <= 100.0:
                candidate = candidate / 100.0
            if candidate is not None and 0.0 < candidate <= 1.0:
                prob = candidate
                prob_source = prob_source or "unspecified"
            else:
                prob = None
                prob_source = f"{prob_source or 'unspecified'}_rejected"

        # Quarantine test / mock / demo trades from adaptive learning
        sym_upper = (symbol or "").upper()
        if sym_upper.startswith(("TEST", "MOCK", "DEMO", "SIM_")):
            log.debug("Quarantined test trade %s from production trade_outcomes", symbol)
            return None

        # Detect missing critical metadata or compromised historical stop/target geometry
        if regime in ("UNKNOWN", "", None) or confidence <= 0.0:
            environment = "LEGACY_INCOMPLETE"
            log.warning("Trade %s has incomplete metadata (regime=%s, conf=%.1f) -> marked %s",
                        symbol, regime, confidence, environment)
        elif stop_loss is not None and entry_price > 0 and stop_loss > 0:
            d_u = str(direction or "").upper()
            risk_g = abs(entry_price - stop_loss)
            reward_g = abs((target or entry_price) - entry_price)
            bad_outlier = (target is not None and target > 0 and risk_g > 0 and (reward_g / risk_g) > 10.0)
            crossed_tp = (target is not None and target > 0 and ((d_u in ("LONG", "BUY") and stop_loss >= target) or (d_u in ("SHORT", "SELL") and stop_loss <= target)))
            if bad_outlier or crossed_tp:
                environment = "LEGACY_INCOMPLETE"
                log.warning("Trade %s has compromised stop/target geometry -> marked %s", symbol, environment)

        # Auto-detect asset class if not provided (supports all 6 market terminals)
        if not asset_class:
            asset_class = _infer_asset_class(symbol, signal_type)
        else:
            ac_u = str(asset_class).strip().upper()
            asset_class = classify_market_bucket(asset_class=ac_u, symbol=symbol, signal_type=signal_type) if ac_u not in ("EQUITY",) else "EQUITY"

        try:
            from db.models import TradeOutcome
            session = _get_pg_session()
            resolved_trade_id = trade_id
            try:
                resolved_trade_id, dup_id = _resolve_trade_id_for_insert(
                    session,
                    TradeOutcome,
                    trade_id,
                    symbol=symbol,
                    direction=direction,
                    entry_time=entry_time,
                    exit_time=exit_time,
                    entry_price=entry_price,
                    exit_price=exit_price,
                    closed_at=closed_at,
                )
                if dup_id is not None:
                    return dup_id

                prob_source_db = prob_source[:64] if prob_source else None
                outcome = TradeOutcome(
                    trade_id=(resolved_trade_id[:128] if resolved_trade_id else None),
                    symbol=(symbol or "")[:30],
                    direction=(direction or "")[:10],
                    signal_type=(signal_type or "COMBINED")[:30],
                    regime=(regime or "UNKNOWN")[:30],
                    rsi_at_entry=rsi_at_entry,
                    volume_above_avg=int(volume_above_avg),
                    entry_price=entry_price,
                    exit_price=exit_price,
                    pnl_pct=pnl_pct,
                    result=(result or "")[:10],
                    closed_at=(closed_at or "")[:64],
                    confidence=confidence,
                    exit_reason=(exit_reason or "")[:30],
                    asset_class=(asset_class[:20] if asset_class else None),
                    environment=(environment or "PAPER_FORWARD")[:30],
                    entry_time=(entry_time[:64] if entry_time else None),
                    exit_time=(exit_time[:64] if exit_time else None),
                    stop_loss=stop_loss,
                    target=target,
                    pnl=pnl,
                    quantity=quantity,
                    p_calibrated=prob,
                    p_source=prob_source_db,
                )
                session.add(outcome)
                session.commit()
                out_id = outcome.id

                if environment == "PAPER_FORWARD":
                    self._trade_count += 1
                    log.info(
                        "📝 Feedback logged (PG #%d): %s %s %s | %s | RSI=%.1f | %.2f%% | %s",
                        out_id, result, direction, symbol,
                        signal_type, rsi_at_entry or 0.0, pnl_pct, regime,
                    )

                    # Auto-trigger analysis every N genuine trades
                    if self._trade_count >= ANALYSE_EVERY_N_TRADES and (self._trade_count % ANALYSE_EVERY_N_TRADES == 0):
                        log.info(
                            "🧠 %d trades logged — running learning analysis...",
                            self._trade_count,
                        )
                        analyser = FeedbackAnalyser()
                        insights = analyser.run()
                        adapter = WeightAdapter()
                        adapter.update_weights(insights)

                    # Isolated per-market weight adaptation (all 6 canonical buckets; never mix markets)
                    m_bucket = classify_market_bucket(
                        asset_class=asset_class,
                        symbol=symbol,
                        signal_type=signal_type,
                    )
                    if m_bucket != "ORDERBLOCK":
                        try:
                            m_analyser = FeedbackAnalyser()
                            m_insights = m_analyser.run(asset_class=m_bucket)
                            m_total = int(m_insights.get("overall", {}).get("total_trades", 0) or 0)
                            if m_total >= ANALYSE_EVERY_N_TRADES and (m_total % ANALYSE_EVERY_N_TRADES == 0):
                                WeightAdapter().update_market_weights(m_bucket, m_insights)
                        except Exception as m_exc:
                            log.debug("Per-market %s weight update skipped: %s", m_bucket, m_exc)
                else:
                    log.info("📝 Logged %s outcome #%d for %s (excluded from active learning)",
                             environment, out_id, symbol)

                return out_id

            except Exception as exc:
                session.rollback()
                if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
                    log.debug("Duplicate outcome insert ignored for trade_id=%s", resolved_trade_id)
                else:
                    log.error("TradeOutcomeLogger.log_closed_trade failed: %s", exc)
                    _record_ingest_health(last_error=str(exc), symbol=symbol)
                return None
            finally:
                session.close()

        except Exception as exc:
            log.error("TradeOutcomeLogger.log_closed_trade failed: %s", exc)
            _record_ingest_health(last_error=str(exc), symbol=symbol)
            return None


# ─────────────────────────────────────────────────────────────────────────────
# FeedbackAnalyser  — queries ONLY PAPER_FORWARD outcomes
# ─────────────────────────────────────────────────────────────────────────────

class FeedbackAnalyser:
    """
    Queries trade_outcomes_pg and returns structured insights.
    Exclusively evaluates genuine 'PAPER_FORWARD' records.
    """

    def run(self, lookback: int = 500, asset_class: Optional[str] = None) -> dict:
        """
        Run analysis on the last `lookback` trades from PostgreSQL.
        Exclusively evaluates genuine 'PAPER_FORWARD' records.
        Optional `asset_class` filters to a single market bucket so markets never mix.
        """
        try:
            from db.models import TradeOutcome
            session = _get_pg_session()
            try:
                # Query ONLY PAPER_FORWARD records (excludes LEGACY_INCOMPLETE and TEST)
                q = session.query(TradeOutcome).filter(
                    TradeOutcome.environment == "PAPER_FORWARD",
                    ~TradeOutcome.symbol.like("TEST%"),
                    ~TradeOutcome.symbol.like("MOCK%"),
                    ~TradeOutcome.symbol.like("DEMO%"),
                    ~TradeOutcome.symbol.like("SIM_%"),
                )
                if asset_class:
                    q = q.filter(TradeOutcome.asset_class == str(asset_class).strip().upper())
                rows = q.order_by(TradeOutcome.id.desc()).limit(lookback).all()

                if not rows:
                    return _empty_insights()

                trades = []
                for r in rows:
                    entry_t = getattr(r, "entry_time", None)
                    close_t = getattr(r, "closed_at", None)
                    session_p = get_ist_session_phase(entry_t or close_t)
                    trades.append({
                        "signal_type": r.signal_type,
                        "regime": r.regime,
                        "rsi_at_entry": r.rsi_at_entry,
                        "volume_above_avg": r.volume_above_avg,
                        "pnl_pct": r.pnl_pct,
                        "result": r.result,
                        "confidence": r.confidence,
                        "entry_time": entry_t,
                        "closed_at": close_t,
                        "session_phase": session_p,
                    })
            finally:
                session.close()

            _attach_recency_weights(trades, half_life=RECENCY_HALF_LIFE_TRADES)

            # ── 1. Signal type win rates ──────────────────────────────────────
            signal_stats = _group_win_rate(trades, "signal_type")

            # ── 2. Regime win rates ───────────────────────────────────────────
            regime_stats = _group_win_rate(trades, "regime")

            # ── 2b. Session phase win rates (IST Market Phase) ────────────────
            session_phase_stats = _group_win_rate(trades, "session_phase")

            # ── 2c. 2D Regime × Signal Type Matrix Stats ─────────────────────
            regime_matrix_stats: dict[str, dict[str, dict]] = {}
            for r_key in ["TRENDING", "RANGING", "HIGH_VOLATILITY", "CHOPPY", "UNKNOWN"]:
                regime_matrix_stats[r_key] = {}
                for sig_key in DEFAULT_WEIGHTS:
                    sub = [
                        t for t in trades
                        if str(t.get("regime", "")).upper() == r_key
                        and str(t.get("signal_type", "")).upper() == sig_key
                    ]
                    regime_matrix_stats[r_key][sig_key] = _stats_block(sub)

            # ── 3. RSI zone win rates ─────────────────────────────────────────
            rsi_zone_stats = _rsi_zone_analysis(trades)

            # ── 4. Volume impact ──────────────────────────────────────────────
            vol_above = [t for t in trades if t.get("volume_above_avg") == 1]
            vol_below = [t for t in trades if t.get("volume_above_avg") == 0]
            volume_stats = {
                "above_avg": _stats_block(vol_above),
                "below_avg": _stats_block(vol_below),
            }

            # ── 4b. Confidence calibration ───────────────────────────────────
            conf_band_stats = _confidence_band_analysis(trades)
            conf_calibration = _confidence_calibration_summary(conf_band_stats)

            # ── 5. Overall & Mathematical Expectancy (EV) ─────────────────────
            wins = [t for t in trades if t["result"] == "WIN"]
            total = len(trades)
            total_weight = sum(float(t.get("_w", 1.0)) for t in trades)
            weighted_wins = sum(float(t.get("_w", 1.0)) for t in trades if t["result"] == "WIN")
            weighted_pnl_sum = sum(float(t.get("pnl_pct", 0.0)) * float(t.get("_w", 1.0)) for t in trades)

            overall_win_rate = round(_safe_div(weighted_wins, total_weight) * 100, 1)
            overall_win_rate_unweighted = round(len(wins) / total * 100, 1) if total else 0
            avg_pnl = round(_safe_div(weighted_pnl_sum, total_weight), 2)
            avg_pnl_unweighted = round(sum(float(t.get("pnl_pct", 0.0)) for t in trades) / total, 2) if total else 0
            overall_ev = _calculate_expectancy_metrics(trades)

            # Model accuracy: win rate of the high-confidence subset only.
            # It is NOT overall model accuracy, so we ship the label and the
            # subset size alongside the number instead of letting the UI imply
            # the model is right that often on every trade.
            high_conf = [t for t in trades if (t.get("confidence") or 0) >= 50]
            high_conf_weight = sum(float(t.get("_w", 1.0)) for t in high_conf)
            hc_wins_weight = sum(float(t.get("_w", 1.0)) for t in high_conf if t["result"] == "WIN")
            model_accuracy = round(_safe_div(hc_wins_weight, high_conf_weight) * 100, 1)
            reliability_score = round(min(1.0, _safe_div(total_weight, 120.0)) * 100, 1)

            # ── 6. Pick best / worst ──────────────────────────────────────────
            # A group with 1-4 trades can win by luck. Reporting it as "best
            # signal type" is a fabricated edge, so below MIN_GROUP_SAMPLE we
            # return UNKNOWN plus the reason and let the UI label the gap.
            MIN_GROUP_SAMPLE = 5

            def _pick(stats: dict, *, best: bool) -> tuple[str, str]:
                eligible = {k: v for k, v in stats.items() if v["trades"] >= MIN_GROUP_SAMPLE}
                if not eligible:
                    return "UNKNOWN", "insufficient_sample"
                key_fn = max if best else min
                return key_fn(eligible, key=lambda k: eligible[k]["win_rate"]), "ok"

            best_signal, best_signal_conf = _pick(signal_stats, best=True)
            worst_signal, worst_signal_conf = _pick(signal_stats, best=False)
            best_regime, best_regime_conf = _pick(regime_stats, best=True)
            optimal_rsi, optimal_rsi_conf = _pick(rsi_zone_stats, best=True)

            insights = {
                "signal_type_stats":  signal_stats,
                "regime_stats":       regime_stats,
                "session_phase_stats": session_phase_stats,
                "regime_matrix_stats": regime_matrix_stats,
                "rsi_zone_stats":     rsi_zone_stats,
                "volume_stats":       volume_stats,
                "confidence_band_stats": conf_band_stats,
                "confidence_calibration": conf_calibration,
                "expectancy_metrics": overall_ev,
                "overall": {
                    "total_trades":    total,
                    "effective_trades": round(total_weight, 2),
                    "win_rate":        overall_win_rate,
                    "win_rate_unweighted": overall_win_rate_unweighted,
                    "avg_pnl_pct":     avg_pnl,
                    "avg_pnl_pct_unweighted": avg_pnl_unweighted,
                    "avg_win":         overall_ev["avg_win"],
                    "avg_loss":        overall_ev["avg_loss"],
                    "profit_factor":   overall_ev["profit_factor"],
                    "expectancy":      overall_ev["expectancy"],
                    "weighted_expectancy": overall_ev["weighted_expectancy"],
                    "model_accuracy":  model_accuracy,
                    "model_accuracy_label": "high-confidence subset win rate (confidence >= 50)",
                    "model_accuracy_basis_trades": len(high_conf),
                    "reliability_score": reliability_score,
                },
                "best_signal_type":  best_signal,
                "worst_signal_type": worst_signal,
                "best_regime":       best_regime,
                "optimal_rsi_zone":  optimal_rsi,
                "best_worst_min_sample": MIN_GROUP_SAMPLE,
                "best_signal_type_confidence": best_signal_conf,
                "worst_signal_type_confidence": worst_signal_conf,
                "best_regime_confidence": best_regime_conf,
                "optimal_rsi_zone_confidence": optimal_rsi_conf,
                "insights_at":       datetime.now(tz=_IST).isoformat(),
            }

            log.info(
                "🧠 Learning insights: best=%s worst=%s win_rate=%.1f%% accuracy=%.1f%%",
                best_signal, worst_signal, overall_win_rate, model_accuracy,
            )
            return insights

        except Exception as exc:
            log.error("FeedbackAnalyser.run failed: %s", exc)
            return _empty_insights()

    def run_daily_eod_review(self, target_date_ist: Optional[str] = None) -> dict:
        """
        Run EOD learning review for trades closed today (or target_date_ist).
        """
        if not target_date_ist:
            target_date_ist = datetime.now(tz=_IST).date().isoformat()

        # Reconcile any missed closed paper trades into trade_outcomes_pg before analysis
        try:
            bf_res = backfill_missing_paper_trades()
            if bf_res.get("genuine_forward", 0) > 0 or bf_res.get("legacy_incomplete", 0) > 0:
                log.info("EOD review synced missing paper trades: %s", bf_res)
        except Exception as bf_exc:
            log.warning("EOD review delta backfill skipped: %s", bf_exc)

        insights = self.run(lookback=500)
        adapter = WeightAdapter()
        new_weights = adapter.update_weights(insights)

        today_trades = []
        try:
            from db.models import TradeOutcome
            session = _get_pg_session()
            try:
                rows = session.query(TradeOutcome).filter(
                    TradeOutcome.environment == "PAPER_FORWARD",
                    TradeOutcome.closed_at.like(f"{target_date_ist}%")
                ).order_by(TradeOutcome.id.asc()).all()
                today_trades = [
                    {
                        "id": r.id,
                        "symbol": r.symbol,
                        "direction": r.direction,
                        "signal_type": r.signal_type,
                        "regime": r.regime,
                        "entry_price": r.entry_price,
                        "exit_price": r.exit_price,
                        "pnl_pct": r.pnl_pct,
                        "result": r.result,
                        "exit_reason": r.exit_reason,
                        "closed_at": r.closed_at,
                    }
                    for r in rows
                ]
            finally:
                session.close()
        except Exception as e:
            log.warning("Could not query today trades for EOD review: %s", e)

        today_count = len(today_trades)
        today_wins = len([t for t in today_trades if t.get("result") == "WIN"])
        # No closed trades today = no win rate. Reporting 0.0% reads like a
        # total loss instead of "nothing happened yet".
        today_wr = round(today_wins / today_count * 100, 1) if today_count > 0 else None
        today_pnl = round(sum(float(t.get("pnl_pct", 0.0)) for t in today_trades), 2)

        review = {
            "review_date": target_date_ist,
            "today_trade_count": today_count,
            "today_wins": today_wins,
            "today_win_rate": today_wr,
            "today_win_rate_label": "no closed trades" if today_wr is None else None,
            "today_total_pnl_pct": today_pnl,
            "best_signal_type": insights.get("best_signal_type", "UNKNOWN"),
            "worst_signal_type": insights.get("worst_signal_type", "UNKNOWN"),
            "best_signal_type_confidence": insights.get("best_signal_type_confidence", "insufficient_sample"),
            "worst_signal_type_confidence": insights.get("worst_signal_type_confidence", "insufficient_sample"),
            "updated_weights": new_weights,
            "insights": insights,
        }
        log.info(
            "📊 EOD Review [%s]: %d trades | WinRate: %s | PnL: %+.2f%% | Best: %s",
            target_date_ist,
            today_count,
            f"{today_wr:.1f}%" if today_wr is not None else "n/a",
            today_pnl,
            review["best_signal_type"],
        )
        return review


# ─────────────────────────────────────────────────────────────────────────────
# WeightAdapter  — writes config/learned_weights.json with conservative bounds
# ─────────────────────────────────────────────────────────────────────────────

class WeightAdapter:
    """
    Reads insights from FeedbackAnalyser and updates signal component weights.

    Conservative Bayesian Shrinkage:
      - Threshold gate: < 30 trades -> weights remain strictly 1.0 (COLD_START).
      - Sample 30-99 trades: conservative bounds [0.75, 1.25].
      - Sample 100-249 trades: expanded bounds [0.50, 1.75].
      - Sample 250+ trades: full bounds [0.30, 2.50].
      - Max step per update capped at 0.15.
    """

    def update_weights(self, insights: dict) -> dict:
        """
        Update learned_weights.json based on insights.
        Returns the new weights dict.
        """
        stats = insights.get("signal_type_stats", {})
        total_sample = int(insights.get("overall", {}).get("total_trades", 0) or 0)
        existing = self._load()
        new_weights = {
            k: float(existing.get(k, v))
            for k, v in DEFAULT_WEIGHTS.items()
        }

        # Cold start gate: do NOT modify weights if sample < canonical requirement
        if total_sample < PAPER_TRADING_UNLOCK_MIN_TRADES:
            log.info("Cold start active (%d/%d trades) — weights held at prior",
                     total_sample, PAPER_TRADING_UNLOCK_MIN_TRADES)
            new_weights["regime_weights"] = dict(DEFAULT_REGIME_WEIGHTS_2D)
            new_weights["weights_2d"] = dict(DEFAULT_REGIME_WEIGHTS_2D)
            new_weights["_updated_at"] = datetime.now(tz=_IST).isoformat()
            new_weights["_total_trades"] = total_sample
            new_weights["_learning_state"] = "COLD_START"
            new_weights["_bounds"] = [1.0, 1.0]
            # Persist the cold-start decision too. The previous code returned
            # here without writing anything, so a fresh deployment kept showing
            # whatever weights it loaded from disk with no record of when they
            # were last evaluated, and `learned_weights:v1` never existed in
            # runtime_state until the 30th trade landed.
            self._persist(new_weights, new_weights["regime_weights"], total_sample)
            return new_weights

        # Determine conservative bounds by sample size
        if total_sample < 100:
            bound_lo, bound_hi = 0.75, 1.25
        elif total_sample < 250:
            bound_lo, bound_hi = 0.50, 1.75
        else:
            bound_lo, bound_hi = 0.30, 2.50

        for sig_type, data in stats.items():
            if sig_type not in new_weights:
                continue
            wr = float(data.get("win_rate", 50.0))
            nt = int(data.get("trades", 0))
            if nt < WEIGHT_MIN_SAMPLE_TRADES:
                continue

            weighted_nt = float(data.get("weighted_trades", nt))
            sample_strength = max(0.0, min(250.0, weighted_nt))

            # Bayesian shrinkage toward neutral 50%
            shrunk_wr = _safe_div(
                (wr * sample_strength) + (50.0 * WEIGHT_PRIOR_STRENGTH),
                sample_strength + WEIGHT_PRIOR_STRENGTH,
            )

            # Target computation
            x = (shrunk_wr - 50.0) / 18.0
            sigmoid = 1.0 / (1.0 + math.exp(-x))
            target = bound_lo + sigmoid * (bound_hi - bound_lo)

            old = float(new_weights[sig_type])
            alpha = min(0.25, 0.08 + min(1.0, sample_strength / 180.0) * 0.17)
            proposed = old * (1.0 - alpha) + target * alpha

            # Step cap
            hi = old + WEIGHT_MAX_STEP_PER_UPDATE
            lo = old - WEIGHT_MAX_STEP_PER_UPDATE
            proposed = min(hi, max(lo, proposed))

            # Hard clamp
            new_weights[sig_type] = round(min(bound_hi, max(bound_lo, proposed)), 3)

        # ── 2D Multi-Regime Weight Matrix Adaptation ────────────────────────
        existing_2d = existing.get("regime_weights") or existing.get("weights_2d") or {}
        regime_matrix_stats = insights.get("regime_matrix_stats", {})
        new_2d: dict[str, dict[str, float]] = {}

        for regime_name, default_sub in DEFAULT_REGIME_WEIGHTS_2D.items():
            new_2d[regime_name] = {}
            existing_sub = existing_2d.get(regime_name, {})
            for sig_type in DEFAULT_WEIGHTS:
                base_prior = default_sub.get(sig_type, 1.0)
                old_val = float(existing_sub.get(sig_type, base_prior))

                cell_stat = regime_matrix_stats.get(regime_name, {}).get(sig_type, {})
                nt = int(cell_stat.get("trades", 0))

                if nt < WEIGHT_MIN_SAMPLE_TRADES:
                    new_2d[regime_name][sig_type] = round(old_val, 3)
                    continue

                wr = float(cell_stat.get("win_rate", 50.0))
                weighted_nt = float(cell_stat.get("weighted_trades", nt))
                sample_str = max(0.0, min(250.0, weighted_nt))

                # Bayesian shrinkage toward 50%
                shrunk_wr = _safe_div(
                    (wr * sample_str) + (50.0 * WEIGHT_PRIOR_STRENGTH),
                    sample_str + WEIGHT_PRIOR_STRENGTH,
                )

                # Expectancy (EV) factor boost
                ev = float(cell_stat.get("expectancy", 0.0) or 0.0)
                ev_boost = min(1.5, max(-1.5, ev)) * 0.20

                x = (shrunk_wr - 50.0) / 18.0 + ev_boost
                sigmoid = 1.0 / (1.0 + math.exp(-x))
                target = bound_lo + sigmoid * (bound_hi - bound_lo)

                alpha = min(0.25, 0.08 + min(1.0, sample_str / 180.0) * 0.17)
                proposed = old_val * (1.0 - alpha) + target * alpha
                hi = old_val + WEIGHT_MAX_STEP_PER_UPDATE
                lo = old_val - WEIGHT_MAX_STEP_PER_UPDATE
                proposed = min(hi, max(lo, proposed))
                new_2d[regime_name][sig_type] = round(min(bound_hi, max(bound_lo, proposed)), 3)

        new_weights["regime_weights"] = new_2d
        new_weights["weights_2d"] = new_2d
        new_weights["_updated_at"] = datetime.now(tz=_IST).isoformat()
        new_weights["_total_trades"] = total_sample
        new_weights["_effective_trades"] = insights.get("overall", {}).get("effective_trades", 0)
        new_weights["_win_rate"] = insights.get("overall", {}).get("win_rate", 0)
        new_weights["_model_accuracy"] = insights.get("overall", {}).get("model_accuracy", 0)
        new_weights["_reliability_score"] = insights.get("overall", {}).get("reliability_score", 0)
        new_weights["_best_signal"] = insights.get("best_signal_type", "")
        new_weights["_worst_signal"] = insights.get("worst_signal_type", "")
        new_weights["_learning_version"] = 2
        new_weights["_bounds"] = [bound_lo, bound_hi]

        self._persist(new_weights, new_2d, total_sample)
        return new_weights

    def _persist(self, new_weights: dict, two_d: dict, total_sample: int) -> None:
        """Write weights to runtime_state and to the JSON sidecar.

        Both destinations are best-effort: a failure here must not break the
        caller, but it must be visible in logs because an artifact that silently
        stops updating looks exactly like a healthy one.
        """
        try:
            from db.runtime_state import set_runtime_state
            set_runtime_state("learned_weights:v1", new_weights)
            set_runtime_state("learned_weights_2d:v1", two_d)
            log.info(
                "Persisted learned weights & 2D matrix to DB runtime_state "
                "(state=%s, trades=%d)",
                new_weights.get("_learning_state", "LEARNING"),
                total_sample,
            )
        except Exception as exc:
            log.debug("WeightAdapter DB backup failed: %s", exc)

        # Never overwrite the live repository weights file during pytest runs
        if os.environ.get("PYTEST_CURRENT_TEST") and _WEIGHTS_PATH == Path("config/learned_weights.json"):
            log.debug("Skipping production learned_weights.json write under pytest")
            return
        try:
            _WEIGHTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(_WEIGHTS_PATH, new_weights, indent=2)
            log.info("Learned weights updated -> %s", _WEIGHTS_PATH)
        except Exception as exc:
            log.error("WeightAdapter.update_weights write failed: %s", exc)

    def get_regime_weights(self, regime: str = "UNKNOWN") -> dict[str, float]:
        """
        Return signal component weights conditioned on the market regime.
        Falls back gracefully to flat learned weights or DEFAULT_REGIME_WEIGHTS_2D.
        """
        regime_key = str(regime or "UNKNOWN").upper().strip()
        all_data = self._load()
        regime_matrix = all_data.get("regime_weights") or all_data.get("weights_2d")

        if regime_matrix and isinstance(regime_matrix, dict) and regime_key in regime_matrix:
            return dict(regime_matrix[regime_key])

        # If specific regime is in DEFAULT_REGIME_WEIGHTS_2D
        if regime_key in DEFAULT_REGIME_WEIGHTS_2D:
            base_regime = dict(DEFAULT_REGIME_WEIGHTS_2D[regime_key])
            # Blend lightly with flat weights if trained
            for k in DEFAULT_WEIGHTS:
                if k in all_data and isinstance(all_data[k], (int, float)):
                    flat_w = float(all_data[k])
                    base_regime[k] = round(base_regime[k] * 0.7 + flat_w * 0.3, 3)
            return base_regime

        # Fallback: flat weights
        return {k: float(all_data.get(k, 1.0)) for k in DEFAULT_WEIGHTS}

    def _load(self) -> dict:
        if _WEIGHTS_PATH != Path("config/learned_weights.json") and _WEIGHTS_PATH.exists():
            try:
                with open(_WEIGHTS_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        try:
            from db.runtime_state import get_runtime_state
            db_weights = get_runtime_state("learned_weights:v1")
            if db_weights and isinstance(db_weights, dict) and len(db_weights) > 0:
                return db_weights
        except Exception:
            pass
        try:
            if _WEIGHTS_PATH.exists():
                with open(_WEIGHTS_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return dict(DEFAULT_WEIGHTS)

    def _market_store(self, asset_class: str) -> tuple[str, Path]:
        ac = str(asset_class or "").strip().upper()
        if ac in MARKET_WEIGHTS_STORES:
            return MARKET_WEIGHTS_STORES[ac]
        if ac in ("FX", "CURRENCY"):
            return MARKET_WEIGHTS_STORES["FOREX"]
        if ac in ("MCX", "COMMODITIES", "METAL", "ENERGY"):
            return MARKET_WEIGHTS_STORES["COMMODITY"]
        if ac in ("FUTURES", "OPTIONS", "F&O", "NSE_FUTURES", "INDEX_FUTURES"):
            return MARKET_WEIGHTS_STORES["FNO"]
        if ac in ("INDEX", "INDICES", "NSE_INDEX"):
            return MARKET_WEIGHTS_STORES["INDEX_MOVERS"]
        return "learned_weights:v1", _WEIGHTS_PATH

    def _record_weight_audit(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        try:
            from db.runtime_state import get_runtime_state, set_runtime_state
            cur = get_runtime_state(WEIGHT_HISTORY_STATE_KEY)
            rows = list(cur.get("entries") or []) if isinstance(cur, dict) else []
            merged = (entries + rows)[:MAX_WEIGHT_HISTORY_ROWS]
            set_runtime_state(WEIGHT_HISTORY_STATE_KEY, {"entries": merged, "updated_at": datetime.now(tz=_IST).isoformat()})
        except Exception as exc:
            log.debug("Weight audit history persist skipped: %s", exc)

    def _adapt_weights_and_2d(
        self,
        *,
        asset_class: str,
        existing: dict[str, Any],
        parent_prior: dict[str, Any],
        insights: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, dict[str, float]], list[dict[str, Any]]]:
        """Hierarchical Bayesian shrinkage adapter for BOTH flat & 2D regime weights."""
        stats = insights.get("signal_type_stats", {}) or {}
        regime_matrix_stats = insights.get("regime_matrix_stats", {}) or {}
        total_sample = int(insights.get("overall", {}).get("total_trades", 0) or 0)
        parent_2d = parent_prior.get("regime_weights") or parent_prior.get("weights_2d") or DEFAULT_REGIME_WEIGHTS_2D
        now_iso = datetime.now(tz=_IST).isoformat()
        audit_rows: list[dict[str, Any]] = []

        new_weights: dict[str, Any] = {
            k: float(existing.get(k, parent_prior.get(k, v)))
            for k, v in DEFAULT_WEIGHTS.items()
        }

        if total_sample < PAPER_TRADING_UNLOCK_MIN_TRADES:
            new_2d = {
                r: {k: round(float((parent_2d.get(r) or {}).get(k, d.get(k, 1.0))), 3) for k in DEFAULT_WEIGHTS}
                for r, d in DEFAULT_REGIME_WEIGHTS_2D.items()
            }
            new_weights.update({
                "regime_weights": new_2d,
                "weights_2d": new_2d,
                "_asset_class": asset_class,
                "_parent_source": "GLOBAL_PRIOR" if asset_class != "ORDERBLOCK" else "DEFAULT_PRIOR",
                "_updated_at": now_iso,
                "_total_trades": total_sample,
                "_learning_state": "COLD_START",
                "_bounds": [1.0, 1.0],
            })
            return new_weights, new_2d, audit_rows

        bound_lo, bound_hi = (
            (0.75, 1.25) if total_sample < 100
            else ((0.50, 1.75) if total_sample < 250 else (0.30, 2.50))
        )

        # Flat weights shrink toward parent prior (not naive 1.0 if parent has validated signal)
        for sig_type, data in stats.items():
            if sig_type not in new_weights:
                continue
            nt = int(data.get("trades", 0) or 0)
            if nt < WEIGHT_MIN_SAMPLE_TRADES:
                continue
            wr = float(data.get("win_rate", 50.0))
            ev = float(data.get("expectancy", 0.0) or 0.0)
            weighted_nt = float(data.get("weighted_trades", nt))
            sample_str = max(0.0, min(250.0, weighted_nt))
            parent_w = float(parent_prior.get(sig_type, 1.0) or 1.0)
            # Shrunk target blends empirical win-rate/EV sigmoid with hierarchical parent weight
            shrunk_wr = _safe_div((wr * sample_str) + (50.0 * WEIGHT_PRIOR_STRENGTH), sample_str + WEIGHT_PRIOR_STRENGTH)
            ev_boost = min(1.5, max(-1.5, ev)) * 0.20
            x = (shrunk_wr - 50.0) / 18.0 + ev_boost
            raw_target = bound_lo + (1.0 / (1.0 + math.exp(-x))) * (bound_hi - bound_lo)
            shrink_frac = WEIGHT_PRIOR_STRENGTH / (sample_str + WEIGHT_PRIOR_STRENGTH)
            target = (1.0 - shrink_frac) * raw_target + shrink_frac * min(bound_hi, max(bound_lo, parent_w))
            old = float(new_weights[sig_type])
            alpha = min(0.25, 0.08 + min(1.0, sample_str / 180.0) * 0.17)
            proposed = min(old + WEIGHT_MAX_STEP_PER_UPDATE, max(old - WEIGHT_MAX_STEP_PER_UPDATE, old * (1.0 - alpha) + target * alpha))
            nxt = round(min(bound_hi, max(bound_lo, proposed)), 3)
            new_weights[sig_type] = nxt
            if abs(nxt - old) >= 0.005:
                audit_rows.append({
                    "ts": now_iso, "market": asset_class, "regime": "ALL",
                    "signal_type": sig_type, "old_w": round(old, 3), "new_w": nxt,
                    "sample_n": nt, "win_rate": round(wr, 1), "expectancy": round(ev, 3),
                    "reason": "HIERARCHICAL_BAYESIAN_UPDATE",
                })

        # Full 2D Regime × Signal adaptation (fixes frozen Crypto 2D matrix bug!)
        existing_2d = existing.get("regime_weights") or existing.get("weights_2d") or {}
        new_2d = {}
        for regime_name, default_sub in DEFAULT_REGIME_WEIGHTS_2D.items():
            new_2d[regime_name] = {}
            existing_sub = existing_2d.get(regime_name) or {}
            parent_sub = parent_2d.get(regime_name) or default_sub
            for sig_type in DEFAULT_WEIGHTS:
                base_prior = float(parent_sub.get(sig_type, default_sub.get(sig_type, 1.0)))
                old_val = float(existing_sub.get(sig_type, base_prior))
                cell_stat = (regime_matrix_stats.get(regime_name) or {}).get(sig_type) or {}
                nt = int(cell_stat.get("trades", 0) or 0)
                if nt < WEIGHT_MIN_SAMPLE_TRADES:
                    new_2d[regime_name][sig_type] = round(old_val, 3)
                    continue
                wr = float(cell_stat.get("win_rate", 50.0))
                ev = float(cell_stat.get("expectancy", 0.0) or 0.0)
                sample_str = max(0.0, min(250.0, float(cell_stat.get("weighted_trades", nt))))
                shrunk_wr = _safe_div((wr * sample_str) + (50.0 * WEIGHT_PRIOR_STRENGTH), sample_str + WEIGHT_PRIOR_STRENGTH)
                ev_boost = min(1.5, max(-1.5, ev)) * 0.20
                raw_target = bound_lo + (1.0 / (1.0 + math.exp(-((shrunk_wr - 50.0) / 18.0 + ev_boost)))) * (bound_hi - bound_lo)
                shrink_frac = WEIGHT_PRIOR_STRENGTH / (sample_str + WEIGHT_PRIOR_STRENGTH)
                target = (1.0 - shrink_frac) * raw_target + shrink_frac * min(bound_hi, max(bound_lo, base_prior))
                alpha = min(0.25, 0.08 + min(1.0, sample_str / 180.0) * 0.17)
                proposed = min(old_val + WEIGHT_MAX_STEP_PER_UPDATE, max(old_val - WEIGHT_MAX_STEP_PER_UPDATE, old_val * (1.0 - alpha) + target * alpha))
                nxt = round(min(bound_hi, max(bound_lo, proposed)), 3)
                new_2d[regime_name][sig_type] = nxt
                if abs(nxt - old_val) >= 0.005:
                    audit_rows.append({
                        "ts": now_iso, "market": asset_class, "regime": regime_name,
                        "signal_type": sig_type, "old_w": round(old_val, 3), "new_w": nxt,
                        "sample_n": nt, "win_rate": round(wr, 1), "expectancy": round(ev, 3),
                        "reason": "REGIME_2D_UPDATE",
                    })

        new_weights.update({
            "regime_weights": new_2d,
            "weights_2d": new_2d,
            "_asset_class": asset_class,
            "_parent_source": "GLOBAL_WEIGHTS" if asset_class != "ORDERBLOCK" else "DEFAULT_PRIOR",
            "_updated_at": now_iso,
            "_total_trades": total_sample,
            "_learning_state": _learning_state_label(total_sample),
            "_bounds": [bound_lo, bound_hi],
            "_learning_version": 3,
        })
        return new_weights, new_2d, audit_rows

    def load_market_weights(self, asset_class: str) -> dict:
        state_key, path = self._market_store(asset_class)
        if state_key == "learned_weights:v1":
            return self._load()
        try:
            from db.runtime_state import get_runtime_state
            db_w = get_runtime_state(state_key)
            if db_w and isinstance(db_w, dict) and len(db_w) > 0:
                return db_w
        except Exception:
            pass
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            **DEFAULT_WEIGHTS,
            "regime_weights": dict(DEFAULT_REGIME_WEIGHTS_2D),
            "weights_2d": dict(DEFAULT_REGIME_WEIGHTS_2D),
            "_asset_class": str(asset_class or "").upper(),
            "_parent_source": "GLOBAL_PRIOR",
            "_learning_state": "COLD_START",
            "_total_trades": 0,
            "_bounds": [1.0, 1.0],
            "_updated_at": None,
        }

    def get_market_regime_weights(self, asset_class: str, regime: str = "UNKNOWN") -> dict[str, float]:
        """Resolve effective weights with hierarchical fallback: market 2D -> market flat/global 2D -> priors."""
        regime_key = str(regime or "UNKNOWN").upper().strip()
        m_data = self.load_market_weights(asset_class)
        m_state = str(m_data.get("_learning_state") or "COLD_START")
        m_2d = m_data.get("regime_weights") or m_data.get("weights_2d")
        if m_state != "COLD_START" and isinstance(m_2d, dict) and isinstance(m_2d.get(regime_key), dict):
            return {k: float(m_2d[regime_key].get(k, m_data.get(k, 1.0))) for k in DEFAULT_WEIGHTS}
        if m_state != "COLD_START":
            base_r = dict(DEFAULT_REGIME_WEIGHTS_2D.get(regime_key, DEFAULT_WEIGHTS))
            return {k: round(float(base_r.get(k, 1.0)) * 0.5 + float(m_data.get(k, 1.0)) * 0.5, 3) for k in DEFAULT_WEIGHTS}
        # During COLD_START return neutral 1.0 flat priors so predictions stay reproducible until 30 trades
        return {k: 1.0 for k in DEFAULT_WEIGHTS}

    def get_market_snapshot(self, asset_class: str) -> dict[str, Any]:
        ac = str(asset_class or "").upper()
        state_key, _ = self._market_store(ac)
        w = self.load_market_weights(ac)
        return {
            "asset_class": ac,
            "store_key": state_key,
            "learning_state": w.get("_learning_state", "COLD_START"),
            "parent_source": w.get("_parent_source", "DEFAULT_PRIOR"),
            "total_trades": int(w.get("_total_trades", 0) or 0),
            "updated_at": w.get("_updated_at"),
            "bounds": w.get("_bounds", [1.0, 1.0]),
        }

    def update_market_weights(self, asset_class: str, insights: dict) -> dict:
        """Isolated per-market hierarchical flat + 2D regime adaptation."""
        ac = str(asset_class or "").strip().upper()
        state_key, path = self._market_store(ac)
        if state_key == "learned_weights:v1":
            return self.update_weights(insights)

        existing = self.load_market_weights(ac)
        global_prior = self._load()
        new_weights, _, audit_rows = self._adapt_weights_and_2d(
            asset_class=ac,
            existing=existing,
            parent_prior=global_prior,
            insights=insights,
        )

        try:
            from db.runtime_state import set_runtime_state
            set_runtime_state(state_key, new_weights)
        except Exception as exc:
            log.debug("WeightAdapter %s DB persist failed: %s", ac, exc)

        self._record_weight_audit(audit_rows[:12])

        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(path, new_weights, indent=2)
            except Exception as exc:
                log.warning("WeightAdapter %s JSON persist failed: %s", ac, exc)
        return new_weights


# ─────────────────────────────────────────────────────────────────────────────
# Controlled Backfill Utility for Legacy Closed Paper Trades
# ─────────────────────────────────────────────────────────────────────────────

def backfill_closed_paper_trades(trades_list: list[dict[str, Any]]) -> dict[str, int]:
    """
    Safely backfill closed paper trades into TradeOutcome PostgreSQL table.
    Enforces strict metadata audit:
      - Valid metadata (regime != UNKNOWN, confidence > 0) -> PAPER_FORWARD
      - Incomplete metadata -> LEGACY_INCOMPLETE (excluded from learning)
      - Test/Mock symbols -> QUARANTINED (skipped)
      - Duplicate trade_id -> IDEMPOTENT (skipped)

    Returns audit counts dict.
    """
    logger = TradeOutcomeLogger()
    stats = {
        "total_evaluated": len(trades_list),
        "quarantined_test": 0,
        "legacy_incomplete": 0,
        "genuine_forward": 0,
        "already_exists": 0,
    }

    # The audit dict promises an `already_exists` count, so it has to be real:
    # `log_closed_trade` silently returns the existing id for a duplicate
    # trade_id, which used to make a re-run report every row as a fresh insert.
    existing_by_tid: dict[str, SimpleNamespace] = {}
    try:
        from db.models import TradeOutcome

        session = _get_pg_session()
        try:
            for row in (
                session.query(
                    TradeOutcome.trade_id,
                    TradeOutcome.symbol,
                    TradeOutcome.direction,
                    TradeOutcome.entry_time,
                    TradeOutcome.exit_time,
                    TradeOutcome.entry_price,
                    TradeOutcome.exit_price,
                    TradeOutcome.closed_at,
                )
                .filter(TradeOutcome.trade_id.isnot(None))
                .all()
            ):
                existing_by_tid[row[0]] = SimpleNamespace(
                    trade_id=row[0],
                    symbol=row[1],
                    direction=row[2],
                    entry_time=row[3],
                    exit_time=row[4],
                    entry_price=row[5],
                    exit_price=row[6],
                    closed_at=row[7],
                )
        finally:
            session.close()
    except Exception as exc:
        log.debug("Backfill duplicate pre-check unavailable: %s", exc)

    today_closed_at = datetime.now(tz=_IST).isoformat()
    for td in trades_list:
        status = td.get("status") or td.get("exit_reason", "")
        if status == "OPEN":
            continue

        sym = td.get("symbol", "")
        if sym.upper().startswith(("TEST", "MOCK", "DEMO", "SIM_")):
            stats["quarantined_test"] += 1
            continue

        trade_pk = td.get("id")
        legacy_tid = f"pt-{trade_pk}"
        direction = td.get("direction", "LONG")
        entry_price = float(td.get("entry_price") or 0.0)
        exit_price = float(td.get("exit_price") or 0.0)
        entry_time = td.get("entry_time")
        exit_time = td.get("exit_time")
        account_id = str(td.get("account_id") or "default")
        canonical_tid = build_canonical_paper_trade_id(
            trade_pk=trade_pk,
            symbol=sym,
            direction=direction,
            entry_time=entry_time,
            entry_price=entry_price,
            account_id=account_id,
        )
        disambig_tid = _disambiguate_trade_id(
            legacy_tid,
            symbol=sym,
            direction=direction,
            entry_time=entry_time,
            exit_time=exit_time,
            entry_price=entry_price,
            exit_price=exit_price,
            closed_at=today_closed_at,
        )

        already_logged = False
        for candidate in (legacy_tid, canonical_tid, disambig_tid):
            existing_row = existing_by_tid.get(candidate)
            if existing_row and _same_trade_identity(
                existing_row,
                symbol=sym,
                direction=direction,
                entry_time=entry_time,
                exit_time=exit_time,
                entry_price=entry_price,
                exit_price=exit_price,
                closed_at=today_closed_at,
            ):
                already_logged = True
                break

        if already_logged:
            stats["already_exists"] += 1
            continue

        regime = str(td.get("regime") or "UNKNOWN").upper()
        confidence = float(td.get("confidence") or 0.0)

        # Check if complete
        is_complete = (
            regime != "UNKNOWN"
            and confidence > 0.0
            and td.get("entry_price") is not None
            and td.get("exit_price") is not None
            and td.get("exit_time")
        )

        env = "PAPER_FORWARD" if is_complete else "LEGACY_INCOMPLETE"
        if env == "LEGACY_INCOMPLETE":
            stats["legacy_incomplete"] += 1
        else:
            stats["genuine_forward"] += 1

        insert_tid = canonical_tid if (entry_time and legacy_tid in existing_by_tid) else legacy_tid
        out_id = logger.log_closed_trade(
            trade_id=insert_tid,
            symbol=sym,
            direction=direction,
            signal_type=td.get("signal_type", "COMBINED"),
            regime=regime,
            rsi_at_entry=td.get("rsi_at_entry"),
            volume_above_avg=bool(td.get("volume_above_avg", False)),
            entry_price=entry_price,
            exit_price=exit_price,
            pnl_pct=float(td.get("pnl_pct", 0.0)),
            exit_reason=status,
            confidence=confidence,
            asset_class="CRYPTO" if "/" in sym else "EQUITY",
            entry_time=entry_time,
            exit_time=exit_time,
            stop_loss=td.get("stop_loss"),
            target=td.get("target"),
            pnl=td.get("total_pnl"),
            quantity=td.get("initial_quantity") or td.get("quantity"),
            environment=env,
            mfe_r=td.get("mfe_r"),
            mae_r=td.get("mae_r"),
            p_calibrated=td.get("p_calibrated"),
            p_source=td.get("p_source"),
        )
        if out_id is not None:
            stored_tid = insert_tid if insert_tid not in existing_by_tid else disambig_tid
            existing_by_tid[stored_tid] = SimpleNamespace(
                trade_id=stored_tid,
                symbol=sym,
                direction=direction,
                entry_time=entry_time,
                exit_time=exit_time,
                entry_price=entry_price,
                exit_price=exit_price,
                closed_at=today_closed_at,
            )

    return stats


def _load_existing_trade_outcomes_map() -> dict[str, SimpleNamespace]:
    existing_by_tid: dict[str, SimpleNamespace] = {}
    from db.models import TradeOutcome
    session = _get_pg_session()
    try:
        for row in (
            session.query(
                TradeOutcome.trade_id,
                TradeOutcome.symbol,
                TradeOutcome.direction,
                TradeOutcome.entry_time,
                TradeOutcome.exit_time,
                TradeOutcome.entry_price,
                TradeOutcome.exit_price,
                TradeOutcome.closed_at,
            )
            .filter(TradeOutcome.trade_id.isnot(None))
            .all()
        ):
            existing_by_tid[row[0]] = SimpleNamespace(
                trade_id=row[0],
                symbol=row[1],
                direction=row[2],
                entry_time=row[3],
                exit_time=row[4],
                entry_price=row[5],
                exit_price=row[6],
                closed_at=row[7],
            )
    finally:
        session.close()
    return existing_by_tid


def _count_missing_paper_trades(trades_list: list[dict[str, Any]], existing_by_tid: Optional[dict[str, SimpleNamespace]] = None) -> int:
    if not trades_list:
        return 0
    if existing_by_tid is None:
        try:
            existing_by_tid = _load_existing_trade_outcomes_map()
        except Exception:
            return 0

    today_closed_at = datetime.now(tz=_IST).isoformat()
    missing = 0
    for td in trades_list:
        status = str(td.get("status") or td.get("exit_reason") or "")
        if status.upper() == "OPEN":
            continue
        sym = str(td.get("symbol") or "")
        if not sym or sym.upper().startswith(("TEST", "MOCK", "DEMO", "SIM_")):
            continue
        trade_pk = td.get("id")
        legacy_tid = f"pt-{trade_pk}"
        direction = td.get("direction", "LONG")
        entry_price = float(td.get("entry_price") or 0.0)
        exit_price = float(td.get("exit_price") or 0.0)
        entry_time = td.get("entry_time")
        exit_time = td.get("exit_time")
        account_id = str(td.get("account_id") or "default")
        canonical_tid = build_canonical_paper_trade_id(
            trade_pk=trade_pk,
            symbol=sym,
            direction=direction,
            entry_time=entry_time,
            entry_price=entry_price,
            account_id=account_id,
        )
        disambig_tid = _disambiguate_trade_id(
            legacy_tid,
            symbol=sym,
            direction=direction,
            entry_time=entry_time,
            exit_time=exit_time,
            entry_price=entry_price,
            exit_price=exit_price,
            closed_at=today_closed_at,
        )
        found = False
        for cand in (legacy_tid, canonical_tid, disambig_tid):
            row = existing_by_tid.get(cand)
            if row and _same_trade_identity(
                row,
                symbol=sym,
                direction=direction,
                entry_time=entry_time,
                exit_time=exit_time,
                entry_price=entry_price,
                exit_price=exit_price,
                closed_at=today_closed_at,
            ):
                found = True
                break
        if not found:
            missing += 1
    return missing


def _read_ingest_health() -> dict[str, Any]:
    try:
        from db.runtime_state import get_runtime_state
        val = get_runtime_state(INGEST_HEALTH_STATE_KEY)
        if isinstance(val, dict):
            return dict(val)
    except Exception:
        pass
    return {}


def _record_ingest_health(
    *,
    last_error: Optional[str] = None,
    missing_trades_count: Optional[int] = None,
    symbol: Optional[str] = None,
    last_backfill_stats: Optional[dict] = None,
    clear_error: bool = False,
) -> None:
    try:
        from db.runtime_state import set_runtime_state
        cur = _read_ingest_health()
        now_iso = datetime.now(tz=_IST).isoformat()
        if last_error is not None:
            cur["last_error"] = last_error
            cur["last_error_at"] = now_iso
            if symbol:
                cur["last_error_symbol"] = symbol
        elif clear_error:
            cur["last_error"] = None
            cur["last_success_at"] = now_iso
        if missing_trades_count is not None:
            cur["missing_trades_count"] = int(missing_trades_count)
        if last_backfill_stats is not None:
            cur["last_backfill_at"] = now_iso
            cur["last_backfill_stats"] = last_backfill_stats
        set_runtime_state(INGEST_HEALTH_STATE_KEY, cur)
    except Exception as exc:
        log.debug("Could not persist %s: %s", INGEST_HEALTH_STATE_KEY, exc)


def backfill_missing_paper_trades(state_dict: Optional[dict] = None) -> dict[str, Any]:
    """
    Idempotent delta backfill comparing closed trades in `paper_trading_state:v1`
    against existing `TradeOutcome` rows (deduplicating via `pt-{id}`, canonical,
    and disambiguated trade_ids). Updates `learning_ingest_health:v1`.
    """
    if state_dict is None:
        try:
            from db.runtime_state import get_runtime_state
            state_dict = get_runtime_state("paper_trading_state:v1")
        except Exception as exc:
            _record_ingest_health(last_error=f"backfill state load failed: {exc}")
            return {
                "total_evaluated": 0,
                "quarantined_test": 0,
                "legacy_incomplete": 0,
                "genuine_forward": 0,
                "already_exists": 0,
                "missing_trades_count": 0,
                "error": str(exc),
            }

    if not isinstance(state_dict, dict):
        return {
            "total_evaluated": 0,
            "quarantined_test": 0,
            "legacy_incomplete": 0,
            "genuine_forward": 0,
            "already_exists": 0,
            "missing_trades_count": 0,
        }

    trades = [
        t for t in (state_dict.get("trades") or [])
        if isinstance(t, dict) and str(t.get("status") or t.get("exit_reason") or "").upper() != "OPEN"
    ]
    if not trades:
        _record_ingest_health(missing_trades_count=0, clear_error=True)
        return {
            "total_evaluated": 0,
            "quarantined_test": 0,
            "legacy_incomplete": 0,
            "genuine_forward": 0,
            "already_exists": 0,
            "missing_trades_count": 0,
        }

    stats = backfill_closed_paper_trades(trades)
    remaining_missing = _count_missing_paper_trades(trades)
    _record_ingest_health(
        missing_trades_count=remaining_missing,
        last_backfill_stats=stats,
        clear_error=(remaining_missing == 0),
    )
    with _INSIGHTS_CACHE_LOCK:
        _INSIGHTS_CACHE["fetched_at"] = 0.0
    return {**stats, "missing_trades_count": remaining_missing}


# ─────────────────────────────────────────────────────────────────────────────
# Public API helpers
# ─────────────────────────────────────────────────────────────────────────────

def check_probability_drift(lookback: int = 500) -> dict:
    """
    Run the live calibration-drift monitor over genuine PAPER_FORWARD outcomes.

    Only rows carrying a real calibrated probability (`p_calibrated`) can
    contribute. Rows that only have the 0-100 `confidence` heuristic are
    reported under `heuristic_only` instead of being treated as predictions,
    so a report built entirely on them stays INSUFFICIENT_SAMPLE rather than
    looking healthy. The report is persisted to runtime_state under
    `calibration_drift:v1` so the operator can tell "monitor is blind" apart
    from "calibration is fine".
    """
    report: dict = {
        "status": "UNAVAILABLE",
        "sample_size": 0,
        "drift_detected": False,
        "recommendation": "Calibration drift monitor could not read trade outcomes.",
    }
    try:
        from db.models import TradeOutcome

        session = _get_pg_session()
        try:
            query = session.query(TradeOutcome).filter(
                TradeOutcome.environment == "PAPER_FORWARD",
                ~TradeOutcome.symbol.like("TEST%"),
                ~TradeOutcome.symbol.like("MOCK%"),
                ~TradeOutcome.symbol.like("DEMO%"),
                ~TradeOutcome.symbol.like("SIM_%"),
            )
            trades_total = int(query.count())
            rows = query.order_by(TradeOutcome.id.desc()).limit(lookback).all()
            payload = [
                {
                    "p_calibrated": r.p_calibrated,
                    "confidence": r.confidence,
                    "exit_reason": r.exit_reason,
                    "pnl": r.pnl,
                    "pnl_pct": r.pnl_pct,
                }
                for r in rows
            ]
        finally:
            session.close()

        from agents.ai_engine.calibrator import check_live_calibration_drift

        report = {**report, **check_live_calibration_drift(payload)}
        report["probability_coverage"] = {
            "genuine_trades_scanned": len(payload),
            "genuine_trades_total": trades_total,
            "with_calibrated_probability": sum(
                1 for p in payload if p["p_calibrated"] is not None
            ),
            "heuristic_only": int(report.get("heuristic_only", 0)),
        }
    except Exception as exc:
        log.error("check_probability_drift failed: %s", exc)
        report["recommendation"] = f"Calibration drift monitor failed: {exc}"

    report["generated_at"] = datetime.now(tz=timezone.utc).isoformat()
    try:
        from db.runtime_state import set_runtime_state

        set_runtime_state("calibration_drift:v1", report)
    except Exception as exc:
        log.debug("Could not persist calibration drift report: %s", exc)
    return report


def _cached_calibration_drift(max_age_seconds: int = 900) -> dict:
    """Return the persisted drift report, recomputing only when it is stale.

    `get_learning_stats` is a GET handler. Recomputing on every call would add
    a COUNT plus a SELECT and then write `calibration_drift:v1` back, so a read
    endpoint would mutate state on each poll. The report is refreshed at most
    once per `max_age_seconds`.
    """
    try:
        from db.runtime_state import get_runtime_state

        cached = get_runtime_state("calibration_drift:v1")
    except Exception:
        cached = None

    if isinstance(cached, dict) and cached.get("generated_at"):
        try:
            generated = datetime.fromisoformat(str(cached["generated_at"]))
            if generated.tzinfo is None:
                generated = generated.replace(tzinfo=timezone.utc)
            age = (datetime.now(tz=timezone.utc) - generated).total_seconds()
        except (TypeError, ValueError):
            age = None
        if age is not None and 0 <= age < max_age_seconds:
            return cached

    return check_probability_drift()


def get_learning_stats() -> dict:
    """
    Primary read API for /api/learning/stats FastAPI endpoint.
    Returns latest insights from PAPER_FORWARD trades, plus current weights.
    """
    analyser = FeedbackAnalyser()
    insights = analyser.run()
    adapter  = WeightAdapter()
    weights  = adapter._load()
    total_trades = int(insights.get("overall", {}).get("total_trades", 0) or 0)

    # Count breakdown from DB
    incomplete_count = 0
    quarantined_count = 0
    try:
        from db.models import TradeOutcome
        session = _get_pg_session()
        try:
            incomplete_count = session.query(TradeOutcome).filter(
                TradeOutcome.environment == "LEGACY_INCOMPLETE"
            ).count()
        finally:
            session.close()
    except Exception:
        pass

    if total_trades <= 0:
        to_next_recalibration = ANALYSE_EVERY_N_TRADES
    else:
        to_next_recalibration = (ANALYSE_EVERY_N_TRADES - (total_trades % ANALYSE_EVERY_N_TRADES)) % ANALYSE_EVERY_N_TRADES

    ingest_health = _read_ingest_health()
    live_missing: Optional[int] = None
    try:
        from db.runtime_state import get_runtime_state
        pts = get_runtime_state("paper_trading_state:v1")
        if isinstance(pts, dict) and isinstance(pts.get("trades"), list):
            live_missing = _count_missing_paper_trades(pts["trades"])
    except Exception:
        live_missing = None

    missing_trades_count = (
        live_missing
        if live_missing is not None
        else int(ingest_health.get("missing_trades_count", 0) or 0)
    )
    last_ingest_error = ingest_health.get("last_error")
    ingest_health_payload = {
        "last_error": last_ingest_error,
        "last_error_at": ingest_health.get("last_error_at"),
        "last_success_at": ingest_health.get("last_success_at"),
        "last_backfill_at": ingest_health.get("last_backfill_at"),
        "missing_trades_count": missing_trades_count,
    }

    health = {
        "analyse_every_n_trades": ANALYSE_EVERY_N_TRADES,
        "trades_until_recalibration": to_next_recalibration,
        "state": _learning_state_label(total_trades),
        "canonical_sample_requirement": PAPER_TRADING_UNLOCK_MIN_TRADES,
        "genuine_forward_trades": total_trades,
        "legacy_incomplete_trades": incomplete_count,
        "bounds": [0.75, 1.25] if total_trades < 100 else [0.50, 1.75],
        "missing_trades_count": missing_trades_count,
        "last_ingest_error": last_ingest_error,
    }

    regime_weights = weights.get("regime_weights") or weights.get("weights_2d") or DEFAULT_REGIME_WEIGHTS_2D

    return {
        "insights":  insights,
        "weights":   weights,
        "weights_2d": regime_weights,
        "regime_matrix_stats": insights.get("regime_matrix_stats", {}),
        "session_phase_stats": insights.get("session_phase_stats", {}),
        "expectancy_metrics": insights.get("expectancy_metrics", {}),
        "calibration_drift": _cached_calibration_drift(),
        "learning_ingest_health": ingest_health_payload,
        "health":    health,
        "storage":   "postgresql" if _is_using_postgres() else "sqlite",
    }


def _get_cached_insights() -> dict:
    now_mono = time.monotonic()
    with _INSIGHTS_CACHE_LOCK:
        cached = _INSIGHTS_CACHE.get("data")
        age = now_mono - float(_INSIGHTS_CACHE.get("fetched_at", 0.0) or 0.0)
        if isinstance(cached, dict) and age < _INSIGHTS_CACHE_TTL_SEC:
            return cached
    try:
        data = FeedbackAnalyser().run(lookback=500)
    except Exception:
        data = _empty_insights()
    with _INSIGHTS_CACHE_LOCK:
        _INSIGHTS_CACHE["data"] = data
        _INSIGHTS_CACHE["fetched_at"] = time.monotonic()
    return data


def get_learning_policy_adjustments(
    strategy: str,
    regime: str = "UNKNOWN",
    *,
    direction: str = "",
    insights: Optional[dict] = None,
    journal: Any = None,
) -> dict[str, Any]:
    """
    Combine learned FeedbackAnalyser expectancy, TradeJournal adaptive thresholds,
    and MFE/MAE excursion diagnostics into an actionable signal-generation policy.

    - Negative EV proven (`expectancy < -0.15` at `n >= 10`) triggers graceful
      score/confidence penalties (and `suppress=True` on severe negative EV).
    - `TradeJournal.get_adaptive_thresholds()` provides per-(regime, direction)
      quality threshold deltas.
    - `TradeJournal.get_mfe_mae_diagnostics()` maps `TIGHTEN_TP` -> `tp_scale=0.85`
      and `EXPAND_TP` -> `tp_scale=1.15`.
    """
    norm_strategy = _normalise_signal_type(strategy)
    norm_regime = str(regime or "UNKNOWN").upper().strip() or "UNKNOWN"
    norm_dir = str(direction or "").upper().strip()

    ins = insights if isinstance(insights, dict) else _get_cached_insights()
    cell_stats = (ins.get("regime_matrix_stats") or {}).get(norm_regime, {}).get(norm_strategy, {})
    strat_stats = (ins.get("signal_type_stats") or {}).get(norm_strategy, {})

    cell_trades = int(cell_stats.get("trades", 0) or 0)
    cell_ev = float(cell_stats.get("expectancy", 0.0) or 0.0)
    if cell_trades < 10 and int(strat_stats.get("trades", 0) or 0) >= 10:
        eval_trades = int(strat_stats.get("trades", 0) or 0)
        eval_ev = float(strat_stats.get("expectancy", 0.0) or 0.0)
        eval_wr = float(strat_stats.get("win_rate", 50.0) or 50.0)
    else:
        eval_trades = cell_trades
        eval_ev = cell_ev
        eval_wr = float(cell_stats.get("win_rate", 50.0) or 50.0)

    negative_ev_proven = (eval_trades >= 10 and eval_ev < -0.15)
    suppress = (eval_trades >= 15 and eval_ev < -0.35)

    score_multiplier = 1.0
    score_penalty = 0.0
    confidence_penalty = 0.0
    ev_threshold_delta = 0
    if negative_ev_proven:
        score_multiplier = 0.80 if not suppress else 0.65
        score_penalty = -8.0 if not suppress else -14.0
        confidence_penalty = 8.0 if not suppress else 15.0
        ev_threshold_delta = 5 if not suppress else 10

    adaptive_map: dict[str, int] = {}
    mfe_mae: dict[str, Any] = {}
    try:
        if journal is None:
            from agents.analytics.trade_journal import get_journal
            journal = get_journal()
        if journal is not None:
            adaptive_map = journal.get_adaptive_thresholds() or {}
            mfe_mae = journal.get_mfe_mae_diagnostics() or {}
    except Exception as exc:
        log.debug("Learning policy journal lookup skipped: %s", exc)

    adaptive_delta = 0
    if norm_dir in ("LONG", "SHORT"):
        adaptive_delta = int(adaptive_map.get(f"{norm_regime}_{norm_dir}", 0) or 0)
    else:
        cand_deltas = [
            int(adaptive_map.get(f"{norm_regime}_LONG", 0) or 0),
            int(adaptive_map.get(f"{norm_regime}_SHORT", 0) or 0),
        ]
        # Prefer tightening if either side demands tightening, else best loosening
        adaptive_delta = max(cand_deltas) if any(d > 0 for d in cand_deltas) else min(cand_deltas)

    tp_advice = str(mfe_mae.get("tp_tuning_advice") or "INSUFFICIENT_DATA")
    sl_advice = str(mfe_mae.get("sl_buffer_advice") or "INSUFFICIENT_DATA")
    tp_scale = 0.85 if tp_advice == "TIGHTEN_TP" else (1.15 if tp_advice == "EXPAND_TP" else 1.0)
    sl_scale = 0.90 if sl_advice == "TIGHTEN_SL" else 1.0

    total_q_delta = int(adaptive_delta + ev_threshold_delta)
    policy_reason = ""
    if suppress:
        policy_reason = f"NEGATIVE_EV_SUPPRESSED ({norm_strategy}/{norm_regime} EV={eval_ev:+.2f}R n={eval_trades})"
    elif negative_ev_proven:
        policy_reason = f"NEGATIVE_EV_TIGHTENED ({norm_strategy}/{norm_regime} EV={eval_ev:+.2f}R n={eval_trades})"
    elif total_q_delta > 0:
        policy_reason = f"ADAPTIVE_THRESHOLD_TIGHTENED (+{total_q_delta} for {norm_regime})"

    return {
        "strategy": norm_strategy,
        "regime": norm_regime,
        "quality_threshold_delta": total_q_delta,
        "adaptive_threshold_delta": int(adaptive_delta),
        "penalty": float(max(0, total_q_delta)),
        "reason": policy_reason,
        "score_multiplier": round(score_multiplier, 3),
        "score_penalty": round(score_penalty, 2),
        "confidence_penalty": round(confidence_penalty, 2),
        "negative_ev_proven": negative_ev_proven,
        "suppress": suppress,
        "tp_scale": tp_scale,
        "sl_scale": sl_scale,
        "tp_tuning_advice": tp_advice,
        "sl_buffer_advice": sl_advice,
        "sample_trades": eval_trades,
        "sample_expectancy": round(eval_ev, 3),
        "sample_win_rate": round(eval_wr, 1),
        "adaptive_thresholds": adaptive_map,
    }


def get_recent_outcomes(limit: int = 100) -> list[dict]:
    """Return recent trade outcomes for the dashboard table."""
    try:
        from db.models import TradeOutcome
        session = _get_pg_session()
        try:
            rows = session.query(TradeOutcome).filter(
                ~TradeOutcome.symbol.like("TEST%"),
                ~TradeOutcome.symbol.like("MOCK%"),
                ~TradeOutcome.symbol.like("DEMO%"),
                ~TradeOutcome.symbol.like("SIM_%"),
            ).order_by(TradeOutcome.id.desc()).limit(limit).all()
            return [
                {
                    "id": r.id,
                    "trade_id": r.trade_id,
                    "symbol": r.symbol,
                    "direction": r.direction,
                    "signal_type": r.signal_type,
                    "regime": r.regime,
                    "rsi_at_entry": r.rsi_at_entry,
                    "volume_above_avg": r.volume_above_avg,
                    "pnl_pct": r.pnl_pct,
                    "result": r.result,
                    "closed_at": r.closed_at,
                    "confidence": r.confidence,
                    "exit_reason": r.exit_reason,
                    "environment": r.environment,
                    "asset_class": r.asset_class,
                }
                for r in rows
            ]
        finally:
            session.close()
    except Exception as exc:
        log.error("get_recent_outcomes failed: %s", exc)
        return []


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _normalise_signal_type(raw: str) -> str:
    raw = (raw or "").upper().strip()
    if not raw or raw in ("AUTONOMOUS", "AUTONOMOUS_V1", "UNKNOWN", "COMBINED", "MULTI"):
        return "COMBINED"

    mapping = {
        "RSI": "RSI_BOUNCE", "RSI_BOUNCE": "RSI_BOUNCE",
        "RSI_OVERSOLD": "RSI_BOUNCE", "RSI_OVERBOUGHT": "RSI_BOUNCE",
        "MACD": "MACD_CROSS", "MACD_CROSS": "MACD_CROSS",
        "MACD_HIST": "MACD_CROSS",
        "BREAKOUT": "BREAKOUT", "BREAK": "BREAKOUT", "DONCHIAN": "BREAKOUT",
        "EMA": "EMA_CROSS", "EMA_CROSS": "EMA_CROSS", "EMA20_CROSS": "EMA_CROSS",
        "EMA50_CROSS": "EMA_CROSS",
        "DIV": "DIVERGENCE", "DIVERGENCE": "DIVERGENCE",
        "BULLISH_DIV": "DIVERGENCE", "BEARISH_DIV": "DIVERGENCE",
        "HIDDEN_BULLISH": "DIVERGENCE", "HIDDEN_BEARISH": "DIVERGENCE",
        "VOLUME": "VOLUME_SPIKE", "VOLUME_SPIKE": "VOLUME_SPIKE",
        "ORB": "ORB", "OPENING_RANGE": "ORB", "OPENING_RANGE_BREAKOUT": "ORB",
        "VWAP": "VWAP", "VWAP_BOUNCE": "VWAP", "VWAP_RECLAIM": "VWAP",
        "PULLBACK": "PULLBACK", "MEAN_REVERSION": "PULLBACK",
        "SUPERTREND": "SUPERTREND",
    }
    if raw in mapping:
        return mapping[raw]

    for prefix, canonical in (
        ("RSI", "RSI_BOUNCE"),
        ("MACD", "MACD_CROSS"),
        ("BREAK", "BREAKOUT"),
        ("EMA", "EMA_CROSS"),
        ("DIV", "DIVERGENCE"),
        ("VOLUME", "VOLUME_SPIKE"),
        ("ORB", "ORB"),
        ("VWAP", "VWAP"),
        ("PULLBACK", "PULLBACK"),
        ("SUPERTREND", "SUPERTREND"),
    ):
        if raw.startswith(prefix):
            return canonical

    return "COMBINED"


def _calculate_expectancy_metrics(group: list[dict]) -> dict:
    """
    Calculates profit factor and mathematical expectancy (EV) for a group of trades.
    EV = (WinRate * AvgWin) - (LossRate * AvgLoss)
    """
    if not group:
        return {
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "profit_factor": 1.0,
            "expectancy": 0.0,
            "weighted_expectancy": 0.0,
        }
    wins = [t for t in group if t.get("result") == "WIN"]
    losses = [t for t in group if t.get("result") == "LOSS"]
    total_count = len(group)

    win_pnls = [float(t.get("pnl_pct", 0.0)) for t in wins if float(t.get("pnl_pct", 0.0)) > 0]
    loss_pnls = [abs(float(t.get("pnl_pct", 0.0))) for t in losses if float(t.get("pnl_pct", 0.0)) < 0]

    avg_win = round(sum(win_pnls) / len(win_pnls), 2) if win_pnls else 0.0
    avg_loss = round(sum(loss_pnls) / len(loss_pnls), 2) if loss_pnls else 0.0

    sum_wins = sum(win_pnls)
    sum_losses = sum(loss_pnls)
    if sum_losses > 0:
        profit_factor = round(sum_wins / sum_losses, 2)
    elif sum_wins > 0:
        profit_factor = round(sum_wins, 2)
    else:
        profit_factor = 1.0

    win_rate_dec = len(wins) / total_count if total_count else 0.0
    loss_rate_dec = len(losses) / total_count if total_count else 0.0
    expectancy = round((win_rate_dec * avg_win) - (loss_rate_dec * avg_loss), 2)

    total_weight = sum(float(t.get("_w", 1.0)) for t in group)
    weighted_wins = sum(float(t.get("_w", 1.0)) for t in wins)
    weighted_losses = max(0.0, total_weight - weighted_wins)
    weighted_wr_dec = _safe_div(weighted_wins, total_weight)
    weighted_loss_dec = _safe_div(weighted_losses, total_weight)
    weighted_expectancy = round((weighted_wr_dec * avg_win) - (weighted_loss_dec * avg_loss), 2)

    return {
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "profit_factor": profit_factor,
        "expectancy": expectancy,
        "weighted_expectancy": weighted_expectancy,
    }


def _group_win_rate(trades: list[dict], key: str) -> dict:
    groups: dict[str, list] = {}
    for t in trades:
        val = str(t.get(key) or "UNKNOWN").upper()
        groups.setdefault(val, []).append(t)

    result = {}
    for val, group in groups.items():
        wins = [t for t in group if t["result"] == "WIN"]
        total_weight = sum(float(t.get("_w", 1.0)) for t in group)
        weighted_wins = sum(float(t.get("_w", 1.0)) for t in wins)
        weighted_pnl = sum(float(t.get("pnl_pct", 0.0)) * float(t.get("_w", 1.0)) for t in group)
        ev_metrics = _calculate_expectancy_metrics(group)
        result[val] = {
            "trades":   len(group),
            "wins":     len(wins),
            "weighted_trades": round(total_weight, 2),
            "win_rate": round(_safe_div(weighted_wins, total_weight) * 100, 1),
            "win_rate_unweighted": round(len(wins) / len(group) * 100, 1) if group else 0,
            "avg_pnl":  round(_safe_div(weighted_pnl, total_weight), 2),
            "avg_pnl_unweighted": round(sum(float(t.get("pnl_pct", 0.0)) for t in group) / len(group), 2) if group else 0,
            "avg_win":  ev_metrics["avg_win"],
            "avg_loss": ev_metrics["avg_loss"],
            "profit_factor": ev_metrics["profit_factor"],
            "expectancy": ev_metrics["expectancy"],
            "weighted_expectancy": ev_metrics["weighted_expectancy"],
        }
    return result


def _rsi_zone_analysis(trades: list[dict]) -> dict:
    zones = {
        "oversold (<30)":    [],
        "mild_bull (30-50)": [],
        "mild_bear (50-70)": [],
        "overbought (>70)":  [],
        "unknown":           [],
    }
    for t in trades:
        rsi = t.get("rsi_at_entry")
        if rsi is None or rsi <= 0.0:
            zones["unknown"].append(t)
        elif rsi < 30:
            zones["oversold (<30)"].append(t)
        elif rsi < 50:
            zones["mild_bull (30-50)"].append(t)
        elif rsi < 70:
            zones["mild_bear (50-70)"].append(t)
        else:
            zones["overbought (>70)"].append(t)

    out = {}
    for zone, g in zones.items():
        total_weight = sum(float(t.get("_w", 1.0)) for t in g)
        weighted_wins = sum(float(t.get("_w", 1.0)) for t in g if t["result"] == "WIN")
        raw_win_rate = round(sum(1 for t in g if t["result"] == "WIN") / len(g) * 100, 1) if g else 0
        out[zone] = {
            "trades": len(g),
            "weighted_trades": round(total_weight, 2),
            "win_rate": round(_safe_div(weighted_wins, total_weight) * 100, 1),
            "win_rate_unweighted": raw_win_rate,
        }
    return out


def _stats_block(group: list[dict]) -> dict:
    if not group:
        return {
            "trades": 0, "wins": 0, "weighted_trades": 0, "win_rate": 0, "win_rate_unweighted": 0, "avg_pnl": 0,
            "avg_pnl_unweighted": 0, "avg_win": 0.0, "avg_loss": 0.0, "profit_factor": 1.0,
            "expectancy": 0.0, "weighted_expectancy": 0.0
        }
    wins = [t for t in group if t["result"] == "WIN"]
    total_weight = sum(float(t.get("_w", 1.0)) for t in group)
    weighted_wins = sum(float(t.get("_w", 1.0)) for t in wins)
    weighted_pnl = sum(float(t.get("pnl_pct", 0.0)) * float(t.get("_w", 1.0)) for t in group)
    ev_metrics = _calculate_expectancy_metrics(group)
    return {
        "trades":   len(group),
        "wins":     len(wins),
        "weighted_trades": round(total_weight, 2),
        "win_rate": round(_safe_div(weighted_wins, total_weight) * 100, 1),
        "win_rate_unweighted": round(len(wins) / len(group) * 100, 1),
        "avg_pnl":  round(_safe_div(weighted_pnl, total_weight), 2),
        "avg_pnl_unweighted": round(sum(float(t.get("pnl_pct", 0.0)) for t in group) / len(group), 2),
        "avg_win":  ev_metrics["avg_win"],
        "avg_loss": ev_metrics["avg_loss"],
        "profit_factor": ev_metrics["profit_factor"],
        "expectancy": ev_metrics["expectancy"],
        "weighted_expectancy": ev_metrics["weighted_expectancy"],
    }


def _empty_insights() -> dict:
    return {
        "signal_type_stats":  {},
        "regime_stats":       {},
        "rsi_zone_stats":     {},
        "volume_stats":       {"above_avg": {"trades": 0}, "below_avg": {"trades": 0}},
        "session_phase_stats": {},
        "regime_matrix_stats": {},
        "expectancy_metrics": {
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "profit_factor": 1.0,
            "expectancy": 0.0,
            "weighted_expectancy": 0.0,
        },
        "confidence_band_stats": {},
        "confidence_calibration": {
            "is_monotonic": False,
            "high_minus_low": 0,
            "status": "NO_DATA",
        },
        "overall":            {
            "total_trades": 0,
            "effective_trades": 0,
            "win_rate": 0,
            "win_rate_unweighted": 0,
            "avg_pnl_pct": 0,
            "avg_pnl_pct_unweighted": 0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "profit_factor": 1.0,
            "expectancy": 0.0,
            "weighted_expectancy": 0.0,
            "model_accuracy": 0,
            "reliability_score": 0,
        },
        "best_signal_type":   "—",
        "worst_signal_type":  "—",
        "best_regime":        "—",
        "optimal_rsi_zone":   "—",
        "insights_at":        datetime.now(tz=_IST).isoformat(),
    }


def get_multi_market_learning_status() -> dict[str, Any]:
    """Return honest per-market self-learning status across all 6 Market Terminals."""
    min_trades = int(PAPER_TRADING_UNLOCK_MIN_TRADES)
    try:
        from agents.ai_engine.ml_promotion_gate import load_active_ml_gate, load_active_crypto_ml_gate
        ml_gate = load_active_ml_gate()
        crypto_ml_gate = load_active_crypto_ml_gate()
    except Exception as exc:
        ml_gate = {
            "approved": False,
            "ml_weight": 0.0,
            "badge": "ML Gated (status error)",
            "reasons": [str(exc)],
            "metrics": {},
        }
        crypto_ml_gate = dict(ml_gate)

    crypto_weights_snapshot = WeightAdapter().get_market_snapshot("CRYPTO")

    saved_weights = {}
    try:
        if _WEIGHTS_PATH.exists():
            saved_weights = json.loads(_WEIGHTS_PATH.read_text(encoding="utf-8"))
    except Exception:
        saved_weights = {}

    db_pf_by_bucket: dict[str, list[float]] = {b: [] for b in MARKET_BUCKETS}
    db_inc_by_bucket: dict[str, int] = {b: 0 for b in MARKET_BUCKETS}
    db_error: Optional[str] = None
    try:
        from db.models import TradeOutcome
        session = _get_pg_session()
        try:
            rows = session.query(TradeOutcome).filter(
                ~TradeOutcome.symbol.like("TEST%"),
                ~TradeOutcome.symbol.like("MOCK%"),
                ~TradeOutcome.symbol.like("DEMO%"),
                ~TradeOutcome.symbol.like("SIM_%"),
            ).all()
            for r in rows:
                b = classify_market_bucket(
                    asset_class=getattr(r, "asset_class", None),
                    symbol=str(getattr(r, "symbol", "") or ""),
                    signal_type=str(getattr(r, "signal_type", "") or ""),
                )
                env = str(getattr(r, "environment", "") or "")
                if env == "PAPER_FORWARD":
                    db_pf_by_bucket[b].append(float(getattr(r, "pnl_pct", 0.0) or 0.0))
                elif env == "LEGACY_INCOMPLETE":
                    db_inc_by_bucket[b] += 1
        finally:
            session.close()
    except Exception as exc:
        db_error = str(exc)

    alert_active: dict[str, int] = {b: 0 for b in MARKET_BUCKETS}
    alert_closed: dict[str, int] = {b: 0 for b in MARKET_BUCKETS}
    try:
        from agents.execution.signal_lifecycle import list_paper_alerts
        al_data = list_paper_alerts(limit=50)
        for a in (al_data.get("alerts") or []):
            b = classify_market_bucket(
                asset_class=a.get("market"),
                symbol=str(a.get("symbol") or ""),
                signal_type=str(a.get("strategy_variant") or ""),
            )
            if a.get("status") in ("PENDING", "ACTIVE", "TP1_HIT"):
                alert_active[b] += 1
            else:
                alert_closed[b] += 1
    except Exception as exc:
        log.debug("Multi-market alert counts unavailable: %s", exc)

    feed_map = {
        "ORDERBLOCK": "YAHOO_CHART_V8 (delayed)",
        "FNO": "YAHOO_CHART_V8 (index proxy, delayed)",
        "CRYPTO": "BINANCE_SPOT (live completed)",
        "FOREX": "YAHOO_CHART_V8 (delayed)",
        "COMMODITY": "YAHOO_CHART_V8 (proxy, delayed)",
        "INDEX_MOVERS": "YAHOO_CHART_V8 (delayed)",
    }

    markets: list[dict[str, Any]] = []
    total_pf = 0
    for b in MARKET_BUCKETS:
        pnls = db_pf_by_bucket[b]
        n = len(pnls)
        total_pf += n
        wins = sum(1 for p in pnls if p > 0)
        b_gate = crypto_ml_gate if b == "CRYPTO" else ml_gate
        b_snap = WeightAdapter().get_market_snapshot(b)
        markets.append({
            "bucket": b,
            "label": MARKET_BUCKET_LABELS[b],
            "paper_forward_trades": n,
            "legacy_incomplete_trades": db_inc_by_bucket[b],
            "unlock_min_trades": min_trades,
            "learning_state": _learning_state_label(n),
            "win_rate_pct": round(wins / n * 100.0, 1) if n > 0 else None,
            "avg_pnl_pct": round(sum(pnls) / n, 3) if n > 0 else None,
            "active_alerts": alert_active[b],
            "closed_alerts": alert_closed[b],
            "auto_feed_connected": True,
            "bar_feed": feed_map[b],
            "ml_gate_approved": bool(b_gate.get("approved")),
            "ml_gate_badge": str(b_gate.get("badge") or "ML Gated"),
            "store_key": b_snap.get("store_key"),
            "weights_updated_at": b_snap.get("updated_at"),
            "weights_bounds": b_snap.get("bounds"),
        })

    # Attach optional weight history, drift report, champion-challenger & experience store summary
    weight_history: list[dict[str, Any]] = []
    try:
        from db.runtime_state import get_runtime_state
        wh = get_runtime_state(WEIGHT_HISTORY_STATE_KEY)
        if isinstance(wh, dict) and isinstance(wh.get("entries"), list):
            weight_history = list(wh["entries"])[:12]
    except Exception:
        weight_history = []

    drift_report: dict[str, Any] = {"status": "INSUFFICIENT_DATA", "action": "INSUFFICIENT_DATA", "markets": {}}
    try:
        from agents.analytics.drift_monitor import build_drift_report
        drift_report = build_drift_report("ALL")
    except Exception as exc:
        drift_report = {"status": "UNAVAILABLE", "error": str(exc), "markets": {}}

    cc_status: dict[str, Any] = {}
    try:
        from agents.ai_engine.champion_challenger import all_model_ledgers_status
        cc_status = all_model_ledgers_status()
    except Exception as exc:
        cc_status = {"error": str(exc)}

    exp_summary: dict[str, Any] = {"available": False, "actual_paper": 0, "shadow_replay": 0, "failure_tags": {}}
    try:
        from agents.ai_engine.shadow_evaluator import get_shadow_evaluator
        exp_summary = get_shadow_evaluator().get_experience_summary()
    except Exception:
        pass

    model_diagnostics: dict[str, Any] = {}
    for label, meta_p in (("nse", Path("models/model_meta.json")), ("crypto", Path("crypto_models/model_meta.json"))):
        try:
            if meta_p.exists():
                md = json.loads(meta_p.read_text(encoding="utf-8"))
                model_diagnostics[label] = {
                    "brier_score": md.get("brier_score"),
                    "brier_skill_score": md.get("brier_skill_score"),
                    "log_loss": md.get("log_loss"),
                    "ece": md.get("expected_calibration_error"),
                    "oos_samples": md.get("oos_sample_count"),
                    "oos_accuracy": md.get("oos_accuracy"),
                    "oos_base_rate": md.get("oos_base_rate"),
                    "meta_degenerate": bool(md.get("meta_degenerate")),
                    "calibrator_degenerate": bool(md.get("calibrator_degenerate")),
                    "trained_at": md.get("trained_at"),
                    "reliability_bins": md.get("reliability_bins") or [],
                }
        except Exception:
            pass

    return {
        "status": "ok" if db_error is None else "degraded",
        "db_error": db_error,
        "paper_only": True,
        "unlock_min_trades": min_trades,
        "total_paper_forward_trades": total_pf,
        "weights_snapshot": {
            "learning_state": saved_weights.get("_learning_state", "COLD_START"),
            "total_trades": saved_weights.get("_total_trades", 0),
            "updated_at": saved_weights.get("_updated_at"),
            "bounds": saved_weights.get("_bounds", [1.0, 1.0]),
        },
        "crypto_weights_snapshot": crypto_weights_snapshot,
        "ml_gate": ml_gate,
        "crypto_ml_gate": crypto_ml_gate,
        "model_diagnostics": model_diagnostics,
        "drift_report": drift_report,
        "champion_challenger": cc_status,
        "experience_store": exp_summary,
        "weight_history": weight_history,
        "markets": markets,
        "updated_at": datetime.now(tz=_IST).isoformat(),
    }


def _attach_recency_weights(trades: list[dict], half_life: int = RECENCY_HALF_LIFE_TRADES) -> None:
    hl = max(1, int(half_life))
    for idx, t in enumerate(trades):
        t["_w"] = float(0.5 ** (idx / hl))


def _safe_div(num: float, den: float) -> float:
    if den <= 0:
        return 0.0
    return float(num) / float(den)


def _learning_state_label(total_trades: int) -> str:
    if total_trades >= 200:
        return "MATURE"
    if total_trades >= 80:
        return "WARMING_UP"
    if total_trades >= PAPER_TRADING_UNLOCK_MIN_TRADES:
        return "EARLY"
    return "COLD_START"


def _confidence_band_analysis(trades: list[dict]) -> dict:
    bands = {
        "60-70": (60.0, 70.0),
        "70-80": (70.0, 80.0),
        "80-90": (80.0, 90.0),
        "90+": (90.0, None),
    }
    out: dict[str, dict] = {}
    for label, (lo, hi) in bands.items():
        if hi is None:
            group = [t for t in trades if float(t.get("confidence", 0.0) or 0.0) >= lo]
        else:
            group = [
                t for t in trades
                if lo <= float(t.get("confidence", 0.0) or 0.0) < hi
            ]
        wins = [t for t in group if t.get("result") == "WIN"]
        total_weight = sum(float(t.get("_w", 1.0)) for t in group)
        weighted_wins = sum(float(t.get("_w", 1.0)) for t in wins)
        out[label] = {
            "trades": len(group),
            "weighted_trades": round(total_weight, 2),
            "win_rate": round(_safe_div(weighted_wins, total_weight) * 100, 1),
            "win_rate_unweighted": round(_safe_div(len(wins), len(group)) * 100, 1),
        }
    return out


def _confidence_calibration_summary(bands: dict) -> dict:
    order = ["60-70", "70-80", "80-90", "90+"]
    series = [
        float((bands.get(k) or {}).get("win_rate", 0.0) or 0.0)
        for k in order
        if int((bands.get(k) or {}).get("trades", 0) or 0) > 0
    ]
    if len(series) < 2:
        return {
            "is_monotonic": False,
            "high_minus_low": 0,
            "status": "NO_DATA",
        }

    monotonic = all(series[i] >= series[i - 1] for i in range(1, len(series)))
    spread = round(series[-1] - series[0], 1)
    if monotonic and spread >= 5.0:
        status = "CALIBRATED"
    elif spread >= 0:
        status = "WEAK_CALIBRATION"
    else:
        status = "MISALIGNED"
    return {
        "is_monotonic": monotonic,
        "high_minus_low": spread,
        "status": status,
    }
