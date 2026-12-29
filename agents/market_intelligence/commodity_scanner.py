"""
Commodity Intelligence & Multi-Timeframe (1D / 4H / 15m) Paper Setup Scanner.

Reuses existing TradeAI PRO engines (zero duplicate indicator/SMC logic):
- `compute_htf_bias` & `compute_ltf_volume_confirmation` (crypto_mtf_scanner.py)
- `analyze_orderblock_setup` (orderblock_engine.py)
- `evaluate_ohlcv_quality_envelope` (data_quality_envelope.py)
- `compute_historical_var_cvar` (forex_risk.py)
- `resolve_contract_spec` / `simulate_realistic_fill` / `estimate_market_all_in_costs`
- `evaluate_pretrade_checklist(..., market="COMMODITY")` (default NO_TRADE)

Paper-only analytics using delayed COMEX/NYMEX yfinance proxies — never claims
live MCX INR quotes or live MCX Open Interest.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from agents.data_ingestion.commodity_fetcher import (
    BINANCE_SOURCE,
    YFINANCE_SOURCE,
    convert_usd_to_mcx_inr,
    fetch_commodity_frames,
    get_fx_usd_inr,
    get_mcx_session_status,
)
from agents.execution.contract_specs import (
    estimate_market_all_in_costs,
    resolve_contract_spec,
    simulate_realistic_fill,
)
from agents.data_ingestion.data_quality_envelope import evaluate_ohlcv_quality_envelope
from agents.execution.pretrade_checklist import evaluate_pretrade_checklist
from agents.market_intelligence.crypto_mtf_scanner import (
    _tf_trend_summary,
    compute_htf_bias,
    compute_ltf_volume_confirmation,
)
from agents.market_intelligence.forex_risk import compute_historical_var_cvar
from agents.market_intelligence.orderblock_engine import analyze_orderblock_setup
from config import settings

logger = logging.getLogger(__name__)

_ALIASES: Dict[str, str] = {
    "GC=F": "GOLD",
    "GOLDM": "GOLD",
    "XAUUSD": "GOLD",
    "SI=F": "SILVER",
    "SILVERM": "SILVER",
    "XAGUSD": "SILVER",
    "CL=F": "CRUDEOIL",
    "WTI": "CRUDEOIL",
    "CRUDEOILM": "CRUDEOIL",
    "BZ=F": "BRENT",
    "NG=F": "NATURALGAS",
    "NATGAS": "NATURALGAS",
    "HG=F": "COPPER",
}

_PARITY_DISCLAIMER = (
    "Binance USD-M public TradFi perpetual proxy (primary) with delayed "
    "COMEX/NYMEX/ICE Yahoo fallback. Estimated MCX parity INR excludes import "
    "duty, GST, and local MCX basis spread."
)


def _envelope_source_label(sources_map: Dict[str, str], active_syms: List[str]) -> str:
    used = {sources_map.get(s) for s in active_syms if sources_map.get(s) and sources_map.get(s) != "UNAVAILABLE"}
    if not used:
        return "UNAVAILABLE"
    if used == {BINANCE_SOURCE}:
        return BINANCE_SOURCE
    if used == {YFINANCE_SOURCE}:
        return "COMEX_NYMEX_PROXY_YFINANCE"
    return "MIXED_PER_SYMBOL"


def normalize_commodity_symbols(raw: Optional[str]) -> List[str]:
    """Validate and normalize comma-separated commodity symbols (max 6)."""
    catalog = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    if not raw or not str(raw).strip():
        return list(catalog.keys())[:6]
    cleaned: List[str] = []
    for item in str(raw).split(","):
        key = item.strip().upper()
        key = _ALIASES.get(key, key)
        if key in catalog and key not in cleaned:
            cleaned.append(key)
        if len(cleaned) >= 6:
            break
    return cleaned


def _compute_atr_pct(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    if df is None or df.empty or len(df) < period + 2:
        return None
    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce")
    prev_c = close.shift(1)
    tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(period).mean().iloc[-1])
    last_c = float(close.iloc[-1])
    if last_c <= 0 or not np.isfinite(atr):
        return None
    return round((atr / last_c) * 100.0, 2)


def compute_dxy_correlation(
    comm_1d: pd.DataFrame,
    dxy_1d: pd.DataFrame,
    *,
    lookback: int = 60,
    min_periods: int = 30,
) -> Optional[float]:
    """Aligned daily return Pearson correlation between a commodity and DXY."""
    if comm_1d is None or dxy_1d is None or comm_1d.empty or dxy_1d.empty:
        return None
    if "timestamp" not in comm_1d.columns or "timestamp" not in dxy_1d.columns:
        return None
    c_ser = pd.Series(
        pd.to_numeric(comm_1d["close"], errors="coerce").to_numpy(),
        index=pd.to_datetime(comm_1d["timestamp"], utc=True).dt.normalize(),
    ).groupby(level=0).last()
    d_ser = pd.Series(
        pd.to_numeric(dxy_1d["close"], errors="coerce").to_numpy(),
        index=pd.to_datetime(dxy_1d["timestamp"], utc=True).dt.normalize(),
    ).groupby(level=0).last()
    aligned = pd.DataFrame({"c": c_ser, "d": d_ser}).dropna().tail(lookback + 1)
    if len(aligned) < min_periods + 1:
        return None
    rets = aligned.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(rets) < min_periods:
        return None
    corr = float(rets["c"].corr(rets["d"]))
    if not np.isfinite(corr):
        return None
    return round(corr, 3)


def _price_decimals(sym: str) -> int:
    if sym in ("NATURALGAS", "COPPER"):
        return 4
    return 2


def build_commodity_overview(
    *,
    force_refresh: bool = False,
    source_mode: str = "auto",
    frames_provider: Optional[Callable[..., Dict[str, Any]]] = None,
    fx_provider: Optional[Callable[[], Tuple[Optional[float], str]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build market-wide commodity benchmark overview with spreads, parity, VaR, and DXY beta."""
    catalog: Dict[str, Dict[str, Any]] = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if frames_provider is not None:
        try:
            bundle = frames_provider(list(catalog.keys()), force_refresh=force_refresh, source_mode=source_mode)
        except TypeError:
            bundle = frames_provider(list(catalog.keys()), force_refresh=force_refresh)
    else:
        bundle = fetch_commodity_frames(list(catalog.keys()), force_refresh=force_refresh, source_mode=source_mode)
    frames_map: Dict[str, Dict[str, pd.DataFrame]] = bundle.get("frames") or {}
    sources_map: Dict[str, str] = dict(bundle.get("sources") or {})
    dxy_1d: pd.DataFrame = bundle.get("dxy_1d") if isinstance(bundle.get("dxy_1d"), pd.DataFrame) else pd.DataFrame()
    errors: Dict[str, str] = bundle.get("errors") or {}
    fx_usd_inr, fx_source = (fx_provider or get_fx_usd_inr)()

    rows: List[Dict[str, Any]] = []
    latest_usd: Dict[str, float] = {}

    for sym, meta in catalog.items():
        b = frames_map.get(sym) or {}
        df_1d = b.get("1d") if isinstance(b.get("1d"), pd.DataFrame) else pd.DataFrame()
        df_15m = b.get("15m") if isinstance(b.get("15m"), pd.DataFrame) else pd.DataFrame()
        if df_1d.empty and df_15m.empty:
            continue
        sym_src = str(sources_map.get(sym) or YFINANCE_SOURCE)
        bn_sym = str(meta.get("binance_symbol") or "")
        dq_src = f"binance_usdm:{bn_sym}" if (sym_src == BINANCE_SOURCE and bn_sym) else f"yfinance:{meta['yahoo_ticker']}"

        # Prefer latest 15m close if available, else 1d close.
        px_series = df_15m["close"] if not df_15m.empty else df_1d["close"]
        price_usd = round(float(px_series.iloc[-1]), _price_decimals(sym))
        latest_usd[sym] = price_usd

        chg_24h = None
        if len(df_1d) >= 2 and float(df_1d["close"].iloc[-2]) > 0:
            prev_c = float(df_1d["close"].iloc[-2])
            last_1d = float(df_1d["close"].iloc[-1])
            ref_last = price_usd if not df_15m.empty else last_1d
            chg_24h = round(((ref_last - prev_c) / prev_c) * 100.0, 2)

        t_sum = _tf_trend_summary(df_1d, "1d")
        atr_pct = _compute_atr_pct(df_1d)
        var_metrics = compute_historical_var_cvar(df_1d["close"], confidence=0.95, min_periods=30, window_label="1d") if not df_1d.empty else None
        dxy_corr = compute_dxy_correlation(df_1d, dxy_1d, lookback=60, min_periods=30)

        dq_target = df_15m if not df_15m.empty else df_1d
        dq_tf = "15m" if not df_15m.empty else "1d"
        _, dq_env = evaluate_ohlcv_quality_envelope(
            dq_target,
            symbol=sym,
            timeframe=dq_tf,
            source=dq_src,
            max_live_age_sec=1800.0 if dq_tf == "15m" else 172800.0,
            max_stale_age_sec=7200.0 if dq_tf == "15m" else 432000.0,
            now_utc=ref_now,
            enforce_live_freshness=True,
        )

        rows.append({
            "symbol": sym,
            "yahoo_ticker": meta["yahoo_ticker"],
            "binance_symbol": bn_sym or None,
            "name": meta["name"],
            "category": meta["category"],
            "usd_unit": meta["usd_unit"],
            "mcx_unit": meta["mcx_unit"],
            "mcx_ref_contract": meta["mcx_ref_contract"],
            "price_usd": price_usd,
            "mcx_parity_inr": convert_usd_to_mcx_inr(price_usd, sym, fx_usd_inr),
            "parity_mode": "ESTIMATED_PARITY_INR" if fx_usd_inr else "FX_UNAVAILABLE",
            "change_24h_pct": chg_24h,
            "rsi14": t_sum.get("rsi14"),
            "ema20": t_sum.get("ema20"),
            "ema50": t_sum.get("ema50"),
            "trend": t_sum.get("bias", "UNKNOWN"),
            "atr_pct": atr_pct,
            "data_quality": dq_env.to_dict(),
            "var_cvar_95": var_metrics,
            "dxy_corr_60d": dxy_corr,
            "oi_mode": "PRICE_VOLUME_ONLY",
            "data_source": sym_src,
        })

    gold_silver_ratio = None
    if latest_usd.get("GOLD") and latest_usd.get("SILVER", 0) > 0:
        gold_silver_ratio = round(latest_usd["GOLD"] / latest_usd["SILVER"], 2)

    brent_wti_spread = None
    if latest_usd.get("BRENT") is not None and latest_usd.get("CRUDEOIL") is not None:
        brent_wti_spread = round(latest_usd["BRENT"] - latest_usd["CRUDEOIL"], 2)

    dxy_last = None
    dxy_chg = None
    dxy_regime = "UNAVAILABLE"
    if not dxy_1d.empty:
        dxy_last = round(float(dxy_1d["close"].iloc[-1]), 2)
        if len(dxy_1d) >= 2 and float(dxy_1d["close"].iloc[-2]) > 0:
            prev_d = float(dxy_1d["close"].iloc[-2])
            dxy_chg = round(((dxy_last - prev_d) / prev_d) * 100.0, 2)
            dxy_regime = "USD_STRENGTH" if dxy_chg >= 0.3 else ("USD_SOFTNESS" if dxy_chg <= -0.3 else "NEUTRAL")

    return {
        "status": "live" if rows else "unavailable",
        "data_source": _envelope_source_label(sources_map, [r["symbol"] for r in rows]),
        "sources": {r["symbol"]: r["data_source"] for r in rows},
        "source_mode": str(bundle.get("source_mode") or source_mode),
        "parity_disclaimer": _PARITY_DISCLAIMER,
        "oi_mode": "PRICE_VOLUME_ONLY",
        "paper_only": True,
        "session": get_mcx_session_status(),
        "fx_usd_inr": round(fx_usd_inr, 4) if fx_usd_inr else None,
        "fx_source": fx_source,
        "spreads": {
            "gold_silver_ratio": gold_silver_ratio,
            "brent_wti_spread_usd": brent_wti_spread,
            "dxy_last": dxy_last,
            "dxy_change_pct": dxy_chg,
            "dxy_regime": dxy_regime,
        },
        "commodities": rows,
        "errors": errors,
        "cache_hit": bool(bundle.get("cache_hit", False)),
        "updated_at": ref_now.isoformat(),
    }


