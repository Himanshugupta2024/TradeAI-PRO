"""
Unified Mark-to-Market Valuation & Quote Resolution Service for TradeAI PRO.

Ensures /api/portfolio, /api/paper/open, and /api/dashboard/overview all share
a single authoritative, venue-aware mark-to-market pricing pipeline.
Never silently presents entry price as current quote or missing valuation as zero P&L.
Exposes stale status, missing symbol counts, and complete currency attribution.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Dict, Any, List, Optional
import pandas as pd

from config.logger import get_logger
from agents.execution.currency import FXRateService, resolve_instrument_identity, to_decimal, quantize_inr
from db.runtime_state import get_runtime_state

log = get_logger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

# Freshness budgets. During the NSE session a 30-minute-old tick is stale;
# after the close the last session's bar is legitimately the newest data, so
# the budget widens instead of flagging every position as stale overnight.
NSE_OPEN_MAX_AGE_SEC = 30 * 60
NSE_CLOSED_MAX_AGE_SEC = 18 * 60 * 60
NSE_WEEKEND_MAX_AGE_SEC = 90 * 60 * 60
CRYPTO_MAX_AGE_SEC = 90 * 60
MAX_STALE_REFETCH = 8


def _coerce_timestamp(value):
    """Parse a bar timestamp defensively; naive values are assumed IST."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=IST)
    return value


def _timestamp_iso(value):
    parsed = _coerce_timestamp(value)
    return parsed.isoformat() if parsed else None


def _quote_age_seconds(timestamp, now=None):
    parsed = _coerce_timestamp(timestamp)
    if parsed is None:
        return None
    reference = now or datetime.now(timezone.utc)
    return max((reference - parsed).total_seconds(), 0.0)


def _is_crypto_symbol(symbol: str) -> bool:
    """Return True for any Crypto symbol format (BTC/USDT, DOGEUSDT, ETH-USDT, etc.)."""
    asset_class, _, _ = resolve_instrument_identity(symbol)
    return asset_class == "CRYPTO"


def _crypto_norm_key(symbol: str) -> str:
    if not _is_crypto_symbol(symbol):
        return ""
    clean = str(symbol or "").strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    return clean if clean and clean.isalnum() else ""


def _lookup_quote(symbol: str, quote_map: Dict[str, Any]) -> Any:
    """Exact lookup first, then slashed/unslashed alias lookup for Crypto symbols."""
    if symbol in quote_map:
        return quote_map[symbol]
    norm = _crypto_norm_key(symbol)
    if not norm:
        return None
    for key, val in quote_map.items():
        if _crypto_norm_key(key) == norm:
            return val
    return None


def _stale_threshold_seconds(symbol, now=None):
    if "/" in str(symbol) or _is_crypto_symbol(symbol):
        return CRYPTO_MAX_AGE_SEC
    reference = (now or datetime.now(timezone.utc)).astimezone(IST)
    minutes = reference.hour * 60 + reference.minute
    try:
        from agents.market_intelligence.nse_holidays import is_holiday
        if is_holiday(reference.date()):
            return NSE_WEEKEND_MAX_AGE_SEC
    except Exception:
        pass
    if reference.weekday() < 5 and (9 * 60 + 15) <= minutes <= (15 * 60 + 30):
        return NSE_OPEN_MAX_AGE_SEC
    if reference.weekday() >= 5:
        return NSE_WEEKEND_MAX_AGE_SEC
    return NSE_CLOSED_MAX_AGE_SEC


def _assess_quote(symbol, close, high, low, source, timestamp, now=None):
    """Build a quote dict with a *real* age and freshness verdict."""
    age = _quote_age_seconds(timestamp, now=now)
    stale = age is not None and age > _stale_threshold_seconds(symbol, now=now)
    return {
        "close": close,
        "high": high,
        "low": low,
        "source": source,
        "timestamp": _timestamp_iso(timestamp) or (now or datetime.now(timezone.utc)).isoformat(),
        "age_seconds": round(age, 1) if age is not None else None,
        "is_verified": age is not None,
        "is_stale": bool(stale),
    }


