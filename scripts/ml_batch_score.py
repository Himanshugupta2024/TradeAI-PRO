"""
GitHub Actions Batch ML Worker — replaces Render Account 2 `trading-ml` sidecar.

Runs full XGBoost / LightGBM / Logistic / Calibrator inference inside GitHub
Actions (16 GB RAM, free on public repo) and persists predictions, validation
summaries, and a freshness heartbeat into Supabase `runtime_state`.

Security & honesty guarantees:
  * Paper-trading intelligence only; never touches live brokers.
  * Never prints DATABASE_URL or credentials.
  * Uses `data-api.binance.vision` for crypto klines (avoids HTTP 451 on US runners)
    with Yahoo Chart v8 fallback.
  * Never fabricates probabilities, Brier scores, or dummy models.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Defaults applied in main() so importing helpers in tests never mutates process env.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import requests
from dotenv import load_dotenv

load_dotenv(ROOT / ".env", override=False)

from config.logger import get_logger

log = get_logger("ml_batch_score")

HEARTBEAT_KEY = "ml_batch_heartbeat:v1"
CRYPTO_BATCH_KEY = "crypto_ml_batch:v1"
DEFAULT_FRESHNESS_TTL_SEC = 14400  # 4h covers 3h cron cadence with jitter buffer
BINANCE_VISION_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
YAHOO_CHART_V8_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
CRYPTO_YAHOO_MAP = {
    "BTC/USDT": "BTC-USD",
    "ETH/USDT": "ETH-USD",
    "SOL/USDT": "SOL-USD",
}


def _default_nse_symbols() -> list[str]:
    from scripts.train_and_publish import DEFAULT_NSE_SYMBOLS

    return list(DEFAULT_NSE_SYMBOLS)


def _default_crypto_symbols() -> list[str]:
    from scripts.train_and_publish import DEFAULT_CRYPTO_SYMBOLS

    return list(DEFAULT_CRYPTO_SYMBOLS)


def _parse_symbols(raw: str) -> list[str]:
    return [s.strip().upper() for s in (raw or "").split(",") if s.strip()]


def _has_db() -> bool:
    return bool(str(os.environ.get("DATABASE_URL") or "").strip())


def _sync_bundle_to_dir(bundle_key: str, target_dir: Path, *, allow_db: bool = True) -> dict[str, Any]:
    """Sync a whitelisted model bundle from Supabase runtime_state, or inspect local disk."""
    from api.model_sync import BUNDLE_KEY, apply_bundle, current_status, sync_from_db, validate_bundle
    from db.runtime_state import get_runtime_state

    if allow_db and _has_db():
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            if bundle_key == BUNDLE_KEY:
                res = sync_from_db(target_dir=target_dir)
                if res.get("ok"):
                    return {
                        "ok": True,
                        "source": "supabase_sync",
                        "version": res.get("version"),
                        "applied": bool(res.get("applied")),
                    }
                log.warning("[ml-batch] %s sync skipped/failed: %s", bundle_key, res.get("error") or res.get("reason"))
            else:
                bundle = get_runtime_state(bundle_key)
                if isinstance(bundle, dict):
                    ok, reason = validate_bundle(bundle)
                    if ok:
                        status = current_status(target_dir)
                        cur_ver = (status.get("bundle") or {}).get("version")
                        new_ver = bundle.get("version")
                        if cur_ver and str(new_ver) <= str(cur_ver):
                            return {"ok": True, "source": "supabase_sync", "version": cur_ver, "applied": False}
                        applied = apply_bundle(bundle, target_dir=target_dir)
                        return {
                            "ok": bool(applied.get("ok")),
                            "source": "supabase_sync",
                            "version": applied.get("version"),
                            "applied": bool(applied.get("ok")),
                        }
                    log.warning("[ml-batch] %s failed validation: %s", bundle_key, reason)
        except Exception as exc:
            log.warning("[ml-batch] %s DB sync error: %s", bundle_key, exc)

    st = current_status(target_dir)
    present = st.get("files_present") or []
    has_pkl = any(name in present for name in ("xgb_model.pkl", "lgbm_model.pkl", "logistic_model.pkl"))
    return {
        "ok": has_pkl,
        "source": "local_disk" if has_pkl else "none",
        "version": (st.get("bundle") or {}).get("version") or ("local" if has_pkl else None),
        "applied": False,
        "files_present": present,
    }


def fetch_crypto_daily_ohlcv(symbol: str, *, limit: int = 260, timeout: int = 15) -> tuple[pd.DataFrame, str]:
    """Fetch crypto daily candles from Binance Vision first (no US 451), then Yahoo Chart v8."""
    pair = symbol.replace("/", "").replace("-", "").upper()
    try:
        resp = requests.get(
            BINANCE_VISION_KLINES_URL,
            params={"symbol": pair, "interval": "1d", "limit": int(limit)},
            timeout=timeout,
        )
        if resp.status_code == 200:
            rows = resp.json()
            if isinstance(rows, list) and len(rows) >= 60:
                df = pd.DataFrame(
                    [
                        {
                            "timestamp": pd.to_datetime(int(r[0]), unit="ms", utc=True),
                            "open": float(r[1]),
                            "high": float(r[2]),
                            "low": float(r[3]),
                            "close": float(r[4]),
                            "volume": float(r[5]),
                        }
                        for r in rows
                    ]
                )
                return df, "BINANCE_VISION"
        else:
            log.warning("[ml-batch] Binance Vision %s HTTP %s", pair, resp.status_code)
    except Exception as exc:
        log.warning("[ml-batch] Binance Vision %s error: %s", pair, exc)

    yahoo_sym = CRYPTO_YAHOO_MAP.get(symbol.upper(), pair.replace("USDT", "-USD"))
    try:
        resp = requests.get(
            YAHOO_CHART_V8_URL.format(symbol=yahoo_sym),
            params={"range": "1y", "interval": "1d"},
            headers={"User-Agent": "Mozilla/5.0 TradeAI-BatchML/1.0"},
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            res = ((data.get("chart") or {}).get("result") or [None])[0] or {}
            ts = res.get("timestamp") or []
            q = ((res.get("indicators") or {}).get("quote") or [None])[0] or {}
            if len(ts) >= 60 and q.get("close"):
                df = pd.DataFrame(
                    {
                        "timestamp": pd.to_datetime(ts, unit="s", utc=True),
                        "open": q.get("open"),
                        "high": q.get("high"),
                        "low": q.get("low"),
                        "close": q.get("close"),
                        "volume": q.get("volume"),
                    }
                ).dropna(subset=["open", "high", "low", "close"])
                if len(df) >= 60:
                    return df.tail(limit).reset_index(drop=True), "YAHOO_CHART_V8"
    except Exception as exc:
        log.warning("[ml-batch] Yahoo v8 %s error: %s", yahoo_sym, exc)

    return pd.DataFrame(), "UNAVAILABLE"


def score_crypto_symbols(
    symbols: list[str],
    models_dir: Path,
    *,
    bundle_version: Optional[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, bool]]:
    """Run isolated crypto XGB/LGBM models over daily bars without mixing ^NSEI/^INDIAVIX."""
    from agents.ai_engine.lightgbm_model import LightGBMPredictor
    from agents.ai_engine.xgboost_model import XGBoostPredictor

    xgb_path = models_dir / "xgb_model.pkl"
    lgbm_path = models_dir / "lgbm_model.pkl"
    xgb = XGBoostPredictor(model_path=str(xgb_path)) if xgb_path.is_file() else None
    lgbm = LightGBMPredictor(model_path=str(lgbm_path)) if lgbm_path.is_file() else None
    fitted = {
        "crypto_xgboost": bool(xgb and xgb.is_fitted),
        "crypto_lightgbm": bool(lgbm and lgbm.is_fitted),
    }
    if not any(fitted.values()):
        return {}, {"bundle": "No compatible crypto XGB/LGBM model artifacts available"}, fitted

    preds: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    now_iso = datetime.now(timezone.utc).isoformat()
    for sym in symbols:
        df, src = fetch_crypto_daily_ohlcv(sym)
        if df.empty or len(df) < 60:
            errors[sym] = f"insufficient_bars ({len(df)}) from {src}"
            continue
        votes: dict[str, dict[str, Any]] = {}
        prob_ups: list[float] = []
        if xgb and xgb.is_fitted:
            r = xgb.predict_row(df)
            if r.get("method") == "xgboost":
                votes["xgboost"] = r
                prob_ups.append(float(r["prob_up"]))
        if lgbm and lgbm.is_fitted:
            r = lgbm.predict_row(df)
            if r.get("method") == "lightgbm":
                votes["lightgbm"] = r
                prob_ups.append(float(r["prob_up"]))
        if not prob_ups:
            errors[sym] = "no_valid_model_prediction"
            continue

        avg_up = round(sum(prob_ups) / len(prob_ups), 1)
        avg_down = round(100.0 - avg_up, 1)
        direction = "UP" if avg_up >= 55.0 else ("DOWN" if avg_up < 45.0 else "NEUTRAL")
        # Enforce Crypto OOS promotion gate — never publish ungated probs as active ML.
        try:
            from agents.ai_engine.ml_promotion_gate import load_active_crypto_ml_gate
            gate = load_active_crypto_ml_gate()
        except Exception:
            gate = {"approved": False, "status": "ML_GATED", "reason": "Gate loader error"}
        ml_approved = bool(gate.get("approved"))
        preds[sym] = {
            "symbol": sym,
            "direction": direction if ml_approved else "NEUTRAL",
            "prob_up": avg_up if ml_approved else None,
            "prob_down": avg_down if ml_approved else None,
            "confidence": round(abs(avg_up - 50.0) * 2.0, 1) if ml_approved else None,
            "last_close": round(float(df["close"].iloc[-1]), 4),
            "as_of": str(df["timestamp"].iloc[-1]),
            "data_source": src,
            "source": "github_actions_ml" if ml_approved else "STATISTICAL_ML_GATED",
            "model_source": "ML_ENSEMBLE" if ml_approved else "STATISTICAL_ML_GATED",
            "worker_source": "github_actions",
            "ml_status": "VALIDATED" if ml_approved else "GATED",
            "ml_gate": gate,
            "bundle_version": bundle_version,
            "model_votes": votes if ml_approved else {},
            "scored_at": now_iso,
        }
    return preds, errors, fitted


async def score_nse_symbols(
    symbols: list[str],
    *,
    bundle_version: Optional[str],
    freshness_ttl_sec: int,
    dry_run: bool,
) -> tuple[int, dict[str, str], dict[str, bool]]:
    """Run full 6-layer prediction engine locally on NSE symbols and persist active snapshots."""
    from agents.ai_engine.ensemble import get_model_status
    from agents.ai_engine.prediction_engine import _save_persisted_prediction_sync, predict_stock_price

    status = get_model_status()
    avail = status.get("model_availability") or {}
    fitted = {
        "xgboost": bool(avail.get("xgboost")),
        "lightgbm": bool(avail.get("lightgbm")),
        "logistic": bool(avail.get("logistic")),
        "calibrator": bool(avail.get("calibrator")),
    }
    scored = 0
    errors: dict[str, str] = {}
    now_iso = datetime.now(timezone.utc).isoformat()
    for sym in symbols:
        try:
            res = await predict_stock_price(sym, force_refresh=True)
            st = str(res.get("status") or "")
            if st != "PREDICTION_ACTIVE":
                errors[sym] = f"status={st or 'UNKNOWN'}"
                continue
            payload = dict(res)
            model_src = str(payload.get("source") or "UNKNOWN")
            payload["ml_source"] = model_src
            payload["model_source"] = model_src
            payload["worker_source"] = "github_actions"
            payload["batch_worker"] = "github_actions"
            # Preserve gated/fallback source rather than masking it as active ML.
            if model_src not in ("STATISTICAL_ML_GATED", "STATISTICAL_FALLBACK", "FALLBACK", "UNAVAILABLE"):
                payload["source"] = "github_actions_ml"
            payload["bundle_version"] = bundle_version
            payload["freshness_ttl_sec"] = int(freshness_ttl_sec)
            payload["scored_at"] = now_iso
            payload["_cached_at"] = time.time()
            if not dry_run and not bool(payload.get("is_vetoed")):
                _save_persisted_prediction_sync(sym.replace(".NS", ""), payload)
            scored += 1
        except Exception as exc:
            errors[sym] = f"{type(exc).__name__}: {exc}"[:140]
            log.warning("[ml-batch] NSE %s failed: %s", sym, exc)
    return scored, errors, fitted


def resolve_enabled_markets(universe: str) -> tuple[bool, bool]:
    """Return (run_nse, run_crypto) respecting Admin Market Focus when universe='auto'."""
    u = (universe or "auto").strip().lower()
    if u == "nse":
        return True, False
    if u == "crypto":
        return False, True
    if u == "all":
        return True, True
    # auto: respect admin market focus flags
    nse_on, crypto_on = False, True
    try:
        from agents.execution.market_control import get_market_focus_state, is_market_enabled

        focus = get_market_focus_state()
        nse_on = is_market_enabled("NSE", focus)
        crypto_on = is_market_enabled("CRYPTO", focus)
    except Exception as exc:
        log.warning("[ml-batch] Market focus lookup failed (%s); defaulting nse=False crypto=True", exc)
    return nse_on, crypto_on


def build_heartbeat(
    *,
    status: str,
    universe: str,
    nse_enabled: bool,
    bundle_info: dict[str, Any],
    crypto_bundle_info: dict[str, Any],
    models_fitted: dict[str, bool],
    scored_count: int,
    error_count: int,
    errors: dict[str, str],
    freshness_ttl_sec: int,
    duration_sec: float,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "status": status,
        "source": "github_actions_ml",
        "updated_at": now.isoformat(),
        "updated_ts": round(now.timestamp(), 2),
        "universe": universe,
        "nse_enabled": bool(nse_enabled),
        "bundle_version": bundle_info.get("version") or crypto_bundle_info.get("version"),
        "bundle_source": bundle_info.get("source"),
        "crypto_bundle_version": crypto_bundle_info.get("version"),
        "models_fitted": models_fitted,
        "scored_count": int(scored_count),
        "error_count": int(error_count),
        "errors_sample": dict(list(errors.items())[:5]),
        "freshness_ttl_sec": int(freshness_ttl_sec),
        "git_sha": str(os.environ.get("GITHUB_SHA") or "")[:8] or None,
        "duration_sec": round(duration_sec, 2),
    }


def main(argv: Optional[list[str]] = None) -> int:
    # Ensure full in-process ML inference mode before importing engine modules.
    os.environ["LIGHTWEIGHT_API_MODE"] = "false"
    os.environ.setdefault("ENABLE_PYTORCH_MODELS", "false")
    os.environ["ML_SIDECAR_URL"] = ""
    os.environ.setdefault("SERVICE_ROLE", "ml_batch_worker")

    parser = argparse.ArgumentParser(description="GitHub Actions batch ML scorer for TradeAI PRO")
    parser.add_argument("--universe", choices=["auto", "nse", "crypto", "all"], default="auto")
    parser.add_argument("--symbols", default="", help="Optional comma-separated symbol override")
    parser.add_argument("--ttl-sec", type=int, default=DEFAULT_FRESHNESS_TTL_SEC)
    parser.add_argument("--dry-run", action="store_true", help="Compute scores without writing to DB")
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    run_nse, run_crypto = resolve_enabled_markets(args.universe)
    ttl_sec = max(600, min(int(args.ttl_sec), 21600))
    custom_syms = _parse_symbols(args.symbols)

    from api.model_sync import BUNDLE_KEY, CRYPTO_BUNDLE_KEY

    nse_bundle = _sync_bundle_to_dir(BUNDLE_KEY, ROOT / "models", allow_db=not args.dry_run) if run_nse else {"ok": False, "source": "skipped", "version": None}
    crypto_bundle = _sync_bundle_to_dir(CRYPTO_BUNDLE_KEY, ROOT / "models" / "crypto", allow_db=not args.dry_run) if run_crypto else {"ok": False, "source": "skipped", "version": None}

    total_scored = 0
    all_errors: dict[str, str] = {}
    fitted_all: dict[str, bool] = {}

    if run_nse:
        nse_syms = custom_syms or _default_nse_symbols()
        log.info("[ml-batch] Scoring %d NSE symbols (bundle=%s src=%s dry=%s)", len(nse_syms), nse_bundle.get("version"), nse_bundle.get("source"), args.dry_run)
        n_ok, n_errs, n_fit = asyncio.run(
            score_nse_symbols(
                nse_syms,
                bundle_version=nse_bundle.get("version"),
                freshness_ttl_sec=ttl_sec,
                dry_run=args.dry_run,
            )
        )
        total_scored += n_ok
        all_errors.update({f"NSE:{k}": v for k, v in n_errs.items()})
        fitted_all.update(n_fit)

    if run_crypto:
        crypto_syms = custom_syms or _default_crypto_symbols()
        log.info("[ml-batch] Scoring %d Crypto symbols (bundle=%s src=%s dry=%s)", len(crypto_syms), crypto_bundle.get("version"), crypto_bundle.get("source"), args.dry_run)
        if crypto_bundle.get("ok"):
            c_preds, c_errs, c_fit = score_crypto_symbols(
                crypto_syms,
                ROOT / "models" / "crypto",
                bundle_version=crypto_bundle.get("version"),
            )
            total_scored += len(c_preds)
            all_errors.update({f"CRYPTO:{k}": v for k, v in c_errs.items()})
            fitted_all.update(c_fit)
            if c_preds and not args.dry_run and _has_db():
                from db.runtime_state import set_runtime_state

                set_runtime_state(
                    CRYPTO_BATCH_KEY,
                    {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "bundle_version": crypto_bundle.get("version"),
                        "freshness_ttl_sec": ttl_sec,
                        "source": "github_actions_ml",
                        "predictions": c_preds,
                        "errors": c_errs,
                    },
                )
        else:
            log.info("[ml-batch] Crypto bundle unavailable; skipping crypto ML scoring cleanly.")

    attempted_work = run_nse or (run_crypto and crypto_bundle.get("ok"))
    if total_scored > 0:
        hb_status = "OK"
    elif not attempted_work:
        hb_status = "SKIPPED"
    else:
        hb_status = "DEGRADED"

    hb = build_heartbeat(
        status=hb_status,
        universe=args.universe,
        nse_enabled=run_nse,
        bundle_info=nse_bundle,
        crypto_bundle_info=crypto_bundle,
        models_fitted=fitted_all,
        scored_count=total_scored,
        error_count=len(all_errors),
        errors=all_errors,
        freshness_ttl_sec=ttl_sec,
        duration_sec=time.monotonic() - t0,
    )

    if not args.dry_run and _has_db():
        try:
            from db.runtime_state import set_runtime_state

            set_runtime_state(HEARTBEAT_KEY, hb)
        except Exception as exc:
            log.warning("[ml-batch] Failed persisting heartbeat: %s", exc)

    print(json.dumps(hb, indent=2))
    return 1 if (hb_status == "DEGRADED" and not args.dry_run) else 0


if __name__ == "__main__":
    raise SystemExit(main())