def scan_commodity_mtf_setups(
    symbols: Optional[List[str]] = None,
    *,
    exec_tf: str = "15m",
    force_refresh: bool = False,
    source_mode: str = "auto",
    risk_state: Optional[Dict[str, Any]] = None,
    capital_inr: Optional[float] = None,
    frames_provider: Optional[Callable[..., Dict[str, Any]]] = None,
    fx_provider: Optional[Callable[[], Tuple[Optional[float], str]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate commodities across 1D + 4H + execution SMC TF (15m/1h/4h) + 7-Step Paper Gatekeeper."""
    catalog: Dict[str, Dict[str, Any]] = dict(getattr(settings, "COMMODITY_SYMBOLS", {}))
    sym_list = [s for s in (symbols or list(catalog.keys())) if s in catalog][:6]
    tf_clean = str(exec_tf or "15m").strip().lower()
    if tf_clean not in ("15m", "1h", "4h"):
        tf_clean = "15m"
    age_limits = {"15m": (1800.0, 7200.0), "1h": (5400.0, 14400.0), "4h": (18000.0, 43200.0)}[tf_clean]
    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if frames_provider is not None:
        try:
            bundle = frames_provider(sym_list, force_refresh=force_refresh, source_mode=source_mode)
        except TypeError:
            bundle = frames_provider(sym_list, force_refresh=force_refresh)
    else:
        bundle = fetch_commodity_frames(sym_list, force_refresh=force_refresh, source_mode=source_mode)
    frames_map: Dict[str, Dict[str, pd.DataFrame]] = bundle.get("frames") or {}
    sources_map: Dict[str, str] = dict(bundle.get("sources") or {})
    fx_usd_inr, fx_source = (fx_provider or get_fx_usd_inr)()
    cap_inr = float(capital_inr if capital_inr is not None else getattr(settings, "PAPER_TRADING_CAPITAL", 500000.0))

    setups: List[Dict[str, Any]] = []
    for sym in sym_list:
        meta = catalog[sym]
        b = frames_map.get(sym) or {}
        sym_src = str(sources_map.get(sym) or YFINANCE_SOURCE)
        bn_sym = str(meta.get("binance_symbol") or "")
        dq_src = f"binance_usdm:{bn_sym}" if (sym_src == BINANCE_SOURCE and bn_sym) else f"yfinance:{meta['yahoo_ticker']}"
        df_1d = b.get("1d") if isinstance(b.get("1d"), pd.DataFrame) else pd.DataFrame()
        df_4h = b.get("4h") if isinstance(b.get("4h"), pd.DataFrame) else pd.DataFrame()
        df_15m = b.get("15m") if isinstance(b.get("15m"), pd.DataFrame) else pd.DataFrame()
        df_1h = b.get("1h") if isinstance(b.get("1h"), pd.DataFrame) else pd.DataFrame()
        exec_df = {"15m": df_15m, "1h": df_1h, "4h": df_4h}[tf_clean]

        htf = compute_htf_bias(df_1d, df_4h)
        pref_dir = htf["htf_trend"] if htf["htf_trend"] in ("BULLISH", "BEARISH") else None

        cleaned_15m, dq_env = evaluate_ohlcv_quality_envelope(
            exec_df,
            symbol=sym,
            timeframe=tf_clean,
            source=dq_src,
            max_live_age_sec=age_limits[0],
            max_stale_age_sec=age_limits[1],
            now_utc=ref_now,
            enforce_live_freshness=True,
        )

        if cleaned_15m.empty or len(cleaned_15m) < 12:
            cl = evaluate_pretrade_checklist({
                "symbol": sym,
                "market": "COMMODITY",
                "direction": "LONG" if pref_dir == "BULLISH" else ("SHORT" if pref_dir == "BEARISH" else ""),
                "regime": "UNKNOWN",
                "htf_trend": htf["htf_trend"],
                "quote_fresh": False,
                "oi_mode": "PRICE_VOLUME_ONLY",
                **(risk_state or {}),
            })
            setups.append({
                "symbol": sym,
                "exec_tf": tf_clean,
                "yahoo_ticker": meta["yahoo_ticker"],
                "binance_symbol": bn_sym or None,
                "usd_unit": meta["usd_unit"],
                "mcx_unit": meta["mcx_unit"],
                "status": "unavailable",
                "reason": f"KLINES_{tf_clean.upper()}_UNAVAILABLE",
                "ltp_usd": None,
                "mcx_parity_inr": None,
                "htf": htf,
                "ltf_15m": None,
                "data_quality": dq_env.to_dict(),
                "checklist": cl,
                "decision": "NO_TRADE",
                "oi_mode": "PRICE_VOLUME_ONLY",
                "data_source": sym_src,
                "paper_only": True,
            })
            continue

        ltp_usd = round(float(cleaned_15m["close"].iloc[-1]), _price_decimals(sym))
        vol_ok, vol_ratio = compute_ltf_volume_confirmation(cleaned_15m)
        news_ctx: Optional[Dict[str, Any]] = None
        if frames_provider is None:
            try:
                from agents.market_intelligence.news_engine import get_market_news_intelligence
                news_ctx = get_market_news_intelligence(market="COMMODITY", symbol=sym)
            except Exception as exc:
                logger.debug("[CommodityScanner] News context skipped for %s: %s", sym, exc)
        ob = analyze_orderblock_setup(
            sym,
            cleaned_15m,
            preferred_direction=pref_dir,
            drop_incomplete=False,
            timeframe=tf_clean,
            news_context=news_ctx,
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

        htf_gate = htf["htf_trend"]
        if htf_gate == "CONFLICTED":
            regime_gate = "SIDEWAYS"
            htf_gate_val = "BEARISH" if direction == "LONG" else ("BULLISH" if direction == "SHORT" else "SIDEWAYS")
        elif htf_gate in ("BULLISH", "BEARISH"):
            regime_gate = htf_gate
            htf_gate_val = htf_gate
        else:
            regime_gate = "SIDEWAYS" if htf_gate == "SIDEWAYS" else "UNKNOWN"
            htf_gate_val = htf_gate

        entry_usd = float(active["z_level"]) if active else None
        sl_usd = float(active["invalidation"]) if active else None
        tp_usd = float(active["primary_target"]) if active else None

        entry_inr = convert_usd_to_mcx_inr(entry_usd, sym, fx_usd_inr) if entry_usd is not None else None
        sl_inr = convert_usd_to_mcx_inr(sl_usd, sym, fx_usd_inr) if sl_usd is not None else None
        tp_inr = convert_usd_to_mcx_inr(tp_usd, sym, fx_usd_inr) if tp_usd is not None else None

        spec = resolve_contract_spec(sym, market_hint="COMMODITY")
        sim_fill = simulate_realistic_fill(direction, entry_usd, spec=spec, is_entry=True) if (entry_usd and direction) else None
        all_in_usd = (
            estimate_market_all_in_costs(
                symbol=sym,
                direction=direction,
                entry_price=entry_usd,
                exit_price=tp_usd,
                quantity=1.0,
                market_hint="COMMODITY",
            )
            if (entry_usd and tp_usd and direction)
            else None
        )

        last_ev = ob.get("last_structure_event") or {}
        ltf_struct = str(last_ev.get("type") or (active.get("structure_event") if active else "NONE")).upper()
        checklist = evaluate_pretrade_checklist({
            "symbol": sym,
            "market": "COMMODITY",
            "direction": direction,
            "strategy_mode": "SWING" if tf_clean in ("1h", "4h") else "INTRADAY",
            "regime": regime_gate,
            "htf_trend": htf_gate_val,
            "has_ob_zone": bool(active),
            "has_fvg": len(open_fvgs) > 0,
            "has_liquidity_sweep": bool(ob.get("liquidity_levels")),
            "ltf_structure_event": ltf_struct if ltf_struct in ("BOS", "CHOCH") else "NONE",
            "volume_confirmed": vol_ok,
            "entry_price": entry_inr if entry_inr is not None else entry_usd,
            "stop_loss": sl_inr if sl_inr is not None else sl_usd,
            "target_price": tp_inr if tp_inr is not None else tp_usd,
            "capital_inr": cap_inr if fx_usd_inr else 0.0,
            "estimated_fees_inr": 0.0,
            "estimated_slippage_inr": 0.0,
            "quote_fresh": not bool(dq_env.block_trading),
            "oi_mode": "PRICE_VOLUME_ONLY",
            "event_risk": ((news_ctx or {}).get("event_risk") or {}).get("action", "UNAVAILABLE"),
            "setup_tag": f"COMMODITY_MTF_{ltf_struct}" if active else "",
            "habit_tag": "DISCIPLINED",
            **(risk_state or {}),
        })

        # Keep honest USD simulated fill & unit cost metadata attached
        rs = checklist.setdefault("risk_summary", {})
        if sim_fill is not None:
            rs["simulated_entry_fill"] = sim_fill
        if all_in_usd is not None:
            rs["all_in_unit_cost_usd"] = all_in_usd

        # MTF Discipline Gate: never approve sideways chop with weak volume or disabled 15m signals
        from agents.execution.dynamic_sl_tp import get_rule_switches as _get_rule_switches
        if tf_clean == "15m" and bool(_get_rule_switches().get("disable_15m_signals", True)):
            checklist["decision"] = "NO_TRADE"
            checklist.setdefault("blocking_reasons", []).append(
                "TIMEFRAME_15M_DISABLED: 15m signals are turned off (rule_switches.disable_15m_signals=true)."
            )
            checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1
        elif htf["htf_trend"] in ("SIDEWAYS", "CONFLICTED", "UNKNOWN") and not vol_ok and checklist["decision"] == "APPROVED_PAPER":
            checklist["decision"] = "NO_TRADE"
            checklist["blocking_reasons"].append(f"MTF Discipline Gate: HTF is {htf['htf_trend']} without {tf_clean} volume confirmation ({vol_ratio}x).")
            checklist["fail_count"] = int(checklist.get("fail_count") or 0) + 1

        setups.append({
            "symbol": sym,
            "exec_tf": tf_clean,
            "yahoo_ticker": meta["yahoo_ticker"],
            "binance_symbol": bn_sym or None,
            "name": meta["name"],
            "usd_unit": meta["usd_unit"],
            "mcx_unit": meta["mcx_unit"],
            "status": "ok",
            "ltp_usd": ltp_usd,
            "mcx_parity_inr": convert_usd_to_mcx_inr(ltp_usd, sym, fx_usd_inr),
            "htf": htf,
            "ltf_15m": {
                "active_setup": active,
                "last_structure_event": ob.get("last_structure_event"),
                "volume_confirmed": vol_ok,
                "volume_ratio": vol_ratio,
                "open_fvg_count": len(open_fvgs),
                "ob_status": ob.get("status"),
            },
            "data_quality": dq_env.to_dict(),
            "checklist": checklist,
            "decision": checklist["decision"],
            "oi_mode": "PRICE_VOLUME_ONLY",
            "data_source": sym_src,
            "paper_only": True,
        })

    approved_cnt = sum(1 for x in setups if x.get("decision") == "APPROVED_PAPER")
    return {
        "status": "live" if any(x.get("status") == "ok" for x in setups) else "unavailable",
        "data_source": _envelope_source_label(sources_map, [x["symbol"] for x in setups if x.get("status") == "ok"]),
        "sources": {x["symbol"]: x.get("data_source") for x in setups},
        "source_mode": str(bundle.get("source_mode") or source_mode),
        "parity_disclaimer": _PARITY_DISCLAIMER,
        "fx_usd_inr": round(fx_usd_inr, 4) if fx_usd_inr else None,
        "fx_source": fx_source,
        "summary": {
            "scanned": len(setups),
            "approved_paper": approved_cnt,
            "no_trade": len(setups) - approved_cnt,
        },
        "setups": setups,
        "updated_at": ref_now.isoformat(),
        "paper_only": True,
    }