async def resolve_open_trades_valuation(engine, svc, *, refresh_stale: bool = False) -> Dict[str, Any]:
    """
    Compute unified mark-to-market valuation across all open positions.
    Reused identically across /api/paper/open, /api/portfolio, and /api/dashboard/overview.
    """
    open_trades = list(engine.open_trades) if engine else []
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()

    if not open_trades:
        pers_cap = float(engine.capital) if engine else 100000.0
        init_cap = float(engine.initial_capital) if engine else 100000.0
        realized_total = 0.0
        auth_cash = pers_cap
        if engine:
            from agents.analytics.equity_ledger import build_equity_ledger

            closed_all = [t for t in engine.trades if t.status != "OPEN"]
            led = build_equity_ledger(
                initial_capital=init_cap,
                closed_trades=closed_all,
                capital_events=getattr(engine, "capital_events", None),
                unrealized_pnl=0.0,
            )
            auth_cash = float(led["cash_equity"])
            realized_total = float(led["net_realized_pnl"])
        return {
            "open_trades": [],
            "summary": {
                "initial_capital": round(init_cap, 2),
                "cash_capital": round(auth_cash, 2),
                "persisted_capital": round(pers_cap, 2),
                "total_equity": round(auth_cash, 2),
                "unrealized_pnl": 0.0,
                "realized_pnl": round(realized_total, 2),
                "deployed_margin": 0.0,
                "free_cash": round(auth_cash, 2),
                "open_positions": 0,
                "missing_quotes_count": 0,
                "stale_quotes_count": 0,
                "unpriced_quotes_count": 0,
                "valuation_status": "COMPLETE",
                "valued_at": now_iso,
            },
        }

    # 1. Gather all existing in-memory quotes, with their real bar timestamps
    quotes: Dict[str, Dict[str, Any]] = {}
    if svc and hasattr(svc, "_market_data"):
        for sym, d in svc._market_data.items():
            if isinstance(d, pd.DataFrame) and not d.empty and "close" in d.columns:
                last_r = d.iloc[-1]
                quotes[sym] = _assess_quote(
                    sym,
                    float(last_r["close"]),
                    float(last_r.get("high", last_r["close"])),
                    float(last_r.get("low", last_r["close"])),
                    "IN_MEMORY_FEED",
                    last_r.get("timestamp") if "timestamp" in d.columns else None,
                    now=now_utc,
                )
            elif isinstance(d, dict) and "close" in d:
                quotes[sym] = _assess_quote(
                    sym,
                    float(d["close"]),
                    float(d.get("high", d["close"])),
                    float(d.get("low", d["close"])),
                    "IN_MEMORY_FEED",
                    d.get("timestamp"),
                    now=now_utc,
                )

    # 2. Check latest market snapshot in runtime_state for missing symbols
    missing_syms = [t.symbol for t in open_trades if _lookup_quote(t.symbol, quotes) is None]
    if missing_syms:
        try:
            snap = get_runtime_state("latest_market_snapshot", {}) or {}
            snap_prices = snap.get("prices", {})
            for sym in missing_syms:
                sp = _lookup_quote(sym, snap_prices)
                if isinstance(sp, dict):
                    ts = snap.get("timestamp") or sp.get("timestamp") or now_iso
                    quotes[sym] = _assess_quote(
                        sym,
                        float(sp.get("close", 0.0)),
                        float(sp.get("high", sp.get("close", 0.0))),
                        float(sp.get("low", sp.get("close", 0.0))),
                        "RUNTIME_SNAPSHOT",
                        ts,
                        now=now_utc,
                    )
        except Exception as snap_err:
            log.debug("Snapshot price resolution skipped: %s", snap_err)

    # 3. Resolve missing symbols (and stale ones when the caller asks for a
    #    live refresh) via bounded async lookups. Refreshing is opt-in because
    #    it costs network latency and must not slow down the overview endpoint.
    refresh_syms = []
    for t in open_trades:
        existing_q = _lookup_quote(t.symbol, quotes)
        if (
            existing_q is None
            or existing_q["close"] <= 0
            or (refresh_stale and existing_q.get("is_stale"))
        ):
            refresh_syms.append(t.symbol)
    refresh_syms = refresh_syms[:MAX_STALE_REFETCH]
    if refresh_syms:
        async def _guarded_quote(symbol: str):
            try:
                return await asyncio.wait_for(_fetch_single_quote(symbol), timeout=3.0)
            except Exception as exc:
                log.debug("Quote refresh failed for %s: %s", symbol, exc)
                return {}

        results = await asyncio.gather(
            *[_guarded_quote(sym) for sym in refresh_syms],
            return_exceptions=True,
        )
        for sym, res in zip(refresh_syms, results):
            if isinstance(res, dict) and res.get("close", 0.0) > 0:
                quotes[sym] = _assess_quote(
                    sym,
                    float(res["close"]),
                    float(res.get("high", res["close"])),
                    float(res.get("low", res["close"])),
                    str(res.get("source") or "LIVE_FETCH"),
                    res.get("timestamp"),
                    now=now_utc,
                )

    # 4. Perform valuation and enrichment across all open trades
    fx_svc = FXRateService.get_instance()
    enriched_trades = []
    total_unrealized_inr_d = Decimal("0")
    total_deployed_margin_inr_d = Decimal("0")
    missing_quotes_count = 0

    def _is_market_session_open(symbol: str, dt_utc: datetime) -> bool:
        if "/" in str(symbol) or _is_crypto_symbol(symbol):
            return True  # 24/7 crypto
        ref_ist = dt_utc.astimezone(IST)
        try:
            from agents.market_intelligence.nse_holidays import is_holiday
            if is_holiday(ref_ist.date()):
                return False
        except Exception:
            pass
        mins = ref_ist.hour * 60 + ref_ist.minute
        return ref_ist.weekday() < 5 and (9 * 60 + 15) <= mins <= (15 * 60 + 30)

    for t in open_trades:
        sym = t.symbol
        asset_class, quote_curr, base_curr = resolve_instrument_identity(sym)
        is_long = t.direction in ("LONG", "BUY")
        entry = float(t.entry_price)
        qty = float(t.quantity)

        # Quote resolution check
        q = _lookup_quote(sym, quotes)
        if q and q.get("close", 0.0) > 0:
            ltp = float(q["close"])
            quote_source = q.get("source", "UNKNOWN")
            quote_ts = q.get("timestamp", now_iso)
            quote_age = q.get("age_seconds")
            is_stale = bool(q.get("is_stale", False))
            is_entry_fallback = False

            # F03: Distinguish LIVE from LAST_SESSION_EOD / REFERENCE
            if is_stale:
                quote_status = "STALE"
            elif not _is_market_session_open(sym, now_utc):
                quote_status = "LAST_SESSION_EOD"
            elif quote_age is not None and quote_age > NSE_OPEN_MAX_AGE_SEC:
                quote_status = "REFERENCE"
            else:
                quote_status = "LIVE" if q.get("is_verified", True) else "UNVERIFIED"
        else:
            # Explicit entry fallback with transparency
            ltp = entry
            quote_source = "ENTRY_FALLBACK"
            quote_ts = now_iso
            quote_age = None
            is_stale = True
            is_entry_fallback = True
            quote_status = "UNPRICED"
            missing_quotes_count += 1

        # Native PnL (Decimal arithmetic to avoid float drift on sub-cent crypto)
        entry_d = to_decimal(entry)
        ltp_d = to_decimal(ltp)
        qty_d = to_decimal(qty)
        pnl_per_unit_d = (ltp_d - entry_d) if is_long else (entry_d - ltp_d)
        unrealized_native_d = pnl_per_unit_d * qty_d
        unrealized_native = float(unrealized_native_d)
        if entry_d > 0:
            unrealized_pct = float(((ltp_d - entry_d) / entry_d) * Decimal("100"))
        else:
            unrealized_pct = 0.0
        if not is_long:
            unrealized_pct = -unrealized_pct

        # FX Conversion (preserves Decimal rate from FXRateService)
        try:
            fx_rec = fx_svc.get_fx_rate(quote_curr, base_curr)
            fx_rate_d = to_decimal(fx_rec.rate)
            fx_rate = float(fx_rate_d)
            fx_source = fx_rec.source
        except Exception:
            fx_rate_d = Decimal("1.0") if quote_curr == "INR" else Decimal("85.0")
            fx_rate = float(fx_rate_d)
            fx_source = "EMERGENCY_FALLBACK"

        unrealized_inr_d = quantize_inr(unrealized_native_d * fx_rate_d)
        margin_inr_d = quantize_inr(entry_d * qty_d * fx_rate_d)
        unrealized_inr = float(unrealized_inr_d)
        margin_inr = float(margin_inr_d)

        total_unrealized_inr_d += unrealized_inr_d
        total_deployed_margin_inr_d += margin_inr_d

        # Trade dict representation
        t_dict = {
            "id": t.id,
            "symbol": sym,
            "direction": "LONG" if is_long else "SHORT",
            "entry_price": entry,
            "stop_loss": float(t.stop_loss),
            "target": float(t.target),
            "entry_time": t.entry_time,
            "quantity": qty,
            "status": "OPEN",
            "exit_price": 0.0,
            "exit_time": "",
            "current_price": ltp,
            "unrealized_pnl": unrealized_inr,
            "unrealized_pnl_native": round(unrealized_native, 6),
            "unrealized_pnl_pct": round(unrealized_pct, 2),
            "asset_class": asset_class,
            "quote_currency": quote_curr,
            "base_currency": base_curr,
            "fx_rate": fx_rate,
            "fx_source": fx_source,
            "quote_source": quote_source,
            "quote_timestamp": quote_ts,
            "source_candle_time": quote_ts,
            "is_stale_quote": is_stale,
            "is_entry_fallback": is_entry_fallback,
            "quote_status": quote_status,
            "quote_age_seconds": quote_age,
            "priced": quote_status != "UNPRICED",
            "pnl_status": (
                "UNPRICED" if quote_status == "UNPRICED"
                else ("STALE" if quote_status == "STALE" else "MARKED")
            ),
            "initial_quantity": float(getattr(t, "initial_quantity", qty) or qty),
            "original_target": float(getattr(t, "original_target", t.target) or t.target),
            "target_multiplier": float(getattr(t, "target_multiplier", 1.0) or 1.0),
            "partial_target": float(getattr(t, "partial_target", 0.0) or 0.0),
            "partial_taken": bool(getattr(t, "partial_taken", False)),
            "realized_pnl": float(getattr(t, "realized_pnl", 0.0) or 0.0),
            "signal_type": getattr(t, "signal_type", "SWING"),
            "regime": getattr(t, "regime", "UNKNOWN"),
            "confidence": float(getattr(t, "confidence", 0.0) or 0.0),
        }
        enriched_trades.append(t_dict)

    # Reconciled Summary (authoritative Net Equity Ledger basis)
    total_unrealized_inr = float(quantize_inr(total_unrealized_inr_d))
    total_deployed_margin_inr = float(quantize_inr(total_deployed_margin_inr_d))
    pers_cash = float(engine.capital) if engine else 100000.0
    init_cap = float(engine.initial_capital) if engine else 100000.0
    closed_trades = [t for t in engine.trades if t.status != "OPEN"] if engine else []
    if engine:
        from agents.analytics.equity_ledger import build_equity_ledger

        led = build_equity_ledger(
            initial_capital=init_cap,
            closed_trades=closed_trades,
            capital_events=getattr(engine, "capital_events", None),
            unrealized_pnl=total_unrealized_inr,
        )
        cash = float(led["cash_equity"])
        total_equity = float(led["ledger_equity"])
        realized_total = float(led["net_realized_pnl"])
    else:
        cash = pers_cash
        total_equity = float(quantize_inr(to_decimal(cash) + total_unrealized_inr_d))
        realized_total = 0.0

    stale_quotes_count = sum(1 for t in enriched_trades if t["quote_status"] == "STALE")
    unpriced_quotes_count = sum(1 for t in enriched_trades if t["quote_status"] == "UNPRICED")

    summary = {
        "initial_capital": round(init_cap, 2),
        "cash_capital": round(cash, 2),
        "persisted_capital": round(pers_cash, 2),
        "total_equity": round(total_equity, 2),
        "unrealized_pnl": round(total_unrealized_inr, 2),
        "realized_pnl": round(realized_total, 2),
        "deployed_margin": round(total_deployed_margin_inr, 2),
        "free_cash": round(max(0.0, float(quantize_inr(to_decimal(cash) - total_deployed_margin_inr_d))), 2),
        "open_positions": len(enriched_trades),
        "missing_quotes_count": missing_quotes_count,
        "stale_quotes_count": stale_quotes_count,
        "unpriced_quotes_count": unpriced_quotes_count,
        "valuation_status": (
            "PARTIAL" if missing_quotes_count
            else ("STALE" if stale_quotes_count else "COMPLETE")
        ),
        "valued_at": now_iso,
    }

    return {"open_trades": enriched_trades, "summary": summary}


