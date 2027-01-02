"""
Multi-Timeframe Crypto Setup Evaluator (1D + 4H HTF + 15m LTF + 7-Step Gatekeeper).

Keyless, zero-cost, paper-trading research scanner built entirely from existing
TradeAI PRO modules (zero duplicate indicators or HTTP retry wrappers):
  - `agents.data_ingestion.binance_http` (data-api.binance.vision mirror + HTTP 451 cooldown)
  - `agents.data_ingestion.crypto_derivatives` (funding rate, basis divergence, LIVE_OI)
  - `agents.data_ingestion.data_quality_envelope` (out-of-order, dup, missing, stale guard)
  - `agents.market_intelligence.orderblock_engine` (completed-bar OB, BOS/CHoCH, FVG, VWAP, VP)
  - `agents.execution.contract_specs` (tick/step, spread+slippage fill, estimated fee/funding)
  - `agents.execution.pretrade_checklist` (strict 7-Step NO_TRADE / APPROVED_PAPER verdict)

Honesty rules:
  - Always drops the last still-forming kline before computing indicators or SMC zones.
  - Never fabricates missing klines, funding, OI, or risk state.
  - Never forces trades — returns NO_TRADE with exact blocking reasons when gates fail.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from agents.data_ingestion.binance_http import fetch_binance_spot_json
from agents.data_ingestion.crypto_derivatives import fetch_crypto_derivatives_snapshot
from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope
from agents.execution.contract_specs import (
    estimate_market_all_in_costs,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup
from config import settings

logger = logging.getLogger(__name__)

DEFAULT_CRYPTO_MTF_SYMBOLS: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
MAX_CRYPTO_MTF_SYMBOLS = 8
_SYM_RE = re.compile(r"^[A-Z0-9]{4,16}$")
_CACHE_LOCK = threading.Lock()
_CACHE: "OrderedDict[str, tuple[float, Dict[str, Any]]]" = OrderedDict()
_CACHE_MAX = 16
_CACHE_TTL_SEC = 60.0


def normalize_mtf_symbols(raw_symbols: Optional[Sequence[str] | str]) -> List[str]:
    """Normalize and cap symbol list to <= 8 valid uppercase Binance spot symbols."""
    if raw_symbols is None:
        return list(DEFAULT_CRYPTO_MTF_SYMBOLS)
    items = raw_symbols.split(",") if isinstance(raw_symbols, str) else list(raw_symbols)
    cleaned: List[str] = []
    for item in items:
        s = str(item or "").strip().upper().replace("/", "").replace("-", "").replace("_", "")
        if not s:
            continue
        if not (s.endswith("USDT") or s.endswith("FDUSD")):
            s = f"{s}USDT"
        if _SYM_RE.match(s) and s not in cleaned:
            cleaned.append(s)
        if len(cleaned) >= MAX_CRYPTO_MTF_SYMBOLS:
            break
    return cleaned


def reset_crypto_mtf_cache() -> None:
    """Clear in-memory MTF setup cache (for unit tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _klines_to_completed_df(klines: Any, *, drop_last_forming: bool = True) -> pd.DataFrame:
    if not isinstance(klines, list) or len(klines) < 2:
        return pd.DataFrame()
    rows = []
    for r in klines:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        try:
            rows.append({
                "timestamp": pd.to_datetime(int(r[0]), unit="ms", utc=True),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            })
        except (TypeError, ValueError):
            continue
    if len(rows) < 2:
        return pd.DataFrame()
    df = pd.DataFrame(rows).drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    if drop_last_forming and len(df) >= 2:
        df = df.iloc[:-1].reset_index(drop=True)
    return df


def _tf_trend_summary(df: pd.DataFrame, label: str) -> Dict[str, Any]:
    if df is None or df.empty or len(df) < 20:
        return {"timeframe": label, "bias": "UNKNOWN", "close": None, "ema20": None, "ema50": None, "ema200": None, "rsi14": None}

    closes = pd.to_numeric(df["close"], errors="coerce").dropna()
    if len(closes) < 20:
        return {"timeframe": label, "bias": "UNKNOWN", "close": None, "ema20": None, "ema50": None, "ema200": None, "rsi14": None}

    ema20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
    ema50 = float(closes.ewm(span=50, adjust=False).mean().iloc[-1]) if len(closes) >= 50 else ema20
    ema200 = float(closes.ewm(span=200, adjust=False).mean().iloc[-1]) if len(closes) >= 200 else None
    last_c = float(closes.iloc[-1])

    diff = closes.diff()
    avg_g = float(diff.clip(lower=0).ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])
    avg_l = float((-diff.clip(upper=0)).ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])
    if avg_l == 0.0:
        rsi = 100.0 if avg_g > 0 else 50.0
    else:
        rsi = 100.0 - (100.0 / (1.0 + avg_g / avg_l))

    spread_pct = abs(ema20 - ema50) / max(1e-9, last_c) * 100.0
    if spread_pct < 0.12:
        bias = "SIDEWAYS"
    elif last_c > ema20 and ema20 > ema50:
        bias = "BULLISH"
    elif last_c < ema20 and ema20 < ema50:
        bias = "BEARISH"
    else:
        bias = "SIDEWAYS"

    return {
        "timeframe": label,
        "bias": bias,
        "close": round(last_c, 6),
        "ema20": round(ema20, 6),
        "ema50": round(ema50, 6),
        "ema200": round(ema200, 6) if ema200 is not None else None,
        "rsi14": round(rsi, 1),
    }


