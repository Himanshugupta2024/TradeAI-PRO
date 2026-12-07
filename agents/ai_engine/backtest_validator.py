"""
TradeAI-PRO — Walk-Forward Backtesting & Validation Engine (Layer 5).
====================================================================
Implements institutional walk-forward evaluation using TimeSeriesSplitWithEmbargo,
real Layer 3/Layer 5 forecast evaluation (`compute_3class_probabilities` +
`calculate_price_range`), strict multi-class Brier score tracking, directional
hit-rate metrics, and post-tax Indian market transaction cost simulation.

Zero-Leakage Contract:
  max(train_idx) + embargo_bars < min(test_idx)
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from agents.ai_engine.time_split import TimeSeriesSplitWithEmbargo

logger = logging.getLogger(__name__)

VALIDATION_SUMMARY_KEY = "prediction_validation_summary:v1"
_DEFAULT_SUMMARY_FILE = Path(__file__).resolve().parent.parent.parent / "models" / "validation_summary.json"
_EOD_IST = datetime(2026, 1, 1, 16, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def label_3class_swing(
    df: pd.DataFrame,
    forward_bars: int = 3,
    atr_multiplier: float = 0.75,
) -> pd.Series:
    """
    Labels each bar into 3 swing classes based on forward N-bar return vs ATR:
      +1: UP (forward return >= +atr_multiplier * ATR%)
      -1: DOWN (forward return <= -atr_multiplier * ATR%)
       0: SIDEWAYS (contained within [-threshold, +threshold])
    """
    if df.empty or len(df) < forward_bars + 14:
        return pd.Series(dtype=int)

    close = df["close"]
    high = df["high"]
    low = df["low"]

    # Compute ATR14
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.ewm(span=14, adjust=False).mean()
    atr_pct = (atr / close.replace(0, np.nan))

    # Forward return over forward_bars
    fwd_close = close.shift(-forward_bars)
    fwd_ret = (fwd_close - close) / close.replace(0, np.nan)

    threshold = (atr_multiplier * atr_pct).fillna(0.02)  # default 2% if nan

    labels = pd.Series(0, index=df.index, dtype=int)
    labels = labels.where(~(fwd_ret >= threshold), 1)
    labels = labels.where(~(fwd_ret <= -threshold), -1)

    # Bars within the final forward_bars cannot be evaluated (no future)
    labels.iloc[-forward_bars:] = 0
    return labels


def calculate_indian_transaction_costs(
    entry_price: float,
    exit_price: float,
    shares: int = 100,
    is_delivery: bool = True,
) -> Dict[str, float]:
    """
    Compute authentic Indian equity transaction costs & statutory taxes:
      - Brokerage: min(₹20 per executed leg, 0.03% turnover)
      - STT: 0.1% on buy + sell turnover (delivery) or 0.025% on sell (intraday)
      - Exchange Turnover Fee: 0.00345% of total turnover
      - GST: 18% on (Brokerage + Exchange Fee)
      - Stamp Duty: 0.015% on buy turnover
      - Slippage Buffer: 0.05% of total turnover
    """
    buy_val = entry_price * shares
    sell_val = exit_price * shares
    turnover = buy_val + sell_val

    # Brokerage
    brokerage_buy = min(20.0, buy_val * 0.0003)
    brokerage_sell = min(20.0, sell_val * 0.0003)
    total_brokerage = round(brokerage_buy + brokerage_sell, 2)

    # STT
    if is_delivery:
        stt = round(turnover * 0.001, 2)
    else:
        stt = round(sell_val * 0.00025, 2)

    # Exchange txn charge (NSE equity 0.00345%)
    exchange_charges = round(turnover * 0.0000345, 2)

    # GST: 18% on brokerage + exchange
    gst = round((total_brokerage + exchange_charges) * 0.18, 2)

    # Stamp duty: 0.015% on buy
    stamp_duty = round(buy_val * 0.00015, 2)

    # Realistic execution slippage: 0.05%
    slippage = round(turnover * 0.0005, 2)

    total_cost = round(total_brokerage + stt + exchange_charges + gst + stamp_duty + slippage, 2)

    return {
        "brokerage": total_brokerage,
        "stt": stt,
        "exchange_charges": exchange_charges,
        "gst": gst,
        "stamp_duty": stamp_duty,
        "slippage": slippage,
        "total_cost": total_cost,
    }


def compute_multiclass_brier_score(
    probs: np.ndarray,
    actual_labels: np.ndarray,
) -> float:
    """
    Multi-class Brier score: 1/N * sum_i sum_c (p_ic - y_ic)^2
    where labels are 1 (UP -> col 0), -1 (DOWN -> col 1), 0 (SIDEWAYS -> col 2).
    Range: 0.0 (perfect) to 2.0 (complete inversion).
    Standard benchmark for good financial calibration: < 0.25.
    """
    if len(actual_labels) == 0:
        return 0.25

    n = len(actual_labels)
    # One-hot encode actual labels: [UP, DOWN, SIDEWAYS]
    y_onehot = np.zeros((n, 3), dtype=float)
    for idx, lbl in enumerate(actual_labels):
        if lbl == 1:
            y_onehot[idx, 0] = 1.0  # UP
        elif lbl == -1:
            y_onehot[idx, 1] = 1.0  # DOWN
        else:
            y_onehot[idx, 2] = 1.0  # SIDEWAYS

    # Ensure probabilities are 0.0-1.0 and sum to 1.0 per row
    p_normalized = probs / np.sum(probs, axis=1, keepdims=True)
    sq_err = np.sum((p_normalized - y_onehot) ** 2, axis=1)
    return round(float(np.mean(sq_err)), 4)


def _summary_file_path() -> Path:
    models_override = os.getenv("MODELS_DIR", "").strip()
    if models_override:
        return Path(models_override) / "validation_summary.json"
    return _DEFAULT_SUMMARY_FILE


def save_validation_summary(
    summary: Dict[str, Any],
    symbol: Optional[str] = None,
) -> bool:
    """Persist walk-forward validation summary to runtime_state with JSON file fallback."""
    if not isinstance(summary, dict):
        return False

    payload = dict(summary)
    if symbol:
        payload["symbol"] = symbol.upper()

    # Read existing store so per-symbol entries merge cleanly
    store: Dict[str, Any] = {}
    try:
        from db.runtime_state import get_runtime_state
        existing = get_runtime_state(VALIDATION_SUMMARY_KEY)
        if isinstance(existing, dict):
            store = existing
    except Exception:
        path = _summary_file_path()
        if path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    store = existing
            except Exception:
                store = {}

    if "by_symbol" not in store or not isinstance(store.get("by_symbol"), dict):
        store = {"latest": store if "status" in store else None, "by_symbol": {}}

    store["latest"] = payload
    if symbol:
        store["by_symbol"][symbol.upper()] = payload

    saved_db = False
    try:
        from db.runtime_state import set_runtime_state
        set_runtime_state(VALIDATION_SUMMARY_KEY, store)
        saved_db = True
    except Exception as exc:
        logger.debug("Validation summary DB save skipped: %s", exc)

    saved_file = False
    try:
        path = _summary_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(store, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        saved_file = True
    except Exception as exc:
        logger.debug("Validation summary file save skipped: %s", exc)

    return saved_db or saved_file


def load_validation_summary(symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Load persisted validation summary safely in LIGHTWEIGHT_API_MODE=true."""
    store: Optional[Dict[str, Any]] = None
    try:
        from db.runtime_state import get_runtime_state
        raw = get_runtime_state(VALIDATION_SUMMARY_KEY)
        if isinstance(raw, dict):
            store = raw
    except Exception:
        store = None

    if store is None:
        path = _summary_file_path()
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    store = raw
            except Exception:
                store = None

    if not isinstance(store, dict):
        return None

    if symbol:
        if isinstance(store.get("by_symbol"), dict):
            sym_entry = store["by_symbol"].get(symbol.upper())
            if isinstance(sym_entry, dict):
                return sym_entry
        if str(store.get("symbol", "")).upper() == symbol.upper():
            return store
        return None

    latest = store.get("latest")
    if isinstance(latest, dict):
        return latest
    if "status" in store:
        return store
    return None