async def _fetch_nse_quote(symbol: str) -> Dict[str, Any]:
    """Resolve an NSE equity quote from the newest intraday bar.

    Daily bars are stamped with the session date at 00:00 IST, so marking an open
    position from interval "1d" makes every quote look ~12h stale as soon as the
    market opens and prices P&L off the previous close. The 5m series is the
    correct mark during a session; the daily bar is only a fallback for when
    intraday data is unavailable (weekend/holiday/provider gap).
    """
    from agents.market_intelligence.nse_fetcher import fetch_ohlcv

    attempts = (("5d", "5m", "NSE_YFINANCE_5M"), ("5d", "1d", "NSE_YFINANCE_DAILY"))
    for period, interval, source in attempts:
        try:
            df = await asyncio.to_thread(fetch_ohlcv, symbol, period, interval)
        except Exception as exc:
            log.debug("NSE quote fetch failed for %s interval=%s: %s", symbol, interval, exc)
            continue
        if df is None or getattr(df, "empty", True) or "close" not in getattr(df, "columns", []):
            continue
        row = df.iloc[-1]
        close = row.get("close")
        if close is None or float(close) <= 0:
            continue
        stamp = row.get("timestamp")
        if interval == "5m":
            parsed = _coerce_timestamp(stamp)
            # A 5m bar older than a few days means the provider served a gap;
            # an EOD mark with an honest timestamp beats a stale "intraday" one.
            if parsed is None:
                continue
            age_sec = (datetime.now(timezone.utc) - parsed).total_seconds()
            if age_sec > 3 * 24 * 3600:
                continue
        return {
            "close": float(close),
            "high": float(row.get("high", close)),
            "low": float(row.get("low", close)),
            "source": source,
            "timestamp": _timestamp_iso(stamp),
            "is_stale": False,
        }
    return {}