def compute_htf_bias(df_1d: pd.DataFrame, df_4h: pd.DataFrame) -> Dict[str, Any]:
    """Combine completed 1D and 4H EMA/RSI structures into one honest HTF bias."""
    d1 = _tf_trend_summary(df_1d, "1d")
    h4 = _tf_trend_summary(df_4h, "4h")

    b1 = d1["bias"]
    b4 = h4["bias"]
    if b1 == "UNKNOWN" and b4 == "UNKNOWN":
        combined = "UNKNOWN"
    elif b1 == "BULLISH" and b4 == "BULLISH":
        combined = "BULLISH"
    elif b1 == "BEARISH" and b4 == "BEARISH":
        combined = "BEARISH"
    elif (b1 == "BULLISH" and b4 == "BEARISH") or (b1 == "BEARISH" and b4 == "BULLISH"):
        combined = "CONFLICTED"
    elif b1 == "SIDEWAYS" and b4 == "SIDEWAYS":
        combined = "SIDEWAYS"
    else:
        # One directional + one sideways/unknown -> conservative SIDEWAYS (no forced trend)
        combined = "SIDEWAYS"

    return {"htf_trend": combined, "1d": d1, "4h": h4}


def compute_ltf_volume_confirmation(df_15m: pd.DataFrame, *, lookback: int = 20, mult: float = 1.25) -> Tuple[bool, float]:
    """Compare latest completed 15m volume against trailing median volume."""
    if df_15m is None or df_15m.empty or "volume" not in df_15m.columns or len(df_15m) < 6:
        return False, 0.0
    vols = pd.to_numeric(df_15m["volume"], errors="coerce").dropna()
    if len(vols) < 6:
        return False, 0.0
    last_v = float(vols.iloc[-1])
    base = vols.iloc[-min(len(vols) - 1, lookback) - 1 : -1]
    med = float(base.median()) if not base.empty else 0.0
    if med <= 0:
        return False, 0.0
    ratio = round(last_v / med, 2)
    return ratio >= mult, ratio


