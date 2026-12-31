"""
TradeAI Pro — Dedicated ML Inference Sidecar (Box B).
Runs isolated from core API data fetching to stay strictly under Render 512MB RAM cap.
Serves XGBoost, LightGBM, Logistic Regression, MetaLearner, and Isotonic Calibrators.
Strictly NO network data fetching.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Any, Dict

import pandas as pd
from fastapi import FastAPI, Header, HTTPException, status
from pydantic import BaseModel

_ML_START_TIME = time.time()
_WARMUP_READY = threading.Event()
_MODEL_RELOAD_LOCK = threading.Lock()

logger = logging.getLogger("ml_server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def _reload_model_singletons() -> Dict[str, Any]:
    """Reset cached model singletons and re-warm ModelRegistry from disk."""
    with _MODEL_RELOAD_LOCK:
        import agents.ai_engine.xgboost_model as xm
        import agents.ai_engine.lightgbm_model as lm
        import agents.ai_engine.logistic_baseline as log_mod
        import agents.ai_engine.meta_learner as meta_mod
        import agents.ai_engine.calibrator as cal_mod
        import agents.ai_engine.anomaly_detector as anom_mod
        import agents.ai_engine.ensemble as ens_mod
        from agents.ai_engine.model_registry import get_model_registry

        xm._predictor = None
        lm._predictor = None
        log_mod._LOGISTIC_PREDICTOR = None
        meta_mod._META_LEARNER = None
        cal_mod._CALIBRATOR = None
        anom_mod._ANOMALY_DETECTOR = None
        with ens_mod._ENSEMBLE_CACHE_LOCK:
            ens_mod._ENSEMBLE_PRED_CACHE.clear()

        registry = get_model_registry()
        registry._is_warmed_up = False
        summary = registry.warmup_all()
        _WARMUP_READY.set()
        return summary


def _sync_and_reload(force: bool = False) -> Dict[str, Any]:
    """Sync model bundle from DB and reload singletons if applied (or forced)."""
    from api.model_sync import sync_from_db

    sync_res = sync_from_db(force=force)
    reloaded = False
    warmup_summary = None
    if sync_res.get("applied") or force:
        warmup_summary = _reload_model_singletons()
        reloaded = True
    return {
        "sync": sync_res,
        "reloaded": reloaded,
        "models": warmup_summary,
    }


def _run_model_warmup() -> None:
    """Sync bundle (when configured) and warm ML registry in a background thread."""
    try:
        should_sync = bool(os.environ.get("DATABASE_URL", "").strip()) or (
            os.environ.get("ML_SYNC_ON_STARTUP", "false").strip().lower() in ("1", "true", "yes", "on")
        )
        if should_sync:
            try:
                from api.model_sync import sync_from_db
                sync_res = sync_from_db()
                logger.info("Startup model sync result: %s", {k: sync_res.get(k) for k in ("ok", "applied", "version", "reason", "error")})
                if sync_res.get("applied"):
                    _reload_model_singletons()
                    logger.info("ModelRegistry reloaded and warmed after startup sync.")
                    return
            except Exception as sync_exc:
                logger.warning("Startup model sync skipped (using disk models): %s", sync_exc)

        from agents.ai_engine.model_registry import get_model_registry

        registry = get_model_registry()
        registry.warmup_all()
        _WARMUP_READY.set()
        logger.info("ModelRegistry warmup complete on ML Sidecar.")
    except Exception as exc:
        logger.warning("ModelRegistry warmup error on ML Sidecar: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure PyTorch is strictly disabled on Box B to prevent 150MB heap inflation
    os.environ.setdefault("ENABLE_PYTORCH_MODELS", "false")
    os.environ["LIGHTWEIGHT_API_MODE"] = "false"

    logger.info("Starting TradeAI ML Inference Sidecar...")
    warmup_task = asyncio.create_task(asyncio.to_thread(_run_model_warmup))
    try:
        yield
    finally:
        if not warmup_task.done():
            warmup_task.cancel()
        logger.info("Shutting down ML Inference Sidecar...")


app = FastAPI(
    title="TradeAI ML Sidecar",
    version="1.0.0",
    description="Dedicated microservice for real-time ML ensemble predictions",
    lifespan=lifespan,
)


class InferRequest(BaseModel):
    symbol: str = ""
    df_json: str
    offline: bool = True
    force_refresh: bool = False


class SyncRequest(BaseModel):
    force: bool = False


def _verify_internal_token(x_internal_token: str | None) -> None:
    expected_token = os.environ.get("ML_INTERNAL_TOKEN", "").strip()
    if not expected_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sidecar auth misconfigured: ML_INTERNAL_TOKEN environment variable is not set",
        )
    if x_internal_token != expected_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid internal authorization token",
        )


@app.get("/health/live")
def health_live() -> Dict[str, str]:
    """
    Ultra-lightweight liveness probe for Render health check (< 1ms, zero CPU).
    Never touches model registry, psutil, or database.
    """
    return {"status": "alive"}


@app.get("/health")
def health() -> Dict[str, Any]:
    """Rich telemetry endpoint reporting memory and model status."""
    rss_mb = 0.0
    try:
        import psutil
        proc = psutil.Process()
        rss_mb = round(proc.memory_info().rss / 1024 / 1024, 2)
    except Exception:
        pass

    models_status = {}
    try:
        from agents.ai_engine.model_registry import get_model_registry
        registry = get_model_registry()
        models_status = registry.get_status()
    except Exception as exc:
        models_status = {"error": str(exc)}

    return {
        "status": "ok",
        "service": "ml_sidecar",
        "models_ready": _WARMUP_READY.is_set(),
        "build_sha": os.environ.get("RENDER_GIT_COMMIT", "dev")[:8],
        "boot_time": datetime.fromtimestamp(_ML_START_TIME, tz=timezone.utc).isoformat(),
        "uptime_seconds": round(time.time() - _ML_START_TIME, 2),
        "memory_rss_mb": rss_mb,
        "models": models_status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/infer")
def infer(
    req: InferRequest,
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
) -> Dict[str, Any]:
    # Fail-closed auth contract: sidecar MUST be configured with a token
    _verify_internal_token(x_internal_token)

    if not req.df_json:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="df_json is required",
        )

    try:
        df = pd.read_json(io.StringIO(req.df_json), orient="split")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Failed to deserialize df_json: {exc}",
        )

    if df.empty:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Deserialized dataframe is empty",
        )

    from agents.ai_engine.ensemble import predict_advanced
    res = predict_advanced(
        df,
        symbol=req.symbol,
        offline=req.offline,
        force_refresh=req.force_refresh,
    )
    if isinstance(res, dict):
        model_source = str(res.get("source") or "UNKNOWN")
        res["model_source"] = model_source
        res["worker_source"] = "ML_SIDECAR"
        # Never mask gated/fallback output as active ML inference.
        if model_source not in ("STATISTICAL_ML_GATED", "STATISTICAL_FALLBACK", "FALLBACK", "UNAVAILABLE"):
            res["source"] = "ML_SIDECAR"
    return res


@app.post("/models/sync")
async def sync_models(
    req: SyncRequest | None = None,
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
) -> Dict[str, Any]:
    """Token-protected endpoint to sync latest model bundle from DB and reload singletons."""
    _verify_internal_token(x_internal_token)
    force = bool(req.force) if req is not None else False
    return await asyncio.to_thread(_sync_and_reload, force)