def _simulate_barrier_exit(
    work_df: pd.DataFrame,
    pos: int,
    forward_bars: int,
    pred_class: int,
    stop_loss: Optional[float],
    expected_target: Optional[float],
) -> tuple[float, str]:
    """
    Simulate realistic intrabar SL/Target barrier execution over [pos+1 .. pos+forward_bars]
    with conservative same-bar SL-first ordering and opening-gap fill semantics.
    """
    end_idx = min(len(work_df) - 1, pos + max(1, int(forward_bars)))
    for k in range(pos + 1, end_idx + 1):
        bar = work_df.iloc[k]
        bar_open = float(bar.get("open", bar["close"]))
        bar_high = float(bar.get("high", bar["close"]))
        bar_low = float(bar.get("low", bar["close"]))

        if pred_class == 1:
            if stop_loss is not None and stop_loss > 0 and (bar_open <= stop_loss or bar_low <= stop_loss):
                return min(bar_open, float(stop_loss)), "STOP_LOSS"
            if expected_target is not None and expected_target > 0 and (bar_open >= expected_target or bar_high >= expected_target):
                return max(bar_open, float(expected_target)), "TARGET"
        elif pred_class == -1:
            if stop_loss is not None and stop_loss > 0 and (bar_open >= stop_loss or bar_high >= stop_loss):
                return max(bar_open, float(stop_loss)), "STOP_LOSS"
            if expected_target is not None and expected_target > 0 and (bar_open <= expected_target or bar_low <= expected_target):
                return min(bar_open, float(expected_target)), "TARGET"

    return float(work_df["close"].iloc[end_idx]), "TIME_EXIT"