def evaluate_mtf_conflict_contract(
    htf: Dict[str, Any],
    h1_summary: Optional[Dict[str, Any]],
    ltf_struct: str,
    direction: str,
) -> Dict[str, Any]:
    """
    Explicit 4-tier conflict contract (1D/4H primary trend -> 1H structure -> 15M/LTF trigger).
    Never blends conflicting timeframes silently into a fake directional consensus.
    """
    b_1d = str((htf.get("1d") or {}).get("bias") or "UNKNOWN").upper()
    b_4h = str((htf.get("4h") or {}).get("bias") or "UNKNOWN").upper()
    b_1h = str((h1_summary or {}).get("bias") or "UNKNOWN").upper()
    s_15 = str(ltf_struct or "UNKNOWN").upper()
    dir_u = str(direction or "").upper()
    reasons: List[str] = []

    if b_1d == "UNKNOWN" and b_4h == "UNKNOWN":
        return {
            "mtf_status": "DATA_UNAVAILABLE",
            "hard_conflict": False,
            "conflict_reasons": ["1D and 4H HTF klines unavailable"],
            "tiers": {"1d": b_1d, "4h": b_4h, "1h": b_1h, "15m_struct": s_15},
        }

    # Hard conflict: 1D directly opposes 4H, or HTF directly opposes trade direction
    hard_conflict = False
    if (b_1d == "BULLISH" and b_4h == "BEARISH") or (b_1d == "BEARISH" and b_4h == "BULLISH"):
        hard_conflict = True
        reasons.append(f"1D {b_1d} directly opposes 4H {b_4h}")
    if dir_u == "LONG" and (b_1d == "BEARISH" or b_4h == "BEARISH"):
        hard_conflict = True
        reasons.append(f"LONG opposes HTF ({b_1d}/{b_4h})")
    elif dir_u == "SHORT" and (b_1d == "BULLISH" or b_4h == "BULLISH"):
        hard_conflict = True
        reasons.append(f"SHORT opposes HTF ({b_1d}/{b_4h})")

    partial = False
    if dir_u == "LONG" and b_1h == "BEARISH":
        partial = True
        reasons.append("1H structure is BEARISH against LONG")
    elif dir_u == "SHORT" and b_1h == "BULLISH":
        partial = True
        reasons.append("1H structure is BULLISH against SHORT")
    if dir_u == "LONG" and s_15 == "BEARISH":
        partial = True
        reasons.append("15m SMC structure is BEARISH against LONG")
    elif dir_u == "SHORT" and s_15 == "BULLISH":
        partial = True
        reasons.append("15m SMC structure is BULLISH against SHORT")

    if hard_conflict:
        status = "HARD_CONFLICT"
    elif partial or b_1d == "SIDEWAYS" or b_4h == "SIDEWAYS":
        status = "PARTIAL_CONFLICT"
    else:
        status = "ALIGNED"

    return {
        "mtf_status": status,
        "hard_conflict": hard_conflict,
        "conflict_reasons": reasons,
        "tiers": {"1d": b_1d, "4h": b_4h, "1h": b_1h, "15m_struct": s_15},
    }


