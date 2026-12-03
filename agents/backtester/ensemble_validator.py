"""
Ensemble Walk-Forward Validator.

Measures the actual prediction accuracy of the ensemble over historical data
using a walk-forward approach — trains on older data, tests on newer data,
then slides the window forward. Prevents lookahead bias.

Metrics computed per fold and overall:
  - Direction accuracy (UP/DOWN prediction correctness)
  - Precision / Recall for UP and DOWN signals
  - Average confidence when correct vs incorrect (calibration check)
  - Profit factor: (sum of wins × RR) / (sum of losses)
  - Trade quality distribution (% A/B/C/D grade signals)

Usage:
    from agents.backtester.ensemble_validator import run_walk_forward_validation
    results = run_walk_forward_validation("BTC/USDT", timeframe="4h", n_folds=5)
    print(results["summary"])
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)


@dataclass
class FoldResult:
    """Results for a single walk-forward fold."""
    fold_idx:         int
    train_start:      str
    train_end:        str
    test_start:       str
    test_end:         str
    n_predictions:    int
    n_correct:        int
    accuracy:         float        # %
    precision_up:     float        # % correct when predicted UP
    precision_down:   float        # % correct when predicted DOWN
    avg_conf_correct: float        # avg confidence on correct predictions
    avg_conf_wrong:   float        # avg confidence on wrong predictions (calibration)
    high_conf_acc:    float        # accuracy when confidence >= 60%
    n_high_conf:      int          # count of high-confidence predictions
    brier_score:      float = 0.0  # directional Brier score on fold


@dataclass
class EnsembleValidationResult:
    """Full walk-forward validation result."""
    symbol:           str
    timeframe:        str
    n_folds:          int
    overall_accuracy: float
    overall_precision_up:   float
    overall_precision_down: float
    avg_confidence:   float
    high_conf_accuracy: float      # accuracy when model is confident (>=60%)
    n_high_conf_trades: int
    profit_factor:    float        # estimated: (win_rate × RR) / (1 - win_rate)
    calibration_score: float       # conf_correct - conf_wrong (higher = better calibrated)
    folds:            list[FoldResult] = field(default_factory=list)
    summary:          str = ""
    overall_brier_score: float = 0.0
    embargo_bars:     int = 5
    embargo_verified: bool = True


def _is_crypto_symbol(symbol: str, asset_type: str | None = None) -> bool:
    if asset_type:
        return asset_type.strip().lower() == "crypto"
    sym_u = symbol.strip().upper()
    if "/" in sym_u or sym_u.endswith("USDT"):
        return True
    return sym_u in {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOT", "AVAX", "MATIC", "DOGE"}


def run_walk_forward_validation(
    symbol: str = "BTC/USDT",
    timeframe: str = "4h",
    days: int = 365,
    n_folds: int = 5,
    forward_bars: int = 8,
    high_conf_threshold: float = 60.0,
    rr_ratio: float = 2.0,
    *,
    asset_type: str | None = None,
    embargo_bars: int = 5,
    df: pd.DataFrame | None = None,
) -> EnsembleValidationResult:
    """
    Run walk-forward validation of the ensemble predictor (NSE or Crypto).

    Supports offline `df` injection, enforces `embargo_bars` purge between train
    and test folds, provides 250-bar warm context per test bar, and retrains the
    full tabular stack in isolated memory without mutating disk models or globals.
    """
    log.info("Walk-forward validation: %s %s | %d folds | %d days | embargo=%d",
             symbol, timeframe, n_folds, days, embargo_bars)

    from agents.feature_engine.indicators import calculate_indicators
    from agents.feature_engine.trend import classify_trend

    if df is None:
        if _is_crypto_symbol(symbol, asset_type=asset_type):
            from agents.data_ingestion.binance_fetcher import fetch_historical
            df_raw = fetch_historical(symbol, timeframe=timeframe, since_days=days)
        else:
            from agents.data_ingestion.nse_fetcher import fetch_historical
            df_raw = fetch_historical(symbol, timeframe=timeframe, since_days=days)
    else:
        df_raw = df.copy()

    if df_raw is None or len(df_raw) < max(120, n_folds * 30):
        raise ValueError(f"Insufficient data for {symbol}: {len(df_raw) if df_raw is not None else 0} rows")

    df_raw.attrs["timeframe"] = timeframe
    if "RSI_14" not in df_raw.columns or "MACD" not in df_raw.columns or "EMA_20" not in df_raw.columns:
        df_work = calculate_indicators(df_raw)
    else:
        df_work = df_raw
    if "htf_trend" not in df_work.columns:
        df_work = classify_trend(df_work)
    df_work = df_work.dropna(subset=["RSI_14", "MACD", "EMA_20"]).reset_index(drop=True)
    log.info("Dataset: %d rows after cleaning", len(df_work))

    n = len(df_work)
    fold_size = n // (n_folds + 1)
    if fold_size < 15:
        raise ValueError(f"Insufficient post-clean data for {n_folds} folds: {n} rows")

    import os
    import agents.ai_engine.xgboost_model as xm
    import agents.ai_engine.lightgbm_model as lm
    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod
    import agents.ai_engine.ensemble as ens_mod

    # Snapshot globals so fold retraining never leaks outside this call
    orig_xgb = xm._predictor
    orig_lgbm = lm._predictor
    orig_logit = log_mod._LOGISTIC_PREDICTOR
    orig_meta = meta_mod._META_LEARNER
    orig_calib = cal_mod._CALIBRATOR
    with ens_mod._ENSEMBLE_CACHE_LOCK:
        orig_cache = dict(ens_mod._ENSEMBLE_PRED_CACHE)
    _orig_lw = os.environ.get("LIGHTWEIGHT_API_MODE")
    _orig_sidecar = os.environ.get("ML_SIDECAR_URL")

    fold_results: list[FoldResult] = []
    all_correct: list[int] = []
    all_conf: list[float] = []
    all_dir: list[str] = []
    all_actual: list[str] = []
    all_brier_sq: list[float] = []
    embargo_verified = True

    try:
        os.environ["LIGHTWEIGHT_API_MODE"] = "false"
        os.environ.pop("ML_SIDECAR_URL", None)

        for fold_idx in range(n_folds):
            test_start_i = fold_size * (fold_idx + 1)
            test_end_i = min(test_start_i + fold_size, n - forward_bars)
            gap = max(int(embargo_bars), int(forward_bars))
            train_end_i = max(0, test_start_i - gap)

            if train_end_i + embargo_bars > test_start_i:
                embargo_verified = False
                log.error("Embargo violation on fold %d: train_end=%d, test_start=%d", fold_idx, train_end_i, test_start_i)

            train_df = df_work.iloc[:train_end_i].copy()
            test_len = test_end_i - test_start_i

            if len(train_df) < 80 or test_len < 5:
                log.warning("Fold %d: insufficient data (train=%d, test=%d) — skipping", fold_idx, len(train_df), test_len)
                continue

            log.info(
                "Fold %d: train %s->%s (%d) | test %s->%s (%d) | embargo=%d",
                fold_idx,
                _ts(train_df, 0), _ts(train_df, -1), len(train_df),
                _ts(df_work, test_start_i), _ts(df_work, test_end_i - 1), test_len, gap,
            )

            _retrain_for_fold(train_df, symbol, forward_bars=forward_bars, embargo_bars=embargo_bars)

            n_pred = 0
            n_corr = 0
            confs_corr: list[float] = []
            confs_wrong: list[float] = []
            prec_up_corr = 0
            prec_up_total = 0
            prec_dn_corr = 0
            prec_dn_total = 0
            n_high = 0
            n_high_corr = 0
            fold_brier_sq: list[float] = []

            for i in range(test_len):
                global_idx = test_start_i + i
                window = df_work.iloc[max(0, global_idx - 250) : global_idx + 1]
                if len(window) < 30:
                    continue

                try:
                    pred = ens_mod.predict_advanced(window, symbol=symbol, offline=True, force_refresh=True)
                except Exception:
                    continue

                predicted_dir = pred.get("direction", "NEUTRAL")
                conf = float(pred.get("confidence", 0.0))

                future_close = float(df_work.iloc[global_idx + forward_bars]["close"])
                current_close = float(df_work.iloc[global_idx]["close"])
                if current_close <= 0:
                    continue
                pct_move = (future_close - current_close) / current_close * 100.0
                actual_dir = "UP" if pct_move > 0 else "DOWN"
                actual_up = 1.0 if pct_move > 0 else 0.0
                p_up = float(np.clip(float(pred.get("prob_up", 50.0)) / 100.0, 0.0, 1.0))
                sq_err = (p_up - actual_up) ** 2
                fold_brier_sq.append(sq_err)
                all_brier_sq.append(sq_err)

                if predicted_dir in ("NEUTRAL", "SKIP"):
                    continue

                is_correct = (predicted_dir == actual_dir)
                n_pred += 1
                if is_correct:
                    n_corr += 1
                    confs_corr.append(conf)
                else:
                    confs_wrong.append(conf)

                if predicted_dir == "UP":
                    prec_up_total += 1
                    if is_correct:
                        prec_up_corr += 1
                else:
                    prec_dn_total += 1
                    if is_correct:
                        prec_dn_corr += 1

                if conf >= high_conf_threshold:
                    n_high += 1
                    if is_correct:
                        n_high_corr += 1

                all_correct.append(int(is_correct))
                all_conf.append(conf)
                all_dir.append(predicted_dir)
                all_actual.append(actual_dir)

            if n_pred == 0:
                continue

            fold_acc = n_corr / n_pred * 100.0
            fold_brier = round(float(np.mean(fold_brier_sq)), 4) if fold_brier_sq else 0.0
            fold_result = FoldResult(
                fold_idx=fold_idx,
                train_start=_ts(train_df, 0),
                train_end=_ts(train_df, -1),
                test_start=_ts(df_work, test_start_i),
                test_end=_ts(df_work, test_end_i - 1),
                n_predictions=n_pred,
                n_correct=n_corr,
                accuracy=round(fold_acc, 1),
                precision_up=round(prec_up_corr / max(prec_up_total, 1) * 100.0, 1),
                precision_down=round(prec_dn_corr / max(prec_dn_total, 1) * 100.0, 1),
                avg_conf_correct=round(float(np.mean(confs_corr)) if confs_corr else 0.0, 1),
                avg_conf_wrong=round(float(np.mean(confs_wrong)) if confs_wrong else 0.0, 1),
                high_conf_acc=round(n_high_corr / max(n_high, 1) * 100.0, 1),
                n_high_conf=n_high,
                brier_score=fold_brier,
            )
            fold_results.append(fold_result)
            log.info(
                "  Fold %d: acc=%.1f%% | brier=%.4f | prec_UP=%.1f%% | prec_DN=%.1f%% | "
                "high_conf=%d preds (%.1f%% acc)",
                fold_idx, fold_acc, fold_brier,
                fold_result.precision_up, fold_result.precision_down,
                n_high, fold_result.high_conf_acc,
            )
    finally:
        xm._predictor = orig_xgb
        lm._predictor = orig_lgbm
        log_mod._LOGISTIC_PREDICTOR = orig_logit
        meta_mod._META_LEARNER = orig_meta
        cal_mod._CALIBRATOR = orig_calib
        with ens_mod._ENSEMBLE_CACHE_LOCK:
            ens_mod._ENSEMBLE_PRED_CACHE.clear()
            ens_mod._ENSEMBLE_PRED_CACHE.update(orig_cache)
        if _orig_lw is None:
            os.environ.pop("LIGHTWEIGHT_API_MODE", None)
        else:
            os.environ["LIGHTWEIGHT_API_MODE"] = _orig_lw
        if _orig_sidecar is None:
            os.environ.pop("ML_SIDECAR_URL", None)
        else:
            os.environ["ML_SIDECAR_URL"] = _orig_sidecar

    if not fold_results:
        raise RuntimeError("No fold results — dataset too small or prediction errors")

    total_preds = sum(f.n_predictions for f in fold_results)
    total_correct = sum(f.n_correct for f in fold_results)
    overall_acc = total_correct / max(total_preds, 1) * 100.0

    all_c = np.array(all_correct, dtype=float)
    all_cf = np.array(all_conf, dtype=float)

    avg_conf = float(np.mean(all_cf)) if len(all_cf) > 0 else 0.0
    corr_mask = all_c == 1
    conf_corr_avg = float(np.mean(all_cf[corr_mask])) if corr_mask.any() else 0.0
    conf_wrong_avg = float(np.mean(all_cf[~corr_mask])) if (~corr_mask).any() else 0.0
    calibration = conf_corr_avg - conf_wrong_avg

    total_high = sum(f.n_high_conf for f in fold_results)
    total_high_corr = sum(int(f.high_conf_acc * f.n_high_conf / 100) for f in fold_results)
    high_acc = total_high_corr / max(total_high, 1) * 100.0

    up_pred = [d for d in all_dir if d == "UP"]
    up_corr = [c for d, c in zip(all_dir, all_correct) if d == "UP" and c == 1]
    dn_pred = [d for d in all_dir if d == "DOWN"]
    dn_corr = [c for d, c in zip(all_dir, all_correct) if d == "DOWN" and c == 1]

    prec_up = len(up_corr) / max(len(up_pred), 1) * 100.0
    prec_dn = len(dn_corr) / max(len(dn_pred), 1) * 100.0

    win_rate = overall_acc / 100.0
    pf = (win_rate * rr_ratio) / max(1.0 - win_rate, 0.01)
    overall_brier = round(float(np.mean(all_brier_sq)), 4) if all_brier_sq else 0.0

    summary = _build_summary(
        symbol, timeframe, n_folds, fold_results,
        overall_acc, prec_up, prec_dn, avg_conf,
        high_acc, total_high, pf, calibration,
    )

    result = EnsembleValidationResult(
        symbol=symbol,
        timeframe=timeframe,
        n_folds=len(fold_results),
        overall_accuracy=round(overall_acc, 2),
        overall_precision_up=round(prec_up, 1),
        overall_precision_down=round(prec_dn, 1),
        avg_confidence=round(avg_conf, 1),
        high_conf_accuracy=round(high_acc, 1),
        n_high_conf_trades=total_high,
        profit_factor=round(pf, 2),
        calibration_score=round(calibration, 1),
        folds=fold_results,
        summary=summary,
        overall_brier_score=overall_brier,
        embargo_bars=embargo_bars,
        embargo_verified=embargo_verified,
    )

    log.info("Walk-forward complete:\n%s", summary)
    return result


# ── Helpers ────────────────────────────────────────────────────────────────────

def _retrain_for_fold(
    train_df: pd.DataFrame,
    symbol: str,
    forward_bars: int = 8,
    embargo_bars: int = 5,
) -> None:
    """
    Retrain the full tabular stack (XGBoost, LightGBM, Logistic, plus Meta & Calibrator
    when sufficient OOS split rows exist) in isolated memory (`save=False`).
    """
    import agents.ai_engine.xgboost_model as xm
    import agents.ai_engine.lightgbm_model as lm
    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod
    import agents.ai_engine.ensemble as ens_mod
    from agents.ai_engine.fallback_predictor import predict_batch as fallback_predict_batch
    from agents.feature_engine.regime_classifier import detect_two_axis_regime_series

    with ens_mod._ENSEMBLE_CACHE_LOCK:
        ens_mod._ENSEMBLE_PRED_CACHE.clear()

    # Fresh unfitted in-memory predictors (model_path="" ensures no disk read or write)
    xgb_pred = xm.XGBoostPredictor(model_path="")
    lgbm_pred = lm.LightGBMPredictor(model_path="")
    logit_pred = log_mod.LogisticBaselinePredictor(model_path="", scaler_path="")
    meta_pred = meta_mod.MetaStackingLearner(model_path="")
    cal_pred = cal_mod.ProbabilityCalibrator(model_path="")

    xm._predictor = xgb_pred
    lm._predictor = lgbm_pred
    log_mod._LOGISTIC_PREDICTOR = logit_pred
    meta_mod._META_LEARNER = meta_pred
    cal_mod._CALIBRATOR = cal_pred

    try:
        n = len(train_df)
        close = train_df["close"].astype(float)
        fwd = close.shift(-forward_bars)
        y_dir = (fwd > close).fillna(False).astype(int).values
        valid_n = max(0, n - forward_bars)
        if valid_n < 60:
            return

        # Chronological base vs OOS meta/calib split with embargo
        eb = max(1, int(embargo_bars))
        if valid_n >= 160:
            base_end = int(valid_n * 0.60)
            oos_start = base_end + eb
            base_df = train_df.iloc[:base_end].copy()
            y_base = y_dir[:base_end]
        else:
            base_df = train_df.iloc[:valid_n].copy()
            y_base = y_dir[:valid_n]
            oos_start = valid_n

        # Fit XGBoost & LightGBM on directional P(UP) targets (save=False)
        xgb_pred.train(
            base_df,
            use_optuna=False,
            test_size=0.2,
            embargo_bars=min(eb, max(1, len(base_df) // 10)),
            forward_bars=forward_bars,
            keep_timeouts=True,
            round_trip_cost_pct=0.0,
            save=False,
        )
        lgbm_pred.train(
            base_df,
            use_optuna=False,
            test_size=0.2,
            embargo_bars=min(eb, max(1, len(base_df) // 10)),
            forward_bars=forward_bars,
            keep_timeouts=True,
            round_trip_cost_pct=0.0,
            save=False,
        )

        if len(base_df) >= 20 and len(np.unique(y_base)) >= 2:
            logit_pred.fit(base_df, y_base, save=False)

        # Fit isolated MetaStackingLearner & ProbabilityCalibrator if enough OOS rows exist
        if valid_n - oos_start >= 45 + eb and xgb_pred.is_fitted and lgbm_pred.is_fitted and logit_pred.is_fitted:
            oos_df_full = train_df.iloc[:valid_n]
            xgb_s = xgb_pred.predict_batch(oos_df_full).values / 100.0
            lgb_s = lgbm_pred.predict_batch(oos_df_full).values / 100.0
            log_s = logit_pred.predict_batch(oos_df_full).values / 100.0
            try:
                stat_s = fallback_predict_batch(oos_df_full).values / 100.0
            except Exception:
                stat_s = np.full(valid_n, 0.5)
            try:
                reg_df = detect_two_axis_regime_series(oos_df_full, lookback=50)
            except Exception:
                reg_df = pd.DataFrame(
                    {"trend_score": np.zeros(valid_n), "volatility_score": np.full(valid_n, 0.5)}
                )

            oos_len = valid_n - oos_start
            mid = oos_start + max(20, (oos_len - eb) // 2)
            cal_start = mid + eb
            if cal_start + 20 <= valid_n:
                rows = []
                for idx in range(oos_start, valid_n):
                    r = oos_df_full.iloc[idx]
                    rr = reg_df.iloc[idx]
                    c_v = max(float(r.get("close", 1.0) or 1.0), 1.0)
                    adx_v = float(r.get("ADX_14", 20.0) or 20.0)
                    atr_v = float(r.get("ATR_14", 1.0) or 1.0)
                    rows.append(
                        meta_mod.build_meta_feature_vector(
                            xgb_prob=float(xgb_s[idx]),
                            lgbm_prob=float(lgb_s[idx]),
                            lstm_prob=0.5,
                            logit_prob=float(log_s[idx]),
                            stat_score=float(stat_s[idx]),
                            trend_score=float(rr.get("trend_score", 0.0)),
                            volatility_score=float(rr.get("volatility_score", 0.5)),
                            adx=adx_v,
                            atr_pct=atr_v / c_v,
                        ).iloc[0]
                    )
                meta_mat = pd.DataFrame(rows, columns=meta_mod.META_FEATURE_NAMES)
                n_m = mid - oos_start
                n_c_offset = cal_start - oos_start
                X_m = meta_mat.iloc[:n_m]
                y_m = y_dir[oos_start:mid]
                X_c = meta_mat.iloc[n_c_offset:]
                y_c = y_dir[cal_start:valid_n]

                if len(X_m) >= 20 and len(np.unique(y_m)) >= 2:
                    meta_pred.fit(X_m, y_m, save=False)
                    if meta_pred.is_fitted and not meta_pred.is_degenerate() and meta_pred._model is not None:
                        if len(X_c) >= 20 and len(np.unique(y_c)) >= 2:
                            cal_pred.fit_calibration(meta_pred._model, X_c, y_c, save=False)
    except Exception as exc:
        log.debug("Fold retrain failed (non-critical): %s", exc)


def _ts(df: pd.DataFrame, idx: int) -> str:
    """Get timestamp string from df at integer position."""
    try:
        ts_col = "timestamp" if "timestamp" in df.columns else None
        if ts_col:
            return str(df[ts_col].iloc[idx])[:10]
        return str(df.index[idx])[:10]
    except Exception:
        return "?"


def _build_summary(
    symbol, timeframe, n_folds, fold_results,
    overall_acc, prec_up, prec_dn, avg_conf,
    high_acc, total_high, pf, calibration,
) -> str:
    lines = [
        "=" * 56,
        f"  ENSEMBLE WALK-FORWARD VALIDATION — {symbol} {timeframe}",
        "=" * 56,
        f"  Folds completed     : {len(fold_results)} / {n_folds}",
        f"  Overall Accuracy    : {overall_acc:.1f}%",
        f"  Precision UP        : {prec_up:.1f}%",
        f"  Precision DOWN      : {prec_dn:.1f}%",
        f"  Avg Confidence      : {avg_conf:.1f}%",
        f"  High-Conf Accuracy  : {high_acc:.1f}% ({total_high} trades, conf>=60%)",
        f"  Estimated PF (1:2RR): {pf:.2f}",
        f"  Calibration Score   : {calibration:+.1f}  (pos = well calibrated)",
        "-" * 56,
        "  Per-Fold Breakdown:",
    ]
    for f in fold_results:
        lines.append(
            f"  Fold {f.fold_idx} [{f.test_start}] "
            f"Acc={f.accuracy:.0f}% "
            f"UP={f.precision_up:.0f}% DN={f.precision_down:.0f}% "
            f"HiConf={f.n_high_conf}preds/{f.high_conf_acc:.0f}%"
        )
    lines.append("=" * 56)
    return "\n".join(lines)


def result_to_dict(r: EnsembleValidationResult) -> dict:
    """Convert result to JSON-serializable dict for API responses."""
    return {
        "symbol":                r.symbol,
        "timeframe":             r.timeframe,
        "n_folds":               r.n_folds,
        "overall_accuracy":      r.overall_accuracy,
        "overall_precision_up":  r.overall_precision_up,
        "overall_precision_down": r.overall_precision_down,
        "avg_confidence":        r.avg_confidence,
        "high_conf_accuracy":    r.high_conf_accuracy,
        "n_high_conf_trades":    r.n_high_conf_trades,
        "profit_factor":         r.profit_factor,
        "calibration_score":     r.calibration_score,
        "overall_brier_score":   r.overall_brier_score,
        "embargo_bars":          r.embargo_bars,
        "embargo_verified":      r.embargo_verified,
        "summary":               r.summary,
        "folds": [
            {
                "fold_idx":         f.fold_idx,
                "train_start":      f.train_start,
                "train_end":        f.train_end,
                "test_start":       f.test_start,
                "test_end":         f.test_end,
                "n_predictions":    f.n_predictions,
                "n_correct":        f.n_correct,
                "accuracy":         f.accuracy,
                "precision_up":     f.precision_up,
                "precision_down":   f.precision_down,
                "avg_conf_correct": f.avg_conf_correct,
                "avg_conf_wrong":   f.avg_conf_wrong,
                "high_conf_acc":    f.high_conf_acc,
                "n_high_conf":      f.n_high_conf,
                "brier_score":      f.brier_score,
            }
            for f in r.folds
        ],
    }