def run_walk_forward_backtest(
    df: pd.DataFrame,
    n_splits: int = 4,
    embargo_bars: int = 5,
    forward_bars: int = 3,
    *,
    benchmark_close: Optional[pd.Series] = None,
    vix_series: Optional[pd.Series] = None,
    persist_summary: bool = False,
    symbol: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run walk-forward validation across chronological folds using the real
    Layer 3 (`compute_3class_probabilities`) and Layer 5 (`calculate_price_range`)
    forecast engines with causal prefix indicators and strict embargo purge.
    """
    evaluated_at = datetime.now(timezone.utc).isoformat()
    if df is None or df.empty or len(df) < 120:
        return {
            "status": "INSUFFICIENT_DATA",
            "splits": 0,
            "embargo_bars": embargo_bars,
            "horizon_bars": forward_bars,
            "sample_count": 0,
            "brier_score": None,
            "directional_accuracy": None,
            "win_rate": 0.0,
            "profit_factor": 1.0,
            "max_drawdown_pct": 0.0,
            "total_trades": 0,
            "net_pnl_after_costs": 0.0,
            "embargo_verified": True,
            "evaluated_at": evaluated_at,
        }

    from agents.ai_engine.prediction_engine import (
        calculate_supertrend,
        compute_3class_probabilities,
    )
    from agents.ai_engine.range_forecaster import calculate_price_range
    from agents.market_intelligence.watchlist_analyzer import (
        calculate_adx,
        calculate_atr,
        calculate_ema,
        calculate_macd,
        calculate_relative_strength,
        calculate_rsi,
        calculate_swing_pivots,
        calculate_volume_ratio,
    )

    work_df = df.reset_index(drop=True).copy()
    if "open" not in work_df.columns:
        work_df["open"] = work_df["close"]
    if "volume" not in work_df.columns:
        work_df["volume"] = 1000.0

    labels = label_3class_swing(work_df, forward_bars=forward_bars)
    clean_len = len(work_df) - forward_bars
    if clean_len < 60:
        return {
            "status": "INSUFFICIENT_DATA",
            "splits": 0,
            "embargo_bars": embargo_bars,
            "horizon_bars": forward_bars,
            "sample_count": 0,
            "brier_score": None,
            "directional_accuracy": None,
            "win_rate": 0.0,
            "profit_factor": 1.0,
            "max_drawdown_pct": 0.0,
            "total_trades": 0,
            "net_pnl_after_costs": 0.0,
            "embargo_verified": True,
            "evaluated_at": evaluated_at,
        }

    clean_df = work_df.iloc[:clean_len]
    y = labels.iloc[:clean_len].values

    splitter = TimeSeriesSplitWithEmbargo(n_splits=n_splits, embargo_bars=embargo_bars)

    fold_briers: List[float] = []
    correct_dir: int = 0
    total_dir_eval: int = 0
    correct_3class: int = 0
    total_samples: int = 0

    trades: List[Dict[str, float]] = []
    all_embargo_passed = True

    bench_aligned = benchmark_close.reset_index(drop=True) if benchmark_close is not None else None
    vix_aligned = vix_series.reset_index(drop=True) if vix_series is not None else None

    for train_idx, test_idx in splitter.split(clean_df):
        if max(train_idx) + embargo_bars >= min(test_idx):
            all_embargo_passed = False
            logger.error("Leakage invariant violated: max train %d >= min test %d", max(train_idx), min(test_idx))

        max_test_pos = int(max(test_idx))
        # Causal prefix up to max_test_pos only (never peeks past current test fold)
        fold_prefix = clean_df.iloc[: max_test_pos + 1]
        c_ser = fold_prefix["close"].astype(float)
        h_ser = fold_prefix["high"].astype(float)
        l_ser = fold_prefix["low"].astype(float)
        v_ser = fold_prefix["volume"].astype(float)

        ema20_ser = calculate_ema(c_ser, 20)
        ema50_ser = calculate_ema(c_ser, 50)
        ema200_ser = calculate_ema(c_ser, 200)
        rsi_ser = calculate_rsi(c_ser, 14)
        _, _, macd_hist_ser = calculate_macd(c_ser)
        atr_ser = calculate_atr(h_ser, l_ser, c_ser, 14)
        adx_ser = calculate_adx(h_ser, l_ser, c_ser, 14)
        _, st_dir_ser = calculate_supertrend(fold_prefix)

        test_y = y[test_idx]
        test_probs = np.zeros((len(test_idx), 3), dtype=float)

        for i, pos in enumerate(test_idx):
            c = float(c_ser.iloc[pos])
            e20 = float(ema20_ser.iloc[pos]) if pd.notna(ema20_ser.iloc[pos]) else c
            e50 = float(ema50_ser.iloc[pos]) if pd.notna(ema50_ser.iloc[pos]) else c
            e200 = float(ema200_ser.iloc[pos]) if pd.notna(ema200_ser.iloc[pos]) else c
            rsi_val = float(rsi_ser.iloc[pos]) if pd.notna(rsi_ser.iloc[pos]) else 50.0
            macd_h = float(macd_hist_ser.iloc[pos]) if pd.notna(macd_hist_ser.iloc[pos]) else 0.0
            atr_val = float(atr_ser.iloc[pos]) if pd.notna(atr_ser.iloc[pos]) else (c * 0.015)
            adx_val = float(adx_ser.iloc[pos]) if pd.notna(adx_ser.iloc[pos]) else 20.0
            st_dir = int(st_dir_ser.iloc[pos]) if pd.notna(st_dir_ser.iloc[pos]) else 1

            vol_ratio = calculate_volume_ratio(v_ser.iloc[: pos + 1], window=20, dt_ist=_EOD_IST)
            # Strict causality: swing pivots computed ONLY on prefix [:pos + 1]
            supports, resistances = calculate_swing_pivots(
                h_ser.iloc[: pos + 1],
                l_ser.iloc[: pos + 1],
                c_ser.iloc[: pos + 1],
                window=5,
            )

            rs_20d = 0.0
            if bench_aligned is not None and len(bench_aligned) > pos:
                rs_20d = calculate_relative_strength(c_ser.iloc[: pos + 1], bench_aligned.iloc[: pos + 1], window=20)

            vix_val = 14.5
            if vix_aligned is not None and len(vix_aligned) > pos and pd.notna(vix_aligned.iloc[pos]):
                vix_val = float(vix_aligned.iloc[pos])

            p_up, p_down, p_side, _ = compute_3class_probabilities(
                close=c,
                ema20=e20,
                ema50=e50,
                ema200=e200,
                rsi=rsi_val,
                macd_hist=macd_h,
                supertrend_dir=st_dir,
                adx=adx_val,
                vol_ratio=vol_ratio,
                rs_20d=rs_20d,
                vix_level=vix_val,
            )

            range_res = calculate_price_range(
                reference_price=c,
                atr14=atr_val,
                prob_up=p_up,
                prob_down=p_down,
                prob_sideways=p_side,
                supports=supports,
                resistances=resistances,
                vix_level=vix_val,
                horizon_bars=forward_bars,
            )

            test_probs[i] = [p_up / 100.0, p_down / 100.0, p_side / 100.0]
            actual_class = int(test_y[i])
            total_samples += 1

            # 3-class argmax tracking
            if p_up >= p_down and p_up >= p_side:
                argmax_class = 1
            elif p_down >= p_up and p_down >= p_side:
                argmax_class = -1
            else:
                argmax_class = 0
            if argmax_class == actual_class:
                correct_3class += 1

            # Directional trade signal when dominant directional probability >= 50%
            pred_class = 1 if (p_up >= 50.0 and p_up > p_down) else (-1 if (p_down >= 50.0 and p_down > p_up) else 0)
            if pred_class != 0:
                total_dir_eval += 1
                if pred_class == actual_class:
                    correct_dir += 1

                entry_p = c
                shares = 100
                sl_lvl = range_res.get("stop_loss")
                pred_target = float(range_res.get("expected_target") or entry_p)
                exit_p, exit_reason = _simulate_barrier_exit(
                    work_df,
                    pos,
                    forward_bars,
                    pred_class,
                    float(sl_lvl) if sl_lvl is not None else None,
                    pred_target,
                )

                raw_pnl = (exit_p - entry_p) * shares if pred_class == 1 else (entry_p - exit_p) * shares
                cost = calculate_indian_transaction_costs(entry_p, exit_p, shares=shares)["total_cost"]
                net_pnl = raw_pnl - cost
                horizon_close = float(work_df["close"].iloc[min(len(work_df) - 1, pos + forward_bars)])
                trades.append({
                    "raw_pnl": raw_pnl,
                    "net_pnl": net_pnl,
                    "win": 1 if net_pnl > 0 else 0,
                    "error": abs(horizon_close - pred_target),
                    "exit_reason": exit_reason,
                })

        fold_brier = compute_multiclass_brier_score(test_probs, test_y)
        fold_briers.append(fold_brier)

    avg_brier = round(float(np.mean(fold_briers)), 4) if fold_briers else None
    if total_dir_eval > 0:
        dir_acc: Optional[float] = round((correct_dir / total_dir_eval) * 100.0, 1)
    elif total_samples > 0:
        dir_acc = round((correct_3class / total_samples) * 100.0, 1)
    else:
        dir_acc = None

    total_trades = len(trades)
    wins = sum(t["win"] for t in trades)
    win_rate = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0

    errors = [t["error"] for t in trades]
    mae = round(float(np.mean(errors)), 2) if errors else 0.0
    rmse = round(float(np.sqrt(np.mean(np.square(errors)))), 2) if errors else 0.0

    total_net_pnl = round(sum(t["net_pnl"] for t in trades), 2)
    gross_gains = sum(t["net_pnl"] for t in trades if t["net_pnl"] > 0)
    gross_losses = abs(sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0))

    profit_factor = round(gross_gains / gross_losses, 2) if gross_losses > 0 else (2.0 if gross_gains > 0 else 1.0)

    equity_curve = np.cumsum([t["net_pnl"] for t in trades])
    if len(equity_curve) > 0:
        running_max = np.maximum.accumulate(equity_curve)
        drawdowns = running_max - equity_curve
        max_dd = float(np.max(drawdowns))
        max_dd_pct = round((max_dd / max(float(running_max[-1]), 10000.0)) * 100.0, 2)
    else:
        max_dd_pct = 0.0

    summary = {
        "status": "VALIDATED" if total_samples > 0 else "INSUFFICIENT_DATA",
        "splits": n_splits,
        "embargo_bars": embargo_bars,
        "horizon_bars": forward_bars,
        "sample_count": total_samples,
        "directional_sample_count": total_dir_eval,
        "brier_score": avg_brier,
        "directional_accuracy": dir_acc,
        "mae": mae,
        "rmse": rmse,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "max_drawdown_pct": max_dd_pct,
        "total_trades": total_trades,
        "net_pnl_after_costs": total_net_pnl,
        "embargo_verified": all_embargo_passed,
        "evaluated_at": evaluated_at,
    }
    if persist_summary:
        save_validation_summary(summary, symbol=symbol)
    return summary


_DEFAULT_VALIDATION_SYMBOLS = (
    "NIFTY 50",
    "RELIANCE",
    "HDFCBANK",
    "TCS",
    "INFY",
    "ICICIBANK",
    "SBIN",
    "BHARTIARTL",
)


def precompute_validation_summaries(
    symbols: Optional[List[str]] = None,
    *,
    period: str = "1y",
    n_splits: int = 4,
    embargo_bars: int = 5,
    forward_bars: int = 3,
    fetch_batch_fn=None,
) -> Dict[str, Any]:
    """
    Precompute and persist walk-forward validation summaries to Supabase (`prediction_validation_summary:v1`)
    so LIGHTWEIGHT_API_MODE=true can serve real per-symbol OOS calibration metrics.
    """
    target_syms = [str(s).strip().upper().replace(".NS", "") for s in (symbols or list(_DEFAULT_VALIDATION_SYMBOLS)) if str(s).strip()]
    if not target_syms:
        return {"ok": True, "updated": 0, "symbols": []}

    ohlcv_map: Dict[str, pd.DataFrame] = {}
    if fetch_batch_fn is not None:
        ohlcv_map = fetch_batch_fn(target_syms + ["^NSEI", "^INDIAVIX"]) or {}
    else:
        import asyncio
        from data.providers.yahoo import YahooProvider

        fetch_list = list(dict.fromkeys(target_syms + ["^NSEI", "^INDIAVIX"]))

        async def _dl():
            return await YahooProvider(timeout=12.0).get_batch_ohlcv(fetch_list, period=period, interval="1d")

        try:
            try:
                asyncio.get_running_loop()
                # Caller should avoid blocking running loop without to_thread
                ohlcv_map = {}
            except RuntimeError:
                ohlcv_map = asyncio.run(_dl()) or {}
                missing = [s for s in target_syms if s not in ohlcv_map and not (s == "NIFTY 50" and "^NSEI" in ohlcv_map)]
                for msym in missing[:4]:
                    try:
                        m_res = asyncio.run(YahooProvider(timeout=8.0).get_batch_ohlcv([msym], period=period, interval="1d")) or {}
                        if msym in m_res and not getattr(m_res[msym], "empty", True):
                            ohlcv_map[msym] = m_res[msym]
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning("[ValidationPrecompute] Batch download failed: %s", exc)
            ohlcv_map = {}

    nifty_df = ohlcv_map.get("^NSEI")
    vix_df = ohlcv_map.get("^INDIAVIX")
    bench_s = nifty_df["close"] if (nifty_df is not None and not nifty_df.empty and "close" in nifty_df.columns) else None
    vix_s = vix_df["close"] if (vix_df is not None and not vix_df.empty and "close" in vix_df.columns) else None

    updated_syms: List[str] = []
    for sym in target_syms:
        df = ohlcv_map.get(sym)
        if (df is None or df.empty) and sym == "NIFTY 50":
            df = nifty_df
        if df is None or df.empty or len(df) < 120:
            continue
        try:
            res = run_walk_forward_backtest(
                df,
                n_splits=n_splits,
                embargo_bars=embargo_bars,
                forward_bars=forward_bars,
                benchmark_close=bench_s,
                vix_series=vix_s,
                persist_summary=True,
                symbol=sym,
            )
            if res.get("status") == "VALIDATED":
                updated_syms.append(sym)
        except Exception as exc:
            logger.debug("[ValidationPrecompute] Failed for %s: %s", sym, exc)

    return {
        "ok": True,
        "updated": len(updated_syms),
        "symbols": updated_syms,
    }