def evaluate_crypto_mtf_symbol(
    symbol: str,
    *,
    mode: str = "spot",
    exec_tf: str = "15m",
    risk_state: Optional[Dict[str, Any]] = None,
    capital_inr: Optional[float] = None,
    spot_fetcher: Optional[Callable[[str, float], Any]] = None,
    deriv_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate one Crypto pair across 1D + 4H + execution SMC TF (15m/1h/4h) + FAPI + 7-Step Gatekeeper."""
    norm_syms = normalize_mtf_symbols([symbol])
    if not norm_syms:
        return {"symbol": str(symbol or "").upper(), "status": "unavailable", "reason": "INVALID_SYMBOL", "decision": "NO_TRADE"}
    sym = norm_syms[0]
    m_clean = "perp" if str(mode or "spot").strip().lower() == "perp" else "spot"
    tf_clean = str(exec_tf or "15m").strip().lower()
    if tf_clean not in ("15m", "1h", "4h"):
        tf_clean = "15m"
    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    def _spot_get(path: str) -> Any:
        if spot_fetcher is not None:
            return spot_fetcher(path, 6.0)
        return fetch_binance_spot_json(path, timeout=6.0, log=logger, context_label="mtf")

    kl_1d = _spot_get(f"/api/v3/klines?symbol={sym}&interval=1d&limit=220")
    kl_4h = _spot_get(f"/api/v3/klines?symbol={sym}&interval=4h&limit=220")
    kl_1h = _spot_get(f"/api/v3/klines?symbol={sym}&interval=1h&limit=220")
    kl_15m = _spot_get(f"/api/v3/klines?symbol={sym}&interval=15m&limit=220") if tf_clean == "15m" else []

    df_1d = _klines_to_completed_df(kl_1d, drop_last_forming=True)
    df_4h = _klines_to_completed_df(kl_4h, drop_last_forming=True)
    df_1h = _klines_to_completed_df(kl_1h, drop_last_forming=True)
    df_15m = _klines_to_completed_df(kl_15m, drop_last_forming=True) if tf_clean == "15m" else pd.DataFrame()
    h1_summary = _tf_trend_summary(df_1h, "1h")

    exec_df = {"15m": df_15m, "1h": df_1h, "4h": df_4h}[tf_clean]
    age_limits = {"15m": (1200.0, 3600.0), "1h": (5400.0, 14400.0), "4h": (18000.0, 43200.0)}[tf_clean]
    cleaned_15m, dq_env = evaluate_ohlcv_quality_envelope(
        exec_df,
        symbol=sym,
        timeframe=tf_clean,
        source=f"binance_spot_{tf_clean}",
        max_live_age_sec=age_limits[0],
        max_stale_age_sec=age_limits[1],
        now_utc=ref_now,
        enforce_live_freshness=True,
    )

    if deriv_fetcher is not None:
        deriv = deriv_fetcher(sym)
    else:
        deriv = fetch_crypto_derivatives_snapshot(sym, force_refresh=False)

    htf = compute_htf_bias(df_1d, df_4h)
    pref_dir = htf["htf_trend"] if htf["htf_trend"] in ("BULLISH", "BEARISH") else None

    if cleaned_15m.empty or len(cleaned_15m) < 12:
        return {
            "symbol": sym,
            "mode": m_clean,
            "exec_tf": tf_clean,
            "status": "unavailable",
            "reason": f"KLINES_{tf_clean.upper()}_UNAVAILABLE",
            "ltp": None,
            "htf": htf,
            "derivatives": deriv,
            "data_quality": dq_env.to_dict(),
            "ltf_15m": None,
            "checklist": evaluate_pretrade_checklist({
                "symbol": sym,
                "market": "CRYPTO",
                "direction": "LONG" if pref_dir == "BULLISH" else ("SHORT" if pref_dir == "BEARISH" else ""),
                "regime": "UNKNOWN",
                "htf_trend": htf["htf_trend"],
                "quote_fresh": False,
                "funding_signal": deriv.get("funding_signal"),
                "oi_mode": deriv.get("oi_mode"),
                **(risk_state or {}),
            }),
            "decision": "NO_TRADE",
            "paper_only": True,
        }

    ltp = round(float(cleaned_15m["close"].iloc[-1]), 6)
    vol_confirmed, vol_ratio = compute_ltf_volume_confirmation(cleaned_15m)
    news_ctx: Optional[Dict[str, Any]] = None
    if spot_fetcher is None:
        try:
            from agents.market_intelligence.news_engine import get_market_news_intelligence
            news_ctx = get_market_news_intelligence(market="CRYPTO", symbol=sym)
        except Exception as exc:
            logger.debug("[CryptoMTF] News context skipped for %s: %s", sym, exc)
    from agents.execution.dynamic_sl_tp import default_max_signal_age_sec
    ob = analyze_orderblock_setup(
        sym,
        cleaned_15m,
        preferred_direction=pref_dir,
        drop_incomplete=False,
        now_utc=ref_now,
        timeframe=tf_clean,
        news_context=news_ctx,
        max_signal_age_sec=default_max_signal_age_sec(tf_clean),
    )
    active = ob.get("active_setup")
    open_fvgs = [f for f in (ob.get("fvg_zones") or []) if not f.get("filled")]

    direction = ""
    if active:
        direction = "LONG" if active["direction"] == "BULLISH" else "SHORT"
    elif pref_dir == "BULLISH":
        direction = "LONG"
    elif pref_dir == "BEARISH":
        direction = "SHORT"

    # Translate HTF bias cleanly for checklist Step 2 (CONFLICTED -> opposite/fail-closed)
    htf_for_gate = htf["htf_trend"]
    if htf_for_gate == "CONFLICTED":
        regime_for_gate = "SIDEWAYS"
        htf_gate_val = "BEARISH" if direction == "LONG" else ("BULLISH" if direction == "SHORT" else "SIDEWAYS")
    elif htf_for_gate in ("BULLISH", "BEARISH"):
        regime_for_gate = htf_for_gate
        htf_gate_val = htf_for_gate
    else:
        regime_for_gate = "SIDEWAYS" if htf_for_gate == "SIDEWAYS" else "UNKNOWN"
        htf_gate_val = htf_for_gate

    entry_px = float(active["z_level"]) if active else None
    sl_px = float(active["invalidation"]) if active else None
    tp_px = float(active["primary_target"]) if active else None

    # Strictly convert USD crypto price levels to INR before Decimal INR position sizing
    fx_usd_inr: Optional[float] = None
    fx_source = "unavailable"
    try:
        from agents.execution.currency import FXRateService
        fx_rec = FXRateService.get_instance().get_fx_rate("USD", "INR")
        if fx_rec is not None and float(getattr(fx_rec, "rate", 0) or 0) > 0:
            fx_usd_inr = float(fx_rec.rate)
            fx_source = str(getattr(fx_rec, "source", "FXRateService") or "FXRateService")
    except Exception as exc:
        logger.debug("[CryptoMTF] FX USD/INR lookup unavailable: %s", exc)
        fx_usd_inr = None

    entry_inr = round(entry_px * fx_usd_inr, 2) if (entry_px is not None and fx_usd_inr) else None
    sl_inr = round(sl_px * fx_usd_inr, 2) if (sl_px is not None and fx_usd_inr) else None
    tp_inr = round(tp_px * fx_usd_inr, 2) if (tp_px is not None and fx_usd_inr) else None

    mkt_hint = "CRYPTO_PERP" if m_clean == "perp" else "CRYPTO_SPOT"
    spec = resolve_contract_spec(sym, market_hint=mkt_hint)
    cap_inr = float(capital_inr if capital_inr is not None else getattr(settings, "PAPER_TRADING_CAPITAL", 500000.0))

    sim_fill = None
    all_in_cost = None
    if entry_px and direction:
        sim_fill = simulate_realistic_fill(direction, entry_px, spec=spec, is_entry=True)
    if entry_px and tp_px and direction:
        all_in_cost = estimate_market_all_in_costs(
            symbol=sym,
            direction=direction,
            entry_price=entry_px,
            exit_price=tp_px,
            quantity=1.0,
            market_hint=mkt_hint,
            holding_hours=24.0 if m_clean == "perp" else 0.0,
            funding_rate_8h=deriv.get("funding_rate") if m_clean == "perp" else None,
        )

    last_ev = ob.get("last_structure_event") or {}
    ltf_struct = str(last_ev.get("type") or (active.get("structure_event") if active else "NONE")).upper()
    has_sweep = bool(ob.get("liquidity_levels"))

    rs_in = dict(risk_state or {})
    est_fees_inr = 0.0
    est_slippage_inr = 0.0
    if (
        fx_usd_inr
        and entry_px
        and tp_px
        and direction
        and entry_inr
        and sl_inr
        and cap_inr > 0
        and abs(entry_inr - sl_inr) > 0
    ):
        try:
            eff_risk_pct = float(rs_in.get("max_risk_pct") or 1.0)
            sized_qty = round((cap_inr * eff_risk_pct / 100.0) / abs(entry_inr - sl_inr), 6)
            if sized_qty > 0:
                sized_cost = estimate_market_all_in_costs(
                    symbol=sym,
                    direction=direction,
                    entry_price=entry_px,
                    exit_price=tp_px,
                    quantity=sized_qty,
                    market_hint=mkt_hint,
                    holding_hours=24.0 if m_clean == "perp" else 0.0,
                    funding_rate_8h=deriv.get("funding_rate") if m_clean == "perp" else None,
                )
                fee_usd = float(sized_cost.get("trading_fee") or 0.0) + float(sized_cost.get("funding_cost") or 0.0)
                slip_usd = float(sized_cost.get("rollover_cost") or 0.0)
                est_fees_inr = round(max(0.0, fee_usd * fx_usd_inr), 2)
                est_slippage_inr = round(max(0.0, slip_usd * fx_usd_inr), 2)
        except (TypeError, ValueError):
            est_fees_inr = 0.0
            est_slippage_inr = 0.0
    checklist = evaluate_pretrade_checklist({
        "symbol": sym,
        "market": "CRYPTO",
        "direction": direction,
        "strategy_mode": "SWING" if (m_clean == "spot" or tf_clean in ("1h", "4h")) else "INTRADAY",
        "regime": regime_for_gate,
        "htf_trend": htf_gate_val,
        "has_ob_zone": bool(active),
        "has_fvg": len(open_fvgs) > 0,
        "has_liquidity_sweep": has_sweep,
        "ltf_structure_event": ltf_struct if ltf_struct in ("BOS", "CHOCH") else "NONE",
        "volume_confirmed": vol_confirmed,
        "entry_price": entry_inr if entry_inr is not None else entry_px,
        "stop_loss": sl_inr if sl_inr is not None else sl_px,
        "target_price": tp_inr if tp_inr is not None else tp_px,
        "capital_inr": cap_inr if fx_usd_inr else 0.0,
        "estimated_fees_inr": est_fees_inr,
        "estimated_slippage_inr": est_slippage_inr,
        "quote_fresh": not bool(dq_env.block_trading),
        "funding_signal": deriv.get("funding_signal"),
        "oi_mode": deriv.get("oi_mode"),
        "event_risk": ((news_ctx or {}).get("event_risk") or {}).get("action", "UNAVAILABLE"),
        "setup_tag": f"CRYPTO_MTF_{ltf_struct}" if active else "",
        "habit_tag": "DISCIPLINED",
        **rs_in,
    })

    # Attach exact fractional BTC/ETH/SOL INR-risk sizing (never integer-rounded whole BTC!)
    c_rs = checklist.setdefault("risk_summary", {})
    c_rs["fx_usd_inr"] = round(fx_usd_inr, 4) if fx_usd_inr else None
    c_rs["fx_source"] = fx_source
    c_rs["cost_status"] = "ESTIMATED_FEE_PROFILE"
    if fx_usd_inr and entry_inr and sl_inr and abs(entry_inr - sl_inr) > 0:
        max_risk_inr = float(c_rs.get("max_risk_inr") or (cap_inr * 0.01))
        c_rs["theoretical_qty_fractional"] = round(max_risk_inr / abs(entry_inr - sl_inr), 6)
        c_rs["suggested_qty_fractional"] = c_rs["theoretical_qty_fractional"]
        c_rs["suggested_qty_note"] = "Fractional Crypto units sized in INR via FXRateService"
    else:
        c_rs["theoretical_qty_fractional"] = None
        c_rs["suggested_qty_fractional"] = None
        c_rs["suggested_qty_note"] = "FX USD/INR unavailable — unit sizing skipped (no fake rate)"
    c_rs["contract_spec"] = {
        "market": spec.market,
        "tick_size": str(spec.tick_size),
        "lot_size": str(spec.lot_size),
        "qty_step": str(spec.qty_step),
        "spec_source": spec.spec_source,
    }
    c_rs["simulated_entry_fill"] = sim_fill
    c_rs["all_in_unit_cost_usd"] = all_in_cost

    # Tighten MTF decision: never approve low-volume sideways chop, HARD_CONFLICT, or disabled 15m signals
    from agents.feature_engine.regime_engine import evaluate_unified_regime_from_df
    regime_unified = evaluate_unified_regime_from_df(df_4h if not df_4h.empty else df_1d)
    mtf_conflict = evaluate_mtf_conflict_contract(htf, h1_summary, ob.get("market_structure") or "UNKNOWN", direction)

    orderflow_snap: Dict[str, Any] = {
        "status": "unavailable",
        "divergence": "UNAVAILABLE",
        "availability_mask": {"spot": False, "perp": False, "cvd": False, "liquidation_zones": False},
    }
    if spot_fetcher is None:
        try:
            from agents.data_ingestion.crypto_orderflow import fetch_crypto_orderflow_snapshot
            orderflow_snap = fetch_crypto_orderflow_snapshot(sym, force_refresh=False)
        except Exception as exc:
            logger.debug("[CryptoMTF] Orderflow skipped for %s: %s", sym, exc)

    final_decision = checklist["decision"]
    from agents.execution.dynamic_sl_tp import get_rule_switches as _get_rule_switches
    if tf_clean == "15m" and bool(_get_rule_switches().get("disable_15m_signals", True)):
        final_decision = "NO_TRADE"
        checklist["decision"] = "NO_TRADE"
        checklist.setdefault("blocking_reasons", []).append(
            "TIMEFRAME_15M_DISABLED: 15m signals are turned off (rule_switches.disable_15m_signals=true)."
        )
        checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1
    elif mtf_conflict["hard_conflict"]:
        final_decision = "NO_TRADE"
        checklist["decision"] = "NO_TRADE"
        checklist.setdefault("blocking_reasons", []).append(
            f"MTF_HARD_CONFLICT: {'; '.join(mtf_conflict['conflict_reasons'])}"
        )
        checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1
    elif regime_unified["no_trade_required"] and regime_unified["regime"] in ("CHOPPY", "EVENT_DRIVEN"):
        final_decision = "NO_TRADE"
        checklist["decision"] = "NO_TRADE"
        checklist.setdefault("blocking_reasons", []).append(
            f"REGIME_NO_TRADE: 4H/1D regime is {regime_unified['regime']}."
        )
        checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1
    elif final_decision == "APPROVED_PAPER" and htf["htf_trend"] == "SIDEWAYS" and not vol_confirmed:
        final_decision = "NO_TRADE"
        checklist["decision"] = "NO_TRADE"
        checklist.setdefault("blocking_reasons", []).append(
            f"MTF Discipline Gate: HTF is SIDEWAYS and {tf_clean} volume is unconfirmed ({vol_ratio}x < 1.25x)."
        )
        checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1

    # Never expose actionable nonzero quantity on NO_TRADE verdicts
    if final_decision != "APPROVED_PAPER" and c_rs.get("suggested_qty_fractional") is not None:
        c_rs["suggested_qty_fractional"] = 0.0
        c_rs["suggested_qty_note"] = "Withheld (NO_TRADE — see theoretical_qty_fractional for audit)"

    # Rule 9: Emit independent News, ML, and Backtest statuses (never one blended label).
    ev_obj = (news_ctx or {}).get("event_risk") or {}
    if not news_ctx:
        news_status_obj = {"status": "UNAVAILABLE", "sentiment": "UNKNOWN", "event_risk_action": "DATA_UNAVAILABLE", "fresh_count": 0, "aggregation_scope": "NONE"}
    elif str(news_ctx.get("status") or "").upper() == "OK":
        n_fresh = int((news_ctx.get("stats") or {}).get("fresh_count") or 0)
        news_status_obj = {
            "status": "LIVE" if n_fresh > 0 else "STALE",
            "sentiment": str(news_ctx.get("sentiment") or "UNKNOWN"),
            "event_risk_action": str(ev_obj.get("action") or "DATA_UNAVAILABLE"),
            "fresh_count": n_fresh,
            "aggregation_scope": str(news_ctx.get("aggregation_scope") or "UNKNOWN"),
        }
    else:
        news_status_obj = {
            "status": "DATA_UNAVAILABLE",
            "sentiment": "UNKNOWN",
            "event_risk_action": str(ev_obj.get("action") or "DATA_UNAVAILABLE"),
            "fresh_count": 0,
            "aggregation_scope": "NONE",
        }
    try:
        from agents.ai_engine.ml_promotion_gate import load_active_crypto_ml_gate
        _c_gate = load_active_crypto_ml_gate()
        ml_status_obj = {
            "status": "VALIDATED" if _c_gate.get("approved") else "GATED",
            "badge": _c_gate.get("badge") or "ML Gated",
            "reasons": list(_c_gate.get("reasons") or []),
            "brier_skill_score": (_c_gate.get("metrics") or {}).get("brier_skill_score"),
            "brier_score": (_c_gate.get("metrics") or {}).get("brier_score"),
            "ece": (_c_gate.get("metrics") or {}).get("expected_calibration_error"),
        }
    except Exception:
        ml_status_obj = {"status": "FAILED", "badge": "ML Gate Error", "reasons": ["gate_load_failed"]}
    backtest_status_obj = {"status": "UNTESTED", "timeframe": tf_clean, "news_gate_status": "UNTESTED", "note": "See /api/intelligence/backtest-results for OOS stats"}
    try:
        from db.runtime_state import get_runtime_state as _get_rs
        _bt_raw = _get_rs("backtest_results:v1")
        if isinstance(_bt_raw, dict):
            _mk_key = f"crypto_{tf_clean}"
            _mk = (_bt_raw.get("markets") or {}).get(_mk_key)
            _ncov = float(_bt_raw.get("news_coverage_pct") or 0.0)
            if isinstance(_mk, dict):
                _res = (_mk.get("results") or {}).get("CURRENT_TL") or {}
                _n_tr = int(_res.get("trades") or 0)
                _dsr = _res.get("dsr")
                _exp_r = _res.get("expectancy_r")
                if _n_tr < 30:
                    _bt_st = "INSUFFICIENT_SAMPLE"
                elif (_exp_r is not None and float(_exp_r) <= 0.0) or (_dsr is not None and float(_dsr) < 0.5):
                    _bt_st = "NO_EDGE"
                else:
                    _bt_st = "VALIDATED"
                backtest_status_obj = {
                    "status": _bt_st,
                    "market_key": _mk_key,
                    "timeframe": tf_clean,
                    "trades": _n_tr,
                    "expectancy_r": _exp_r,
                    "dsr": _dsr,
                    "news_coverage_pct": _ncov,
                    "news_gate_status": "UNTESTED" if _ncov <= 0.0 else "TESTED",
                }
            else:
                backtest_status_obj = {
                    "status": "UNAVAILABLE",
                    "market_key": _mk_key,
                    "timeframe": tf_clean,
                    "news_coverage_pct": _ncov,
                    "news_gate_status": "UNTESTED" if _ncov <= 0.0 else "TESTED",
                }
    except Exception:
        pass

    return {
        "symbol": sym,
        "mode": m_clean,
        "exec_tf": tf_clean,
        "status": "ok",
        "ltp": ltp,
        "decision": final_decision,
        "htf": htf,
        "h1": h1_summary,
        "mtf_conflict": mtf_conflict,
        "regime_unified": regime_unified,
        "orderflow": orderflow_snap,
        "news_context": {
            "status": news_status_obj["status"],
            "sentiment": news_status_obj["sentiment"],
            "event_risk_action": news_status_obj["event_risk_action"],
            "fresh_count": news_status_obj["fresh_count"],
            "aggregation_scope": news_status_obj["aggregation_scope"],
        },
        "news_status": news_status_obj,
        "ml_status": ml_status_obj,
        "backtest_status": backtest_status_obj,
        "ltf_15m": {
            "market_structure": ob.get("market_structure"),
            "last_structure_event": last_ev or None,
            "active_setup": active,
            "open_fvg_count": len(open_fvgs),
            "total_fvg_count": len(ob.get("fvg_zones") or []),
            "vwap": ob.get("vwap"),
            "volume_profile": ob.get("volume_profile"),
            "volume_confirmed": vol_confirmed,
            "volume_ratio": vol_ratio,
            "completed_bars": ob.get("completed_bars", 0),
        },
        "derivatives": deriv,
        "data_quality": dq_env.to_dict(),
        "checklist": checklist,
        "paper_only": True,
    }


def scan_crypto_mtf_setups(
    symbols: Optional[Sequence[str] | str] = None,
    *,
    mode: str = "spot",
    exec_tf: str = "15m",
    risk_state: Optional[Dict[str, Any]] = None,
    force_refresh: bool = False,
    spot_fetcher: Optional[Callable[[str, float], Any]] = None,
    deriv_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run MTF evaluation across up to 8 liquid USDT pairs with bounded 60s caching."""
    sym_list = normalize_mtf_symbols(symbols)
    m_clean = "perp" if str(mode or "spot").strip().lower() == "perp" else "spot"
    tf_clean = str(exec_tf or "15m").strip().lower()
    if tf_clean not in ("15m", "1h", "4h"):
        tf_clean = "15m"
    cache_key = f"{m_clean}:{tf_clean}:{','.join(sym_list)}"
    use_cache = (not force_refresh) and (spot_fetcher is None) and (deriv_fetcher is None) and (risk_state is None)

    now_mono = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            hit = _CACHE.get(cache_key)
            if hit and (now_mono - hit[0]) < _CACHE_TTL_SEC:
                _CACHE.move_to_end(cache_key)
                return dict(hit[1])

    setups: List[Dict[str, Any]] = []
    for sym in sym_list:
        try:
            res = evaluate_crypto_mtf_symbol(
                sym,
                mode=m_clean,
                exec_tf=tf_clean,
                risk_state=risk_state,
                spot_fetcher=spot_fetcher,
                deriv_fetcher=deriv_fetcher,
                now_utc=now_utc,
            )
            setups.append(res)
        except Exception as exc:
            logger.warning("[CryptoMTF] Evaluation error for %s: %s", sym, exc)
            setups.append({
                "symbol": sym,
                "mode": m_clean,
                "status": "unavailable",
                "reason": str(exc)[:120],
                "decision": "NO_TRADE",
                "paper_only": True,
            })

    approved = sum(1 for s in setups if s.get("decision") == "APPROVED_PAPER")
    unavail = sum(1 for s in setups if s.get("status") == "unavailable")
    payload = {
        "mode": m_clean,
        "market_open": True,
        "paper_only": True,
        "summary": {
            "scanned": len(setups),
            "approved_paper": approved,
            "no_trade": len(setups) - approved,
            "unavailable": unavail,
        },
        "setups": setups,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "note": "Live exchange data + 7-Step paper checklist — not financial advice / no live order execution.",
    }

    if use_cache and unavail < len(setups):
        with _CACHE_LOCK:
            _CACHE[cache_key] = (now_mono, payload)
            _CACHE.move_to_end(cache_key)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)

    return payload
