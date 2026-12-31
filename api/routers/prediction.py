"""
TradeAI PRO — 6-Layer Multi-Class Stock Price Prediction Router.
===============================================================
Routes:
  - GET /api/prediction/{symbol}
  - POST /api/prediction/batch
  - GET /api/prediction/validation-metrics
  - GET /api/prediction/status
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/prediction", tags=["prediction"])


class BatchPredictionRequest(BaseModel):
    symbols: List[str] = Field(..., description="List of NSE stock symbols (e.g. ['RELIANCE', 'VEDL'])")
    force_refresh: bool = Field(False, description="Whether to bypass 60s TTL cache")


@router.get("/status")
async def get_prediction_engine_status() -> Dict[str, Any]:
    """Get status and layer availability for the 6-layer prediction engine."""
    from config import settings
    import api.ml_client as ml_client
    import httpx

    sidecar_url = (os.getenv("ML_SIDECAR_URL") or getattr(ml_client, "ML_SIDECAR_URL", "") or "").rstrip("/")
    sidecar_reachable = False
    sidecar_models_ready = False
    probe_error: Optional[str] = None
    if sidecar_url:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                h_resp = await client.get(f"{sidecar_url}/health")
                if h_resp.status_code == 200:
                    h_data = h_resp.json()
                    sidecar_reachable = isinstance(h_data, dict) and h_data.get("status") in ("ok", "healthy", "alive")
                    sidecar_models_ready = bool(h_data.get("models_ready", False)) if isinstance(h_data, dict) else False
                else:
                    probe_error = f"HTTP {h_resp.status_code}"
        except Exception as exc:
            probe_error = f"{type(exc).__name__}: {exc}"[:120]
            logger.debug("[PredictionStatus] Box B sidecar health probe failed: %s", exc)
            sidecar_reachable = False

    diag = ml_client.get_ml_sidecar_diagnostics() if hasattr(ml_client, "get_ml_sidecar_diagnostics") else {}
    batch_ml: Dict[str, Any] = {"active": False, "status": "MISSING"}
    try:
        from agents.ai_engine.ensemble import _evaluate_batch_ml_status
        from datetime import datetime, timezone

        bm = _evaluate_batch_ml_status(datetime.now(timezone.utc).isoformat())
        bhb = bm.get("heartbeat") or {}
        batch_ml = {
            "active": bool(bm.get("active")),
            "status": bm.get("status"),
            "age_minutes": bm.get("age_minutes"),
            "updated_at": bhb.get("updated_at"),
            "bundle_version": bhb.get("bundle_version"),
            "scored_count": int(bhb.get("scored_count") or 0),
            "source": bhb.get("source") or "github_actions_ml",
        }
    except Exception:
        pass
    return {
        "engine": "TradeAI PRO 6-Layer Advanced Prediction Engine",
        "version": "1.0.0",
        "status": "ONLINE",
        "horizon": "2-5 Trading Days (Swing)",
        "lightweight_api_mode": bool(getattr(settings, "LIGHTWEIGHT_API_MODE", True)),
        "sidecar_reachable": sidecar_reachable,
        "sidecar_active": sidecar_reachable,
        "batch_ml_active": bool(batch_ml.get("active")),
        "batch_ml": batch_ml,
        "ml_sidecar": {
            "configured": bool(sidecar_url),
            "reachable": sidecar_reachable,
            "models_ready": sidecar_models_ready,
            "probe_error": probe_error,
            **diag,
        },
        "layers": {
            "L1_market_data": "ACTIVE (Yahoo daily + ^NSEI + ^INDIAVIX, 15m delay tracking)",
            "L2_technical_analysis": "ACTIVE (EMA, VWAP, RSI, MACD, ATR, Supertrend, ADX, Volume Profile, Pivots)",
            "L3_probabilistic_ensemble": "ACTIVE (3-Class: UP, DOWN, SIDEWAYS sum to 100%)",
            "L4_market_intelligence": "ACTIVE (NIFTY 50 20d RS, India VIX Volatility Gate, 2-Axis Regime)",
            "L5_risk_and_range": "ACTIVE (Dynamic ATR Volatility Envelope & Embargoed Validation)",
            "L6_dashboard_delivery": "ACTIVE (Deterministic Templated Rationales & Structured Contract)",
        },
    }


@router.get("/validation-metrics")
async def get_walk_forward_metrics(
    symbol: str = Query("RELIANCE", description="Symbol to run walk-forward backtest evaluation on"),
) -> Dict[str, Any]:
    """
    Run walk-forward validation with zero-leakage embargo gap on historical data.
    In LIGHTWEIGHT_API_MODE=true, returns persisted OOS summary (or structured `unavailable`, never 409).
    """
    from config import settings
    from agents.ai_engine.backtest_validator import load_validation_summary, run_walk_forward_backtest

    clean_sym = symbol.strip().upper().replace(".NS", "")
    env_lw = os.getenv("LIGHTWEIGHT_API_MODE", "").strip().lower()
    if env_lw:
        is_lightweight = env_lw in ("1", "true", "yes", "on")
    else:
        is_lightweight = bool(getattr(settings, "LIGHTWEIGHT_API_MODE", False))

    if is_lightweight:
        persisted = load_validation_summary(clean_sym)
        if isinstance(persisted, dict) and persisted.get("status") in ("VALIDATED", "PERSISTED"):
            out = dict(persisted)
            out["symbol"] = clean_sym
            out["lightweight_mode"] = True
            return out
        return {
            "symbol": clean_sym,
            "status": "unavailable",
            "brier_score": None,
            "directional_accuracy": None,
            "sample_count": 0,
            "embargo_bars": 5,
            "lightweight_mode": True,
        }

    from data.providers.yahoo import YahooProvider
    from agents.ai_engine.prediction_engine import _align_benchmark_close

    provider = YahooProvider(timeout=10.0)
    ohlcv_map = await provider.get_batch_ohlcv([clean_sym, "^NSEI", "^INDIAVIX"], period="1y", interval="1d")
    df = ohlcv_map.get(clean_sym)

    if df is None or df.empty or len(df) < 120:
        return {
            "symbol": clean_sym,
            "status": "INSUFFICIENT_DATA",
            "message": "At least 120 daily bars required for walk-forward validation.",
        }

    nifty_df = df if clean_sym in ("NIFTY 50", "^NSEI") else ohlcv_map.get("^NSEI")
    vix_df = ohlcv_map.get("^INDIAVIX")
    bench_s = _align_benchmark_close(df, nifty_df)
    vix_s = vix_df["close"] if (vix_df is not None and not vix_df.empty and "close" in vix_df.columns) else None

    import inspect
    bt_sig = inspect.signature(run_walk_forward_backtest)
    if "persist_summary" in bt_sig.parameters:
        metrics = await asyncio.to_thread(
            run_walk_forward_backtest,
            df,
            n_splits=4,
            embargo_bars=5,
            forward_bars=3,
            benchmark_close=bench_s if not bench_s.empty else None,
            vix_series=vix_s,
            persist_summary=True,
            symbol=clean_sym,
        )
    else:
        metrics = await asyncio.to_thread(
            run_walk_forward_backtest,
            df,
            n_splits=4,
            embargo_bars=5,
            forward_bars=3,
        )
    metrics["symbol"] = clean_sym
    return metrics


@router.get("/{symbol}")
async def get_single_stock_prediction(
    symbol: str,
    response: Response,
    force: bool = Query(False, description="Force refresh bypass cache"),
) -> Dict[str, Any]:
    """
    Get 6-layer stock price forecast for a single symbol:
      - 3-class probability distribution (UP, DOWN, SIDEWAYS summing to 100%)
      - Volatility price range (lower_range, upper_range, expected_target, stop_loss)
      - Calibrated confidence score
      - Data delay transparency (15 minutes)
    """
    from agents.ai_engine.prediction_engine import (
        _load_persisted_prediction_sync,
        _save_persisted_prediction_sync,
        predict_stock_price,
    )
    from config import settings

    clean_sym = symbol.strip().upper()
    if not clean_sym:
        raise HTTPException(status_code=400, detail="Stock symbol must be specified")

    base_sym = clean_sym.replace(".NS", "")
    # Never route Crypto pairs (e.g. BTCUSDT, BTC/USDT) into the NSE yfinance/TradingView fetcher.
    _crypto_norm = base_sym.replace("/", "").replace("-", "")
    if _crypto_norm.endswith(("USDT", "BUSD")) and len(_crypto_norm) >= 6:
        response.headers["Cache-Control"] = "private, no-store"
        try:
            from agents.ai_engine.ml_promotion_gate import load_active_crypto_ml_gate
            gate = await asyncio.to_thread(load_active_crypto_ml_gate)
        except Exception:
            gate = {"approved": False, "status": "ML_GATED", "reason": "Gate check unavailable"}
        ml_ok = bool(gate.get("approved"))
        return {
            "symbol": clean_sym,
            "market": "CRYPTO",
            "status": "CRYPTO_ROUTED_TO_CRYPTO_ENDPOINT",
            "source": "CRYPTO_ML_GATE" if not ml_ok else "ML_ACTIVE",
            "ml_status": "VALIDATED" if ml_ok else "GATED",
            "ml_gate": gate,
            "redirect_endpoint": f"/api/crypto/prediction?symbol={_crypto_norm}",
            "message": "Crypto symbols are not served by the NSE equity forecast pipeline; use /api/crypto/prediction.",
            "paper_only": True,
        }

    env_lw = os.getenv("LIGHTWEIGHT_API_MODE", "").strip().lower()
    is_lw = (env_lw in ("1", "true", "yes", "on")) if env_lw else bool(getattr(settings, "LIGHTWEIGHT_API_MODE", False))
    if is_lw and not force:
        persisted = await asyncio.to_thread(_load_persisted_prediction_sync, base_sym)
        if isinstance(persisted, dict) and (
            persisted.get("batch_worker") == "github_actions"
            or persisted.get("source") in ("github_actions_ml", "ML_ENSEMBLE", "ML_SIDECAR")
        ):
            persisted["served_from_cache"] = True
            return persisted

    res = await predict_stock_price(clean_sym, force_refresh=force)
    if "source" not in res and res.get("status") == "PREDICTION_ACTIVE":
        res["source"] = "LOCAL_HEURISTIC"
    if (
        res.get("status") in ("INSUFFICIENT_DATA", "ERROR", "INVALID_SYMBOL")
        or bool(res.get("degraded"))
        or bool(res.get("is_vetoed"))
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    elif res.get("status") == "PREDICTION_ACTIVE":
        await asyncio.to_thread(_save_persisted_prediction_sync, clean_sym.replace(".NS", ""), res)
    return res


@router.post("/batch")
async def get_batch_stock_predictions(
    req: BatchPredictionRequest,
) -> Dict[str, Any]:
    """Batch evaluate 6-layer predictions for multiple NSE stocks."""
    if not req.symbols:
        return {"count": 0, "predictions": {}}

    from agents.ai_engine.prediction_engine import batch_predict_stocks

    preds = await batch_predict_stocks(req.symbols, force_refresh=req.force_refresh)
    return {
        "count": len(preds),
        "predictions": preds,
    }