async def _fetch_crypto_quote(symbol: str) -> Dict[str, Any]:
    """Fetch a live Crypto spot quote from keyless Binance Spot REST (never NSE).

    Tries /api/v3/ticker/price first for low-latency live MTM marks, then falls
    back to the newest completed 1h candle from /api/v3/klines (forming bar
    dropped). Returns {} on failure so callers stay honestly UNPRICED.
    """
    bsym = _crypto_norm_key(symbol)
    if not bsym:
        return {}
    now_iso = datetime.now(timezone.utc).isoformat()
    from agents.data_ingestion.binance_http import fetch_binance_spot_json

    try:
        raw_ticker = await asyncio.to_thread(
            fetch_binance_spot_json,
            f"/api/v3/ticker/price?symbol={bsym}",
            timeout=3.0,
            log=log,
            context_label="valuation_ticker",
        )
        if isinstance(raw_ticker, dict) and raw_ticker.get("price") is not None:
            px = float(raw_ticker["price"])
            if math.isfinite(px) and px > 0:
                return {
                    "close": px,
                    "high": px,
                    "low": px,
                    "source": "BINANCE_SPOT_TICKER",
                    "timestamp": now_iso,
                    "is_stale": False,
                }
    except Exception as exc:
        log.debug("Binance Spot ticker fetch failed for %s: %s", bsym, exc)

    try:
        from agents.execution.paper_trading import fetch_crypto_completed_bars

        bars = await asyncio.to_thread(fetch_crypto_completed_bars, bsym, "1h", 2, timeout=3.0)
        if bars:
            last = bars[-1]
            return {
                "close": float(last["close"]),
                "high": float(last["high"]),
                "low": float(last["low"]),
                "source": "BINANCE_SPOT_KLINES",
                "timestamp": str(last["timestamp"]),
                "is_stale": False,
            }
    except Exception as exc:
        log.debug("Binance Spot klines fallback failed for %s: %s", bsym, exc)

    return {}


async def _fetch_single_quote(symbol: str) -> Dict[str, Any]:
    """Helper to fetch a single quote with venue mapping, timeout, and fail-safe handling."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        asset_class, _, _ = resolve_instrument_identity(symbol)
        if asset_class == "CRYPTO":
            return await _fetch_crypto_quote(symbol)
        if asset_class == "FOREX" or "/" in symbol:
            # Forex
            from agents.data_ingestion.forex_fetcher import get_forex_rate
            rate = await asyncio.to_thread(get_forex_rate, symbol)
            if rate > 0:
                return {"close": rate, "high": rate, "low": rate, "source": "FOREX_FEED", "timestamp": now_iso, "is_stale": False}
            return {}
        # NSE Equity — intraday first so an open position is marked to the
        # current candle instead of the 00:00-stamped daily bar.
        return await _fetch_nse_quote(symbol)
    except Exception as e:
        log.debug("Quote fetch helper failed for %s: %s", symbol, e)
    return {}
